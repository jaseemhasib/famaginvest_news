#!/usr/bin/env python3
"""
Unified Daily Advisor News + VC Funding Radar Brief.

1. Scrapes FA-Mag and InvestmentNews top sections (past 72h, deduplicated in seen_articles.json)
2. Appends US & Canada VC Funding Radar (Seed -> Series C, deduplicated in vc_data/)
3. Writes combined HTML report to reports/report_YYYY-MM-DD.html (+ reports/latest.html)
   and outreach CSVs (reports/funding_leads_{us|ca}_YYYY-MM-DD.csv)
4. Sends one combined inline-styled HTML morning email using SMTP_USER / SMTP_PASS / REPORT_EMAIL

Run:  python3 scraper.py
"""

import argparse
import json
import os
import re
import smtplib
import sys
import time
import html as htmllib
from datetime import date, datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "seen_articles.json"
REPORTS_DIR = BASE_DIR / "reports"


def load_local_env(env_path=None):
    """Load key=value pairs from local .env if present without overriding existing env vars."""
    path = Path(env_path) if env_path else (BASE_DIR / ".env")
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    )
}
TIMEOUT = 20
FETCH_DELAY = 1.5          # polite pause between article fetches
TOP_N_PER_SITE = 12        # how many links from the top of each homepage
SUMMARY_SENTENCES = 2
SUMMARY_MAX_CHARS = 280

# ---------------------------------------------------------------- relevance

RELEVANCE_TAGS = {
    "Wealth Advisors": [
        "advisor", "adviser", "ria", "wealth management", "broker-dealer",
        "wirehouse", "practice management", "aum", "client-facing",
        "financial planner", "wealth manager",
    ],
    "Retirement Spending": [
        "retirement", "decumulation", "retiree", "401(k)", "401k", "ira",
        "social security", "annuit", "withdrawal", "spend-down", "4% rule",
        "sequence-of-returns", "retirement income", "longevity", "pension",
    ],
    "AI Angle": [
        " ai ", "artificial intelligence", "machine learning", "chatgpt",
        "generative", "automation", "ai-powered", "ai tools", "llm",
        "ai search", "personalization",
    ],
}


def score_relevance(text):
    """Return (score, [tags]) for an article's combined title+body text."""
    padded = " " + text.lower() + " "
    tags, score = [], 0
    for tag, kws in RELEVANCE_TAGS.items():
        hits = sum(padded.count(kw) for kw in kws)
        if hits:
            tags.append(tag)
            score += hits
    return score, tags


# ---------------------------------------------------------------- name extraction

NON_NAME_WORDS = {
    "The", "A", "An", "In", "On", "At", "By", "For", "With", "From", "But",
    "And", "Or", "As", "If", "So", "It", "He", "She", "They", "We", "You",
    "His", "Her", "Their", "Its", "This", "That", "These", "Those", "There",
    "What", "When", "Where", "Why", "How", "Who", "Which", "While", "Not",
    "New", "Now", "Here", "More", "Most", "Some", "Many", "Both", "All",
    "January", "February", "March", "April", "May", "June", "July", "August",
    "September", "October", "November", "December", "Monday", "Tuesday",
    "Wednesday", "Thursday", "Friday", "Saturday", "Sunday",
    "Americans", "American", "America", "United", "States", "US", "U.S",
    "Wall", "Street", "Federal", "Reserve", "Congress", "Senate", "House",
    "Gen", "Baby", "Boomers", "Social", "Security", "Medicare", "Medicaid",
    "Roth", "Treasury", "Treasurys", "According", "Meanwhile", "However",
    "Despite", "Although", "Still", "Yet", "Also", "Then", "After", "Before",
    "Over", "Under", "About", "Read", "Related", "Subscribe", "Sign",
    "CEO", "CFO", "COO", "CIO", "President", "Founder", "Chief", "Chairman",
    "Director", "Managing", "Senior", "Principal", "Executive", "Officer",
}

GENERIC_FIRM_PHRASES = {
    "Financial Advisor", "Financial Advisors", "Financial Adviser",
    "Financial Advisers", "Wealth Advisors", "Wealth Advisers",
    "Wealth Management", "Financial Planning", "Wealth Manager",
    "Asset Management", "Investment Management", "Registered Investment",
    "Financial Industry Regulatory",
}

FIRM_KEYWORDS = re.compile(
    r"(Advisors|Advisory|Advisers|Wealth|Capital|Financial|Securities|"
    r"Partners|Asset Management|Investments?|Bank|Group|Insurance|Planning|"
    r"Institute|Research|Associates|Management|Fund|Trust|Consulting|Lab)\b"
)

KNOWN_FIRMS = [
    "LPL", "Fidelity", "Vanguard", "Schwab", "Charles Schwab", "JPMorgan",
    "J.P. Morgan", "Morgan Stanley", "Merrill", "Merrill Lynch", "UBS",
    "Raymond James", "Edward Jones", "Goldman Sachs", "Wells Fargo",
    "BlackRock", "T. Rowe Price", "Ameriprise", "Northwestern Mutual",
    "Cerulli", "Kitces", "Envestnet", "Orion", "eMoney", "Osaic", "Cetera",
    "Commonwealth", "Stifel", "Rockefeller", "Sanctuary", "Mercer",
]

