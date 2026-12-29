import hashlib
import json
import logging
import re
from typing import Any

import httpx

from app.config import settings
from app.database import new_id

logger = logging.getLogger("prism_post.ai")

_LLM_TIMEOUT_SECONDS = 12.0
_TRANSLATE_TIMEOUT_SECONDS = 10.0
_LLM_MAX_TOKENS = 400
_GPT_OSS_MAX_COMPLETION_TOKENS = 1200
_MAX_SYSTEM_PROMPT_CHARS = 1500
_MAX_PROMPT_CHARS = 7000
MAX_STORY_CONTEXT_UPDATES = 15
MAX_STORY_CONTEXT_CHARS = 5000
MAX_STORY_QUESTION_CHARS = 500
SUPPORTED_TARGET_LANGUAGES = {"en", "hi", "mr"}
SUPPORTED_SOURCE_LANGUAGES = {"auto", "en", "hi", "mr"}
VALID_AI_PROVIDERS = {"auto", "groq", "openai", "local"}
VALID_TRANSLATE_PROVIDERS = {"auto", "translate_api", "groq", "openai", "llm", "local"}
AI_SUMMARY_DISCLAIMER = (
    "AI-generated summary based strictly on submitted updates. "
    "Check individual update badges for verification status."
)

STOPWORDS = {
    "the", "a", "an", "and", "or", "in", "on", "at", "to", "for", "of", "is", "are",
    "was", "were", "near", "from", "with", "this", "that", "by", "due", "have", "has",
}

CATEGORY_KEYWORDS = {
    "cat-traffic": {"traffic", "jam", "highway", "road", "accident", "train", "bus", "station", "metro", "nh48", "bridge", "closure", "commute", "vehicle", "diversion"},
    "cat-weather": {"rain", "rainfall", "flood", "waterlogging", "storm", "cyclone", "tide", "wind", "heatwave", "earthquake", "weather", "monsoon"},
    "cat-events": {"festival", "concert", "fair", "celebration", "garba", "ganesh", "diwali", "cultural", "gathering", "exhibition", "mela", "show"},
    "cat-issues": {"water", "electricity", "power", "outage", "pothole", "garbage", "drainage", "sewage", "streetlight", "pipeline", "sanitation", "broken"},
    "cat-safety": {"safety", "fire", "emergency", "police", "alert", "rescue", "gas", "leak", "theft", "hazard", "manhole", "ambulance"},
    "cat-sports": {"cricket", "football", "match", "tournament", "kabaddi", "marathon", "sports", "stadium", "ground", "final", "score"},
    "cat-business": {"market", "shop", "business", "midc", "factory", "economy", "bank", "price", "store", "commercial", "opening"},
}

LANG_NAMES = {"en": "English", "hi": "Hindi", "mr": "Marathi"}

# Common civic/news phrases for deterministic local translation fallback when external API keys are unset
LOCAL_PHRASE_MAP = {
    "hi": {
        "traffic": "यातायात", "road": "सड़क", "water": "पानी", "electricity": "बिजली",
        "mumbai": "मुंबई", "palghar": "पालघर", "vasai": "वसई", "virar": "विरार",
        "boisar": "बोइसर", "dahanu": "दहानू", "heavy rainfall": "भारी बारिश",
        "verified": "सत्यापित", "community submitted": "समुदाय द्वारा प्रस्तुत",
        "streetlight": "स्ट्रीटलाइट", "delay": "देरी", "station": "स्टेशन",
    },
    "mr": {
        "traffic": "वाहतूक", "road": "रस्ता", "water": "पाणी", "electricity": "वीज",
        "mumbai": "मुंबई", "palghar": "पालघर", "vasai": "वसई", "virar": "विरार",
        "boisar": "बोईसर", "dahanu": "डहाणू", "heavy rainfall": "मुसळधार पाऊस",
        "verified": "पडताळलेले", "community submitted": "समुदायाने नोंदवलेले",
        "streetlight": "पथदिवे", "delay": "उशीर", "station": "स्थानक",
    },
}


def _tokenize(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]{3,}", (text or "").lower())
    return {w for w in words if w not in STOPWORDS}


