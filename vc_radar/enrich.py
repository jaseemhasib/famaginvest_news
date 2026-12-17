#!/usr/bin/env python3
"""LLM-assisted article extraction plus country/industry filters for Funding Radar.

The scrapers produce candidate records from headlines and page snippets, which
is fragile. This module sends each candidate's article text through a cheap
model call that returns structured facts: the real company name, HQ country and
city, a canonical industry, what the company actually does, the round, amount,
named people, and the company website. Results are cached by article URL in
data/extraction_cache.json so the US and CA runs (and repeat daily runs inside
the lookback window) never pay twice for the same article.
"""

import json
import logging
from datetime import date, timedelta
from pathlib import Path

from .dedupe import parse_amount_millions
from .scrapers import (
    add_search_links,
    classify_stage,
    clean_text,
    normalize_amount,
    person_linkedin_searches,
)

log = logging.getLogger("funding-radar.enrich")

CACHE_MAX_AGE_DAYS = 14
ARTICLE_TEXT_LIMIT = 6000
# Raises up to this size with no named round (common for Canadian early-stage
# announcements) are treated as Seed instead of being dropped.
UNLABELED_SEED_MAX_MILLIONS = 5.0

INDUSTRY_TAXONOMY = [
    "AI",
    "Tech",
    "Fintech",
    "Financial Services",
    "Consumer",
    "Healthcare",
    "Biotech",
    "Crypto",
    "Energy",
    "Industrial",
    "Other",
]

# Broad-sense decode of config.json "industry_filter" tokens into taxonomy
# categories. A token can also name a taxonomy category directly ("Fintech").
INDUSTRY_GROUPS = {
    "ai": {"AI"},
    "tech": {"Tech", "AI", "Fintech"},
    "technology": {"Tech", "AI", "Fintech"},
    "software": {"Tech", "AI"},
    "fintech": {"Fintech"},
    "finance": {"Financial Services", "Fintech"},
    "financial services": {"Financial Services", "Fintech"},
    "consumer": {"Consumer"},
    "health": {"Healthcare", "Biotech"},
    "healthcare": {"Healthcare", "Biotech"},
    "crypto": {"Crypto"},
    "energy": {"Energy"},
    "industrial": {"Industrial"},
}

EXTRACTION_PROMPT = """You extract structured facts about a startup funding round from a news article.

Article source: {source_name} — {source_url}
Company name guessed from the headline (may be wrong): {candidate_name}

Article text:
\"\"\"{article_text}\"\"\"

Return ONLY a JSON object with these exact keys:
{{
  "is_funding_article": true,
  "company_name": "The single company that raised the round",
  "country": "US|CA|OTHER|UNKNOWN",
  "city": "HQ city or ''",
  "state_province": "US state / CA province abbreviation or ''",
  "industry": "one of: {taxonomy}",
  "what_they_do": "1-2 plain sentences on what the company's product/service actually does",
  "funding_round": "Pre-seed|Seed|Series A|Series B|Series C|Series D|Other or ''",
  "funding_amount": "$XM / $X.XM / $XB or ''",
  "announced_date": "YYYY-MM-DD or ''",
  "lead_investors": ["up to 3 lead/notable investors"],
  "people": [{{"name": "Full Name", "role": "Title"}}],
  "company_website": "https://company-site.com or ''"
}}

Rules:
- Use ONLY facts stated in the article text. Never guess or fill from outside knowledge.
- country is the company's headquarters country: US, CA (Canada), OTHER, or UNKNOWN if not stated or clearly inferable.
- people: founders and executives explicitly named in the article, max 5.
- If the article is a roundup of multiple companies, a list, or not about one specific funding round, set is_funding_article to false.
- VC/PE fund raises, IPOs, acquisitions, personnel moves, and opinion pieces are NOT startup funding rounds: set is_funding_article to false.
"""


# ── Extraction cache ─────────────────────────────────────────────────────────

