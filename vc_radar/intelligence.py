#!/usr/bin/env python3
"""
Funding Radar — Intelligence Layer
Scores each company for advisory fit, generates exec-specific outreach.
Called by run_report.py after raw data is fetched and deduped.
"""

import logging
import os
from datetime import date

log = logging.getLogger("funding-radar.intel")

# ─── Scoring weights ──────────────────────────────────────────────────────────
# Adjust these to tune which companies surface at the top of your daily briefing.

INDUSTRY_SCORE = {
    "Fintech":              10,
    "Financial Services":   10,
    "AI":                    8,
    "Tech":                  6,
    "Consumer":              4,
    "Healthcare":            4,
}

STAGE_SCORE = {
    "Seed":     4,   # Early — may not have budget yet
    "Series A": 10,  # Prime: just got money, building infrastructure
    "Series B": 8,   # Growing fast, likely hiring compliance
    "Series C": 6,   # More mature, but bigger budget
}

# Keywords in description that signal ERISA / benefits / fiduciary pain
SIGNAL_KEYWORDS = [
    "payroll", "benefits", "401", "retirement", "pension", "hsa", "fsa",
    "fiduciary", "compliance", "erisa", "insurance", "wealth", "advisory",
    "investment", "asset management", "recordkeeping", "plan sponsor",
    "human resources", "hr ", "employees", "workforce", "compensation",
    "equity", "stock option", "esop",
]

# Keywords that suggest they probably DON'T need ERISA/fiduciary work
NEGATIVE_KEYWORDS = [
    "gaming", "video game", "cannabis", "crypto", "nft", "blockchain",
    "social media", "dating", "entertainment", "music streaming",
    "food delivery", "ride sharing", "e-commerce marketplace",
]

EXEC_TITLE_SCORE = {
    "cfo":      10,
    "chief financial": 10,
    "coo":       8,
    "chief operating": 8,
    "ceo":       7,
    "founder":   7,
    "president": 6,
    "vp finance":6,
    "vp of finance": 6,
    "head of finance": 5,
    "general counsel": 5,
    "chief people": 4,
    "chief hr": 4,
    "chro": 4,
    "controller": 5,
    "treasurer": 5,
}

# ─── Pain point templates by stage ───────────────────────────────────────────
# These are the likely problems a company has 30–90 days after a close.

STAGE_PAIN = {
    "Seed": (
        "just closed and is likely setting up foundational HR and payroll infrastructure. "
        "They probably don't have a formal benefits plan or 401(k) yet — this is the "
        "exact moment that decision gets made."
    ),
    "Series A": (
        "just closed a Series A and is in rapid hiring mode. New headcount means "
        "immediate pressure to stand up or upgrade a 401(k), benefits administration, "
        "and HR compliance — and their team is too focused on growth to get it right."
    ),
    "Series B": (
        "just raised a Series B and is scaling fast. At this stage, the informal "
        "benefits setup from early days is breaking down — they need real plan "
        "governance, fiduciary documentation, and someone who can handle ERISA "
        "compliance before the DOL notices."
    ),
    "Series C": (
        "just closed a Series C. At this valuation, executive compensation structure, "
        "deferred comp plans, and auditable fiduciary processes are becoming urgent — "
        "especially if an IPO or acquisition is on the horizon."
    ),
}

INDUSTRY_ANGLE = {
    "Fintech": (
        "As a fintech, they're selling financial products to consumers or businesses "
        "while potentially ignoring their own fiduciary house — a blind spot that's "
        "especially exposed to regulatory scrutiny."
    ),
    "Financial Services": (
        "Operating in financial services means they likely have ERISA, UIPA, or SEC "
        "fiduciary obligations they may be underserving — especially if they're "
        "growing faster than their compliance infrastructure."
    ),
    "Tech": (
        "As a tech company scaling headcount post-raise, benefits and 401(k) "
        "governance often lag months behind actual employee needs — a gap that "
        "creates real liability."
    ),
    "Consumer": (
        "Consumer businesses growing post-raise often have high headcount relative "
        "to infrastructure spend, meaning their 401(k) and benefits compliance "
        "is often an afterthought."
    ),
}


