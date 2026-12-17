#!/usr/bin/env python3
"""
Multi-provider LLM adapter (Gemini, OpenAI, Anthropic Claude) with Name-Agnostic Price Discovery:
1. Queries live public per-token USD pricing (OpenRouter `/api/v1/models`, no API key required)
   intersected with your provider key's live `/models` endpoint (cached weekly in vc_data/resolved_models.json).
2. Selects the lowest-cost active text model (preferring newest within the cheap <= $0.35/1M input band)
   WITHOUT relying on fragile model naming conventions (automatically discovers renames like 'luna', 'hydrogen', etc.).
3. Self-heals on model retirement (404) and fails over across configured provider keys on quota errors.
"""

import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

import httpx

log = logging.getLogger("vc-radar.models")

PKG_DIR = Path(__file__).resolve().parent
CACHE_FILE = PKG_DIR.parent / "vc_data" / "resolved_models.json"
CACHE_TTL_DAYS = 0  # Resolve on the fly each daily run; cache file serves as same-day & offline fallback

# Target maximum input cost ($ per 1M input tokens) for "ultra-low-cost" band
LOW_COST_CEILING_PER_1M_INPUT = 0.35

# Last-resort static fallbacks used ONLY if both live /models and live pricing feeds are unreachable
FALLBACK_MODELS = {
    "claude": "claude-haiku-5-5",
    "openai": "gpt-5-nano",
    "gemini": "gemini-3.1-flash-lite",
}

# Ordered provider preference: 1. Claude -> 2. ChatGPT (OpenAI) -> 3. Gemini
PROVIDER_PRIORITY = ("claude", "openai", "gemini")

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
OPENROUTER_PREFIX = {
    "gemini": "google/",
    "openai": "openai/",
    "claude": "anthropic/",
}

# Non-text / specialized modalities to exclude regardless of price
_NON_TEXT_TOKENS = (
    "audio", "realtime", "transcribe", "tts", "image", "vision-preview",
    "embedding", "moderation", "computer-use", "robotics", "deep-research",
    "codex", "oss-", "gemma-",
)


class ModelProviderError(RuntimeError):
    pass


def normalize_provider(provider: str | None) -> str:
    value = (provider or "").strip().lower()
    if value in {"anthropic", "claude"}:
        return "claude"
    if value == "openai":
        return "openai"
    if value in {"gemini", "google"}:
        return "gemini"
    raise ModelProviderError(f"Unsupported model provider: {provider}")


def extract_json(text: str) -> dict:
    start = text.find("{")
    end = text.rfind("}") + 1
    if start == -1 or end == 0:
        raise ValueError("No JSON object found in model response")
    return json.loads(text[start:end])


def _is_general_text_model(model_id: str) -> bool:
    low = model_id.lower()
    if ":" in low:  # exclude ':batch', ':tee', ':free' routing suffixes
        return False
    if any(tok in low for tok in _NON_TEXT_TOKENS):
        return False
    if low.endswith(("-exp", "-preview")) or "-exp-" in low:
        return False
    return True


def _canonical_slug(model_id: str) -> str:
    """Normalize dots/hyphens and strip trailing date/revision stamps so OpenRouter & native IDs match.
    e.g. 'claude-haiku-5-5-20261001' <-> 'claude-haiku-5.5' -> 'claude-haiku-5-5'
         'gemini-2.5-flash-lite-001' <-> 'gemini-2.5-flash-lite' -> 'gemini-2-5-flash-lite'
    """
    s = model_id.lower().strip()
    if "/" in s:
        s = s.split("/", 1)[1]
    s = re.sub(r"-\d{4}-?\d{2}-?\d{2}$", "", s)
    s = re.sub(r"-00\d$", "", s)
    s = re.sub(r"-latest$", "", s)
    s = s.replace(".", "-")
    return s


