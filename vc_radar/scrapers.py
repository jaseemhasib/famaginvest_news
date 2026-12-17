#!/usr/bin/env python3
"""Direct funding-source scrapers for Funding Radar."""

import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, unquote, urljoin, urlparse

import logging

import httpx
from bs4 import BeautifulSoup

log = logging.getLogger("funding-radar.scrapers")


DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

ROUND_PATTERNS = [
    # \d? allows extension rounds like "Series B1" / "Series A2"
    ("pre-seed", re.compile(r"\bpre[-\s]?seed\b", re.I)),
    ("Seed", re.compile(r"\bseed\b", re.I)),
    ("Series A", re.compile(r"\bseries[-\s]?a\d?\b", re.I)),
    ("Series B", re.compile(r"\bseries[-\s]?b\d?\b", re.I)),
    ("Series C", re.compile(r"\bseries[-\s]?c\d?\b", re.I)),
    ("Series D", re.compile(r"\bseries[-\s]?d\d?\b", re.I)),
    ("Series E", re.compile(r"\bseries[-\s]?e\d?\b", re.I)),
    ("Series F", re.compile(r"\bseries[-\s]?f\d?\b", re.I)),
    ("Series G", re.compile(r"\bseries[-\s]?g\d?\b", re.I)),
]

AMOUNT_RE = re.compile(r"\$\s?\d+(?:\.\d+)?[\s-]?(?:million|billion|m|b|k)?", re.I)
CITY_STATE_RE = re.compile(r"^([A-Z][A-Z .'-]+),\s*([A-Z]{2})[,.]\s+")
FUNDING_VERBS_RE = re.compile(
    r"\b(raises?|raised|lands?|landed|scores?|scored|banks?|banked|grabs?|grabbed|nabs?|nabbed|"
    r"closes?|closed|inks?|inked|snares?|snared|secures?|secured|announces?|announced|"
    r"completes?|completed|receives?|received|bags?|bagged|scoops? up|scooped up|"
    r"reaches?|reached|emerges?|emerged|launches? with|launched with|pulls? in|funding|financing|"
    r"investment|invests?|invested|backs?|backed|brings? in|brought in|capital|grant|round)\b",
    re.I,
)
ROUNDUP_TITLE_RE = re.compile(r"^(Sector Snapshot|The Week's|Active Startup Investors|5 Interesting Startup Deals)", re.I)
TARGET_ROLE_RE = re.compile(r"\b(Founder|Co[- ]?Founder|CEO|Chief Executive Officer|Chief Product Officer|CPO)\b", re.I)
ROLE_SEARCHES = [
    ("Founder", '("Founder" OR "Co-Founder" OR "Cofounder")'),
    ("CEO", '("CEO" OR "Chief Executive Officer")'),
    ("Product", '("Chief Product Officer" OR "CPO")'),
]
LINKEDIN_PROFILE_RE = re.compile(r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/in/[A-Za-z0-9_%./-]+", re.I)
NAME_BEFORE_ROLE_RE = re.compile(
    r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,3})\s*,?\s*"
    r"((?:Co[- ]?Founder|Founder|CEO|Chief Executive Officer|Chief Product Officer|CPO)"
    r"(?:\s*(?:and|&|/)\s*(?:Co[- ]?Founder|Founder|CEO|Chief Executive Officer|Chief Product Officer|CPO))*)",
    re.I,
)
ROLE_BEFORE_NAME_RE = re.compile(
    r"\b((?:Co[- ]?Founder|Founder|CEO|Chief Executive Officer|Chief Product Officer|CPO)"
    r"(?:\s*(?:and|&|/)\s*(?:Co[- ]?Founder|Founder|CEO|Chief Executive Officer|Chief Product Officer|CPO))*)"
    r"\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,3})\b",
    re.I,
)


@dataclass
class ScrapeResult:
    companies: list[dict]
    errors: list[str]


def fetch_text(url: str) -> str:
    response = httpx.get(url, headers=DEFAULT_HEADERS, follow_redirects=True, timeout=30)
    response.raise_for_status()
    return response.text


def clean_text(value: str) -> str:
    return " ".join((value or "").replace("\xa0", " ").split())


