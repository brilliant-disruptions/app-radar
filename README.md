# App Opportunity Radar

Daily, token‑free tracker of the US App Store's top‑grossing charts. It finds categories with room to enter, beatable incumbents, steady keywords, and day‑over‑day / week‑over‑week movers.

## How it runs
- `.github/workflows/daily.yml` runs `python radar.py run` every day at 5:17 AM Central on GitHub's servers (free for this usage; no AI tokens, no laptop needed).
- Each run saves `data/daily/YYYY-MM-DD.csv.gz` (one row per app), updates `data/keywords_state.json`, and rebuilds `docs/data.json`.
- `docs/index.html` is the dashboard. Turn on GitHub Pages (Settings → Pages → Deploy from branch → `main` / `docs`) to get a link.

## Rate‑limit safety
- One request at a time, ≥5 s apart plus jitter (~10/min; Apple's guidance is ~20/min).
- Hard cap of 150 requests per run: 22 top‑grossing + 22 top‑free feeds, 22 batched lookups (100 apps each), 20 keyword searches, 15 App Store product pages (real prices), and reviews for 8 target apps (≤4 pages each). A run takes ~15 minutes.
- The first 403/429/non‑JSON reply stops every request for that run; nothing retries.
- Keywords are only re‑searched every 28 days, so the daily load stays flat.
- Tunable with env vars `RADAR_MAX_REQUESTS`, `RADAR_KEYWORDS_PER_DAY`, `RADAR_PRICE_PAGES_PER_DAY`, `RADAR_REVIEW_APPS_PER_DAY`, `RADAR_MIN_GAP_S`.

## Companion apps
`companion_rules.json` drops apps that only serve an existing account or business (fleet/ELD, banks, carriers, store chains, provider‑login streaming, portals, single‑brand device controllers). Add ids to `exclude_ids` / `include_ids` to override. Dropped apps are listed at the bottom of the dashboard.

## Real data vs estimates
- **Real (from Apple):** top‑grossing and top‑free ranks, ratings and rating counts, update dates, in‑app purchase / subscription prices (product pages, refreshed every 14 days), and the 200 most recent reviews for top targets (refreshed every 7 days).
- **Estimated:** monthly revenue (from grossing rank), downloads/day (new ratings ÷ 1–3%), implied paying users (est. revenue ÷ real subscription price).

## Concepts (what to build)
Apps are grouped by the job they do (`concepts.json`), then ranked by **expected value = reachable revenue × chance of winning ÷ build effort**, so small and large categories compete on one scale.
- **Reachable revenue:** 35% of weak incumbents' revenue + 5% of strong ones (≈12 months).
- **Chance of winning:** weak share of revenue, review negativity, newcomer entry, keyword difficulty, leader dominance.
- **Entry test:** apps released in the last 24 months that are earning in the concept.
- **Durability:** median age of earning apps + weeks in chart (from daily history).
- **International:** one of UK/CA/AU/DE top‑grossing charts is refreshed each day (rotating).
- **Feature asks:** counted from reviews that request something; with `ANTHROPIC_API_KEY` set (repo secret), Claude also summarizes complaints/requests for the top 8 concepts weekly.
- **Real revenue:** put `{app_id: monthly_usd}` in `data/revenue_overrides.json` (e.g. from an Appfigures export) to replace the model for those apps.
- **History:** `data/concept_history.json` keeps each day's rank and EV so you can see whether recommendations hold up.
- **Your calls:** Keep / Watch / Pass on the dashboard (saved in your browser) filter the list.

## Opportunity briefs
For the highest‑priority targets the dashboard shows: the prize (est. revenue range, real pricing, est. downloads), why now (staleness, falling ratings, rank drops), what users hate (1–3★ review themes with share and real quotes, see `enrich.py` THEMES), your wedge, and keywords to target.

## Trends tracked
- Category room score with DoD, WoW, sparkline and weekly churn.
- Per app: rank change DoD/WoW, new ratings per day (7‑day), first‑seen date, new entrants.
- Keywords: days seen in the last 28 ("steady" at 20+), difficulty and its change between rescoring.

## Caveats
MRR is modeled from grossing rank, not measured. Search volume isn't public; "grossing apps using" a term is the monetization proxy.

## Local run
```
python radar.py run      # or: collect / build
```
