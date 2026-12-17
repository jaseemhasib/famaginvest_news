# Advisor News Brief (`famaginvest_news`)

Daily scraper for the top sections of [fa-mag.com](https://www.fa-mag.com/) and
[investmentnews.com](https://www.investmentnews.com/). Built to surface stories
relevant to **wealth advisors**, **retirement spending**, and **AI** — the focus
areas for pitching AI services.

## What it does

1. Pulls the first ~12 article links from the top of each homepage.
2. Skips anything already recorded in `seen_articles.json` (so daily runs only
   fetch genuinely new articles — no wasted scraping).
3. Filters for articles published within the **past 72 hours** (3 days relative
   to run date) so older homepage links are excluded.
4. For each new article: extracts title/author/date, builds a lede summary,
   and heuristically extracts **people** and **firms** mentioned.
5. Tags each article by focus area (Wealth Advisors / Retirement Spending /
   AI Angle). Articles hitting 2+ areas are highlighted as strong pitch fits
   and sorted to the top.
6. Writes `reports/report_YYYY-MM-DD.html` and `reports/latest.html`, and sends
   an inline-styled HTML email brief when SMTP secrets are configured.

Re-running on the same day is safe: the day's report accumulates all fresh articles
first seen that day instead of being overwritten.

## Automated Daily 6:00 AM GitHub Actions Job & Private Email Setup

`.github/workflows/daily_brief.yml` runs automatically every day at **6:00 AM Mountain Time** (`13:00 UTC` MST; adjust to `0 12 * * *` during MDT / `UTC-6` if exact summer wall-clock time is required) and can also be triggered manually via **Actions → Daily Advisor News Brief → Run workflow**.

### Keep Your Email & Credentials Private (Safe for Public Repos)

No email addresses or passwords live in the code. Configure these encrypted **Repository Secrets** on GitHub under **Settings → Secrets and variables → Actions → New repository secret**:

| Secret Name | Value |
|---|---|
| `SMTP_USER` | Your sending Gmail address |
| `SMTP_PASS` | Your 16-character [Gmail App Password](https://myaccount.google.com/apppasswords) |
| `REPORT_EMAIL` | Destination email address(es) to receive the daily brief (defaults to `SMTP_USER` if omitted) |

*(Optional Action Variable: add `EMAIL_SKIP_EMPTY` = `1` under the **Variables** tab if you want to skip emails on days with 0 new articles.)*

Each cloud run:
1. Executes `python3 scraper.py` (`TZ=America/Edmonton`) and emails the inline-styled HTML brief without printing any email addresses or secrets in public logs.
2. Publishes a readable Markdown digest to the GitHub Actions **Run Summary** page.
3. Uploads `reports/latest.html` and dated reports as a downloadable workflow artifact.
4. Commits updated `seen_articles.json` and `reports/` back to `main` so deduplication state persists across days.

## Run Locally

```bash
pip install -r requirements.txt
cp .env.example .env      # optional: fill SMTP_USER / SMTP_PASS / REPORT_EMAIL to test email locally
python3 scraper.py        # add --no-email to skip email delivery
open reports/latest.html
```

## Files

| File | Purpose |
|---|---|
| `scraper.py` | Scraping, entity-extraction, scoring, HTML report, and SMTP email pipeline |
| `.env.example` | Template for local `.env` SMTP testing (`.env` is gitignored) |
| `seen_articles.json` | Deduplication state: every article seen with extracted metadata |
| `reports/report_*.html` | Dated daily HTML reports (fresh 72h articles first seen that day) |
| `reports/latest.html` | Always points to the most recent daily HTML report |
| `.github/workflows/daily_brief.yml` | Scheduled 6:00 AM daily GitHub Actions workflow |

## Tuning

Top-of-file constants in `scraper.py`:

- `TOP_N_PER_SITE` — how many homepage links count as the "top section" (`12`)
- `RELEVANCE_TAGS` — keyword lists that drive tagging/ranking
- `SUMMARY_SENTENCES` — summary length (`4` sentences)