CAP_SEQ = re.compile(
    r"\b([A-Z][a-zA-Z'\-]+(?:\s+[A-Z]\.)?(?:\s+[A-Z][a-zA-Z'\-]+){1,2})\b"
)

PERSON_CONTEXT = re.compile(
    r"(?:said|says|told|added|noted|wrote|warned|argues?|explained|"
    r"according to)\s+([A-Z][a-zA-Z'\-]+(?:\s+[A-Z]\.)?\s+[A-Z][a-zA-Z'\-]+)"
    r"|([A-Z][a-zA-Z'\-]+(?:\s+[A-Z]\.)?\s+[A-Z][a-zA-Z'\-]+)\s*,\s*"
    r"(?:president|CEO|chief|founder|co-founder|head|director|partner|"
    r"advisor|adviser|analyst|strategist|planner|managing|senior|principal|"
    r"wealth|portfolio|author)"
)


def looks_like_person(candidate):
    words = candidate.split()
    if not 2 <= len(words) <= 3:
        return False
    if any(w.rstrip(".") in NON_NAME_WORDS for w in words):
        return False
    if FIRM_KEYWORDS.search(candidate):
        return False
    return True


def extract_entities(text):
    """Heuristic extraction of (people, firms) from article text."""
    people, firms = set(), set()

    for m in PERSON_CONTEXT.finditer(text):
        name = m.group(1) or m.group(2)
        if name and looks_like_person(name):
            people.add(name.strip())

    for m in CAP_SEQ.finditer(text):
        cand = m.group(1).strip()
        if (FIRM_KEYWORDS.search(cand)
                and cand.split()[0] not in NON_NAME_WORDS
                and cand not in GENERIC_FIRM_PHRASES
                and "-based" not in cand):
            firms.add(cand)
        elif looks_like_person(cand):
            if text.count(cand) >= 2:
                people.add(cand)

    for firm in KNOWN_FIRMS:
        if re.search(r"\b" + re.escape(firm) + r"\b", text):
            firms.add(firm)

    firms = {f for f in firms
             if not any(f != g and g in f for g in firms)} or firms
    people = {p for p in people if not any(p in f for f in firms)}
    return sorted(people), sorted(firms)


# ---------------------------------------------------------------- fetching

def get(url):
    resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    resp.raise_for_status()
    return resp.text


def top_links_famag(homepage_html):
    """FA-Mag: article links look like /news/<slug>-<id>.html"""
    soup = BeautifulSoup(homepage_html, "html.parser")
    links, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if re.match(r"^/news/.+-\d+\.html$", href):
            url = "https://www.fa-mag.com" + href
            title = a.get_text(strip=True)
            if url not in seen and len(title) > 15:
                seen.add(url)
                links.append((url, title))
        if len(links) >= TOP_N_PER_SITE:
            break
    return links


def top_links_investmentnews(homepage_html):
    """InvestmentNews: article links look like /<section>/<slug>/<numeric id>"""
    soup = BeautifulSoup(homepage_html, "html.parser")
    links, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = a["href"].split("?")[0]
        if re.match(r"^/[a-z0-9\-/]+/\d{5,}$", href):
            url = "https://www.investmentnews.com" + href
            title = a.get_text(strip=True)
            if url not in seen and len(title) > 15:
                seen.add(url)
                links.append((url, title))
        if len(links) >= TOP_N_PER_SITE:
            break
    return links


def clean_paragraphs(soup):
    """Substantive body paragraphs from an article page."""
    paras = []
    for p in soup.find_all("p"):
        text = p.get_text(" ", strip=True)
        if len(text) < 60:
            continue
        low = text.lower()
        if any(x in low for x in (
            "subscribe", "newsletter", "all rights reserved", "sign up",
            "click here", "cookie", "privacy policy", "free daily", "log in",
        )):
            continue
        paras.append(text)
    return paras


def summarize(paras, max_sentences=SUMMARY_SENTENCES, max_chars=SUMMARY_MAX_CHARS):
    """Extractive lede summary: concise first couple of sentences of the article body."""
    joined = " ".join(paras[:4])
    sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z“\"])", joined)
    text = " ".join(sentences[:max_sentences]).strip()
    if len(text) > max_chars:
        text = text[:max_chars].rsplit(" ", 1)[0].rstrip(" ,;:") + "..."
    return text


def parse_article(url, fallback_title, site):
    page = get(url)
    soup = BeautifulSoup(page, "html.parser")

    title, author, published = htmllib.unescape(fallback_title), "", ""
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if isinstance(item, dict) and item.get("@type") == "NewsArticle":
                title = htmllib.unescape(item.get("headline") or title)
                published = (item.get("datePublished") or "")[:10]
                a = item.get("author")
                if isinstance(a, dict):
                    author = a.get("name", "")
                elif isinstance(a, list) and a and isinstance(a[0], dict):
                    author = a[0].get("name", "")

    if not author and site == "FA-Mag":
        first_p = soup.find("p")
        if first_p:
            meta = first_p.get_text(strip=True)
            m = re.match(r"([A-Z][a-z]+ \d{1,2}, \d{4})\W+(.+)", meta)
            if m:
                published = published or m.group(1)
                author = m.group(2)

    paras = clean_paragraphs(soup)
    body_text = " ".join(paras)
    summary = summarize(paras)
    people, firms = extract_entities(title + ". " + body_text)
    score, tags = score_relevance(title + " " + body_text)

    return {
        "url": url,
        "title": title,
        "site": site,
        "author": author,
        "published": published,
        "summary": summary,
        "people": people,
        "firms": firms,
        "score": score,
        "tags": tags,
    }