def fetch_live_price_catalog(timeout: float = 10.0) -> dict[str, list[dict]]:
    """Fetch live per-token USD prices across Google, OpenAI, and Anthropic from OpenRouter's public catalog."""
    resp = httpx.get(OPENROUTER_MODELS_URL, timeout=timeout)
    resp.raise_for_status()
    by_provider: dict[str, dict[str, dict]] = {"gemini": {}, "openai": {}, "claude": {}}

    for item in resp.json().get("data") or []:
        full_id = item.get("id", "")
        for prov, prefix in OPENROUTER_PREFIX.items():
            if not full_id.startswith(prefix):
                continue
            raw_short = full_id[len(prefix):]
            is_batch = raw_short.endswith(":batch")
            short_id = raw_short[:-6] if is_batch else raw_short
            if not _is_general_text_model(short_id):
                continue
            pricing = item.get("pricing") or {}
            try:
                mult = 2.0 if is_batch else 1.0
                in_per_1m = float(pricing.get("prompt", 0)) * 1_000_000 * mult
                out_per_1m = float(pricing.get("completion", 0)) * 1_000_000 * mult
            except (TypeError, ValueError):
                continue
            if in_per_1m <= 0:
                continue
            blended_per_1m = in_per_1m + (out_per_1m / 6.0)
            slug = _canonical_slug(short_id)
            # Standard non-batch entry always wins over an estimated 2x batch entry
            if slug in by_provider[prov] and is_batch:
                continue
            by_provider[prov][slug] = {
                "id": short_id,
                "slug": slug,
                "in_per_1m": round(in_per_1m, 4),
                "out_per_1m": round(out_per_1m, 4),
                "blended_per_1m": round(blended_per_1m, 4),
                "created": int(item.get("created") or 0),
            }
    return {prov: list(entries.values()) for prov, entries in by_provider.items()}


def fetch_provider_active_ids(provider: str, api_key: str, timeout: float = 12.0) -> list[str]:
    """Query the provider's own authenticated GET /models endpoint for currently active model IDs."""
    provider = normalize_provider(provider)
    active: list[str] = []

    if provider == "openai":
        resp = httpx.get(
            "https://api.openai.com/v1/models",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
        )
        resp.raise_for_status()
        for item in resp.json().get("data") or []:
            mid = item.get("id", "")
            if mid.startswith("gpt-") and _is_general_text_model(mid):
                active.append(mid)

    elif provider == "claude":
        resp = httpx.get(
            "https://api.anthropic.com/v1/models",
            headers={"x-api-key": api_key, "anthropic-version": "2023-06-01"},
            timeout=timeout,
        )
        resp.raise_for_status()
        for item in resp.json().get("data") or []:
            mid = item.get("id", "")
            if mid.startswith("claude-") and _is_general_text_model(mid):
                active.append(mid)

    elif provider == "gemini":
        resp = httpx.get(
            "https://generativelanguage.googleapis.com/v1beta/models",
            params={"key": api_key, "pageSize": 200},
            timeout=timeout,
        )
        resp.raise_for_status()
        for item in resp.json().get("models") or []:
            if "generateContent" not in (item.get("supportedGenerationMethods") or []):
                continue
            raw_name = item.get("name", "")
            mid = raw_name.split("/", 1)[1] if raw_name.startswith("models/") else raw_name
            if mid.startswith("gemini-") and _is_general_text_model(mid):
                active.append(mid)

    return active


def select_best_low_cost_model(
    priced_models: list[dict],
    active_ids: list[str] | None = None,
    *,
    ceiling_per_1m_input: float = LOW_COST_CEILING_PER_1M_INPUT,
    exclude_models: set[str] | None = None,
) -> tuple[str | None, dict | None]:
    """
    Match live-priced models against the provider's active model IDs (by canonical slug)
    and pick the best low-cost model without relying on model naming conventions:
    - If active_ids is provided, restricts strictly to models confirmed active on the user's API key.
    - Prefers the NEWEST model inside the ultra-low-cost band (input <= ceiling_per_1m_input),
      falling back to the absolute cheapest active model if none are under the ceiling.
    """
    exclude_models = exclude_models or set()
    slug_to_native: dict[str, str] = {}
    if active_ids:
        for aid in active_ids:
            if aid in exclude_models:
                continue
            slug = _canonical_slug(aid)
            # Prefer shorter canonical alias over dated snapshot IDs
            if slug not in slug_to_native or len(aid) < len(slug_to_native[slug]):
                slug_to_native[slug] = aid

    candidates = []
    for pm in priced_models:
        if active_ids is not None:
            native_id = slug_to_native.get(pm["slug"])
            if not native_id:
                continue
        else:
            native_id = pm["id"]
            if native_id in exclude_models:
                continue
        candidates.append({**pm, "native_id": native_id})

    if not candidates:
        return None, None

    under_ceiling = [c for c in candidates if c["in_per_1m"] <= ceiling_per_1m_input]
    if under_ceiling:
        # Within the ultra-cheap band (e.g. <= $0.35/1M), pick lowest blended cost, breaking ties by newest!
        under_ceiling.sort(key=lambda c: (round(c["blended_per_1m"], 2), -c["created"]))
        best = under_ceiling[0]
    else:
        candidates.sort(key=lambda c: (c["blended_per_1m"], -c["created"]))
        best = candidates[0]
    return best["native_id"], best


