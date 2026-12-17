# Unified Advisor News & VC Funding Radar Brief (`famaginvest_news`)

Single daily intelligence pipeline combining:
1. **Part 1 — Advisor News Brief:** Top stories from [fa-mag.com](https://www.fa-mag.com/) and [investmentnews.com](https://www.investmentnews.com/) (past 72 hours), scored and tagged for **Wealth Advisors**, **Retirement Spending**, and **AI Angle**.
2. **Part 2 (Appended Below) — VC Funding Radar (`vc_radar/`):** Newly funded **Seed → Series C** startups across the **United States** and **Canada** (Startup Gallery, VC News Daily, Crunchbase News, TechCrunch Venture, BetaKit, Techcouver, Financial Post Tech, MobileSyrup, MaRS), enriched via LLM extraction, deduplicated over a 30-day window, and scored `0–100` for fintech / AI / benefits / retirement advisory fit.

Both sections render into **one combined HTML report** (`reports/report_YYYY-MM-DD.html` + `reports/latest.html`), export outreach-ready startup CSVs (`reports/funding_leads_us_*.csv` and `reports/funding_leads_ca_*.csv`), and send **one combined morning email** using your existing SMTP secrets.

---

## Automated 6:00 AM GitHub Actions Setup

`.github/workflows/daily_brief.yml` runs daily at **6:00 AM Mountain Time** (`13:00 UTC` MST) and supports manual runs via **Actions → Daily Advisor News Brief → Run workflow**.

### GitHub Repository Secrets (`Settings → Secrets and variables → Actions`)

| Secret Name | Purpose |
|---|---|
| `SMTP_USER` | *(Existing)* Your sending Gmail address |
| `SMTP_PASS` | *(Existing)* Your 16-character Gmail App Password |
| `REPORT_EMAIL` | *(Existing)* Destination email address(es) to receive the combined brief |
| `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `GEMINI_API_KEY` | **Add any or all 3** for VC Funding Radar LLM extraction (**priority order: 1. Claude → 2. OpenAI → 3. Gemini**). Selects the best cheapest active model on the fly via live USD pricing + `/models` verification, self-heals on retirements, and fails over down the priority chain on quota errors. |

---

## Local Setup & End-to-End Run

```bash
cd /path/to/famaginvest_news
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Configure local .env (gitignored)
cp .env.example .env
# Add ANTHROPIC_API_KEY (or OPENAI_API_KEY) + optional SMTP_USER / SMTP_PASS / REPORT_EMAIL

# Full combined run (FA-Mag + InvestmentNews + US/CA VC Radar + email)
python3 scraper.py

# Useful local flags:
python3 scraper.py --no-email                  # Generate combined HTML + CSVs without sending email
python3 scraper.py --no-email --vc-dry-run     # Test full run without updating vc_data/ dedupe ledgers
python3 scraper.py --no-vc                     # Run Advisor News only
```

---

## Repository Layout

| Path | Role |
|---|---|
| `scraper.py` | Unified entrypoint: Advisor News scraper + VC Radar runner + combined HTML/email builder |
| `vc_radar/` | Merged VC Funding Radar package (`runner.py`, `scrapers.py`, `enrich.py`, `intelligence.py`, `dedupe.py`, `company_db.py`, `model_providers.py`, `circle_back.py`, `config.json`) |
| `vc_data/` | Persistent VC deduplication ledgers (`seen_us.json`, `seen_ca.json`), URL extraction cache (`extraction_cache.json`), and archive (`companies_db.json`) |
| `seen_articles.json` | Persistent deduplication state for FA-Mag & InvestmentNews articles |
| `reports/` | Combined HTML briefs (`latest.html`, `report_*.html`) and VC CSV exports (`funding_leads_*.csv`) |
| `.github/workflows/daily_brief.yml` | Scheduled 6:00 AM daily GitHub Actions workflow |
