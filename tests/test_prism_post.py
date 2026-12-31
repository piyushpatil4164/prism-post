import asyncio
import io
import os
import re
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from pathlib import Path

import httpx
from PIL import Image

# Configure isolated temporary database & uploads directory before importing app
_TMP_DIR = tempfile.TemporaryDirectory()
os.environ["PRISM_DB_PATH"] = str(Path(_TMP_DIR.name) / "test_prism.db")
os.environ["PRISM_UPLOADS_DIR"] = str(Path(_TMP_DIR.name) / "uploads")
os.environ.setdefault("PRISM_ADMIN_PASSWORD", "TestAdmin!2026")

from app.backup import (  # noqa: E402
    BackupLockedError,
    InsufficientDiskSpaceError,
    _enforce_retention_and_quota,
    create_backup,
    get_backup_health,
    list_backups,
    restore_backup,
    run_scheduled_backup_if_due,
    verify_sqlite_file,
)
from app.config import Settings, settings  # noqa: E402
from app.database import db_session, get_connection, init_db, run_db, shutdown_db  # noqa: E402
from app.main import create_app  # noqa: E402
from starlette.requests import Request as StarletteRequest
from app.security import get_client_ip, rate_limiter  # noqa: E402


def _make_png_bytes(color=(37, 99, 235)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (320, 240), color)
    img.save(buf, format="PNG")
    return buf.getvalue()


class _SyncASGIClient:
    """Thin synchronous wrapper over httpx.AsyncClient + ASGITransport with persistent cookies."""

    def __init__(self, app):
        self.runner = asyncio.Runner()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        )

    def request(self, method: str, url: str, auto_csrf: bool = True, **kwargs):
        if auto_csrf and method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
            headers = dict(kwargs.pop("headers", {}) or {})
            csrf = self.client.cookies.get("prism_csrf")
            if csrf and "X-CSRF-Token" not in headers and "x-csrf-token" not in headers:
                headers["X-CSRF-Token"] = csrf
            kwargs["headers"] = headers
        return self.runner.run(self.client.request(method, url, **kwargs))

    def get(self, url: str, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs):
        return self.request("POST", url, **kwargs)

    def put(self, url: str, **kwargs):
        return self.request("PUT", url, **kwargs)

    def delete(self, url: str, **kwargs):
        return self.request("DELETE", url, **kwargs)

    def close(self):
        self.runner.run(self.client.aclose())
        self.runner.close()


class PrismPostEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.app = create_app()
        cls.client = _SyncASGIClient(cls.app)

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        _TMP_DIR.cleanup()

    def setUp(self):
        rate_limiter.reset()

    def test_01_health_and_frontend_assets(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("PRISM POST", r.text)
        self.assertEqual(self.client.get("/api/health").status_code, 200)
        self.assertEqual(self.client.get("/static/assets/logo-mark.svg").status_code, 200)
        self.assertEqual(self.client.get("/static/assets/logo-full.svg").status_code, 200)

    def test_02_locations_mumbai_and_entire_palghar(self):
        r = self.client.get("/api/locations")
        self.assertEqual(r.status_code, 200)
        names = {loc["name"] for loc in r.json()["locations"]}
        for required in [
            "Mumbai", "Palghar District", "Vasai", "Virar", "Nalasopara",
            "Palghar", "Boisar", "Dahanu", "Jawhar", "Wada", "Vikramgad", "Mokhada", "Talasari",
        ]:
            self.assertIn(required, names)

        near = self.client.get("/api/locations/nearest?lat=19.6967&lng=72.7699")
        self.assertEqual(near.status_code, 200)
        self.assertIn("Palghar", near.json()["nearest"]["name"])

    def test_03_registration_email_verify_login_reset_and_google_oauth_check(self):
        # 1. Default behavior (PRISM_ALLOW_DEV_TOKENS disabled): never expose dev tokens
        orig_env = {k: os.environ.get(k) for k in ("PRISM_ALLOW_DEV_TOKENS", "PRISM_ENV", "RAILWAY_ENVIRONMENT", "PRISM_BASE_URL")}
        try:
            for k in orig_env:
                os.environ.pop(k, None)
            self.assertFalse(settings.allow_dev_tokens())

            prod_reg = self.client.post(
                "/api/auth/register",
                json={
                    "username": "prod_safe_user",
                    "display_name": "Prod Safe",
                    "email": "prodsafe@example.com",
                    "password": "Password123",
                    "location_id": "loc-mumbai",
                },
            )
            self.assertEqual(prod_reg.status_code, 201)
            prod_data = prod_reg.json()
            self.assertFalse(prod_data["verification_sent"])
            self.assertNotIn("dev_verification_token", prod_data)
            self.assertNotIn("dev_verification_url", prod_data)

            # Resend-verification fails safely without exposing a token
            resend_fail = self.client.post("/api/auth/resend-verification")
            self.assertEqual(resend_fail.status_code, 503)
            self.assertNotIn("dev_verification_token", resend_fail.json())
            self.assertNotIn("dev_verification_url", resend_fail.json())

            # Forgot-password fails safely without exposing a reset token (even for unknown emails)
            fp_fail = self.client.post("/api/auth/forgot-password", json={"email": "prodsafe@example.com"})
            self.assertEqual(fp_fail.status_code, 503)
            self.assertNotIn("dev_reset_token", fp_fail.json())
            self.assertNotIn("dev_reset_url", fp_fail.json())
            self.client.post("/api/auth/logout")

            # 2. Production guardrails: even if PRISM_ALLOW_DEV_TOKENS=1, production signals block dev tokens
            os.environ["PRISM_ALLOW_DEV_TOKENS"] = "1"
            os.environ["PRISM_ENV"] = "production"
            self.assertFalse(settings.allow_dev_tokens())
            os.environ.pop("PRISM_ENV", None)
            os.environ["RAILWAY_ENVIRONMENT"] = "production"
            self.assertFalse(settings.allow_dev_tokens())
            os.environ.pop("RAILWAY_ENVIRONMENT", None)
            os.environ["PRISM_BASE_URL"] = "https://prism-post-web-production.up.railway.app"
            self.assertFalse(settings.allow_dev_tokens())
            fp_prod = self.client.post("/api/auth/forgot-password", json={"email": "prodsafe@example.com"})
            self.assertEqual(fp_prod.status_code, 503)
            self.assertNotIn("dev_reset_token", fp_prod.json())

            # 3. Local dev opt-in: PRISM_ALLOW_DEV_TOKENS=1 on localhost enables local dev flow
            os.environ["PRISM_BASE_URL"] = "http://127.0.0.1:8000"
            self.assertTrue(settings.allow_dev_tokens())

            reg = self.client.post(
                "/api/auth/register",
                json={
                    "username": "ananya_palghar",
                    "display_name": "Ananya Joshi",
                    "email": "ananya@example.com",
                    "password": "Password123",
                    "location_id": "loc-palghar",
                },
            )
            self.assertEqual(reg.status_code, 201)
            data = reg.json()
            self.assertEqual(data["user"]["username"], "ananya_palghar")
            self.assertEqual(data["user"]["email_verified"], 0)
            v_token = data["dev_verification_token"]

            # Resend verification works in local dev mode and creates fresh valid token
            resend_ok = self.client.post("/api/auth/resend-verification")
            self.assertEqual(resend_ok.status_code, 200)
            self.assertIn("dev_verification_token", resend_ok.json())

            # Invalid verification token fails safely
            bad_ver = self.client.post("/api/auth/verify-email", json={"token": "invalid-token"})
            self.assertEqual(bad_ver.status_code, 400)

            ver = self.client.post("/api/auth/verify-email", json={"token": v_token})
            self.assertEqual(ver.status_code, 200)
            self.assertEqual(self.client.get("/api/auth/me").json()["user"]["email_verified"], 1)

            # Reusing an already-used verification token fails
            reuse_ver = self.client.post("/api/auth/verify-email", json={"token": v_token})
            self.assertEqual(reuse_ver.status_code, 400)

            fp = self.client.post("/api/auth/forgot-password", json={"email": "ananya@example.com"})
            self.assertEqual(fp.status_code, 200)
            r_token = fp.json()["dev_reset_token"]
            rp = self.client.post("/api/auth/reset-password", json={"token": r_token, "password": "NewPassword123"})
            self.assertEqual(rp.status_code, 200)

            # Old session was revoked by password reset
            self.assertIsNone(self.client.get("/api/auth/me").json()["user"])

            # Reusing reset token fails
            self.assertEqual(
                self.client.post("/api/auth/reset-password", json={"token": r_token, "password": "OtherPassword123"}).status_code,
                400,
            )

            # Login with new password preserves session validation
            login = self.client.post("/api/auth/login", json={"identifier": "ananya@example.com", "password": "NewPassword123"})
            self.assertEqual(login.status_code, 200)
            self.assertEqual(self.client.get("/api/auth/me").json()["user"]["username"], "ananya_palghar")

            # 4. When SMTP succeeds, tokens are never leaked even if PRISM_ALLOW_DEV_TOKENS=1
            with patch.object(settings, "EMAIL_PROVIDER", "smtp"), \
                 patch.object(settings, "SMTP_HOST", "smtp.example.local"), \
                 patch("app.utils.send_email_or_log", return_value=True):
                fp_smtp = self.client.post("/api/auth/forgot-password", json={"email": "ananya@example.com"})
                self.assertEqual(fp_smtp.status_code, 200)
                self.assertTrue(fp_smtp.json()["sent"])
                self.assertNotIn("dev_reset_token", fp_smtp.json())
        finally:
            for k, val in orig_env.items():
                if val is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = val

        g_res = self.client.get("/api/auth/google")
        self.assertEqual(g_res.status_code, 501)
        self.assertFalse(g_res.json()["configured"])

    def test_04_publish_post_media_upload_edit_and_anonymous_rules(self):
        self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})

        bad_anon = self.client.post(
            "/api/posts",
            data={
                "caption": "Local cricket match",
                "category_id": "cat-sports",
                "location_id": "loc-dahanu",
                "is_anonymous": "1",
            },
        )
        self.assertEqual(bad_anon.status_code, 400)

        png = _make_png_bytes()
        pub = self.client.post(
            "/api/posts",
            data={
                "caption": "Water pipeline repair completed near Boisar station",
                "description": "Municipal crew restored normal pressure this morning. #Boisar #WaterSupply",
                "category_id": "cat-issues",
                "location_id": "loc-boisar",
                "location_label": "Boisar Station West",
                "is_approximate_location": "1",
            },
            files=[("media", ("boisar_pipe.png", png, "image/png"))],
        )
        self.assertEqual(pub.status_code, 201)
        post = pub.json()["post"]
        self.assertEqual(post["verification_status"], "community_submitted")
        self.assertEqual(len(post["media"]), 1)
        self.assertTrue(post["location"]["is_approximate"])
        self.assertEqual(self.client.get(post["media"][0]["url"]).status_code, 200)

        upd = self.client.put(
            f"/api/posts/{post['id']}",
            json={"caption": "Water pipeline repair completed near Boisar Station West"},
        )
        self.assertEqual(upd.status_code, 200)
        self.assertIn("West", upd.json()["post"]["caption"])

        anon_pub = self.client.post(
            "/api/posts",
            data={
                "caption": "Unlit manhole cover near Palghar Market Lane",
                "description": "Needs urgent barricade before evening rush. #Palghar #PublicSafety",
                "category_id": "cat-safety",
                "location_id": "loc-palghar",
                "is_anonymous": "1",
            },
        )
        self.assertEqual(anon_pub.status_code, 201)
        anon_post = anon_pub.json()["post"]
        self.assertTrue(anon_post["is_anonymous"])
        self.assertIsNone(anon_post["author"]["id"])
        self.assertEqual(anon_post["author"]["username"], "anonymous")
        self.assertNotIn("mod_attributed_username", anon_post["author"])

        self.__class__.created_post_id = post["id"]
        self.__class__.anon_post_id = anon_post["id"]

    def test_05_feeds_search_and_social_interactions(self):
        self.client.post(
            "/api/auth/register",
            json={
                "username": "vikram_virar",
                "display_name": "Vikram More",
                "email": "vikram@example.com",
                "password": "Password123",
                "location_id": "loc-virar",
            },
        )

        self.assertEqual(self.client.get("/api/posts?feed=for_you").status_code, 200)
        self.assertEqual(self.client.get("/api/posts?feed=latest").status_code, 200)
        self.assertEqual(self.client.get("/api/posts?feed=trending").status_code, 200)
        self.assertEqual(self.client.get("/api/posts?feed=nearby&location_id=loc-palghar-dist").status_code, 200)
        explore = self.client.get("/api/explore?location_id=loc-palghar").json()
        self.assertIn("spotlights", explore)

        pid = self.__class__.created_post_id
        like_r = self.client.post(f"/api/posts/{pid}/like")
        self.assertEqual(like_r.status_code, 200)
        self.assertTrue(like_r.json()["liked"])

        cmt1 = self.client.post(f"/api/posts/{pid}/comments", json={"body": "Thanks for confirming!"})
        self.assertEqual(cmt1.status_code, 201)
        cid1 = cmt1.json()["comment"]["id"]

        reply = self.client.post(
            f"/api/posts/{pid}/comments",
            json={"body": "Pressure is normal here too.", "parent_comment_id": cid1},
        )
        self.assertEqual(reply.status_code, 201)

        save_r = self.client.post(f"/api/posts/{pid}/save")
        self.assertTrue(save_r.json()["saved"])
        saved_list = self.client.get("/api/users/me/saved").json()["posts"]
        self.assertTrue(any(p["id"] == pid for p in saved_list))

        share_r = self.client.post(f"/api/posts/{pid}/share")
        self.assertGreaterEqual(share_r.json()["shares_count"], 1)

        ananya = self.client.get("/api/users/ananya_palghar").json()["profile"]
        fol = self.client.post(f"/api/users/{ananya['id']}/follow")
        self.assertTrue(fol.json()["following"])

        s1 = self.client.get("/api/posts?q=pipeline&location_id=loc-boisar").json()["posts"]
        self.assertTrue(any(p["id"] == pid for p in s1))
        s2 = self.client.get("/api/posts?hashtag=watersupply").json()["posts"]
        self.assertTrue(any(p["id"] == pid for p in s2))
        s3 = self.client.get("/api/users/search?q=ananya").json()["users"]
        self.assertTrue(any(u["username"] == "ananya_palghar" for u in s3))

        self.assertEqual(self.client.get("/api/admin/overview").status_code, 403)

    def test_06_messaging_notifications_reporting_verification_and_admin(self):
        conv = self.client.post("/api/conversations", json={"username": "ananya_palghar"})
        self.assertEqual(conv.status_code, 201)
        cid = conv.json()["conversation_id"]
        msg = self.client.post(f"/api/conversations/{cid}/messages", json={"body": "Hello Ananya, saw your Boisar report!"})
        self.assertEqual(msg.status_code, 201)

        pid = self.__class__.created_post_id
        ev = self.client.post(f"/api/posts/{pid}/evidence", json={"evidence_text": "Seen municipal team on site at 8:30 AM."})
        self.assertEqual(ev.status_code, 201)

        rep = self.client.post(
            "/api/reports",
            json={"target_type": "post", "target_id": self.__class__.anon_post_id, "reason": "misleading", "details": "Needs check"},
        )
        self.assertEqual(rep.status_code, 201)
        rep_id = rep.json()["report_id"]

        self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})
        notifs = self.client.get("/api/notifications").json()["notifications"]
        self.assertGreater(len(notifs), 0)
        msgs = self.client.get(f"/api/conversations/{cid}/messages").json()["messages"]
        self.assertEqual(len(msgs), 1)
        ananya_saved = self.client.get("/api/users/me/saved").json()["posts"]
        self.assertFalse(any(p["id"] == pid for p in ananya_saved))

        adm_login = self.client.post("/api/auth/login", json={"identifier": settings.ADMIN_EMAIL, "password": settings.ADMIN_PASSWORD})
        self.assertEqual(adm_login.status_code, 200)

        ov = self.client.get("/api/admin/overview")
        self.assertEqual(ov.status_code, 200)
        self.assertGreaterEqual(ov.json()["stats"]["pending_reports"], 1)

        adm_posts = self.client.get("/api/admin/posts?anonymous=1").json()["posts"]
        target_anon = next(p for p in adm_posts if p["id"] == self.__class__.anon_post_id)
        self.assertEqual(target_anon["author"]["mod_attributed_username"], "ananya_palghar")

        ver = self.client.post(f"/api/admin/posts/{pid}/verify", json={"verification_status": "verified", "notes": "Confirmed."})
        self.assertEqual(ver.status_code, 200)
        self.assertEqual(self.client.get(f"/api/posts/{pid}").json()["post"]["verification_status"], "verified")

        rev = self.client.post(f"/api/admin/reports/{rep_id}/review", json={"status": "resolved", "review_notes": "Checked"})
        self.assertEqual(rev.status_code, 200)

        new_loc = self.client.post(
            "/api/admin/locations",
            json={"name": "Kelve Beach", "district": "Palghar", "state": "Maharashtra", "country": "India", "is_primary_coverage": True},
        )
        self.assertEqual(new_loc.status_code, 201)
        new_cat = self.client.post(
            "/api/admin/categories",
            json={"name": "Environment & Ecology", "description": "Coastal conservation & green updates", "allow_anonymous": False},
        )
        self.assertEqual(new_cat.status_code, 201)

    def test_07_prism_map_my_locations_and_advanced_search(self):
        self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})

        # Follow multiple locations -> My Locations
        self.client.post("/api/locations/loc-boisar/follow")
        self.client.post("/api/locations/loc-palghar/follow")
        my_locs = self.client.get("/api/locations/following").json()["locations"]
        loc_ids = {l["id"] for l in my_locs}
        self.assertIn("loc-boisar", loc_ids)
        self.assertIn("loc-palghar", loc_ids)

        my_feed = self.client.get("/api/posts?feed=my_locations").json()["posts"]
        self.assertGreaterEqual(len(my_feed), 1)

        # Prism Map endpoint returns event coordinates without private user info
        m_res = self.client.get("/api/map/posts?location_id=loc-boisar")
        self.assertEqual(m_res.status_code, 200)
        self.assertTrue(any(p["location"]["latitude"] is not None for p in m_res.json()["posts"]))

        # Unified search across stories, civic issues, groups, events
        all_s = self.client.get("/api/search/all?q=Boisar").json()
        self.assertIn("groups", all_s)
        self.assertIn("civic_issues", all_s)

    def test_08_live_stories_civic_watch_groups_polls_events_and_pulse(self):
        self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})
        pid = self.__class__.created_post_id

        # Create Live Story from post & add update with photo
        st_res = self.client.post("/api/stories", json={"title": "Boisar Water Supply Restoration", "post_id": pid, "force_create": True})
        self.assertEqual(st_res.status_code, 201)
        sid = st_res.json()["story_id"]

        png = _make_png_bytes((13, 148, 136))
        upd_res = self.client.post(
            f"/api/stories/{sid}/updates",
            data={"headline": "Tank pressure stabilized across Sector 2", "body": "Confirmed by residents.", "update_type": "photo"},
            files=[("media", ("tank.png", png, "image/png"))],
        )
        self.assertEqual(upd_res.status_code, 201)
        self.assertEqual(self.client.get(f"/api/stories/{sid}").json()["story"]["updates_count"], 2)

        # Save story & follow story
        self.assertTrue(self.client.post(f"/api/stories/{sid}/save").json()["saved"])
        saved_stories = self.client.get("/api/stories?saved=1").json()["stories"]
        self.assertTrue(any(s["id"] == sid for s in saved_stories))

        # AI Summary & Context Q&A grounded in story updates
        ai_sum = self.client.post(f"/api/stories/{sid}/ai-summary", json={"language": "en"})
        self.assertEqual(ai_sum.status_code, 200)
        self.assertGreaterEqual(len(ai_sum.json()["source_links"]), 2)
        ai_ask = self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": "What happened in Sector 2?"})
        self.assertEqual(ai_ask.status_code, 200)

        # Prism Pulse dashboard
        pulse = self.client.get("/api/pulse?location_id=loc-palghar")
        self.assertEqual(pulse.status_code, 200)
        self.assertIn("palghar_pulse", pulse.json())
        self.assertIn("mumbai_pulse", pulse.json())

        # Civic Watch issue lifecycle + support + non-mod blocked from official response
        ci_res = self.client.post(
            "/api/civic-issues",
            data={
                "title": "Drainage clog near Dahanu Market",
                "description": "Water accumulates after rain.",
                "issue_type": "drainage",
                "location_id": "loc-dahanu",
            },
            files=[("media", ("drain.png", png, "image/png"))],
        )
        self.assertEqual(ci_res.status_code, 201)
        ci_id = ci_res.json()["issue_id"]
        sup = self.client.post(f"/api/civic-issues/{ci_id}/support")
        self.assertEqual(sup.json()["status"], "community_supported")
        self.assertEqual(self.client.post(f"/api/civic-issues/{ci_id}/official-response", json={"status": "in_progress"}).status_code, 403)

        # Community Group join + post + reply
        grp_res = self.client.post("/api/groups", json={"name": "Dahanu Coast Watch", "description": "Coastal community", "privacy": "public", "location_id": "loc-dahanu"})
        self.assertEqual(grp_res.status_code, 201)
        gid = grp_res.json()["group_id"]
        gp = self.client.post(f"/api/groups/{gid}/posts", json={"title": "Beach cleanup Sunday", "body": "Meet at 7 AM", "post_type": "announcement"})
        self.assertEqual(gp.status_code, 201)

        # Community Poll strict 1-vote-per-user
        poll_res = self.client.post("/api/polls", json={"question": "Preferred Sunday cleanup time?", "options": ["7:00 AM", "8:30 AM"], "location_id": "loc-dahanu"})
        self.assertEqual(poll_res.status_code, 201)
        poll_id = poll_res.json()["poll_id"]
        polls = self.client.get("/api/polls").json()["polls"]
        opt_id = next(p for p in polls if p["id"] == poll_id)["options"][0]["id"]
        self.assertEqual(self.client.post(f"/api/polls/{poll_id}/vote", json={"option_id": opt_id}).status_code, 200)
        self.assertEqual(self.client.post(f"/api/polls/{poll_id}/vote", json={"option_id": opt_id}).status_code, 409)

        # Events Around You: regular user submission starts as 'pending' and is hidden publicly until approved
        ev_res = self.client.post("/api/events", json={"title": "Palghar Heritage Walk", "description": "Guided walk", "category_id": "cat-events", "location_id": "loc-palghar", "starts_at": "2026-12-28T08:00:00Z"})
        self.assertEqual(ev_res.status_code, 201)
        self.assertEqual(ev_res.json()["moderation_status"], "pending")
        eid = ev_res.json()["event_id"]
        # Pending event must not be publicly approved or allow interested votes yet
        self.assertEqual(self.client.post(f"/api/events/{eid}/interested").status_code, 404)
        self.__class__.pending_event_id = eid

        self.__class__.civic_id = ci_id

    def test_09_ai_multilingual_reputation_and_expanded_admin(self):
        self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})

        # AI category suggestion, duplicate check, and multilingual translation (EN -> HI / MR)
        sug = self.client.post("/api/ai/suggest-category", json={"caption": "Heavy rainfall waterlogging on NH48 highway", "description": ""})
        self.assertEqual(sug.status_code, 200)
        self.assertIn(sug.json()["suggested_category_id"], {"cat-weather", "cat-traffic"})

        dup = self.client.post("/api/ai/check-duplicate", json={"caption": "Water pipeline repair Boisar station", "location_id": "loc-boisar", "category_id": "cat-issues"})
        self.assertEqual(dup.status_code, 200)
        self.assertGreaterEqual(len(dup.json()["potential_duplicates"]), 1)

        tr = self.client.post("/api/translate", json={"source_type": "post", "source_id": self.__class__.created_post_id, "target_language": "mr"})
        self.assertEqual(tr.status_code, 200)
        self.assertEqual(tr.json()["target_language"], "mr")

        # Submit correction with image & verify admin review + badges + official civic response
        png = _make_png_bytes((124, 58, 237))
        corr = self.client.post(
            f"/api/posts/{self.__class__.created_post_id}/evidence",
            data={"record_type": "correction", "evidence_text": "Clarifying ward number is Ward 4."},
            files=[("media", ("corr.png", png, "image/png"))],
        )
        self.assertEqual(corr.status_code, 201)
        corr_id = corr.json()["id"]

        # Admin reviews correction, grants badge, sets disputed/corrected, responds to civic issue, updates settings
        self.client.post("/api/auth/login", json={"identifier": settings.ADMIN_EMAIL, "password": settings.ADMIN_PASSWORD})
        self.assertEqual(self.client.post(f"/api/admin/evidence/{corr_id}/review", json={"status": "accepted", "reviewer_notes": "Accurate ward clarification"}).status_code, 200)
        self.assertEqual(self.client.get(f"/api/posts/{self.__class__.created_post_id}").json()["post"]["verification_status"], "corrected")

        ananya = self.client.get("/api/users/ananya_palghar").json()["profile"]
        self.assertGreater(ananya["reputation"]["score"], 0)
        badge_res = self.client.post(f"/api/admin/users/{ananya['id']}/badges", json={"badge_code": "trusted_contributor", "grant": True, "reason": "Verified reporting & corrections"})
        self.assertEqual(badge_res.status_code, 200)
        self.assertTrue(any(b["badge_code"] == "trusted_contributor" for b in self.client.get("/api/users/ananya_palghar").json()["profile"]["badges"]))

        off = self.client.post(
            f"/api/civic-issues/{self.__class__.civic_id}/official-response",
            json={"status": "response_received", "official_responder": "Dahanu Municipal Council", "official_response": "Desilting crew scheduled for tomorrow."},
        )
        self.assertEqual(off.status_code, 200)
        self.assertEqual(self.client.get(f"/api/civic-issues/{self.__class__.civic_id}").json()["issue"]["status"], "response_received")

        ov = self.client.get("/api/admin/overview").json()
        self.assertIn("analytics", ov)
        self.assertEqual(self.client.put("/api/admin/settings", json={"settings": {"ai_enabled": "1"}}).status_code, 200)

    def test_10_security_hardening_headers_csrf_ratelimit_and_sql_params(self):
        # 1. Security headers (CSP without unsafe-inline scripts, HSTS on HTTPS, Permissions-Policy)
        h_resp = self.client.get("/", headers={"x-forwarded-proto": "https"})
        self.assertEqual(h_resp.status_code, 200)
        csp = h_resp.headers.get("content-security-policy", "")
        self.assertIn("script-src 'self'", csp)
        self.assertNotIn("script-src 'self' 'unsafe-inline'", csp)
        self.assertIn("strict-transport-security", h_resp.headers)
        self.assertIn("permissions-policy", h_resp.headers)

        # 2. CSRF & Origin enforcement for authenticated cookie sessions
        login = self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})
        self.assertEqual(login.status_code, 200)
        self.assertTrue(self.client.client.cookies.get("prism_csrf"))

        # Missing X-CSRF-Token on authenticated POST -> 403
        no_csrf = self.client.post(
            "/api/posts",
            auto_csrf=False,
            data={"caption": "Should fail CSRF", "category_id": "cat-other", "location_id": "loc-mumbai"},
        )
        self.assertEqual(no_csrf.status_code, 403)
        self.assertIn("CSRF", no_csrf.json()["detail"])

        # Cross-origin Origin header -> 403
        bad_origin = self.client.post(
            "/api/posts",
            headers={"Origin": "https://evil.example"},
            data={"caption": "Should fail origin", "category_id": "cat-other", "location_id": "loc-mumbai"},
        )
        self.assertEqual(bad_origin.status_code, 403)

        # 3. Parameterized for_you feed executes cleanly when authenticated
        fy = self.client.get("/api/posts?feed=for_you")
        self.assertEqual(fy.status_code, 200)

        # 4. Rate limiter enforces 429 + Retry-After on repeated auth requests
        rate_limiter.reset()
        try:
            statuses = []
            for _ in range(16):
                r = self.client.post(
                    "/api/auth/login",
                    headers={"x-forwarded-for": "203.0.113.99"},
                    json={"identifier": "nonexistent@example.com", "password": "WrongPassword123"},
                )
                statuses.append(r.status_code)
                if r.status_code == 429:
                    self.assertIn("retry-after", r.headers)
                    break
            self.assertIn(429, statuses)
        finally:
            rate_limiter.reset()

        # 5. No hardcoded static admin password fallback when PRISM_ADMIN_PASSWORD is unset
        orig_pw = os.environ.pop("PRISM_ADMIN_PASSWORD", None)
        try:
            fresh_settings = Settings()
            self.assertEqual(fresh_settings.ADMIN_PASSWORD, "")
        finally:
            if orig_pw is not None:
                os.environ["PRISM_ADMIN_PASSWORD"] = orig_pw

    def test_11_search_accuracy_filters_pagination_and_validation(self):
        # Create test posts across distinct types (text vs image), locations (country/state/city/area), and subcategories
        self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})

        # Create a child category under cat-issues for subcategory filter coverage
        self.client.post("/api/auth/login", json={"identifier": settings.ADMIN_EMAIL, "password": settings.ADMIN_PASSWORD})
        subcat_res = self.client.post(
            "/api/admin/categories",
            json={"name": "Coastal Erosion", "parent_id": "cat-issues", "description": "Shoreline erosion updates"},
        )
        self.assertIn(subcat_res.status_code, (201, 409))

        self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})
        text_post = self.client.post(
            "/api/posts",
            data={
                "caption": "Dahanu beach clean-up advisory note",
                "description": "Community meeting near coastal promenade #Dahanu #Coast",
                "category_id": "cat-coastal-erosion",
                "subcategory": "shoreline",
                "location_id": "loc-dahanu",
                "location_label": "Dahanu Jetty Road",
            },
        )
        self.assertEqual(text_post.status_code, 201)
        text_pid = text_post.json()["post"]["id"]

        london_post = self.client.post(
            "/api/posts",
            data={
                "caption": "Thames commuter bridge inspection update",
                "description": "Temporary pedestrian lane shift in central London.",
                "category_id": "cat-traffic",
                "location_id": "loc-london",
            },
            files=[("media", ("london.png", _make_png_bytes((2, 132, 199)), "image/png"))],
        )
        self.assertEqual(london_post.status_code, 201)
        london_pid = london_post.json()["post"]["id"]

        # 1. Country / state / city / area filters
        uk_posts = self.client.get("/api/posts?country=United%20Kingdom").json()["posts"]
        self.assertTrue(any(p["id"] == london_pid for p in uk_posts))
        self.assertTrue(all(p["location"]["country"] == "United Kingdom" for p in uk_posts))

        mh_posts = self.client.get("/api/posts?state=Maharashtra").json()["posts"]
        self.assertTrue(all(p["location"]["state"] == "Maharashtra" for p in mh_posts))
        self.assertFalse(any(p["id"] == london_pid for p in mh_posts))

        mumbai_posts = self.client.get("/api/posts?city=Mumbai").json()["posts"]
        self.assertGreaterEqual(len(mumbai_posts), 1)
        self.assertTrue(all(p["location"]["district"] == "Mumbai" for p in mumbai_posts))

        jetty_posts = self.client.get("/api/posts?area=Dahanu%20Jetty").json()["posts"]
        self.assertTrue(any(p["id"] == text_pid for p in jetty_posts))

        # 2. Category + child subcategory expansion & subcategory parameter
        parent_expanded = self.client.get("/api/posts?category_id=cat-issues").json()["posts"]
        self.assertTrue(any(p["id"] == text_pid for p in parent_expanded))
        sub_filtered = self.client.get("/api/posts?subcategory=shoreline").json()["posts"]
        self.assertTrue(any(p["id"] == text_pid for p in sub_filtered))
        self.assertTrue(all(p["subcategory"] == "shoreline" for p in sub_filtered))

        # 3. Post-type filters (text, photo, video)
        text_only = self.client.get("/api/posts?post_type=text").json()["posts"]
        self.assertTrue(any(p["id"] == text_pid for p in text_only))
        self.assertTrue(all(len(p["media"]) == 0 for p in text_only))

        photo_only = self.client.get("/api/posts?post_type=photo").json()["posts"]
        self.assertTrue(any(p["id"] == london_pid for p in photo_only))
        self.assertTrue(all(any(m["media_type"] == "image" for m in p["media"]) for p in photo_only))

        video_post = self.client.post(
            "/api/posts",
            data={
                "caption": "Boisar station monsoon clip",
                "description": "Short video clip of platform commute",
                "category_id": "cat-traffic",
                "location_id": "loc-boisar",
            },
            files=[("media", ("clip.mp4", b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom", "video/mp4"))],
        )
        self.assertEqual(video_post.status_code, 201)
        video_pid = video_post.json()["post"]["id"]
        video_only = self.client.get("/api/posts?post_type=video").json()["posts"]
        self.assertTrue(any(p["id"] == video_pid for p in video_only))
        self.assertTrue(all(any(m["media_type"] == "video" for m in p["media"]) for p in video_only))

        # Date filters (seeded posts use 2026-12-08, new posts use current date)
        dec8_posts = self.client.get("/api/posts?date_from=2026-12-08&date_to=2026-12-08").json()["posts"]
        self.assertGreaterEqual(len(dec8_posts), 1)
        self.assertTrue(all(p["created_at"].startswith("2026-12-08") for p in dec8_posts))
        future_empty = self.client.get("/api/posts?date_from=2099-01-01&date_to=2099-01-31").json()["posts"]
        self.assertEqual(len(future_empty), 0)

        # 4. Contributor search & verification filter
        contrib_posts = self.client.get("/api/posts?contributor=ananya_palghar").json()["posts"]
        self.assertTrue(any(p["id"] == text_pid for p in contrib_posts))
        self.assertTrue(all((not p["is_anonymous"]) and p["author"]["username"] == "ananya_palghar" for p in contrib_posts))

        verif_posts = self.client.get("/api/posts?verification_status=verified").json()["posts"]
        self.assertTrue(all(p["verification_status"] == "verified" for p in verif_posts))

        # 5. Combined filters + unified_search respecting location_id / category_id / country / date
        combo = self.client.get(
            "/api/posts?country=India&state=Maharashtra&category_id=cat-issues&subcategory=shoreline&post_type=text&contributor=ananya_palghar"
        )
        self.assertEqual(combo.status_code, 200)
        self.assertEqual([p["id"] for p in combo.json()["posts"]], [text_pid])

        eco_boisar = self.client.get("/api/search/all?q=Boisar&location_id=loc-boisar").json()
        self.assertTrue(all(s["location_id"] == "loc-boisar" for s in eco_boisar["stories"]))
        eco_wrong_loc = self.client.get("/api/search/all?q=Boisar&country=United%20Kingdom").json()
        self.assertEqual(len(eco_wrong_loc["stories"]), 0)
        self.assertEqual(len(eco_wrong_loc["civic_issues"]), 0)

        # 6. Pagination and sorting preserving filters
        p1 = self.client.get("/api/posts?country=India&sort=latest&limit=2&offset=0").json()
        p2 = self.client.get("/api/posts?country=India&sort=latest&limit=2&offset=2").json()
        self.assertEqual(len(p1["posts"]), 2)
        self.assertTrue(p1["has_more"])
        self.assertGreater(p1["total"], 2)
        ids1 = {p["id"] for p in p1["posts"]}
        ids2 = {p["id"] for p in p2["posts"]}
        self.assertTrue(ids1.isdisjoint(ids2))

        # 7. Invalid filter inputs return 400 instead of silently ignoring or 500 crashing
        self.assertEqual(self.client.get("/api/posts?limit=abc").status_code, 400)
        self.assertEqual(self.client.get("/api/posts?offset=-5").status_code, 400)
        self.assertEqual(self.client.get("/api/posts?verification_status=bogus").status_code, 400)
        self.assertEqual(self.client.get("/api/posts?post_type=audio").status_code, 400)
        self.assertEqual(self.client.get("/api/posts?date_from=not-a-date").status_code, 400)
        self.assertEqual(self.client.get("/api/posts?date_from=2026-12-31&date_to=2026-01-01").status_code, 400)
        self.assertEqual(self.client.get("/api/posts?feed=unknown_feed").status_code, 400)
        self.assertEqual(self.client.get("/api/map/posts?hours=999").status_code, 400)
        self.assertEqual(self.client.get("/api/search/all?verification_status=invalid").status_code, 400)

    def test_12_event_moderation_roles_and_approval_lifecycle(self):
        # 1. Fresh regular user submits an event -> pending, hidden publicly
        reg = self.client.post(
            "/api/auth/register",
            json={
                "username": "virar_organizer",
                "email": "virar.org@example.com",
                "password": "Password123",
                "display_name": "Virar Organizer",
                "location_id": "loc-virar",
            },
        )
        self.assertEqual(reg.status_code, 201)
        reg_ev = self.client.post(
            "/api/events",
            json={
                "title": "Virar Monsoon Marathon",
                "description": "Community 5K run",
                "category_id": "cat-sports",
                "location_id": "loc-virar",
                "starts_at": "2026-12-30T06:30:00Z",
            },
        )
        self.assertEqual(reg_ev.status_code, 201)
        self.assertEqual(reg_ev.json()["moderation_status"], "pending")
        reg_eid = reg_ev.json()["event_id"]

        # Organizer sees it in my_events as pending; public events list does NOT include it
        ev_list_org = self.client.get("/api/events").json()
        self.assertFalse(any(e["id"] == reg_eid for e in ev_list_org["events"]))
        self.assertTrue(any(e["id"] == reg_eid and e["moderation_status"] == "pending" for e in ev_list_org["my_events"]))

        # Guest / other user cannot see pending event in public list, detail, search, or mark interested
        self.client.post("/api/auth/logout")
        self.assertFalse(any(e["id"] == reg_eid for e in self.client.get("/api/events").json()["events"]))
        self.assertEqual(self.client.get(f"/api/events/{reg_eid}").status_code, 404)
        self.assertFalse(any(e["id"] == reg_eid for e in self.client.get("/api/search/all?q=Virar").json()["events"]))

        # 2. Moderator requests changes -> organizer edits & resubmits -> moderator approves
        self.client.post("/api/auth/login", json={"identifier": "mod@prismpost.org", "password": "PrismAdmin!2026"})
        bad_mod = self.client.post(f"/api/admin/events/{reg_eid}/moderate", json={"moderation_status": "bogus"})
        self.assertEqual(bad_mod.status_code, 400)

        req_chg = self.client.post(
            f"/api/admin/events/{reg_eid}/moderate",
            json={"moderation_status": "changes_requested", "moderation_notes": "Please specify exact assembly gate."},
        )
        self.assertEqual(req_chg.status_code, 200)
        self.assertEqual(req_chg.json()["moderation_status"], "changes_requested")

        # Organizer sees changes_requested and resubmits via PUT -> returns to pending
        self.client.post("/api/auth/login", json={"identifier": "virar_organizer", "password": "Password123"})
        my_evs = self.client.get("/api/events").json()["my_events"]
        mine = next(e for e in my_evs if e["id"] == reg_eid)
        self.assertEqual(mine["moderation_status"], "changes_requested")
        self.assertIn("assembly gate", mine["moderation_notes"])

        resub = self.client.put(
            f"/api/events/{reg_eid}",
            json={
                "title": "Virar Monsoon Marathon",
                "description": "Community 5K run starting from Gate 2.",
                "category_id": "cat-sports",
                "location_id": "loc-virar",
                "location_label": "Virar West Gate 2",
                "starts_at": "2026-12-30T06:30:00Z",
            },
        )
        self.assertEqual(resub.status_code, 200)
        self.assertEqual(resub.json()["moderation_status"], "pending")

        # Moderator approves -> now publicly visible & interest voting works
        self.client.post("/api/auth/login", json={"identifier": "mod@prismpost.org", "password": "PrismAdmin!2026"})
        appr = self.client.post(f"/api/admin/events/{reg_eid}/moderate", json={"moderation_status": "approved", "moderation_notes": "Verified venue"})
        self.assertEqual(appr.status_code, 200)
        self.assertTrue(any(e["id"] == reg_eid for e in self.client.get("/api/events").json()["events"]))
        self.assertTrue(self.client.post(f"/api/events/{reg_eid}/interested").json()["interested"])

        # 3. Rejected event stays hidden and cannot be resubmitted by organizer
        self.client.post("/api/auth/login", json={"identifier": "virar_organizer", "password": "Password123"})
        rej_ev = self.client.post(
            "/api/events",
            json={
                "title": "Unverified Pop-up Rally",
                "description": "Incomplete details",
                "category_id": "cat-events",
                "location_id": "loc-virar",
                "starts_at": "2026-12-31T10:00:00Z",
            },
        )
        rej_eid = rej_ev.json()["event_id"]
        self.client.post("/api/auth/login", json={"identifier": "mod@prismpost.org", "password": "PrismAdmin!2026"})
        self.assertEqual(
            self.client.post(f"/api/admin/events/{rej_eid}/moderate", json={"moderation_status": "rejected", "moderation_notes": "Duplicate / unsafe venue"}).status_code,
            200,
        )
        self.assertFalse(any(e["id"] == rej_eid for e in self.client.get("/api/events").json()["events"]))
        self.client.post("/api/auth/login", json={"identifier": "virar_organizer", "password": "Password123"})
        self.assertEqual(
            self.client.put(
                f"/api/events/{rej_eid}",
                json={"title": "Retry", "description": "Retry", "category_id": "cat-events", "location_id": "loc-virar", "starts_at": "2026-12-31T10:00:00Z"},
            ).status_code,
            403,
        )

        # 4. Trusted contributor (ananya_palghar granted trusted_contributor in test_09) publishes directly
        self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})
        me_ananya = self.client.get("/api/auth/me").json()["user"]
        self.assertTrue(me_ananya["is_trusted_contributor"])
        tr_ev = self.client.post(
            "/api/events",
            json={
                "title": "Boisar Citizen Safety Workshop",
                "description": "Direct trusted contributor event",
                "category_id": "cat-safety",
                "location_id": "loc-boisar",
                "starts_at": "2026-12-29T16:00:00Z",
            },
        )
        self.assertEqual(tr_ev.status_code, 201)
        self.assertEqual(tr_ev.json()["moderation_status"], "approved")
        self.assertTrue(any(e["id"] == tr_ev.json()["event_id"] for e in self.client.get("/api/events").json()["events"]))

        # 5. Moderator/Admin publishes directly
        self.client.post("/api/auth/login", json={"identifier": settings.ADMIN_EMAIL, "password": settings.ADMIN_PASSWORD})
        adm_ev = self.client.post(
            "/api/events",
            json={
                "title": "Mumbai Press Briefing",
                "description": "Official editorial announcement",
                "category_id": "cat-other",
                "location_id": "loc-mumbai",
                "starts_at": "2026-12-29T11:00:00Z",
            },
        )
        self.assertEqual(adm_ev.status_code, 201)
        self.assertEqual(adm_ev.json()["moderation_status"], "approved")
        self.assertTrue(any(e["id"] == adm_ev.json()["event_id"] for e in self.client.get("/api/events").json()["events"]))

    def test_13_sqlite_connection_concurrency_rollback_backup_and_perf(self):
        # 1. Health endpoint checks live DB readiness + PRAGMAs match WAL + busy_timeout
        health = self.client.get("/api/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json()["db"], "ok")

        with db_session() as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode;").fetchone()[0].lower(), "wal")
            self.assertEqual(conn.execute("PRAGMA busy_timeout;").fetchone()[0], 15000)
            self.assertEqual(conn.execute("PRAGMA foreign_keys;").fetchone()[0], 1)
            migrations = {r[0] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
            self.assertIn("004_stage0_db_indexes", migrations)

            # Verify query planner uses our indexes on public posts and unread messages
            plan_posts = " ".join(
                r[3] for r in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT id FROM posts WHERE visibility = 'public' ORDER BY created_at DESC LIMIT 20"
                ).fetchall()
            )
            self.assertIn("idx_posts_visibility_created", plan_posts)
            plan_msgs = " ".join(
                r[3] for r in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM messages WHERE conversation_id = 'c1' AND is_read = 0 AND sender_id <> 'u1'"
                ).fetchall()
            )
            self.assertIn("idx_messages_conv_unread", plan_msgs)

        # 2. Connection cleanup after db_session exits
        captured_conns = []
        c_test = get_connection()
        captured_conns.append(c_test)
        c_test.close()
        with self.assertRaises(sqlite3.ProgrammingError):
            captured_conns[0].execute("SELECT 1")

        # 3. Transaction rollback guarantees partial writes are reverted on exception
        rollback_key = "test_rollback_probe_key"
        with self.assertRaises(RuntimeError):
            with db_session() as conn:
                conn.execute("INSERT INTO platform_settings (key, value) VALUES (?, ?)", (rollback_key, "should_not_persist"))
                raise RuntimeError("Simulated mid-transaction crash")
        with db_session() as conn:
            self.assertIsNone(conn.execute("SELECT value FROM platform_settings WHERE key = ?", (rollback_key,)).fetchone())

        # 4. Transient lock retry via run_db recovers cleanly when SQLite reports busy/locked
        attempts = {"n": 0}
        def _flaky_write(conn):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]

        post_count = run_db(_flaky_write, retries=2)
        self.assertEqual(attempts["n"], 2)
        self.assertGreater(post_count, 0)

        # 5. Concurrent multi-thread reads & WAL writes succeed without connection leaks
        def _worker_rw(idx: int) -> int:
            def _op(conn):
                conn.execute(
                    "INSERT INTO platform_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (f"conc_probe_{idx % 4}", str(idx)),
                )
                return conn.execute("SELECT COUNT(*) FROM posts WHERE visibility = 'public'").fetchone()[0]
            return run_db(_op, retries=3)

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_worker_rw, range(24)))
        self.assertEqual(len(results), 24)
        self.assertTrue(all(r > 0 for r in results))

        # 6. Admin backup endpoints & CLI backup/verify/restore integrity + corruption protection
        self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})
        self.assertEqual(self.client.post("/api/admin/backup").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/backups").status_code, 403)

        self.client.post("/api/auth/login", json={"identifier": settings.ADMIN_EMAIL, "password": settings.ADMIN_PASSWORD})
        bk_resp = self.client.post("/api/admin/backup")
        self.assertEqual(bk_resp.status_code, 201)
        bk_data = bk_resp.json()
        self.assertEqual(bk_data["integrity"], "ok")
        bk_list = self.client.get("/api/admin/backups").json()["backups"]
        self.assertTrue(any(b["filename"] == bk_data["filename"] for b in bk_list))

        # Corrupt file must fail verify_sqlite_file and MUST NOT overwrite target DB on restore
        corrupt_file = Path(_TMP_DIR.name) / "corrupt_backup.db"
        corrupt_file.write_bytes(b"not a valid sqlite database payload")
        with self.assertRaises(Exception):
            verify_sqlite_file(corrupt_file)
        with self.assertRaises(Exception):
            restore_backup(corrupt_file)

        # Verify restore recovers an isolated copy cleanly after simulated data deletion
        iso_dir = Path(_TMP_DIR.name) / "restore_test"
        iso_dir.mkdir(exist_ok=True)
        iso_db = iso_dir / "iso.db"
        restore_backup(Path(bk_data["backup_path"]), target_db_path=iso_db, create_safety_copy=False)
        with db_session(iso_db) as conn:
            before_cnt = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
            self.assertGreater(before_cnt, 0)
        iso_bk = create_backup(db_path=iso_db, backups_dir=iso_dir / "backups", keep=3)
        with db_session(iso_db) as conn:
            conn.execute("DELETE FROM posts")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0], 0)
        rest_info = restore_backup(Path(iso_bk["backup_path"]), target_db_path=iso_db, create_safety_copy=True)
        self.assertTrue(rest_info["restored"])
        self.assertTrue(Path(rest_info["safety_snapshot"]).is_file())
        with db_session(iso_db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0], before_cnt)
        self.assertGreaterEqual(len(list_backups(backups_dir=iso_dir / "backups")), 1)
        shutdown_db(iso_db)

        # 7. Measurable feed, search, polls, and profile GET performance (plus zero write on profile GET)
        t0 = time.perf_counter()
        self.assertEqual(self.client.get("/api/posts?feed=for_you&limit=20").status_code, 200)
        self.assertEqual(self.client.get("/api/posts?q=Mumbai&country=India&limit=20").status_code, 200)
        self.assertEqual(self.client.get("/api/polls").status_code, 200)
        self.assertEqual(self.client.get("/api/users/ananya_palghar").status_code, 200)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 2000.0)

    def test_14_automated_backup_scheduling_quota_lock_and_monitoring(self):
        import json
        import shutil
        from collections import namedtuple
        from datetime import datetime, timedelta, timezone

        iso_root = Path(_TMP_DIR.name) / "auto_backup_iso"
        iso_root.mkdir(exist_ok=True)
        iso_db = iso_root / "isolated.db"
        iso_bk_dir = iso_root / "backups"
        init_db(iso_db, seed_demo=True)

        # 1. Before any backup runs, health on isolated DB is 'never_run', while public /api/health stays 200 OK
        h0 = get_backup_health(db_path=iso_db, backups_dir=iso_bk_dir)
        self.assertEqual(h0["health"], "never_run")
        with patch("app.main.get_backup_health", return_value={"health": "never_run"}):
            pub_h = self.client.get("/api/health")
            self.assertEqual(pub_h.status_code, 200)
            self.assertEqual(pub_h.json()["status"], "ok")
            self.assertEqual(pub_h.json()["backup"], "never_run")

        # 2. First scheduled run succeeds and writes persistent status
        r1 = run_scheduled_backup_if_due(db_path=iso_db, backups_dir=iso_bk_dir)
        self.assertFalse(r1.get("skipped"))
        self.assertEqual(r1["integrity"], "ok")
        first_file = Path(r1["backup_path"])
        self.assertTrue(first_file.is_file())
        status_after = get_backup_health(db_path=iso_db, backups_dir=iso_bk_dir)
        self.assertEqual(status_after["health"], "ok")
        self.assertEqual(status_after["consecutive_failures"], 0)
        self.assertEqual(status_after["backups_count"], 1)

        # 3. Immediate second scheduled run is skipped by cooldown
        r2 = run_scheduled_backup_if_due(db_path=iso_db, backups_dir=iso_bk_dir)
        self.assertTrue(r2["skipped"])
        self.assertEqual(r2["reason"], "cooldown")
        self.assertEqual(len(list_backups(db_path=iso_db, backups_dir=iso_bk_dir)), 1)

        # 4. Concurrent backup prevention via active lockfile
        lock_file = iso_bk_dir / ".backup.lock"
        lock_file.write_text("pid=999999\n", encoding="utf-8")
        try:
            with self.assertRaises(BackupLockedError):
                create_backup(db_path=iso_db, backups_dir=iso_bk_dir)
            r_locked = run_scheduled_backup_if_due(db_path=iso_db, backups_dir=iso_bk_dir)
            self.assertTrue(r_locked["skipped"])
            self.assertEqual(r_locked["reason"], "locked")
        finally:
            lock_file.unlink(missing_ok=True)

        # Stale lockfile (>1h old) is safely reclaimed
        lock_file.write_text("pid=888888\n", encoding="utf-8")
        stale_ts = time.time() - 7200
        os.utime(lock_file, (stale_ts, stale_ts))
        r_reclaimed = create_backup(db_path=iso_db, backups_dir=iso_bk_dir, keep=7)
        self.assertEqual(r_reclaimed["integrity"], "ok")
        self.assertFalse(lock_file.exists())

        # 5. Insufficient disk space fails safely, emits ERROR log, tracks failure count, and preserves valid backups
        DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
        before_files = list_backups(db_path=iso_db, backups_dir=iso_bk_dir)
        with patch("app.backup.shutil.disk_usage", return_value=DiskUsage(500 * 1024 * 1024, 499 * 1024 * 1024, 1024 * 1024)):
            with self.assertLogs("prism_post.backup", level="ERROR") as log_ctx:
                with self.assertRaises(InsufficientDiskSpaceError):
                    create_backup(db_path=iso_db, backups_dir=iso_bk_dir, min_free_mb=32)
        self.assertTrue(any("Insufficient free disk space" in msg for msg in log_ctx.output))

        err_health = get_backup_health(db_path=iso_db, backups_dir=iso_bk_dir)
        self.assertEqual(err_health["health"], "error")
        self.assertEqual(err_health["consecutive_failures"], 1)
        self.assertIn("Insufficient free disk space", err_health["last_error"])
        # Existing valid backups and active DB remain intact
        self.assertEqual(len(list_backups(db_path=iso_db, backups_dir=iso_bk_dir)), len(before_files))
        verify_sqlite_file(iso_db)
        # Public /api/health still returns HTTP 200 even when backup health reports 'error'
        with patch("app.main.get_backup_health", return_value={"health": "error"}):
            pub_h_err = self.client.get("/api/health")
            self.assertEqual(pub_h_err.status_code, 200)
            self.assertEqual(pub_h_err.json()["status"], "ok")
            self.assertEqual(pub_h_err.json()["backup"], "error")

        # 6. Admin backup monitoring endpoint reports detailed health metrics
        self.client.post("/api/auth/login", json={"identifier": settings.ADMIN_EMAIL, "password": settings.ADMIN_PASSWORD})
        adm_bks = self.client.get("/api/admin/backups")
        self.assertEqual(adm_bks.status_code, 200)
        adm_json = adm_bks.json()
        self.assertIn("health", adm_json)
        self.assertIn("disk_free_bytes", adm_json["health"])
        self.assertIn("backups_total_bytes", adm_json["health"])

        # 7. Retention, byte-quota protection (never deletes last valid backup), orphan .tmp & old .pre_restore cleanup
        orphan_tmp = iso_bk_dir / ".prism_post_orphan.db.tmp"
        orphan_tmp.write_bytes(b"incomplete")
        os.utime(orphan_tmp, (stale_ts, stale_ts))

        old_pr1 = iso_root / f"{iso_db.stem}.pre_restore_20260101T000001Z.db"
        old_pr2 = iso_root / f"{iso_db.stem}.pre_restore_20260101T000002Z.db"
        old_pr3 = iso_root / f"{iso_db.stem}.pre_restore_20260101T000003Z.db"
        for idx_pr, p_pr in enumerate((old_pr1, old_pr2, old_pr3), start=1):
            p_pr.write_bytes(b"snap")
            t_pr = time.time() - 100 + idx_pr
            os.utime(p_pr, (t_pr, t_pr))

        # Backdate status >24h to test scheduled run after cooldown expiry
        status_path = iso_bk_dir / "backup_status.json"
        st_payload = json.loads(status_path.read_text(encoding="utf-8"))
        st_payload["last_success_at"] = (datetime.now(timezone.utc) - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%SZ")
        status_path.write_text(json.dumps(st_payload), encoding="utf-8")

        r3 = run_scheduled_backup_if_due(db_path=iso_db, backups_dir=iso_bk_dir)
        self.assertFalse(r3.get("skipped"))
        self.assertFalse(orphan_tmp.exists())
        remaining_prs = sorted(iso_root.glob(f"{iso_db.stem}.pre_restore_*.db"))
        self.assertEqual(len(remaining_prs), 2)
        self.assertFalse(old_pr1.exists())

        # Quota tighter than 1 backup MUST still preserve at least 1 valid backup
        _enforce_retention_and_quota(iso_bk_dir, keep=7, max_total_bytes=1024, protected_path=Path(r3["backup_path"]))
        post_quota = list_backups(db_path=iso_db, backups_dir=iso_bk_dir)
        self.assertEqual(len(post_quota), 1)
        self.assertEqual(post_quota[0]["filename"], r3["filename"])

        # 8. Recovery drill on isolated DB + integrity check
        with db_session(iso_db) as conn:
            expected_posts = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
            conn.execute("DELETE FROM posts")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0], 0)
        rest = restore_backup(Path(r3["backup_path"]), target_db_path=iso_db, create_safety_copy=True)
        self.assertTrue(rest["restored"])
        self.assertEqual(rest["integrity"], "ok")
        with db_session(iso_db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0], expected_posts)
        shutdown_db(iso_db)

    def test_15_priority1_auth_guards_and_public_translation_abuse_protection(self):
        from starlette.requests import Request

        # Ensure anonymous client
        self.client.post("/api/auth/logout")
        rate_limiter.reset()

        # 1. Unauthenticated POST /api/posts returns 401 BEFORE multipart form parsing
        with patch.object(
            Request,
            "form",
            side_effect=AssertionError("Request.form() must not be called for unauthenticated POST /api/posts"),
        ):
            unauth_post = self.client.post(
                "/api/posts",
                data={"caption": "Should fail before parsing"},
                files=[("media", ("unauth.png", _make_png_bytes((220, 38, 38)), "image/png"))],
            )
            self.assertEqual(unauth_post.status_code, 401)
            unauth_empty = self.client.post("/api/posts", json={})
            self.assertEqual(unauth_empty.status_code, 401)

        # 2. Unauthenticated AI category suggestion & duplicate detection return 401
        unauth_sug = self.client.post(
            "/api/ai/suggest-category",
            json={"caption": "Heavy rain flooding in Vasai"},
        )
        self.assertEqual(unauth_sug.status_code, 401)
        unauth_dup = self.client.post(
            "/api/ai/check-duplicate",
            json={"caption": "Water pipeline repair Boisar", "location_id": "loc-boisar", "category_id": "cat-issues"},
        )
        self.assertEqual(unauth_dup.status_code, 401)

        # 3. Public visitor translation works for publicly accessible content
        pub_tr = self.client.post(
            "/api/translate",
            headers={"x-forwarded-for": "198.51.100.41"},
            json={"source_type": "post", "source_id": self.__class__.created_post_id, "target_language": "hi"},
        )
        self.assertEqual(pub_tr.status_code, 200)
        self.assertEqual(pub_tr.json()["target_language"], "hi")

        # Unsupported target language returns 400
        bad_lang = self.client.post(
            "/api/translate",
            headers={"x-forwarded-for": "198.51.100.41"},
            json={"source_type": "post", "source_id": self.__class__.created_post_id, "target_language": "xx"},
        )
        self.assertEqual(bad_lang.status_code, 400)

        # Pending event cannot be translated by unauthenticated visitors (404)
        pending_tr = self.client.post(
            "/api/translate",
            headers={"x-forwarded-for": "198.51.100.41"},
            json={"source_type": "event", "source_id": self.__class__.pending_event_id, "target_language": "hi"},
        )
        self.assertEqual(pending_tr.status_code, 404)

        # Cache hit remains fast and does NOT trigger external generator or consume uncached budget
        with patch("app.routes_ecosystem.generate_translation", side_effect=AssertionError("Should use cached translation")):
            cached_tr = self.client.post(
                "/api/translate",
                headers={"x-forwarded-for": "198.51.100.42"},
                json={"source_type": "post", "source_id": self.__class__.created_post_id, "target_language": "hi"},
            )
            self.assertEqual(cached_tr.status_code, 200)

        # 4. Authenticated post creation, AI endpoints, and followers-only post protection
        login = self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})
        self.assertEqual(login.status_code, 200)

        auth_sug = self.client.post(
            "/api/ai/suggest-category",
            json={"caption": "Road traffic diversion near Vasai", "description": "Heavy bus delay"},
        )
        self.assertEqual(auth_sug.status_code, 200)
        self.assertEqual(auth_sug.json()["suggested_category_id"], "cat-traffic")

        auth_dup = self.client.post(
            "/api/ai/check-duplicate",
            json={"caption": "Water pipeline repair Boisar", "location_id": "loc-boisar", "category_id": "cat-issues"},
        )
        self.assertEqual(auth_dup.status_code, 200)

        priv_post = self.client.post(
            "/api/posts",
            data={
                "caption": "Followers only community update #boisar",
                "description": "Internal coordination note",
                "category_id": "cat-issues",
                "location_id": "loc-boisar",
                "visibility": "followers",
            },
            files=[("media", ("priv.png", _make_png_bytes((20, 184, 166)), "image/png"))],
        )
        self.assertEqual(priv_post.status_code, 201)
        priv_id = priv_post.json()["post"]["id"]

        # Log out and verify followers-only post cannot be translated by unauthenticated callers (403)
        self.client.post("/api/auth/logout")
        priv_tr = self.client.post(
            "/api/translate",
            headers={"x-forwarded-for": "198.51.100.43"},
            json={"source_type": "post", "source_id": priv_id, "target_language": "mr"},
        )
        self.assertEqual(priv_tr.status_code, 403)

        # 5. Abuse protection: uncached anonymous translations hit 429 + Retry-After after 8 cache misses
        rate_limiter.reset()
        try:
            # Create 9 unique public posts as authenticated user to test 9 uncached anonymous translations
            self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})
            public_ids = []
            for idx in range(9):
                r_p = self.client.post(
                    "/api/posts",
                    data={
                        "caption": f"Public translation test update {idx}",
                        "category_id": "cat-other",
                        "location_id": "loc-mumbai",
                    },
                )
                self.assertEqual(r_p.status_code, 201)
                public_ids.append(r_p.json()["post"]["id"])
            self.client.post("/api/auth/logout")

            statuses = []
            for pid in public_ids:
                tr_resp = self.client.post(
                    "/api/translate",
                    headers={"x-forwarded-for": "198.51.100.55"},
                    json={"source_type": "post", "source_id": pid, "target_language": "mr"},
                )
                statuses.append(tr_resp.status_code)
                if tr_resp.status_code == 429:
                    self.assertIn("retry-after", tr_resp.headers)
            self.assertEqual(statuses[:8], [200] * 8)
            self.assertEqual(statuses[8], 429)
        finally:
            rate_limiter.reset()

    def test_16_client_ip_spoofing_protection_and_rate_limit_identity(self):
        def _fake_req(headers: dict[str, str], client_host: str | None = "100.64.0.1") -> StarletteRequest:
            scope = {
                "type": "http",
                "method": "POST",
                "path": "/api/auth/login",
                "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()],
                "client": (client_host, 12345) if client_host is not None else None,
            }
            return StarletteRequest(scope)

        # 1. Production runtime (Railway): trusts valid X-Real-IP (IPv4 & IPv6), rejects spoofed X-Forwarded-For
        with patch.dict(os.environ, {"RAILWAY_ENVIRONMENT": "production"}):
            self.assertEqual(
                get_client_ip(_fake_req({"x-real-ip": "203.0.113.10", "x-forwarded-for": "198.51.100.99"})),
                "203.0.113.10",
            )
            self.assertEqual(
                get_client_ip(_fake_req({"x-real-ip": "2001:0db8:0000::1", "x-forwarded-for": "198.51.100.99"})),
                "2001:db8::1",
            )
            # Missing X-Real-IP in production MUST NOT trust spoofed X-Forwarded-For
            self.assertEqual(
                get_client_ip(_fake_req({"x-forwarded-for": "198.51.100.99"}, client_host="100.64.0.8")),
                "100.64.0.8",
            )
            # TestClient peer ("testclient") without valid IP falls back to "unknown" in production
            self.assertEqual(
                get_client_ip(_fake_req({"x-forwarded-for": "198.51.100.99"}, client_host="testclient")),
                "unknown",
            )

            # Invalid IPv4/IPv6, empty, malformed, and oversized X-Real-IP headers are rejected safely
            bad_values = [
                "",
                "   ",
                "999.999.999.999",
                "1.2.3",
                "203.0.113.10:8080",
                "2001:db8:::1",
                "[2001:db8::1]",
                "fe80::1%eth0",
                "not-an-ip-spoof",
                "203.0.113.10, 198.51.100.1",
                "203.0.113.10" + " " * 100,
                "a" * 512,
            ]
            for bad in bad_values:
                resolved = get_client_ip(_fake_req({"x-real-ip": bad}, client_host="100.64.0.9"))
                self.assertEqual(resolved, "100.64.0.9", f"Expected fallback for invalid header {bad!r}")

        # 2. Local development / TestClient fallback without Railway/prod environment
        self.assertEqual(get_client_ip(_fake_req({}, client_host="testclient")), "testclient")
        self.assertEqual(get_client_ip(_fake_req({}, client_host=None)), "unknown")
        self.assertEqual(get_client_ip(_fake_req({"x-real-ip": "invalid-local"}, client_host="testclient")), "testclient")
        self.assertEqual(
            get_client_ip(_fake_req({"x-forwarded-for": "not-an-ip"}, client_host="testclient")),
            "testclient",
        )
        self.assertEqual(
            get_client_ip(_fake_req({"x-forwarded-for": "198.51.100.10," * 60}, client_host="testclient")),
            "testclient",
        )

        # 3. End-to-end production-mode rate limit consistency across auth, translate, translate_miss_anon, and write
        rate_limiter.reset()
        try:
            with patch.dict(os.environ, {"RAILWAY_ENVIRONMENT": "production", "PRISM_BASE_URL": "https://prism.example"}):
                self.client.post("/api/auth/logout")
                # Spoofing different X-Forwarded-For values while holding X-Real-IP constant STILL hits 429 on auth
                auth_statuses = []
                for idx in range(16):
                    r = self.client.post(
                        "/api/auth/login",
                        headers={"x-real-ip": "203.0.113.77", "x-forwarded-for": f"198.51.100.{idx + 1}"},
                        json={"identifier": "nonexistent@example.com", "password": "WrongPassword123"},
                    )
                    auth_statuses.append(r.status_code)
                self.assertIn(429, auth_statuses)

                # Verify translation + write limiters key on the exact normalized X-Real-IP (not spoofed X-Forwarded-For)
                rate_limiter.reset()
                norm_v6 = "2001:db8::55"
                r_tr = self.client.post(
                    "/api/translate",
                    headers={"x-real-ip": "2001:0db8::55", "x-forwarded-for": "198.51.100.200"},
                    json={"source_type": "post", "source_id": self.__class__.created_post_id, "target_language": "en"},
                )
                self.assertEqual(r_tr.status_code, 200)
                self.assertIn(f"translate:{norm_v6}", rate_limiter._hits)
                self.assertIn(f"translate_miss_anon:{norm_v6}", rate_limiter._hits)
                self.assertNotIn("translate:198.51.100.200", rate_limiter._hits)

                # Write limiter (/api/posts) also keys on normalized X-Real-IP and never stores malformed header strings
                r_wr = self.client.post(
                    "/api/posts",
                    headers={"x-real-ip": "spoofed_garbage_key", "x-forwarded-for": "198.51.100.201"},
                    json={},
                )
                self.assertEqual(r_wr.status_code, 401)
                self.assertIn("write:127.0.0.1", rate_limiter._hits)
                for k in rate_limiter._hits.keys():
                    self.assertNotIn("spoofed_garbage_key", k)
                    self.assertNotIn("198.51.100.201", k)
        finally:
            rate_limiter.reset()

    def test_17_stage1_live_story_ai_security_caching_and_cost_protection(self):
        rate_limiter.reset()
        self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})

        # Create a dedicated story with active updates + a removed update + a removed story
        st_res = self.client.post(
            "/api/stories",
            json={
                "title": "Stage 1 AI Hardening Test Corridor",
                "summary": "Monitoring road and drainage updates",
                "category_id": "cat-traffic",
                "location_id": "loc-vasai",
            },
        )
        self.assertEqual(st_res.status_code, 201)
        sid = st_res.json()["story_id"]

        for i in range(22):
            up = self.client.post(
                f"/api/stories/{sid}/updates",
                json={
                    "update_type": "traffic",
                    "headline": f"Corridor active checkpoint {i} marker",
                    "body": f"Detailed field observation {i} " + ("x" * 350),
                },
            )
            self.assertEqual(up.status_code, 201)

        rem_up = self.client.post(
            f"/api/stories/{sid}/updates",
            json={
                "update_type": "observation",
                "headline": "SECRET_REMOVED_UPDATE_SENTINEL",
                "body": "Removed private rumor text that must never enter AI context.",
            },
        )
        self.assertEqual(rem_up.status_code, 201)
        rem_up_id = rem_up.json()["update_id"]
        with db_session() as conn:
            conn.execute("UPDATE story_updates SET is_removed = 1 WHERE id = ?", (rem_up_id,))

        rem_st = self.client.post(
            "/api/stories",
            json={
                "title": "Removed Story Sentinel",
                "summary": "Should return 404",
                "category_id": "cat-other",
                "location_id": "loc-mumbai",
            },
        )
        rem_sid = rem_st.json()["story_id"]
        with db_session() as conn:
            conn.execute("UPDATE live_stories SET is_removed = 1 WHERE id = ?", (rem_sid,))

        # 1. Missing, removed, and malformed input checks (anonymous)
        self.client.post("/api/auth/logout")
        self.assertEqual(self.client.post("/api/stories/nonexistent-id/ai-summary", json={"language": "en"}).status_code, 404)
        self.assertEqual(self.client.post(f"/api/stories/{rem_sid}/ai-summary", json={"language": "en"}).status_code, 404)
        self.assertEqual(self.client.post(f"/api/stories/{rem_sid}/ai-ask", json={"question": "Status?"}).status_code, 404)
        self.assertEqual(self.client.post(f"/api/stories/{sid}/ai-summary", json={"language": "zz"}).status_code, 400)
        self.assertEqual(self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": "   "}).status_code, 400)
        self.assertEqual(self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": ["malformed"]}).status_code, 400)
        self.assertEqual(self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": "a" * 501}).status_code, 400)
        self.assertEqual(
            self.client.post(
                f"/api/stories/{sid}/ai-ask",
                content=b"{not-json",
                headers={"Content-Type": "application/json"},
            ).status_code,
            400,
        )

        # 2. Excessive context bounding, removed-update exclusion & no SQLite lock held during external HTTP call
        rate_limiter.reset()
        captured_prompts = []

        async def _fake_llm_check_lock(system_prompt: str, user_prompt: str, **_kwargs):
            captured_prompts.append(user_prompt)
            # Verify SQLite is NOT locked while external AI HTTP call is in-flight
            short_conn = sqlite3.connect(str(settings.DB_PATH), timeout=0.1)
            try:
                short_conn.execute(
                    "UPDATE live_stories SET followers_count = followers_count WHERE id = ?",
                    (sid,),
                )
                short_conn.commit()
            finally:
                short_conn.close()
            return "Mocked concise summary", "groq"

        with patch("app.services_ai._call_llm", side_effect=_fake_llm_check_lock):
            sum1 = self.client.post(f"/api/stories/{sid}/ai-summary", json={"language": "en"})
            self.assertEqual(sum1.status_code, 200)
            self.assertFalse(sum1.json()["cached"])
            self.assertEqual(len(captured_prompts), 1)
            self.assertLessEqual(len(captured_prompts[0]), 6000)
            self.assertNotIn("SECRET_REMOVED_UPDATE_SENTINEL", captured_prompts[0])
            self.assertLessEqual(len(sum1.json()["source_links"]), 15)

            # Second request MUST hit cache without calling _call_llm
            sum2 = self.client.post(f"/api/stories/{sid}/ai-summary", json={"language": "en"})
            self.assertEqual(sum2.status_code, 200)
            self.assertTrue(sum2.json()["cached"])
            self.assertEqual(len(captured_prompts), 1)

            # Corrupt cached source_links_json -> must still serve safely without 500 or stack trace
            with db_session() as conn:
                conn.execute(
                    "UPDATE ai_summaries SET source_links_json = '{bad-json' WHERE target_type = 'story' AND target_id = ? AND language = 'en'",
                    (sid,),
                )
            sum_corrupt = self.client.post(f"/api/stories/{sid}/ai-summary", json={"language": "en"})
            self.assertEqual(sum_corrupt.status_code, 200)
            self.assertEqual(sum_corrupt.json()["source_links"], [])

            # Adding an update (even within the same UTC second) invalidates content_hash cache
            self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})
            new_up = self.client.post(
                f"/api/stories/{sid}/updates",
                json={"update_type": "observation", "headline": "Water receding at checkpoint 23", "body": "Traffic moving."},
            )
            self.assertEqual(new_up.status_code, 201)
            sum3 = self.client.post(f"/api/stories/{sid}/ai-summary", json={"language": "en"})
            self.assertEqual(sum3.status_code, 200)
            self.assertFalse(sum3.json()["cached"])
            self.assertEqual(len(captured_prompts), 2)

            # Exact 500-char Ask AI works, bounds context, and excludes removed update
            ask_ok = self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": "q" * 500})
            self.assertEqual(ask_ok.status_code, 200)
            self.assertEqual(len(captured_prompts), 3)
            self.assertLessEqual(len(captured_prompts[2]), 6200)
            self.assertNotIn("SECRET_REMOVED_UPDATE_SENTINEL", captured_prompts[2])

        # 3. Concurrent summary requests deduplicate to ONE external LLM call
        rate_limiter.reset()
        concurrent_calls = 0

        async def _slow_llm(system_prompt: str, user_prompt: str, **_kwargs):
            nonlocal concurrent_calls
            concurrent_calls += 1
            await asyncio.sleep(0.05)
            return "Concurrent deduped Hindi summary", "groq"

        async def _run_concurrent():
            app_inst = create_app()
            transport = httpx.ASGITransport(app=app_inst)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
                return await asyncio.gather(
                    ac.post(f"/api/stories/{sid}/ai-summary", json={"language": "hi"}),
                    ac.post(f"/api/stories/{sid}/ai-summary", json={"language": "hi"}),
                    ac.post(f"/api/stories/{sid}/ai-summary", json={"language": "hi"}),
                )

        with patch("app.services_ai._call_llm", side_effect=_slow_llm):
            conc_resps = asyncio.run(_run_concurrent())
            self.assertTrue(all(r.status_code == 200 for r in conc_resps))
            self.assertEqual(concurrent_calls, 1)
            self.assertEqual(sum(1 for r in conc_resps if r.json().get("cached") is False), 1)
            self.assertEqual(sum(1 for r in conc_resps if r.json().get("cached") is True), 2)

        # 4. Provider timeout & HTTP failure never leak API keys and fall back cleanly
        rate_limiter.reset()
        secret_key_sentinel = "gsk_TEST_SECRET_DO_NOT_LEAK_12345"
        with patch.object(settings, "GROQ_API_KEY", secret_key_sentinel), patch.object(settings, "OPENAI_API_KEY", ""):
            with patch("httpx.AsyncClient.post", side_effect=httpx.ReadTimeout("timeout")):
                to_res = self.client.post(f"/api/stories/{sid}/ai-summary", json={"language": "mr"})
                self.assertEqual(to_res.status_code, 200)
                self.assertEqual(to_res.json()["provider"], "extractive_local")
                self.assertNotIn(secret_key_sentinel, to_res.text)

            class _ErrResp:
                status_code = 500
                text = f"Internal auth failure for {secret_key_sentinel}"

            with patch("httpx.AsyncClient.post", return_value=_ErrResp()):
                err_res = self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": "Any flooding now?"})
                self.assertEqual(err_res.status_code, 200)
                self.assertEqual(err_res.json()["provider"], "extractive_local")
                self.assertNotIn(secret_key_sentinel, err_res.text)

        # 5. Rate-limit enforcement & spoofed X-Forwarded-For resistance in production mode (keeps write: separate)
        rate_limiter.reset()
        try:
            with patch.dict(os.environ, {"RAILWAY_ENVIRONMENT": "production", "PRISM_BASE_URL": "https://prism.example"}):
                self.client.post("/api/auth/logout")
                ask_statuses = []
                for idx in range(7):
                    r_ask = self.client.post(
                        f"/api/stories/{sid}/ai-ask",
                        headers={"x-real-ip": "203.0.113.88", "x-forwarded-for": f"198.51.100.{idx + 1}"},
                        json={"question": f"Update status check {idx}?"},
                    )
                    ask_statuses.append(r_ask.status_code)
                    if r_ask.status_code == 429:
                        self.assertIn("retry-after", r_ask.headers)
                self.assertEqual(ask_statuses[:6], [200] * 6)
                self.assertEqual(ask_statuses[6], 429)

                # Separate from write: limiter — authenticated user can still write posts despite story_ai saturation
                self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})
                post_ok = self.client.post(
                    "/api/posts",
                    headers={"x-real-ip": "203.0.113.88"},
                    data={"caption": "Post unaffected by AI rate limit", "category_id": "cat-other", "location_id": "loc-mumbai"},
                )
                self.assertEqual(post_ok.status_code, 201)
        finally:
            rate_limiter.reset()

    def test_18_stage1_google_oauth_security_hardening(self):
        from urllib.parse import parse_qs, urlparse
        from itsdangerous import SignatureExpired

        class _MockResp:
            def __init__(self, status_code: int, payload):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                if isinstance(self._payload, Exception):
                    raise self._payload
                return self._payload

        def _begin_oauth(https_header: bool = False):
            hdrs = {"x-forwarded-proto": "https"} if https_header else {}
            r = self.client.get("/api/auth/google", headers=hdrs, follow_redirects=False)
            self.assertEqual(r.status_code, 302)
            loc = r.headers["location"]
            qs = parse_qs(urlparse(loc).query)
            return qs["state"][0], r

        self.client.post("/api/auth/logout")
        with patch.object(settings, "GOOGLE_CLIENT_ID", "mock-google-client-id"), \
             patch.object(settings, "GOOGLE_CLIENT_SECRET", "mock-google-secret-xyz"):

            # 1. OAuth state cookie attributes over HTTPS & local HTTP
            state_https, resp_https = _begin_oauth(https_header=True)
            set_cookie_hdr = "; ".join(resp_https.headers.get_list("set-cookie")).lower()
            self.assertIn("prism_oauth_state=", set_cookie_hdr)
            self.assertIn("httponly", set_cookie_hdr)
            self.assertIn("samesite=lax", set_cookie_hdr)
            self.assertIn("secure", set_cookie_hdr)

            # 2. access_denied & provider error cancellations redirect gracefully and clear state cookie
            cancel_resp = self.client.get(
                f"/api/auth/google/callback?error=access_denied&error_description=secret_detail&state={state_https}",
                follow_redirects=False,
            )
            self.assertEqual(cancel_resp.status_code, 302)
            self.assertEqual(cancel_resp.headers["location"], "/?auth_error=google_cancelled")
            self.assertFalse(self.client.client.cookies.get("prism_oauth_state"))

            state_err, _ = _begin_oauth()
            other_err = self.client.get(
                f"/api/auth/google/callback?error=server_error&state={state_err}",
                follow_redirects=False,
            )
            self.assertEqual(other_err.status_code, 302)
            self.assertEqual(other_err.headers["location"], "/?auth_error=google_failed")

            # 3. Missing, mismatched, malformed, and expired state rejected & cookie cleared
            _begin_oauth()
            bad_mismatch = self.client.get("/api/auth/google/callback?code=abc&state=wrong-state", follow_redirects=False)
            self.assertEqual(bad_mismatch.status_code, 400)
            self.assertFalse(self.client.client.cookies.get("prism_oauth_state"))

            self.client.client.cookies.set("prism_oauth_state", "malformed_raw_state", domain="testserver.local")
            bad_malformed = self.client.get(
                "/api/auth/google/callback?code=abc&state=malformed_raw_state",
                follow_redirects=False,
            )
            self.assertEqual(bad_malformed.status_code, 400)
            malformed_sc = "; ".join(bad_malformed.headers.get_list("set-cookie")).lower()
            self.assertIn("prism_oauth_state=", malformed_sc)
            self.assertIn("max-age=0", malformed_sc)
            self.client.client.cookies.delete("prism_oauth_state", domain="testserver.local")

            missing_cookie = self.client.get(
                f"/api/auth/google/callback?code=abc&state={state_https}",
                follow_redirects=False,
            )
            self.assertEqual(missing_cookie.status_code, 400)

            st_exp, _ = _begin_oauth()
            with patch("app.security._oauth_state_serializer.loads", side_effect=SignatureExpired("expired")):
                exp_resp = self.client.get(
                    f"/api/auth/google/callback?code=abc&state={st_exp}",
                    follow_redirects=False,
                )
                self.assertEqual(exp_resp.status_code, 400)
                self.assertFalse(self.client.client.cookies.get("prism_oauth_state"))

            # 4. Token endpoint & userinfo failures never leak secrets and clear state cookie
            st_tok_fail, _ = _begin_oauth()
            with patch("httpx.AsyncClient.post", return_value=_MockResp(500, {"error": "mock-google-secret-xyz"})):
                tf_resp = self.client.get(f"/api/auth/google/callback?code=c1&state={st_tok_fail}", follow_redirects=False)
                self.assertEqual(tf_resp.status_code, 400)
                self.assertNotIn("mock-google-secret-xyz", tf_resp.text)
                self.assertFalse(self.client.client.cookies.get("prism_oauth_state"))

            st_net_fail, _ = _begin_oauth()
            with patch("httpx.AsyncClient.post", side_effect=httpx.ReadTimeout("timeout")):
                nf_resp = self.client.get(f"/api/auth/google/callback?code=c1&state={st_net_fail}", follow_redirects=False)
                self.assertEqual(nf_resp.status_code, 502)
                self.assertFalse(self.client.client.cookies.get("prism_oauth_state"))

            st_ui_fail, _ = _begin_oauth()
            with patch("httpx.AsyncClient.post", return_value=_MockResp(200, {"access_token": "tok-1"})), \
                 patch("httpx.AsyncClient.get", return_value=_MockResp(401, {"error": "invalid_token"})):
                ui_resp = self.client.get(f"/api/auth/google/callback?code=c1&state={st_ui_fail}", follow_redirects=False)
                self.assertEqual(ui_resp.status_code, 400)
                self.assertFalse(self.client.client.cookies.get("prism_oauth_state"))

            # 5. Missing/empty sub and email_verified=false rejected cleanly
            for bad_sub in (None, "", "   "):
                st_sub, _ = _begin_oauth()
                with patch("httpx.AsyncClient.post", return_value=_MockResp(200, {"access_token": "tok-1"})), \
                     patch("httpx.AsyncClient.get", return_value=_MockResp(200, {
                         "sub": bad_sub, "email": "newgoogle@example.com", "email_verified": True, "name": "Bad Sub"
                     })):
                    r_sub = self.client.get(f"/api/auth/google/callback?code=c1&state={st_sub}", follow_redirects=False)
                    self.assertEqual(r_sub.status_code, 400)
                    self.assertFalse(self.client.client.cookies.get("prism_oauth_state"))

            st_unver, _ = _begin_oauth()
            with patch("httpx.AsyncClient.post", return_value=_MockResp(200, {"access_token": "tok-1"})), \
                 patch("httpx.AsyncClient.get", return_value=_MockResp(200, {
                     "sub": "g-sub-unver", "email": "oauth_unver@example.com", "email_verified": False, "name": "Unverified"
                 })):
                r_unver = self.client.get(f"/api/auth/google/callback?code=c1&state={st_unver}", follow_redirects=False)
                self.assertEqual(r_unver.status_code, 403)
                self.assertFalse(self.client.client.cookies.get("prism_oauth_state"))

            # 6. New Google account creation succeeds, sets session+CSRF cookies, clears OAuth state
            st_new, _ = _begin_oauth()
            with patch("httpx.AsyncClient.post", return_value=_MockResp(200, {"access_token": "tok-new"})), \
                 patch("httpx.AsyncClient.get", return_value=_MockResp(200, {
                     "sub": "g-sub-new-001",
                     "email": "meera.google@example.com",
                     "email_verified": True,
                     "name": "Meera Google",
                     "picture": "https://lh3.googleusercontent.com/a/photo.jpg",
                 })):
                r_new = self.client.get(f"/api/auth/google/callback?code=c-new&state={st_new}", follow_redirects=False)
                self.assertEqual(r_new.status_code, 302)
                self.assertEqual(r_new.headers["location"], "/")
                self.assertFalse(self.client.client.cookies.get("prism_oauth_state"))
                self.assertTrue(self.client.client.cookies.get(settings.SESSION_COOKIE_NAME))
                self.assertTrue(self.client.client.cookies.get("prism_csrf"))
                me_new = self.client.get("/api/auth/me")
                self.assertEqual(me_new.status_code, 200)
                self.assertEqual(me_new.json()["user"]["email"], "meera.google@example.com")
                self.assertTrue(me_new.json()["user"]["email_verified"])
            self.client.post("/api/auth/logout")

            # 7. Existing Google user login works
            st_login, _ = _begin_oauth()
            with patch("httpx.AsyncClient.post", return_value=_MockResp(200, {"access_token": "tok-login"})), \
                 patch("httpx.AsyncClient.get", return_value=_MockResp(200, {
                     "sub": "g-sub-new-001",
                     "email": "meera.google@example.com",
                     "email_verified": True,
                     "name": "Meera Google",
                 })):
                r_login = self.client.get(f"/api/auth/google/callback?code=c-login&state={st_login}", follow_redirects=False)
                self.assertEqual(r_login.status_code, 302)
                self.assertEqual(self.client.get("/api/auth/me").json()["user"]["email"], "meera.google@example.com")
            self.client.post("/api/auth/logout")

            # 8. Link existing unlinked email account when email_verified=true, then reject conflicting google_id
            reg_link = self.client.post(
                "/api/auth/register",
                json={
                    "username": "oauth_link_user",
                    "email": "oauth_link@example.com",
                    "password": "Password123",
                    "display_name": "OAuth Link User",
                },
            )
            self.assertEqual(reg_link.status_code, 201)
            self.client.post("/api/auth/logout")

            st_link, _ = _begin_oauth()
            with patch("httpx.AsyncClient.post", return_value=_MockResp(200, {"access_token": "tok-link"})), \
                 patch("httpx.AsyncClient.get", return_value=_MockResp(200, {
                     "sub": "g-sub-linked-001",
                     "email": "oauth_link@example.com",
                     "email_verified": True,
                     "name": "OAuth Link User",
                 })):
                r_link = self.client.get(f"/api/auth/google/callback?code=c-link&state={st_link}", follow_redirects=False)
                self.assertEqual(r_link.status_code, 302)
                self.assertEqual(self.client.get("/api/auth/me").json()["user"]["username"], "oauth_link_user")
            self.client.post("/api/auth/logout")

            # Conflict: same email with DIFFERENT sub must NOT overwrite google_id
            st_conf, _ = _begin_oauth()
            with patch("httpx.AsyncClient.post", return_value=_MockResp(200, {"access_token": "tok-conf"})), \
                 patch("httpx.AsyncClient.get", return_value=_MockResp(200, {
                     "sub": "g-sub-attacker-999",
                     "email": "oauth_link@example.com",
                     "email_verified": True,
                     "name": "Attacker",
                 })):
                r_conf = self.client.get(f"/api/auth/google/callback?code=c-conf&state={st_conf}", follow_redirects=False)
                self.assertEqual(r_conf.status_code, 409)
                self.assertIsNone(self.client.get("/api/auth/me").json()["user"])
                with db_session() as conn:
                    gid = conn.execute("SELECT google_id FROM users WHERE email = 'oauth_link@example.com'").fetchone()["google_id"]
                    self.assertEqual(gid, "g-sub-linked-001")

            # Conflict: existing google_id belongs to user A while email belongs to user B
            st_cross, _ = _begin_oauth()
            with patch("httpx.AsyncClient.post", return_value=_MockResp(200, {"access_token": "tok-cross"})), \
                 patch("httpx.AsyncClient.get", return_value=_MockResp(200, {
                     "sub": "g-sub-linked-001",
                     "email": "meera.google@example.com",
                     "email_verified": True,
                     "name": "Cross Account",
                 })):
                r_cross = self.client.get(f"/api/auth/google/callback?code=c-cross&state={st_cross}", follow_redirects=False)
                self.assertEqual(r_cross.status_code, 409)

            # 9. Suspended & banned users are rejected cleanly
            with db_session() as conn:
                conn.execute("UPDATE users SET is_suspended = 1 WHERE email = 'meera.google@example.com'")
            try:
                st_susp, _ = _begin_oauth()
                with patch("httpx.AsyncClient.post", return_value=_MockResp(200, {"access_token": "tok-s"})), \
                     patch("httpx.AsyncClient.get", return_value=_MockResp(200, {
                         "sub": "g-sub-new-001", "email": "meera.google@example.com", "email_verified": True
                     })):
                    self.assertEqual(
                        self.client.get(f"/api/auth/google/callback?code=c-s&state={st_susp}", follow_redirects=False).status_code,
                        403,
                    )
                with db_session() as conn:
                    conn.execute("UPDATE users SET is_suspended = 0, is_banned = 1 WHERE email = 'meera.google@example.com'")
                st_ban, _ = _begin_oauth()
                with patch("httpx.AsyncClient.post", return_value=_MockResp(200, {"access_token": "tok-b"})), \
                     patch("httpx.AsyncClient.get", return_value=_MockResp(200, {
                         "sub": "g-sub-new-001", "email": "meera.google@example.com", "email_verified": True
                     })):
                    self.assertEqual(
                        self.client.get(f"/api/auth/google/callback?code=c-b&state={st_ban}", follow_redirects=False).status_code,
                        403,
                    )
            finally:
                with db_session() as conn:
                    conn.execute("UPDATE users SET is_suspended = 0, is_banned = 0 WHERE email = 'meera.google@example.com'")

            # 10. Database failure handling leaves no partial state and clears OAuth cookie
            st_dbf, _ = _begin_oauth()
            with patch("httpx.AsyncClient.post", return_value=_MockResp(200, {"access_token": "tok-db"})), \
                 patch("httpx.AsyncClient.get", return_value=_MockResp(200, {
                     "sub": "g-sub-dbfail-1", "email": "dbfail@example.com", "email_verified": True
                 })), \
                 patch("app.routes_auth.run_db_async", side_effect=sqlite3.OperationalError("simulated db failure")):
                r_dbf = self.client.get(f"/api/auth/google/callback?code=c-db&state={st_dbf}", follow_redirects=False)
                self.assertEqual(r_dbf.status_code, 500)
                self.assertNotIn("simulated db failure", r_dbf.text)
                self.assertFalse(self.client.client.cookies.get("prism_oauth_state"))
                with db_session() as conn:
                    self.assertIsNone(conn.execute("SELECT 1 FROM users WHERE email = 'dbfail@example.com'").fetchone())

    def test_19_stage1_ai_and_translation_provider_hardening(self):
        rate_limiter.reset()

        class _JsonHttpResp:
            def __init__(self, status_code: int, payload: Any):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                if isinstance(self._payload, Exception):
                    raise self._payload
                return self._payload

        # Prepare dedicated story and post for Task 4 verification
        self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})
        st_res = self.client.post(
            "/api/stories",
            json={
                "title": "Task 4 AI & Translation Test Story",
                "summary": "Initial local market update in Jawhar",
                "category_id": "cat-business",
                "location_id": "loc-jawhar",
            },
        )
        self.assertEqual(st_res.status_code, 201)
        sid = st_res.json()["story_id"]
        self.client.post(
            f"/api/stories/{sid}/updates",
            json={"update_type": "observation", "headline": "Repair crew deployed", "body": "Valves under inspection."},
        )

        post_res = self.client.post(
            "/api/posts",
            data={
                "caption": "Initial road closure near Boisar",
                "description": "Expect 20 minute delay on MIDC road",
                "category_id": "cat-traffic",
                "location_id": "loc-boisar",
                "language": "en",
            },
        )
        self.assertEqual(post_res.status_code, 201)
        pid = post_res.json()["post"]["id"]

        # 1. Admin kill switch: platform_settings.ai_enabled = '0' blocks ALL external AI & translation HTTP calls
        self.client.post("/api/auth/login", json={"identifier": settings.ADMIN_EMAIL, "password": settings.ADMIN_PASSWORD})
        self.assertEqual(self.client.put("/api/admin/settings", json={"settings": {"ai_enabled": "0"}}).status_code, 200)
        try:
            with patch.object(settings, "GROQ_API_KEY", "gsk_killswitch_secret"), \
                 patch.object(settings, "OPENAI_API_KEY", "sk_killswitch_secret"), \
                 patch.object(settings, "TRANSLATE_API_URL", "https://translate.example.test/translate"), \
                 patch.object(settings, "TRANSLATE_API_KEY", "tr_killswitch_secret"), \
                 patch("httpx.AsyncClient.post", side_effect=AssertionError("External HTTP call must NOT occur when ai_enabled=0")):
                s_off = self.client.post(f"/api/stories/{sid}/ai-summary", json={"language": "en"})
                self.assertEqual(s_off.status_code, 200)
                self.assertEqual(s_off.json()["provider"], "extractive_local")

                a_off = self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": "Are valves inspected?"})
                self.assertEqual(a_off.status_code, 200)
                self.assertEqual(a_off.json()["provider"], "extractive_local")

                with patch.object(settings, "TRANSLATE_PROVIDER", "auto"):
                    tr_off_auto = self.client.post("/api/translate", json={"source_type": "post", "source_id": pid, "target_language": "hi"})
                    self.assertEqual(tr_off_auto.status_code, 200)
                    self.assertEqual(tr_off_auto.json()["provider"], "local_fallback")

                with patch.object(settings, "TRANSLATE_PROVIDER", "translate_api"):
                    tr_off_api = self.client.post("/api/translate", json={"source_type": "post", "source_id": pid, "target_language": "mr"})
                    self.assertEqual(tr_off_api.status_code, 200)
                    self.assertEqual(tr_off_api.json()["provider"], "local_fallback")

                sug_off = self.client.post("/api/ai/suggest-category", json={"caption": "Heavy rainfall flooding road"})
                self.assertEqual(sug_off.status_code, 200)
                self.assertFalse(sug_off.json()["ai_enabled"])

                dup_off = self.client.post("/api/ai/check-duplicate", json={"caption": "Initial road closure near Boisar", "location_id": "loc-boisar", "category_id": "cat-traffic"})
                self.assertEqual(dup_off.status_code, 200)
                self.assertFalse(dup_off.json()["ai_enabled"])
        finally:
            self.assertEqual(self.client.put("/api/admin/settings", json={"settings": {"ai_enabled": "1"}}).status_code, 200)

        # Verify re-enabling ai_enabled invalidates previous local_fallback cached translation without manual DB cleanup
        async def _tr_re_enabled(self_c, url, headers=None, json=None, **kw):
            return _JsonHttpResp(200, {"translatedText": f"[ON:{json.get('target')}] {json.get('q', '')}"})

        with patch.object(settings, "TRANSLATE_PROVIDER", "auto"), \
             patch.object(settings, "TRANSLATE_API_URL", "https://translate.example.test/translate"), \
             patch.object(settings, "TRANSLATE_API_KEY", ""), \
             patch("httpx.AsyncClient.post", new=_tr_re_enabled):
            tr_back_on = self.client.post("/api/translate", json={"source_type": "post", "source_id": pid, "target_language": "hi"})
            self.assertEqual(tr_back_on.status_code, 200)
            self.assertFalse(tr_back_on.json()["cached"])
            self.assertEqual(tr_back_on.json()["provider"], "translate_api")

        # Clear translations created above so subsequent provider tests start from an empty cache
        with db_session() as conn:
            conn.execute("DELETE FROM translations WHERE source_id = ?", (pid,))

        rate_limiter.reset()
        calls_log: list[dict[str, Any]] = []

        # 2. Groq success, OpenAI success (with custom PRISM_OPENAI_MODEL), Groq->OpenAI fallback, local fallback, explicit provider selection
        with patch.object(settings, "GROQ_API_KEY", "gsk_test_key_999"), \
             patch.object(settings, "OPENAI_API_KEY", "sk_test_key_999"), \
             patch.object(settings, "TRANSLATE_API_URL", ""):

            # 2a. Auto mode -> Groq succeeds first
            async def _groq_ok(self_c, url, headers=None, json=None, **kw):
                calls_log.append({"url": url, "headers": headers or {}, "json": json or {}})
                return _JsonHttpResp(200, {"choices": [{"message": {"content": "Groq summary ok"}}]})

            calls_log.clear()
            with patch.object(settings, "AI_PROVIDER", "auto"), patch("httpx.AsyncClient.post", new=_groq_ok):
                r_g = self.client.post(f"/api/stories/{sid}/ai-summary", json={"language": "en"})
                self.assertEqual(r_g.status_code, 200)
                self.assertEqual(r_g.json()["provider"], "groq")
                self.assertEqual(len(calls_log), 1)
                self.assertIn("groq.com", calls_log[0]["url"])

            # 2b. Explicit OpenAI provider + configurable PRISM_OPENAI_MODEL (never calls Groq)
            async def _openai_ok(self_c, url, headers=None, json=None, **kw):
                calls_log.append({"url": url, "headers": headers or {}, "json": json or {}})
                return _JsonHttpResp(200, {"choices": [{"message": {"content": "OpenAI custom model answer"}}]})

            calls_log.clear()
            with patch.object(settings, "AI_PROVIDER", "openai"), \
                 patch.object(settings, "OPENAI_MODEL", "gpt-4.1-mini"), \
                 patch("httpx.AsyncClient.post", new=_openai_ok):
                r_oa = self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": "Which crew was deployed?"})
                self.assertEqual(r_oa.status_code, 200)
                self.assertEqual(r_oa.json()["provider"], "openai")
                self.assertEqual(len(calls_log), 1)
                self.assertIn("openai.com", calls_log[0]["url"])
                self.assertEqual(calls_log[0]["json"]["model"], "gpt-4.1-mini")

            # 2c. Auto fallback: Groq 429 quota -> OpenAI succeeds
            async def _groq_429_then_openai_ok(self_c, url, headers=None, json=None, **kw):
                calls_log.append({"url": url, "json": json or {}})
                if "groq.com" in url:
                    return _JsonHttpResp(429, {"error": "rate_limit_exceeded gsk_test_key_999"})
                return _JsonHttpResp(200, {"choices": [{"message": {"content": "Fallback OpenAI response"}}]})

            calls_log.clear()
            with patch.object(settings, "AI_PROVIDER", "auto"), patch("httpx.AsyncClient.post", new=_groq_429_then_openai_ok):
                r_fb = self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": "What is happening?"})
                self.assertEqual(r_fb.status_code, 200)
                self.assertEqual(r_fb.json()["provider"], "openai")
                self.assertEqual(len(calls_log), 2)
                self.assertIn("groq.com", calls_log[0]["url"])
                self.assertIn("openai.com", calls_log[1]["url"])

            # 2d. Explicit provider 'groq' MUST NOT fall back to OpenAI when Groq fails (401/403/5xx/malformed/timeout)
            for status_or_exc in (401, 403, 503, ValueError("bad json"), httpx.ReadTimeout("slow")):
                calls_log.clear()

                async def _groq_fail_only(self_c, url, headers=None, json=None, **kw):
                    calls_log.append({"url": url})
                    if isinstance(status_or_exc, Exception):
                        raise status_or_exc
                    if isinstance(status_or_exc, int):
                        return _JsonHttpResp(status_or_exc, {"error": "gsk_test_key_999 denied"})
                    return _JsonHttpResp(200, {})

                with patch.object(settings, "AI_PROVIDER", "groq"), patch("httpx.AsyncClient.post", new=_groq_fail_only):
                    r_exp = self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": "Explicit groq fail test?"})
                    self.assertEqual(r_exp.status_code, 200)
                    self.assertEqual(r_exp.json()["provider"], "extractive_local")
                    self.assertNotIn("gsk_test_key_999", r_exp.text)
                    self.assertEqual(len(calls_log), 1)
                    self.assertIn("groq.com", calls_log[0]["url"])

            # 2e. Malformed 200 JSON payload from OpenAI -> falls back cleanly to extractive_local
            async def _malformed_200(self_c, url, headers=None, json=None, **kw):
                return _JsonHttpResp(200, {"choices": [{"message": {"content": None}}]})

            with patch.object(settings, "AI_PROVIDER", "openai"), patch("httpx.AsyncClient.post", new=_malformed_200):
                r_mal = self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": "Malformed payload check?"})
                self.assertEqual(r_mal.status_code, 200)
                self.assertEqual(r_mal.json()["provider"], "extractive_local")

            # 2f. Explicit 'local' provider makes zero outbound requests
            with patch.object(settings, "AI_PROVIDER", "local"), \
                 patch("httpx.AsyncClient.post", side_effect=AssertionError("Local mode must never call HTTP")):
                r_loc = self.client.post(f"/api/stories/{sid}/ai-summary", json={"language": "hi"})
                self.assertEqual(r_loc.status_code, 200)
                self.assertEqual(r_loc.json()["provider"], "extractive_local")

        # 3. Translation providers, priority, Markdown fence stripping, cache reuse, and invalidation
        rate_limiter.reset()
        tr_calls: list[dict[str, Any]] = []

        # 3a. TRANSLATE_API_URL preferred BEFORE LLM in 'auto' mode; works WITH and WITHOUT TRANSLATE_API_KEY
        async def _translate_api_ok(self_c, url, headers=None, json=None, **kw):
            tr_calls.append({"url": url, "headers": headers or {}, "json": json or {}})
            txt = json.get("q", "")
            return _JsonHttpResp(200, {"translatedText": f"[API:{json.get('target')}] {txt}"})

        # Without API key
        tr_calls.clear()
        with patch.object(settings, "TRANSLATE_PROVIDER", "auto"), \
             patch.object(settings, "TRANSLATE_API_URL", "https://translate.example.test/translate"), \
             patch.object(settings, "TRANSLATE_API_KEY", ""), \
             patch.object(settings, "GROQ_API_KEY", "gsk_should_not_be_used_first"), \
             patch("httpx.AsyncClient.post", new=_translate_api_ok):
            t1 = self.client.post("/api/translate", json={"source_type": "post", "source_id": pid, "target_language": "hi"})
            self.assertEqual(t1.status_code, 200)
            self.assertEqual(t1.json()["provider"], "translate_api")
            self.assertIn("[API:hi]", t1.json()["translated_title"])
            self.assertFalse(t1.json()["cached"])
            self.assertEqual(len(tr_calls), 2)
            self.assertNotIn("Authorization", tr_calls[0]["headers"])
            self.assertNotIn("api_key", tr_calls[0]["json"])

        # Cache reuse on repeat request -> 0 outbound calls and cached=True
        with patch("httpx.AsyncClient.post", side_effect=AssertionError("Cache hit must not call provider")):
            t1_cached = self.client.post("/api/translate", json={"source_type": "post", "source_id": pid, "target_language": "hi"})
            self.assertEqual(t1_cached.status_code, 200)
            self.assertTrue(t1_cached.json()["cached"])
            self.assertEqual(t1_cached.json()["provider"], "translate_api")

        # Source post edit invalidates cached translation -> calls provider again (with TRANSLATE_API_KEY)
        self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})
        edit_res = self.client.put(
            f"/api/posts/{pid}",
            json={"caption": "Updated road reopened near Boisar", "description": "Traffic moving smoothly now."},
        )
        self.assertEqual(edit_res.status_code, 200)

        tr_calls.clear()
        with patch.object(settings, "TRANSLATE_PROVIDER", "auto"), \
             patch.object(settings, "TRANSLATE_API_URL", "https://translate.example.test/translate"), \
             patch.object(settings, "TRANSLATE_API_KEY", "tr_secret_key_777"), \
             patch("httpx.AsyncClient.post", new=_translate_api_ok):
            t2 = self.client.post("/api/translate", json={"source_type": "post", "source_id": pid, "target_language": "hi"})
            self.assertEqual(t2.status_code, 200)
            self.assertFalse(t2.json()["cached"])
            self.assertIn("Updated road reopened", t2.json()["translated_title"])
            self.assertEqual(tr_calls[0]["headers"].get("Authorization"), "Bearer tr_secret_key_777")
            self.assertNotIn("X-API-Key", tr_calls[0]["headers"])
            self.assertNotIn("api_key", tr_calls[0]["json"])
            self.assertNotIn("tr_secret_key_777", t2.text)

        # 3b. Translate API failure -> LLM fallback with Markdown code-fence JSON stripping
        rate_limiter.reset()

        async def _tr_fail_then_fenced_llm(self_c, url, headers=None, json=None, **kw):
            if "translate.example.test" in url:
                return _JsonHttpResp(503, {"error": "tr_secret_key_777 unavailable"})
            return _JsonHttpResp(
                200,
                {
                    "choices": [
                        {
                            "message": {
                                "content": '```json\n{"title": "बोईसर रस्ता पुन्हा सुरू", "body": "वाहतूक सुरळीत आहे."}\n```'
                            }
                        }
                    ]
                },
            )

        with patch.object(settings, "TRANSLATE_PROVIDER", "auto"), \
             patch.object(settings, "TRANSLATE_API_URL", "https://translate.example.test/translate"), \
             patch.object(settings, "TRANSLATE_API_KEY", "tr_secret_key_777"), \
             patch.object(settings, "GROQ_API_KEY", "gsk_tr_fallback"), \
             patch("httpx.AsyncClient.post", new=_tr_fail_then_fenced_llm):
            t3 = self.client.post("/api/translate", json={"source_type": "post", "source_id": pid, "target_language": "mr"})
            self.assertEqual(t3.status_code, 200)
            self.assertEqual(t3.json()["provider"], "groq")
            self.assertEqual(t3.json()["translated_title"], "बोईसर रस्ता पुन्हा सुरू")
            self.assertEqual(t3.json()["translated_body"], "वाहतूक सुरळीत आहे.")

        # 3c. Malformed LLM translation JSON -> falls back safely to local_fallback without exposing junk
        with db_session() as conn:
            conn.execute("DELETE FROM translations WHERE source_id = ? AND target_language = 'mr'", (pid,))

        async def _llm_malformed_tr(self_c, url, headers=None, json=None, **kw):
            return _JsonHttpResp(200, {"choices": [{"message": {"content": "Not valid JSON {oops}"}}]})

        with patch.object(settings, "TRANSLATE_PROVIDER", "groq"), \
             patch.object(settings, "GROQ_API_KEY", "gsk_tr_malformed"), \
             patch("httpx.AsyncClient.post", new=_llm_malformed_tr):
            t_mal = self.client.post("/api/translate", json={"source_type": "post", "source_id": pid, "target_language": "mr"})
            self.assertEqual(t_mal.status_code, 200)
            self.assertEqual(t_mal.json()["provider"], "local_fallback")
            self.assertIn("[Marathi Preview]", t_mal.json()["translated_title"])

        # 3d. Invalid source_language / target_language validation
        self.assertEqual(
            self.client.post("/api/translate", json={"source_type": "post", "source_id": pid, "target_language": "fr"}).status_code,
            400,
        )
        self.assertEqual(
            self.client.post("/api/translate", json={"source_type": "post", "source_id": pid, "source_language": "de", "target_language": "hi"}).status_code,
            400,
        )

        # 3e. Translation cache reuse and invalidation for story, civic_issue, and event
        rate_limiter.reset()
        self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})
        civic_res = self.client.post(
            "/api/civic-issues",
            json={
                "title": "Streetlight out near Boisar station",
                "description": "Three poles dark near east exit.",
                "category": "Broken streetlights",
                "location_id": "loc-boisar",
            },
        )
        self.assertEqual(civic_res.status_code, 201)
        cid = civic_res.json()["issue_id"]

        evt_res = self.client.post(
            "/api/events",
            json={
                "title": "Palghar Monsoon Cleanup Drive",
                "description": "Volunteers meet at station gate.",
                "category_id": "cat-events",
                "location_id": "loc-palghar",
                "starts_at": "2027-06-15T09:00:00Z",
            },
        )
        self.assertEqual(evt_res.status_code, 201)
        eid = evt_res.json()["event_id"]

        with patch.object(settings, "TRANSLATE_PROVIDER", "auto"), \
             patch.object(settings, "TRANSLATE_API_URL", "https://translate.example.test/translate"), \
             patch.object(settings, "TRANSLATE_API_KEY", ""), \
             patch("httpx.AsyncClient.post", new=_translate_api_ok):
            for stype, sid_item in (("story", sid), ("civic_issue", cid), ("event", eid)):
                first = self.client.post("/api/translate", json={"source_type": stype, "source_id": sid_item, "target_language": "hi"})
                self.assertEqual(first.status_code, 200)
                self.assertFalse(first.json()["cached"])
                self.assertEqual(first.json()["provider"], "translate_api")

        with patch("httpx.AsyncClient.post", side_effect=AssertionError("Cache hit expected for unchanged sources")):
            for stype, sid_item in (("story", sid), ("civic_issue", cid), ("event", eid)):
                rep = self.client.post("/api/translate", json={"source_type": stype, "source_id": sid_item, "target_language": "hi"})
                self.assertEqual(rep.status_code, 200)
                self.assertTrue(rep.json()["cached"])

        # Edit event via PUT /api/events/{eid}, and update story & civic_issue source text -> must invalidate cache
        evt_edit = self.client.put(
            f"/api/events/{eid}",
            json={
                "title": "Palghar Coastal Cleanup Drive",
                "description": "Volunteers meet at west beach gate.",
                "category_id": "cat-events",
                "location_id": "loc-palghar",
                "starts_at": "2027-06-15T09:00:00Z",
            },
        )
        self.assertEqual(evt_edit.status_code, 200)
        with db_session() as conn:
            conn.execute("UPDATE live_stories SET summary = ? WHERE id = ?", ("Updated market status in Jawhar", sid))
            conn.execute("UPDATE civic_issues SET description = ? WHERE id = ?", ("Five poles restored, two still dark.", cid))

        with patch.object(settings, "TRANSLATE_PROVIDER", "auto"), \
             patch.object(settings, "TRANSLATE_API_URL", "https://translate.example.test/translate"), \
             patch.object(settings, "TRANSLATE_API_KEY", ""), \
             patch("httpx.AsyncClient.post", new=_translate_api_ok):
            st_after = self.client.post("/api/translate", json={"source_type": "story", "source_id": sid, "target_language": "hi"})
            self.assertEqual(st_after.status_code, 200)
            self.assertFalse(st_after.json()["cached"])
            self.assertIn("Updated market status", st_after.json()["translated_body"])

            ci_after = self.client.post("/api/translate", json={"source_type": "civic_issue", "source_id": cid, "target_language": "hi"})
            self.assertEqual(ci_after.status_code, 200)
            self.assertFalse(ci_after.json()["cached"])
            self.assertIn("Five poles restored", ci_after.json()["translated_body"])

            ev_after = self.client.post("/api/translate", json={"source_type": "event", "source_id": eid, "target_language": "hi"})
            self.assertEqual(ev_after.status_code, 200)
            self.assertFalse(ev_after.json()["cached"])
            self.assertIn("Palghar Coastal Cleanup", ev_after.json()["translated_title"])

        # 3f. Rate-limit still enforced under production mode on translation & AI endpoints
        rate_limiter.reset()
        try:
            with patch.dict(os.environ, {"RAILWAY_ENVIRONMENT": "production", "PRISM_BASE_URL": "https://prism.example"}):
                self.client.post("/api/auth/logout")
                sum_statuses = [
                    self.client.post(
                        f"/api/stories/{sid}/ai-ask",
                        headers={"x-real-ip": "203.0.113.140", "x-forwarded-for": f"198.51.100.{i}"},
                        json={"question": f"Rate limit probe {i}"},
                    ).status_code
                    for i in range(1, 8)
                ]
                self.assertEqual(sum_statuses[:6], [200] * 6)
                self.assertEqual(sum_statuses[6], 429)
        finally:
            rate_limiter.reset()

    def test_20_stage1_task5_integration_readiness_matrix(self):
        rate_limiter.reset()

        class _MockJsonResp:
            def __init__(self, status_code: int, payload: Any, text: str = ""):
                self.status_code = status_code
                self._payload = payload
                self.text = text

            def json(self):
                if isinstance(self._payload, Exception):
                    raise self._payload
                return self._payload

        # Seed dedicated story & post for comprehensive readiness matrix
        self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})
        st_res = self.client.post(
            "/api/stories",
            json={
                "title": "Task 5 Provider Readiness Matrix Story",
                "summary": "Monsoon drain inspection in Dahanu",
                "category_id": "cat-issues",
                "location_id": "loc-dahanu",
            },
        )
        self.assertEqual(st_res.status_code, 201)
        sid = st_res.json()["story_id"]
        self.client.post(
            f"/api/stories/{sid}/updates",
            json={"update_type": "observation", "headline": "Pump team on site", "body": "Clearing culvert near station."},
        )
        post_res = self.client.post(
            "/api/posts",
            data={
                "caption": "Traffic slow near Dahanu road",
                "description": "Single lane open while repair work completes",
                "category_id": "cat-traffic",
                "location_id": "loc-dahanu",
                "language": "en",
            },
        )
        self.assertEqual(post_res.status_code, 201)
        pid = post_res.json()["post"]["id"]

        observed_calls: list[dict[str, Any]] = []
        observed_timeouts: list[Any] = []
        orig_async_client = httpx.AsyncClient

        class _CapturingAsyncClient(orig_async_client):
            def __init__(self, *args, **kwargs):
                observed_timeouts.append(kwargs.get("timeout"))
                super().__init__(*args, **kwargs)

        # 1. Missing API keys & explicit provider isolation
        with patch("httpx.AsyncClient.post", side_effect=AssertionError("Must not call HTTP without key")):
            with patch.object(settings, "AI_PROVIDER", "auto"), \
                 patch.object(settings, "GROQ_API_KEY", ""), \
                 patch.object(settings, "OPENAI_API_KEY", ""):
                r_nokey = self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": "Missing keys check?"})
                self.assertEqual(r_nokey.status_code, 200)
                self.assertEqual(r_nokey.json()["provider"], "extractive_local")

            with patch.object(settings, "AI_PROVIDER", "groq"), \
                 patch.object(settings, "GROQ_API_KEY", ""), \
                 patch.object(settings, "OPENAI_API_KEY", "sk_must_not_fallback"):
                r_nogroq = self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": "Groq key unset check?"})
                self.assertEqual(r_nogroq.status_code, 200)
                self.assertEqual(r_nogroq.json()["provider"], "extractive_local")

        # 2. Explicit groq success (never calls OpenAI), custom PRISM_AI_MODEL, prompt/token/timeout bounds
        async def _llm_ok_capture(self_c, url, headers=None, json=None, **kw):
            observed_calls.append({"url": url, "headers": headers or {}, "json": json or {}})
            return _MockJsonResp(200, {"choices": [{"message": {"content": "Grounded answer"}}]})

        observed_calls.clear()
        observed_timeouts.clear()
        with patch("httpx.AsyncClient", _CapturingAsyncClient), \
             patch.object(settings, "AI_PROVIDER", "groq"), \
             patch.object(settings, "AI_MODEL", "llama-3.3-70b-versatile"), \
             patch.object(settings, "GROQ_API_KEY", "gsk_t5_secret_1"), \
             patch.object(settings, "OPENAI_API_KEY", "sk_t5_secret_1"), \
             patch("httpx.AsyncClient.post", new=_llm_ok_capture):
            r_g = self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": "Explicit groq bounds check?"})
            self.assertEqual(r_g.status_code, 200)
            self.assertEqual(r_g.json()["provider"], "groq")
            self.assertEqual(len(observed_calls), 1)
            self.assertEqual(observed_calls[0]["url"], "https://api.groq.com/openai/v1/chat/completions")
            self.assertEqual(observed_calls[0]["json"]["model"], "llama-3.3-70b-versatile")
            self.assertEqual(observed_calls[0]["json"]["max_completion_tokens"], 400)
            self.assertNotIn("max_tokens", observed_calls[0]["json"])
            self.assertNotIn("reasoning_effort", observed_calls[0]["json"])
            self.assertNotIn("include_reasoning", observed_calls[0]["json"])
            self.assertNotIn("reasoning_format", observed_calls[0]["json"])
            self.assertLessEqual(len(observed_calls[0]["json"]["messages"][0]["content"]), 1500)
            self.assertLessEqual(len(observed_calls[0]["json"]["messages"][1]["content"]), 7000)
            self.assertEqual(observed_timeouts[-1], 12.0)

        # 3. OpenAI 401/403/429/5xx/timeout/invalid JSON/unexpected shapes in explicit openai mode & secret log safety
        openai_failures = [
            _MockJsonResp(401, {"error": "sk_log_sentinel_99"}, text="sk_log_sentinel_99"),
            _MockJsonResp(403, {"error": "forbidden"}, text="sk_log_sentinel_99"),
            _MockJsonResp(429, {"error": "quota"}, text="sk_log_sentinel_99"),
            _MockJsonResp(502, {"error": "bad gateway"}, text="sk_log_sentinel_99"),
            httpx.ReadTimeout("openai timeout"),
            _MockJsonResp(200, ValueError("bad json")),
            _MockJsonResp(200, ["unexpected-list"]),
            _MockJsonResp(200, {"choices": []}),
            _MockJsonResp(200, {"choices": [{"message": {"content": "   "}}]}),
        ]
        for idx, failure in enumerate(openai_failures):
            rate_limiter.reset()
            observed_calls.clear()

            async def _openai_fail_only(self_c, url, headers=None, json=None, **kw):
                observed_calls.append({"url": url})
                if isinstance(failure, Exception):
                    raise failure
                return failure

            with patch.object(settings, "AI_PROVIDER", "openai"), \
                 patch.object(settings, "GROQ_API_KEY", "gsk_must_not_run"), \
                 patch.object(settings, "OPENAI_API_KEY", "sk_log_sentinel_99"), \
                 patch("httpx.AsyncClient.post", new=_openai_fail_only), \
                 self.assertLogs("prism_post.ai", level="WARNING") as log_cap:
                r_of = self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": f"OpenAI fail {idx}?"})
                self.assertEqual(r_of.status_code, 200)
                self.assertEqual(r_of.json()["provider"], "extractive_local")
                self.assertNotIn("sk_log_sentinel_99", r_of.text)
                self.assertNotIn("sk_log_sentinel_99", "\n".join(log_cap.output))
                self.assertEqual([c["url"] for c in observed_calls], ["https://api.openai.com/v1/chat/completions"])

        # 4. Auto mode: both Groq AND OpenAI fail -> exact 2 calls then extractive_local
        rate_limiter.reset()
        observed_calls.clear()

        async def _both_ai_fail(self_c, url, headers=None, json=None, **kw):
            observed_calls.append({"url": url})
            if "groq.com" in url:
                return _MockJsonResp(401, {"error": "gsk_bad"})
            return _MockJsonResp(503, {"error": "sk_down"})

        with patch.object(settings, "AI_PROVIDER", "auto"), \
             patch.object(settings, "GROQ_API_KEY", "gsk_bad"), \
             patch.object(settings, "OPENAI_API_KEY", "sk_down"), \
             patch("httpx.AsyncClient.post", new=_both_ai_fail):
            r_both = self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": "Both down test?"})
            self.assertEqual(r_both.status_code, 200)
            self.assertEqual(r_both.json()["provider"], "extractive_local")
            self.assertEqual(
                [c["url"] for c in observed_calls],
                [
                    "https://api.groq.com/openai/v1/chat/completions",
                    "https://api.openai.com/v1/chat/completions",
                ],
            )

        # 5. Translation API failure matrix (401/403/429/5xx/timeout/invalid JSON/unexpected shapes)
        # In explicit translate_api mode, failures MUST NOT call Groq or OpenAI; in auto mode, multi-hop fallback works
        tr_failures = [
            _MockJsonResp(401, {"error": "tr_log_sentinel_88"}),
            _MockJsonResp(403, {"error": "tr_log_sentinel_88"}),
            _MockJsonResp(429, {"error": "rate_limit"}),
            _MockJsonResp(502, {"error": "upstream"}),
            httpx.ReadTimeout("translate timeout"),
            _MockJsonResp(200, ValueError("bad json")),
            _MockJsonResp(200, ["not-a-dict"]),
            _MockJsonResp(200, {"translatedText": 12345}),
            _MockJsonResp(200, {"translatedText": "   "}),
        ]
        for idx, tr_fail in enumerate(tr_failures):
            rate_limiter.reset()
            with db_session() as conn:
                conn.execute("DELETE FROM translations WHERE source_id = ?", (pid,))
            observed_calls.clear()
            observed_timeouts.clear()

            async def _tr_api_fail_only(self_c, url, headers=None, json=None, **kw):
                observed_calls.append({"url": url, "headers": headers or {}, "json": json or {}})
                if isinstance(tr_fail, Exception):
                    raise tr_fail
                return tr_fail

            with patch("httpx.AsyncClient", _CapturingAsyncClient), \
                 patch.object(settings, "TRANSLATE_PROVIDER", "translate_api"), \
                 patch.object(settings, "TRANSLATE_API_URL", "https://translate.example.test/translate"), \
                 patch.object(settings, "TRANSLATE_API_KEY", "tr_log_sentinel_88"), \
                 patch.object(settings, "GROQ_API_KEY", "gsk_must_not_run"), \
                 patch.object(settings, "OPENAI_API_KEY", "sk_must_not_run"), \
                 patch("httpx.AsyncClient.post", new=_tr_api_fail_only), \
                 self.assertLogs("prism_post.ai", level="WARNING") as log_cap:
                rt = self.client.post("/api/translate", json={"source_type": "post", "source_id": pid, "target_language": "hi"})
                self.assertEqual(rt.status_code, 200)
                self.assertEqual(rt.json()["provider"], "local_fallback")
                self.assertNotIn("tr_log_sentinel_88", rt.text)
                self.assertNotIn("tr_log_sentinel_88", "\n".join(log_cap.output))
                self.assertEqual(len(observed_calls), 1)
                self.assertEqual(observed_calls[0]["url"], "https://translate.example.test/translate")
                self.assertEqual(observed_calls[0]["headers"].get("Authorization"), "Bearer tr_log_sentinel_88")
                self.assertNotIn("api_key", observed_calls[0]["json"])
                self.assertEqual(observed_timeouts[-1], 10.0)

        # 6. Multi-hop auto fallback: translate_api -> groq -> openai -> local_fallback, plus explicit openai/llm/local
        rate_limiter.reset()
        with db_session() as conn:
            conn.execute("DELETE FROM translations WHERE source_id = ?", (pid,))
        observed_calls.clear()

        async def _tr_multihop_openai(self_c, url, headers=None, json=None, **kw):
            observed_calls.append({"url": url})
            if "translate.example.test" in url:
                return _MockJsonResp(503, {"error": "down"})
            if "groq.com" in url:
                return _MockJsonResp(429, {"error": "quota"})
            return _MockJsonResp(200, {"choices": [{"message": {"content": '{"title": "OpenAI शीर्षक", "body": "OpenAI विवरण"}'}}]})

        with patch.object(settings, "TRANSLATE_PROVIDER", "auto"), \
             patch.object(settings, "TRANSLATE_API_URL", "https://translate.example.test/translate"), \
             patch.object(settings, "TRANSLATE_API_KEY", ""), \
             patch.object(settings, "GROQ_API_KEY", "gsk_tr_hop"), \
             patch.object(settings, "OPENAI_API_KEY", "sk_tr_hop"), \
             patch("httpx.AsyncClient.post", new=_tr_multihop_openai):
            r_mh = self.client.post("/api/translate", json={"source_type": "post", "source_id": pid, "target_language": "hi"})
            self.assertEqual(r_mh.status_code, 200)
            self.assertEqual(r_mh.json()["provider"], "openai")
            self.assertEqual(r_mh.json()["translated_title"], "OpenAI शीर्षक")
            self.assertEqual(
                [c["url"] for c in observed_calls],
                [
                    "https://translate.example.test/translate",
                    "https://api.groq.com/openai/v1/chat/completions",
                    "https://api.openai.com/v1/chat/completions",
                ],
            )

        # Explicit openai translation & explicit llm translation & explicit local translation & ai_enabled=0 in groq/openai/llm modes
        for prov_mode, expected_url, expected_prov in (
            ("openai", "https://api.openai.com/v1/chat/completions", "openai"),
            ("llm", "https://api.groq.com/openai/v1/chat/completions", "groq"),
        ):
            rate_limiter.reset()
            with db_session() as conn:
                conn.execute("DELETE FROM translations WHERE source_id = ?", (pid,))
            observed_calls.clear()

            async def _tr_explicit_llm(self_c, url, headers=None, json=None, **kw):
                observed_calls.append({"url": url})
                return _MockJsonResp(200, {"choices": [{"message": {"content": '{"title": "Explicit शीर्षक", "body": "विवरण"}'}}]})

            with patch.object(settings, "TRANSLATE_PROVIDER", prov_mode), \
                 patch.object(settings, "TRANSLATE_API_URL", "https://translate.example.test/translate"), \
                 patch.object(settings, "GROQ_API_KEY", "gsk_tr_exp"), \
                 patch.object(settings, "OPENAI_API_KEY", "sk_tr_exp"), \
                 patch("httpx.AsyncClient.post", new=_tr_explicit_llm):
                rexp = self.client.post("/api/translate", json={"source_type": "post", "source_id": pid, "target_language": "mr"})
                self.assertEqual(rexp.status_code, 200)
                self.assertEqual(rexp.json()["provider"], expected_prov)
                self.assertEqual([c["url"] for c in observed_calls], [expected_url])

        with db_session() as conn:
            conn.execute("DELETE FROM translations WHERE source_id = ?", (pid,))
        with patch.object(settings, "TRANSLATE_PROVIDER", "local"), \
             patch.object(settings, "TRANSLATE_API_URL", "https://translate.example.test/translate"), \
             patch.object(settings, "GROQ_API_KEY", "gsk_x"), \
             patch.object(settings, "OPENAI_API_KEY", "sk_x"), \
             patch("httpx.AsyncClient.post", side_effect=AssertionError("local translation must make 0 HTTP calls")):
            rloc = self.client.post("/api/translate", json={"source_type": "post", "source_id": pid, "target_language": "hi"})
            self.assertEqual(rloc.status_code, 200)
            self.assertEqual(rloc.json()["provider"], "local_fallback")

        # 7. Admin ai_enabled toggle invalidates ai_summaries cache and blocks groq/openai/llm translation modes
        self.client.post("/api/auth/login", json={"identifier": settings.ADMIN_EMAIL, "password": settings.ADMIN_PASSWORD})
        with patch.object(settings, "AI_PROVIDER", "groq"), \
             patch.object(settings, "GROQ_API_KEY", "gsk_cache_toggle"), \
             patch("httpx.AsyncClient.post", new=_llm_ok_capture):
            s_on = self.client.post(f"/api/stories/{sid}/ai-summary", json={"language": "en"})
            self.assertEqual(s_on.status_code, 200)
            self.assertEqual(s_on.json()["provider"], "groq")

        self.assertEqual(self.client.put("/api/admin/settings", json={"settings": {"ai_enabled": "0"}}).status_code, 200)
        try:
            with patch.object(settings, "GROQ_API_KEY", "gsk_cache_toggle"), \
                 patch.object(settings, "OPENAI_API_KEY", "sk_cache_toggle"), \
                 patch.object(settings, "TRANSLATE_API_URL", "https://translate.example.test/translate"), \
                 patch("httpx.AsyncClient.post", side_effect=AssertionError("No external HTTP allowed while ai_enabled=0")):
                s_toggled_off = self.client.post(f"/api/stories/{sid}/ai-summary", json={"language": "en"})
                self.assertEqual(s_toggled_off.status_code, 200)
                self.assertFalse(s_toggled_off.json()["cached"])
                self.assertEqual(s_toggled_off.json()["provider"], "extractive_local")

                for t_mode in ("groq", "openai", "llm"):
                    with db_session() as conn:
                        conn.execute("DELETE FROM translations WHERE source_id = ?", (pid,))
                    with patch.object(settings, "TRANSLATE_PROVIDER", t_mode):
                        tr_off_mode = self.client.post("/api/translate", json={"source_type": "post", "source_id": pid, "target_language": "hi"})
                        self.assertEqual(tr_off_mode.status_code, 200)
                        self.assertEqual(tr_off_mode.json()["provider"], "local_fallback")
        finally:
            self.assertEqual(self.client.put("/api/admin/settings", json={"settings": {"ai_enabled": "1"}}).status_code, 200)

        # 8. Authenticated per-user rate limits (story AI ask: 12/60s, translate cache-miss: anon 8/60s & auth 20/60s)
        rate_limiter.reset()
        try:
            self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})
            auth_ask_codes = [
                self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": f"Auth limit {i}?"}).status_code
                for i in range(13)
            ]
            self.assertEqual(auth_ask_codes[:12], [200] * 12)
            self.assertEqual(auth_ask_codes[12], 429)

            # Anonymous translation cache-miss limit (8/60s) blocks 9th miss, while cache hits still return 200
            rate_limiter.reset()
            self.client.post("/api/auth/logout")
            with db_session() as conn:
                conn.execute("DELETE FROM translations WHERE source_id = ?", (pid,))
            warm_hi = self.client.post("/api/translate", json={"source_type": "post", "source_id": pid, "target_language": "hi"})
            self.assertEqual(warm_hi.status_code, 200)
            for idx in range(8):
                with db_session() as conn:
                    conn.execute("DELETE FROM translations WHERE source_id = ? AND target_language = 'mr'", (pid,))
                if idx < 7:
                    self.assertEqual(
                        self.client.post("/api/translate", json={"source_type": "post", "source_id": pid, "target_language": "mr"}).status_code,
                        200,
                    )
                else:
                    # 1 warm hi miss + 7 mr misses = 8 total anon misses; 8th mr miss (9th overall miss) -> 429
                    blocked_anon = self.client.post("/api/translate", json={"source_type": "post", "source_id": pid, "target_language": "mr"})
                    self.assertEqual(blocked_anon.status_code, 429)
                    self.assertIn("retry-after", blocked_anon.headers)
            cached_hit = self.client.post("/api/translate", json={"source_type": "post", "source_id": pid, "target_language": "hi"})
            self.assertEqual(cached_hit.status_code, 200)
            self.assertTrue(cached_hit.json()["cached"])

            # Authenticated translation cache-miss limit (20/60s per user across IPs)
            rate_limiter.reset()
            self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})
            with patch.dict(os.environ, {"RAILWAY_ENVIRONMENT": "production", "PRISM_BASE_URL": "https://prism.example"}):
                for i in range(21):
                    with db_session() as conn:
                        conn.execute("DELETE FROM translations WHERE source_id = ?", (pid,))
                    rt_auth = self.client.post(
                        "/api/translate",
                        headers={"x-real-ip": f"203.0.113.{10 + i}"},
                        json={"source_type": "post", "source_id": pid, "target_language": "hi"},
                    )
                    if i < 20:
                        self.assertEqual(rt_auth.status_code, 200)
                    else:
                        self.assertEqual(rt_auth.status_code, 429)
                        self.assertIn("retry-after", rt_auth.headers)
        finally:
            rate_limiter.reset()

    def test_21_stage1_gpt_oss_120b_hardening_and_isolation(self):
        rate_limiter.reset()

        class _JsonResp:
            def __init__(self, status_code: int, payload: Any):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                return self._payload

        self.client.post("/api/auth/login", json={"identifier": "ananya_palghar", "password": "NewPassword123"})
        st_res = self.client.post(
            "/api/stories",
            json={
                "title": "GPT-OSS 120B Hardening Story",
                "summary": "Highway resurfacing in Palghar",
                "category_id": "cat-traffic",
                "location_id": "loc-palghar",
            },
        )
        self.assertEqual(st_res.status_code, 201)
        sid = st_res.json()["story_id"]
        self.client.post(
            f"/api/stories/{sid}/updates",
            json={"update_type": "traffic", "headline": "Northbound lane reopened", "body": "Traffic moving smoothly."},
        )
        post_res = self.client.post(
            "/api/posts",
            data={
                "caption": "Highway lane reopened in Palghar",
                "description": "Expect normal commute times this afternoon.",
                "category_id": "cat-traffic",
                "location_id": "loc-palghar",
                "language": "en",
            },
        )
        self.assertEqual(post_res.status_code, 201)
        pid = post_res.json()["post"]["id"]

        captured: list[dict[str, Any]] = []

        async def _capture_gpt_oss_and_others(self_c, url, headers=None, json=None, **kw):
            captured.append({"url": url, "headers": headers or {}, "json": dict(json or {})})
            if "groq.com" in url and str((json or {}).get("model", "")).startswith("openai/gpt-oss"):
                msgs = (json or {}).get("messages") or []
                sys_msg = msgs[0]["content"] if msgs else ""
                if "Translate" in sys_msg:
                    return _JsonResp(
                        200,
                        {
                            "choices": [
                                {
                                    "message": {
                                        "content": '```json\n{"title": "पालघर महामार्ग सुरू", "body": "वाहतूक सामान्य आहे."}\n```'
                                    }
                                }
                            ]
                        },
                    )
                return _JsonResp(200, {"choices": [{"message": {"content": "Clean GPT-OSS 120B response"}}]})
            return _JsonResp(200, {"choices": [{"message": {"content": "Standard model response"}}]})

        # 1, 4, 5, 6, 7: Groq GPT-OSS 120B payload, reasoning options, 1200 token cap, Summary, Ask Story & Translation JSON
        with patch.object(settings, "AI_PROVIDER", "groq"), \
             patch.object(settings, "AI_MODEL", "openai/gpt-oss-120b"), \
             patch.object(settings, "GROQ_API_KEY", "gsk_gpt_oss_test"), \
             patch.object(settings, "TRANSLATE_PROVIDER", "groq"), \
             patch("httpx.AsyncClient.post", new=_capture_gpt_oss_and_others):
            # Story summary parsing + cache reuse
            r_sum = self.client.post(f"/api/stories/{sid}/ai-summary", json={"language": "en"})
            self.assertEqual(r_sum.status_code, 200)
            self.assertEqual(r_sum.json()["provider"], "groq")
            self.assertEqual(r_sum.json()["summary"], "Clean GPT-OSS 120B response")
            self.assertFalse(r_sum.json()["cached"])
            self.assertTrue(r_sum.json()["source_links"])

            # Ask Story parsing
            r_ask = self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": "Did traffic reopen?"})
            self.assertEqual(r_ask.status_code, 200)
            self.assertEqual(r_ask.json()["provider"], "groq")
            self.assertEqual(r_ask.json()["answer"], "Clean GPT-OSS 120B response")
            self.assertTrue(r_ask.json()["citations"])

            # Translation JSON parsing
            r_tr = self.client.post("/api/translate", json={"source_type": "post", "source_id": pid, "target_language": "mr"})
            self.assertEqual(r_tr.status_code, 200)
            self.assertEqual(r_tr.json()["provider"], "groq")
            self.assertEqual(r_tr.json()["translated_title"], "पालघर महामार्ग सुरू")
            self.assertEqual(r_tr.json()["translated_body"], "वाहतूक सामान्य आहे.")

        self.assertEqual(len(captured), 3)
        for req_call in captured:
            body = req_call["json"]
            self.assertEqual(body["model"], "openai/gpt-oss-120b")
            self.assertEqual(body["max_completion_tokens"], 1200)
            self.assertEqual(body["reasoning_effort"], "low")
            self.assertIs(body["include_reasoning"], False)
            self.assertNotIn("reasoning_format", body)
            self.assertNotIn("max_tokens", body)

        # 2 & 4: Standard Groq model isolation (400 completion tokens, zero GPT-OSS params)
        captured.clear()
        with patch.object(settings, "AI_PROVIDER", "groq"), \
             patch.object(settings, "AI_MODEL", "llama-3.3-70b-versatile"), \
             patch.object(settings, "GROQ_API_KEY", "gsk_std_test"), \
             patch("httpx.AsyncClient.post", new=_capture_gpt_oss_and_others):
            r_std = self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": "Standard model test?"})
            self.assertEqual(r_std.status_code, 200)
            self.assertEqual(r_std.json()["provider"], "groq")
        self.assertEqual(len(captured), 1)
        std_body = captured[0]["json"]
        self.assertEqual(std_body["model"], "llama-3.3-70b-versatile")
        self.assertEqual(std_body["max_completion_tokens"], 400)
        for forbidden in ("reasoning_effort", "include_reasoning", "reasoning_format", "max_tokens"):
            self.assertNotIn(forbidden, std_body)

        # 3 & 4: OpenAI isolation (400 completion tokens, zero GPT-OSS params even if model string resembled gpt-oss)
        captured.clear()
        with patch.object(settings, "AI_PROVIDER", "openai"), \
             patch.object(settings, "OPENAI_MODEL", "gpt-4o-mini"), \
             patch.object(settings, "OPENAI_API_KEY", "sk_iso_test"), \
             patch("httpx.AsyncClient.post", new=_capture_gpt_oss_and_others):
            r_oa = self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": "OpenAI isolation check?"})
            self.assertEqual(r_oa.status_code, 200)
            self.assertEqual(r_oa.json()["provider"], "openai")
        self.assertEqual(len(captured), 1)
        oa_body = captured[0]["json"]
        self.assertEqual(oa_body["model"], "gpt-4o-mini")
        self.assertEqual(oa_body["max_completion_tokens"], 400)
        for forbidden in ("reasoning_effort", "include_reasoning", "reasoning_format", "max_tokens"):
            self.assertNotIn(forbidden, oa_body)

        # 8: Empty content and HTTP 400 fallback behaviour under GPT-OSS 120B (explicit groq -> local; auto -> OpenAI)
        for fail_resp in (
            _JsonResp(200, {"choices": [{"message": {"content": "   "}}]}),
            _JsonResp(400, {"error": {"message": "unsupported parameter"}}),
        ):
            rate_limiter.reset()
            captured.clear()

            async def _gpt_oss_fail_only(self_c, url, headers=None, json=None, **kw):
                captured.append({"url": url, "json": dict(json or {})})
                if "groq.com" in url:
                    return fail_resp
                return _JsonResp(200, {"choices": [{"message": {"content": "OpenAI fallback succeeded"}}]})

            with patch.object(settings, "AI_PROVIDER", "groq"), \
                 patch.object(settings, "AI_MODEL", "openai/gpt-oss-120b"), \
                 patch.object(settings, "GROQ_API_KEY", "gsk_fail_test"), \
                 patch.object(settings, "OPENAI_API_KEY", "sk_unused_explicit"), \
                 patch("httpx.AsyncClient.post", new=_gpt_oss_fail_only):
                rf_exp = self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": "Explicit fail test?"})
                self.assertEqual(rf_exp.status_code, 200)
                self.assertEqual(rf_exp.json()["provider"], "extractive_local")
                self.assertEqual(len(captured), 1)

            captured.clear()
            with patch.object(settings, "AI_PROVIDER", "auto"), \
                 patch.object(settings, "AI_MODEL", "openai/gpt-oss-120b"), \
                 patch.object(settings, "OPENAI_MODEL", "gpt-4o-mini"), \
                 patch.object(settings, "GROQ_API_KEY", "gsk_fail_auto"), \
                 patch.object(settings, "OPENAI_API_KEY", "sk_fallback_auto"), \
                 patch("httpx.AsyncClient.post", new=_gpt_oss_fail_only):
                rf_auto = self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": "Auto fallback test?"})
                self.assertEqual(rf_auto.status_code, 200)
                self.assertEqual(rf_auto.json()["provider"], "openai")
                self.assertEqual(rf_auto.json()["answer"], "OpenAI fallback succeeded")
                self.assertEqual([c["url"] for c in captured], [
                    "https://api.groq.com/openai/v1/chat/completions",
                    "https://api.openai.com/v1/chat/completions",
                ])
                self.assertEqual(captured[0]["json"]["max_completion_tokens"], 1200)
                self.assertIs(captured[0]["json"]["include_reasoning"], False)
                self.assertEqual(captured[1]["json"]["max_completion_tokens"], 400)
                self.assertNotIn("include_reasoning", captured[1]["json"])
                self.assertNotIn("reasoning_effort", captured[1]["json"])

        # 9: Admin AI kill switch blocks GPT-OSS 120B external calls cleanly
        rate_limiter.reset()
        self.client.post("/api/auth/login", json={"identifier": settings.ADMIN_EMAIL, "password": settings.ADMIN_PASSWORD})
        self.assertEqual(self.client.put("/api/admin/settings", json={"settings": {"ai_enabled": "0"}}).status_code, 200)
        try:
            with patch.object(settings, "AI_PROVIDER", "auto"), \
                 patch.object(settings, "AI_MODEL", "openai/gpt-oss-120b"), \
                 patch.object(settings, "GROQ_API_KEY", "gsk_ks_gpt_oss"), \
                 patch.object(settings, "OPENAI_API_KEY", "sk_ks"), \
                 patch("httpx.AsyncClient.post", side_effect=AssertionError("Kill switch must block external HTTP")):
                ks_sum = self.client.post(f"/api/stories/{sid}/ai-summary", json={"language": "en"})
                self.assertEqual(ks_sum.status_code, 200)
                self.assertFalse(ks_sum.json()["cached"])
                self.assertEqual(ks_sum.json()["provider"], "extractive_local")

                ks_ask = self.client.post(f"/api/stories/{sid}/ai-ask", json={"question": "Kill switch check?"})
                self.assertEqual(ks_ask.status_code, 200)
                self.assertEqual(ks_ask.json()["provider"], "extractive_local")
        finally:
            self.assertEqual(self.client.put("/api/admin/settings", json={"settings": {"ai_enabled": "1"}}).status_code, 200)

    def test_22_apps_script_email_integration_and_security(self):
        import hashlib
        import hmac
        import json as _json
        import logging as _logging

        from app.utils import build_apps_script_email_payload, send_email_async

        script_url = "https://script.google.com/macros/s/AKfycbTestRelayDeployment123/exec"
        shared_secret = "prism-test-shared-secret-value-9876543210"
        echo_url = "https://script.googleusercontent.com/macros/echo?user_content_key=abc123"

        # 1. Explicit EMAIL_PROVIDER=apps_script isolation & configuration check
        with patch.object(settings, "EMAIL_PROVIDER", "apps_script"), \
             patch.object(settings, "APPS_SCRIPT_EMAIL_URL", ""), \
             patch.object(settings, "APPS_SCRIPT_EMAIL_SECRET", ""), \
             patch.object(settings, "SMTP_HOST", "smtp.ignored.local"):
            self.assertFalse(settings.is_email_configured())

        with patch.object(settings, "EMAIL_PROVIDER", "apps_script"), \
             patch.object(settings, "APPS_SCRIPT_EMAIL_URL", script_url), \
             patch.object(settings, "APPS_SCRIPT_EMAIL_SECRET", shared_secret):
            self.assertTrue(settings.is_email_configured())

        # 2. Signed payload verification, replay nonces, and redirect-safe MockTransport
        captured_requests = []
        seen_nonces = set()

        def _make_apps_script_transport(mode="success"):
            def _handler(request: httpx.Request) -> httpx.Response:
                body_bytes = request.content or b""
                captured_requests.append(
                    {
                        "method": request.method,
                        "url": str(request.url),
                        "headers": dict(request.headers),
                        "body": body_bytes.decode("utf-8", errors="replace"),
                    }
                )
                if request.method == "POST" and str(request.url) == script_url:
                    payload = _json.loads(body_bytes.decode("utf-8"))
                    if mode == "redirect_evil":
                        return httpx.Response(302, headers={"Location": "https://evil.example.com/steal"})
                    if mode == "redirect_login":
                        return httpx.Response(302, headers={"Location": "https://accounts.google.com/ServiceLogin"})
                    if mode == "http_500":
                        return httpx.Response(500, text="<html>Internal Server Error</html>")
                    if mode == "non_json":
                        return httpx.Response(200, text="<html>not json</html>")
                    if mode == "timeout":
                        raise httpx.ReadTimeout("Simulated Apps Script timeout", request=request)
                    seen_nonces.add(payload["nonce"])
                    redirect_target = f"{echo_url}&n={payload['nonce']}"
                    return httpx.Response(302, headers={"Location": redirect_target})

                if request.method == "GET" and str(request.url).startswith(echo_url):
                    req_nonce = str(request.url).split("&n=")[-1]
                    if mode == "unauthorized":
                        return httpx.Response(200, json={"status": "error", "code": "unauthorized"})
                    if mode == "replay_detected":
                        return httpx.Response(200, json={"status": "error", "code": "replay_detected"})
                    if mode == "replay_store_error":
                        return httpx.Response(200, json={"status": "error", "code": "replay_store_error"})
                    if mode == "replay_store_full":
                        return httpx.Response(200, json={"status": "error", "code": "replay_store_full"})
                    if mode == "quota_exceeded":
                        return httpx.Response(200, json={"status": "error", "code": "quota_exceeded"})
                    if mode == "bad_nonce_echo":
                        return httpx.Response(200, json={"status": "success", "nonce": "tampered-nonce-value"})
                    return httpx.Response(200, json={"status": "success", "nonce": req_nonce, "remaining_quota": 99})

                return httpx.Response(404, text="unexpected")

            return httpx.MockTransport(_handler)

        active_transport = [None]

        class _MockRedirectClient(httpx.AsyncClient):
            def __init__(self, *args, **kwargs):
                kwargs["transport"] = active_transport[0]()
                super().__init__(*args, **kwargs)

        # Capture email logs to guarantee zero secret/token leakage
        log_records = []

        class _ListHandler(_logging.Handler):
            def emit(self, record):
                log_records.append(self.format(record))

        email_log = _logging.getLogger("prism_post.email")
        auth_log = _logging.getLogger("prism_post.auth")
        list_handler = _ListHandler()
        email_log.addHandler(list_handler)
        auth_log.addHandler(list_handler)

        self.client.post("/api/auth/logout")
        orig_env = {k: os.environ.get(k) for k in ("PRISM_ENV", "PRISM_ALLOW_DEV_TOKENS", "PRISM_BASE_URL")}
        try:
            os.environ["PRISM_ENV"] = "production"
            os.environ["PRISM_ALLOW_DEV_TOKENS"] = "1"  # Ignored in production
            os.environ["PRISM_BASE_URL"] = "https://prism-post-web-production.up.railway.app"

            with patch.object(settings, "EMAIL_PROVIDER", "apps_script"), \
                 patch.object(settings, "APPS_SCRIPT_EMAIL_URL", script_url), \
                 patch.object(settings, "APPS_SCRIPT_EMAIL_SECRET", shared_secret):

                # A. End-to-end registration, resend verification, and forgot-password over 302 redirect
                active_transport[0] = lambda: _make_apps_script_transport("success")
                with patch("app.utils.httpx.AsyncClient", _MockRedirectClient):
                    reg = self.client.post(
                        "/api/auth/register",
                        json={
                            "username": "apps_script_user",
                            "display_name": "Apps Script Reporter",
                            "email": "apps_script_user@example.com",
                            "password": "Password123",
                            "location_id": "loc-palghar",
                        },
                    )
                    self.assertEqual(reg.status_code, 201)
                    reg_data = reg.json()
                    self.assertTrue(reg_data["verification_sent"])
                    self.assertNotIn("dev_verification_token", reg_data)
                    self.assertNotIn("dev_verification_url", reg_data)

                    # Extract and verify link sent in email body (mirrors real inbox link)
                    post_reg = [c for c in captured_requests if c["method"] == "POST"][0]
                    post_reg_json = _json.loads(post_reg["body"])
                    self.assertNotIn(shared_secret, post_reg["body"])
                    self.assertEqual(post_reg_json["email_type"], "verify_email")
                    self.assertEqual(post_reg_json["to"], "apps_script_user@example.com")
                    self.assertIn("?verify_token=", post_reg_json["body"])
                    verify_token = post_reg_json["body"].split("?verify_token=")[1].strip().splitlines()[0]

                    # Verify cryptographic HMAC signature & timestamp/nonce structure
                    sub_hash = hashlib.sha256(post_reg_json["subject"].encode("utf-8")).hexdigest()
                    body_hash = hashlib.sha256(post_reg_json["body"].encode("utf-8")).hexdigest()
                    canonical = (
                        f"{post_reg_json['timestamp']}\n{post_reg_json['nonce']}\n"
                        f"{post_reg_json['email_type']}\n{post_reg_json['to']}\n{sub_hash}\n{body_hash}"
                    )
                    expected_sig = hmac.new(
                        shared_secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256
                    ).hexdigest()
                    self.assertEqual(post_reg_json["signature"], expected_sig)

                    # Redirect GET must NOT re-send the POST payload/signature
                    get_reg = [c for c in captured_requests if c["method"] == "GET"][0]
                    self.assertTrue(get_reg["url"].startswith(echo_url))
                    self.assertEqual(get_reg["body"], "")

                    # Verify email using link token + confirm single-use
                    ver_ok = self.client.post("/api/auth/verify-email", json={"token": verify_token})
                    self.assertEqual(ver_ok.status_code, 200)
                    self.assertEqual(self.client.post("/api/auth/verify-email", json={"token": verify_token}).status_code, 400)

                    # Resend verification on another unverified user
                    self.client.post("/api/auth/logout")
                    reg2 = self.client.post(
                        "/api/auth/register",
                        json={
                            "username": "apps_resend_user",
                            "display_name": "Resend User",
                            "email": "apps_resend@example.com",
                            "password": "Password123",
                            "location_id": "loc-mumbai",
                        },
                    )
                    self.assertEqual(reg2.status_code, 201)
                    resend_ok = self.client.post("/api/auth/resend-verification")
                    self.assertEqual(resend_ok.status_code, 200)
                    self.assertTrue(resend_ok.json()["sent"])
                    self.assertNotIn("dev_verification_token", resend_ok.json())

                    # Unknown email forgot-password preserves anti-enumeration and makes ZERO relay calls
                    before_unknown_count = len(captured_requests)
                    fp_unknown = self.client.post("/api/auth/forgot-password", json={"email": "nobody_exists@example.com"})
                    self.assertEqual(fp_unknown.status_code, 200)
                    self.assertEqual(len(captured_requests), before_unknown_count)

                    # Registered user forgot-password sends email with ?reset_token= link
                    fp_ok = self.client.post("/api/auth/forgot-password", json={"email": "apps_script_user@example.com"})
                    self.assertEqual(fp_ok.status_code, 200)
                    self.assertTrue(fp_ok.json()["sent"])
                    self.assertNotIn("dev_reset_token", fp_ok.json())

                    last_post = [c for c in captured_requests if c["method"] == "POST"][-1]
                    last_json = _json.loads(last_post["body"])
                    self.assertEqual(last_json["email_type"], "password_reset")
                    reset_token = last_json["body"].split("?reset_token=")[1].strip().splitlines()[0]

                    # Reset password link works + invalidates single-use token + login succeeds
                    rp_ok = self.client.post("/api/auth/reset-password", json={"token": reset_token, "password": "UpdatedPass123"})
                    self.assertEqual(rp_ok.status_code, 200)
                    self.assertEqual(
                        self.client.post("/api/auth/reset-password", json={"token": reset_token, "password": "UpdatedPass456"}).status_code,
                        400,
                    )
                    login_ok = self.client.post(
                        "/api/auth/login",
                        json={"identifier": "apps_script_user@example.com", "password": "UpdatedPass123"},
                    )
                    self.assertEqual(login_ok.status_code, 200)

                    # All requests used distinct nonces (replay protection)
                    all_post_nonces = [_json.loads(c["body"])["nonce"] for c in captured_requests if c["method"] == "POST"]
                    self.assertEqual(len(all_post_nonces), len(set(all_post_nonces)))

                # B. Failure modes: unauthorized secret, replay, quota exhausted, timeout, 500, non-JSON, bad nonce, unsafe redirects
                for fail_mode in (
                    "unauthorized",
                    "replay_detected",
                    "replay_store_error",
                    "replay_store_full",
                    "quota_exceeded",
                    "timeout",
                    "http_500",
                    "non_json",
                    "bad_nonce_echo",
                    "redirect_evil",
                    "redirect_login",
                ):
                    rate_limiter.reset()
                    captured_requests.clear()
                    active_transport[0] = lambda m=fail_mode: _make_apps_script_transport(m)
                    with patch("app.utils.httpx.AsyncClient", _MockRedirectClient):
                        fp_fail = self.client.post(
                            "/api/auth/forgot-password",
                            json={"email": "apps_script_user@example.com"},
                        )
                        self.assertEqual(fp_fail.status_code, 503, f"Expected 503 for mode={fail_mode}")
                        self.assertNotIn("dev_reset_token", fp_fail.json())
                        self.assertNotIn(shared_secret, fp_fail.text)
                        if fail_mode in ("redirect_evil", "redirect_login"):
                            # Untrusted redirect must be blocked BEFORE issuing follow-up GET
                            self.assertFalse(any(c["method"] == "GET" for c in captured_requests))

                # Registration under quota exhaustion still creates account safely without leaking tokens
                rate_limiter.reset()
                active_transport[0] = lambda: _make_apps_script_transport("quota_exceeded")
                with patch("app.utils.httpx.AsyncClient", _MockRedirectClient):
                    reg_q = self.client.post(
                        "/api/auth/register",
                        json={
                            "username": "quota_safe_user",
                            "display_name": "Quota Safe",
                            "email": "quota_safe@example.com",
                            "password": "Password123",
                            "location_id": "loc-palghar",
                        },
                    )
                    self.assertEqual(reg_q.status_code, 201)
                    self.assertFalse(reg_q.json()["verification_sent"])
                    self.assertNotIn("dev_verification_token", reg_q.json())
                    self.assertNotIn(shared_secret, reg_q.text)

                # Invalid recipient / URL validation fails locally with zero HTTP calls
                with patch("app.utils.httpx.AsyncClient", _MockRedirectClient):
                    captured_requests.clear()
                    bad_recip = asyncio.run(send_email_async("a@b.com,c@d.com", "Subj", "Body", email_type="verify_email"))
                    self.assertFalse(bad_recip)
                    self.assertEqual(len(captured_requests), 0)

                with patch.object(settings, "APPS_SCRIPT_EMAIL_URL", "https://untrusted.example.com/exec"), \
                     patch("app.utils.httpx.AsyncClient", _MockRedirectClient):
                    captured_requests.clear()
                    bad_url = asyncio.run(send_email_async("ok@example.com", "Subj", "Body", email_type="verify_email"))
                    self.assertFalse(bad_url)
                    self.assertEqual(len(captured_requests), 0)

                # C. Verify email HTTP calls execute OUTSIDE SQLite write transactions (no DB lock during network I/O)
                from app.database import run_db_async

                async def _check_db_unlocked_during_email(to_email, subject, body, *, email_type="transactional"):
                    def _concurrent_write(conn):
                        conn.execute(
                            "UPDATE users SET updated_at = updated_at WHERE email = ?",
                            ("apps_script_user@example.com",),
                        )
                        return True
                    return await run_db_async(_concurrent_write)

                rate_limiter.reset()
                with patch("app.routes_auth.send_email_async", side_effect=_check_db_unlocked_during_email):
                    fp_nolock = self.client.post(
                        "/api/auth/forgot-password",
                        json={"email": "apps_script_user@example.com"},
                    )
                    self.assertEqual(fp_nolock.status_code, 200)
                    self.assertTrue(fp_nolock.json()["sent"])

            # D. Verify logs never exposed shared secret or raw tokens
            joined_logs = "\n".join(log_records)
            self.assertNotIn(shared_secret, joined_logs)
            self.assertNotIn("?verify_token=", joined_logs)
            self.assertNotIn("?reset_token=", joined_logs)

            # E. Rollback test: EMAIL_PROVIDER=disabled cleanly disables email while login & Google OAuth status remain intact
            with patch.object(settings, "EMAIL_PROVIDER", "disabled"), \
                 patch.object(settings, "APPS_SCRIPT_EMAIL_URL", script_url), \
                 patch.object(settings, "APPS_SCRIPT_EMAIL_SECRET", shared_secret):
                self.assertFalse(settings.is_email_configured())
                fp_dis = self.client.post("/api/auth/forgot-password", json={"email": "apps_script_user@example.com"})
                self.assertEqual(fp_dis.status_code, 503)
                login_dis = self.client.post(
                    "/api/auth/login",
                    json={"identifier": "apps_script_user@example.com", "password": "UpdatedPass123"},
                )
                self.assertEqual(login_dis.status_code, 200)
                self.assertEqual(self.client.get("/api/auth/google").status_code, 501)
        finally:
            email_log.removeHandler(list_handler)
            auth_log.removeHandler(list_handler)
            for k, val in orig_env.items():
                if val is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = val

    def test_23_apps_script_code_gs_replay_protection_and_storage(self):
        import json as _json
        import subprocess
        import time as _time

        from app.utils import build_apps_script_email_payload

        code_gs_path = Path(__file__).resolve().parent.parent / "docs" / "google_apps_script" / "Code.gs"
        code_gs_source = code_gs_path.read_text(encoding="utf-8")
        # Confirm ephemeral CacheService is completely removed
        self.assertNotIn("CacheService", code_gs_source)

        secret = "prism-codegs-secret-9876543210-abcdef"
        now_sec = int(_time.time())

        payload_1 = build_apps_script_email_payload(
            to_email="reporter1@example.com",
            subject="Verify your Prism Post email",
            body="Open link: https://prism-post-web-production.up.railway.app/?verify_token=tok1",
            email_type="verify_email",
            secret=secret,
            timestamp=now_sec,
            nonce="NonceFirstAccept_0001",
        )
        payload_2 = build_apps_script_email_payload(
            to_email="reporter2@example.com",
            subject="Prism Post Password Reset",
            body="Open link: https://prism-post-web-production.up.railway.app/?reset_token=tok2",
            email_type="password_reset",
            secret=secret,
            timestamp=now_sec,
            nonce="NonceSecondAccept_002",
        )
        payload_tampered = dict(payload_1, body="Tampered body!")
        payload_expired_ts = build_apps_script_email_payload(
            to_email="reporter1@example.com",
            subject="Verify your Prism Post email",
            body="Old timestamp body",
            email_type="verify_email",
            secret=secret,
            timestamp=now_sec - 400,
            nonce="NonceExpiredTs_00003",
        )
        payload_overflow = build_apps_script_email_payload(
            to_email="reporter3@example.com",
            subject="Verify your Prism Post email",
            body="Quota limit test body",
            email_type="verify_email",
            secret=secret,
            timestamp=now_sec,
            nonce="NonceStorageLimit_004",
        )

        # Execute the real Code.gs inside Node.js V8 with mocked Apps Script Services
        node_driver = r"""
const fs = require("fs");
const vm = require("vm");
const crypto = require("crypto");
const assert = require("assert");

const cfg = JSON.parse(fs.readFileSync(0, "utf8"));
const codeSource = fs.readFileSync(cfg.codePath, "utf8");

function makeHarness(initialProps = {}, options = {}) {
  const store = Object.assign({}, initialProps);
  const sentEmails = [];
  let lockHeld = false;
  let lockWaitCalls = 0;
  let lockReleaseCalls = 0;
  let quotaRemaining = options.quotaRemaining ?? 100;

  function toSignedBytes(buf) {
    return Array.from(buf, (b) => (b > 127 ? b - 256 : b));
  }

  const sandbox = {
    Math, Number, String, Boolean, Object, Array, JSON, Date, RegExp, Error, isFinite,
    PropertiesService: {
      getScriptProperties() {
        return {
          getProperty(k) {
            if (options.failOnGet && k === "PRISM_USED_NONCES") {
              throw new Error("Simulated PropertiesService read failure");
            }
            return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null;
          },
          setProperty(k, v) {
            if (options.failOnSet && k === "PRISM_USED_NONCES") {
              throw new Error("Simulated PropertiesService write failure");
            }
            store[k] = String(v);
          }
        };
      }
    },
    LockService: {
      getScriptLock() {
        return {
          waitLock(ms) {
            lockWaitCalls += 1;
            if (options.failLock) {
              throw new Error("Could not obtain lock after " + ms + "ms");
            }
            assert.strictEqual(lockHeld, false, "Concurrent critical section overlap detected");
            lockHeld = true;
            if (typeof options.onLockAcquired === "function") {
              options.onLockAcquired(store);
            }
          },
          releaseLock() {
            lockReleaseCalls += 1;
            lockHeld = false;
          }
        };
      }
    },
    ContentService: {
      MimeType: { JSON: "application/json" },
      createTextOutput(txt) {
        return {
          _txt: txt,
          _mime: null,
          setMimeType(m) { this._mime = m; return this; },
          getContent() { return this._txt; }
        };
      }
    },
    Utilities: {
      Charset: { UTF_8: "UTF-8" },
      DigestAlgorithm: { SHA_256: "SHA_256" },
      computeDigest(alg, val) {
        assert.strictEqual(alg, "SHA_256");
        return toSignedBytes(crypto.createHash("sha256").update(String(val), "utf8").digest());
      },
      computeHmacSha256Signature(val, key) {
        return toSignedBytes(crypto.createHmac("sha256", String(key)).update(String(val), "utf8").digest());
      }
    },
    MailApp: {
      getRemainingDailyQuota() { return quotaRemaining; },
      sendEmail(msg) {
        quotaRemaining = Math.max(0, quotaRemaining - 1);
        sentEmails.push(msg);
      }
    }
  };

  vm.createContext(sandbox);
  vm.runInContext(codeSource, sandbox, { filename: "Code.gs" });

  function callPost(payloadObj) {
    const res = sandbox.doPost({ postData: { contents: JSON.stringify(payloadObj) } });
    return JSON.parse(res.getContent());
  }

  return {
    store,
    sentEmails,
    callPost,
    stats: () => ({ lockHeld, lockWaitCalls, lockReleaseCalls, quotaRemaining })
  };
}

// 1. First-time nonce acceptance + HMAC verification
const h1 = makeHarness({ PRISM_EMAIL_SECRET: cfg.secret });
const r1 = h1.callPost(cfg.payload1);
assert.strictEqual(r1.status, "success");
assert.strictEqual(r1.nonce, cfg.payload1.nonce);
assert.strictEqual(h1.sentEmails.length, 1);
const saved1 = JSON.parse(h1.store.PRISM_USED_NONCES);
assert.ok(saved1[cfg.payload1.nonce] >= cfg.nowSec + 360);
assert.strictEqual(h1.stats().lockHeld, false);
assert.strictEqual(h1.stats().lockWaitCalls, 1);
assert.strictEqual(h1.stats().lockReleaseCalls, 1);

// 2. Duplicate nonce rejection (persisted across fresh VM / cold restart via PropertiesService)
const h2 = makeHarness({ PRISM_EMAIL_SECRET: cfg.secret, PRISM_USED_NONCES: h1.store.PRISM_USED_NONCES });
const rDup = h2.callPost(cfg.payload1);
assert.strictEqual(rDup.status, "error");
assert.strictEqual(rDup.code, "replay_detected");
assert.strictEqual(h2.sentEmails.length, 0);
assert.strictEqual(h2.stats().lockHeld, false);
assert.strictEqual(h2.stats().lockReleaseCalls, 1);

// 3. Expired nonce cleanup before checking & inserting new nonce
const seedExpired = {
  "ExpiredNonceOld_0001": cfg.nowSec - 50,
  "ExpiredNonceEdge_002": cfg.nowSec - 1,
  "StillActiveNonce_003": cfg.nowSec + 200
};
const h3 = makeHarness({ PRISM_EMAIL_SECRET: cfg.secret, PRISM_USED_NONCES: JSON.stringify(seedExpired) });
const rClean = h3.callPost(cfg.payload2);
assert.strictEqual(rClean.status, "success");
assert.strictEqual(h3.sentEmails.length, 1);
const savedAfterPrune = JSON.parse(h3.store.PRISM_USED_NONCES);
assert.strictEqual(savedAfterPrune["ExpiredNonceOld_0001"], undefined);
assert.strictEqual(savedAfterPrune["ExpiredNonceEdge_002"], undefined);
assert.strictEqual(savedAfterPrune["StillActiveNonce_003"], cfg.nowSec + 200);
assert.ok(savedAfterPrune[cfg.payload2.nonce] >= cfg.nowSec + 360);

// 4. Concurrent duplicate race inside LockService + lock timeout ("busy")
// Simulate Worker A committing nonce right before Worker B enters critical section after waitLock
const hConcurrent = makeHarness(
  { PRISM_EMAIL_SECRET: cfg.secret },
  {
    onLockAcquired(st) {
      if (!st.PRISM_USED_NONCES) {
        const winner = {};
        winner[cfg.payload1.nonce] = cfg.nowSec + 360;
        st.PRISM_USED_NONCES = JSON.stringify(winner);
      }
    }
  }
);
const rConcDup = hConcurrent.callPost(cfg.payload1);
assert.strictEqual(rConcDup.status, "error");
assert.strictEqual(rConcDup.code, "replay_detected");
assert.strictEqual(hConcurrent.sentEmails.length, 0);

const hLockFail = makeHarness({ PRISM_EMAIL_SECRET: cfg.secret }, { failLock: true });
const rBusy = hLockFail.callPost(cfg.payload1);
assert.strictEqual(rBusy.status, "error");
assert.strictEqual(rBusy.code, "busy");
assert.strictEqual(hLockFail.sentEmails.length, 0);
assert.strictEqual(hLockFail.stats().lockReleaseCalls, 0);

// 5. Persistent storage failures fail closed without sending email (write throw, read throw, corrupted JSON)
const hFailSet = makeHarness({ PRISM_EMAIL_SECRET: cfg.secret }, { failOnSet: true });
const rFailSet = hFailSet.callPost(cfg.payload1);
assert.strictEqual(rFailSet.status, "error");
assert.strictEqual(rFailSet.code, "replay_store_error");
assert.strictEqual(hFailSet.sentEmails.length, 0);
assert.strictEqual(hFailSet.stats().lockHeld, false);

const hFailGet = makeHarness({ PRISM_EMAIL_SECRET: cfg.secret }, { failOnGet: true });
const rFailGet = hFailGet.callPost(cfg.payload1);
assert.strictEqual(rFailGet.status, "error");
assert.strictEqual(rFailGet.code, "replay_store_error");
assert.strictEqual(hFailGet.sentEmails.length, 0);
assert.strictEqual(hFailGet.stats().lockHeld, false);

const hCorrupt = makeHarness({ PRISM_EMAIL_SECRET: cfg.secret, PRISM_USED_NONCES: "{corrupt-json" });
const rCorrupt = hCorrupt.callPost(cfg.payload1);
assert.strictEqual(rCorrupt.status, "error");
assert.strictEqual(rCorrupt.code, "replay_store_error");
assert.strictEqual(hCorrupt.sentEmails.length, 0);

// 6. Storage-size limit handling (fail closed before approaching Apps Script 9 KB cap)
const bigActiveStore = {};
for (let i = 0; i < 235; i++) {
  bigActiveStore["ActiveNonceFill_" + String(i).padStart(4, "0")] = cfg.nowSec + 300;
}
const rawBig = JSON.stringify(bigActiveStore);
assert.ok(rawBig.length > 7950 && rawBig.length <= 8000, "unexpected seed size: " + rawBig.length);
const hFull = makeHarness({ PRISM_EMAIL_SECRET: cfg.secret, PRISM_USED_NONCES: rawBig });
const rFull = hFull.callPost(cfg.payloadOverflow);
assert.strictEqual(rFull.status, "error");
assert.strictEqual(rFull.code, "replay_store_full");
assert.strictEqual(hFull.sentEmails.length, 0);
assert.strictEqual(hFull.store.PRISM_USED_NONCES, rawBig);

// 7. Existing HMAC & timestamp validation reject tampered/expired payloads before lock or MailApp
const hSec = makeHarness({ PRISM_EMAIL_SECRET: cfg.secret });
const rTampered = hSec.callPost(cfg.payloadTampered);
assert.strictEqual(rTampered.status, "error");
assert.strictEqual(rTampered.code, "unauthorized");
assert.strictEqual(hSec.sentEmails.length, 0);
assert.strictEqual(hSec.stats().lockWaitCalls, 0);

const rExpiredTs = hSec.callPost(cfg.payloadExpiredTs);
assert.strictEqual(rExpiredTs.status, "error");
assert.strictEqual(rExpiredTs.code, "expired_timestamp");
assert.strictEqual(hSec.sentEmails.length, 0);
assert.strictEqual(hSec.stats().lockWaitCalls, 0);

console.log("CODE_GS_REPLAY_TESTS_OK");
"""

        driver_input = _json.dumps(
            {
                "codePath": str(code_gs_path),
                "secret": secret,
                "nowSec": now_sec,
                "payload1": payload_1,
                "payload2": payload_2,
                "payloadTampered": payload_tampered,
                "payloadExpiredTs": payload_expired_ts,
                "payloadOverflow": payload_overflow,
            }
        )
        proc = subprocess.run(
            ["node", "-e", node_driver],
            input=driver_input,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"Code.gs harness failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
        self.assertIn("CODE_GS_REPLAY_TESTS_OK", proc.stdout)

    def test_24_stage2_task2_profile_get_no_write_regression(self):
        from app.utils import recompute_reputation

        self.client.post("/api/auth/logout")
        orig_dev = os.environ.get("PRISM_ALLOW_DEV_TOKENS")
        os.environ["PRISM_ALLOW_DEV_TOKENS"] = "1"
        try:
            reg = self.client.post(
                "/api/auth/register",
                json={
                    "username": "readonly_rep_user",
                    "display_name": "Readonly Rep",
                    "email": "readonly_rep@example.com",
                    "password": "Password123",
                    "location_id": "loc-palghar",
                },
            )
            self.assertEqual(reg.status_code, 201)
            uid = reg.json()["user"]["id"]
        finally:
            if orig_dev is None:
                os.environ.pop("PRISM_ALLOW_DEV_TOKENS", None)
            else:
                os.environ["PRISM_ALLOW_DEV_TOKENS"] = orig_dev

        # 1. With no reporter_reputation row present, GET /api/users/{username} must NOT insert one
        with db_session() as conn:
            conn.execute("DELETE FROM reporter_reputation WHERE user_id = ?", (uid,))
            self.assertIsNone(
                conn.execute("SELECT * FROM reporter_reputation WHERE user_id = ?", (uid,)).fetchone()
            )

        with patch("app.routes_users.recompute_reputation", wraps=recompute_reputation) as rep_spy:
            r1 = self.client.get("/api/users/readonly_rep_user")
            self.assertEqual(r1.status_code, 200)
            self.assertIn("reputation", r1.json()["profile"])
            rep_spy.assert_called_once()
            self.assertIs(rep_spy.call_args.kwargs.get("persist"), False)

        with db_session() as conn:
            self.assertIsNone(
                conn.execute("SELECT * FROM reporter_reputation WHERE user_id = ?", (uid,)).fetchone()
            )
            # 2. With a stale sentinel row in reporter_reputation, GET must NOT overwrite or touch it
            sentinel_ts = "2020-01-01T00:00:00Z"
            conn.execute(
                """
                INSERT INTO reporter_reputation (user_id, score, verified_posts_count, accepted_evidence_count, accepted_corrections_count, constructive_comments_count, updated_at)
                VALUES (?, 9999, 0, 0, 0, 0, ?)
                """,
                (uid, sentinel_ts),
            )

        r2 = self.client.get("/api/users/readonly_rep_user")
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["profile"]["reputation"]["score"], 0)

        with db_session() as conn:
            row = conn.execute("SELECT score, updated_at FROM reporter_reputation WHERE user_id = ?", (uid,)).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["score"], 9999)
            self.assertEqual(row["updated_at"], sentinel_ts)

    def test_25_stage2_task4_map_posts_filters_and_leaflet_assets(self):
        # 1. Verify locally vendored Leaflet assets are served cleanly with CSP intact
        for asset in (
            "/static/vendor/leaflet/leaflet.js",
            "/static/vendor/leaflet/leaflet.css",
            "/static/vendor/leaflet/images/marker-icon.png",
        ):
            r = self.client.get(asset)
            self.assertEqual(r.status_code, 200, f"Missing vendored asset {asset}")

        home_resp = self.client.get("/")
        self.assertEqual(home_resp.status_code, 200)
        self.assertIn("script-src 'self'", home_resp.headers.get("content-security-policy", ""))
        self.assertIn("/static/vendor/leaflet/leaflet.js", home_resp.text)
        self.assertIn("/static/vendor/leaflet/leaflet.css", home_resp.text)

        # 2. Seed distinct text, photo, and verified/disputed posts in loc-palghar
        self.client.post("/api/auth/login", json={"identifier": settings.ADMIN_EMAIL, "password": settings.ADMIN_PASSWORD})

        p_text = self.client.post(
            "/api/posts",
            data={
                "caption": "MapFilterTextOnlyPalghar",
                "description": "Text-only update for map filter test",
                "category_id": "cat-traffic",
                "location_id": "loc-palghar",
                "location_label": "Palghar Station",
            },
        )
        self.assertEqual(p_text.status_code, 201)
        pid_text = p_text.json()["post"]["id"]

        p_photo = self.client.post(
            "/api/posts",
            data={
                "caption": "MapFilterPhotoVerifiedPalghar",
                "description": "Photo report verified for map filter test",
                "category_id": "cat-weather",
                "location_id": "loc-palghar",
                "location_label": "Palghar West",
            },
            files={"media": ("map_photo.png", _make_png_bytes(), "image/png")},
        )
        self.assertEqual(p_photo.status_code, 201)
        pid_photo = p_photo.json()["post"]["id"]

        self.assertEqual(
            self.client.post(
                f"/api/admin/posts/{pid_photo}/verify",
                json={"verification_status": "verified", "notes": "Confirmed on map test"},
            ).status_code,
            200,
        )

        # 3. Default GET /api/map/posts without new filters returns both
        base_res = self.client.get("/api/map/posts", params={"location_id": "loc-palghar"})
        self.assertEqual(base_res.status_code, 200)
        base_ids = {p["id"] for p in base_res.json()["posts"]}
        self.assertIn(pid_text, base_ids)
        self.assertIn(pid_photo, base_ids)

        # 4. Individual & combined verification_status and post_type filters
        ver_res = self.client.get("/api/map/posts", params={"location_id": "loc-palghar", "verification_status": "verified"})
        self.assertEqual(ver_res.status_code, 200)
        ver_ids = {p["id"] for p in ver_res.json()["posts"]}
        self.assertIn(pid_photo, ver_ids)
        self.assertNotIn(pid_text, ver_ids)

        txt_res = self.client.get("/api/map/posts", params={"location_id": "loc-palghar", "post_type": "text"})
        self.assertEqual(txt_res.status_code, 200)
        txt_ids = {p["id"] for p in txt_res.json()["posts"]}
        self.assertIn(pid_text, txt_ids)
        self.assertNotIn(pid_photo, txt_ids)

        pho_res = self.client.get("/api/map/posts", params={"location_id": "loc-palghar", "post_type": "photo"})
        self.assertEqual(pho_res.status_code, 200)
        pho_ids = {p["id"] for p in pho_res.json()["posts"]}
        self.assertIn(pid_photo, pho_ids)
        self.assertNotIn(pid_text, pho_ids)

        combo_res = self.client.get(
            "/api/map/posts",
            params={
                "location_id": "loc-palghar",
                "category_id": "cat-weather",
                "verification_status": "verified",
                "post_type": "photo",
                "hours": "24",
                "q": "MapFilterPhotoVerifiedPalghar",
            },
        )
        self.assertEqual(combo_res.status_code, 200)
        self.assertEqual([p["id"] for p in combo_res.json()["posts"]], [pid_photo])

        empty_combo = self.client.get(
            "/api/map/posts",
            params={"location_id": "loc-palghar", "verification_status": "verified", "post_type": "text", "q": "MapFilter"},
        )
        self.assertEqual(empty_combo.status_code, 200)
        self.assertEqual(empty_combo.json()["posts"], [])

        # 5. Invalid filters return HTTP 400
        self.assertEqual(self.client.get("/api/map/posts", params={"verification_status": "bogus"}).status_code, 400)
        self.assertEqual(self.client.get("/api/map/posts", params={"post_type": "audio"}).status_code, 400)
        self.assertEqual(self.client.get("/api/map/posts", params={"hours": "12"}).status_code, 400)
        self.assertEqual(
            self.client.get("/api/map/posts", params={"post_type": "video", "media_type": "text"}).status_code,
            400,
        )

        # 6. Verify frontend SVG fallback (missing Leaflet & OSM tileerror fallback) using Node harness
        import json as _json
        import subprocess

        eco_js_path = Path(__file__).resolve().parent.parent / "static" / "js" / "pages_ecosystem.js"
        fallback_driver = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const code = fs.readFileSync(process.argv[1], "utf8")
  .replace(/import\s*\{[\s\S]*?\}\s*from\s*['"][^'"]+['"];\s*/g, "")
  .replace(/export\s+async\s+function/g, "async function")
  .replace(/export\s+function/g, "function");