# ─── Scoring engine ───────────────────────────────────────────────────────────

def score_company(company: dict, stage: str) -> dict:
    """Score a company 0-100 for advisory fit. Return company + score + signals."""
    desc = (company.get("description") or "").lower()
    industry = company.get("industry", "Tech")
    execs = company.get("executives") or []

    score = 0
    signals = []

    # Industry fit
    industry_pts = INDUSTRY_SCORE.get(industry, 3)
    score += industry_pts
    if industry_pts >= 8:
        signals.append(f"High-value industry ({industry})")

    # Stage fit
    stage_pts = STAGE_SCORE.get(stage, 5)
    score += stage_pts
    signals.append(f"{stage} round — {['low', 'moderate', 'strong', 'prime'][min(3, stage_pts // 3)]} timing")

    # Keyword signals
    hits = [kw for kw in SIGNAL_KEYWORDS if kw in desc]
    keyword_pts = min(len(hits) * 4, 20)
    score += keyword_pts
    if hits:
        signals.append(f"Description signals: {', '.join(hits[:3])}")

    # Negative keywords (reduce score)
    neg_hits = [kw for kw in NEGATIVE_KEYWORDS if kw in desc]
    score -= len(neg_hits) * 8
    if neg_hits:
        signals.append(f"Low-fit signals: {', '.join(neg_hits[:2])}")

    # Executive title relevance
    best_exec_score = 0
    best_exec = None
    for exec_str in execs:
        exec_lower = exec_str.lower()
        for title_key, pts in EXEC_TITLE_SCORE.items():
            if title_key in exec_lower:
                if pts > best_exec_score:
                    best_exec_score = pts
                    best_exec = exec_str
                break
    score += best_exec_score
    if best_exec:
        signals.append(f"Named exec: {best_exec}")

    # Funding amount signal (larger rounds = more budget)
    amt_str = company.get("funding_amount", "$0").replace("$", "").lower()
    if "b" in amt_str:
        score += 8
        signals.append("$1B+ round — large budget available")
    elif "m" in amt_str:
        try:
            val = float(amt_str.replace("m", "").strip())
            if val >= 50:
                score += 6
                signals.append(f"${val:.0f}M raise — substantial budget")
            elif val >= 20:
                score += 4
            elif val >= 5:
                score += 2
        except ValueError:
            pass

    score = max(0, min(score, 100))

    return {
        **company,
        "_stage": stage,
        "_score": score,
        "_signals": signals,
        "_primary_exec": best_exec or (execs[0] if execs else None),
    }


# ─── Outreach generator ───────────────────────────────────────────────────────

