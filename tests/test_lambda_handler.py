import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

spec = importlib.util.spec_from_file_location(
    "handler", Path(__file__).resolve().parents[1] / "lambda" / "handler.py"
)
handler = importlib.util.module_from_spec(spec)
spec.loader.exec_module(handler)


def submitted(retailer: str) -> list[dict]:
    batch = MagicMock()
    batch.submit_job.return_value = {"jobId": "j"}
    handler.submit_scraper_chunks(batch, retailer, f"{retailer}_api.py")
    return [c.kwargs for c in batch.submit_job.call_args_list]


def test_tesco_chunks_get_reduced_resources_and_longer_timeout():
    calls = submitted("tesco")
    assert len(calls) == handler.TOTAL_CHUNKS
    for kwargs in calls:
        assert kwargs["containerOverrides"]["resourceRequirements"] == (
            handler.TESCO_RESOURCE_REQUIREMENTS
        )
        assert kwargs["timeout"] == {
            "attemptDurationSeconds": handler.TESCO_ATTEMPT_DURATION_SECONDS
        }


def test_other_retailers_get_reduced_default_resources():
    for retailer in ("aldi", "dunnes", "supervalu"):
        for kwargs in submitted(retailer):
            assert kwargs["containerOverrides"]["resourceRequirements"] == (
                handler.DEFAULT_RESOURCE_REQUIREMENTS
            )
            assert "timeout" not in kwargs


def test_all_retailers_schedule_ids_before_scraper_chunks(monkeypatch):
    submitted_jobs = []

    class FakeBatch:
        def submit_job(self, **kwargs):
            submitted_jobs.append(kwargs)
            return {"jobId": kwargs["jobName"]}

    monkeypatch.setattr(handler.boto3, "client", lambda *a, **k: FakeBatch())
    handler.lambda_handler({}, None)
    by_name = {j["jobName"]: j for j in submitted_jobs}
    for retailer in ("aldi", "tesco", "supervalu", "dunnes"):
        assert f"{retailer}-ids" in by_name
        assert by_name[f"{retailer}-ids"]["containerOverrides"]["resourceRequirements"] == (
            handler.DEFAULT_RESOURCE_REQUIREMENTS
        )
        chunk = by_name[f"{retailer}-scraper-chunk0"]
        assert chunk["dependsOn"] == [{"jobId": f"{retailer}-ids", "type": "SEQUENTIAL"}]