function makeElement(id) {
  return {
    id: id || "",
    value: "",
    innerHTML: "",
    onclick: null,
    onchange: null,
    _listeners: {},
    dataset: {},
    addEventListener(ev, fn) { (this._listeners[ev] = this._listeners[ev] || []).push(fn); },
    querySelector(sel) { return makeElement(sel); },
    querySelectorAll() { return []; },
  };
}

function makeFakeContainer() {
  const nodes = {
    "#map-q": makeElement("#map-q"),
    "#map-cat": makeElement("#map-cat"),
    "#map-loc": makeElement("#map-loc"),
    "#map-hours": makeElement("#map-hours"),
    "#map-verif": makeElement("#map-verif"),
    "#map-ptype": makeElement("#map-ptype"),
    "#map-reg-mmr": makeElement("#map-reg-mmr"),
    "#map-reg-global": makeElement("#map-reg-global"),
    "#map-toggle-view": makeElement("#map-toggle-view"),
    "#map-stage-wrap": makeElement("#map-stage-wrap"),
    "#map-preview-card": makeElement("#map-preview-card"),
  };
  return {
    innerHTML: "",
    _nodes: nodes,
    querySelector(sel) { return nodes[sel] || makeElement(sel); },
    querySelectorAll() { return []; },
  };
}

