import asyncio
import io
import os
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

import httpx
from PIL import Image

# Configure isolated temporary database & uploads directory before importing app
_TMP_DIR = tempfile.TemporaryDirectory()
os.environ["PRISM_DB_PATH"] = str(Path(_TMP_DIR.name) / "test_prism.db")
os.environ["PRISM_UPLOADS_DIR"] = str(Path(_TMP_DIR.name) / "uploads")
os.environ.setdefault("PRISM_ADMIN_PASSWORD", "TestAdmin!2026")

from app.config import Settings, settings  # noqa: E402
from app.database import init_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.security import rate_limiter  # noqa: E402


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
            with patch("app.routes_auth.send_email_or_log", return_value=True):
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

        # Events Around You
        ev_res = self.client.post("/api/events", json={"title": "Palghar Heritage Walk", "description": "Guided walk", "category_id": "cat-events", "location_id": "loc-palghar", "starts_at": "2026-12-28T08:00:00Z"})
        self.assertEqual(ev_res.status_code, 201)
        eid = ev_res.json()["event_id"]
        self.assertTrue(self.client.post(f"/api/events/{eid}/interested").json()["interested"])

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
