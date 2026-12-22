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
_LLM_MAX_TOKENS = 400
_MAX_PROMPT_CHARS = 7000
MAX_STORY_CONTEXT_UPDATES = 15
MAX_STORY_CONTEXT_CHARS = 5000
MAX_STORY_QUESTION_CHARS = 500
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


async def _call_llm(system_prompt: str, user_prompt: str) -> tuple[str | None, str]:
    """Call Groq or OpenAI-compatible API if configured; otherwise return (None, 'local')."""
    bounded_user_prompt = (user_prompt or "")[:_MAX_PROMPT_CHARS]
    providers: list[tuple[str, str, str, str]] = []
    if settings.GROQ_API_KEY:
        providers.append(
            ("groq", "https://api.groq.com/openai/v1/chat/completions", settings.GROQ_API_KEY, settings.AI_MODEL)
        )
    if settings.OPENAI_API_KEY:
        providers.append(
            ("openai", "https://api.openai.com/v1/chat/completions", settings.OPENAI_API_KEY, "gpt-4o-mini")
        )

    for provider_name, url, api_key, model_name in providers:
        try:
            async with httpx.AsyncClient(timeout=_LLM_TIMEOUT_SECONDS) as client:
                r = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={
                        "model": model_name,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": bounded_user_prompt},
                        ],
                        "temperature": 0.2,
                        "max_tokens": _LLM_MAX_TOKENS,
                    },
                )
            if r.status_code == 200:
                data = r.json()
                content = str(data["choices"][0]["message"]["content"]).strip()
                if content:
                    return content, provider_name
                logger.warning("External LLM provider %s returned empty content; falling back", provider_name)
            else:
                logger.warning(
                    "External LLM provider %s returned HTTP %s; falling back",
                    provider_name,
                    r.status_code,
                )
        except httpx.TimeoutException:
            logger.warning("External LLM provider %s timed out after %.1fs; falling back", provider_name, _LLM_TIMEOUT_SECONDS)
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
            logger.warning("External LLM provider %s failed (%s); falling back", provider_name, type(exc).__name__)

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
    matched = next((c for c in categories if c["id"] == best_id), None) or (categories[0] if categories else None)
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


def compute_story_content_hash(story: dict[str, Any], updates: list[dict[str, Any]]) -> str:
    """Compute a deterministic digest of story metadata and active updates for cache invalidation."""
    payload = {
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


async def generate_translation(title: str, body: str, target_lang: str) -> tuple[str, str, str]:
    """Translate bounded title/body into target_lang via LLM/Translate API or deterministic fallback."""
    if target_lang not in {"en", "hi", "mr"}:
        target_lang = "en"

    safe_title = (title or "")[:300]
    safe_body = (body or "")[:4000]
    lang_name = LANG_NAMES[target_lang]
    llm_out, provider = await _call_llm(
        f"Translate the following news headline and description accurately into {lang_name}. "
        "Return strict JSON with keys 'title' and 'body'.",
        json.dumps({"title": safe_title, "body": safe_body}, ensure_ascii=False),
    )

    t_title = safe_title
    t_body = safe_body
    if llm_out:
        try:
            parsed = json.loads(llm_out)
            t_title = str(parsed.get("title", safe_title))
            t_body = str(parsed.get("body", safe_body))
        except Exception:
            t_title = llm_out[:280]
            t_body = safe_body
    elif settings.TRANSLATE_API_URL:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r1 = await client.post(settings.TRANSLATE_API_URL, json={"q": safe_title, "source": "auto", "target": target_lang})
                r2 = await client.post(settings.TRANSLATE_API_URL, json={"q": safe_body, "source": "auto", "target": target_lang}) if safe_body else None
                if r1.status_code == 200:
                    t_title = r1.json().get("translatedText", safe_title)
                    if r2 and r2.status_code == 200:
                        t_body = r2.json().get("translatedText", safe_body)
                    provider = "translate_api"
        except Exception:
            pass

    if provider == "extractive_local":
        # Local phrase substitution fallback + transparent label when external translation API is not configured
        phrase_dict = LOCAL_PHRASE_MAP.get(target_lang, {})

        def _sub(txt: str) -> str:
            out = txt
            for en_k, tr_v in phrase_dict.items():
                out = re.sub(rf"\b{re.escape(en_k)}\b", tr_v, out, flags=re.IGNORECASE)
            return out

        t_title = f"[{lang_name} Preview] {_sub(safe_title)}"
        t_body = _sub(safe_body) if safe_body else ""
        provider = "local_fallback"

    return t_title, t_body, provider


async def translate_content(
    conn: Any, source_type: str, source_id: str, title: str, body: str, target_lang: str
) -> dict[str, Any]:
    if target_lang not in {"en", "hi", "mr"}:
        target_lang = "en"

    cached = conn.execute(
        "SELECT * FROM translations WHERE source_type = ? AND source_id = ? AND target_language = ?",
        (source_type, source_id, target_lang),
    ).fetchone()
    if cached:
        return dict(cached)

    t_title, t_body, provider = await generate_translation(title, body, target_lang)

    tid = new_id()
    conn.execute(
        """
        INSERT INTO translations (id, source_type, source_id, target_language, translated_title, translated_body, provider)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_type, source_id, target_language) DO UPDATE SET
            translated_title = excluded.translated_title,
            translated_body = excluded.translated_body,
            provider = excluded.provider
        """,
        (tid, source_type, source_id, target_lang, t_title, t_body, provider),
    )
    return {
        "source_type": source_type,
        "source_id": source_id,
        "target_language": target_lang,
        "translated_title": t_title,
        "translated_body": t_body,
        "provider": provider,
    }