def _load_model_cache(cache_path: Path = CACHE_FILE) -> dict:
    if cache_path.exists():
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def _save_model_cache(cache: dict, cache_path: Path = CACHE_FILE):
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(cache, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def resolve_budget_model(
    provider: str,
    api_key: str,
    *,
    force_refresh: bool = False,
    cache_path: Path | None = None,
    exclude_models: set[str] | None = None,
) -> str:
    """Resolve the best currently active low-cost model via live pricing + provider /models verification."""
    cache_path = cache_path or CACHE_FILE
    provider = normalize_provider(provider)
    cache = _load_model_cache(cache_path)
    retired_in_cache = set(cache.get("_retired_models", []))
    if exclude_models:
        retired_in_cache |= set(exclude_models)
        cache["_retired_models"] = sorted(retired_in_cache)
        _save_model_cache(cache, cache_path)
    exclude_models = retired_in_cache
    today = date.today()
    entry = cache.get(provider) if isinstance(cache.get(provider), dict) else None

    if entry and not force_refresh:
        try:
            cached_date = date.fromisoformat(entry.get("resolved_at", ""))
            cached_model = entry.get("selected_model", "")
            if (
                cached_model
                and cached_model not in exclude_models
                and (today - cached_date) <= timedelta(days=CACHE_TTL_DAYS)
            ):
                return cached_model
        except ValueError:
            pass

    active_ids = None
    try:
        active_ids = fetch_provider_active_ids(provider, api_key)
    except Exception as exc:
        log.warning("Provider /models check for %s failed (%s)", provider, type(exc).__name__)

    try:
        price_catalog = fetch_live_price_catalog()
        chosen, meta = select_best_low_cost_model(
            price_catalog.get(provider, []),
            active_ids=active_ids,
            exclude_models=exclude_models,
        )
        if chosen:
            cache[provider] = {
                "resolved_at": today.isoformat(),
                "selected_model": chosen,
                "in_usd_per_1m": meta["in_per_1m"] if meta else None,
                "out_usd_per_1m": meta["out_per_1m"] if meta else None,
            }
            _save_model_cache(cache, cache_path)
            return chosen
    except Exception as exc:
        log.warning("Live price catalog lookup failed (%s)", type(exc).__name__)

    # Secondary fallback if live pricing feed is down: use last cached model or provider's active list
    if entry and entry.get("selected_model") and entry["selected_model"] not in exclude_models:
        if not active_ids or entry["selected_model"] in active_ids:
            return entry["selected_model"]

    if active_ids:
        valid = [m for m in active_ids if m not in exclude_models]
        if valid:
            return valid[-1]  # oldest/smallest entry as conservative fallback

    return FALLBACK_MODELS[provider]


def available_api_keys(config: dict | None = None) -> dict[str, str]:
    api_keys = (config or {}).get("api_keys", {}) if isinstance(config, dict) else {}
    raw = {
        "claude": os.environ.get("ANTHROPIC_API_KEY", "").strip() or api_keys.get("anthropic", ""),
        "openai": os.environ.get("OPENAI_API_KEY", "").strip() or api_keys.get("openai", ""),
        "gemini": os.environ.get("GEMINI_API_KEY", "").strip() or api_keys.get("gemini", ""),
    }
    return {k: v for k, v in raw.items() if v}


@dataclass
class ModelProvider:
    provider: str
    api_key: str
    search_model: str
    outreach_model: str
    extraction_model: str = ""
    backup_providers: list[tuple[str, str]] = field(default_factory=list)

    @classmethod
    def from_config(
        cls,
        config: dict,
        provider: str | None = None,
        model: str | None = None,
        search_model: str | None = None,
        outreach_model: str | None = None,
    ) -> "ModelProvider":
        model_cfg = config.get("model", {}) if isinstance(config, dict) else {}
        keys = available_api_keys(config)

        if not keys:
            raise ModelProviderError(
                "No LLM API key set (set GEMINI_API_KEY, OPENAI_API_KEY, or ANTHROPIC_API_KEY)."
            )

        auto_discover = model_cfg.get("auto_discover", True)
        explicit_provider = provider or os.environ.get("VC_MODEL_PROVIDER", "").strip()
        if explicit_provider:
            primary = normalize_provider(explicit_provider)
            if primary not in keys:
                raise ModelProviderError(f"Requested provider '{primary}' has no API key configured.")
        else:
            pref = model_cfg.get("provider", "")
            pref_norm = normalize_provider(pref) if pref else ""
            if pref_norm and pref_norm in keys:
                primary = pref_norm
            else:
                primary = next(p for p in PROVIDER_PRIORITY if p in keys)

        backups = [(p, keys[p]) for p in PROVIDER_PRIORITY if p in keys and p != primary]
        primary_key = keys[primary]

        if model:
            resolved = model
        elif auto_discover:
            resolved = resolve_budget_model(primary, primary_key)
        else:
            configured = model_cfg.get(primary, {})
            resolved = configured.get("extraction_model") or FALLBACK_MODELS[primary]

        return cls(
            provider=primary,
            api_key=primary_key,
            search_model=search_model or resolved,
            outreach_model=outreach_model or resolved,
            extraction_model=resolved,
            backup_providers=backups,
        )

    def model_for(self, purpose: str) -> str:
        if purpose == "outreach":
            return self.outreach_model
        if purpose == "extraction":
            return self.extraction_model or self.search_model
        return self.search_model

    def complete_json(
        self,
        *,
        system: str | None,
        prompt: str,
        purpose: str,
        max_tokens: int = 2000,
        web_search: bool = False,
        allowed_domains: list[str] | None = None,
    ) -> dict:
        text = self.complete_text(
            system=system,
            prompt=prompt,
            purpose=purpose,
            max_tokens=max_tokens,
            web_search=web_search,
            allowed_domains=allowed_domains,
        )
        return extract_json(text)

    def complete_text(
        self,
        *,
        system: str | None,
        prompt: str,
        purpose: str,
        max_tokens: int = 2000,
        web_search: bool = False,
        allowed_domains: list[str] | None = None,
    ) -> str:
        try:
            return self._dispatch(
                self.provider,
                self.api_key,
                self.model_for(purpose),
                system=system,
                prompt=prompt,
                max_tokens=max_tokens,
                web_search=web_search,
                allowed_domains=allowed_domains,
            )
        except Exception as first_err:
            err_msg = str(first_err).lower()
            if any(tok in err_msg for tok in ("404", "not_found", "not found", "deprecated", "decommissioned")):
                failed_model = self.model_for(purpose)
                refreshed = resolve_budget_model(
                    self.provider,
                    self.api_key,
                    force_refresh=True,
                    exclude_models={failed_model},
                )
                if refreshed and refreshed != failed_model:
                    log.warning("Model %s retired -> auto-switched to %s", failed_model, refreshed)
                    self.extraction_model = self.search_model = self.outreach_model = refreshed
                    try:
                        return self._dispatch(
                            self.provider,
                            self.api_key,
                            refreshed,
                            system=system,
                            prompt=prompt,
                            max_tokens=max_tokens,
                            web_search=web_search,
                            allowed_domains=allowed_domains,
                        )
                    except Exception as retry_err:
                        first_err = retry_err

            while self.backup_providers:
                next_prov, next_key = self.backup_providers.pop(0)
                next_model = resolve_budget_model(next_prov, next_key)
                log.warning(
                    "Provider %s failed (%s) -> failing over to %s (%s)",
                    self.provider,
                    type(first_err).__name__,
                    next_prov,
                    next_model,
                )
                self.provider = next_prov
                self.api_key = next_key
                self.extraction_model = self.search_model = self.outreach_model = next_model
                try:
                    return self._dispatch(
                        next_prov,
                        next_key,
                        next_model,
                        system=system,
                        prompt=prompt,
                        max_tokens=max_tokens,
                        web_search=web_search,
                        allowed_domains=allowed_domains,
                    )
                except Exception as next_err:
                    first_err = next_err
            raise first_err

    def _dispatch(
        self,
        provider: str,
        api_key: str,
        model_name: str,
        *,
        system: str | None,
        prompt: str,
        max_tokens: int,
        web_search: bool,
        allowed_domains: list[str] | None,
    ) -> str:
        if provider == "gemini":
            return self._complete_gemini(
                api_key=api_key,
                model_name=model_name,
                system=system,
                prompt=prompt,
                max_tokens=max_tokens,
            )
        if provider == "openai":
            return self._complete_openai(
                api_key=api_key,
                model_name=model_name,
                system=system,
                prompt=prompt,
                max_tokens=max_tokens,
                web_search=web_search,
                allowed_domains=allowed_domains,
            )
        return self._complete_claude(
            api_key=api_key,
            model_name=model_name,
            system=system,
            prompt=prompt,
            max_tokens=max_tokens,
            web_search=web_search,
            allowed_domains=allowed_domains,
        )

    @staticmethod
    def _complete_gemini(
        *,
        api_key: str,
        model_name: str,
        system: str | None,
        prompt: str,
        max_tokens: int,
    ) -> str:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
        body: dict = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"maxOutputTokens": max_tokens, "temperature": 0.1},
        }
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        resp = httpx.post(url, params={"key": api_key}, json=body, timeout=45.0)
        resp.raise_for_status()
        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            return ""
        parts = (candidates[0].get("content") or {}).get("parts") or []
        return "".join(p.get("text", "") for p in parts if isinstance(p, dict))

    @staticmethod
    def _complete_openai(
        *,
        api_key: str,
        model_name: str,
        system: str | None,
        prompt: str,
        max_tokens: int,
        web_search: bool,
        allowed_domains: list[str] | None,
    ) -> str:
        try:
            from openai import OpenAI
        except ImportError as exc:
            raise ModelProviderError("openai package not installed.") from exc

        client = OpenAI(api_key=api_key)
        kwargs: dict = {
            "model": model_name,
            "input": prompt,
            "max_output_tokens": max_tokens,
        }
        if system:
            kwargs["instructions"] = system
        if web_search:
            tool: dict = {"type": "web_search"}
            if allowed_domains:
                tool["filters"] = {"allowed_domains": allowed_domains}
            kwargs["tools"] = [tool]

        response = client.responses.create(**kwargs)
        return getattr(response, "output_text", "") or ""

    @staticmethod
    def _complete_claude(
        *,
        api_key: str,
        model_name: str,
        system: str | None,
        prompt: str,
        max_tokens: int,
        web_search: bool,
        allowed_domains: list[str] | None,
    ) -> str:
        try:
            import anthropic
        except ImportError as exc:
            raise ModelProviderError("anthropic package not installed.") from exc

        client = anthropic.Anthropic(api_key=api_key)
        user_prompt = prompt
        kwargs: dict = {
            "model": model_name,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        if system:
            kwargs["system"] = system
        if web_search:
            kwargs["tools"] = [{"type": "web_search_20250305", "name": "web_search"}]
            if allowed_domains:
                user_prompt = (
                    "Use only these source domains for facts: "
                    + ", ".join(allowed_domains)
                    + "\n\n"
                    + prompt
                )
                kwargs["messages"] = [{"role": "user", "content": user_prompt}]

        response = client.messages.create(**kwargs)
        return "".join(block.text for block in response.content if hasattr(block, "text"))