def generate_outreach(model_client, company: dict, stage: str) -> dict:
    """
    Use Claude to write a personalized outreach message for the primary exec.
    Returns a dict with: subject, opener, body, linkedin_url, talk_track_bullets.
    """
    exec_name = company.get("_primary_exec") or "the leadership team"
    exec_clean = exec_name.split(",")[0].strip()
    co_name   = company.get("name", "")
    industry  = company.get("industry", "")
    location  = f"{company.get('city', '')}, {company.get('state_province', '')}".strip(", ")
    funding   = company.get("funding_amount", "")
    desc      = company.get("description", "")
    investors = ", ".join(company.get("lead_investors") or []) or "undisclosed investors"

    stage_pain   = STAGE_PAIN.get(stage, "")
    industry_angle = INDUSTRY_ANGLE.get(industry, "")

    firm_name = os.getenv("OUTREACH_FIRM_NAME", "our advisory practice")
    sender_name = os.getenv("OUTREACH_SENDER_NAME", f"a partner at {firm_name}")
    prompt = f"""You are writing a cold outreach message on behalf of {sender_name}.

Advisory context ({firm_name}):
- AI and technology consulting firm focused on financial services
- Core expertise: ERISA fiduciary compliance, Form 5500, 401(k) plan governance, UIPA, executive compensation
- Also builds AI-powered tools and multi-agent systems for financial services firms
- Target buyers: CFOs, COOs, founders at Series A-C fintech and financial services companies
- Differentiator: rare combination of deep ERISA/fiduciary domain expertise + hands-on AI/Python implementation
- Serves clients across the US and Canada

Company being outreached:
- Name: {co_name}
- Location: {location}
- Industry: {industry}
- Stage: {stage}
- Funding: {funding} from {investors}
- Description: {desc}
- Primary contact: {exec_clean}
- Context: {stage_pain}
- Industry angle: {industry_angle}

Write a cold outreach package. Return ONLY a JSON object with these exact keys:
{{
  "subject": "Email subject line (under 60 chars, no fluff, hook on their funding or pain)",
  "opener": "First sentence only (under 25 words, reference their raise or company specifically)",
  "body": "3-4 sentences. Acknowledge the raise. Name the specific compliance/governance pain that emerges at their stage. State clearly what {firm_name} does. One specific offer (15-min call, quick audit, specific deliverable). No bullet points. No 'I hope this finds you well'.",
  "cta": "Call to action sentence only (under 20 words)",
  "linkedin_search": "Full LinkedIn people search URL to find this exec. Use: https://www.linkedin.com/search/results/people/?keywords=FIRSTNAME+LASTNAME+COMPANY",
  "talk_track": ["3-4 short bullet points of what to say on the discovery call — specific pain questions to ask, not generic"],
  "why_now": "One sentence on why reaching out immediately after this funding round is the right timing"
}}

Rules:
- Be specific, not generic. Reference their actual raise amount and what it signals.
- The opener must not start with 'I' or 'Congratulations'
- No buzzwords: 'leverage', 'synergy', 'streamline', 'robust', 'cutting-edge'
- Talk track bullets should be discovery questions the sender asks, not statements
- The tone is confident and peer-level, not salesy or deferential
"""

    try:
        return model_client.complete_json(
            system=None,
            prompt=prompt,
            purpose="outreach",
            max_tokens=1000,
            web_search=False,
        )
    except Exception as e:
        log.warning(f"  Outreach generation failed for {co_name}: {e}")
        return {
            "subject":        f"{co_name} — post-{stage} compliance?",
            "opener":         f"Saw {co_name}'s {funding} {stage} announcement.",
            "body":           "Would love to connect about the compliance and benefits infrastructure work that typically follows a raise of this size.",
            "cta":            "Open to a 15-minute call this week?",
            "linkedin_search": f"https://www.linkedin.com/search/results/people/?keywords={exec_clean.replace(' ', '+')}+{co_name.replace(' ', '+')}",
            "talk_track":     ["What does your current 401(k) provider look like?", "Who owns benefits compliance today?"],
            "why_now":        f"Outreach within 30 days of a close is when companies are actively setting up infrastructure."
        }


# ─── Briefing builder ─────────────────────────────────────────────────────────

def build_top_picks(scored_companies: list[dict], top_n: int = 5) -> list[dict]:
    """Return the top N companies by score, cross-stage."""
    return sorted(scored_companies, key=lambda c: c["_score"], reverse=True)[:top_n]


def run_intelligence(model_client, report: dict, country: str, generate_outreach_flag: bool = True) -> dict:
    """
    Main entry point. Takes the raw report dict {stage: [companies]}.
    Returns enriched report + top picks with outreach.
    """
    log.info("Running intelligence layer...")

    all_scored = []
    enriched_report = {}

    for stage, companies in report.items():
        scored_stage = []
        for co in companies:
            scored = score_company(co, stage)
            scored_stage.append(scored)
            all_scored.append(scored)
        enriched_report[stage] = sorted(scored_stage, key=lambda c: c["_score"], reverse=True)

    top_picks = build_top_picks(all_scored, top_n=5)

    log.info(f"  Top picks identified: {[p['name'] for p in top_picks]}")

    # Generate outreach for top picks only (to manage API cost)
    if generate_outreach_flag:
        for pick in top_picks:
            stage = pick["_stage"]
            log.info(f"  Generating outreach for: {pick['name']} (score={pick['_score']})")
            pick["_outreach"] = generate_outreach(model_client, pick, stage)
    else:
        for pick in top_picks:
            pick["_outreach"] = None

    return {
        "report":     enriched_report,
        "top_picks":  top_picks,
        "country":    country,
        "date":       date.today().isoformat(),
    }
