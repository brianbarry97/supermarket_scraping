"""Batch entrypoint: precheck scrapes, land Parquet, run dbt, publish partitioned Parquet marts, trigger embed.

Env: RUN_DATE (YYYY-MM-DD) or SCHEDULED_TIME (ISO, from EventBridge Scheduler's
<aws.scheduler.scheduled-time>; its UTC date is used) -- one is required. A run is the final slot
of the day (and alerts when the scrapes are still not ready) when FINAL_ATTEMPT=1 or its
SCHEDULED_TIME hour is >= FINAL_HOUR_UTC (default 14); SNS_TOPIC_ARN (optional);
OUTPUT_DIR (keep state on local disk, for tests); STATE_PREFIX, MART_PREFIX (override together to
test without touching production); EMBED_JOB_DEFINITION & JOB_QUEUE (when both set and SKIP_EMBED!=1,
submit the downstream embed + serving.duckdb job right after publishing new data).

Retailers are published independently. Each slot builds every retailer whose scrape is complete
and passed its gate, and leaves the others out (a "degraded" day) instead of blocking them; a later
slot adds a retailer that finished late. Missing retailers keep their previous `product_listings`
Parquet partition intact. Rebuilding a day is idempotent, so a slot that finds nothing new exits 0
quietly, and only the final slot reports retailers that never arrived.
"""

import json
import os
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

import boto3
from common import LANDING_PREFIX, MART_PREFIX, RETAILERS
from landing import land_all
from mart import built_key, history_glob, publish
from precheck import NOT_READY, READY, classify

from scraper_common.storage import Storage

ROOT = Path(__file__).resolve().parents[2]
PROJECT_DIR = ROOT / "dbt"
LOCAL_DB = Path(os.environ.get("DBT_DUCKDB_PATH", "/tmp/dbt_run.duckdb"))
TOPIC = os.environ.get("SNS_TOPIC_ARN")


def alert(subject: str, body: str) -> None:
    print(subject, body, sep="\n")
    if TOPIC:
        boto3.client("sns").publish(TopicArn=TOPIC, Subject=subject[:99], Message=body[:250_000])


def resolve_run_date() -> str:
    if "RUN_DATE" in os.environ:
        return date.fromisoformat(os.environ["RUN_DATE"]).isoformat()
    return datetime.fromisoformat(os.environ["SCHEDULED_TIME"]).date().isoformat()


def is_final_slot() -> bool:
    if os.environ.get("FINAL_ATTEMPT") == "1":
        return True
    scheduled = os.environ.get("SCHEDULED_TIME")
    final_hour = int(os.environ.get("FINAL_HOUR_UTC", "14"))
    return scheduled is not None and datetime.fromisoformat(scheduled).hour >= final_hour


# Per-source row floors from models/staging/raw_s3.yml. On a degraded day the fct_product_listings
# floor (30000 for all four) becomes the sum for the retailers present.
MIN_LISTING_ROWS = {"tesco": 5000, "dunnes": 3000, "supervalu": 5000, "aldi": 1500}


def run_dbt(run_date: str, ready: list[str], price_daily_history_glob: str | None = None) -> int:
    degraded = set(ready) != set(RETAILERS)
    dbt_vars: dict = {
        "run_date": run_date,
        "use_landing": True,
        "landing_prefix": LANDING_PREFIX,
        "retailers": ready,
    }
    if degraded:
        dbt_vars["listing_min_rows"] = sum(MIN_LISTING_ROWS[r] for r in ready)
    if price_daily_history_glob:
        dbt_vars["price_daily_history_glob"] = price_daily_history_glob
    # Unit tests run locally under Fusion; dbt-core handles three of their fixtures differently.
    # Absent retailers' sources and everything downstream of them are skipped.
    exclude = ["test_type:unit"]
    exclude += [f"source:external_source.{r}+" for r in RETAILERS if r not in ready]
    cmd = [
        os.environ.get("DBT_BIN", "dbt"),
        "build",
        "--project-dir",
        str(PROJECT_DIR),
        "--target",
        "batch",
        "--exclude",
        *exclude,
        "--vars",
        json.dumps(dbt_vars),
    ]
    print("+", " ".join(cmd))
    return subprocess.call(cmd, env={**os.environ, "DBT_DUCKDB_PATH": str(LOCAL_DB)})


