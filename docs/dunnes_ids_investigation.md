# Dunnes ID discovery: investigation (2026-10-07, resolved 2026-12-22)

## Resolution (2026-12-22)
Option 2 below works cleanly for both Dunnes and SuperValu via the shared `Storefront.fetch_category_ids`
helper in `scraper_common/storefront.py`:
`GET /api/stores/{store_id}/categories/Grocery/search?take=100&skip={skip}&sort={sort}`.

Gateway constraints verified on both storefronts:
- Max `take` is `100` (`take=200` returns HTTP 400).
- Max result window is `skip + take <= 10,000` (`skip=10000` returns HTTP 400).
- Stores above `10,000` items sweep both `sort=price` and `sort=price+desc` (no single-item `priceNumeric`
  early stop because promotional/unit-priced items sort out of order). The second pass stops early once
  `len(ids) >= total` or after 5 consecutive pages add zero new IDs while already above `min_coverage=0.98`.

Verification (2026-12-22, local dry runs, compared in full against S3 `ids/latest` and the last complete daily
scrape: SuperValu `landing/` 2026-12-15, Dunnes and Tesco 2026-12-22):
- The category search lists only what a store sells online now. The product endpoint the daily scrape uses also
  returns unavailable and regional lines, so a single store misses products. That is why the defaults
  list several stores, picked greedily by new IDs until the next store added <0.3%.
- **SuperValu**, 12 stores, 16,285 IDs in 25 min (S3 had 17,714). Of the 2,972 IDs it drops, 2,354 were
  `Not found in any store` (all 60 stores probed), 551 were live and 67 were never scraped. It keeps 95.5% of the
  IDs live on 12-15 (93.0% with the first six stores). A re-probe of live-but-dropped IDs a week later found
  most now 404 at the store that served them (Christmas churn); the rest are `available: false` or regional.
- **Dunnes**, stores 412, 258, 205, 520, 213: 18,225, then 19,187, 19,923, 20,377 and 20,653 IDs (24 min; S3 frozen list
  10,594). It drops 577 IDs: 365 not found and 212 live. It keeps 97.9% of the frozen list's live IDs. 150 of 150 sampled
  added IDs were valid products.
- **Tesco**, 20,653 IDs (S3 20,025). Of the 1,596 dropped, 8 were `AvailableForSale`; the rest were
  `TemporaryUnavailable` (1,314), `PermanentlyUnavailable` (187) or `ProductNotFound` (87). It keeps 99.96% of for-sale
  products, and out-of-stock ones return at the next daily refresh.

`lambda/handler.py` now schedules `dunnes-ids` and `tesco-ids` before their scraper chunks.

---

## Findings (2026-10-07)
- `raw/dunnes/ids/latest` was last modified 2026-07-05 (78 KB); the newest dated snapshot is `date=2026-07-05`.
  The ID job has not refreshed since, and it exited 0 each time (zero IDs were "rejected" quietly).
  `run_ids_job` now exits 1 once latest is older than `MAX_STALE_DAYS` (14), now disabled by default (`MAX_STALE_DAYS` unset = off).
- From this machine every page on `www.dunnesstoresgrocery.com` (including `robots.txt`, `sitemap.xml`,
  `sitemap_index.xml`) returns a Cloudflare managed-challenge page ("Just a moment...", HTTP 403) even with
  `curl_cffi` Chrome impersonation. After roughly 100 gateway requests from the same IP,
  `storefrontgateway.dunnesstoresgrocery.com` also began answering 429 with the same challenge page, so
  further probing was stopped.
- Not verified on AWS: whether the Fargate egress IPs are also challenged. The stale file date suggests yes
  (a working job would have refreshed it within 7 days), but job logs were not inspected and no job was submitted.

## Not done, and why
A browser-automation route (patchright, as Tesco IDs use) would need to pass Cloudflare's managed challenge.
That is deliberately circumventing an anti-bot control on a site whose robots.txt could not even be read, so it
was not attempted without the owner's decision. The cheap, non-evasive options are:
1. Run the ID job from a network the site does not challenge (e.g. home IP via a scheduled local run that uploads
   with `Storage`), keeping the shrink guard.
2. Use the gateway product listing/search endpoints (same host the API scraper already uses successfully on AWS)
   if a category-listing endpoint exists; not yet discovered, because probing was rate-limited.
3. Derive IDs from already-scraped raw data (no new products, but no further site load).

## Change made
`dunnes/dunnes_api.py`: `stores_per_chunk=200` was tried then reverted to 60 per user decision (all 103 stores would be cheaper-than-expected only for not-found IDs) (one sampled ID existed in only 3 stores;
a 60-store subset misses such items ~7% of the time). Cost: not-found IDs now take up to 103 requests instead of 60;
revert to 60 if Cloudflare throttling on the gateway appears in the run summaries (`error_samples`).

Old vs new ID comparison could not be produced because no fresh list could be fetched.