# ---------------------------------------------------------------- date & freshness

def parse_pub_date(pub_str):
    if not pub_str:
        return None
    s = str(pub_str).strip()
    if len(s) >= 10 and re.match(r"^\d{4}-\d{2}-\d{2}", s):
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            pass
    for fmt in (
        "%B %d, %Y", "%b %d, %Y",
        "%B %d %Y", "%b %d %Y",
        "%d %B %Y", "%d %b %Y",
        "%Y/%m/%d", "%m/%d/%Y",
    ):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def is_within_72_hours(pub_str, ref_date_str):
    pub_d = parse_pub_date(pub_str)
    if not pub_d:
        return True
    ref_d = date.fromisoformat(ref_date_str)
    days_diff = (ref_d - pub_d).days
    return -1 <= days_diff <= 3


# ---------------------------------------------------------------- state

def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2))


# ---------------------------------------------------------------- report & VC helpers

CSS = """
:root { --bg:#f6f7f9; --card:#ffffff; --ink:#1a2233; --muted:#5b6575;
        --accent:#0f5fd7; --line:#e3e7ee; --hl:#fff8e6; --hlline:#f0d998; }
* { box-sizing:border-box; }
body { margin:0; font-family:-apple-system,'Segoe UI',Roboto,Helvetica,Arial,
       sans-serif; background:var(--bg); color:var(--ink); line-height:1.55; }
.wrap { max-width:860px; margin:0 auto; padding:32px 20px 64px; }
h1 { font-size:26px; margin:0 0 4px; }
.sub { color:var(--muted); margin-bottom:28px; font-size:14px; }
h2.part { font-size:20px; margin:44px 0 6px; padding-top:24px;
          border-top:3px solid var(--accent); color:var(--ink); }
h2.site { font-size:15px; text-transform:uppercase; letter-spacing:.08em;
          color:var(--muted); border-bottom:2px solid var(--line);
          padding-bottom:6px; margin:32px 0 16px; }
.card { background:var(--card); border:1px solid var(--line);
        border-radius:10px; padding:18px 20px; margin-bottom:16px; }
.card.hot { background:var(--hl); border-color:var(--hlline); }
.card h3 { margin:0 0 6px; font-size:17px; }
.card h3 a { color:var(--ink); text-decoration:none; }
.card h3 a:hover { color:var(--accent); text-decoration:underline; }
.meta { font-size:12.5px; color:var(--muted); margin-bottom:10px; }
.tags { margin:0 0 10px; }
.tag { display:inline-block; font-size:11px; font-weight:600; padding:2px 9px;
       border-radius:999px; margin-right:6px; letter-spacing:.02em; }
.tag.wealth { background:#e3efff; color:#0f4fb0; }
.tag.retire { background:#e6f6ea; color:#186a33; }
.tag.ai     { background:#f3e8ff; color:#6b21a8; }
.tag.stage  { background:#e0f2fe; color:#0369a1; }
.tag.amount { background:#dcfce7; color:#15803d; }
.tag.score  { background:#fef3c7; color:#92400e; }
.summary { font-size:14.5px; margin:0 0 12px; }
.ents { font-size:12.5px; color:var(--muted); }
.ents b { color:var(--ink); font-weight:600; }
.chip { display:inline-block; background:#eef1f5; border-radius:6px;
        padding:1px 8px; margin:2px 4px 2px 0; color:#333c4d; text-decoration:none; }
a.chip:hover { text-decoration:underline; color:var(--accent); }
.readlink { font-size:13px; font-weight:600; color:var(--accent);
            text-decoration:none; margin-right:14px; }
.readlink:hover { text-decoration:underline; }
.empty { color:var(--muted); font-style:italic; padding:8px 2px; }
.pitchnote { font-size:12px; color:#8a6d1a; font-weight:600; margin-top:8px; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#12161d; --card:#1b212b; --ink:#e6eaf1; --muted:#94a0b2;
          --accent:#6ea8ff; --line:#2a3240; --hl:#2a2617; --hlline:#5c4d1e; }
  .tag.wealth { background:#173254; color:#8ab8ff; }
  .tag.retire { background:#16351f; color:#7fd497; }
  .tag.ai     { background:#341b4d; color:#cba1f2; }
  .tag.stage  { background:#0c4a6e; color:#7dd3fc; }
  .tag.amount { background:#14532d; color:#86efac; }
  .tag.score  { background:#451a03; color:#fcd34d; }
  .chip { background:#242c38; color:#c3ccd9; }
  .pitchnote { color:#d9b64a; }
}
"""

TAG_CLASS = {"Wealth Advisors": "wealth", "Retirement Spending": "retire",
             "AI Angle": "ai"}


def esc(s):
    return htmllib.escape(str(s or ""))


def vc_total_deals(vc_results):
    if not vc_results:
        return 0
    return sum(len(c.get("companies") or []) for c in (vc_results.get("countries") or {}).values())