def load_cache(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def purge_cache(cache: dict, max_age_days: int = CACHE_MAX_AGE_DAYS) -> dict:
    cutoff = (date.today() - timedelta(days=max_age_days)).isoformat()
    return {
        url: entry for url, entry in cache.items()
        if isinstance(entry, dict) and entry.get("date", "") >= cutoff
    }


def save_cache(path: Path, cache: dict):
    with open(path, "w") as f:
        json.dump(cache, f, indent=2)


# ── LLM extraction ───────────────────────────────────────────────────────────

def extract_article_facts(model_client, company: dict, article_text: str) -> dict:
    prompt = EXTRACTION_PROMPT.format(
        source_name=company.get("source_name", ""),
        source_url=company.get("source_url", ""),
        candidate_name=company.get("name", ""),
        article_text=clean_text(article_text)[:ARTICLE_TEXT_LIMIT],
        taxonomy="|".join(INDUSTRY_TAXONOMY),
    )
    return model_client.complete_json(
        system=None,
        prompt=prompt,
        purpose="extraction",
        max_tokens=900,
        web_search=False,
    )


def canonical_industry(value: str) -> str:
    cleaned = clean_text(value).lower()
    for entry in INDUSTRY_TAXONOMY:
        if entry.lower() == cleaned:
            return entry
    return ""


def apply_extraction(company: dict, extraction: dict) -> bool:
    """Overlay extracted facts onto a scraped record. Returns False if the
    record should be dropped (roundup article or round outside Seed-Series C)."""
    if not isinstance(extraction, dict):
        return True
    if extraction.get("is_funding_article") is False:
        return False

    name = clean_text(extraction.get("company_name", ""))
    if name:
        company["name"] = name

    company["country"] = clean_text(extraction.get("country", ""))
    if clean_text(extraction.get("city", "")):
        company["city"] = clean_text(extraction.get("city", ""))
    if clean_text(extraction.get("state_province", "")):
        company["state_province"] = clean_text(extraction.get("state_province", ""))

    industry = canonical_industry(extraction.get("industry", ""))
    if industry:
        company["industry"] = industry

    what_they_do = clean_text(extraction.get("what_they_do", ""))
    if what_they_do:
        company["description"] = what_they_do

    amount = clean_text(extraction.get("funding_amount", ""))
    if amount:
        company["funding_amount"] = normalize_amount(amount)

    round_name = clean_text(extraction.get("funding_round", "")) or company.get("funding_round", "")
    stage = classify_stage(round_name)
    if not stage:
        amount_millions = parse_amount_millions(company.get("funding_amount", ""))
        if amount_millions is not None and amount_millions > 0:
            if amount_millions <= 5.0:
                stage = "Seed"
            elif amount_millions <= 25.0:
                stage = "Series A"
            elif amount_millions <= 75.0:
                stage = "Series B"
            else:
                stage = "Series C"
            round_name = round_name if round_name and round_name.lower() != "other" else "Unlabeled (early)"
            company["_round_unlabeled"] = True
        elif extraction.get("is_funding_article") is True:
            stage = "Seed"
            round_name = round_name if round_name and round_name.lower() != "other" else "Unlabeled (early)"
            company["_round_unlabeled"] = True
        else:
            return False
    company["funding_round"] = round_name
    company["_stage"] = stage

    announced = clean_text(extraction.get("announced_date", ""))
    try:
        company["announced_date"] = date.fromisoformat(announced).isoformat()
    except ValueError:
        pass

    investors = [clean_text(i) for i in extraction.get("lead_investors") or [] if clean_text(str(i))]
    if investors:
        company["lead_investors"] = investors[:3]

    people = []
    for person in extraction.get("people") or []:
        if not isinstance(person, dict):
            continue
        person_name = clean_text(person.get("name", ""))
        role = clean_text(person.get("role", ""))
        if not person_name:
            continue
        entry = {"name": person_name, "role": role, "source_url": company.get("source_url", "")}
        entry.update(person_linkedin_searches(person_name, company["name"]))
        people.append(entry)
    if people:
        company["target_people"] = people[:5]
        company["executives"] = [
            f"{p['name']}, {p['role']}".rstrip(", ") for p in people[:5]
        ]

    # Rebuild company-level search links against the corrected name.
    add_search_links(company)

    website = clean_text(extraction.get("company_website", ""))
    if website.startswith("http"):
        company["website_url"] = website
        company["website_search_url"] = website
        company["website_search_name"] = company["name"]

    company["_enriched"] = True
    return True


def enrich_companies(companies: list[dict], model_client, cache_path: Path,
                     skip_check=None, cache_max_age_days: int = CACHE_MAX_AGE_DAYS) -> list[dict]:
    """Run LLM extraction over scraped records. skip_check(company) -> True
    means the record is already a known ledger duplicate, so don't spend a
    model call on it (it gets dropped by dedupe downstream anyway)."""
    cache = purge_cache(load_cache(cache_path), cache_max_age_days)
    kept = []
    calls = cache_hits = dropped = 0

    for company in companies:
        article_text = company.pop("_article_text", "") or company.get("description", "")
        if model_client is None:
            kept.append(company)
            continue
        if skip_check and skip_check(company):
            kept.append(company)
            continue

        url = company.get("source_url", "")
        cached = cache.get(url) if url else None
        if cached:
            extraction = cached.get("extraction")
            cache_hits += 1
        else:
            try:
                extraction = extract_article_facts(model_client, company, article_text)
                calls += 1
            except Exception as exc:
                log.warning("  Extraction failed for %s (%s) — keeping scraped fields", company.get("name", ""), exc)
                kept.append(company)
                continue
            if url:
                cache[url] = {"date": date.today().isoformat(), "extraction": extraction}

        if apply_extraction(company, extraction):
            kept.append(company)
        else:
            dropped += 1
            log.info("  ↷ Extraction dropped: %s (roundup / out-of-scope round)", company.get("name", ""))

    if model_client is not None:
        save_cache(cache_path, cache)
        log.info("Extraction: %d model calls, %d cache hits, %d dropped", calls, cache_hits, dropped)
    return kept


# ── Country filter ───────────────────────────────────────────────────────────

def normalize_country(value: str) -> str:
    v = clean_text(str(value or "")).lower().replace(".", "")
    if v in {"us", "usa", "united states", "united states of america", "america"}:
        return "us"
    if v in {"ca", "canada"}:
        return "ca"
    if not v or v in {"unknown", "n/a", "none"}:
        return ""
    return "other"


def filter_country(companies: list[dict], country: str) -> list[dict]:
    """Keep companies headquartered in the run country. Records without a
    resolved country fall back to the scraping source's default country."""
    kept = []
    for company in companies:
        record_country = normalize_country(company.get("country", ""))
        fallback = normalize_country(company.get("_default_country", ""))
        if record_country == country or (not record_country and fallback == country):
            kept.append(company)
        else:
            log.info(
                "  ↷ Country filter dropped: %s (country=%s)",
                company.get("name", ""),
                record_country or fallback or "unknown",
            )
    return kept


# ── Industry filter ──────────────────────────────────────────────────────────

def allowed_industries(filter_tokens: list[str]) -> set[str]:
    allowed = set()
    for token in filter_tokens or []:
        key = clean_text(str(token)).lower()
        group = INDUSTRY_GROUPS.get(key)
        if group:
            allowed |= group
            continue
        canonical = canonical_industry(key)
        if canonical:
            allowed.add(canonical)
        else:
            log.warning("Unknown industry_filter token %r — ignored", token)
    return allowed


def filter_industry(companies: list[dict], filter_tokens: list[str]) -> list[dict]:
    """Keep companies whose canonical industry falls inside the configured
    filter, decoded broadly via INDUSTRY_GROUPS. Empty filter keeps everything;
    unclassified companies are kept rather than silently dropped."""
    allowed = allowed_industries(filter_tokens)
    if not allowed:
        return companies
    kept = []
    for company in companies:
        industry = clean_text(company.get("industry", ""))
        if not industry or industry in allowed:
            kept.append(company)
        else:
            log.info("  ↷ Industry filter dropped: %s (%s)", company.get("name", ""), industry)
    return kept