def add_search_links(company: dict) -> dict:
    name = clean_text(company.get("name", ""))
    if not name:
        return company
    linkedin_query = f"{name}"
    website_query = name
    company["linkedin_company_search_name"] = linkedin_query
    company["linkedin_company_search_url"] = (
        "https://www.linkedin.com/search/results/companies/?keywords="
        + quote_plus(linkedin_query)
    )
    company["website_search_name"] = website_query
    company["website_search_url"] = "https://www.google.com/search?q=" + quote_plus(website_query)
    company["linkedin_role_searches"] = [
        {
            "label": label,
            "search_name": f'{query} "{name}"',
            "search_url": "https://www.linkedin.com/search/results/people/?keywords=" + quote_plus(f'{query} "{name}"'),
        }
        for label, query in ROLE_SEARCHES
    ]
    return company


def person_linkedin_searches(person_name: str, company_name: str) -> dict:
    query = clean_text(f"{person_name} {company_name}")
    return {
        "search_name": query,
        "search_url": "https://www.linkedin.com/search/results/people/?keywords=" + quote_plus(query),
    }


def clean_linkedin_profile_url(url: str) -> str:
    match = LINKEDIN_PROFILE_RE.search(unquote(url or ""))
    if not match:
        return ""
    clean = match.group(0).rstrip("/.,)")
    return clean.replace("http://", "https://", 1)


def extract_first_linkedin_profile_url(html: str) -> str:
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    candidates = []
    for tag in soup.find_all("a", href=True):
        href = tag["href"]
        parsed = urlparse(href)
        if parsed.path == "/url":
            href = parse_qs(parsed.query).get("q", [""])[0]
        cleaned = clean_linkedin_profile_url(href)
        if cleaned and cleaned not in candidates:
            candidates.append(cleaned)
    if candidates:
        return candidates[0]
    return clean_linkedin_profile_url(html)


def resolve_first_google_linkedin_profile(search_url: str) -> str:
    try:
        html = fetch_text(search_url)
    except Exception:
        return ""
    return extract_first_linkedin_profile_url(html)


def resolve_company_role_profiles(company: dict) -> dict:
    for search in company.get("linkedin_role_searches") or []:
        direct_url = resolve_first_google_linkedin_profile(search.get("google_url") or search.get("url", ""))
        if direct_url:
            search["direct_url"] = direct_url
            search["url"] = direct_url
    return company


def is_linkedin_profile_url(url: str) -> bool:
    return bool(clean_linkedin_profile_url(url))


def apply_linkedin_profile_overrides(company: dict, profiles: list[dict]) -> dict:
    company_name = clean_text(company.get("name", "")).lower()
    matches = [
        profile for profile in profiles
        if clean_text(profile.get("company", "")).lower() == company_name
        and is_linkedin_profile_url(profile.get("url", ""))
    ]
    if not matches:
        return company

    for search in company.get("linkedin_role_searches") or []:
        label = clean_text(search.get("label", "")).lower()
        for profile in matches:
            role = clean_text(profile.get("role", "")).lower()
            if label and role and (label in role or role in label):
                search["name"] = profile.get("name", "")
                search["role"] = profile.get("role", search.get("label", ""))
                search["url"] = clean_linkedin_profile_url(profile.get("url", ""))
                search["direct_url"] = search["url"]
                break

    existing_people = {
        (clean_text(person.get("name", "")).lower(), clean_text(person.get("role", "")).lower())
        for person in company.get("target_people") or []
    }
    for profile in matches:
        key = (clean_text(profile.get("name", "")).lower(), clean_text(profile.get("role", "")).lower())
        if key in existing_people:
            continue
        company.setdefault("target_people", []).append({
            "name": profile.get("name", ""),
            "role": profile.get("role", ""),
            "url": clean_linkedin_profile_url(profile.get("url", "")),
            "source_url": "data/linkedin_profiles.json",
        })
        existing_people.add(key)
    return company


def normalize_role(role: str) -> str:
    role = clean_text(role)
    role = re.sub(r"\bCPO\b", "Chief Product Officer", role, flags=re.I)
    role = re.sub(r"\bCEO\b", "CEO", role, flags=re.I)
    role = re.sub(r"Co Founder|Cofounder", "Co-founder", role, flags=re.I)
    return role