def vc_location(co):
    city = (co.get("city") or "").strip()
    st = (co.get("state_province") or "").strip()
    if city and st:
        return f"{city}, {st}"
    return city or st or "Location N/A"


def vc_fit_label(score):
    s = int(score or 0)
    if s >= 75:
        return f"{s}/100 · Strong fit"
    if s >= 55:
        return f"{s}/100 · Good fit"
    return f"{s}/100"


def render_card(art):
    hot = len(art["tags"]) >= 2
    tags_html = "".join(
        f'<span class="tag {TAG_CLASS[t]}">{esc(t)}</span>' for t in art["tags"]
    )
    meta_bits = [b for b in (art["published"], art["author"]) if b]
    ents = ""
    if art["people"]:
        ents += "<div><b>People:</b> " + "".join(
            f'<span class="chip">{esc(p)}</span>' for p in art["people"]) + "</div>"
    if art["firms"]:
        ents += "<div><b>Firms:</b> " + "".join(
            f'<span class="chip">{esc(f)}</span>' for f in art["firms"]) + "</div>"
    pitch = ('<div class="pitchnote">&#9733; Strong pitch fit &mdash; touches '
             'multiple focus areas</div>') if hot else ""
    return f"""
<div class="card{' hot' if hot else ''}">
  <h3><a href="{esc(art['url'])}" target="_blank">{esc(art['title'])}</a></h3>
  <div class="meta">{esc(' · '.join(meta_bits))}</div>
  <div class="tags">{tags_html}</div>
  <p class="summary">{esc(art['summary'])}</p>
  <div class="ents">{ents}</div>
  {pitch}
  <div style="margin-top:10px"><a class="readlink" href="{esc(art['url'])}"
     target="_blank">Read full article &rarr;</a></div>
</div>"""


def render_vc_card(co):
    score = int(co.get("_score") or 0)
    hot = score >= 70
    stage = co.get("funding_round") or co.get("_stage") or "Seed"
    amount = co.get("funding_amount") or "Undisclosed"
    industry = co.get("industry") or "Tech"
    primary_url = co.get("website_url") or co.get("source_url") or "#"

    meta_bits = [
        vc_location(co),
        industry,
        co.get("announced_date") or "",
        co.get("source_name") or "",
    ]
    meta_str = " · ".join(b for b in meta_bits if b)

    pills = (
        f'<span class="tag stage">{esc(stage)}</span>'
        f'<span class="tag amount">{esc(amount)}</span>'
        f'<span class="tag score">{esc(vc_fit_label(score))}</span>'
    )

    ents = ""
    people = co.get("target_people") or []
    if people:
        p_chips = []
        for p in people[:4]:
            label = f"{p.get('name', '')} ({p.get('role', '')})".replace(" ()", "").strip()
            p_url = p.get("url") or p.get("search_url")
            if p_url:
                p_chips.append(f'<a class="chip" href="{esc(p_url)}" target="_blank">{esc(label)}</a>')
            elif label:
                p_chips.append(f'<span class="chip">{esc(label)}</span>')
        if p_chips:
            ents += "<div><b>Decision Makers:</b> " + "".join(p_chips) + "</div>"

    investors = co.get("lead_investors") or []
    if investors:
        ents += "<div><b>Lead Investors:</b> " + "".join(
            f'<span class="chip">{esc(inv)}</span>' for inv in investors[:3]
        ) + "</div>"

    signals = co.get("_signals") or []
    if signals:
        ents += "<div><b>Signals:</b> " + "".join(
            f'<span class="chip">{esc(sig)}</span>' for sig in signals[:4]
        ) + "</div>"

    action_links = []
    if co.get("source_url"):
        action_links.append(
            f'<a class="readlink" href="{esc(co["source_url"])}" target="_blank">Source ({esc(co.get("source_name") or "Article")}) &rarr;</a>'
        )
    if co.get("website_url") or co.get("website_search_url"):
        w_url = co.get("website_url") or co.get("website_search_url")
        action_links.append(f'<a class="readlink" href="{esc(w_url)}" target="_blank">Website</a>')
    if co.get("linkedin_company_search_url"):
        action_links.append(
            f'<a class="readlink" href="{esc(co["linkedin_company_search_url"])}" target="_blank">LinkedIn Company</a>'
        )

    blurb = " ".join((co.get("description") or "").replace("Read More...", "").split())
    return f"""
<div class="card{' hot' if hot else ''}">
  <h3><a href="{esc(primary_url)}" target="_blank">{esc(co.get('name') or 'Startup')}</a></h3>
  <div class="meta">{esc(meta_str)}</div>
  <div class="tags">{pills}</div>
  <p class="summary">{esc(blurb or 'No summary available.')}</p>
  <div class="ents">{ents}</div>
  <div style="margin-top:10px">{''.join(action_links)}</div>
</div>"""


