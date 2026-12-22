import secrets
from urllib.parse import urlencode

import httpx
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import Route

from app.config import settings
from app.database import hash_password, new_id, run_db_async, verify_password
from app.security import (
    attach_session_cookie,
    clear_session_cookie,
    create_session,
    ensure_csrf_cookie,
    get_current_user,
    is_trusted_for_direct_publishing,
    require_user,
    revoke_session_from_request,
    sha256_hex,
    utc_future_iso,
    utc_now_iso,
    validate_email,
    validate_password,
    validate_username,
)
from app.utils import send_email_or_log


def _build_me_payload(conn, user: dict) -> dict:
    prefs = conn.execute("SELECT * FROM user_preferences WHERE user_id = ?", (user["id"],)).fetchone()
    unread_notif = conn.execute(
        "SELECT COUNT(*) AS c FROM notifications WHERE user_id = ? AND is_read = 0",
        (user["id"],),
    ).fetchone()["c"]
    unread_msgs = conn.execute(
        """
        SELECT COUNT(*) AS c
        FROM messages m
        JOIN conversation_participants cp ON cp.conversation_id = m.conversation_id
        WHERE cp.user_id = ? AND m.sender_id <> ? AND m.is_read = 0
        """,
        (user["id"], user["id"]),
    ).fetchone()["c"]
    followed_locs = [
        r["location_id"]
        for r in conn.execute("SELECT location_id FROM location_follows WHERE user_id = ?", (user["id"],)).fetchall()
    ]
    followed_cats = [
        r["category_id"]
        for r in conn.execute("SELECT category_id FROM category_follows WHERE user_id = ?", (user["id"],)).fetchall()
    ]
    return {
        "user": user,
        "preferences": dict(prefs) if prefs else {},
        "followed_locations": followed_locs,
        "followed_categories": followed_cats,
        "unread_notifications": unread_notif,
        "unread_messages": unread_msgs,
        "google_oauth_enabled": bool(settings.GOOGLE_CLIENT_ID and settings.GOOGLE_CLIENT_SECRET),
    }


async def register(request: Request):
    body = await request.json()
    username = validate_username(str(body.get("username", "")))
    email = validate_email(str(body.get("email", "")))
    password = validate_password(str(body.get("password", "")))
    display_name = str(body.get("display_name", "")).strip() or username
    if len(display_name) > 60:
        raise HTTPException(status_code=400, detail="Display name must be at most 60 characters.")
    location_id = body.get("location_id") or "loc-mumbai"

    def _work(conn):
        dup = conn.execute(
            "SELECT id, email, username FROM users WHERE email = ? OR username = ?",
            (email, username),
        ).fetchone()
        if dup:
            if dup["email"].lower() == email:
                raise HTTPException(status_code=409, detail="An account with this email already exists.")
            raise HTTPException(status_code=409, detail="This username is already taken.")

        loc_row = conn.execute("SELECT id, name FROM locations WHERE id = ?", (location_id,)).fetchone()
        if not loc_row:
            loc_row = conn.execute("SELECT id, name FROM locations WHERE id = 'loc-mumbai'").fetchone()

        user_id = new_id()
        conn.execute(
            "INSERT INTO users (id, username, email, password_hash, email_verified) VALUES (?, ?, ?, ?, 0)",
            (user_id, username, email, hash_password(password)),
        )
        conn.execute(
            """
            INSERT INTO profiles (user_id, display_name, location_id, location_label, show_location)
            VALUES (?, ?, ?, ?, 1)
            """,
            (user_id, display_name, loc_row["id"] if loc_row else None, loc_row["name"] if loc_row else ""),
        )
        conn.execute("INSERT INTO user_roles (user_id, role) VALUES (?, 'user')", (user_id,))
        conn.execute(
            "INSERT INTO user_preferences (user_id, selected_location_id) VALUES (?, ?)",
            (user_id, loc_row["id"] if loc_row else None),
        )

        # Create email verification token
        raw_verify_token = secrets.token_urlsafe(32)
        conn.execute(
            """
            INSERT INTO auth_tokens (id, user_id, token_hash, token_type, expires_at)
            VALUES (?, ?, ?, 'email_verify', ?)
            """,
            (new_id(), user_id, sha256_hex(raw_verify_token), utc_future_iso(86400)),
        )
        verify_url = f"{settings.BASE_URL}/?verify_token={raw_verify_token}"
        sent = send_email_or_log(
            email,
            "Verify your Prism Post email",
            f"Welcome to Prism Post!\n\nVerify your email by opening:\n{verify_url}\n",
        )

        signed_cookie = create_session(conn, user_id)
        user = conn.execute(
            """
            SELECT u.id, u.username, u.email, u.email_verified, u.created_at,
                   p.display_name, p.bio, p.avatar_url, p.location_id, p.location_label, p.show_location, p.is_verified_badge,
                   'user' AS role
            FROM users u JOIN profiles p ON p.user_id = u.id WHERE u.id = ?
            """,
            (user_id,),
        ).fetchone()
        user_dict = dict(user)
        user_dict["is_trusted_contributor"] = False
        payload = _build_me_payload(conn, user_dict)
        payload["verification_sent"] = sent
        if not sent:
            if settings.allow_dev_tokens():
                payload["dev_verification_token"] = raw_verify_token
                payload["dev_verification_url"] = verify_url
            else:
                payload["message"] = (
                    "Account created. Email verification delivery is currently unavailable "
                    "until an email provider is configured."
                )
        return payload, signed_cookie

    payload, signed_cookie = await run_db_async(_work)
    resp = JSONResponse(payload, status_code=201)
    attach_session_cookie(resp, signed_cookie)
    return resp


