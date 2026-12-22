from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.database import new_id, rows_to_dicts, run_db_async
from app.security import require_user, utc_now_iso


async def list_notifications(request: Request):
    def _work(conn):
        user = require_user(conn, request)
        rows = conn.execute(
            """
            SELECT n.*, u.username AS actor_username, p.display_name AS actor_display_name, p.avatar_url AS actor_avatar_url
            FROM notifications n
            LEFT JOIN users u ON u.id = n.actor_id
            LEFT JOIN profiles p ON p.user_id = n.actor_id
            WHERE n.user_id = ?
            ORDER BY n.created_at DESC
            LIMIT 60
            """,
            (user["id"],),
        ).fetchall()
        unread = conn.execute(
            "SELECT COUNT(*) AS c FROM notifications WHERE user_id = ? AND is_read = 0",
            (user["id"],),
        ).fetchone()["c"]
        return {"notifications": rows_to_dicts(rows), "unread_count": unread}

    return JSONResponse(await run_db_async(_work))


async def mark_all_notifications_read(request: Request):
    def _work(conn):
        user = require_user(conn, request)
        conn.execute("UPDATE notifications SET is_read = 1 WHERE user_id = ? AND is_read = 0", (user["id"],))
        return {"ok": True}

    return JSONResponse(await run_db_async(_work))


async def mark_notification_read(request: Request):
    nid = request.path_params["notification_id"]

    def _work(conn):
        user = require_user(conn, request)
        conn.execute("UPDATE notifications SET is_read = 1 WHERE id = ? AND user_id = ?", (nid, user["id"]))
        return {"ok": True}

    return JSONResponse(await run_db_async(_work))


def _pair_key(u1: str, u2: str) -> str:
    return ":".join(sorted([u1, u2]))


def _can_message(conn, sender_id: str, target_id: str) -> None:
    if sender_id == target_id:
        raise HTTPException(status_code=400, detail="Cannot message yourself.")
    target = conn.execute("SELECT id, is_banned, is_suspended FROM users WHERE id = ?", (target_id,)).fetchone()
    if not target or target["is_banned"]:
        raise HTTPException(status_code=404, detail="Recipient not found.")
    blocked = conn.execute(
        "SELECT 1 FROM user_blocks WHERE (blocker_id = ? AND blocked_id = ?) OR (blocker_id = ? AND blocked_id = ?)",
        (sender_id, target_id, target_id, sender_id),
    ).fetchone()
    if blocked:
        raise HTTPException(status_code=403, detail="Messaging is unavailable due to account block settings.")
    pref = conn.execute(
        "SELECT allow_messages_from FROM user_preferences WHERE user_id = ?", (target_id,)
    ).fetchone()
    policy = pref["allow_messages_from"] if pref else "everyone"
    if policy == "nobody":
        raise HTTPException(status_code=403, detail="This user has disabled incoming private messages.")
    if policy == "following":
        follows = conn.execute(
            "SELECT 1 FROM followers WHERE follower_id = ? AND following_id = ?",
            (target_id, sender_id),
        ).fetchone()
        if not follows:
            raise HTTPException(status_code=403, detail="This user only accepts messages from accounts they follow.")


async def list_conversations(request: Request):
    def _work(conn):
        user = require_user(conn, request)
        rows = conn.execute(
            """
            SELECT c.id, c.last_message_at,
                   other_u.id AS peer_id, other_u.username AS peer_username,
                   other_p.display_name AS peer_display_name, other_p.avatar_url AS peer_avatar_url,
                   other_p.is_verified_badge AS peer_verified_badge,
                   (SELECT m.body FROM messages m WHERE m.conversation_id = c.id ORDER BY m.created_at DESC LIMIT 1) AS last_message,
                   (SELECT COUNT(*) FROM messages m2 WHERE m2.conversation_id = c.id AND m2.sender_id <> ? AND m2.is_read = 0) AS unread_count
            FROM conversations c
            JOIN conversation_participants cp_me ON cp_me.conversation_id = c.id AND cp_me.user_id = ?
            JOIN conversation_participants cp_other ON cp_other.conversation_id = c.id AND cp_other.user_id <> ?
            JOIN users other_u ON other_u.id = cp_other.user_id
            JOIN profiles other_p ON other_p.user_id = other_u.id
            ORDER BY c.last_message_at DESC
            """,
            (user["id"], user["id"], user["id"]),
        ).fetchall()
        return {"conversations": rows_to_dicts(rows)}

    return JSONResponse(await run_db_async(_work))