def render_vc_report_sections(vc_results):
    if not vc_results or not vc_results.get("countries"):
        return ""
    countries = vc_results["countries"]
    total = vc_total_deals(vc_results)
    provider = vc_results.get("provider", "regex-only")
    html = (
        f'<h2 class="part">VC Funding Radar &mdash; Seed to Series C</h2>'
        f'<div class="sub" style="margin-bottom:18px">{total} newly funded US &amp; Canadian startups '
        f'(extraction: {esc(provider)})</div>'
    )
    labels = [("us", "United States Funding (Seed – Series C)"), ("ca", "Canada Funding (Seed – Series C)")]
    for code, heading in labels:
        cdata = countries.get(code)
        if not cdata:
            continue
        cos = cdata.get("companies") or []
        body = "".join(render_vc_card(c) for c in cos) if cos else (
            '<div class="empty">No new deduplicated funding rounds in this window.</div>'
        )
        html += f'<h2 class="site">{heading} &mdash; {len(cos)} new</h2>{body}'
    return html


def render_report(articles, run_date, checked_count, vc_results=None):
    by_site = {}
    for a in articles:
        by_site.setdefault(a["site"], []).append(a)
    for arts in by_site.values():
        arts.sort(key=lambda a: (-len(a["tags"]), -a["score"]))

    sections = ""
    for site in ("FA-Mag", "InvestmentNews"):
        arts = by_site.get(site, [])
        body = "".join(render_card(a) for a in arts) if arts else \
            '<div class="empty">No new articles within the past 72 hours since last run.</div>'
        sections += f'<h2 class="site">{site} &mdash; {len(arts)} new</h2>{body}'

    vc_html = render_vc_report_sections(vc_results)
    vc_count = vc_total_deals(vc_results)
    vc_sub = f" &middot; {vc_count} new VC-funded startups" if vc_results else ""

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Advisor &amp; VC Brief &mdash; {run_date}</title>
<style>{CSS}</style></head><body><div class="wrap">
<h1>Advisor News &amp; VC Funding Brief</h1>
<div class="sub">{run_date} &middot; {len(articles)} fresh advisor news (past 72h) of {checked_count}
checked{vc_sub} &middot; focus: wealth advisors, retirement spending, AI &amp; newly funded startups</div>
{sections}
{vc_html}
</div></body></html>"""


# ---------------------------------------------------------------- email

EMAIL_TAG_STYLES = {
    "Wealth Advisors": "background:#e3efff;color:#0f4fb0;",
    "Retirement Spending": "background:#e6f6ea;color:#186a33;",
    "AI Angle": "background:#f3e8ff;color:#6b21a8;",
}


def render_email_card(art):
    hot = len(art["tags"]) >= 2
    card_bg = "#fff8e6" if hot else "#ffffff"
    card_border = "#f0d998" if hot else "#e3e7ee"
    tags_html = "".join(
        f'<span style="display:inline-block;font-size:11px;font-weight:600;'
        f'padding:2px 9px;border-radius:999px;margin-right:6px;'
        f'{EMAIL_TAG_STYLES.get(t, "background:#eef1f5;color:#333c4d;")}">{esc(t)}</span>'
        for t in art["tags"]
    )
    meta_bits = [b for b in (art["published"], art["author"]) if b]
    ents = ""
    if art["people"]:
        chips = "".join(
            f'<span style="display:inline-block;background:#eef1f5;border-radius:6px;'
            f'padding:1px 8px;margin:2px 4px 2px 0;color:#333c4d;">{esc(p)}</span>'
            for p in art["people"]
        )
        ents += f'<div style="margin-top:4px;"><b style="color:#1a2233;">People:</b> {chips}</div>'
    if art["firms"]:
        chips = "".join(
            f'<span style="display:inline-block;background:#eef1f5;border-radius:6px;'
            f'padding:1px 8px;margin:2px 4px 2px 0;color:#333c4d;">{esc(f)}</span>'
            for f in art["firms"]
        )
        ents += f'<div style="margin-top:4px;"><b style="color:#1a2233;">Firms:</b> {chips}</div>'
    pitch = (
        '<div style="font-size:12px;color:#8a6d1a;font-weight:600;margin-top:8px;">'
        '&#9733; Strong pitch fit &mdash; touches multiple focus areas</div>'
    ) if hot else ""

    return f"""
<div style="background:{card_bg};border:1px solid {card_border};border-radius:10px;padding:18px 20px;margin-bottom:16px;">
  <h3 style="margin:0 0 6px;font-size:17px;line-height:1.35;">
    <a href="{esc(art['url'])}" style="color:#1a2233;text-decoration:none;">{esc(art['title'])}</a>
  </h3>
  <div style="font-size:12.5px;color:#5b6575;margin-bottom:10px;">{esc(' · '.join(meta_bits))}</div>
  <div style="margin:0 0 10px;">{tags_html}</div>
  <p style="font-size:14.5px;line-height:1.55;color:#1a2233;margin:0 0 12px;">{esc(art['summary'])}</p>
  <div style="font-size:12.5px;color:#5b6575;">{ents}</div>
  {pitch}
  <div style="margin-top:10px;">
    <a href="{esc(art['url'])}" style="font-size:13px;font-weight:600;color:#0f5fd7;text-decoration:none;">Read full article &rarr;</a>
  </div>
