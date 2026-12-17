#!/usr/bin/env python3
"""Event-aware dedupe helpers for funding rounds."""

import re
from difflib import SequenceMatcher
from datetime import date, timedelta


COMPANY_SUFFIXES = {
    "ai", "app", "co", "corp", "corporation", "inc", "incorporated",
    "io", "labs", "llc", "ltd", "technologies", "technology",
}
COMPACT_SUFFIXES = ("technologies", "technology", "labs", "incorporated", "corporation", "corp", "inc", "app", "ai", "io", "co")

ROUND_ALIASES = {
    "preseed": "pre-seed",
    "pre seed": "pre-seed",
    "seed": "seed",
    "series a": "series a",
    "a": "series a",
    "series b": "series b",
    "b": "series b",
    "series c": "series c",
    "c": "series c",
    "series d": "series d",
    "venture": "venture",
}


def normalize_company_name(name: str) -> str:
    value = (name or "").lower()
    value = value.replace("&", " and ")
    value = re.sub(r"[^a-z0-9\s]", " ", value)
    parts = [p for p in value.split() if p not in COMPANY_SUFFIXES]
    return " ".join(parts)


def compact_name_variants(name: str) -> set[str]:
    base = normalize_company_name(name).replace(" ", "")
    variants = {base} if base else set()
    for suffix in COMPACT_SUFFIXES:
        if base.endswith(suffix) and len(base) > len(suffix) + 2:
            variants.add(base[: -len(suffix)])
    return variants


def company_similarity(left: str, right: str) -> float:
    a = normalize_company_name(left)
    b = normalize_company_name(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if compact_name_variants(left) & compact_name_variants(right):
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def canonical_round(value: str) -> str:
    round_name = (value or "").lower()
    round_name = re.sub(r"[^a-z0-9\s-]", " ", round_name)
    round_name = re.sub(r"\s+", " ", round_name).strip()
    return ROUND_ALIASES.get(round_name, round_name)


def parse_amount_millions(value: str) -> float | None:
    raw = (value or "").lower().replace(",", "").strip()
    match = re.search(r"(\d+(?:\.\d+)?)\s*([kmb])?", raw)
    if not match:
        return None

    amount = float(match.group(1))
    suffix = match.group(2)
    if suffix == "k":
        return amount / 1000
    if suffix == "b":
        return amount * 1000
    return amount


def same_amount(left: str, right: str) -> bool:
    left_m = parse_amount_millions(left)
    right_m = parse_amount_millions(right)
    if left_m is None or right_m is None:
        return False
    tolerance = max(0.5, min(left_m, right_m) * 0.08)
    return abs(left_m - right_m) <= tolerance


def event_signature(company: dict) -> dict:
    return {
        "company_name": company.get("name", ""),
        "normalized_name": normalize_company_name(company.get("name", "")),
        "funding_round": canonical_round(
            company.get("funding_round")
            or company.get("round")
            or company.get("_stage")
            or ""
        ),
        "funding_amount": company.get("funding_amount", ""),
        "announced_date": company.get("announced_date", ""),
    }


def ledger_date(value) -> str:
    if isinstance(value, dict):
        return value.get("first_seen") or value.get("announced_date") or ""
    return value or ""


def purge_expired_ledger(ledger: dict, cooldown_days: int) -> dict:
    cutoff = (date.today() - timedelta(days=cooldown_days)).isoformat()
    return {k: v for k, v in ledger.items() if ledger_date(v) >= cutoff}


def is_duplicate_event(company: dict, ledger: dict, name_threshold: float = 0.88) -> bool:
    current = event_signature(company)
    current_round = current["funding_round"]
    current_amount = current["funding_amount"]

    for value in ledger.values():
        if not isinstance(value, dict):
            continue
        if company_similarity(current["company_name"], value.get("company_name", "")) < name_threshold:
            continue
        if current_round and value.get("funding_round") and current_round != value.get("funding_round"):
            continue
        if current_amount and value.get("funding_amount") and not same_amount(current_amount, value.get("funding_amount")):
            continue
        return True

    # Backward compatibility for old ledgers that were just {name: date}.
    return any(
        not isinstance(value, dict) and company_similarity(current["company_name"], key) >= name_threshold
        for key, value in ledger.items()
    )


def ledger_key(company: dict) -> str:
    sig = event_signature(company)
    amount = parse_amount_millions(sig["funding_amount"])
    amount_part = f"{amount:.1f}m" if amount is not None else "unknown"
    name_part = sig["normalized_name"].replace(" ", "-") or "unknown"
    round_part = sig["funding_round"].replace(" ", "-") or "unknown"
    return f"{name_part}|{round_part}|{amount_part}"


def mark_event_seen(ledger: dict, company: dict):
    sig = event_signature(company)
    ledger[ledger_key(company)] = {
        **sig,
        "first_seen": date.today().isoformat(),
    }
