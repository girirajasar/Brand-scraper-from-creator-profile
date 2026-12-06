# Local Instagram Brand Collab Extractor ($0 Cost)

A local, zero-API-cost web app built with **FastAPI**, **Instaloader (`>=4.16.1`)**, and a minimalist single-page dashboard to scan Instagram creator profiles for brand collaborations and export a clean, deduplicated **Master Brand List (.csv)** and **Detailed Post Report (.csv)**.

## Project Structure

```text
BrandFInder/
├── app.py               # FastAPI server, SSE live progress stream, CSV exports, session upload
├── scraper.py           # Profile URL/handle parser, collab detection engine, incremental storage
├── static/
│   └── index.html       # Single-page minimalist HTML/CSS/JS dashboard
├── data/                # Auto-created at runtime (latest_scan.json, CSV exports, uploaded sessions)
├── requirements.txt
└── README.md
```

## Detection Rules

Each profile bio and scanned post (metadata only — no image/video downloads) is inspected for brand collaborations:

1. **Creator Profile Bio (0 extra requests):** Extracts `@mentions` directly from `profile.biography` / `biography_with_entities` (e.g. `"Founder @brand"`, `"Ambassador @brand"`).
2. **Official Paid Partnership:** Checks `post.sponsor_users`, `sponsor_tags`, `is_paid_partnership`, `paid_partnership_info`, and `branded_content_tag_info` across both legacy GraphQL and modern Polaris/iPhone JSON payloads.
3. **Instagram Collab Co-Authors:** Checks `coauthor_producers` / `invited_coauthor_producers` for joint creator–brand collab posts.
4. **Shopping / Product Tags:** Checks `product_tags` and `clips_metadata.shopping_info` for tagged brand merchant handles.
5. **Ad / Collab Hashtags:** 25+ hashtags including `#ad`, `#sponsored`, `#paidpartnership`, `#collab`, `#collaboration`, `#partner`, `#brandpartner`, `#gifted`, `#prpackage`, `#promo`, `#ambassador`, `#affiliate`, plus dynamic `#<brand>partner` / `#<brand>ambassador` tags.
6. **Partnership Phrases, Promo Codes & Affiliate Links:** Detects 20+ case-insensitive partnership phrases, extracts discount/promo codes (`use code ASH20`), detects affiliate tracking domains (`liketk.it`, `shopltk.com`, `rstyle.me`, `amzn.to`, `shopmy.us`, `howl.me`), and extracts un-tagged **Brand Names in captions** (e.g. `"Sponsored by Dyson"`).

When matched, the extractor collects handles from `sponsor_users` / `sponsor_tags`, `coauthor_producers`, `product_tags`, `tagged_users`, and `@mentions`, extracts caption brand names and promo codes, excludes the creator's own handle, and saves incrementally to `data/latest_scan.json`, `data/master_brands.csv`, and `data/detailed_posts.csv`.

## Speed & Anti-Block Protection

- **Speed Modes:** `Safe` (2.5–5.5s / 30–45s), `Balanced` (0.8–1.8s / 10–18s), and `Fast` (0.2–0.5s / 3–6s), with Instaloader's redundant `do_sleep()` disabled and a fail-fast `RateController` so `429` never hangs silently.
- **Page-Aware Pacing:** When authenticated with a session or cookies, Instaloader fetches 12 posts per GraphQL request, so delays only trigger at page boundaries (10x faster than anonymous per-post scraping).
- **Graceful Pause:** HTTP `429 Too Many Requests` or `401 / Login Required` pauses immediately while preserving all collected data for CSV export or **Resume Remaining**.

## Quick Start (Python 3.10+)

> **Note for macOS:** The system `/usr/bin/python3` is Python 3.9.6, whereas `instaloader>=4.16.1` requires **Python 3.10+**. The workspace `.venv` is already set up with **Python 3.12** and all dependencies installed.

To launch immediately:

```bash
source .venv/bin/activate
uvicorn app:app --host 127.0.0.1 --port 8000
```

Or to recreate the environment from scratch using `uv`:

```bash
uv venv --python 3.12 --clear .venv
source .venv/bin/activate
uv pip install -r requirements.txt
uvicorn app:app --host 127.0.0.1 --port 8000
```

Then open **http://localhost:8000** in your browser.

## Optional: Using a Secondary Account Session or Cookies

If anonymous scraping hits `429` or `401` limits:

- **Option A — Instaloader Session File:**
  ```bash
  instaloader --login=your_throwaway_account
  ```
  Then select **Session File** in the UI's optional login section, enter the username, and point to (or upload) the generated `session-<username>` file.

- **Option B — Browser Cookies:**
  Log into a secondary/throwaway IG account in Chrome/Firefox, copy your `Cookie` header (or Cookie-Editor JSON export containing `sessionid`, `csrftoken`, `ds_user_id`), and paste it into the **Browser Cookies** tab in the UI.