async def verify_email(request: Request):
    if request.method == "GET":
        token = request.query_params.get("token", "").strip()
    else:
        body = await request.json()
        token = str(body.get("token", "")).strip()

    if not token:
        raise HTTPException(status_code=400, detail="Verification token is required.")

    tok_hash = sha256_hex(token)
    now_iso = utc_now_iso()

    def _work(conn):
        row = conn.execute(
            """
            SELECT id, user_id FROM auth_tokens
            WHERE token_hash = ? AND token_type = 'email_verify' AND used_at IS NULL AND expires_at > ?
            """,
            (tok_hash, now_iso),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=400, detail="Verification link is invalid or expired.")

        conn.execute("UPDATE users SET email_verified = 1, updated_at = ? WHERE id = ?", (now_iso, row["user_id"]))
        conn.execute("UPDATE auth_tokens SET used_at = ? WHERE id = ?", (now_iso, row["id"]))

    await run_db_async(_work)
    return JSONResponse({"verified": True, "message": "Email verified successfully."})


async def resend_verification(request: Request):
    def _work(conn):
        user = require_user(conn, request)
        if user["email_verified"]:
            return {"message": "Your email is already verified."}

        if not settings.SMTP_HOST and not settings.allow_dev_tokens():
            raise HTTPException(
                status_code=503,
                detail="Email verification delivery is unavailable because an email provider is not configured on this server.",
            )

        raw_token = secrets.token_urlsafe(32)
        conn.execute(
            """
            INSERT INTO auth_tokens (id, user_id, token_hash, token_type, expires_at)
            VALUES (?, ?, ?, 'email_verify', ?)
            """,
            (new_id(), user["id"], sha256_hex(raw_token), utc_future_iso(86400)),
        )
        verify_url = f"{settings.BASE_URL}/?verify_token={raw_token}"
        sent = send_email_or_log(
            user["email"],
            "Verify your Prism Post email",
            f"Verify your email:\n{verify_url}\n",
        )
        if not sent and not settings.allow_dev_tokens():
            raise HTTPException(
                status_code=503,
                detail="Verification email could not be delivered right now. Please try again later.",
            )
        res = {"sent": sent, "message": "Verification email dispatched."}
        if not sent and settings.allow_dev_tokens():
            res["dev_verification_token"] = raw_token
            res["dev_verification_url"] = verify_url
        return res

    return JSONResponse(await run_db_async(_work))


async def login(request: Request):
    body = await request.json()
    identifier = str(body.get("identifier", "") or body.get("email", "")).strip().lower()
    password = str(body.get("password", ""))
    if not identifier or not password:
        raise HTTPException(status_code=400, detail="Email/username and password are required.")

    def _work(conn):
        user_row = conn.execute(
            "SELECT * FROM users WHERE email = ? OR username = ?",
            (identifier, identifier),
        ).fetchone()
        if not user_row or not verify_password(password, user_row["password_hash"]):
            raise HTTPException(status_code=401, detail="Invalid credentials.")
        if user_row["is_banned"]:
            raise HTTPException(status_code=403, detail="This account has been banned.")
        if user_row["is_suspended"]:
            raise HTTPException(status_code=403, detail="This account is currently suspended.")

        signed_cookie = create_session(conn, user_row["id"])
        user = conn.execute(
            """
            SELECT u.id, u.username, u.email, u.email_verified, u.created_at,
                   p.display_name, p.bio, p.avatar_url, p.location_id, p.location_label, p.show_location, p.is_verified_badge,
                   COALESCE(r.role, 'user') AS role
            FROM users u
            LEFT JOIN profiles p ON p.user_id = u.id
            LEFT JOIN user_roles r ON r.user_id = u.id
            WHERE u.id = ?
            """,
            (user_row["id"],),
        ).fetchone()
        user_dict = dict(user)
        user_dict["is_trusted_contributor"] = is_trusted_for_direct_publishing(conn, user_dict)
        return _build_me_payload(conn, user_dict), signed_cookie

    payload, signed_cookie = await run_db_async(_work)
    resp = JSONResponse(payload)
    attach_session_cookie(resp, signed_cookie)
    return resp