</div>"""


def render_email_vc_card(co):
    score = int(co.get("_score") or 0)
    hot = score >= 70
    card_bg = "#fff8e6" if hot else "#ffffff"
    card_border = "#f0d998" if hot else "#e3e7ee"
    stage = co.get("funding_round") or co.get("_stage") or "Seed"
    amount = co.get("funding_amount") or "Undisclosed"
    industry = co.get("industry") or "Tech"
    primary_url = co.get("website_url") or co.get("source_url") or "#"

    meta_bits = [
        vc_location(co),
        industry,
        co.get("announced_date") or "",
        co.get("source_name") or "",
    ]
    meta_str = " · ".join(b for b in meta_bits if b)

    pills = (
        f'<span style="display:inline-block;font-size:11px;font-weight:600;padding:2px 9px;'
        f'border-radius:999px;margin-right:6px;background:#e0f2fe;color:#0369a1;">{esc(stage)}</span>'
        f'<span style="display:inline-block;font-size:11px;font-weight:600;padding:2px 9px;'
        f'border-radius:999px;margin-right:6px;background:#dcfce7;color:#15803d;">{esc(amount)}</span>'
        f'<span style="display:inline-block;font-size:11px;font-weight:600;padding:2px 9px;'
        f'border-radius:999px;margin-right:6px;background:#fef3c7;color:#92400e;">{esc(vc_fit_label(score))}</span>'
    )

    ents = ""
    people = co.get("target_people") or []
    if people:
        p_chips = []
        for p in people[:4]:
            label = f"{p.get('name', '')} ({p.get('role', '')})".replace(" ()", "").strip()
            p_url = p.get("url") or p.get("search_url")
            if p_url:
                p_chips.append(
                    f'<a href="{esc(p_url)}" style="display:inline-block;background:#eef1f5;border-radius:6px;'
                    f'padding:1px 8px;margin:2px 4px 2px 0;color:#0f4fb0;text-decoration:none;">{esc(label)}</a>'
                )
            elif label:
                p_chips.append(
                    f'<span style="display:inline-block;background:#eef1f5;border-radius:6px;'
                    f'padding:1px 8px;margin:2px 4px 2px 0;color:#333c4d;">{esc(label)}</span>'
                )
        if p_chips:
            ents += f'<div style="margin-top:4px;"><b style="color:#1a2233;">Decision Makers:</b> {"".join(p_chips)}</div>'

    investors = co.get("lead_investors") or []
    if investors:
        chips = "".join(
            f'<span style="display:inline-block;background:#eef1f5;border-radius:6px;'
            f'padding:1px 8px;margin:2px 4px 2px 0;color:#333c4d;">{esc(inv)}</span>'
            for inv in investors[:3]
        )
        ents += f'<div style="margin-top:4px;"><b style="color:#1a2233;">Investors:</b> {chips}</div>'

    action_links = []
    if co.get("source_url"):
        action_links.append(
            f'<a href="{esc(co["source_url"])}" style="font-size:13px;font-weight:600;color:#0f5fd7;'
            f'text-decoration:none;margin-right:14px;">Source ({esc(co.get("source_name") or "Article")}) &rarr;</a>'
        )
    if co.get("website_url") or co.get("website_search_url"):
        w_url = co.get("website_url") or co.get("website_search_url")
        action_links.append(
            f'<a href="{esc(w_url)}" style="font-size:13px;font-weight:600;color:#0f5fd7;'
            f'text-decoration:none;margin-right:14px;">Website</a>'
        )
    if co.get("linkedin_company_search_url"):
        action_links.append(
            f'<a href="{esc(co["linkedin_company_search_url"])}" style="font-size:13px;font-weight:600;'
            f'color:#0f5fd7;text-decoration:none;margin-right:14px;">LinkedIn Company</a>'
        )

    blurb = " ".join((co.get("description") or "").replace("Read More...", "").split())
    return f"""
<div style="background:{card_bg};border:1px solid {card_border};border-radius:10px;padding:18px 20px;margin-bottom:16px;">
  <h3 style="margin:0 0 6px;font-size:17px;line-height:1.35;">
    <a href="{esc(primary_url)}" style="color:#1a2233;text-decoration:none;">{esc(co.get('name') or 'Startup')}</a>
  </h3>
  <div style="font-size:12.5px;color:#5b6575;margin-bottom:10px;">{esc(meta_str)}</div>
  <div style="margin:0 0 10px;">{pills}</div>
  <p style="font-size:14.5px;line-height:1.55;color:#1a2233;margin:0 0 12px;">{esc(blurb or 'No summary available.')}</p>
  <div style="font-size:12.5px;color:#5b6575;">{ents}</div>
  <div style="margin-top:10px;">{''.join(action_links)}</div>