def submit_embed_job(run_date: str) -> str | None:
    """Submit the downstream embed + serving.duckdb Batch job when configured."""
    job_def = os.environ.get("EMBED_JOB_DEFINITION")
    queue = os.environ.get("JOB_QUEUE")
    if not job_def or not queue or os.environ.get("SKIP_EMBED") == "1":
        return None
    resp = boto3.client("batch").submit_job(
        jobName=f"embed-{run_date}",
        jobQueue=queue,
        jobDefinition=job_def,
        containerOverrides={"environment": [{"name": "RUN_DATE", "value": run_date}]},
    )
    return resp["jobId"]


def warnings(run_results: Path) -> list[str]:
    results = json.loads(run_results.read_text())["results"]
    return [r["unique_id"] for r in results if r["status"] == "warn"]


def plan(status: dict, built: list[str], final: bool) -> str:
    """wait | fail | done | build, from per-retailer precheck status and what is already built."""
    ready = [r for r in RETAILERS if status[r][0] == READY]
    if not ready:
        pending = any(kind == NOT_READY for kind, _ in status.values())
        return "wait" if pending and not final else "fail"
    return "done" if set(ready) <= set(built) else "build"


def describe(status: dict) -> list[str]:
    return [f"{r}: {detail}" for r, (kind, detail) in status.items() if kind != READY]


def main() -> int:
    run_date = resolve_run_date()
    storage = Storage.from_env()
    status = classify(storage, run_date, RETAILERS)
    ready = [r for r in RETAILERS if status[r][0] == READY]
    built = [r for r in RETAILERS if storage.get_bytes(built_key(run_date, r)) is not None]
    excluded = describe(status)
    final = is_final_slot()

    match plan(status, built, final):
        case "wait":
            print("nothing ready yet, a later slot will retry:", *excluded, sep="\n")
            return 0
        case "fail":
            alert(f"dbt NOT RUN for {run_date}: no retailer ready", "\n".join(excluded))
            return 1
        case "done":
            if final and excluded:
                alert(
                    f"dbt DEGRADED for {run_date}: {len(excluded)} retailer(s) missing",
                    "\n".join(excluded),
                )
            else:
                print(f"{run_date}: {ready} already built")
            return 0

    LOCAL_DB.unlink(missing_ok=True)
    try:
        print("landed rows:", land_all(run_date, ready))
        hist_glob = history_glob(MART_PREFIX)
        if rc := run_dbt(run_date, ready, hist_glob):
            alert(f"dbt FAILED for {run_date}", "See the Batch job logs. Marts were not updated.")
            return rc
        published = publish(LOCAL_DB, run_date, ready, MART_PREFIX)
        print("published mart rows:", published)
        for retailer in ready:
            storage.put_bytes(built_key(run_date, retailer), b"")
        embed_job_id = submit_embed_job(run_date)
        warned = warnings(
            Path(os.environ.get("DBT_TARGET_PATH", PROJECT_DIR / "target")) / "run_results.json"
        )
        lines = [f"Built: {', '.join(ready)}", f"Published: {published}"]
        if embed_job_id:
            lines.append(f"Submitted embed + serving job: {embed_job_id}")
        if excluded:
            retry = "later slots will retry" if not final else "no more slots today"
            lines += [f"Excluded ({retry}):", *excluded]
        lines += ["Warnings:", *warned] if warned else ["No warnings."]
        subject = f"dbt OK for {run_date}"
        if excluded:
            subject = f"dbt OK (DEGRADED, {len(excluded)} missing) for {run_date}"
        alert(subject, "\n".join(lines))
        return 0
    finally:
        LOCAL_DB.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