async def logout(request: Request):
    await run_db_async(lambda conn: revoke_session_from_request(conn, request))
    resp = JSONResponse({"logged_out": True})
    clear_session_cookie(resp)
    return resp


async def forgot_password(request: Request):
    body = await request.json()
    email = validate_email(str(body.get("email", "")))
    if not settings.SMTP_HOST and not settings.allow_dev_tokens():
        raise HTTPException(
            status_code=503,
            detail="Password reset is unavailable because an email provider is not configured on this server.",
        )

    def _work(conn):
        user = conn.execute("SELECT id, email FROM users WHERE email = ?", (email,)).fetchone()
        if not user:
            return {"message": "If an account exists for that email, a reset link has been sent."}

        raw_token = secrets.token_urlsafe(32)
        conn.execute(
            """
            INSERT INTO auth_tokens (id, user_id, token_hash, token_type, expires_at)
            VALUES (?, ?, ?, 'password_reset', ?)
            """,
            (new_id(), user["id"], sha256_hex(raw_token), utc_future_iso(3600)),
        )
        reset_url = f"{settings.BASE_URL}/?reset_token={raw_token}"
        sent = send_email_or_log(
            user["email"],
            "Prism Post Password Reset",
            f"Reset your password using this link (valid for 1 hour):\n{reset_url}\n",
        )
        if not sent and not settings.allow_dev_tokens():
            raise HTTPException(
                status_code=503,
                detail="Password reset email could not be delivered right now. Please try again later.",
            )
        res: dict = {"message": "If an account exists for that email, a reset link has been sent.", "sent": sent}
        if not sent and settings.allow_dev_tokens():
            res["dev_reset_token"] = raw_token
            res["dev_reset_url"] = reset_url
        return res

    return JSONResponse(await run_db_async(_work))


async def reset_password(request: Request):
    body = await request.json()
    token = str(body.get("token", "")).strip()
    new_password = validate_password(str(body.get("password", "")))
    if not token:
        raise HTTPException(status_code=400, detail="Reset token is required.")

    tok_hash = sha256_hex(token)
    now_iso = utc_now_iso()

    def _work(conn):
        row = conn.execute(
            """
            SELECT id, user_id FROM auth_tokens
            WHERE token_hash = ? AND token_type = 'password_reset' AND used_at IS NULL AND expires_at > ?
            """,
            (tok_hash, now_iso),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=400, detail="Password reset token is invalid or expired.")

        conn.execute(
            "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
            (hash_password(new_password), now_iso, row["user_id"]),
        )
        conn.execute("UPDATE auth_tokens SET used_at = ? WHERE id = ?", (now_iso, row["id"]))
        # Revoke active sessions on password reset
        conn.execute(
            "UPDATE auth_tokens SET used_at = ? WHERE user_id = ? AND token_type = 'session' AND used_at IS NULL",
            (now_iso, row["user_id"]),
        )

    await run_db_async(_work)
    return JSONResponse({"reset": True, "message": "Password updated. You can now sign in."})


async def me(request: Request):
    def _work(conn):
        user = get_current_user(conn, request)
        if not user:
            return None
        return _build_me_payload(conn, user)

    payload = await run_db_async(_work)
    if payload is None:
        return JSONResponse(
            {
                "user": None,
                "google_oauth_enabled": bool(settings.GOOGLE_CLIENT_ID and settings.GOOGLE_CLIENT_SECRET),
            }
        )
    resp = JSONResponse(payload)
    ensure_csrf_cookie(request, resp)
    return resp