async def start_conversation(request: Request):
    body = await request.json()
    target_user_id = str(body.get("user_id", "")).strip()
    target_username = str(body.get("username", "")).strip().lower()

    def _work(conn):
        nonlocal target_user_id
        user = require_user(conn, request)
        if not target_user_id and target_username:
            row = conn.execute("SELECT id FROM users WHERE username = ?", (target_username,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="User not found.")
            target_user_id = row["id"]

        _can_message(conn, user["id"], target_user_id)
        pkey = _pair_key(user["id"], target_user_id)
        existing = conn.execute("SELECT id FROM conversations WHERE participant_key = ?", (pkey,)).fetchone()
        if existing:
            return {"conversation_id": existing["id"]}, 200

        cid = new_id()
        now = utc_now_iso()
        conn.execute(
            "INSERT INTO conversations (id, participant_key, last_message_at, created_at) VALUES (?, ?, ?, ?)",
            (cid, pkey, now, now),
        )
        conn.execute(
            "INSERT INTO conversation_participants (conversation_id, user_id) VALUES (?, ?)",
            (cid, user["id"]),
        )
        conn.execute(
            "INSERT INTO conversation_participants (conversation_id, user_id) VALUES (?, ?)",
            (cid, target_user_id),
        )
        return {"conversation_id": cid}, 201

    payload, status_code = await run_db_async(_work)
    return JSONResponse(payload, status_code=status_code)


async def conversation_messages(request: Request):
    cid = request.path_params["conversation_id"]
    if request.method == "GET":
        def _work_get(conn):
            user = require_user(conn, request)
            member = conn.execute(
                "SELECT 1 FROM conversation_participants WHERE conversation_id = ? AND user_id = ?",
                (cid, user["id"]),
            ).fetchone()
            if not member:
                raise HTTPException(status_code=403, detail="You are not a participant in this conversation.")
            conn.execute(
                "UPDATE messages SET is_read = 1 WHERE conversation_id = ? AND sender_id <> ? AND is_read = 0",
                (cid, user["id"]),
            )
            rows = conn.execute(
                """
                SELECT m.*, u.username AS sender_username, p.display_name AS sender_display_name
                FROM messages m
                JOIN users u ON u.id = m.sender_id
                JOIN profiles p ON p.user_id = u.id
                WHERE m.conversation_id = ?
                ORDER BY m.created_at ASC
                LIMIT 200
                """,
                (cid,),
            ).fetchall()
            return {"messages": rows_to_dicts(rows)}

        return JSONResponse(await run_db_async(_work_get))

    body_json = await request.json()
    text = str(body_json.get("body", "")).strip()
    if not text or len(text) > 2000:
        raise HTTPException(status_code=400, detail="Message must be 1-2000 characters.")

    def _work_post(conn):
        user = require_user(conn, request)
        member = conn.execute(
            "SELECT 1 FROM conversation_participants WHERE conversation_id = ? AND user_id = ?",
            (cid, user["id"]),
        ).fetchone()
        if not member:
            raise HTTPException(status_code=403, detail="You are not a participant in this conversation.")
        other = conn.execute(
            "SELECT user_id FROM conversation_participants WHERE conversation_id = ? AND user_id <> ?",
            (cid, user["id"]),
        ).fetchone()
        if other:
            _can_message(conn, user["id"], other["user_id"])

        mid = new_id()
        now = utc_now_iso()
        conn.execute(
            "INSERT INTO messages (id, conversation_id, sender_id, body, is_read, created_at) VALUES (?, ?, ?, ?, 0, ?)",
            (mid, cid, user["id"], text, now),
        )
        conn.execute("UPDATE conversations SET last_message_at = ? WHERE id = ?", (now, cid))
        msg_row = conn.execute(
            """
            SELECT m.*, u.username AS sender_username, p.display_name AS sender_display_name
            FROM messages m
            JOIN users u ON u.id = m.sender_id
            JOIN profiles p ON p.user_id = u.id
            WHERE m.id = ?
            """,
            (mid,),
        ).fetchone()
        return {"message": dict(msg_row)}

    return JSONResponse(await run_db_async(_work_post), status_code=201)


async def submit_report(request: Request):
    body = await request.json()
    target_type = str(body.get("target_type", "")).strip()
    target_id = str(body.get("target_id", "")).strip()
    reason = str(body.get("reason", "")).strip()
    details = str(body.get("details", "")).strip()[:1500]

    allowed_reasons = {
        "misleading", "harassment", "hate_speech", "spam",
        "inappropriate", "dangerous_misinfo", "privacy_violation", "other",
    }
    if target_type not in {"post", "comment", "user", "story", "civic_issue", "group_post", "poll", "event"}:
        raise HTTPException(status_code=400, detail="Invalid report target type.")
    if reason not in allowed_reasons:
        raise HTTPException(status_code=400, detail="Invalid report reason.")
    if not target_id:
        raise HTTPException(status_code=400, detail="Target ID is required.")

    def _work(conn):
        user = require_user(conn, request)
        rid = new_id()
        conn.execute(
            """
            INSERT INTO reports (id, reporter_id, target_type, target_id, reason, details)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (rid, user["id"], target_type, target_id, reason, details),
        )
        if target_type == "post" and reason in {"misleading", "dangerous_misinfo"}:
            # Automatically flag unverified posts for review when misleading info is reported
            conn.execute(
                """
                UPDATE posts SET verification_status = 'under_review', updated_at = ?
                WHERE id = ? AND verification_status = 'community_submitted'
                """,
                (utc_now_iso(), target_id),
            )
        return {"report_id": rid, "status": "pending"}

    return JSONResponse(await run_db_async(_work), status_code=201)


social_routes = [
    Route("/api/notifications", list_notifications, methods=["GET"]),
    Route("/api/notifications/read-all", mark_all_notifications_read, methods=["POST"]),
    Route("/api/notifications/{notification_id}/read", mark_notification_read, methods=["POST"]),
    Route("/api/conversations", list_conversations, methods=["GET"]),
    Route("/api/conversations", start_conversation, methods=["POST"]),
    Route("/api/conversations/{conversation_id}/messages", conversation_messages, methods=["GET", "POST"]),
    Route("/api/reports", submit_report, methods=["POST"]),
]