def is_likely_person_name(name: str) -> bool:
    words = clean_text(name).split()
    if len(words) < 2 or len(words) > 4:
        return False
    bad_words = {"and", "or", "at", "the", "a", "an", "its", "their", "our", "his", "her"}
    if any(word.lower().strip(".,") in bad_words for word in words):
        return False
    return all(re.match(r"^[A-Z][A-Za-z'’-]+\.?$", word) for word in words)


def extract_target_people(text: str, source_url: str = "") -> list[dict]:
    if not text or not TARGET_ROLE_RE.search(text):
        return []
    people = []
    seen = set()
    for pattern, name_group, role_group in [
        (NAME_BEFORE_ROLE_RE, 1, 2),
        (ROLE_BEFORE_NAME_RE, 2, 1),
    ]:
        for match in pattern.finditer(text):
            name = clean_text(match.group(name_group))
            role = normalize_role(match.group(role_group))
            if not is_likely_person_name(name):
                continue
            key = (name.lower(), role.lower())
            if key in seen:
                continue
            seen.add(key)
            people.append({
                "name": name,
                "role": role,
                "source_url": source_url,
            })
    return people[:8]


def add_target_people(company: dict, source_text: str = "") -> dict:
    people = extract_target_people(
        source_text or company.get("description", ""),
        company.get("source_url", ""),
    )
    for person in people:
        person.update(person_linkedin_searches(person.get("name", ""), company.get("name", "")))
    company["target_people"] = people
    return company


def fetch_page_summary(url: str) -> str:
    try:
        html = fetch_text(url)
    except Exception:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for selector in [
        {"property": "og:description"},
        {"name": "description"},
        {"property": "twitter:description"},
    ]:
        tag = soup.find("meta", attrs=selector)
        if tag and tag.get("content"):
            return clean_text(tag["content"])
    title = soup.find("title")
    return clean_text(title.get_text(" ", strip=True)) if title else ""


def fetch_page_text(url: str) -> str:
    try:
        html = fetch_text(url)
    except Exception:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "form"]):
        tag.decompose()
    return clean_text(soup.get_text(" ", strip=True))


def normalize_amount(value: str) -> str:
    raw = clean_text(value)
    raw = re.sub(r"\$\s+", "$", raw)
    raw = re.sub(r"[\s-]+", "", raw)
    raw = re.sub(r"million", "M", raw, flags=re.I)
    raw = re.sub(r"billion", "B", raw, flags=re.I)
    return raw


def extract_amount(text: str) -> str:
    match = AMOUNT_RE.search(text or "")
    return normalize_amount(match.group(0)) if match else ""


def extract_round(text: str) -> str:
    for label, pattern in ROUND_PATTERNS:
        if pattern.search(text or ""):
            return label
    return ""


def classify_stage(round_name: str) -> str | None:
    value = (round_name or "").lower()
    if "seed" in value:
        return "Seed"
    if "series a" in value:
        return "Series A"
    if "series b" in value:
        return "Series B"
    if "series c" in value:
        return "Series C"
    return None


def infer_industry(text: str) -> str:
    lower = (text or "").lower()
    if any(term in lower for term in ["fintech", "wealth", "bank", "payments", "financial", "ria", "insurance"]):
        return "Fintech"
    if any(term in lower for term in ["consumer", "retail", "food", "music", "gaming", "beverage", "tea", "liquor", "store", "brand"]):
        return "Consumer"
    return "Tech"


def resolve_framer_value(data: list, value):
    if isinstance(value, int) and 0 <= value < len(data):
        return resolve_framer_value(data, data[value])
    if isinstance(value, dict) and "value" in value:
        ref = value["value"]
        if isinstance(ref, int) and 0 <= ref < len(data):
            return resolve_framer_value(data, data[ref])
    return value


