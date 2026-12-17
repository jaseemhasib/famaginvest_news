#!/usr/bin/env python3
"""Durable company store for Funding Radar.

Reports and logs are purged after retention_days, and the dedupe ledger only
keeps a 30-day fingerprint — so nothing kept the full enriched records around.
This module appends every reported company to data/companies_db.json so the
circle-back workflow (revisit companies ~30 days after their raise, when the
capital is being put to work and roles are opening) has history to draw from.
"""

import json
from datetime import date, timedelta
from pathlib import Path

from .dedupe import ledger_key

# The store is the permanent archive behind the calendar browser, so it retains
# everything on/after a fixed floor date rather than a rolling window. Advance
# the floor (config "db_floor_date") to prune old history when you want to.
DB_FLOOR_DATE = "2026-06-01"

STORED_FIELDS = [
    "name", "funding_round", "funding_amount", "announced_date",
    "industry", "description", "city", "state_province", "country",
    "source_name", "source_url", "website_url",
    "linkedin_company_search_url", "website_search_url",
    "employees", "lead_investors",
]


def load_db(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def save_db(path: Path, records: list[dict]):
    with open(path, "w") as f:
        json.dump(records, f, indent=2, default=str)


def _record_date(record: dict) -> str:
    return str(record.get("announced_date") or record.get("first_seen") or "")[:10]


def purge_db(records: list[dict], floor_date: str = DB_FLOOR_DATE) -> list[dict]:
    return [r for r in records if _record_date(r) >= floor_date]


def records_since(path: Path, country: str, floor_date: str = DB_FLOOR_DATE) -> list[dict]:
    """All stored companies for a country whose news date is on/after floor_date."""
    return [
        r for r in load_db(path)
        if r.get("run_country") == country and _record_date(r) >= floor_date
    ]


def _record_key(company: dict, country: str) -> str:
    return f"{country}|{ledger_key(company)}"


def append_companies(companies: list[dict], country: str, path: Path,
                     first_seen: str | None = None) -> int:
    """Add newly reported companies to the store. Returns how many were new."""
    records = purge_db(load_db(path))
    existing = {r.get("_key") for r in records}
    added = 0
    for company in companies:
        key = _record_key(company, country)
        if key in existing:
            continue
        record = {field: company.get(field) for field in STORED_FIELDS}
        record["_key"] = key
        record["run_country"] = country
        record["fit_score"] = company.get("_score")
        record["stage"] = company.get("_stage") or company.get("funding_round")
        record["target_people"] = [
            {"name": p.get("name", ""), "role": p.get("role", ""),
             "url": p.get("url") or p.get("search_url", "")}
            for p in company.get("target_people") or []
        ]
        record["first_seen"] = first_seen or date.today().isoformat()
        records.append(record)
        existing.add(key)
        added += 1
    save_db(path, records)
    return added


def companies_aged(path: Path, country: str, min_age_days: int, max_age_days: int,
                   today: date | None = None) -> list[dict]:
    """Companies whose funding announcement is between min and max days old.
    Falls back to first_seen when the announced date is missing/unparseable."""
    today = today or date.today()
    matches = []
    for record in load_db(path):
        if record.get("run_country") != country:
            continue
        raw = record.get("announced_date") or record.get("first_seen") or ""
        try:
            announced = date.fromisoformat(str(raw)[:10])
        except ValueError:
            continue
        age = (today - announced).days
        if min_age_days <= age <= max_age_days:
            matches.append({**record, "age_days": age})
    matches.sort(key=lambda r: r["age_days"])
    return matches
