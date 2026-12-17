#!/usr/bin/env python3
"""Programmatic runner for merged VC Funding Radar (US & Canada Seed-Series C)."""

import csv
import io
import json
import logging
from datetime import date, timedelta
from pathlib import Path

from .company_db import DB_FLOOR_DATE, append_companies
from .dedupe import is_duplicate_event, mark_event_seen, purge_expired_ledger
from .enrich import enrich_companies, filter_country, filter_industry
from .intelligence import run_intelligence
from .model_providers import ModelProvider, ModelProviderError
from .scrapers import (
    apply_linkedin_profile_overrides,
    filter_recent,
    group_by_stage,
    scrape_sources,
)

log = logging.getLogger("vc-radar")

PKG_DIR = Path(__file__).resolve().parent
ROOT_DIR = PKG_DIR.parent
DATA_DIR = ROOT_DIR / "vc_data"
REPORTS_DIR = ROOT_DIR / "reports"
CONFIG_FILE = PKG_DIR / "config.json"

STAGE_MAP = {
    "seed": "Seed",
    "series_a": "Series A",
    "series_b": "Series B",
    "series_c": "Series C",
}

DEFAULT_LOOKBACK_BOUNDS = {"us": {"min": 3, "max": 7}, "ca": {"min": 5, "max": 7}}
DEFAULT_INDUSTRY_FILTER = {"us": ["tech", "ai", "consumer"], "ca": []}
DEFAULT_COOLDOWN_DAYS = 30
DEFAULT_RETENTION_DAYS = 90

CSV_HEADERS = [
    "company_name", "funding_round", "funding_amount", "city",
    "state_province", "country", "company_type", "employees",
    "company_blurb", "fit_score", "source_name", "source_url",
    "company_website",
    "linkedin_company_search_name", "linkedin_company_search_url",
    "website_search_name", "website_search_url",
    "target_people", "target_people_linkedin_searches", "linkedin_role_searches",
    "announced_date", "report_date",
]


def load_config() -> dict:
    if CONFIG_FILE.exists():
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    return {}