def startup_gallery_records(html: str, days: int = 2) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    records = []
    for script in soup.find_all("script"):
        text = script.get_text() or ""
        if '"EXtHbUF_V.Hz5ybQT2W"' not in text:
            continue
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            continue

        for item in data:
            if not isinstance(item, dict):
                continue
            required = {
                "EXtHbUF_V.Hz5ybQT2W",
                "JcWSyTCLL",
                "IBYUGGBzg",
                "XuwjYFc1x",
                "esRzsd7vq",
            }
            if not required.issubset(item):
                continue

            name = resolve_framer_value(data, item["EXtHbUF_V.Hz5ybQT2W"])
            slug = resolve_framer_value(data, item["JcWSyTCLL"])
            amount = resolve_framer_value(data, item["IBYUGGBzg"])
            announced = resolve_framer_value(data, item["XuwjYFc1x"])
            source_url = resolve_framer_value(data, item["esRzsd7vq"])

            if not isinstance(name, str) or not isinstance(slug, str):
                continue
            round_name = extract_round(slug)
            stage = classify_stage(round_name)
            if not stage:
                continue

            source_url = source_url if isinstance(source_url, str) else "https://startups.gallery/news"
            announced_date = parse_iso_date(announced)
            fallback_description = f"{name} {slug.replace('-', ' ')}."
            description = fallback_description
            recent = False
            try:
                recent = date.fromisoformat(announced_date) >= date.today() - timedelta(days=days)
            except ValueError:
                pass
            article_text = ""
            if recent:
                description = fetch_page_summary(source_url) or fallback_description
                article_text = fetch_page_text(source_url) if source_url else ""
            record = {
                "name": name,
                "city": "",
                "state_province": "",
                "industry": "Tech",
                "funding_round": round_name,
                "funding_amount": amount if isinstance(amount, str) else "",
                "new_valuation": None,
                "employees": None,
                "executives": [],
                "lead_investors": [],
                "description": description,
                "announced_date": announced_date,
                "source_name": "Startup Gallery",
                "source_url": source_url,
                "_stage": stage,
                "_article_text": article_text,
            }
            records.append(add_target_people(add_search_links(record), article_text or description))
    return records


def parse_iso_date(value) -> str:
    if not isinstance(value, str):
        return date.today().isoformat()
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return date.today().isoformat()