def is_ai_enabled(conn: Any) -> bool:
    """Read platform_settings.ai_enabled kill switch; defaults to True when unset."""
    row = conn.execute("SELECT value FROM platform_settings WHERE key = 'ai_enabled'").fetchone()
    if not row:
        return True
    val = str(row["value"] if isinstance(row, dict) or hasattr(row, "keys") else row[0]).strip().lower()
    return val not in {"0", "false", "no", "off"}


def _normalize_ai_provider(raw: str | None) -> str:
    mode = (raw or "auto").strip().lower() or "auto"
    if mode not in VALID_AI_PROVIDERS:
        logger.warning("Unsupported AI provider setting '%s'; failing safely to local mode", mode[:32])
        return "local"
    return mode


def _normalize_translate_provider(raw: str | None) -> str:
    mode = (raw or "auto").strip().lower() or "auto"
    if mode not in VALID_TRANSLATE_PROVIDERS:
        logger.warning("Unsupported translation provider setting '%s'; failing safely to local fallback", mode[:32])
        return "local"
    return mode


def _log_provider_http_error(kind: str, provider_name: str, status_code: int) -> None:
    if status_code in {401, 403}:
        logger.warning("%s provider %s authentication rejected (HTTP %d); falling back", kind, provider_name, status_code)
    elif status_code == 429:
        logger.warning("%s provider %s rate limit/quota exceeded (HTTP 429); falling back", kind, provider_name)
    elif status_code >= 500:
        logger.warning("%s provider %s server error (HTTP %d); falling back", kind, provider_name, status_code)
    else:
        logger.warning("%s provider %s returned HTTP %d; falling back", kind, provider_name, status_code)


def _is_gpt_oss_model(model_name: str) -> bool:
    """Return True when the configured model identifier targets an OpenAI GPT-OSS reasoning model."""
    normalized = (model_name or "").strip().lower()
    if normalized.startswith("openai/"):
        normalized = normalized[len("openai/"):]
    return normalized == "gpt-oss" or normalized.startswith("gpt-oss-")


def _build_llm_payload(
    provider_name: str,
    model_name: str,
    bounded_system: str,
    bounded_user_prompt: str,
) -> dict[str, Any]:
    """Build Chat Completions payload; apply GPT-OSS reasoning controls only for Groq GPT-OSS models."""
    is_groq_gpt_oss = provider_name == "groq" and _is_gpt_oss_model(model_name)
    payload: dict[str, Any] = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": bounded_system},
            {"role": "user", "content": bounded_user_prompt},
        ],
        "temperature": 0.2,
        "max_completion_tokens": _GPT_OSS_MAX_COMPLETION_TOKENS if is_groq_gpt_oss else _LLM_MAX_TOKENS,
    }
    if is_groq_gpt_oss:
        payload["reasoning_effort"] = "low"
        payload["include_reasoning"] = False
    return payload


async def _call_llm(
    system_prompt: str,
    user_prompt: str,
    *,
    ai_enabled: bool = True,
    provider_override: str | None = None,
) -> tuple[str | None, str]:
    """Call configured LLM provider(s) according to ai_enabled & provider policy; otherwise return (None, 'extractive_local')."""
    if not ai_enabled:
        return None, "extractive_local"

    mode = _normalize_ai_provider(provider_override if provider_override is not None else settings.get_ai_provider())
    if mode == "local":
        return None, "extractive_local"

    bounded_system = (system_prompt or "")[:_MAX_SYSTEM_PROMPT_CHARS]
    bounded_user_prompt = (user_prompt or "")[:_MAX_PROMPT_CHARS]

    providers: list[tuple[str, str, str, str]] = []
    groq_key = settings.get_groq_api_key()
    openai_key = settings.get_openai_api_key()
    if mode in {"auto", "groq"} and groq_key:
        providers.append(
            ("groq", "https://api.groq.com/openai/v1/chat/completions", groq_key, settings.get_ai_model())
        )
    if mode in {"auto", "openai"} and openai_key:
        providers.append(
            ("openai", "https://api.openai.com/v1/chat/completions", openai_key, settings.get_openai_model())
        )

    for provider_name, url, api_key, model_name in providers:
        try:
            async with httpx.AsyncClient(timeout=_LLM_TIMEOUT_SECONDS) as client:
                r = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {api_key}"},
                    json=_build_llm_payload(provider_name, model_name, bounded_system, bounded_user_prompt),
                )
            if r.status_code == 200:
                data = r.json()
                if not isinstance(data, dict):
                    raise TypeError("Non-object JSON payload")
                raw_content = data["choices"][0]["message"]["content"]
                if not isinstance(raw_content, str):
                    raise TypeError("Non-string message content")
                content = raw_content.strip()
                if content:
                    return content, provider_name
                logger.warning("LLM provider %s returned empty content; falling back", provider_name)
            else:
                _log_provider_http_error("LLM", provider_name, r.status_code)
        except httpx.TimeoutException:
            logger.warning("LLM provider %s timed out after %.1fs; falling back", provider_name, _LLM_TIMEOUT_SECONDS)
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
            logger.warning("LLM provider %s failed (%s); falling back", provider_name, type(exc).__name__)

    return None, "extractive_local"


