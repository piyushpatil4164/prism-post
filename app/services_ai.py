import json
import re
from typing import Any

import httpx

from app.config import settings
from app.database import new_id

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
    if settings.GROQ_API_KEY:
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                r = await client.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {settings.GROQ_API_KEY}"},
                    json={
                        "model": settings.AI_MODEL,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        "temperature": 0.2,
                        "max_tokens": 450,
                    },
                )
                if r.status_code == 200:
                    return r.json()["choices"][0]["message"]["content"].strip(), "groq"
        except Exception:
            pass

    if settings.OPENAI_API_KEY:
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                r = await client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {settings.OPENAI_API_KEY}"},
                    json={
                        "model": "gpt-4o-mini",
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        "temperature": 0.2,
                        "max_tokens": 450,
                    },
                )
                if r.status_code == 200:
                    return r.json()["choices"][0]["message"]["content"].strip(), "openai"
        except Exception:
            pass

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


async def summarize_live_story(conn: Any, story_id: str, language: str = "en") -> dict[str, Any]:
    story = conn.execute(
        """
        SELECT ls.*, l.name AS location_name, c.name AS category_name
        FROM live_stories ls
        JOIN locations l ON l.id = ls.location_id
        JOIN categories c ON c.id = ls.category_id
        WHERE ls.id = ? AND ls.is_removed = 0
        """,
        (story_id,),
    ).fetchone()
    if not story:
        return {"error": "Story not found"}

    updates = conn.execute(
        """
        SELECT su.id, su.post_id, su.update_type, su.headline, su.body, su.verification_status, su.created_at,
               u.username AS contributor_username
        FROM story_updates su
        JOIN users u ON u.id = su.contributor_id
        WHERE su.story_id = ? AND su.is_removed = 0
        ORDER BY su.created_at ASC
        """,
        (story_id,),
    ).fetchall()

    source_links = [
        {
            "update_id": u["id"],
            "post_id": u["post_id"],
            "headline": u["headline"],
            "verification_status": u["verification_status"],
            "created_at": u["created_at"],
            "url": f"#post/{u['post_id']}" if u["post_id"] else f"#stories/{story_id}",
        }
        for u in updates
    ]

    context_lines = [
        f"[{u['created_at']} | {u['verification_status']} | {u['update_type']}] {u['headline']}: {u['body']}"
        for u in updates
    ]
    lang_label = LANG_NAMES.get(language, "English")
    llm_text, provider = await _call_llm(
        f"You are an objective news assistant for Prism Post. Summarize strictly from the provided updates in {lang_label}. "
        "Do NOT invent facts or claim unverified reports are verified. Note what is Verified vs Community Submitted.",
        f"Story: {story['title']} ({story['location_name']} - {story['category_name']})\nUpdates:\n" + "\n".join(context_lines),
    )

    if not llm_text:
        verified_cnt = sum(1 for u in updates if u["verification_status"] == "verified")
        comm_cnt = len(updates) - verified_cnt
        bullets = [f"- {u['headline']} ({u['verification_status'].replace('_', ' ')})" for u in updates[:5]]
        llm_text = (
            f"AI Extractive Summary ({story['location_name']} · {len(updates)} updates: "
            f"{verified_cnt} verified, {comm_cnt} community/other):\n" + ("\n".join(bullets) if bullets else story["summary"])
        )

    conn.execute(
        """
        INSERT INTO ai_summaries (id, target_type, target_id, language, summary_text, source_links_json, provider)
        VALUES (?, 'story', ?, ?, ?, ?, ?)
        ON CONFLICT(target_type, target_id, language) DO UPDATE SET
            summary_text = excluded.summary_text,
            source_links_json = excluded.source_links_json,
            provider = excluded.provider,
            created_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
        """,
        (new_id(), story_id, language, llm_text, json.dumps(source_links), provider),
    )
    return {
        "summary": llm_text,
        "provider": provider,
        "ai_disclaimer": "AI-generated summary based strictly on submitted updates. Check individual update badges for verification status.",
        "source_links": source_links,
    }


async def answer_story_context(conn: Any, story_id: str, question: str) -> dict[str, Any]:
    updates = conn.execute(
        """
        SELECT id, post_id, headline, body, verification_status, created_at
        FROM story_updates
        WHERE story_id = ? AND is_removed = 0
        ORDER BY created_at ASC
        """,
        (story_id,),
    ).fetchall()
    if not updates:
        return {
            "answer": "No updates are available yet for this story to answer your question.",
            "provider": "extractive_local",
            "citations": [],
        }

    q_tokens = _tokenize(question)
    scored = []
    for u in updates:
        u_tokens = _tokenize(f"{u['headline']} {u['body']}")
        overlap = len(q_tokens & u_tokens)
        scored.append((overlap, dict(u)))
    scored.sort(key=lambda x: x[0], reverse=True)
    top = [item for _, item in scored[:3]]

    context = "\n".join(
        f"[{u['created_at']} | {u['verification_status']}] {u['headline']}: {u['body']}"
        for u in updates
    )
    llm_answer, provider = await _call_llm(
        "Answer the reader's question using ONLY the provided Prism Post story updates. "
        "If the updates don't contain the answer, say so clearly. Never invent facts or declare unverified claims verified.",
        f"Story Updates:\n{context}\n\nQuestion: {question}",
    )
    if not llm_answer:
        snippets = "; ".join(f"{u['headline']} ({u['verification_status'].replace('_', ' ')})" for u in top)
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
