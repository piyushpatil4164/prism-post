import logging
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
    OAUTH_STATE_COOKIE_NAME,
    attach_oauth_state_cookie,
    attach_session_cookie,
    clear_oauth_state_cookie,
    clear_session_cookie,
    create_oauth_state,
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
    verify_oauth_state,
)
from app.utils import send_email_async

logger = logging.getLogger("prism_post.auth")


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

        # Create email verification token inside DB transaction; send email after commit
        raw_verify_token = secrets.token_urlsafe(32)
        conn.execute(
            """
            INSERT INTO auth_tokens (id, user_id, token_hash, token_type, expires_at)
            VALUES (?, ?, ?, 'email_verify', ?)
            """,
            (new_id(), user_id, sha256_hex(raw_verify_token), utc_future_iso(86400)),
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
        return payload, signed_cookie, raw_verify_token

    payload, signed_cookie, raw_verify_token = await run_db_async(_work)
    verify_url = f"{settings.BASE_URL}/?verify_token={raw_verify_token}"
    sent = False
    if settings.is_email_configured():
        try:
            sent = await send_email_async(
                email,
                "Verify your Prism Post email",
                f"Welcome to Prism Post!\n\nVerify your email by opening:\n{verify_url}\n",
                email_type="verify_email",
            )
        except Exception as exc:
            logger.warning("Verification email dispatch failed (%s)", type(exc).__name__)
            sent = False

    payload["verification_sent"] = sent
    if not sent:
        if settings.allow_dev_tokens():
            payload["dev_verification_token"] = raw_verify_token
            payload["dev_verification_url"] = verify_url
        elif settings.is_email_configured():
            payload["message"] = (
                "Account created. Email verification delivery is temporarily unavailable; "
                "please try resending verification later."
            )
        else:
            payload["message"] = (
                "Account created. Email verification delivery is currently unavailable "
                "until an email provider is configured."
            )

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
            return {"already_verified": True}

        if not settings.is_email_configured() and not settings.allow_dev_tokens():
            raise HTTPException(
                status_code=503,
                detail="Email verification delivery is unavailable because an email provider is not configured on this server.",
            )

        token_id = new_id()
        raw_token = secrets.token_urlsafe(32)
        conn.execute(
            """
            INSERT INTO auth_tokens (id, user_id, token_hash, token_type, expires_at)
            VALUES (?, ?, ?, 'email_verify', ?)
            """,
            (token_id, user["id"], sha256_hex(raw_token), utc_future_iso(86400)),
        )
        return {
            "already_verified": False,
            "token_id": token_id,
            "email": user["email"],
            "raw_token": raw_token,
        }

    prep = await run_db_async(_work)
    if prep["already_verified"]:
        return JSONResponse({"message": "Your email is already verified."})

    verify_url = f"{settings.BASE_URL}/?verify_token={prep['raw_token']}"
    sent = False
    if settings.is_email_configured():
        try:
            sent = await send_email_async(
                prep["email"],
                "Verify your Prism Post email",
                f"Verify your email:\n{verify_url}\n",
                email_type="resend_verification",
            )
        except Exception as exc:
            logger.warning("Resend verification dispatch failed (%s)", type(exc).__name__)
            sent = False

    if not sent and not settings.allow_dev_tokens():
        try:
            await run_db_async(
                lambda conn: conn.execute("DELETE FROM auth_tokens WHERE id = ?", (prep["token_id"],))
            )
        except Exception:
            pass
        raise HTTPException(
            status_code=503,
            detail="Verification email could not be delivered right now. Please try again later.",
        )

    res = {"sent": sent, "message": "Verification email dispatched."}
    if not sent and settings.allow_dev_tokens():
        res["dev_verification_token"] = prep["raw_token"]
        res["dev_verification_url"] = verify_url
    return JSONResponse(res)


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
    if not settings.is_email_configured() and not settings.allow_dev_tokens():
        raise HTTPException(
            status_code=503,
            detail="Password reset is unavailable because an email provider is not configured on this server.",
        )

    def _work(conn):
        user = conn.execute("SELECT id, email FROM users WHERE email = ?", (email,)).fetchone()
        if not user:
            return None

        token_id = new_id()
        raw_token = secrets.token_urlsafe(32)
        conn.execute(
            """
            INSERT INTO auth_tokens (id, user_id, token_hash, token_type, expires_at)
            VALUES (?, ?, ?, 'password_reset', ?)
            """,
            (token_id, user["id"], sha256_hex(raw_token), utc_future_iso(3600)),
        )
        return {"token_id": token_id, "email": user["email"], "raw_token": raw_token}

    prep = await run_db_async(_work)
    generic_message = "If an account exists for that email, a reset link has been sent."
    if not prep:
        return JSONResponse({"message": generic_message})

    reset_url = f"{settings.BASE_URL}/?reset_token={prep['raw_token']}"
    sent = False
    if settings.is_email_configured():
        try:
            sent = await send_email_async(
                prep["email"],
                "Prism Post Password Reset",
                f"Reset your password using this link (valid for 1 hour):\n{reset_url}\n",
                email_type="password_reset",
            )
        except Exception as exc:
            logger.warning("Password reset dispatch failed (%s)", type(exc).__name__)
            sent = False

    if not sent and not settings.allow_dev_tokens():
        try:
            await run_db_async(
                lambda conn: conn.execute("DELETE FROM auth_tokens WHERE id = ?", (prep["token_id"],))
            )
        except Exception:
            pass
        raise HTTPException(
            status_code=503,
            detail="Password reset email could not be delivered right now. Please try again later.",
        )

    res: dict = {"message": generic_message, "sent": sent}
    if not sent and settings.allow_dev_tokens():
        res["dev_reset_token"] = prep["raw_token"]
        res["dev_reset_url"] = reset_url
    return JSONResponse(res)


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


def _oauth_error_response(status_code: int, detail: str, request: Request) -> JSONResponse:
    resp = JSONResponse({"detail": detail}, status_code=status_code)
    clear_oauth_state_cookie(resp, request)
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
    state = create_oauth_state()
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
    resp = RedirectResponse(url, status_code=302)
    attach_oauth_state_cookie(resp, state, request)
    return resp


async def google_oauth_callback(request: Request):
    if not settings.GOOGLE_CLIENT_ID or not settings.GOOGLE_CLIENT_SECRET:
        return _oauth_error_response(501, "Google OAuth is not configured.", request)

    oauth_err = request.query_params.get("error", "").strip().lower()
    if oauth_err:
        reason = "google_cancelled" if oauth_err == "access_denied" else "google_failed"
        resp = RedirectResponse(f"/?auth_error={reason}", status_code=302)
        clear_oauth_state_cookie(resp, request)
        return resp

    code = request.query_params.get("code", "").strip()
    state = request.query_params.get("state", "").strip()
    cookie_state = request.cookies.get(OAUTH_STATE_COOKIE_NAME, "").strip()
    if not verify_oauth_state(state, cookie_state) or not code or len(code) > 2048:
        return _oauth_error_response(400, "Invalid or expired OAuth state or authorization code.", request)

    try:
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
                logger.warning("Google OAuth token exchange failed with HTTP %s", token_resp.status_code)
                return _oauth_error_response(400, "Failed to exchange Google OAuth token.", request)
            token_data = token_resp.json()
            access_token = token_data.get("access_token") if isinstance(token_data, dict) else None
            if not isinstance(access_token, str) or not access_token:
                return _oauth_error_response(400, "Failed to exchange Google OAuth token.", request)

            userinfo_resp = await client.get(
                "https://openidconnect.googleapis.com/v1/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if userinfo_resp.status_code != 200:
                logger.warning("Google OAuth userinfo failed with HTTP %s", userinfo_resp.status_code)
                return _oauth_error_response(400, "Failed to retrieve Google user profile.", request)
            ginfo = userinfo_resp.json()
            if not isinstance(ginfo, dict):
                return _oauth_error_response(400, "Invalid Google user profile response.", request)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Google OAuth network/parse error (%s)", type(exc).__name__)
        return _oauth_error_response(502, "Could not complete Google authentication right now.", request)

    raw_sub = ginfo.get("sub")
    if not isinstance(raw_sub, str) or not raw_sub.strip() or len(raw_sub.strip()) > 255:
        return _oauth_error_response(400, "Google account identifier (sub) is missing or invalid.", request)
    google_id = raw_sub.strip()

    if ginfo.get("email_verified") is not True:
        return _oauth_error_response(403, "Google account email must be verified before signing in.", request)

    raw_email = ginfo.get("email")
    if not isinstance(raw_email, str) or not raw_email.strip():
        return _oauth_error_response(400, "Verified Google email address is required.", request)
    try:
        email = validate_email(raw_email)
    except HTTPException as exc:
        return _oauth_error_response(exc.status_code, str(exc.detail), request)

    raw_name = ginfo.get("name")
    display_name = (raw_name.strip() if isinstance(raw_name, str) else "") or email.split("@")[0]
    raw_pic = ginfo.get("picture")
    avatar_url = raw_pic.strip()[:500] if isinstance(raw_pic, str) and raw_pic.strip().startswith("https://") else ""

    def _link_or_create(conn) -> str:
        by_gid = conn.execute("SELECT * FROM users WHERE google_id = ?", (google_id,)).fetchone()
        by_email = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()

        if by_gid and by_email and by_gid["id"] != by_email["id"]:
            raise HTTPException(
                status_code=409,
                detail="This Google account conflicts with another existing email account.",
            )

        user_row = by_gid or by_email
        now_iso = utc_now_iso()
        if user_row:
            if user_row["is_banned"] or user_row["is_suspended"]:
                raise HTTPException(status_code=403, detail="Account access restricted.")
            existing_gid = (user_row["google_id"] or "").strip()
            if existing_gid and existing_gid != google_id:
                raise HTTPException(
                    status_code=409,
                    detail="This email is already linked to a different Google account.",
                )
            user_id = user_row["id"]
            conn.execute(
                "UPDATE users SET google_id = ?, email_verified = 1, updated_at = ? WHERE id = ?",
                (google_id, now_iso, user_id),
            )
        else:
            user_id = new_id()
            base_uname = "".join(c for c in email.split("@")[0].lower() if c.isalnum() or c == "_")[:20]
            if len(base_uname) < 3:
                base_uname = f"{base_uname}_citizen"[:20] if base_uname else "citizen"
            username = base_uname
            suffix = 1
            while conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
                username = f"{base_uname[:20]}_{suffix}"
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

        return create_session(conn, user_id)

    try:
        signed_cookie = await run_db_async(_link_or_create)
    except HTTPException as exc:
        return _oauth_error_response(exc.status_code, str(exc.detail), request)
    except Exception as exc:
        logger.error("Google OAuth database failure (%s)", type(exc).__name__)
        return _oauth_error_response(500, "Could not complete sign-in due to a server error.", request)

    resp = RedirectResponse("/", status_code=302)
    attach_session_cookie(resp, signed_cookie)
    clear_oauth_state_cookie(resp, request)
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