def suggest_category(caption: str, description: str, categories: list[dict[str, Any]]) -> dict[str, Any]:
    tokens = _tokenize(f"{caption} {description}")
    best_id = "cat-other"
    best_score = 0
    for cat_id, kw_set in CATEGORY_KEYWORDS.items():
        score = len(tokens & kw_set)
        if score > best_score:
            best_score = score
            best_id = cat_id
    matched = next((c for c in categories if c["id"] == best_id), None)
    if not matched:
        matched = next((c for c in categories if c.get("parent_id")), None) or (categories[0] if categories else None)
    return {
        "suggested_category_id": matched["id"] if matched else best_id,
        "suggested_category_name": matched["name"] if matched else "Other News",
        "confidence": "high" if best_score >= 2 else "medium" if best_score == 1 else "low",
        "matched_terms": sorted(list(tokens & CATEGORY_KEYWORDS.get(best_id, set())))[:5],
    }


def detect_duplicate_reports(
    conn: Any, caption: str, description: str, location_id: str, category_id: str
) -> dict[str, Any]:
    """Identify potentially duplicate recent reports or stories in the same area."""
    query_tokens = _tokenize(f"{caption} {description}")
    if len(query_tokens) < 2:
        return {"potential_duplicates": [], "matching_stories": []}

    recent_posts = conn.execute(
        """
        SELECT p.id, p.caption, p.created_at, p.verification_status, l.name AS location_name
        FROM posts p
        JOIN locations l ON l.id = p.location_id
        WHERE p.visibility = 'public'
          AND (p.location_id = ? OR p.category_id = ?)
          AND p.created_at >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-7 days')
        ORDER BY p.created_at DESC
        LIMIT 40
        """,
        (location_id, category_id),
    ).fetchall()

    dupes = []
    for row in recent_posts:
        r_tokens = _tokenize(row["caption"])
        if not r_tokens:
            continue
        overlap = len(query_tokens & r_tokens)
        union = len(query_tokens | r_tokens)
        sim = overlap / max(union, 1)
        if overlap >= 2 or sim >= 0.30:
            dupes.append({
                "id": row["id"],
                "caption": row["caption"],
                "location_name": row["location_name"],
                "verification_status": row["verification_status"],
                "similarity": round(sim, 2),
            })
    dupes.sort(key=lambda x: x["similarity"], reverse=True)

    stories = conn.execute(
        """
        SELECT id, title, status, updates_count
        FROM live_stories
        WHERE is_removed = 0 AND (location_id = ? OR category_id = ?)
        ORDER BY updated_at DESC
        LIMIT 15
        """,
        (location_id, category_id),
    ).fetchall()
    matching_stories = []
    for st in stories:
        s_tokens = _tokenize(st["title"])
        if len(query_tokens & s_tokens) >= 2:
            matching_stories.append(dict(st))

    return {
        "potential_duplicates": dupes[:4],
        "matching_stories": matching_stories[:3],
    }