def parse_vcnews(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    records = []
    seen_urls = set()
    for link in soup.select("a[href*='/venture-capital-funding/']"):
        heading = clean_text(link.get_text(" ", strip=True))
        # Every item under /venture-capital-funding/ is a funding story, so a
        # dollar amount anywhere in the headline qualifies it even when the
        # verb is unusual ("Emerges With $12M", "Receives $34M Series A").
        if not heading or not (FUNDING_VERBS_RE.search(heading) or extract_amount(heading)):
            continue
        url = urljoin("https://vcnewsdaily.com/", link.get("href"))
        if url in seen_urls:
            continue
        seen_urls.add(url)

        container = link.find_parent()
        paragraph = None
        search_node = container
        for _ in range(4):
            if not search_node:
                break
            paragraph = search_node.find("p")
            if paragraph:
                break
            search_node = search_node.parent
        description = clean_text(paragraph.get_text(" ", strip=True)) if paragraph else heading

        company = extract_company_from_vcnews(heading, description)
        round_name = extract_round(f"{heading} {description}")
        amount = extract_amount(f"{heading} {description}")
        city, state = extract_city_state(description)
        stage = classify_stage(round_name)
        # Headlines like "Etched Scores $300 Million Funding" name no round;
        # keep them on the amount alone and let LLM extraction classify the
        # stage from the article body (same rule as the RSS parsers).
        if not stage and not amount:
            continue

        article_text = fetch_page_text(url) or description
        record = {
            "name": company,
            "city": city,
            "state_province": state,
            "industry": infer_industry(description),
            "funding_round": round_name,
            "funding_amount": amount,
            "new_valuation": extract_valuation(description),
            "employees": None,
            "executives": [],
            "lead_investors": extract_investors(description),
            "description": description,
            # The article page carries the real publication date; the site
            # lists items for several days back, so defaulting to today would
            # misdate everything when LLM extraction is off.
            "announced_date": extract_vcnews_date(article_text),
            "source_name": "VC News Daily",
            "source_url": url,
            "_stage": stage,
            "_article_text": article_text,
        }
        records.append(add_target_people(add_search_links(record), article_text))
    return records


VCNEWS_DATE_RE = re.compile(r"Back to Home\s+(\d{4}-\d{2}-\d{2})")


def extract_vcnews_date(article_text: str) -> str:
    """Publication date printed on a VC News Daily article page."""
    match = VCNEWS_DATE_RE.search(article_text or "")
    if match:
        try:
            return date.fromisoformat(match.group(1)).isoformat()
        except ValueError:
            pass
    return date.today().isoformat()


def extract_company_from_vcnews(heading: str, description: str) -> str:
    title = clean_text(heading)
    title = re.sub(
        r"\s+(Raises|Raised|Lands|Landed|Scores|Scored|Banks|Banked|Grabs|Grabbed|Nabs|Nabbed|"
        r"Closes|Closed|Inks|Inked|Snares|Snared|Secures|Secured|Pulls In|Announces|Completes|"
        r"Scoops Up|Receives|Received|Bags|Bagged|Reaches|Reached|Emerges|Emerged|Launches|Launched|"
        r"Adds|Added|Picks Up|Hauls In|Collects|Wins).*$",
        "", title, flags=re.I)
    if title and len(title) <= 80:
        return title
    match = re.search(r"[A-Z]{2},\s+([^,]+),", description)
    return clean_text(match.group(1)) if match else title


def extract_city_state(text: str) -> tuple[str, str]:
    match = CITY_STATE_RE.search(text or "")
    if not match:
        return "", ""
    return clean_text(match.group(1).title()), match.group(2)


def extract_valuation(text: str) -> str | None:
    match = re.search(r"at a (\$\s?\d+(?:\.\d+)?\s?(?:million|billion|m|b)?) valuation", text or "", re.I)
    return normalize_amount(match.group(1)) if match else None


def extract_investors(text: str) -> list[str]:
    match = re.search(r"\bled by ([^.]+?)(?:\.|, with| and |$)", text or "", re.I)
    if not match:
        return []
    return [clean_text(match.group(1))[:80]]


def parse_crunchbase_feed(xml_text: str) -> list[dict]:
    root = ET.fromstring(xml_text)
    records = []
    for item in root.findall(".//item"):
        title = clean_text(item.findtext("title") or "")
        if ROUNDUP_TITLE_RE.search(title):
            continue
        link = clean_text(item.findtext("link") or "https://news.crunchbase.com/feed/")
        description_html = item.findtext("description") or ""
        description = clean_text(BeautifulSoup(description_html, "html.parser").get_text(" ", strip=True))
        published = parse_rss_date(item.findtext("pubDate"))
        combined = f"{title}. {description}"
        round_name = extract_round(combined)
        stage = classify_stage(round_name)
        amount = extract_amount(combined)
        if not stage and not (FUNDING_VERBS_RE.search(combined) and amount):
            continue
        company = extract_company_from_title(title)
        record = {
            "name": company,
            "city": "",
            "state_province": "",
            "industry": infer_industry(combined),
            "funding_round": round_name,
            "funding_amount": amount,
            "new_valuation": extract_valuation(combined),
            "employees": None,
            "executives": [],
            "lead_investors": [],
            "description": description or title,
            "announced_date": published,
            "source_name": "Crunchbase News",
            "source_url": link,
            "_stage": stage,
            "_article_text": combined,
        }
        records.append(add_target_people(add_search_links(record), combined))
    return records


def parse_rss_date(value: str | None) -> str:
    if not value:
        return date.today().isoformat()
    try:
        return parsedate_to_datetime(value).astimezone(timezone.utc).date().isoformat()
    except (TypeError, ValueError):
        return date.today().isoformat()


def extract_company_from_title(title: str) -> str:
    title = clean_text(title)
    title = re.sub(r"^Exclusive:\s*", "", title, flags=re.I)
    patterns = [
        r"^([^:]+?)\s+(?:Raises|Raised|Lands|Landed|Scores|Scored|Banks|Banked|Grabs|Grabbed|Nabs|Nabbed|Closes|Closed|Secures|Secured)",
        r"^([^:]+?):",
    ]
    for pattern in patterns:
        match = re.search(pattern, title, re.I)
        if match:
            return clean_text(match.group(1))[:80]
    return title[:80]


def parse_generic_rss(xml_text: str, source_name: str, days: int = 7) -> list[dict]:
    """Parse any funding-news RSS feed (BetaKit, Techcouver, FinSMEs, ...).
    Keeps items inside the lookback window whose title/summary mention a
    funding event and a Seed-Series C round, then fetches the article text
    for downstream LLM extraction."""
    root = ET.fromstring(xml_text)
    records = []
    cutoff = date.today() - timedelta(days=days)
    for item in root.findall(".//item"):
        title = clean_text(item.findtext("title") or "")
        link = clean_text(item.findtext("link") or "")
        if not title or not link:
            continue
        description_html = item.findtext("description") or ""
        description = clean_text(BeautifulSoup(description_html, "html.parser").get_text(" ", strip=True))
        published = parse_rss_date(item.findtext("pubDate"))
        try:
            if date.fromisoformat(published) < cutoff:
                continue
        except ValueError:
            pass
        combined = f"{title}. {description}"
        round_name = extract_round(combined)
        stage = classify_stage(round_name)
        amount = extract_amount(combined)
        # A named Seed-Series C round qualifies on its own (headlines like
        # "Float announces $85-million Series C round" use no funding verb).
        # Otherwise require a funding verb plus a dollar amount; LLM
        # extraction classifies the stage for round-less headlines.
        if not stage and not (FUNDING_VERBS_RE.search(combined) and amount):
            continue
        article_text = fetch_page_text(link) or combined
        record = {
            "name": extract_company_from_title(title),
            "city": "",
            "state_province": "",
            "industry": infer_industry(combined),
            "funding_round": round_name,
            "funding_amount": amount,
            "new_valuation": extract_valuation(combined),
            "employees": None,
            "executives": [],
            "lead_investors": extract_investors(article_text or combined),
            "description": description or title,
            "announced_date": published,
            "source_name": source_name,
            "source_url": link,
            "_stage": stage,
            "_article_text": article_text,
        }
        records.append(add_target_people(add_search_links(record), article_text))
    return records


def count_rss_items(xml_text: str) -> int:
    try:
        return len(ET.fromstring(xml_text).findall(".//item"))
    except ET.ParseError:
        return 0


def scrape_sources(source_sites: list[dict], days: int = 7) -> ScrapeResult:
    companies = []
    errors = []
    for site in source_sites:
        name = site.get("name", "")
        url = site.get("url", "")
        before = len(companies)
        items_seen = 0
        try:
            if "startups.gallery" in url:
                companies.extend(startup_gallery_records(fetch_text(url), days=days))
                items_seen = 1  # embedded JSON, not an item feed
            elif "vcnewsdaily.com" in url:
                html = fetch_text(url)
                items_seen = len(BeautifulSoup(html, "html.parser").select("a[href*='/venture-capital-funding/']"))
                companies.extend(parse_vcnews(html))
            elif "crunchbase.com" in url:
                xml_text = fetch_text("https://news.crunchbase.com/feed/")
                items_seen = count_rss_items(xml_text)
                companies.extend(parse_crunchbase_feed(xml_text))
            elif site.get("type") == "rss" or "/feed" in url:
                xml_text = fetch_text(url)
                items_seen = count_rss_items(xml_text)
                companies.extend(parse_generic_rss(xml_text, name or url, days=days))
            else:
                errors.append(f"{name or url}: no parser configured for this source")
        except Exception as exc:
            errors.append(f"{name or url}: {exc}")
        else:
            if len(companies) == before:
                # Distinguish "feed is broken" from "feed is fine, just no
                # funding news today" — the latter is normal for regional
                # outlets that mostly cover non-funding tech stories.
                if items_seen:
                    log.debug("%s: %d items fetched, none were funding stories", name or url, items_seen)
                else:
                    errors.append(f"{name or url}: fetched 0 items — site layout or feed may have changed")
        countries = site.get("countries") or []
        default_country = countries[0] if countries else ""
        for record in companies[before:]:
            record["_default_country"] = default_country
    return ScrapeResult(companies=companies, errors=errors)


def filter_recent(companies: list[dict], days: int = 2) -> list[dict]:
    cutoff = date.today() - timedelta(days=days)
    recent = []
    for company in companies:
        try:
            announced = date.fromisoformat(company.get("announced_date", ""))
        except ValueError:
            recent.append(company)
            continue
        if announced >= cutoff:
            recent.append(company)
    return recent


def group_by_stage(companies: list[dict], stages: list[str], stage_map: dict[str, str]) -> dict[str, list[dict]]:
    wanted = {stage_map[key] for key in stages}
    grouped = {stage_map[key]: [] for key in stages}
    for company in companies:
        stage = company.get("_stage") or classify_stage(company.get("funding_round", ""))
        if stage in wanted:
            grouped.setdefault(stage, []).append(company)
    return grouped