async def google_oauth_start(request: Request):
    if not settings.GOOGLE_CLIENT_ID or not settings.GOOGLE_CLIENT_SECRET:
        return JSONResponse(
            {
                "configured": False,
                "error": "Google OAuth is not configured on this server. Set GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, and GOOGLE_REDIRECT_URI in .env.",
            },
            status_code=501,
        )
    state = secrets.token_urlsafe(24)
    params = {
        "client_id": settings.GOOGLE_CLIENT_ID,
        "redirect_uri": settings.GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "access_type": "online",
        "prompt": "select_account",
    }
    url = f"https://accounts.google.com/o/oauth2/v2/auth?{urlencode(params)}"
    resp = RedirectResponse(url)
    resp.set_cookie("prism_oauth_state", state, max_age=600, httponly=True, samesite="lax")
    return resp


async def google_oauth_callback(request: Request):
    if not settings.GOOGLE_CLIENT_ID or not settings.GOOGLE_CLIENT_SECRET:
        raise HTTPException(status_code=501, detail="Google OAuth is not configured.")

    code = request.query_params.get("code", "")
    state = request.query_params.get("state", "")
    cookie_state = request.cookies.get("prism_oauth_state", "")
    if not code or not state or state != cookie_state:
        raise HTTPException(status_code=400, detail="Invalid OAuth state or authorization code.")

    async with httpx.AsyncClient(timeout=15.0) as client:
        token_resp = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": settings.GOOGLE_CLIENT_ID,
                "client_secret": settings.GOOGLE_CLIENT_SECRET,
                "redirect_uri": settings.GOOGLE_REDIRECT_URI,
                "grant_type": "authorization_code",
            },
        )
        if token_resp.status_code != 200:
            raise HTTPException(status_code=400, detail="Failed to exchange Google OAuth token.")
        access_token = token_resp.json().get("access_token")

        userinfo_resp = await client.get(
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if userinfo_resp.status_code != 200:
            raise HTTPException(status_code=400, detail="Failed to retrieve Google user profile.")
        ginfo = userinfo_resp.json()

    google_id = str(ginfo.get("sub", ""))
    email = validate_email(str(ginfo.get("email", "")))
    display_name = str(ginfo.get("name", "")).strip() or email.split("@")[0]
    avatar_url = str(ginfo.get("picture", ""))

    with db_session() as conn:
        user_row = conn.execute(
            "SELECT * FROM users WHERE google_id = ? OR email = ?",
            (google_id, email),
        ).fetchone()
        if user_row:
            if user_row["is_banned"] or user_row["is_suspended"]:
                raise HTTPException(status_code=403, detail="Account access restricted.")
            user_id = user_row["id"]
            conn.execute(
                "UPDATE users SET google_id = ?, email_verified = 1 WHERE id = ?",
                (google_id, user_id),
            )
        else:
            user_id = new_id()
            base_uname = "".join(c for c in email.split("@")[0].lower() if c.isalnum() or c == "_")[:20] or "citizen"
            username = base_uname
            suffix = 1
            while conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
                username = f"{base_uname}_{suffix}"
                suffix += 1
            conn.execute(
                "INSERT INTO users (id, username, email, google_id, email_verified) VALUES (?, ?, ?, ?, 1)",
                (user_id, username, email, google_id),
            )
            conn.execute(
                """
                INSERT INTO profiles (user_id, display_name, avatar_url, location_id, location_label)
                VALUES (?, ?, ?, 'loc-mumbai', 'Mumbai')
                """,
                (user_id, display_name[:60], avatar_url),
            )
            conn.execute("INSERT INTO user_roles (user_id, role) VALUES (?, 'user')", (user_id,))
            conn.execute(
                "INSERT INTO user_preferences (user_id, selected_location_id) VALUES (?, 'loc-mumbai')",
                (user_id,),
            )

        signed_cookie = create_session(conn, user_id)

    resp = RedirectResponse("/")
    attach_session_cookie(resp, signed_cookie)
    resp.delete_cookie("prism_oauth_state")
    return resp


auth_routes = [
    Route("/api/auth/register", register, methods=["POST"]),
    Route("/api/auth/verify-email", verify_email, methods=["GET", "POST"]),
    Route("/api/auth/resend-verification", resend_verification, methods=["POST"]),
    Route("/api/auth/login", login, methods=["POST"]),
    Route("/api/auth/logout", logout, methods=["POST"]),
    Route("/api/auth/forgot-password", forgot_password, methods=["POST"]),
    Route("/api/auth/reset-password", reset_password, methods=["POST"]),
    Route("/api/auth/me", me, methods=["GET"]),
    Route("/api/auth/google", google_oauth_start, methods=["GET"]),
    Route("/api/auth/google/callback", google_oauth_callback, methods=["GET"]),
]