def compute_story_content_hash(
    story: dict[str, Any], updates: list[dict[str, Any]], *, ai_enabled: bool = True
) -> str:
    """Compute a deterministic digest of story metadata, active updates, and AI toggle for cache invalidation."""
    payload = {
        "ai_enabled": bool(ai_enabled),
        "title": story.get("title", ""),
        "summary": story.get("summary", ""),
        "status": story.get("status", ""),
        "updates": [
            [
                u.get("id", ""),
                u.get("verification_status", ""),
                u.get("update_type", ""),
                u.get("headline", ""),
                u.get("body", ""),
            ]
            for u in updates
        ],
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def compute_translation_content_hash(
    title: str,
    body: str,
    source_lang: str = "auto",
    *,
    ai_enabled: bool = True,
) -> str:
    """Compute a SHA-256 digest of translatable source fields and AI toggle state for cache invalidation."""
    payload = {
        "title": title or "",
        "body": body or "",
        "source_language": source_lang or "auto",
        "ai_enabled": bool(ai_enabled),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def parse_cached_source_links(raw_json: str | None) -> list[dict[str, Any]]:
    """Safely decode cached source_links JSON without failing on malformed cache rows."""
    if not raw_json:
        return []
    try:
        parsed = json.loads(raw_json)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


def _format_bounded_story_context(
    updates: list[dict[str, Any]],
    max_updates: int = MAX_STORY_CONTEXT_UPDATES,
    max_chars: int = MAX_STORY_CONTEXT_CHARS,
) -> str:
    """Build a bounded chronological prompt context from the most recent active updates."""
    recent = updates[-max_updates:] if len(updates) > max_updates else updates
    lines: list[str] = []
    used_chars = 0
    for u in recent:
        line = (
            f"[{u['created_at']} | {u['verification_status']} | {u['update_type']}] "
            f"{str(u['headline'])[:180]}: {str(u.get('body') or '')[:300]}"
        )
        if used_chars + len(line) + 1 > max_chars:
            break
        lines.append(line)
        used_chars += len(line) + 1
    return "\n".join(lines)


async def generate_story_summary_payload(
    story: dict[str, Any],
    updates: list[dict[str, Any]],
    language: str = "en",
    *,
    ai_enabled: bool = True,
) -> tuple[str, str, list[dict[str, Any]]]:
    """Generate a Live Story summary without holding any database connection open."""
    story_id = story["id"]
    source_links = [
        {
            "update_id": u["id"],
            "post_id": u["post_id"],
            "headline": u["headline"],
            "verification_status": u["verification_status"],
            "created_at": u["created_at"],
            "url": f"#post/{u['post_id']}" if u["post_id"] else f"#stories/{story_id}",
        }
        for u in updates[-MAX_STORY_CONTEXT_UPDATES:]
    ]

    context_block = _format_bounded_story_context(updates)
    lang_label = LANG_NAMES.get(language, "English")
    llm_text, provider = await _call_llm(
        f"You are an objective news assistant for Prism Post. Summarize strictly from the provided updates in {lang_label}. "
        "Do NOT invent facts or claim unverified reports are verified. Note what is Verified vs Community Submitted.",
        f"Story: {str(story['title'])[:200]} ({story['location_name']} - {story['category_name']})\nUpdates:\n{context_block}",
        ai_enabled=ai_enabled,
    )

    if not llm_text:
        verified_cnt = sum(1 for u in updates if u["verification_status"] == "verified")
        comm_cnt = len(updates) - verified_cnt
        bullets = [f"- {str(u['headline'])[:160]} ({u['verification_status'].replace('_', ' ')})" for u in updates[-5:]]
        llm_text = (
            f"AI Extractive Summary ({story['location_name']} · {len(updates)} updates: "
            f"{verified_cnt} verified, {comm_cnt} community/other):\n" + ("\n".join(bullets) if bullets else story["summary"])
        )

    return llm_text, provider, source_links


async def generate_story_answer_payload(
    updates: list[dict[str, Any]],
    question: str,
    *,
    ai_enabled: bool = True,
) -> dict[str, Any]:
    """Answer a bounded reader question using active story updates without holding any DB connection."""
    if not updates:
        return {
            "answer": "No updates are available yet for this story to answer your question.",
            "provider": "extractive_local",
            "citations": [],
        }

    q_clean = question.strip()[:MAX_STORY_QUESTION_CHARS]
    q_tokens = _tokenize(q_clean)
    scored: list[tuple[int, dict[str, Any]]] = []
    for u in updates:
        u_tokens = _tokenize(f"{u['headline']} {u['body']}")
        overlap = len(q_tokens & u_tokens)
        scored.append((overlap, dict(u)))
    scored.sort(key=lambda x: x[0], reverse=True)
    top = [item for _, item in scored[:3]]

    selected_ids = {u["id"] for u in top}
    context_updates = list(top)
    for u in reversed(updates):
        if len(context_updates) >= MAX_STORY_CONTEXT_UPDATES:
            break
        if u["id"] not in selected_ids:
            context_updates.append(u)
            selected_ids.add(u["id"])
    context_updates.sort(key=lambda u: u.get("created_at", ""))

    context = _format_bounded_story_context(context_updates)
    llm_answer, provider = await _call_llm(
        "Answer the reader's question using ONLY the provided Prism Post story updates. "
        "If the updates don't contain the answer, say so clearly. Never invent facts or declare unverified claims verified.",
        f"Story Updates:\n{context}\n\nQuestion: {q_clean}",
        ai_enabled=ai_enabled,
    )
    if not llm_answer:
        snippets = "; ".join(f"{str(u['headline'])[:140]} ({u['verification_status'].replace('_', ' ')})" for u in top)
        llm_answer = f"Based on the available story updates: {snippets}."

    return {
        "answer": llm_answer,
        "provider": provider,
        "citations": [
            {"update_id": u["id"], "post_id": u["post_id"], "headline": u["headline"], "verification_status": u["verification_status"]}
            for u in top
        ],
    }


def _parse_translation_json(raw_text: str, fallback_title: str, fallback_body: str) -> tuple[str, str] | None:
    """Strip Markdown fences and parse structured JSON {'title': ..., 'body': ...}; returns None on malformed input."""
    cleaned = (raw_text or "").strip()
    if not cleaned:
        return None
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned, flags=re.IGNORECASE)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    candidates = [cleaned]
    start_idx = cleaned.find("{")
    end_idx = cleaned.rfind("}")
    if start_idx != -1 and end_idx > start_idx:
        sub = cleaned[start_idx : end_idx + 1]
        if sub != cleaned:
            candidates.append(sub)

    for cand in candidates:
        try:
            parsed = json.loads(cand)
        except ValueError:
            continue
        if not isinstance(parsed, dict):
            continue
        raw_t = parsed.get("title")
        raw_b = parsed.get("body", fallback_body)
        if not isinstance(raw_t, str) or not raw_t.strip():
            continue
        if raw_b is not None and not isinstance(raw_b, str):
            continue
        return raw_t.strip()[:400], (raw_b if isinstance(raw_b, str) else fallback_body).strip()[:4500]
    return None


async def _call_translate_api(
    safe_title: str,
    safe_body: str,
    source_lang: str,
    target_lang: str,
) -> tuple[str, str, str] | None:
    """Call configured dedicated HTTP translation endpoint safely without exposing credentials."""
    api_url = settings.get_translate_api_url()
    if not api_url or not api_url.lower().startswith(("http://", "https://")):
        return None

    api_key = settings.get_translate_api_key()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    def _build_payload(text: str) -> dict[str, Any]:
        return {
            "q": text,
            "source": source_lang,
            "target": target_lang,
            "format": "text",
        }

    try:
        async with httpx.AsyncClient(timeout=_TRANSLATE_TIMEOUT_SECONDS) as client:
            r1 = await client.post(api_url, headers=headers, json=_build_payload(safe_title))
            if r1.status_code != 200:
                _log_provider_http_error("Translation", "translate_api", r1.status_code)
                return None
            d1 = r1.json()
            if not isinstance(d1, dict) or not isinstance(d1.get("translatedText"), str) or not d1["translatedText"].strip():
                logger.warning("Translation provider translate_api returned malformed title response; falling back")
                return None
            t_title = d1["translatedText"].strip()[:400]

            t_body = ""
            if safe_body:
                r2 = await client.post(api_url, headers=headers, json=_build_payload(safe_body))
                if r2.status_code != 200:
                    _log_provider_http_error("Translation", "translate_api", r2.status_code)
                    return None
                d2 = r2.json()
                if not isinstance(d2, dict) or not isinstance(d2.get("translatedText"), str):
                    logger.warning("Translation provider translate_api returned malformed body response; falling back")
                    return None
                t_body = d2["translatedText"].strip()[:4500]
            return t_title, t_body, "translate_api"
    except httpx.TimeoutException:
        logger.warning("Translation provider translate_api timed out after %.1fs; falling back", _TRANSLATE_TIMEOUT_SECONDS)
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        logger.warning("Translation provider translate_api failed (%s); falling back", type(exc).__name__)
    return None


def _local_phrase_fallback(safe_title: str, safe_body: str, target_lang: str) -> tuple[str, str, str]:
    lang_name = LANG_NAMES[target_lang]
    phrase_dict = LOCAL_PHRASE_MAP.get(target_lang, {})

    def _sub(txt: str) -> str:
        out = txt
        for en_k, tr_v in phrase_dict.items():
            out = re.sub(rf"\b{re.escape(en_k)}\b", tr_v, out, flags=re.IGNORECASE)
        return out

    t_title = f"[{lang_name} Preview] {_sub(safe_title)}"
    t_body = _sub(safe_body) if safe_body else ""
    return t_title, t_body, "local_fallback"


async def generate_translation(
    title: str,
    body: str,
    target_lang: str,
    source_lang: str = "auto",
    *,
    ai_enabled: bool = True,
    provider_override: str | None = None,
) -> tuple[str, str, str]:
    """Translate bounded title/body according to provider policy with safe fallbacks."""
    if target_lang not in SUPPORTED_TARGET_LANGUAGES:
        target_lang = "en"
    if source_lang not in SUPPORTED_SOURCE_LANGUAGES:
        source_lang = "auto"

    safe_title = (title or "")[:300]
    safe_body = (body or "")[:4000]
    lang_name = LANG_NAMES[target_lang]
    mode = _normalize_translate_provider(
        provider_override if provider_override is not None else settings.get_translate_provider()
    )

    if not ai_enabled or mode == "local":
        return _local_phrase_fallback(safe_title, safe_body, target_lang)

    if mode in {"auto", "translate_api"}:
        dedicated = await _call_translate_api(safe_title, safe_body, source_lang, target_lang)
        if dedicated is not None:
            return dedicated
        if mode == "translate_api":
            return _local_phrase_fallback(safe_title, safe_body, target_lang)

    if mode in {"auto", "llm", "groq", "openai"} and ai_enabled:
        llm_override = mode if mode in {"groq", "openai"} else None
        llm_out, llm_provider = await _call_llm(
            f"Translate the following news headline and description accurately from {source_lang} into {lang_name}. "
            "Return strict JSON only with keys 'title' and 'body'.",
            json.dumps({"title": safe_title, "body": safe_body}, ensure_ascii=False),
            ai_enabled=ai_enabled,
            provider_override=llm_override,
        )
        if llm_out:
            parsed = _parse_translation_json(llm_out, safe_title, safe_body)
            if parsed is not None:
                return parsed[0], parsed[1], llm_provider
            logger.warning("LLM provider %s returned malformed translation payload; falling back locally", llm_provider)

    return _local_phrase_fallback(safe_title, safe_body, target_lang)


async def translate_content(
    conn: Any,
    source_type: str,
    source_id: str,
    title: str,
    body: str,
    target_lang: str,
    source_lang: str = "auto",
) -> dict[str, Any]:
    if target_lang not in SUPPORTED_TARGET_LANGUAGES:
        target_lang = "en"
    if source_lang not in SUPPORTED_SOURCE_LANGUAGES:
        source_lang = "auto"

    ai_ok = is_ai_enabled(conn)
    content_hash = compute_translation_content_hash(title, body, source_lang, ai_enabled=ai_ok)
    cached = conn.execute(
        "SELECT * FROM translations WHERE source_type = ? AND source_id = ? AND target_language = ?",
        (source_type, source_id, target_lang),
    ).fetchone()
    if cached and cached["content_hash"] == content_hash:
        return dict(cached)
    t_title, t_body, provider = await generate_translation(
        title, body, target_lang, source_lang=source_lang, ai_enabled=ai_ok
    )

    tid = new_id()
    conn.execute(
        """
        INSERT INTO translations (
            id, source_type, source_id, target_language, translated_title, translated_body, provider, content_hash
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_type, source_id, target_language) DO UPDATE SET
            translated_title = excluded.translated_title,
            translated_body = excluded.translated_body,
            provider = excluded.provider,
            content_hash = excluded.content_hash
        """,
        (tid, source_type, source_id, target_lang, t_title, t_body, provider, content_hash),
    )
    return {
        "source_type": source_type,
        "source_id": source_id,
        "target_language": target_lang,
        "translated_title": t_title,
        "translated_body": t_body,
        "provider": provider,
    }
