#!/usr/bin/env python3
"""Circle-back report: companies funded ~30 days ago, now putting capital to work.

Reads the durable company store (data/companies_db.json, populated by every
run_report.py run) and produces an HTML + CSV report of companies whose raise
is 25-40 days old (configurable) — the window when announcement noise has died
down, budgets are unlocked, and roles start getting posted. Each row carries
the funding context plus job-hunting links: LinkedIn Jobs for the company,
a Google careers search, the company site, and the original article.

Usage:
    python scripts/circle_back.py --country us
    python scripts/circle_back.py --country us --min-age 21 --max-age 45
"""

import argparse
import csv
import io
import sys
from datetime import date
from html import escape
from pathlib import Path
from urllib.parse import quote_plus

sys.path.insert(0, str(Path(__file__).resolve().parent))

from .company_db import companies_aged

ROOT = Path(__file__).resolve().parent.parent
DB_FILE = ROOT / "data" / "companies_db.json"
REPORTS_DIR = ROOT / "reports"

CSV_HEADERS = [
    "company_name", "age_days", "announced_date", "funding_round", "funding_amount",
    "industry", "city", "state_province", "company_blurb", "target_people",
    "linkedin_jobs_url", "careers_search_url", "company_website",
    "linkedin_company_search_url", "source_url",
]


def job_links(record: dict) -> dict:
    name = record.get("name") or ""
    return {
        "linkedin_jobs_url": "https://www.linkedin.com/jobs/search/?keywords=" + quote_plus(f'"{name}"'),
        "careers_search_url": "https://www.google.com/search?q=" + quote_plus(f'"{name}" careers OR jobs'),
        "company_website": record.get("website_url") or record.get("website_search_url") or "",
    }


def _safe(value) -> str:
    return escape(str(value or ""))


def build_html(records: list[dict], country: str, min_age: int, max_age: int) -> str:
    cards = []
    for r in records:
        links = job_links(r)
        people = ", ".join(
            f"{p.get('name', '')} ({p.get('role', '')})".replace(" ()", "")
            for p in r.get("target_people") or []
        )
        buttons = [
            (links["linkedin_jobs_url"], "LinkedIn Jobs"),
            (links["careers_search_url"], "Careers search"),
        ]
        if links["company_website"]:
            buttons.append((links["company_website"], "Website"))
        if r.get("source_url"):
            buttons.append((r["source_url"], f"Source: {r.get('source_name') or 'article'}"))
        button_html = "".join(
            f'<a href="{_safe(url)}" style="display:inline-block;background:#1d4ed822;color:#60a5fa;'
            f'border:1px solid #1d4ed844;padding:4px 10px;border-radius:6px;font-size:11px;'
            f'font-family:monospace;text-decoration:none;margin-right:6px;margin-top:6px">{_safe(label)}</a>'
            for url, label in buttons
        )
        cards.append(f"""
    <div style="background:#0f172a;border:1px solid #1e293b;border-left:3px solid #f59e0b;
                border-radius:8px;padding:16px 18px;margin-bottom:12px">
      <div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:8px">
        <span style="color:#f1f5f9;font-weight:800;font-size:16px">{_safe(r.get('name'))}</span>
        <span style="background:#f59e0b22;color:#f59e0b;border:1px solid #f59e0b44;padding:2px 10px;
                     border-radius:12px;font-size:11px;font-family:monospace">{r.get('age_days')} days since raise</span>
      </div>
      <div style="color:#64748b;font-size:12px;font-family:monospace;margin-bottom:8px">
        {_safe(r.get('funding_round'))} · {_safe(r.get('funding_amount') or 'undisclosed')} ·
        announced {_safe(r.get('announced_date'))} · {_safe(r.get('industry') or '')}
        {(' · ' + _safe(r.get('city'))) if r.get('city') else ''}
      </div>
      <div style="color:#cbd5e1;font-size:13px;line-height:1.5;margin-bottom:8px">{_safe(r.get('description'))}</div>
      {f'<div style="color:#94a3b8;font-size:12px;margin-bottom:6px">People: {_safe(people)}</div>' if people else ''}
      <div>{button_html}</div>
    </div>""")

    body = "".join(cards) if cards else (
        '<div style="color:#64748b;font-size:13px">No companies in the window yet — '
        'the store fills up as daily runs accumulate.</div>'
    )
    return f"""<!DOCTYPE html>
<html><head><meta charset="UTF-8"><title>Circle-Back — {country.upper()} — {date.today().isoformat()}</title></head>
<body style="background:#020617;color:#f1f5f9;font-family:'Helvetica Neue',Arial,sans-serif;margin:0;padding:40px 20px">
<div style="max-width:960px;margin:0 auto">
  <div style="border-bottom:1px solid #1e293b;padding-bottom:16px;margin-bottom:28px">
    <h1 style="margin:0;font-size:24px;font-weight:800">Circle-Back Radar
      <span style="color:#475569;font-size:15px;font-weight:400">{'🇺🇸 US' if country == 'us' else '🇨🇦 Canada'}</span></h1>
    <div style="color:#475569;font-size:13px;margin-top:6px;font-family:monospace">
      {date.today().strftime('%A, %B %d, %Y')} · {len(records)} companies funded {min_age}–{max_age} days ago ·
      capital deployed, roles opening now
    </div>
  </div>
  {body}
</div>
</body></html>"""


def build_csv(records: list[dict]) -> str:
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=CSV_HEADERS, extrasaction="ignore")
    writer.writeheader()
    for r in records:
        links = job_links(r)
        writer.writerow({
            "company_name": r.get("name", ""),
            "age_days": r.get("age_days", ""),
            "announced_date": r.get("announced_date", ""),
            "funding_round": r.get("funding_round", ""),
            "funding_amount": r.get("funding_amount", ""),
            "industry": r.get("industry", ""),
            "city": r.get("city", ""),
            "state_province": r.get("state_province", ""),
            "company_blurb": r.get("description", ""),
            "target_people": "; ".join(
                f"{p.get('name', '')} - {p.get('role', '')}".strip(" -")
                for p in r.get("target_people") or []
            ),
            "linkedin_jobs_url": links["linkedin_jobs_url"],
            "careers_search_url": links["careers_search_url"],
            "company_website": links["company_website"],
            "linkedin_company_search_url": r.get("linkedin_company_search_url", ""),
            "source_url": r.get("source_url", ""),
        })
    return output.getvalue()


def main():
    parser = argparse.ArgumentParser(description="Companies funded ~30 days ago, with job-hunt links")
    parser.add_argument("--country", choices=["us", "ca"], default="us")
    parser.add_argument("--min-age", type=int, default=25, help="Minimum days since the raise (default 25)")
    parser.add_argument("--max-age", type=int, default=40, help="Maximum days since the raise (default 40)")
    args = parser.parse_args()

    records = companies_aged(DB_FILE, args.country, args.min_age, args.max_age)
    today = date.today().isoformat()
    html_path = REPORTS_DIR / f"circle_back_{args.country}_{today}.html"
    csv_path = REPORTS_DIR / f"circle_back_{args.country}_{today}.csv"
    html_path.write_text(build_html(records, args.country, args.min_age, args.max_age), encoding="utf-8")
    csv_path.write_text(build_csv(records), encoding="utf-8")
    print(f"{len(records)} companies in the {args.min_age}-{args.max_age} day window")
    print(f"HTML: {html_path}")
    print(f"CSV:  {csv_path}")


if __name__ == "__main__":
    main()