def load_json_dict(path: Path) -> dict:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def save_json(path: Path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")


def load_linkedin_profiles(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    if isinstance(data, list):
        return data
    return data.get("profiles", []) if isinstance(data, dict) else []


def load_source_sites(config: dict, country: str) -> list[dict]:
    sites = []
    for site in config.get("source_sites") or []:
        if not (site.get("name") and site.get("url") and site.get("domain")):
            continue
        countries = [str(c).lower() for c in site.get("countries") or ["us", "ca"]]
        if country not in countries:
            continue
        sites.append({
            "name": site["name"],
            "url": site["url"],
            "domain": site["domain"],
            "type": site.get("type", ""),
            "countries": countries,
        })
    return sites


def holiday_calendar(country: str, years: set[int]):
    try:
        import holidays as holidays_lib
        return holidays_lib.country_holidays(country.upper(), years=years)
    except ImportError:
        return {}


def is_business_day(day: date, calendar) -> bool:
    return day.weekday() < 5 and day not in calendar


def business_days_between(start: date, end: date, calendar) -> int:
    count = 0
    cursor = start
    while cursor < end:
        cursor += timedelta(days=1)
        if is_business_day(cursor, calendar):
            count += 1
    return count


def business_to_calendar_days(business_days: int, today: date, calendar) -> int:
    cursor = today
    remaining = business_days
    while remaining > 0:
        cursor -= timedelta(days=1)
        if is_business_day(cursor, calendar):
            remaining -= 1
    return (today - cursor).days


def compute_lookback_days(country: str, override: int | None, config: dict, today: date | None = None) -> int:
    if override:
        return max(1, override)
    today = today or date.today()
    configured = config.get("lookback_days", {}).get(
        country, DEFAULT_LOOKBACK_BOUNDS.get(country, {"min": 3, "max": 7})
    )
    low = max(1, int(configured.get("min", 1)) if isinstance(configured, dict) else int(configured))
    high = max(low, int(configured.get("max", 7)) if isinstance(configured, dict) else int(configured))
    calendar = holiday_calendar(country, {today.year, today.year - 1})

    last_run_path = DATA_DIR / f"last_run_{country}.json"
    last_run = None
    if last_run_path.exists():
        try:
            raw = json.loads(last_run_path.read_text(encoding="utf-8")).get("last_run", "")
            last_run = date.fromisoformat(raw) if raw else None
        except (json.JSONDecodeError, ValueError, OSError):
            last_run = None

    if last_run:
        since_bd = max(1, business_days_between(last_run, today, calendar))
        bd = min(high, max(low, since_bd))
    else:
        bd = high
    return business_to_calendar_days(bd, today, calendar)


def filter_new(companies: list[dict], ledger: dict) -> list[dict]:
    fresh = []
    seen_batch = dict(ledger)
    for co in companies:
        if not is_duplicate_event(co, seen_batch):
            fresh.append(co)
            mark_event_seen(seen_batch, co)
    return fresh


def build_csv(report: dict, country: str, run_date: str) -> str:
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=CSV_HEADERS, extrasaction="ignore")
    writer.writeheader()
    for stage, companies in report.items():
        for co in companies:
            people = co.get("target_people") or []
            searches = co.get("linkedin_role_searches") or []
            writer.writerow({
                "company_name": co.get("name", ""),
                "funding_round": co.get("funding_round") or stage,
                "funding_amount": co.get("funding_amount", ""),
                "city": co.get("city", ""),
                "state_province": co.get("state_province", ""),
                "country": country.upper(),
                "employees": co.get("employees") or "",
                "company_type": co.get("industry", ""),
                "company_blurb": " ".join((co.get("description") or "").replace("Read More...", "").split()),
                "fit_score": co.get("_score", ""),
                "source_name": co.get("source_name", ""),
                "source_url": co.get("source_url", ""),
                "company_website": co.get("website_url", ""),
                "linkedin_company_search_name": co.get("linkedin_company_search_name", ""),
                "linkedin_company_search_url": co.get("linkedin_company_search_url", ""),
                "website_search_name": co.get("website_search_name", ""),
                "website_search_url": co.get("website_search_url", ""),
                "target_people": "; ".join(
                    f"{p.get('name', '')} - {p.get('role', '')}".strip(" -")
                    for p in people if p.get("name") or p.get("role")
                ),
                "target_people_linkedin_searches": "; ".join(
                    f"{p.get('name', '')} - {p.get('role', '')}: {p.get('url') or p.get('search_url', '')}".strip(" -:")
                    for p in people if p.get("url") or p.get("search_url")
                ),
                "linkedin_role_searches": "; ".join(
                    f"{s.get('label', '')}: {s.get('url') or s.get('search_url', '')}".strip(": ")
                    for s in searches if s.get("url") or s.get("search_url")
                ),
                "announced_date": co.get("announced_date", ""),
                "report_date": run_date,
            })
    return output.getvalue()


def run_country(
    country: str,
    config: dict,
    model_client: ModelProvider | None,
    *,
    run_date: str,
    dry_run: bool = False,
    export_csv: bool = True,
    with_outreach: bool = False,
    days_back: int | None = None,
) -> dict:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)

    cooldown_days = int(config.get("cooldown_days", DEFAULT_COOLDOWN_DAYS))
    retention_days = int(config.get("retention_days", DEFAULT_RETENTION_DAYS))
    stage_keys = [s for s in (config.get("stages") or list(STAGE_MAP.keys())) if s in STAGE_MAP]
    source_sites = load_source_sites(config, country)
    linkedin_profiles = load_linkedin_profiles(DATA_DIR / "linkedin_profiles.json")

    configured_filter = config.get("industry_filter", DEFAULT_INDUSTRY_FILTER)
    industry_filter = configured_filter.get(country, []) if isinstance(configured_filter, dict) else configured_filter

    ledger_path = DATA_DIR / f"seen_{country}.json"
    ledger = purge_expired_ledger(load_ledger := load_json_dict(ledger_path), cooldown_days)

    lookback_days = compute_lookback_days(country, days_back, config)
    print(f"[VC-{country.upper()}] Scraping {len(source_sites)} sources ({lookback_days}-day lookback)...")
    scrape_result = scrape_sources(source_sites, days=lookback_days)
    for err in scrape_result.errors:
        print(f"  [VC-{country.upper()}] warning: {err}")

    recent = filter_recent(scrape_result.companies, days=lookback_days)
    recent = enrich_companies(
        recent,
        model_client,
        DATA_DIR / "extraction_cache.json",
        skip_check=lambda co: is_duplicate_event(co, ledger),
        cache_max_age_days=retention_days,
    )
    recent = filter_country(recent, country)
    recent = filter_industry(recent, industry_filter)

    scraped_by_stage = group_by_stage(recent, stage_keys, STAGE_MAP)
    report: dict[str, list] = {}
    for sk in stage_keys:
        stage_label = STAGE_MAP[sk]
        raw = scraped_by_stage.get(stage_label, [])
        fresh = filter_new(raw, ledger)
        for co in fresh:
            apply_linkedin_profile_overrides(co, linkedin_profiles)
        report[stage_label] = fresh
        if not dry_run:
            for co in fresh:
                mark_event_seen(ledger, co)

    if not dry_run:
        save_json(ledger_path, ledger)
        save_json(DATA_DIR / f"last_run_{country}.json", {"last_run": run_date})

    intel = run_intelligence(
        model_client,
        report,
        country,
        generate_outreach_flag=(with_outreach and model_client is not None),
    )

    all_companies = [co for rows in intel["report"].values() for co in rows]
    all_companies.sort(key=lambda c: (-int(c.get("_score") or 0), c.get("name") or ""))

    if not dry_run and all_companies:
        append_companies(all_companies, country, DATA_DIR / "companies_db.json", first_seen=run_date)

    csv_path = None
    if export_csv and all_companies:
        csv_data = build_csv(intel["report"], country, run_date)
        csv_path = REPORTS_DIR / f"funding_leads_{country}_{run_date}.csv"
        csv_path.write_text(csv_data, encoding="utf-8")

    print(
        f"[VC-{country.upper()}] {len(all_companies)} new funded companies "
        f"({len(intel['top_picks'])} top picks)"
    )
    return {
        "country": country,
        "lookback_days": lookback_days,
        "companies": all_companies,
        "top_picks": intel["top_picks"],
        "report": intel["report"],
        "csv_path": str(csv_path) if csv_path else None,
    }