</div>"""


def render_email_vc_sections(vc_results):
    if not vc_results or not vc_results.get("countries"):
        return ""
    countries = vc_results["countries"]
    total = vc_total_deals(vc_results)
    html = (
        f'<div style="margin-top:38px;padding-top:22px;border-top:3px solid #0f5fd7;">'
        f'<h2 style="font-size:20px;margin:0 0 4px;color:#1a2233;">VC Funding Radar &mdash; Seed to Series C</h2>'
        f'<div style="color:#5b6575;font-size:13px;margin-bottom:16px;">'
        f'{total} newly funded US &amp; Canadian startups</div>'
    )
    labels = [("us", "United States Funding (Seed – Series C)"), ("ca", "Canada Funding (Seed – Series C)")]
    for code, heading in labels:
        cdata = countries.get(code)
        if not cdata:
            continue
        cos = cdata.get("companies") or []
        if cos:
            body = "".join(render_email_vc_card(c) for c in cos)
        else:
            body = (
                '<div style="color:#5b6575;font-style:italic;padding:8px 2px;">'
                'No new deduplicated funding rounds in this window.</div>'
            )
        html += (
            f'<h3 style="font-size:14px;text-transform:uppercase;letter-spacing:.08em;'
            f'color:#5b6575;border-bottom:2px solid #e3e7ee;padding-bottom:6px;margin:24px 0 14px;">'
            f'{heading} &mdash; {len(cos)} new</h3>{body}'
        )
    html += "</div>"
    return html


def render_email_html(articles, run_date, checked_count, vc_results=None):
    """Inline-styled HTML email body compatible with Gmail, Apple Mail, and Outlook."""
    by_site = {}
    for a in articles:
        by_site.setdefault(a["site"], []).append(a)
    for arts in by_site.values():
        arts.sort(key=lambda a: (-len(a["tags"]), -a["score"]))

    sections = ""
    for site in ("FA-Mag", "InvestmentNews"):
        arts = by_site.get(site, [])
        if arts:
            body = "".join(render_email_card(a) for a in arts)
        else:
            body = (
                '<div style="color:#5b6575;font-style:italic;padding:8px 2px;">'
                'No new articles within the past 72 hours since last run.</div>'
            )
        sections += (
            f'<h2 style="font-size:14px;text-transform:uppercase;letter-spacing:.08em;'
            f'color:#5b6575;border-bottom:2px solid #e3e7ee;padding-bottom:6px;margin:28px 0 14px;">'
            f'{site} &mdash; {len(arts)} new</h2>{body}'
        )

    vc_html = render_email_vc_sections(vc_results)
    vc_count = vc_total_deals(vc_results)
    vc_sub = f" &middot; {vc_count} new VC-funded startups" if vc_results else ""

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"></head>
<body style="margin:0;padding:0;background:#f6f7f9;font-family:-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#1a2233;">
  <div style="max-width:760px;margin:0 auto;padding:28px 18px 48px;">
    <h1 style="font-size:24px;margin:0 0 4px;color:#1a2233;">Advisor News &amp; VC Funding Brief</h1>
    <div style="color:#5b6575;margin-bottom:24px;font-size:13.5px;">
      {run_date} &middot; {len(articles)} fresh advisor news (past 72h) of {checked_count} checked{vc_sub}
    </div>
    {sections}
    {vc_html}
  </div>
</body></html>"""


def render_email_text(articles, run_date, checked_count, vc_results=None):
    vc_count = vc_total_deals(vc_results)
    lines = [
        f"Advisor News & VC Funding Brief — {run_date}",
        f"{len(articles)} fresh advisor news (past 72h) | {vc_count} newly funded startups",
        "",
        "=== PART 1: ADVISOR NEWS BRIEF ===",
    ]
    if not articles:
        lines.append("No new articles within the past 72 hours since last run.")
        lines.append("")
    else:
        sorted_arts = sorted(articles, key=lambda a: (a["site"], -len(a["tags"]), -a["score"]))
        for a in sorted_arts:
            star = "[STRONG FIT] " if len(a["tags"]) >= 2 else ""
            tags = ", ".join(a["tags"]) or "General"
            lines.append(f"{star}[{a['site']}] {a['title']}")
            lines.append(f"Tags: {tags} | Published: {a.get('published') or 'N/A'}")
            if a.get("summary"):
                lines.append(a["summary"])
            lines.append(f"Link: {a['url']}")
            lines.append("")

    if vc_results and vc_results.get("countries"):
        lines.append("=== PART 2: VC FUNDING RADAR (SEED - SERIES C) ===")
        for code, heading in (("us", "United States"), ("ca", "Canada")):
            cdata = vc_results["countries"].get(code)
            if not cdata:
                continue
            cos = cdata.get("companies") or []
            lines.append(f"--- {heading} ({len(cos)} new) ---")
            for co in cos:
                stage = co.get("funding_round") or co.get("_stage") or "Seed"
                amt = co.get("funding_amount") or "Undisclosed"
                score = co.get("_score", 0)
                lines.append(f"- {co.get('name')} ({stage}, {amt}) | Fit: {score}/100 | {vc_location(co)}")
                if co.get("description"):
                    lines.append(f"  {co['description']}")
                if co.get("source_url"):
                    lines.append(f"  Source: {co['source_url']}")
            lines.append("")
    return "\n".join(lines)