const samplePosts = [
  {
    id: "post-map-fb-1",
    caption: "Fallback Palghar Pin",
    description: "Testing SVG fallback rendering",
    created_at: new Date().toISOString(),
    verification_status: "verified",
    is_breaking: false,
    is_anonymous: false,
    likes_count: 2,
    comments_count: 1,
    author: { username: "reporter1" },
    category: { id: "cat-traffic", name: "Traffic", color: "#2563eb" },
    location: { id: "loc-palghar", label: "Palghar", latitude: 19.6967, longitude: 72.7699 },
  },
];

let tileHandlers = {};
let mapRemovedCount = 0;

function runCase(withLeafletTileError) {
  tileHandlers = {};
  mapRemovedCount = 0;
  const sandbox = {
    console, Math, Number, String, Boolean, Object, Array, JSON, URLSearchParams, navigator: {},
    esc: (v) => String(v ?? ""),
    timeAgo: () => "1m",
    verificationBadgeHtml: (s) => "<span>" + s + "</span>",
    renderPostCard: (p) => "<div>" + p.caption + "</div>",
    bindPostInteractions: () => {},
    openCommentsModal: () => {},
    showToast: () => {},
    apiFetch: async () => ({ posts: samplePosts }),
    window: {},
  };
  if (withLeafletTileError) {
    sandbox.window.L = {
      map() {
        return {
          setView() { return this; },
          remove() { mapRemovedCount += 1; },
        };
      },
      tileLayer() {
        return {
          on(ev, fn) { tileHandlers[ev] = fn; return this; },
          addTo() { return this; },
        };
      },
      divIcon(cfg) { return cfg; },
      marker() {
        return {
          addTo() { return this; },
          bindPopup() { return this; },
          on() { return this; },
        };
      },
    };
  }
  vm.createContext(sandbox);
  vm.runInContext(code, sandbox);
  const container = makeFakeContainer();
  const state = {
    categories: [{ id: "cat-traffic", name: "Traffic" }],
    locations: [{ id: "loc-palghar", name: "Palghar", is_primary_coverage: true, latitude: 19.6967, longitude: 72.7699 }],
  };
  return sandbox.renderPrismMapPage(container, state).then(() => {
    const stage = container._nodes["#map-stage-wrap"];
    if (withLeafletTileError) {
      assert.ok(stage.innerHTML.includes('data-map-engine="leaflet-osm"'));
      assert.strictEqual(typeof tileHandlers.tileerror, "function");
      tileHandlers.tileerror();
      tileHandlers.tileerror();
      assert.strictEqual(mapRemovedCount, 1);
    }
    assert.ok(stage.innerHTML.includes('data-map-engine="svg-fallback"'), "Expected svg-fallback engine");
    assert.ok(stage.innerHTML.includes('id="prism-map-svg"'), "Expected SVG element");
    assert.ok(stage.innerHTML.includes('data-map-post="post-map-fb-1"'), "Expected mapped SVG pin");
  });
}