def run_vc_radar(
    countries=("us", "ca"),
    *,
    run_date: str | None = None,
    dry_run: bool = False,
    export_csv: bool = True,
    no_llm_extract: bool = False,
    with_outreach: bool = False,
    provider: str | None = None,
    days_back: int | None = None,
) -> dict:
    run_date = run_date or date.today().isoformat()
    config = load_config()
    model_client = None
    if not no_llm_extract:
        try:
            model_client = ModelProvider.from_config(config, provider=provider)
            fallbacks = [p for p, _ in model_client.backup_providers]
            fb_note = f" | failover order: {' -> '.join(fallbacks)}" if fallbacks else ""
            print(
                f"[VC-Radar] LLM extraction enabled ({model_client.provider}: "
                f"{model_client.extraction_model}{fb_note})"
            )
        except ModelProviderError as exc:
            print(f"[VC-Radar] {exc} -> falling back to regex-only scraping.")

    results = {
        "llm_enabled": model_client is not None,
        "provider": model_client.provider if model_client else "regex-only",
        "countries": {},
    }
    for country in countries:
        results["countries"][country] = run_country(
            country,
            config,
            model_client,
            run_date=run_date,
            dry_run=dry_run,
            export_csv=export_csv,
            with_outreach=with_outreach,
            days_back=days_back,
        )
    return results