def send_daily_email(articles, run_date, checked_count, vc_results=None):
    """
    Send the combined daily brief via SMTP using environment variables / GitHub Secrets.
    Never logs email addresses or credentials so public Actions logs remain clean.
    """
    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_pass = os.getenv("SMTP_PASS", "").replace(" ", "").strip()
    raw_recipients = os.getenv("REPORT_EMAIL", "").strip() or smtp_user

    if not smtp_user or not smtp_pass:
        print("[email] SMTP_USER / SMTP_PASS not configured — skipping email send.")
        return False

    recipients = [r.strip() for r in re.split(r"[,;\s]+", raw_recipients) if r.strip()]
    if not recipients:
        print("[email] No recipient configured — skipping email send.")
        return False

    vc_count = vc_total_deals(vc_results)
    skip_empty = os.getenv("EMAIL_SKIP_EMPTY", "0").strip().lower() in ("1", "true", "yes")
    if skip_empty and not articles and vc_count == 0:
        print("[email] 0 fresh advisor articles and 0 VC deals with EMAIL_SKIP_EMPTY=1 — skipping email.")
        return False

    smtp_host = os.getenv("SMTP_HOST", "smtp.gmail.com").strip() or "smtp.gmail.com"
    smtp_port = int(os.getenv("SMTP_PORT", "465").strip() or "465")

    if vc_results and vc_results.get("countries"):
        us_n = len((vc_results["countries"].get("us") or {}).get("companies") or [])
        ca_n = len((vc_results["countries"].get("ca") or {}).get("companies") or [])
        subject = f"Advisor & VC Brief — {run_date} ({len(articles)} news · {us_n} US / {ca_n} CA startups)"
    else:
        hot_count = sum(1 for a in articles if len(a.get("tags", [])) >= 2)
        hot_suffix = f", {hot_count} strong fit" if hot_count else ""
        subject = f"Advisor News Brief — {run_date} ({len(articles)} new{hot_suffix})"

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = f"Advisor & VC Brief <{smtp_user}>"
    msg["To"] = ", ".join(recipients)
    msg.attach(MIMEText(render_email_text(articles, run_date, checked_count, vc_results), "plain", "utf-8"))
    msg.attach(MIMEText(render_email_html(articles, run_date, checked_count, vc_results), "html", "utf-8"))

    with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=30) as server:
        server.login(smtp_user, smtp_pass)
        server.sendmail(smtp_user, recipients, msg.as_string())

    print(
        f"[email] Combined brief sent successfully "
        f"({len(articles)} advisor articles, {vc_count} VC startups, {len(recipients)} recipient(s))."
    )
    return True


# ---------------------------------------------------------------- main

def main():
    parser = argparse.ArgumentParser(description="Scrape FA-Mag & InvestmentNews + US/CA VC Funding Radar.")
    parser.add_argument("--no-email", action="store_true", help="Skip SMTP email delivery even if credentials are set.")
    parser.add_argument("--no-vc", action="store_true", help="Skip the VC Funding Radar section.")
    parser.add_argument("--vc-countries", nargs="+", choices=["us", "ca"], default=["us", "ca"], help="VC countries to run.")
    parser.add_argument("--vc-dry-run", action="store_true", help="Run VC Radar without updating vc_data/ ledgers.")
    parser.add_argument("--no-llm-extract", action="store_true", help="Skip LLM article extraction in VC Radar.")
    parser.add_argument("--vc-days-back", type=int, default=None, help="Override VC lookback window in calendar days.")
    args = parser.parse_args()

    load_local_env()
    run_date = date.today().isoformat()
    state = load_state()
    REPORTS_DIR.mkdir(exist_ok=True)

    sites = [
        ("FA-Mag", "https://www.fa-mag.com/", top_links_famag),
        ("InvestmentNews", "https://www.investmentnews.com/", top_links_investmentnews),
    ]

    candidates = []
    for site, home_url, extractor in sites:
        try:
            links = extractor(get(home_url))
            print(f"[{site}] {len(links)} top-section links")
            candidates += [(site, url, title) for url, title in links]
        except Exception as e:
            print(f"[{site}] homepage fetch failed: {e}", file=sys.stderr)

    new_count = 0
    checked = len(candidates)
    for site, url, title in candidates:
        if url in state:
            continue
        try:
            print(f"  fetching: {title[:70]}")
            art = parse_article(url, title, site)
            art["first_seen"] = run_date
            state[url] = art
            if is_within_72_hours(art.get("published"), run_date):
                new_count += 1
            else:
                print(f"    -> Excluded from report (published {art.get('published')}, older than 72 hours)")
            time.sleep(FETCH_DELAY)
        except Exception as e:
            print(f"  FAILED {url}: {e}", file=sys.stderr)

    save_state(state)

    todays = [
        a for a in state.values()
        if a.get("first_seen") == run_date and is_within_72_hours(a.get("published"), run_date)
    ]

    vc_results = None
    if not args.no_vc:
        from vc_radar.runner import run_vc_radar
        vc_results = run_vc_radar(
            countries=tuple(args.vc_countries),
            run_date=run_date,
            dry_run=args.vc_dry_run,
            export_csv=True,
            no_llm_extract=args.no_llm_extract,
            days_back=args.vc_days_back,
        )
        (REPORTS_DIR / f"vc_summary_{run_date}.json").write_text(
            json.dumps(vc_results, indent=2, default=str), encoding="utf-8"
        )

    report_html = render_report(todays, run_date, checked, vc_results=vc_results)
    out = REPORTS_DIR / f"report_{run_date}.html"
    out.write_text(report_html, encoding="utf-8")
    (REPORTS_DIR / "latest.html").write_text(report_html, encoding="utf-8")

    print(
        f"\n{new_count} new fresh advisor articles ({len(todays)} total fresh today) "
        f"+ {vc_total_deals(vc_results)} new VC startups -> {out}"
    )

    if not args.no_email:
        try:
            send_daily_email(todays, run_date, checked, vc_results=vc_results)
        except Exception as exc:
            print(f"[email] Delivery failed ({type(exc).__name__}).", file=sys.stderr)
            raise

    return out


if __name__ == "__main__":
    main()