Promise.all([runCase(false), runCase(true)])
  .then(() => console.log("MAP_SVG_FALLBACK_TESTS_OK"))
  .catch((err) => { console.error(err); process.exit(1); });
"""
        fb_proc = subprocess.run(
            ["node", "-e", fallback_driver, str(eco_js_path)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(fb_proc.returncode, 0, f"Map fallback test failed:\n{fb_proc.stdout}\n{fb_proc.stderr}")
        self.assertIn("MAP_SVG_FALLBACK_TESTS_OK", fb_proc.stdout)

    def test_26_stage2_task1_navigation_ux_contract(self):
        # 1. Verify HTML shell navigation structure (desktop 5 primary + shortcuts, mobile 5 bottom + drawer)
        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        html = res.text

        # Desktop 5 primary links in #side-nav
        side_nav_match = re.search(r'<nav class="side-nav" id="side-nav"[^>]*>(.*?)</nav>', html, re.S)
        self.assertIsNotNone(side_nav_match)
        side_nav_links = re.findall(r'data-nav="([^"]+)"', side_nav_match.group(1))
        self.assertEqual(side_nav_links, ["home", "explore", "map", "communities", "profile"])

        # Desktop Shortcuts preserves secondary routes + unread badge IDs
        self.assertIn('class="sidebar-shortcuts"', html)
        for required_id in [
            'id="side-notif-badge"',
            'id="side-msg-badge"',
            'id="side-admin-link"',
            'id="sidebar-create-btn"',
            'id="mobile-notif-badge"',
            'id="mobile-msg-badge"',
            'id="mobile-admin-link"',
            'id="mobile-create-btn"',
            'id="mobile-menu-btn"',
            'id="mobile-shortcuts-drawer"',
        ]:
            self.assertIn(required_id, html)

        # Duplicated mobile quick strip removed; 5-slot mobile bottom bar matches approved design
        self.assertNotIn("mobile-quick-strip", html)
        mnav_match = re.search(r'<nav class="mobile-bottom-nav" id="mobile-bottom-nav"[^>]*>(.*?)</nav>', html, re.S)
        self.assertIsNotNone(mnav_match)
        mnav_links = re.findall(r'data-nav="([^"]+)"', mnav_match.group(1))
        self.assertEqual(mnav_links, ["home", "explore", "map", "communities"])

        # 2. Verify JS routing, Explore/Pulse consolidation, Communities hub, modal cleanup & notification link_url handling
        root = Path(__file__).resolve().parent.parent
        app_js = (root / "static" / "js" / "app.js").read_text(encoding="utf-8")
        pages_js = (root / "static" / "js" / "pages.js").read_text(encoding="utf-8")
        eco_js = (root / "static" / "js" / "pages_ecosystem.js").read_text(encoding="utf-8")

        self.assertIn("closeModal()", app_js)
        self.assertIn("closeLightbox()", app_js)
        self.assertIn('if (["groups", "civic", "events", "polls"].includes(section)) return "communities";', app_js)
        self.assertIn('if (section === "pulse") return "explore";', app_js)
        self.assertIn("renderCommunitiesPage", app_js)
        self.assertIn('id="home-location-select"', pages_js)
        self.assertNotIn('<div class="hero-banner">', pages_js)
        self.assertIn("data-notif-nav", pages_js)
        self.assertIn("renderCommunitiesPage", eco_js)
        self.assertIn('renderExplorePage(container, state, { initialTab: "pulse" })', eco_js)

    def test_27_stage2_task3_migration_backup_and_hierarchy(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            legacy_db = tmp_path / "legacy_pre005.db"
            backup_dir = tmp_path / "backups"
            migrations_dir = Path(__file__).resolve().parent.parent / "migrations"

            # Build a realistic pre-005 database snapshot with legacy 004 posts CHECK & 002 story_updates CHECK
            conn = get_connection(legacy_db)
            try:
                conn.executescript((migrations_dir / "001_initial_sqlite.sql").read_text(encoding="utf-8"))
                conn.executescript((migrations_dir / "002_upgrade_sqlite.sql").read_text(encoding="utf-8"))
                conn.commit()
                conn.execute("PRAGMA foreign_keys = OFF;")
                conn.executescript(
                    """
                    BEGIN IMMEDIATE;
                    DROP TABLE IF EXISTS posts;
                    CREATE TABLE posts (
                        id TEXT PRIMARY KEY,
                        author_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        caption TEXT NOT NULL,
                        description TEXT NOT NULL DEFAULT '',
                        category_id TEXT NOT NULL REFERENCES categories(id),
                        location_id TEXT NOT NULL REFERENCES locations(id),
                        location_label TEXT NOT NULL DEFAULT '',
                        is_approximate_location INTEGER NOT NULL DEFAULT 0,
                        latitude REAL,
                        longitude REAL,
                        visibility TEXT NOT NULL DEFAULT 'public' CHECK (visibility IN ('public', 'followers', 'removed')),
                        is_anonymous INTEGER NOT NULL DEFAULT 0,
                        verification_status TEXT NOT NULL DEFAULT 'community_submitted' CHECK (verification_status IN ('community_submitted', 'under_review', 'verified', 'disputed', 'corrected')),
                        is_breaking INTEGER NOT NULL DEFAULT 0,
                        is_sensitive INTEGER NOT NULL DEFAULT 0,
                        language TEXT NOT NULL DEFAULT 'en' CHECK (language IN ('en', 'hi', 'mr')),
                        story_id TEXT REFERENCES live_stories(id) ON DELETE SET NULL,
                        likes_count INTEGER NOT NULL DEFAULT 0,
                        comments_count INTEGER NOT NULL DEFAULT 0,
                        shares_count INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                        subcategory TEXT NOT NULL DEFAULT ''
                    );
                    CREATE INDEX IF NOT EXISTS idx_posts_created_at ON posts(created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_posts_location ON posts(location_id, created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_posts_category ON posts(category_id, created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_posts_author ON posts(author_id, created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_posts_verification ON posts(verification_status);
                    CREATE INDEX IF NOT EXISTS idx_posts_subcategory ON posts(subcategory);
                    CREATE INDEX IF NOT EXISTS idx_posts_visibility_created ON posts(visibility, created_at DESC);

                    DROP TABLE IF EXISTS story_updates;
                    CREATE TABLE story_updates (
                        id TEXT PRIMARY KEY,
                        story_id TEXT NOT NULL REFERENCES live_stories(id) ON DELETE CASCADE,
                        post_id TEXT REFERENCES posts(id) ON DELETE SET NULL,
                        contributor_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        update_type TEXT NOT NULL DEFAULT 'report' CHECK (update_type IN ('report', 'photo', 'video', 'traffic', 'observation', 'official')),
                        headline TEXT NOT NULL,
                        body TEXT NOT NULL DEFAULT '',
                        media_url TEXT NOT NULL DEFAULT '',
                        media_type TEXT NOT NULL DEFAULT '',
                        verification_status TEXT NOT NULL DEFAULT 'community_submitted' CHECK (verification_status IN ('community_submitted', 'under_review', 'verified', 'disputed', 'corrected')),
                        is_removed INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
                    );
                    CREATE INDEX IF NOT EXISTS idx_story_updates_story ON story_updates(story_id, created_at ASC);
                    COMMIT;
                    """
                )
                conn.execute("PRAGMA foreign_keys = ON;")

                # Seed pre-005 data (existing admin + 8 flat categories + user + post + media + comment + hashtag + live story + update + appeal)
                conn.execute(
                    "INSERT INTO users (id, username, email, password_hash, email_verified) VALUES ('user-admin-001', ?, ?, 'hash', 1)",
                    (settings.ADMIN_USERNAME, settings.ADMIN_EMAIL),
                )
                conn.execute("INSERT INTO profiles (user_id, display_name) VALUES ('user-admin-001', 'Admin')")
                conn.execute("INSERT INTO user_roles (user_id, role) VALUES ('user-admin-001', 'admin')")
                conn.execute(
                    "INSERT INTO users (id, username, email, password_hash, email_verified) VALUES ('u-leg-1', 'leg_reporter', 'leg@example.com', 'hash', 1)"
                )
                conn.execute("INSERT INTO profiles (user_id, display_name) VALUES ('u-leg-1', 'Legacy User')")
                for cid, name, slug, anon in [
                    ("cat-traffic", "Traffic & Transport", "traffic-transport", 1),
                    ("cat-weather", "Weather & Natural Disasters", "weather-natural-disasters", 0),
                    ("cat-events", "Events & Celebrations", "events-celebrations", 0),
                    ("cat-issues", "Public Issues", "public-issues", 1),
                    ("cat-safety", "Public Safety", "public-safety", 1),
                    ("cat-sports", "Sports", "sports", 0),
                    ("cat-business", "Business & Economy", "business-economy", 0),
                    ("cat-other", "Other News", "other-news", 0),
                ]:
                    conn.execute(
                        "INSERT INTO categories (id, name, slug, allow_anonymous) VALUES (?, ?, ?, ?)",
                        (cid, name, slug, anon),
                    )
                conn.execute("ALTER TABLE categories ADD COLUMN parent_id TEXT REFERENCES categories(id) ON DELETE SET NULL")
                conn.execute("INSERT INTO locations (id, name, slug, area_type, is_primary_coverage) VALUES ('loc-mumbai', 'Mumbai', 'mumbai', 'city', 1)")
                conn.execute(
                    """
                    INSERT INTO live_stories (id, title, summary, category_id, location_id, created_by)
                    VALUES ('st-leg-1', 'Legacy Story', 'Ongoing', 'cat-traffic', 'loc-mumbai', 'u-leg-1')
                    """
                )
                conn.execute(
                    """
                    INSERT INTO posts (id, author_id, caption, category_id, location_id, verification_status, subcategory, story_id)
                    VALUES ('p-leg-1', 'u-leg-1', 'Legacy pothole report', 'cat-issues', 'loc-mumbai', 'verified', 'damaged_roads', 'st-leg-1')
                    """
                )
                conn.execute(
                    """
                    INSERT INTO post_media (id, post_id, media_type, file_path, url, mime_type, file_size)
                    VALUES ('pm-leg-1', 'p-leg-1', 'image', 'uploads/leg.png', '/uploads/leg.png', 'image/png', 1024)
                    """
                )
                conn.execute("INSERT INTO comments (id, post_id, author_id, body) VALUES ('c-leg-1', 'p-leg-1', 'u-leg-1', 'Legacy comment')")
                conn.execute("INSERT INTO hashtags (id, tag) VALUES ('h-leg-1', 'mumbai')")
                conn.execute("INSERT INTO post_hashtags (post_id, hashtag_id) VALUES ('p-leg-1', 'h-leg-1')")
                conn.execute(
                    """
                    INSERT INTO story_updates (id, story_id, post_id, contributor_id, headline, verification_status)
                    VALUES ('su-leg-1', 'st-leg-1', 'p-leg-1', 'u-leg-1', 'Initial legacy update', 'verified')
                    """
                )
                conn.execute(
                    """
                    INSERT INTO moderation_appeals (id, user_id, target_type, target_id, reason)
                    VALUES ('ap-leg-1', 'u-leg-1', 'post', 'p-leg-1', 'Legacy appeal entry')
                    """
                )
                for ver in ("002_upgrade", "003_stage0_search_events", "004_stage0_db_indexes"):
                    conn.execute("INSERT OR IGNORE INTO schema_migrations (version) VALUES (?)", (ver,))
                conn.commit()

                # Pre-migration counts & backup
                tracked_tables = ["users", "posts", "post_media", "comments", "hashtags", "post_hashtags", "live_stories", "story_updates", "moderation_appeals"]
                before_counts = {t: conn.execute(f"SELECT COUNT(*) AS c FROM {t}").fetchone()["c"] for t in tracked_tables}
            finally:
                conn.close()

            backup_info = create_backup(db_path=legacy_db, backups_dir=backup_dir)
            backup_path = backup_dir / backup_info["filename"]
            self.assertTrue(backup_path.exists())
            verif = verify_sqlite_file(backup_path)
            self.assertEqual(verif["integrity"], "ok")
            self.assertEqual(verif["foreign_keys"], "ok")

            # Run 005 migration on existing legacy DB (twice to verify idempotency)
            init_db(legacy_db, seed_demo=False)
            init_db(legacy_db, seed_demo=False)

            up = get_connection(legacy_db)
            try:
                mig_count = up.execute(
                    "SELECT COUNT(*) AS c FROM schema_migrations WHERE version = '005_stage2_categories_governance'"
                ).fetchone()["c"]
                self.assertEqual(mig_count, 1)

                # Row counts & existing data preserved
                after_counts = {t: up.execute(f"SELECT COUNT(*) AS c FROM {t}").fetchone()["c"] for t in tracked_tables}
                self.assertEqual(after_counts, before_counts)
                kept_post = up.execute("SELECT caption, category_id, verification_status, subcategory FROM posts WHERE id = 'p-leg-1'").fetchone()
                self.assertEqual((kept_post["caption"], kept_post["category_id"], kept_post["verification_status"], kept_post["subcategory"]),
                                 ("Legacy pothole report", "cat-issues", "verified", "damaged_roads"))

                # FK & Index integrity
                self.assertEqual(up.execute("PRAGMA foreign_key_check;").fetchall(), [])
                idx_names = {r["name"] for r in up.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()}
                for req_idx in (
                    "idx_posts_created_at", "idx_posts_location", "idx_posts_category",
                    "idx_posts_author", "idx_posts_verification", "idx_posts_subcategory",
                    "idx_posts_visibility_created", "idx_story_updates_story",
                    "idx_categories_parent", "idx_appeals_user_status",
                ):
                    self.assertIn(req_idx, idx_names)

                # 5 pillars + 8 preserved child categories linked accurately
                cats = {r["id"]: dict(r) for r in up.execute("SELECT * FROM categories").fetchall()}
                expected_parents = {
                    "cat-sports": "cat-pillar-news",
                    "cat-business": "cat-pillar-news",
                    "cat-safety": "cat-pillar-incidents",
                    "cat-weather": "cat-pillar-incidents",
                    "cat-events": "cat-pillar-events",
                    "cat-traffic": "cat-pillar-civic-issues",
                    "cat-issues": "cat-pillar-civic-issues",
                    "cat-other": "cat-pillar-general",
                }
                for child_id, expected_parent in expected_parents.items():
                    self.assertEqual(cats[child_id]["parent_id"], expected_parent)
                self.assertEqual(cats["cat-traffic"]["allow_anonymous"], 1)
                self.assertEqual(cats["cat-issues"]["allow_anonymous"], 1)
                self.assertEqual(cats["cat-safety"]["allow_anonymous"], 1)

                # false_misleading constraint works on both posts & story_updates
                up.execute(
                    "INSERT INTO posts (id, author_id, caption, category_id, location_id, verification_status) VALUES ('p-fm', 'u-leg-1', 'False claim', 'cat-other', 'loc-mumbai', 'false_misleading')"
                )
                up.execute(
                    "INSERT INTO story_updates (id, story_id, contributor_id, headline, verification_status) VALUES ('su-fm', 'st-leg-1', 'u-leg-1', 'False claim update', 'false_misleading')"
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    up.execute(
                        "INSERT INTO posts (id, author_id, caption, category_id, location_id, verification_status) VALUES ('p-bad', 'u-leg-1', 'Bad', 'cat-other', 'loc-mumbai', 'bogus_status')"
                    )
                up.rollback()
            finally:
                up.close()

            # Backup restoration test recovers exact pre-005 snapshot
            restore_res = restore_backup(backup_path, target_db_path=legacy_db)
            self.assertEqual(restore_res["integrity"], "ok")
            restored = get_connection(legacy_db)
            try:
                self.assertIsNone(
                    restored.execute("SELECT 1 FROM schema_migrations WHERE version = '005_stage2_categories_governance'").fetchone()
                )
                restored_counts = {t: restored.execute(f"SELECT COUNT(*) AS c FROM {t}").fetchone()["c"] for t in tracked_tables}
                self.assertEqual(restored_counts, before_counts)
            finally:
                restored.close()

            # Fresh DB installation reaches equivalent schema
            fresh_db = tmp_path / "fresh_005.db"
            init_db(fresh_db, seed_demo=True)
            fc = get_connection(fresh_db)
            try:
                self.assertIsNotNone(fc.execute("SELECT 1 FROM schema_migrations WHERE version = '005_stage2_categories_governance'").fetchone())
                self.assertEqual(fc.execute("PRAGMA foreign_key_check;").fetchall(), [])
                posts_ddl = fc.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'posts'").fetchone()["sql"]
                story_ddl = fc.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'story_updates'").fetchone()["sql"]
                self.assertIn("false_misleading", posts_ddl)
                self.assertIn("false_misleading", story_ddl)
            finally:
                fc.close()

    def test_28_stage2_task3_governance_verification_appeals_and_roles(self):
        # 1. Category hierarchy & recursive filtering across posts, map, search/all, and stories
        cats_res = self.client.get("/api/categories")
        self.assertEqual(cats_res.status_code, 200)
        cats_by_id = {c["id"]: c for c in cats_res.json()["categories"]}
        for pillar_id in ("cat-pillar-news", "cat-pillar-incidents", "cat-pillar-events", "cat-pillar-civic-issues", "cat-pillar-general"):
            self.assertIn(pillar_id, cats_by_id)
            self.assertIsNone(cats_by_id[pillar_id]["parent_id"])
        self.assertEqual(cats_by_id["cat-traffic"]["parent_id"], "cat-pillar-civic-issues")
        self.assertEqual(cats_by_id["cat-issues"]["parent_id"], "cat-pillar-civic-issues")

        # Register reporter & peer user
        self.client.post("/api/auth/logout")
        self.assertEqual(
            self.client.post(
                "/api/auth/register",
                json={"username": "gov_rep", "email": "gov_rep@example.com", "password": "Password!123", "display_name": "Gov Reporter"},
            ).status_code,
            201,
        )
        p_res = self.client.post(
            "/api/posts",
            data={
                "caption": "Gov Pillar Water Supply Main Break",
                "description": "Burst pipe near main intersection",
                "category_id": "cat-issues",
                "subcategory": "water_supply",
                "location_id": "loc-boisar",
            },
        )
        self.assertEqual(p_res.status_code, 201)
        pid = p_res.json()["post"]["id"]
        self.assertEqual(p_res.json()["post"]["subcategory"], "water_supply")

        # PUT update_post updates subcategory cleanly and preserves anonymous validation
        upd = self.client.put(f"/api/posts/{pid}", json={"subcategory": "drainage"})
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(upd.json()["post"]["subcategory"], "drainage")

        # Recursive parent-pillar filter matches child-category posts across endpoints
        pillar_posts = self.client.get("/api/posts?category_id=cat-pillar-civic-issues").json()["posts"]
        self.assertTrue(any(p["id"] == pid for p in pillar_posts))
        pillar_map = self.client.get("/api/map/posts?category_id=cat-pillar-civic-issues").json()["posts"]
        self.assertTrue(any(p["id"] == pid for p in pillar_map))
        pillar_all = self.client.get("/api/search/all?category_id=cat-pillar-civic-issues").json()
        self.assertTrue(any(s["id"] == "story-seed-001" for s in pillar_all["stories"]))
        pillar_stories = self.client.get("/api/stories?category_id=cat-pillar-civic-issues").json()["stories"]
        self.assertTrue(any(s["id"] == "story-seed-001" for s in pillar_stories))

        # Submitted rejected/changes_requested event for appeal testing later
        ev_res = self.client.post(
            "/api/events",
            json={
                "title": "Gov Appealable Cleanup Drive",
                "description": "Local community cleanup drive",
                "category_id": "cat-events",
                "location_id": "loc-boisar",
                "starts_at": "2027-02-01T09:00:00Z",
            },
        )
        self.assertEqual(ev_res.status_code, 201)
        ev_id = ev_res.json()["event_id"]

        # Unflagged post / invalid appeal inputs are rejected properly
        self.assertEqual(self.client.post("/api/appeals", json={"target_type": "bogus", "target_id": pid, "reason": "Test reason here"}).status_code, 400)
        self.assertEqual(self.client.post("/api/appeals", json={"target_type": "post", "target_id": pid, "reason": "hi"}).status_code, 400)
        self.assertEqual(self.client.post("/api/appeals", json={"target_type": "post", "target_id": "missing-id", "reason": "Valid length reason"}).status_code, 404)
        self.assertEqual(self.client.post("/api/appeals", json={"target_type": "post", "target_id": pid, "reason": "Post is still untouched"}).status_code, 400)
        self.assertEqual(self.client.post("/api/appeals", json={"target_type": "post", "target_id": "post-seed-001", "reason": "Not my post appeal"}).status_code, 403)

        # 2. Moderator vs Admin separation & false_misleading verification
        self.client.post("/api/auth/login", json={"identifier": "palghar_desk", "password": "PrismAdmin!2026"})
        # Moderator cannot manage admin-only categories, backups, roles, or platform settings
        self.assertEqual(self.client.post("/api/admin/categories", json={"name": "Mod Forbidden Cat"}).status_code, 403)
        self.assertEqual(self.client.get("/api/admin/backups").status_code, 403)
        self.assertEqual(self.client.post("/api/admin/backup").status_code, 403)
        self.assertEqual(self.client.put("/api/admin/settings", json={"settings": {"ai_enabled": "0"}}).status_code, 403)

        # Moderator CAN mark post false_misleading (with notes) and reject event
        fm_res = self.client.post(
            f"/api/admin/posts/{pid}/verify",
            json={"verification_status": "false_misleading", "notes": "Contradicts official municipal advisory."},
        )
        self.assertEqual(fm_res.status_code, 200)
        self.assertEqual(fm_res.json()["verification_status"], "false_misleading")
        self.client.post(
            f"/api/admin/events/{ev_id}/moderate",
            json={"moderation_status": "rejected", "moderation_notes": "Insufficient venue proof"},
        )
        self.assertEqual(
            self.client.post("/api/admin/ecosystem/story-update/su-seed-002", json={"verification_status": "false_misleading"}).status_code,
            200,
        )

        # false_misleading appears in Search & Map filters and does NOT reward reputation
        self.assertTrue(any(p["id"] == pid for p in self.client.get("/api/posts?verification_status=false_misleading").json()["posts"]))
        self.assertTrue(any(p["id"] == pid for p in self.client.get("/api/map/posts?verification_status=false_misleading").json()["posts"]))
        prof_gov = self.client.get("/api/users/gov_rep").json()["profile"]
        self.assertEqual(prof_gov["reputation"]["score"], 0)

        # 3. Admin-only category validation (missing parent, self-parenting, circular ancestry, duplicate name/slug)
        self.client.post("/api/auth/login", json={"identifier": settings.ADMIN_EMAIL, "password": settings.ADMIN_PASSWORD})
        self.assertEqual(self.client.post("/api/admin/categories", json={"name": "Missing Parent Cat", "parent_id": "cat-nope"}).status_code, 400)
        self.assertEqual(self.client.post("/api/admin/categories", json={"name": "Traffic & Transport"}).status_code, 409)
        self.assertEqual(self.client.put("/api/admin/categories/cat-issues", json={"parent_id": "cat-issues"}).status_code, 400)
        self.assertEqual(self.client.put("/api/admin/categories/cat-pillar-civic-issues", json={"parent_id": "cat-issues"}).status_code, 400)
        self.assertEqual(self.client.get("/api/admin/backups").status_code, 200)

        # AI suggest still maps cleanly to existing cat-* IDs
        ai_sug = self.client.post("/api/ai/suggest-category", json={"caption": "Huge traffic jam near NH48 highway", "description": "Commuter delay"})
        self.assertEqual(ai_sug.status_code, 200)
        self.assertEqual(ai_sug.json()["suggested_category_id"], "cat-traffic")

        # 4. User Appeals flow: submit -> duplicate blocked -> moderator decides with notes -> notification sent
        self.client.post("/api/auth/login", json={"identifier": "gov_rep", "password": "Password!123"})
        ap_list_before = self.client.get("/api/appeals").json()
        self.assertTrue(any(t["target_id"] == pid for t in ap_list_before["eligible_targets"]))
        self.assertTrue(any(t["target_id"] == ev_id for t in ap_list_before["eligible_targets"]))

        ap_create = self.client.post(
            "/api/appeals",
            json={"target_type": "post", "target_id": pid, "reason": "Attaching updated municipal notice clarifying location."},
        )
        self.assertEqual(ap_create.status_code, 201)
        aid = ap_create.json()["appeal_id"]

        # Duplicate pending appeal blocked with 409
        self.assertEqual(
            self.client.post("/api/appeals", json={"target_type": "post", "target_id": pid, "reason": "Duplicate submission"}).status_code,
            409,
        )
        # Non-moderator cannot decide appeal
        self.assertEqual(
            self.client.post(f"/api/admin/ecosystem/appeal/{aid}", json={"status": "approved", "reviewer_notes": "Unauthorized"}).status_code,
            403,
        )

        # Moderator approves appeal with notes -> user notified
        self.client.post("/api/auth/login", json={"identifier": "palghar_desk", "password": "PrismAdmin!2026"})
        dec = self.client.post(
            f"/api/admin/ecosystem/appeal/{aid}",
            json={"status": "approved", "reviewer_notes": "Appeal accepted; re-evaluating updated evidence."},
        )
        self.assertEqual(dec.status_code, 200)

        self.client.post("/api/auth/login", json={"identifier": "gov_rep", "password": "Password!123"})
        ap_list_after = self.client.get("/api/appeals").json()
        ap_row = next(a for a in ap_list_after["appeals"] if a["id"] == aid)
        self.assertEqual(ap_row["status"], "approved")
        self.assertEqual(ap_row["reviewer_notes"], "Appeal accepted; re-evaluating updated evidence.")
        notifs = self.client.get("/api/notifications").json()["notifications"]
        self.assertTrue(any("Appeal Approved" in n["title"] and "re-evaluating" in n["body"] for n in notifs))

        # 5. Frontend contract checks (verification labels, lazy loading, mod/admin separation, appeals tab)
        root = Path(__file__).resolve().parent.parent
        comp_js = (root / "static" / "js" / "components.js").read_text(encoding="utf-8")
        pages_js = (root / "static" / "js" / "pages.js").read_text(encoding="utf-8")
        self.assertIn("Pending Verification", comp_js)
        self.assertIn("False / Misleading", comp_js)
        self.assertIn("My Appeals &amp; Disputes", pages_js)
        self.assertIn("Moderator Queue", pages_js)
        self.assertIn("Admin Console", pages_js)
        self.assertNotIn('apiFetch("/api/admin/backups"),', pages_js)

    def test_29_stage2_task5_pillar_follow_and_moderator_user_security(self):
        # Fix 1: Parent-category follows propagate to descendant posts in feeds and notifications without duplicates
        # Create a 3rd-level nested child under cat-weather (Incidents -> Weather -> Monsoon Flood Watch)
        self.client.post("/api/auth/login", json={"identifier": settings.ADMIN_EMAIL, "password": settings.ADMIN_PASSWORD})
        nested_res = self.client.post(
            "/api/admin/categories",
            json={"name": "Monsoon Flood Watch", "parent_id": "cat-weather", "description": "Nested monsoon flood updates"},
        )
        self.assertIn(nested_res.status_code, (201, 409))
        nested_cat_id = nested_res.json()["category"]["id"] if nested_res.status_code == 201 else "cat-monsoon-flood-watch"

        # Register 3 distinct users: parent_only, parent_and_child, post_author
        for uname, email in [
            ("pillar_fol_only", "pillar_fol_only@example.com"),
            ("pillar_and_child", "pillar_and_child@example.com"),
            ("pillar_author", "pillar_author@example.com"),
        ]:
            self.client.post(
                "/api/auth/register",
                json={"username": uname, "email": email, "password": "Password!123", "display_name": uname},
            )

        # User 1 follows parent pillar only (cat-pillar-incidents)
        self.client.post("/api/auth/login", json={"identifier": "pillar_fol_only", "password": "Password!123"})
        self.assertEqual(self.client.post("/api/categories/cat-pillar-incidents/follow").status_code, 200)

        # User 2 follows BOTH parent pillar (cat-pillar-incidents) AND nested child
        self.client.post("/api/auth/login", json={"identifier": "pillar_and_child", "password": "Password!123"})
        self.assertEqual(self.client.post("/api/categories/cat-pillar-incidents/follow").status_code, 200)
        self.assertEqual(self.client.post(f"/api/categories/{nested_cat_id}/follow").status_code, 200)

        # Author creates two baseline posts in non-primary locations at nearly the same time:
        # one outside Incidents and one in nested child category (under Incidents -> Weather -> nested)
        self.client.post("/api/auth/login", json={"identifier": "pillar_author", "password": "Password!123"})
        other_post = self.client.post(
            "/api/posts",
            data={
                "caption": "Unfollowed control topic post Pune",
                "description": "Control post for for_you ordering",
                "category_id": "cat-other",
                "location_id": "loc-pune",
            },
        )
        self.assertEqual(other_post.status_code, 201)
        other_pid = other_post.json()["post"]["id"]

        nested_post = self.client.post(
            "/api/posts",
            data={
                "caption": "Monsoon waterlogging alert nested incident",
                "description": "Deep descendant category report",
                "category_id": nested_cat_id,
                "location_id": "loc-pune",
            },
        )
        self.assertEqual(nested_post.status_code, 201)
        nested_pid = nested_post.json()["post"]["id"]

        # Verify parent-only follower gets notification and for_you boost for nested descendant post
        self.client.post("/api/auth/login", json={"identifier": "pillar_fol_only", "password": "Password!123"})
        n_only = self.client.get("/api/notifications").json()["notifications"]
        cat_notifs_only = [n for n in n_only if n.get("post_id") == nested_pid and n.get("type") == "category_update"]
        self.assertEqual(len(cat_notifs_only), 1)

        fy_posts = self.client.get("/api/posts?feed=for_you&location_id=loc-pune&limit=50").json()["posts"]
        ids_order = [p["id"] for p in fy_posts]
        self.assertIn(nested_pid, ids_order)
        self.assertIn(other_pid, ids_order)
        self.assertLess(ids_order.index(nested_pid), ids_order.index(other_pid))

        # Verify user following both parent + child receives EXACTLY ONE notification (no duplicates)
        self.client.post("/api/auth/login", json={"identifier": "pillar_and_child", "password": "Password!123"})
        n_both = self.client.get("/api/notifications").json()["notifications"]
        cat_notifs_both = [n for n in n_both if n.get("post_id") == nested_pid and n.get("type") == "category_update"]
        self.assertEqual(len(cat_notifs_both), 1)

        # Fix 2: Moderators receive 403 on user listing/management endpoints; admins keep full access
        target_uid = self.client.get("/api/users/pillar_author").json()["profile"]["id"]
        self.client.post("/api/auth/login", json={"identifier": "palghar_desk", "password": "PrismAdmin!2026"})
        self.assertEqual(self.client.get("/api/admin/users").status_code, 403)
        self.assertEqual(self.client.post(f"/api/admin/users/{target_uid}/suspend", json={"suspended": True}).status_code, 403)
        self.assertEqual(self.client.post(f"/api/admin/users/{target_uid}/ban", json={"banned": True}).status_code, 403)
        self.assertEqual(self.client.post(f"/api/admin/users/{target_uid}/badge", json={"verified_badge": True}).status_code, 403)
        self.assertEqual(self.client.post(f"/api/admin/users/{target_uid}/badges", json={"badge_code": "trusted_contributor"}).status_code, 403)
        self.assertEqual(self.client.post(f"/api/admin/users/{target_uid}/role", json={"role": "moderator"}).status_code, 403)

        # Ensure other moderator-accessible endpoints do not leak user emails
        mod_overview_txt = self.client.get("/api/admin/overview").text
        mod_posts_txt = self.client.get("/api/admin/posts").text
        self.assertNotIn("pillar_author@example.com", mod_overview_txt)
        self.assertNotIn("pillar_author@example.com", mod_posts_txt)

        # Admin retains full access to /api/admin/users and user management endpoints
        self.client.post("/api/auth/login", json={"identifier": settings.ADMIN_EMAIL, "password": settings.ADMIN_PASSWORD})
        adm_users = self.client.get("/api/admin/users")
        self.assertEqual(adm_users.status_code, 200)
        self.assertTrue(any(u["username"] == "pillar_author" and u["email"] == "pillar_author@example.com" for u in adm_users.json()["users"]))
        self.assertEqual(self.client.post(f"/api/admin/users/{target_uid}/suspend", json={"suspended": True, "reason": "Audit test"}).status_code, 200)
        self.assertEqual(self.client.post(f"/api/admin/users/{target_uid}/suspend", json={"suspended": False, "reason": "Restore"}).status_code, 200)

    def test_30_stage2_task5_frontend_navigation_presets_and_story_modal(self):
        import subprocess

        root = Path(__file__).resolve().parent.parent
        pages_js = root / "static" / "js" / "pages.js"
        eco_js = root / "static" / "js" / "pages_ecosystem.js"
        comp_js = root / "static" / "js" / "components.js"
        app_js = root / "static" / "js" / "app.js"

        # No native prompt() remains anywhere in frontend JS modules
        for jsf in (root / "static" / "js").glob("*.js"):
            txt = jsf.read_text(encoding="utf-8")
            self.assertNotRegex(txt, r"\bprompt\s*\(", f"Native prompt() should not remain in {jsf.name}")

        # app.js routes #polls cleanly under communities navigation
        app_txt = app_js.read_text(encoding="utf-8")
        self.assertIn('"polls"', app_txt)
        self.assertIn('renderCommunitiesPage(container, state, "polls", null)', app_txt)

        js_driver = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const compCode = fs.readFileSync(process.argv[1], "utf8")
  .replace(/import\s*\{[\s\S]*?\}\s*from\s*['"][^'"]+['"];\s*/g, "")
  .replace(/export\s+const\s+/g, "const ")
  .replace(/export\s+async\s+function/g, "async function")
  .replace(/export\s+function/g, "function");

const pagesCode = fs.readFileSync(process.argv[2], "utf8")
  .replace(/import\s*\{[\s\S]*?\}\s*from\s*['"][^'"]+['"];\s*/g, "")
  .replace(/export\s+async\s+function/g, "async function")
  .replace(/export\s+function/g, "function");

const ecoCode = fs.readFileSync(process.argv[3], "utf8")
  .replace(/import\s*\{[\s\S]*?\}\s*from\s*['"][^'"]+['"];\s*/g, "")
  .replace(/export\s+async\s+function/g, "async function")
  .replace(/export\s+function/g, "function");

function makeEl(id) {
  return {
    id: id || "",
    value: "",
    innerHTML: "",
    textContent: "",
    disabled: false,
    isConnected: true,
    offsetParent: {},
    tabIndex: -1,
    _attrs: {},
    classList: {
      _set: new Set(["hidden"]),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      toggle(c, f) { if (f === undefined) { this._set.has(c) ? this._set.delete(c) : this._set.add(c); } else if (f) { this._set.add(c); } else { this._set.delete(c); } },
      contains(c) { return this._set.has(c); },
    },
    dataset: {},
    style: {},
    onclick: null,
    onchange: null,
    onsubmit: null,
    focus() {},
    setAttribute(k, v) { this._attrs[k] = String(v); },
    getAttribute(k) { return this._attrs[k] || null; },
    removeAttribute(k) { delete this._attrs[k]; },
    addEventListener() {},
    insertAdjacentHTML() {},
    querySelector(sel) {
      if (sel === ".modal-box") return modalBox;
      if (!this._children) this._children = {};
      return (this._children[sel] = this._children[sel] || makeEl(sel));
    },
    querySelectorAll() { return []; },
  };
}

const modalRoot = makeEl("modal-root");
const lightboxRoot = makeEl("lightbox-root");
const modalBox = makeEl("modal-box");
let aiAskRequests = [];
const docListeners = {};

const categories = [
  { id: "cat-pillar-news", name: "News", slug: "news", parent_id: null, display_order: 1 },
  { id: "cat-pillar-incidents", name: "Incidents", slug: "incidents", parent_id: null, display_order: 2 },
  { id: "cat-pillar-events", name: "Events", slug: "events", parent_id: null, display_order: 3 },
  { id: "cat-pillar-civic-issues", name: "Civic Issues", slug: "civic-issues", parent_id: null, display_order: 4 },
  { id: "cat-pillar-general", name: "General Updates", slug: "general-updates", parent_id: null, display_order: 5 },
  { id: "cat-sports", name: "Sports", slug: "sports", parent_id: "cat-pillar-news", display_order: 10 },
  { id: "cat-safety", name: "Public Safety", slug: "public-safety", parent_id: "cat-pillar-incidents", display_order: 20 },
  { id: "cat-weather", name: "Weather & Natural Disasters", slug: "weather-natural-disasters", parent_id: "cat-pillar-incidents", display_order: 25 },
  { id: "cat-traffic", name: "Traffic & Transport", slug: "traffic-transport", parent_id: "cat-pillar-civic-issues", display_order: 40 },
  { id: "cat-issues", name: "Public Issues", slug: "public-issues", parent_id: "cat-pillar-civic-issues", display_order: 45 },
];

function HTMLElement() {}
modalBox.focus = () => {};

const sandbox = {
  console, Math, Number, String, Boolean, Object, Array, Set, Map, JSON, Date, URLSearchParams, HTMLElement,
  navigator: {},
  requestAnimationFrame: (fn) => fn(),
  esc: (v) => String(v ?? ""),
  timeAgo: () => "1m",
  uploadWithProgress: async () => ({}),
  showToast: () => {},
  localStorage: { setItem() {}, getItem() { return null; } },
  window: { location: { hash: "#home", origin: "http://localhost" } },
  document: {
    activeElement: null,
    addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
    removeEventListener(ev, fn) { if (docListeners[ev]) docListeners[ev] = docListeners[ev].filter((f) => f !== fn); },
    getElementById(id) {
      if (id === "modal-root") return modalRoot;
      if (id === "lightbox-root") return lightboxRoot;
      return null;
    },
  },
  apiFetch: async (url, opts) => {
    if (url.startsWith("/api/posts")) return { posts: [], has_more: false, total: 0 };
    if (url.startsWith("/api/users/search")) return { users: [] };
    if (url.startsWith("/api/search/all")) return { stories: [], civic_issues: [], groups: [], events: [] };
    if (url === "/api/events") return { events: [], my_events: [] };
    if (url === "/api/polls") return { polls: [] };
    if (url === "/api/stories/st-1") {
      return { story: { id: "st-1", title: "Monsoon Alert", summary: "Summary", location_name: "Mumbai", category_name: "Weather", category_color: "#0d9488", status: "developing", is_following: false, is_saved: false }, updates: [] };
    }
    if (url === "/api/stories/st-1/ai-ask") {
      aiAskRequests.push(opts.body);
      return { provider: "extractive_local", answer: "Verified local updates confirm drainage clearing.", citations: [{ id: "u1" }] };
    }
    return {};
  },
};

vm.createContext(sandbox);
vm.runInContext(compCode, sandbox);
vm.runInContext(pagesCode, sandbox);
vm.runInContext(ecoCode, sandbox);

(async () => {
  const state = {
    user: null,
    categories,
    locations: [{ id: "loc-mumbai", name: "Mumbai", country: "India", state: "Maharashtra", district: "Mumbai" }],
    selectedLocationId: "loc-mumbai",
    homeFeed: "for_you",
    homeCategoryId: "",
    searchFilters: { feed: "latest" },
  };

  // Fix 4: Homepage topic chips contain ONLY parent pillars
  const homeContainer = makeEl("home");
  await sandbox.renderHomePage(homeContainer, state, async () => {});
  const chipIds = [...homeContainer.innerHTML.matchAll(/data-home-cat="([^"]*)"/g)].map((m) => m[1]).filter(Boolean);
  assert.deepStrictEqual(chipIds, ["cat-pillar-news", "cat-pillar-incidents", "cat-pillar-events", "cat-pillar-civic-issues", "cat-pillar-general"]);

  // Fix 5: Incidents search presets include both Weather and Public Safety; Civic Issues includes Traffic and Public Issues
  const searchContainer = makeEl("search");
  await sandbox.renderSearchPage(searchContainer, state);
  const sfCat = searchContainer._children["#sf-cat"];
  const sfSubcat = searchContainer._children["#sf-subcat"];
  sfCat.value = "cat-pillar-incidents";
  sfCat.onchange();
  assert.ok(sfSubcat.innerHTML.includes('value="heavy_rain"'), "Expected Weather preset for Incidents pillar");
  assert.ok(sfSubcat.innerHTML.includes('value="emergency_alert"'), "Expected Public Safety preset for Incidents pillar");
  sfCat.value = "cat-pillar-civic-issues";
  sfCat.onchange();
  assert.ok(sfSubcat.innerHTML.includes('value="highway_delay"'), "Expected Traffic preset for Civic Issues pillar");
  assert.ok(sfSubcat.innerHTML.includes('value="damaged_roads"'), "Expected Public Issues preset for Civic Issues pillar");

  // Fix 3: #events always opens Events Around You even after visiting Polls; #polls & #communities/polls open Polls
  const commContainer = makeEl("comm");
  await sandbox.renderCommunitiesPage(commContainer, state, "polls", null);
  assert.strictEqual(state.epTab, "polls");
  assert.ok(commContainer._children["#communities-subview"]._children["#ep-body"].innerHTML.includes("Community Polls"));

  await sandbox.renderCommunitiesPage(commContainer, state, "events", null);
  assert.strictEqual(state.epTab, "events");
  assert.ok(commContainer._children["#communities-subview"]._children["#ep-body"].innerHTML.includes("Events Around You"));

  // Fix 6: Ask Story uses accessible openModal form instead of prompt() and sends valid question to API
  const stContainer = makeEl("stories");
  await sandbox.renderLiveStoriesPage(stContainer, state, "st-1");
  stContainer._children["#st-ai-ask-btn"].onclick();
  assert.ok(!modalRoot.classList.contains("hidden"), "Ask modal should be open");
  assert.strictEqual(modalRoot.getAttribute("aria-modal"), "true");
  assert.ok(modalRoot.innerHTML.includes('id="st-ask-form"'));
  assert.ok(modalRoot.innerHTML.includes('id="st-ask-question"'));
  // Empty input rejected safely without API call
  modalBox._children["#st-ask-question"].value = "   ";
  await modalBox._children["#st-ask-form"].onsubmit({ preventDefault() {} });
  assert.strictEqual(aiAskRequests.length, 0);
  // Valid input calls /api/stories/st-1/ai-ask and closes modal
  modalBox._children["#st-ask-question"].value = "What are officials doing?";
  await modalBox._children["#st-ask-form"].onsubmit({ preventDefault() {} });
  assert.strictEqual(aiAskRequests.length, 1);
  assert.strictEqual(aiAskRequests[0].question, "What are officials doing?");
  assert.ok(modalRoot.classList.contains("hidden"), "Ask modal should close on submit");
  assert.ok(stContainer._children["#st-ai-output"].innerHTML.includes("Verified local updates confirm drainage clearing."));

  console.log("TASK5_FRONTEND_HARNESS_OK");
})();
"""
        proc = subprocess.run(
            ["node", "-e", js_driver, str(comp_js), str(pages_js), str(eco_js)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"Task 5 JS harness failed:\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("TASK5_FRONTEND_HARNESS_OK", proc.stdout)

    def test_31_stage2_migration_005_atomicity_and_failure_recovery(self):
        from app import database as db_mod

        migrations_dir = Path(__file__).resolve().parent.parent / "migrations"
        tracked_tables = [
            "users", "posts", "post_media", "comments", "hashtags",
            "post_hashtags", "live_stories", "story_updates", "moderation_appeals",
        ]

        def _build_pre005_db(db_path: Path) -> dict[str, int]:
            conn = get_connection(db_path)
            try:
                conn.executescript((migrations_dir / "001_initial_sqlite.sql").read_text(encoding="utf-8"))
                conn.executescript((migrations_dir / "002_upgrade_sqlite.sql").read_text(encoding="utf-8"))
                conn.commit()
                conn.execute("PRAGMA foreign_keys = OFF;")
                conn.executescript(
                    """
                    BEGIN IMMEDIATE;
                    DROP TABLE IF EXISTS posts;
                    CREATE TABLE posts (
                        id TEXT PRIMARY KEY,
                        author_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        caption TEXT NOT NULL,
                        description TEXT NOT NULL DEFAULT '',
                        category_id TEXT NOT NULL REFERENCES categories(id),
                        location_id TEXT NOT NULL REFERENCES locations(id),
                        location_label TEXT NOT NULL DEFAULT '',
                        is_approximate_location INTEGER NOT NULL DEFAULT 0,
                        latitude REAL,
                        longitude REAL,
                        visibility TEXT NOT NULL DEFAULT 'public' CHECK (visibility IN ('public', 'followers', 'removed')),
                        is_anonymous INTEGER NOT NULL DEFAULT 0,
                        verification_status TEXT NOT NULL DEFAULT 'community_submitted' CHECK (verification_status IN ('community_submitted', 'under_review', 'verified', 'disputed', 'corrected')),
                        is_breaking INTEGER NOT NULL DEFAULT 0,
                        is_sensitive INTEGER NOT NULL DEFAULT 0,
                        language TEXT NOT NULL DEFAULT 'en' CHECK (language IN ('en', 'hi', 'mr')),
                        story_id TEXT REFERENCES live_stories(id) ON DELETE SET NULL,
                        likes_count INTEGER NOT NULL DEFAULT 0,
                        comments_count INTEGER NOT NULL DEFAULT 0,
                        shares_count INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                        subcategory TEXT NOT NULL DEFAULT ''
                    );
                    CREATE INDEX IF NOT EXISTS idx_posts_created_at ON posts(created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_posts_location ON posts(location_id, created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_posts_category ON posts(category_id, created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_posts_author ON posts(author_id, created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_posts_verification ON posts(verification_status);
                    CREATE INDEX IF NOT EXISTS idx_posts_subcategory ON posts(subcategory);
                    CREATE INDEX IF NOT EXISTS idx_posts_visibility_created ON posts(visibility, created_at DESC);

                    DROP TABLE IF EXISTS story_updates;
                    CREATE TABLE story_updates (
                        id TEXT PRIMARY KEY,
                        story_id TEXT NOT NULL REFERENCES live_stories(id) ON DELETE CASCADE,
                        post_id TEXT REFERENCES posts(id) ON DELETE SET NULL,
                        contributor_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        update_type TEXT NOT NULL DEFAULT 'report' CHECK (update_type IN ('report', 'photo', 'video', 'traffic', 'observation', 'official')),
                        headline TEXT NOT NULL,
                        body TEXT NOT NULL DEFAULT '',
                        media_url TEXT NOT NULL DEFAULT '',
                        media_type TEXT NOT NULL DEFAULT '',
                        verification_status TEXT NOT NULL DEFAULT 'community_submitted' CHECK (verification_status IN ('community_submitted', 'under_review', 'verified', 'disputed', 'corrected')),
                        is_removed INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
                    );
                    CREATE INDEX IF NOT EXISTS idx_story_updates_story ON story_updates(story_id, created_at ASC);
                    COMMIT;
                    """
                )
                conn.execute("PRAGMA foreign_keys = ON;")

                conn.execute(
                    "INSERT INTO users (id, username, email, password_hash, email_verified) VALUES ('user-admin-001', ?, ?, 'hash', 1)",
                    (settings.ADMIN_USERNAME, settings.ADMIN_EMAIL),
                )
                conn.execute("INSERT INTO profiles (user_id, display_name) VALUES ('user-admin-001', 'Admin')")
                conn.execute("INSERT INTO user_roles (user_id, role) VALUES ('user-admin-001', 'admin')")
                conn.execute(
                    "INSERT INTO users (id, username, email, password_hash, email_verified) VALUES ('u-syn-1', 'syn_reporter', 'syn@example.com', 'hash', 1)"
                )
                conn.execute("INSERT INTO profiles (user_id, display_name) VALUES ('u-syn-1', 'Synthetic Reporter')")
                for cid, name, slug, anon in [
                    ("cat-traffic", "Traffic & Transport", "traffic-transport", 1),
                    ("cat-weather", "Weather & Natural Disasters", "weather-natural-disasters", 0),
                    ("cat-events", "Events & Celebrations", "events-celebrations", 0),
                    ("cat-issues", "Public Issues", "public-issues", 1),
                    ("cat-safety", "Public Safety", "public-safety", 1),
                    ("cat-sports", "Sports", "sports", 0),
                    ("cat-business", "Business & Economy", "business-economy", 0),
                    ("cat-other", "Other News", "other-news", 0),
                ]:
                    conn.execute(
                        "INSERT INTO categories (id, name, slug, allow_anonymous) VALUES (?, ?, ?, ?)",
                        (cid, name, slug, anon),
                    )
                conn.execute("ALTER TABLE categories ADD COLUMN parent_id TEXT REFERENCES categories(id) ON DELETE SET NULL")
                conn.execute("INSERT INTO locations (id, name, slug, area_type, is_primary_coverage) VALUES ('loc-mumbai', 'Mumbai', 'mumbai', 'city', 1)")
                conn.execute(
                    "INSERT INTO live_stories (id, title, summary, category_id, location_id, created_by) VALUES ('st-syn-1', 'Synthetic Story', 'Ongoing', 'cat-traffic', 'loc-mumbai', 'u-syn-1')"
                )
                conn.execute(
                    "INSERT INTO posts (id, author_id, caption, category_id, location_id, verification_status, subcategory, story_id) VALUES ('p-syn-1', 'u-syn-1', 'Synthetic transit alert', 'cat-traffic', 'loc-mumbai', 'verified', 'highway_delay', 'st-syn-1')"
                )
                conn.execute(
                    "INSERT INTO post_media (id, post_id, media_type, file_path, url, mime_type, file_size) VALUES ('pm-syn-1', 'p-syn-1', 'image', 'uploads/syn.png', '/uploads/syn.png', 'image/png', 2048)"
                )
                conn.execute("INSERT INTO comments (id, post_id, author_id, body) VALUES ('c-syn-1', 'p-syn-1', 'u-syn-1', 'Synthetic comment')")
                conn.execute("INSERT INTO hashtags (id, tag) VALUES ('h-syn-1', 'traffic')")
                conn.execute("INSERT INTO post_hashtags (post_id, hashtag_id) VALUES ('p-syn-1', 'h-syn-1')")
                conn.execute(
                    "INSERT INTO story_updates (id, story_id, post_id, contributor_id, headline, verification_status) VALUES ('su-syn-1', 'st-syn-1', 'p-syn-1', 'u-syn-1', 'Synthetic update', 'verified')"
                )
                conn.execute(
                    "INSERT INTO moderation_appeals (id, user_id, target_type, target_id, reason) VALUES ('ap-syn-1', 'u-syn-1', 'post', 'p-syn-1', 'Synthetic appeal')"
                )
                for ver in ("002_upgrade", "003_stage0_search_events", "004_stage0_db_indexes"):
                    conn.execute("INSERT OR IGNORE INTO schema_migrations (version) VALUES (?)", (ver,))
                conn.commit()
                return {t: conn.execute(f"SELECT COUNT(*) AS c FROM {t}").fetchone()["c"] for t in tracked_tables}
            finally:
                conn.close()

        def _assert_pre005_unmigrated(db_path: Path, expected_counts: dict[str, int]) -> None:
            conn = get_connection(db_path)
            try:
                tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
                self.assertNotIn("posts_v5", tables)
                self.assertNotIn("story_updates_v5", tables)
                posts_sql = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'posts'").fetchone()["sql"]
                story_sql = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'story_updates'").fetchone()["sql"]
                self.assertNotIn("false_misleading", posts_sql)
                self.assertNotIn("false_misleading", story_sql)
                self.assertIsNone(
                    conn.execute("SELECT 1 FROM schema_migrations WHERE version = '005_stage2_categories_governance'").fetchone()
                )
                self.assertIsNone(
                    conn.execute("SELECT 1 FROM categories WHERE id LIKE 'cat-pillar-%'").fetchone()
                )
                self.assertEqual(conn.execute("PRAGMA foreign_key_check;").fetchall(), [])
                actual_counts = {t: conn.execute(f"SELECT COUNT(*) AS c FROM {t}").fetchone()["c"] for t in tracked_tables}
                self.assertEqual(actual_counts, expected_counts)
                row = conn.execute("SELECT caption, category_id, subcategory FROM posts WHERE id = 'p-syn-1'").fetchone()
                self.assertEqual((row["caption"], row["category_id"], row["subcategory"]), ("Synthetic transit alert", "cat-traffic", "highway_delay"))
            finally:
                conn.close()

        def _assert_005_migrated_cleanly(db_path: Path, expected_counts: dict[str, int]) -> None:
            conn = get_connection(db_path)
            try:
                tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
                self.assertNotIn("posts_v5", tables)
                self.assertNotIn("story_updates_v5", tables)
                posts_sql = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'posts'").fetchone()["sql"]
                story_sql = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'story_updates'").fetchone()["sql"]
                self.assertIn("false_misleading", posts_sql)
                self.assertIn("false_misleading", story_sql)
                mig_rows = conn.execute(
                    "SELECT COUNT(*) AS c FROM schema_migrations WHERE version = '005_stage2_categories_governance'"
                ).fetchone()["c"]
                self.assertEqual(mig_rows, 1)
                self.assertEqual(conn.execute("PRAGMA foreign_key_check;").fetchall(), [])
                idx_names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()}
                for req_idx in (
                    "idx_posts_created_at", "idx_posts_location", "idx_posts_category",
                    "idx_posts_author", "idx_posts_verification", "idx_posts_subcategory",
                    "idx_posts_visibility_created", "idx_story_updates_story",
                    "idx_categories_parent", "idx_appeals_user_status",
                ):
                    self.assertIn(req_idx, idx_names)
                actual_counts = {t: conn.execute(f"SELECT COUNT(*) AS c FROM {t}").fetchone()["c"] for t in tracked_tables}
                self.assertEqual(actual_counts, expected_counts)
                cat_parent = conn.execute("SELECT parent_id FROM categories WHERE id = 'cat-traffic'").fetchone()["parent_id"]
                self.assertEqual(cat_parent, "cat-pillar-civic-issues")
                # Verify expanded constraint accepts false_misleading & rejects invalid status
                conn.execute(
                    "INSERT INTO posts (id, author_id, caption, category_id, location_id, verification_status) VALUES ('p-ok-fm', 'u-syn-1', 'Check fm', 'cat-other', 'loc-mumbai', 'false_misleading')"
                )
                conn.execute(
                    "INSERT INTO story_updates (id, story_id, contributor_id, headline, verification_status) VALUES ('su-ok-fm', 'st-syn-1', 'u-syn-1', 'Check fm', 'false_misleading')"
                )
                conn.rollback()
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(
                        "INSERT INTO posts (id, author_id, caption, category_id, location_id, verification_status) VALUES ('p-bad-fm', 'u-syn-1', 'Bad', 'cat-other', 'loc-mumbai', 'not_valid')"
                    )
                conn.rollback()
            finally:
                conn.close()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)

            # 1. Injected failure during posts rebuild rolls back completely & restores foreign_keys=1
            db_posts_fail = tmp_path / "posts_fail.db"
            counts_1 = _build_pre005_db(db_posts_fail)

            def _fail_in_posts(conn):
                conn.execute("DROP TABLE IF EXISTS posts_v5;")
                conn.execute("CREATE TABLE posts_v5 (id TEXT PRIMARY KEY);")
                raise RuntimeError("injected failure during posts rebuild")

            with patch.object(db_mod, "_rebuild_posts_v5", side_effect=_fail_in_posts):
                conn_raw = get_connection(db_posts_fail)
                try:
                    with self.assertRaisesRegex(RuntimeError, "injected failure during posts rebuild"):
                        db_mod._apply_migration_005(conn_raw)
                    self.assertEqual(conn_raw.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                finally:
                    conn_raw.close()

            _assert_pre005_unmigrated(db_posts_fail, counts_1)
            init_db(db_posts_fail, seed_demo=False)
            init_db(db_posts_fail, seed_demo=False)
            _assert_005_migrated_cleanly(db_posts_fail, counts_1)

            # 2. Failure AFTER posts rebuild completes but BEFORE story_updates rebuild runs rolls back BOTH
            db_between_fail = tmp_path / "between_fail.db"
            counts_2 = _build_pre005_db(db_between_fail)

            with patch.object(db_mod, "_rebuild_story_updates_v5", side_effect=RuntimeError("injected boundary failure before story_updates")):
                conn_raw = get_connection(db_between_fail)
                try:
                    with self.assertRaisesRegex(RuntimeError, "injected boundary failure before story_updates"):
                        db_mod._apply_migration_005(conn_raw)
                    self.assertEqual(conn_raw.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                finally:
                    conn_raw.close()

            _assert_pre005_unmigrated(db_between_fail, counts_2)
            init_db(db_between_fail, seed_demo=False)
            _assert_005_migrated_cleanly(db_between_fail, counts_2)

            # 3. Injected failure mid-way during story_updates rebuild rolls back BOTH posts & story_updates
            db_story_fail = tmp_path / "story_fail.db"
            counts_3 = _build_pre005_db(db_story_fail)

            def _fail_in_story(conn):
                conn.execute("DROP TABLE IF EXISTS story_updates_v5;")
                conn.execute("CREATE TABLE story_updates_v5 (id TEXT PRIMARY KEY);")
                raise RuntimeError("injected failure during story_updates rebuild")

            with patch.object(db_mod, "_rebuild_story_updates_v5", side_effect=_fail_in_story):
                with self.assertRaisesRegex(RuntimeError, "injected failure during story_updates rebuild"):
                    init_db(db_story_fail, seed_demo=False)

            _assert_pre005_unmigrated(db_story_fail, counts_3)
            init_db(db_story_fail, seed_demo=False)
            _assert_005_migrated_cleanly(db_story_fail, counts_3)

            # 4. Failure during hierarchy seeding after rebuilds rolls back all DDL & skips version insert
            db_hier_fail = tmp_path / "hier_fail.db"
            counts_4 = _build_pre005_db(db_hier_fail)
            with patch.object(db_mod, "_ensure_category_hierarchy", side_effect=RuntimeError("injected hierarchy failure")):
                with self.assertRaisesRegex(RuntimeError, "injected hierarchy failure"):
                    init_db(db_hier_fail, seed_demo=False)
            _assert_pre005_unmigrated(db_hier_fail, counts_4)
            init_db(db_hier_fail, seed_demo=False)
            _assert_005_migrated_cleanly(db_hier_fail, counts_4)

            # 5. Pre-existing empty compatible staging tables alongside intact originals are cleaned up safely
            db_orphan = tmp_path / "orphan_recovery.db"
            counts_5 = _build_pre005_db(db_orphan)
            conn_o = get_connection(db_orphan)
            try:
                conn_o.execute("PRAGMA foreign_keys = OFF;")
                conn_o.execute(
                    """
                    CREATE TABLE posts_v5 (
                        id TEXT PRIMARY KEY,
                        author_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        caption TEXT NOT NULL,
                        description TEXT NOT NULL DEFAULT '',
                        category_id TEXT NOT NULL REFERENCES categories(id),
                        location_id TEXT NOT NULL REFERENCES locations(id),
                        location_label TEXT NOT NULL DEFAULT '',
                        is_approximate_location INTEGER NOT NULL DEFAULT 0,
                        latitude REAL,
                        longitude REAL,
                        visibility TEXT NOT NULL DEFAULT 'public' CHECK (visibility IN ('public', 'followers', 'removed')),
                        is_anonymous INTEGER NOT NULL DEFAULT 0,
                        verification_status TEXT NOT NULL DEFAULT 'community_submitted' CHECK (verification_status IN ('community_submitted', 'under_review', 'verified', 'disputed', 'corrected', 'false_misleading')),
                        is_breaking INTEGER NOT NULL DEFAULT 0,
                        is_sensitive INTEGER NOT NULL DEFAULT 0,
                        language TEXT NOT NULL DEFAULT 'en' CHECK (language IN ('en', 'hi', 'mr')),
                        story_id TEXT REFERENCES live_stories(id) ON DELETE SET NULL,
                        likes_count INTEGER NOT NULL DEFAULT 0,
                        comments_count INTEGER NOT NULL DEFAULT 0,
                        shares_count INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                        subcategory TEXT NOT NULL DEFAULT ''
                    );
                    """
                )
                conn_o.execute(
                    """
                    CREATE TABLE story_updates_v5 (
                        id TEXT PRIMARY KEY,
                        story_id TEXT NOT NULL REFERENCES live_stories(id) ON DELETE CASCADE,
                        post_id TEXT REFERENCES posts(id) ON DELETE SET NULL,
                        contributor_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        update_type TEXT NOT NULL DEFAULT 'report' CHECK (update_type IN ('report', 'photo', 'video', 'traffic', 'observation', 'official')),
                        headline TEXT NOT NULL,
                        body TEXT NOT NULL DEFAULT '',
                        media_url TEXT NOT NULL DEFAULT '',
                        media_type TEXT NOT NULL DEFAULT '',
                        verification_status TEXT NOT NULL DEFAULT 'community_submitted' CHECK (verification_status IN ('community_submitted', 'under_review', 'verified', 'disputed', 'corrected', 'false_misleading')),
                        is_removed INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
                    );
                    """
                )
                conn_o.commit()
            finally:
                conn_o.close()
            init_db(db_orphan, seed_demo=False)
            _assert_005_migrated_cleanly(db_orphan, counts_5)

            # 6. Fresh installation succeeds cleanly and idempotently
            db_fresh = tmp_path / "fresh_install.db"
            init_db(db_fresh, seed_demo=True)
            init_db(db_fresh, seed_demo=True)
            conn_f = get_connection(db_fresh)
            try:
                self.assertEqual(
                    conn_f.execute("SELECT COUNT(*) AS c FROM schema_migrations WHERE version = '005_stage2_categories_governance'").fetchone()["c"],
                    1,
                )
                self.assertEqual(conn_f.execute("PRAGMA foreign_key_check;").fetchall(), [])
                self.assertIn("false_misleading", conn_f.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'posts'").fetchone()["sql"])
                self.assertIn("false_misleading", conn_f.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'story_updates'").fetchone()["sql"])
            finally:
                conn_f.close()

    def test_32_stage2_migration_005_incomplete_state_guards(self):
        from app import database as db_mod

        migrations_dir = Path(__file__).resolve().parent.parent / "migrations"
        posts_v5_ddl = """
            CREATE TABLE posts_v5 (
                id TEXT PRIMARY KEY,
                author_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                caption TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                category_id TEXT NOT NULL REFERENCES categories(id),
                location_id TEXT NOT NULL REFERENCES locations(id),
                location_label TEXT NOT NULL DEFAULT '',
                is_approximate_location INTEGER NOT NULL DEFAULT 0,
                latitude REAL,
                longitude REAL,
                visibility TEXT NOT NULL DEFAULT 'public' CHECK (visibility IN ('public', 'followers', 'removed')),
                is_anonymous INTEGER NOT NULL DEFAULT 0,
                verification_status TEXT NOT NULL DEFAULT 'community_submitted' CHECK (verification_status IN ('community_submitted', 'under_review', 'verified', 'disputed', 'corrected', 'false_misleading')),
                is_breaking INTEGER NOT NULL DEFAULT 0,
                is_sensitive INTEGER NOT NULL DEFAULT 0,
                language TEXT NOT NULL DEFAULT 'en' CHECK (language IN ('en', 'hi', 'mr')),
                story_id TEXT REFERENCES live_stories(id) ON DELETE SET NULL,
                likes_count INTEGER NOT NULL DEFAULT 0,
                comments_count INTEGER NOT NULL DEFAULT 0,
                shares_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                subcategory TEXT NOT NULL DEFAULT ''
            );
        """
        story_v5_ddl = """
            CREATE TABLE story_updates_v5 (
                id TEXT PRIMARY KEY,
                story_id TEXT NOT NULL REFERENCES live_stories(id) ON DELETE CASCADE,
                post_id TEXT REFERENCES posts(id) ON DELETE SET NULL,
                contributor_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                update_type TEXT NOT NULL DEFAULT 'report' CHECK (update_type IN ('report', 'photo', 'video', 'traffic', 'observation', 'official')),
                headline TEXT NOT NULL,
                body TEXT NOT NULL DEFAULT '',
                media_url TEXT NOT NULL DEFAULT '',
                media_type TEXT NOT NULL DEFAULT '',
                verification_status TEXT NOT NULL DEFAULT 'community_submitted' CHECK (verification_status IN ('community_submitted', 'under_review', 'verified', 'disputed', 'corrected', 'false_misleading')),
                is_removed INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
            );
        """

        def _seed_pre005(db_path: Path, *, with_child_fk_rows: bool = True) -> None:
            conn = get_connection(db_path)
            try:
                conn.executescript((migrations_dir / "001_initial_sqlite.sql").read_text(encoding="utf-8"))
                conn.executescript((migrations_dir / "002_upgrade_sqlite.sql").read_text(encoding="utf-8"))
                conn.commit()
                conn.execute("PRAGMA foreign_keys = OFF;")
                conn.executescript(
                    """
                    BEGIN IMMEDIATE;
                    DROP TABLE posts;
                    CREATE TABLE posts (
                        id TEXT PRIMARY KEY,
                        author_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        caption TEXT NOT NULL,
                        description TEXT NOT NULL DEFAULT '',
                        category_id TEXT NOT NULL REFERENCES categories(id),
                        location_id TEXT NOT NULL REFERENCES locations(id),
                        location_label TEXT NOT NULL DEFAULT '',
                        is_approximate_location INTEGER NOT NULL DEFAULT 0,
                        latitude REAL,
                        longitude REAL,
                        visibility TEXT NOT NULL DEFAULT 'public' CHECK (visibility IN ('public', 'followers', 'removed')),
                        is_anonymous INTEGER NOT NULL DEFAULT 0,
                        verification_status TEXT NOT NULL DEFAULT 'community_submitted' CHECK (verification_status IN ('community_submitted', 'under_review', 'verified', 'disputed', 'corrected')),
                        is_breaking INTEGER NOT NULL DEFAULT 0,
                        is_sensitive INTEGER NOT NULL DEFAULT 0,
                        language TEXT NOT NULL DEFAULT 'en' CHECK (language IN ('en', 'hi', 'mr')),
                        story_id TEXT REFERENCES live_stories(id) ON DELETE SET NULL,
                        likes_count INTEGER NOT NULL DEFAULT 0,
                        comments_count INTEGER NOT NULL DEFAULT 0,
                        shares_count INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                        subcategory TEXT NOT NULL DEFAULT ''
                    );
                    DROP TABLE story_updates;
                    CREATE TABLE story_updates (
                        id TEXT PRIMARY KEY,
                        story_id TEXT NOT NULL REFERENCES live_stories(id) ON DELETE CASCADE,
                        post_id TEXT REFERENCES posts(id) ON DELETE SET NULL,
                        contributor_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        update_type TEXT NOT NULL DEFAULT 'report' CHECK (update_type IN ('report', 'photo', 'video', 'traffic', 'observation', 'official')),
                        headline TEXT NOT NULL,
                        body TEXT NOT NULL DEFAULT '',
                        media_url TEXT NOT NULL DEFAULT '',
                        media_type TEXT NOT NULL DEFAULT '',
                        verification_status TEXT NOT NULL DEFAULT 'community_submitted' CHECK (verification_status IN ('community_submitted', 'under_review', 'verified', 'disputed', 'corrected')),
                        is_removed INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
                    );
                    COMMIT;
                    """
                )
                conn.execute("PRAGMA foreign_keys = ON;")
                conn.execute(
                    "INSERT INTO users (id, username, email, password_hash, email_verified) VALUES ('user-admin-001', ?, ?, 'hash', 1)",
                    (settings.ADMIN_USERNAME, settings.ADMIN_EMAIL),
                )
                conn.execute("INSERT INTO profiles (user_id, display_name) VALUES ('user-admin-001', 'Admin')")
                conn.execute("INSERT INTO user_roles (user_id, role) VALUES ('user-admin-001', 'admin')")
                conn.execute(
                    "INSERT INTO users (id, username, email, password_hash, email_verified) VALUES ('u-g-1', 'guard_user', 'guard@example.com', 'hash', 1)"
                )
                conn.execute("INSERT INTO profiles (user_id, display_name) VALUES ('u-g-1', 'Guard User')")
                conn.execute(
                    "INSERT INTO categories (id, name, slug, allow_anonymous) VALUES ('cat-traffic', 'Traffic & Transport', 'traffic-transport', 1)"
                )
                conn.execute("ALTER TABLE categories ADD COLUMN parent_id TEXT REFERENCES categories(id) ON DELETE SET NULL")
                conn.execute("INSERT INTO locations (id, name, slug, area_type) VALUES ('loc-mumbai', 'Mumbai', 'mumbai', 'city')")
                conn.execute(
                    "INSERT INTO live_stories (id, title, summary, category_id, location_id, created_by) VALUES ('st-g-1', 'Guard Story', 'Ongoing', 'cat-traffic', 'loc-mumbai', 'u-g-1')"
                )
                conn.execute(
                    "INSERT INTO posts (id, author_id, caption, category_id, location_id) VALUES ('p-g-1', 'u-g-1', 'Preserved post caption', 'cat-traffic', 'loc-mumbai')"
                )
                if with_child_fk_rows:
                    conn.execute(
                        "INSERT INTO story_updates (id, story_id, post_id, contributor_id, headline) VALUES ('su-g-1', 'st-g-1', 'p-g-1', 'u-g-1', 'Preserved story update')"
                    )
                for ver in ("002_upgrade", "003_stage0_search_events", "004_stage0_db_indexes"):
                    conn.execute("INSERT OR IGNORE INTO schema_migrations (version) VALUES (?)", (ver,))
                conn.commit()
            finally:
                conn.close()

        def _assert_not_migrated(conn: sqlite3.Connection) -> None:
            self.assertIsNone(
                conn.execute("SELECT 1 FROM schema_migrations WHERE version = '005_stage2_categories_governance'").fetchone()
            )
            self.assertIsNone(
                conn.execute("SELECT 1 FROM categories WHERE id LIKE 'cat-pillar-%'").fetchone()
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)

            # 1. posts_v5 contains records; posts is missing (through init_db AND direct _apply_migration_005)
            for call_mode in ("init_db", "direct"):
                db1 = tmp_path / f"case1_{call_mode}.db"
                _seed_pre005(db1)
                c = get_connection(db1)
                try:
                    c.execute("PRAGMA foreign_keys = OFF;")
                    c.executescript(f"BEGIN IMMEDIATE; {posts_v5_ddl} INSERT INTO posts_v5 SELECT * FROM posts; DROP TABLE posts; COMMIT;")
                finally:
                    c.close()

                if call_mode == "init_db":
                    with self.assertRaisesRegex(RuntimeError, "posts.*missing.*posts_v5.*manual|recover manually"):
                        init_db(db1, seed_demo=False)
                else:
                    c_dir = get_connection(db1)
                    try:
                        with self.assertRaisesRegex(RuntimeError, "posts.*missing.*posts_v5"):
                            db_mod._apply_migration_005(c_dir)
                    finally:
                        c_dir.close()

                chk = get_connection(db1)
                try:
                    tabs = {r["name"] for r in chk.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                    self.assertNotIn("posts", tabs)
                    self.assertIn("posts_v5", tabs)
                    self.assertEqual(chk.execute("SELECT caption FROM posts_v5 WHERE id = 'p-g-1'").fetchone()["caption"], "Preserved post caption")
                    _assert_not_migrated(chk)
                finally:
                    chk.close()

            # 2. story_updates_v5 contains records; story_updates is missing
            db2 = tmp_path / "case2.db"
            _seed_pre005(db2)
            c = get_connection(db2)
            try:
                c.execute("PRAGMA foreign_keys = OFF;")
                c.executescript(f"BEGIN IMMEDIATE; {story_v5_ddl} INSERT INTO story_updates_v5 SELECT * FROM story_updates; DROP TABLE story_updates; COMMIT;")
            finally:
                c.close()

            with self.assertRaisesRegex(RuntimeError, "story_updates.*missing.*story_updates_v5.*backup"):
                init_db(db2, seed_demo=False)
            chk = get_connection(db2)
            try:
                tabs = {r["name"] for r in chk.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                self.assertNotIn("story_updates", tabs)
                self.assertIn("story_updates_v5", tabs)
                self.assertEqual(chk.execute("SELECT headline FROM story_updates_v5 WHERE id = 'su-g-1'").fetchone()["headline"], "Preserved story update")
                _assert_not_migrated(chk)
            finally:
                chk.close()

            # 3. Both original tables missing; both staging tables contain records
            db3 = tmp_path / "case3.db"
            _seed_pre005(db3)
            c = get_connection(db3)
            try:
                c.execute("PRAGMA foreign_keys = OFF;")
                c.executescript(
                    f"""
                    BEGIN IMMEDIATE;
                    {posts_v5_ddl}
                    INSERT INTO posts_v5 SELECT * FROM posts;
                    DROP TABLE posts;
                    {story_v5_ddl}
                    INSERT INTO story_updates_v5 SELECT * FROM story_updates;
                    DROP TABLE story_updates;
                    COMMIT;
                    """
                )
            finally:
                c.close()

            with self.assertRaisesRegex(RuntimeError, "Incomplete Migration 005 state detected"):
                init_db(db3, seed_demo=False)
            chk = get_connection(db3)
            try:
                tabs = {r["name"] for r in chk.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                self.assertNotIn("posts", tabs)
                self.assertNotIn("story_updates", tabs)
                self.assertEqual(chk.execute("SELECT COUNT(*) AS c FROM posts_v5").fetchone()["c"], 1)
                self.assertEqual(chk.execute("SELECT COUNT(*) AS c FROM story_updates_v5").fetchone()["c"], 1)
                _assert_not_migrated(chk)
            finally:
                chk.close()

            # 4. posts exists AND posts_v5 contains records -> fail closed, preserve both
            db4 = tmp_path / "case4.db"
            _seed_pre005(db4)
            c = get_connection(db4)
            try:
                c.execute("PRAGMA foreign_keys = OFF;")
                c.executescript(f"BEGIN IMMEDIATE; {posts_v5_ddl} INSERT INTO posts_v5 SELECT * FROM posts; COMMIT;")
            finally:
                c.close()

            with self.assertRaisesRegex(RuntimeError, "posts_v5.*contains records.*manually"):
                init_db(db4, seed_demo=False)
            chk = get_connection(db4)
            try:
                self.assertEqual(chk.execute("SELECT COUNT(*) AS c FROM posts").fetchone()["c"], 1)
                self.assertEqual(chk.execute("SELECT COUNT(*) AS c FROM posts_v5").fetchone()["c"], 1)
                _assert_not_migrated(chk)
            finally:
                chk.close()

            # 5. story_updates exists AND story_updates_v5 contains records -> fail closed, preserve both
            db5 = tmp_path / "case5.db"
            _seed_pre005(db5)
            c = get_connection(db5)
            try:
                c.execute("PRAGMA foreign_keys = OFF;")
                c.executescript(f"BEGIN IMMEDIATE; {story_v5_ddl} INSERT INTO story_updates_v5 SELECT * FROM story_updates; COMMIT;")
            finally:
                c.close()

            with self.assertRaisesRegex(RuntimeError, "story_updates_v5.*contains records.*manually"):
                init_db(db5, seed_demo=False)
            chk = get_connection(db5)
            try:
                self.assertEqual(chk.execute("SELECT COUNT(*) AS c FROM story_updates").fetchone()["c"], 1)
                self.assertEqual(chk.execute("SELECT COUNT(*) AS c FROM story_updates_v5").fetchone()["c"], 1)
                _assert_not_migrated(chk)
            finally:
                chk.close()

            # 6. Staging exists with an incompatible schema (both alongside original and when original is missing)
            for orig_missing in (False, True):
                db6 = tmp_path / f"case6_{orig_missing}.db"
                _seed_pre005(db6)
                c = get_connection(db6)
                try:
                    c.execute("PRAGMA foreign_keys = OFF;")
                    if orig_missing:
                        c.execute("DROP TABLE posts;")
                    c.execute("CREATE TABLE posts_v5 (id TEXT PRIMARY KEY, unexpected_col TEXT);")
                    c.execute("INSERT INTO posts_v5 VALUES ('p-incompat', 'keep-me');")
                    c.commit()
                finally:
                    c.close()

                with self.assertRaisesRegex(RuntimeError, "incompatible or incomplete schema"):
                    init_db(db6, seed_demo=False)
                chk = get_connection(db6)
                try:
                    tabs = {r["name"] for r in chk.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                    self.assertIn("posts_v5", tabs)
                    if orig_missing:
                        self.assertNotIn("posts", tabs)
                    self.assertEqual(chk.execute("SELECT unexpected_col FROM posts_v5 WHERE id = 'p-incompat'").fetchone()["unexpected_col"], "keep-me")
                    _assert_not_migrated(chk)
                finally:
                    chk.close()

            # 6b. Empty staging tables with matching column names but subtle schema incompatibilities MUST fail closed
            subtle_incompat_cases = [
                (
                    "wrong_col_types",
                    posts_v5_ddl.replace("likes_count INTEGER NOT NULL DEFAULT 0", "likes_count TEXT NOT NULL DEFAULT 0"),
                    None,
                ),
                (
                    "missing_notnull",
                    posts_v5_ddl.replace("caption TEXT NOT NULL", "caption TEXT"),
                    None,
                ),
                (
                    "missing_primary_key",
                    posts_v5_ddl.replace("id TEXT PRIMARY KEY", "id TEXT"),
                    None,
                ),
                (
                    "altered_foreign_key",
                    posts_v5_ddl.replace(
                        "author_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE",
                        "author_id TEXT NOT NULL REFERENCES users(id) ON DELETE SET NULL",
                    ),
                    None,
                ),
                (
                    "weakened_check_with_false_misleading_text",
                    posts_v5_ddl.replace(
                        "CHECK (verification_status IN ('community_submitted', 'under_review', 'verified', 'disputed', 'corrected', 'false_misleading'))",
                        "CHECK (verification_status IN ('community_submitted', 'false_misleading'))",
                    ),
                    None,
                ),
                (
                    "unexpected_staging_index",
                    posts_v5_ddl,
                    "CREATE INDEX idx_unexpected_staging ON posts_v5(author_id);",
                ),
                (
                    "extra_uniqueness_constraint",
                    story_v5_ddl.replace("headline TEXT NOT NULL", "headline TEXT NOT NULL UNIQUE"),
                    None,
                ),
            ]
            for label, bad_ddl, extra_sql in subtle_incompat_cases:
                db_sub = tmp_path / f"case6b_{label}.db"
                _seed_pre005(db_sub)
                staging_tbl = "story_updates_v5" if "story_updates_v5" in bad_ddl else "posts_v5"
                c = get_connection(db_sub)
                try:
                    c.execute("PRAGMA foreign_keys = OFF;")
                    c.execute(bad_ddl)
                    if extra_sql:
                        c.execute(extra_sql)
                    c.commit()
                finally:
                    c.close()

                with self.assertRaisesRegex(RuntimeError, "incompatible or incomplete schema"):
                    init_db(db_sub, seed_demo=False)
                chk = get_connection(db_sub)
                try:
                    tabs = {r["name"] for r in chk.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                    self.assertIn(staging_tbl, tabs, f"{label}: empty incompatible staging table must be preserved")
                    self.assertEqual(chk.execute("SELECT caption FROM posts WHERE id = 'p-g-1'").fetchone()["caption"], "Preserved post caption")
                    self.assertEqual(chk.execute("SELECT headline FROM story_updates WHERE id = 'su-g-1'").fetchone()["headline"], "Preserved story update")
                    self.assertNotIn("false_misleading", chk.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='posts'").fetchone()["sql"])
                    _assert_not_migrated(chk)
                finally:
                    chk.close()

            # 7. Original tables exist with empty compatible staging tables -> safe cleanup & completion
            db7 = tmp_path / "case7.db"
            _seed_pre005(db7)
            c = get_connection(db7)
            try:
                c.execute("PRAGMA foreign_keys = OFF;")
                c.executescript(f"BEGIN IMMEDIATE; {posts_v5_ddl} {story_v5_ddl} COMMIT;")
            finally:
                c.close()

            init_db(db7, seed_demo=False)
            chk = get_connection(db7)
            try:
                tabs = {r["name"] for r in chk.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                self.assertIn("posts", tabs)
                self.assertIn("story_updates", tabs)
                self.assertNotIn("posts_v5", tabs)
                self.assertNotIn("story_updates_v5", tabs)
                self.assertEqual(chk.execute("SELECT COUNT(*) AS c FROM posts").fetchone()["c"], 1)
                self.assertEqual(chk.execute("SELECT COUNT(*) AS c FROM story_updates").fetchone()["c"], 1)
                self.assertIsNotNone(chk.execute("SELECT 1 FROM schema_migrations WHERE version = '005_stage2_categories_governance'").fetchone())
            finally:
                chk.close()

            # 8. Missing original table with ZERO child foreign-key rows -> detection still fails closed independently of FKs
            db8 = tmp_path / "case8_zero_fk.db"
            _seed_pre005(db8, with_child_fk_rows=False)
            c = get_connection(db8)
            try:
                c.execute("PRAGMA foreign_keys = OFF;")
                c.executescript(f"BEGIN IMMEDIATE; {posts_v5_ddl} INSERT INTO posts_v5 SELECT * FROM posts; DROP TABLE posts; COMMIT;")
            finally:
                c.close()

            with self.assertRaisesRegex(RuntimeError, "posts.*missing.*posts_v5"):
                init_db(db8, seed_demo=False)
            chk = get_connection(db8)
            try:
                tabs = {r["name"] for r in chk.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                self.assertNotIn("posts", tabs)
                self.assertEqual(chk.execute("SELECT caption FROM posts_v5 WHERE id = 'p-g-1'").fetchone()["caption"], "Preserved post caption")
                _assert_not_migrated(chk)
            finally:
                chk.close()

    def test_33_stage2_1_media_cleanup_range_and_evidence_validation(self):
        from app.utils import safe_delete_upload_file

        author = _SyncASGIClient(self.app)
        self.addCleanup(author.close)
        reg = author.post(
            "/api/auth/register",
            json={
                "username": "s21_media_user",
                "email": "s21_media_user@example.com",
                "password": "Password123",
                "display_name": "Stage 2.1 Media User",
            },
        )
        self.assertEqual(reg.status_code, 201, reg.text)

        # 1. Create post with synthetic MP4 video and verify HTTP Range variants
        fake_mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + bytes(range(64))
        up = author.post(
            "/api/posts",
            data={
                "caption": "Stage 2.1 video range & cleanup test",
                "category_id": "cat-traffic",
                "location_id": "loc-mumbai",
            },
            files={"media": ("clip.mp4", fake_mp4, "video/mp4")},
        )
        self.assertEqual(up.status_code, 201, up.text)
        post_vid = up.json()["post"]
        vid_rel = post_vid["media"][0]["file_path"]
        vid_url = post_vid["media"][0]["url"]
        vid_disk = settings.UPLOADS_DIR / Path(vid_rel).name
        self.assertTrue(vid_disk.is_file())
        file_size = vid_disk.stat().st_size

        r_full = author.get(vid_url)
        self.assertEqual(r_full.status_code, 200)
        self.assertEqual(r_full.headers.get("accept-ranges"), "bytes")
        self.assertEqual(r_full.content, fake_mp4)

        r_norm = author.get(vid_url, headers={"Range": "bytes=10-25"})
        self.assertEqual(r_norm.status_code, 206)
        self.assertEqual(r_norm.headers.get("content-range"), f"bytes 10-25/{file_size}")
        self.assertEqual(r_norm.content, fake_mp4[10:26])

        r_suffix = author.get(vid_url, headers={"Range": "bytes=-12"})
        self.assertEqual(r_suffix.status_code, 206)
        self.assertEqual(r_suffix.headers.get("content-range"), f"bytes {file_size - 12}-{file_size - 1}/{file_size}")
        self.assertEqual(r_suffix.content, fake_mp4[-12:])

        r_open = author.get(vid_url, headers={"Range": "bytes=20-"})
        self.assertEqual(r_open.status_code, 206)
        self.assertEqual(r_open.headers.get("content-range"), f"bytes 20-{file_size - 1}/{file_size}")
        self.assertEqual(r_open.content, fake_mp4[20:])

        r_multi = author.get(vid_url, headers={"Range": "bytes=0-3, 8-11"})
        self.assertEqual(r_multi.status_code, 206)
        self.assertEqual(r_multi.content, fake_mp4[:4])

        for bad_range in [
            "bytes=abc-def",
            "bytes=-",
            "bytes=1-2-3",
            "bytes=-0",
            "bytes=50-10",
            "bytes=99999-",
            "bytes=0-3, bad-range",
            "items=0-5",
            "malformed",
        ]:
            r_bad = author.get(vid_url, headers={"Range": bad_range})
            self.assertEqual(r_bad.status_code, 416, f"Range={bad_range} returned {r_bad.status_code}")
            self.assertEqual(r_bad.headers.get("content-range"), f"bytes */{file_size}")

        # 2. Evidence endpoint content-type validation (JSON, multipart, invalid JSON -> 400, unsupported -> 415)
        r_ev_415 = author.post(
            f"/api/posts/{post_vid['id']}/evidence",
            content="evidence_text=form+encoded",
            headers={"Content-Type": "application/x-www-form-urlencoded", "X-CSRF-Token": author.client.cookies.get("prism_csrf", "")},
        )
        self.assertEqual(r_ev_415.status_code, 415)

        r_ev_text = author.post(
            f"/api/posts/{post_vid['id']}/evidence",
            content="plain text body",
            headers={"Content-Type": "text/plain", "X-CSRF-Token": author.client.cookies.get("prism_csrf", "")},
        )
        self.assertEqual(r_ev_text.status_code, 415)

        r_ev_bad_json = author.post(
            f"/api/posts/{post_vid['id']}/evidence",
            content="{broken json",
            headers={"Content-Type": "application/json", "X-CSRF-Token": author.client.cookies.get("prism_csrf", "")},
        )
        self.assertEqual(r_ev_bad_json.status_code, 400)

        r_ev_ok = author.post(
            f"/api/posts/{post_vid['id']}/evidence",
            json={"record_type": "evidence", "evidence_text": "Verified dashcam footage"},
        )
        self.assertEqual(r_ev_ok.status_code, 201)

        # 3. Physical media cleanup on delete_post (unreferenced removed; shared preserved; failed DB keeps file)
        # First delete the video post -> file removed
        del_ok = author.delete(f"/api/posts/{post_vid['id']}")
        self.assertEqual(del_ok.status_code, 200)
        self.assertFalse(vid_disk.exists(), "Unreferenced physical video should be deleted after post delete")

        # Shared file referenced by another DB record (e.g., verification_records.media_url) MUST be preserved
        p_shared = author.post(
            "/api/posts",
            data={
                "caption": "Post with shared PNG reference",
                "category_id": "cat-traffic",
                "location_id": "loc-mumbai",
            },
            files={"media": ("shared.png", _make_png_bytes((20, 120, 220)), "image/png")},
        )
        self.assertEqual(p_shared.status_code, 201)
        shared_post = p_shared.json()["post"]
        shared_url = shared_post["media"][0]["url"]
        shared_disk = settings.UPLOADS_DIR / Path(shared_post["media"][0]["file_path"]).name
        self.assertTrue(shared_disk.is_file())

        # Create a second post and reference the same image URL in verification_records
        p_other = author.post(
            "/api/posts",
            data={"caption": "Second post referencing evidence", "category_id": "cat-traffic", "location_id": "loc-mumbai"},
        )
        other_id = p_other.json()["post"]["id"]
        with db_session() as conn:
            conn.execute(
                """
                INSERT INTO verification_records (id, post_id, submitted_by, evidence_text, evidence_url, record_type, media_url, media_type)
                VALUES ('vr-shared-test', ?, ?, 'Shared image reference', '', 'evidence', ?, 'image')
                """,
                (other_id, shared_post["author"]["id"], shared_url),
            )

        self.assertEqual(author.delete(f"/api/posts/{shared_post['id']}").status_code, 200)
        self.assertTrue(shared_disk.is_file(), "Shared upload file must NOT be deleted while referenced elsewhere")
        # Clean up synthetic record & file cleanly
        with db_session() as conn:
            conn.execute("DELETE FROM verification_records WHERE id = 'vr-shared-test'")
        shared_disk.unlink(missing_ok=True)
        author.delete(f"/api/posts/{other_id}")

        # Failed DB transaction before commit must NOT delete physical files
        p_fail = author.post(
            "/api/posts",
            data={"caption": "Post rollback keeps disk file", "category_id": "cat-traffic", "location_id": "loc-mumbai"},
            files={"media": ("keep.png", _make_png_bytes((15, 180, 90)), "image/png")},
        )
        fail_post = p_fail.json()["post"]
        fail_disk = settings.UPLOADS_DIR / Path(fail_post["media"][0]["file_path"]).name
        with patch("app.routes_posts.safe_delete_upload_file") as mock_del, \
             patch("app.routes_posts.is_media_file_referenced", side_effect=sqlite3.OperationalError("simulated db fail")):
            r_fail = author.delete(f"/api/posts/{fail_post['id']}")
            self.assertEqual(r_fail.status_code, 500)
            mock_del.assert_not_called()
        self.assertTrue(fail_disk.is_file())

        # Cleanup failure (OSError on unlink) logs cleanly without corrupting post deletion
        with patch.object(Path, "unlink", side_effect=OSError("disk locked")):
            r_warn = author.delete(f"/api/posts/{fail_post['id']}")
            self.assertEqual(r_warn.status_code, 200)
        fail_disk.unlink(missing_ok=True)

        # Unsafe paths & symlinks are rejected cleanly without deleting anything outside UPLOADS_DIR
        outside_file = Path(_TMP_DIR.name) / "outside_secret.txt"
        outside_file.write_text("keep me", encoding="utf-8")
        for unsafe in [
            "../outside_secret.txt",
            "uploads/../outside_secret.txt",
            str(outside_file),
            "sub/file.png",
            "uploads\\bad.png",
            "",
        ]:
            self.assertFalse(safe_delete_upload_file(unsafe))
        with patch.object(Path, "is_symlink", return_value=True):
            self.assertFalse(safe_delete_upload_file("uploads/sym_target.png"))
        self.assertTrue(outside_file.is_file())

    def test_34_stage2_1_frontend_cache_deeplink_and_streaming_uploads(self):
        from starlette.datastructures import Headers, UploadFile
        from starlette.exceptions import HTTPException as StarletteHTTPException
        from app.utils import save_uploaded_media

        root = Path(__file__).resolve().parent.parent

        # 1. Static asset Cache-Control headers & versioned links in index.html
        r_index = self.client.get("/")
        self.assertEqual(r_index.status_code, 200)
        self.assertEqual(r_index.headers.get("cache-control"), "no-cache")
        self.assertIn("/static/js/app.js?v=stage2.1.1", r_index.text)
        self.assertIn("/static/css/styles.css?v=stage2.1.1", r_index.text)

        for asset in ["/static/js/app.js", "/static/js/pages.js", "/static/css/styles.css"]:
            r_asset = self.client.get(asset)
            self.assertEqual(r_asset.status_code, 200)
            self.assertEqual(r_asset.headers.get("cache-control"), "no-cache")
            etag = r_asset.headers.get("etag")
            self.assertTrue(etag)
            r_304 = self.client.get(asset, headers={"If-None-Match": etag})
            self.assertEqual(r_304.status_code, 304)

        r_vendor = self.client.get("/static/vendor/leaflet/leaflet.js")
        self.assertEqual(r_vendor.status_code, 200)
        self.assertEqual(r_vendor.headers.get("cache-control"), "public, max-age=86400")

        # 2. Backup dashboard uses real API field names (last_success_at / last_attempt_at / modified_at)
        pages_js = (root / "static" / "js" / "pages.js").read_text(encoding="utf-8")
        self.assertIn("bh.last_success_at || bh.last_attempt_at", pages_js)
        self.assertIn("b.modified_at || b.created_at", pages_js)

        # 3. Invalid post deep-link handling in app.js & components.js + 404 backend check
        app_js = (root / "static" / "js" / "app.js").read_text(encoding="utf-8")
        components_js = (root / "static" / "js" / "components.js").read_text(encoding="utf-8")
        self.assertIn("const opened = await openCommentsModal(param, state, route);", app_js)
        self.assertIn('window.history.replaceState({}, "", "#home")', app_js)
        self.assertIn("closeModal();\n    showToast(", components_js)
        self.assertEqual(self.client.get("/api/posts/nonexistent-deep-link-999").status_code, 404)

        # 4. Streaming upload limits & partial .tmp cleanup in save_uploaded_media
        class _ChunkedDummyUpload(UploadFile):
            def __init__(self, chunks: list[bytes], filename: str, content_type: str):
                super().__init__(
                    io.BytesIO(b""),
                    filename=filename,
                    headers=Headers({"content-type": content_type}),
                )
                self._chunks = list(chunks)
                self.reads = 0

            async def read(self, size: int = -1) -> bytes:
                self.reads += 1
                if not self._chunks:
                    return b""
                return self._chunks.pop(0)

        mp4_head = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isom" + b"\x00" * 40
        runner = asyncio.Runner()
        try:
            # Oversized video stops reading chunks mid-stream and leaves zero .upload.tmp files
            with patch.object(settings, "MAX_VIDEO_BYTES", 100):
                oversized_video = _ChunkedDummyUpload(
                    [mp4_head, b"A" * 80, b"B" * 80],
                    "too_big.mp4",
                    "video/mp4",
                )
                with self.assertRaises(StarletteHTTPException) as ctx:
                    runner.run(save_uploaded_media(oversized_video))
                self.assertEqual(ctx.exception.status_code, 400)
                self.assertIn("50 MB", ctx.exception.detail)
                self.assertLess(oversized_video.reads, 3, "Streaming limit must abort before reading trailing chunks")

            # Spoofed video stops at first chunk and leaves zero .upload.tmp files
            spoof_video = _ChunkedDummyUpload(
                [b"<html><script>alert(1)</script></html>" + b"\x00" * 16, b"Z" * 128],
                "spoof.mp4",
                "video/mp4",
            )
            with self.assertRaises(StarletteHTTPException) as ctx2:
                runner.run(save_uploaded_media(spoof_video))
            self.assertEqual(ctx2.exception.status_code, 400)
            self.assertEqual(spoof_video.reads, 1, "Invalid video signature must abort immediately")

            # Oversized image aborts before reading remaining chunks
            with patch.object(settings, "MAX_IMAGE_BYTES", 50):
                oversized_img = _ChunkedDummyUpload(
                    [b"\x89PNG\r\n\x1a\n" + b"0" * 30, b"1" * 40, b"2" * 40],
                    "big.png",
                    "image/png",
                )
                with self.assertRaises(StarletteHTTPException) as ctx3:
                    runner.run(save_uploaded_media(oversized_img))
                self.assertEqual(ctx3.exception.status_code, 400)
                self.assertLess(oversized_img.reads, 3)

            tmp_leftovers = list(settings.UPLOADS_DIR.glob("*.upload.tmp"))
            self.assertEqual(tmp_leftovers, [], f"Leftover temp upload files found: {tmp_leftovers}")
        finally:
            runner.close()

    def test_35_stage2_1_1_es_module_version_consistency(self):
        from urllib.parse import parse_qs, urlparse

        root = Path(__file__).resolve().parent.parent
        js_root = (root / "static" / "js").resolve()

        r_index = self.client.get("/")
        self.assertEqual(r_index.status_code, 200)
        html_disk = (root / "static" / "index.html").read_text(encoding="utf-8")
        self.assertEqual(r_index.text.replace("\r\n", "\n"), html_disk.replace("\r\n", "\n"))

        entry_js_m = re.search(r'<script\s+type="module"\s+src="(/static/js/app\.js\?v=([^"]+))"', r_index.text)
        self.assertIsNotNone(entry_js_m, "Missing versioned ES module entry script in index.html")
        entry_url, entry_version = entry_js_m.group(1), entry_js_m.group(2)
        self.assertEqual(entry_version, "stage2.1.1")

        entry_css_m = re.search(r'<link\s+rel="stylesheet"\s+href="/static/css/styles\.css\?v=([^"]+)"', r_index.text)
        self.assertIsNotNone(entry_css_m, "Missing versioned styles.css link in index.html")
        self.assertEqual(entry_css_m.group(1), entry_version)

        # Vendor Leaflet remains at its pinned library version
        self.assertIn("/static/vendor/leaflet/leaflet.js?v=1.9.4", r_index.text)
        self.assertIn("/static/vendor/leaflet/leaflet.css?v=1.9.4", r_index.text)

        # Match genuine ES module import/export specifiers and dynamic import() calls
        es_import_re = re.compile(
            r"""(?:^|;\s*)(?:import|export)\s+(?:[\s\S]*?\s+from\s+)?(["'])([^"']+)\1"""
            r"""|\bimport\s*\(\s*(["'])([^"']+)\3\s*\)""",
            re.MULTILINE,
        )

        versioned_urls: set[str] = {entry_url}
        js_files = sorted(js_root.rglob("*.js"))
        self.assertGreaterEqual(len(js_files), 5)

        for js_file in js_files:
            # Strip comments/template backtick literals to avoid false positives on unrelated text
            raw_src = js_file.read_text(encoding="utf-8")
            stripped_src = re.sub(r"`(?:\\.|[^`\\])*`|/\*[\s\S]*?\*/|//[^\n]*", "", raw_src)
            matches = es_import_re.findall(stripped_src)
            for _, static_spec, _, dyn_spec in matches:
                spec = static_spec or dyn_spec
                parsed = urlparse(spec)
                # Only validate internal relative or /static/js/ module imports
                if not (spec.startswith("./") or spec.startswith("../") or parsed.path.startswith("/static/js/")):
                    continue
                qs = parse_qs(parsed.query)
                self.assertEqual(
                    qs.get("v"),
                    [entry_version],
                    f"{js_file.name}: internal ES module import {spec!r} must carry ?v={entry_version}",
                )
                if parsed.path.startswith("/static/js/"):
                    target_path = (root / parsed.path.lstrip("/")).resolve()
                    req_url = spec
                else:
                    target_path = (js_file.parent / parsed.path).resolve()
                    rel_static = target_path.relative_to((root / "static").resolve()).as_posix()
                    req_url = f"/static/{rel_static}?v={entry_version}"

                self.assertTrue(target_path.is_relative_to(js_root), f"Import escapes static/js: {spec}")
                self.assertTrue(target_path.is_file(), f"Imported module target does not exist: {target_path}")
                versioned_urls.add(req_url)

        self.assertEqual(len(versioned_urls), len(js_files))

        for ver_url in sorted(versioned_urls):
            r_ok = self.client.get(ver_url)
            self.assertEqual(r_ok.status_code, 200, f"Failed fetching {ver_url}")
            self.assertEqual(r_ok.headers.get("cache-control"), "no-cache", f"Missing no-cache on {ver_url}")
            etag = r_ok.headers.get("etag")
            self.assertTrue(etag, f"Missing ETag on {ver_url}")
            r_304 = self.client.get(ver_url, headers={"If-None-Match": etag})
            self.assertEqual(r_304.status_code, 304, f"Expected 304 Not Modified on {ver_url}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
