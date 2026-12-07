"""
Isolated Regression Test Suite for BikeFlow (Uses dedicated `bike_rental_test_db`)
Tests Auth (Staff scrypt + Passwordless Customer), No Eligibility Lock, Transactional Workflow,
Boundaries (1-24h), Idempotency, Custody Hold & Recovery, Mandatory 5m Service Timer,
Decimal Financials, ML Multi-Model + Fallback, and Local Frontend Assets.
"""
import os
import sys
import unittest
from datetime import datetime, timedelta
from decimal import Decimal

# MUST set isolated test database BEFORE importing app.db / app.main
os.environ["MYSQL_DATABASE"] = "bike_rental_test_db"
os.environ.setdefault("MYSQL_HOST", "localhost")
os.environ.setdefault("MYSQL_PORT", "3306")
os.environ.setdefault("MYSQL_USER", "root")
os.environ.setdefault("MYSQL_PASSWORD", "root")
os.environ["BIKEFLOW_ADMIN_USER"] = "admin"
os.environ["BIKEFLOW_ADMIN_PASSWORD"] = "TestOwner@2026"
os.environ["WEATHER_API_KEY"] = ""

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

from fastapi.testclient import TestClient
import app.db as db_mod
import app.main as main_mod
from train_models import seed_mysql


class BikeFlowRegressionSuite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        seed_mysql()
        cls.client_ctx = TestClient(main_mod.app)
        cls.client = cls.client_ctx.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client_ctx.__exit__(None, None, None)
        conn = db_mod.get_connection(use_db=False)
        try:
            with conn.cursor() as cur:
                cur.execute("DROP DATABASE IF EXISTS `bike_rental_test_db`;")
            conn.commit()
        finally:
            conn.close()

    def _staff_login(self, username="admin", password="TestOwner@2026"):
        r = self.client.post("/auth/staff-login", json={"username": username, "password": password})
        return r

    def _cust_login(self, name="Aarav Sharma", phone="9876543210"):
        r = self.client.post("/auth/customer-login", json={"name": name, "phone": phone})
        return r

    # ── 1. DB Config & Security Guard ──────────────────────────────────────
    def test_01_db_requires_explicit_password(self):
        orig = os.environ.get("MYSQL_PASSWORD")
        try:
            os.environ["MYSQL_PASSWORD"] = ""
            with self.assertRaises(RuntimeError):
                db_mod.require_db_config()
        finally:
            os.environ["MYSQL_PASSWORD"] = orig

    # ── 2. Staff Auth, Scrypt, HttpOnly Cookies, Rate Limiting & Logout ────
    def test_02_staff_auth_rbacs_rate_limit_and_logout(self):
        # Unauthenticated access blocked across staff endpoints
        for ep in ("/dashboard", "/financials/summary", "/users", "/vendors", "/maintenance/priority"):
            self.assertEqual(self.client.get(ep).status_code, 401, f"{ep} should require staff auth")

        # Valid login returns HttpOnly, SameSite=Lax cookie + token
        r = self._staff_login()
        self.assertEqual(r.status_code, 200)
        tok = r.json()["staff_token"]
        set_cookie = r.headers.get("set-cookie", "").lower()
        self.assertIn("bf_staff_session=", set_cookie)
        self.assertIn("httponly", set_cookie)
        self.assertIn("samesite=lax", set_cookie)

        # Authenticated check succeeds
        self.assertEqual(self.client.get("/auth/staff-me", headers={"X-Staff-Token": tok}).status_code, 200)

        # Logout revokes session cleanly
        self.assertEqual(self.client.post("/auth/staff-logout", headers={"X-Staff-Token": tok}).status_code, 200)
        self.assertEqual(self.client.get("/dashboard", headers={"X-Staff-Token": tok}).status_code, 401)

        # Verify default session has no short timeout (persistent far-future expiry)
        persist_r = self._staff_login()
        persist_tok = persist_r.json()["staff_token"]
        with db_mod.db_cursor() as cur:
            cur.execute("SELECT expires_at FROM auth_sessions WHERE token_hash = %s", (main_mod.hash_session_token(persist_tok),))
            exp_dt = cur.fetchone()["expires_at"]
        self.assertGreaterEqual(exp_dt.year, 2090)

        # Manual DB expiration still cleanly revokes session
        with db_mod.db_cursor(commit=True) as cur:
            cur.execute(
                "UPDATE auth_sessions SET expires_at = %s WHERE token_hash = %s",
                ((datetime.now() - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S"), main_mod.hash_session_token(persist_tok)),
            )
        self.assertEqual(self.client.get("/dashboard", headers={"X-Staff-Token": persist_tok}).status_code, 401)

        # Every seeded individual customer holds strictly at most 1 bike
        with db_mod.db_cursor() as cur:
            cur.execute(
                """SELECT user_id, COUNT(*) AS cnt FROM bookings
                   WHERE user_type = 'individual' AND status IN ('active', 'in_return', 'disputed')
                   GROUP BY user_id HAVING cnt > 1"""
            )
            self.assertEqual(len(cur.fetchall()), 0, "Seeded individual customers must only use 1 bike each")

        # Rate limiting blocks repeated invalid logins
        for _ in range(8):
            self._staff_login(username="rate_probe", password="wrong")
        r_lim = self._staff_login(username="rate_probe", password="wrong")
        self.assertEqual(r_lim.status_code, 429)

    # ── 3. Passwordless Customer Auth & Cross-User Isolation ───────────────
    def test_03_passwordless_customer_auth_and_isolation(self):
        # Signup & login strictly require Name + Phone (NO password)
        r_new = self.client.post("/auth/customer-signup", json={"name": "Meera Reddy", "phone": "+91 90000 12345", "preferred_role": "individual"})
        self.assertEqual(r_new.status_code, 200)
        tok_meera = r_new.json()["customer_token"]
        uid_meera = r_new.json()["user"]["user_id"]

        # Customer cannot call Owner endpoints
        self.assertEqual(self.client.get("/dashboard", headers={"X-Customer-Token": tok_meera}).status_code, 401)
        # Customer cannot fetch another customer's bookings
        self.assertEqual(self.client.get("/bookings/my?user_id=USR101", headers={"X-Customer-Token": tok_meera}).status_code, 403)
        self.assertEqual(self.client.get(f"/bookings/my?user_id={uid_meera}", headers={"X-Customer-Token": tok_meera}).status_code, 200)

        # Logout revokes customer token
        self.client.post("/auth/customer-logout", headers={"X-Customer-Token": tok_meera})
        self.assertEqual(self.client.get(f"/bookings/my?user_id={uid_meera}", headers={"X-Customer-Token": tok_meera}).status_code, 401)

    # ── 4. Removal of Community Lock + 1-Bike-Per-Individual Enforcement ──
    def test_04_no_community_lock_and_single_bike_individual(self):
        # USR101 already has 1 active seeded ride -> booking a 2nd bike as 'individual' MUST fail with HTTP 409!
        r_ind1 = self._cust_login("Aarav Sharma", "9876543210")
        self.assertEqual(r_ind1.status_code, 200)
        hdr_ind1 = {"X-Customer-Token": r_ind1.json()["customer_token"]}
        r_dup_ind = self.client.post("/bookings", headers=hdr_ind1, json={
            "user_id": "USR101", "user_type": "individual", "bike_type": "110cc", "booked_hours": 2,
        })
        self.assertEqual(r_dup_ind.status_code, 409)

        # Free individual rider USR102 (Priya Nair) CAN book 110cc_community with NO community lock!
        r_ind2 = self._cust_login("Priya Nair", "9811122334")
        self.assertEqual(r_ind2.status_code, 200)
        hdr_ind2 = {"X-Customer-Token": r_ind2.json()["customer_token"]}

        r_comm_bk = self.client.post("/bookings", headers=hdr_ind2, json={
            "user_id": "USR102",
            "user_type": "individual",
            "bike_type": "110cc_community",
            "booked_hours": 2,
        })
        self.assertEqual(r_comm_bk.status_code, 200, r_comm_bk.text)
        bk_c = r_comm_bk.json()["booking"]
        # Ensures safe rate fallback (28/hr * 2 = 56, NEVER free Rs.0!)
        self.assertEqual(bk_c["hourly_rate"], 28.0)
        self.assertEqual(bk_c["fare"], 56.0)

        # Multi-tier Group Booking under customer's name (2 in 110cc + 3 in 650cc = 5 bikes) + All-at-Once Return
        stf_hdr = {"X-Staff-Token": self._staff_login().json()["staff_token"]}
        grp_idem = "grp-idem-test-01"
        r_grp_multi = self.client.post("/bookings/group", headers=hdr_ind1, json={
            "user_id": "USR101",
            "user_type": "group",
            "items": [
                {"bike_type": "110cc", "quantity": 2},
                {"bike_type": "650cc", "quantity": 3},
            ],
            "booked_hours": 2,
            "idempotency_key": grp_idem,
        })
        self.assertEqual(r_grp_multi.status_code, 200, r_grp_multi.text)
        gd = r_grp_multi.json()
        self.assertEqual(gd["total_bikes"], 5)
        grp_id = gd["group_booking_id"]
        # 2 * (44*2) + 3 * (215*2) = 176 + 1290 = 1466.00
        self.assertEqual(gd["total_fare"], 1466.0)

        # Idempotent replay returns same 5-bike group order
        r_grp_replay = self.client.post("/bookings/group", headers=hdr_ind1, json={
            "user_id": "USR101",
            "user_type": "group",
            "items": [{"bike_type": "110cc", "quantity": 2}, {"bike_type": "650cc", "quantity": 3}],
            "booked_hours": 2,
            "idempotency_key": grp_idem,
        })
        self.assertEqual(r_grp_replay.status_code, 200)
        self.assertTrue(r_grp_replay.json().get("idempotent_replay"))
        self.assertEqual(r_grp_replay.json()["group_booking_id"], grp_id)

        # Partial single-bike return on a group child MUST fail with HTTP 409
        first_bk_id = gd["bookings"][0]["booking_id"]
        self.assertEqual(self.client.post(f"/bookings/{first_bk_id}/initiate-return", headers=hdr_ind1).status_code, 409)

        # Return ALL 5 group bikes together -> staff verifies all 5 at once with Rs.250 damage fee
        r_grp_ret = self.client.post(f"/bookings/group/{grp_id}/initiate-return", headers=hdr_ind1, json={"actual_hours": 2.0})
        self.assertEqual(r_grp_ret.status_code, 200, r_grp_ret.text)
        self.assertEqual(r_grp_ret.json()["bike_count"], 5)

        r_grp_ver = self.client.post(f"/bookings/group/{grp_id}/verify-return", headers=stf_hdr, json={"returned": True, "damage_cost": 250.0, "notes": "All 5 returned"})
        self.assertEqual(r_grp_ver.status_code, 200, r_grp_ver.text)
        self.assertEqual(r_grp_ver.json()["bike_count"], 5)
        self.assertEqual(r_grp_ver.json()["total_charge"], 1716.0)

        # Individual user can request a 110cc_community Monthly Pass too
        r_mp = self.client.post("/monthly-passes", headers=hdr_ind2, json={
            "user_id": "USR102",
            "user_type": "individual",
            "bike_type": "110cc_community",
        })
        self.assertEqual(r_mp.status_code, 200, r_mp.text)

    # ── 5. Booking Boundaries (1-24h), DB Stability on Error & Idempotency ─
    def test_05_booking_duration_boundaries_and_idempotency(self):
        r_new = self.client.post("/auth/customer-signup", json={"name": "Divya Bound", "phone": "9811199001", "preferred_role": "individual"})
        self.assertEqual(r_new.status_code, 200)
        uid = r_new.json()["user"]["user_id"]
        hdr = {"X-Customer-Token": r_new.json()["customer_token"]}

        with db_mod.db_cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM bookings")
            before_cnt = cur.fetchone()["cnt"]

        for bad_h in (0, -3, 0.5, 24.5, 48):
            rb = self.client.post("/bookings", headers=hdr, json={
                "user_id": uid, "user_type": "individual", "bike_type": "110cc", "booked_hours": bad_h
            })
            self.assertEqual(rb.status_code, 400, f"booked_hours={bad_h} must be rejected")

        with db_mod.db_cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM bookings")
            after_cnt = cur.fetchone()["cnt"]
        self.assertEqual(before_cnt, after_cnt, "Rejected bookings must leave DB completely unchanged")

        # Boundaries 1 accepted for individual + Idempotency Key prevents duplicate allocation
        idem = "test-idem-key-1001"
        r1 = self.client.post("/bookings", headers=hdr, json={
            "user_id": uid, "user_type": "individual", "bike_type": "110cc", "booked_hours": 1, "idempotency_key": idem
        })
        r2 = self.client.post("/bookings", headers=hdr, json={
            "user_id": uid, "user_type": "individual", "bike_type": "110cc", "booked_hours": 1, "idempotency_key": idem
        })
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertTrue(r2.json().get("idempotent_replay"))
        self.assertEqual(r1.json()["booking"]["booking_id"], r2.json()["booking"]["booking_id"])

        # Boundary 24h accepted via group ride for same user
        r24 = self.client.post("/bookings", headers=hdr, json={
            "user_id": uid, "user_type": "group", "bike_type": "110cc", "booked_hours": 24
        })
        self.assertEqual(r24.status_code, 200)

    # ── 6. Custody Hold & Recovery Workflow + Blocked Direct Return ─────────
    def test_06_custody_hold_recovery_and_no_direct_return(self):
        stf_hdr = {"X-Staff-Token": self._staff_login().json()["staff_token"]}
        r_cust = self.client.post("/auth/customer-signup", json={"name": "Karan Mehta", "phone": "9811199002", "preferred_role": "individual"})
        self.assertEqual(r_cust.status_code, 200)
        uid_k = r_cust.json()["user"]["user_id"]
        cust_hdr = {"X-Customer-Token": r_cust.json()["customer_token"]}

        rb = self.client.post("/bookings", headers=cust_hdr, json={
            "user_id": uid_k, "user_type": "individual", "bike_type": "125cc", "booked_hours": 2
        })
        self.assertEqual(rb.status_code, 200, rb.text)
        bk = rb.json()["booking"]
        bk_id, bike_id = bk["booking_id"], bk["bike_id"]

        # Direct bypass return blocked (HTTP 409)
        self.assertEqual(self.client.put(f"/bookings/{bk_id}/return", headers=stf_hdr).status_code, 409)

        # Customer initiates return
        ri = self.client.post(f"/bookings/{bk_id}/initiate-return", headers=cust_hdr, json={"actual_hours": 2.0})
        self.assertEqual(ri.status_code, 200)

        # Staff marks NOT physically returned -> bike must enter custody_hold (NOT maintenance!)
        rv_no = self.client.post(f"/bookings/{bk_id}/verify-return", headers=stf_hdr, json={"returned": False})
        self.assertEqual(rv_no.status_code, 200)
        self.assertEqual(rv_no.json()["bike_status"], "custody_hold")

        # Batch maintenance start-all MUST NOT touch custody_hold bikes
        rs_all = self.client.post("/maintenance/start-all", headers=stf_hdr)
        self.assertNotIn(bike_id, rs_all.json().get("bike_ids", []))
        self.assertEqual(self.client.post(f"/maintenance/start/{bike_id}", headers=stf_hdr).status_code, 409)

        # Staff recovers missing bike with Rs.350.25 damage cost
        r_rec = self.client.post(f"/bookings/{bk_id}/recover-missing", headers=stf_hdr, json={"damage_cost": 350.25, "notes": "Recovered at west hub"})
        self.assertEqual(r_rec.status_code, 200)
        self.assertTrue(r_rec.json()["recovered"])
        self.assertEqual(r_rec.json()["damage_fee"], 350.25)

    # ── 7. Maintenance 5-Min Timer Enforcement & Active Rental Protection ──
    def test_07_maintenance_timer_and_active_rental_guard(self):
        stf_hdr = {"X-Staff-Token": self._staff_login().json()["staff_token"]}

        # Active in_use bike cannot be sent to maintenance
        with db_mod.db_cursor() as cur:
            cur.execute("SELECT bike_id FROM bikes WHERE status = 'in_use' LIMIT 1")
            active_bid = cur.fetchone()["bike_id"]
        self.assertEqual(self.client.post(f"/maintenance/start/{active_bid}", headers=stf_hdr).status_code, 409)

        # Start maintenance on an eligible <50% bike and confirm it is unlocked & bookable after completion
        dash_before = self.client.get("/dashboard", headers=stf_hdr).json()
        mp = self.client.get("/maintenance/priority", headers=stf_hdr).json()
        crit_bike = mp["critical_below_50"][0]
        crit_bid, crit_tier = crit_bike["bike_id"], crit_bike["bike_type"]
        self.assertEqual(self.client.post(f"/maintenance/start/{crit_bid}", headers=stf_hdr).status_code, 200)

        # Completing before 300s MUST fail with HTTP 409
        r_early = self.client.post(f"/maintenance/complete/{crit_bid}", headers=stf_hdr)
        self.assertEqual(r_early.status_code, 409)

        # Backdate service_started_at past 300s -> completes cleanly and logs Rs.100
        with db_mod.db_cursor(commit=True) as cur:
            cur.execute("UPDATE bikes SET service_started_at = %s WHERE bike_id = %s", ((datetime.now() - timedelta(seconds=305)).strftime("%Y-%m-%d %H:%M:%S"), crit_bid))
        r_done = self.client.post(f"/maintenance/complete/{crit_bid}", headers=stf_hdr)
        self.assertEqual(r_done.status_code, 200)
        self.assertEqual(r_done.json()["service_cost"], 100.0)
        self.assertEqual(r_done.json()["new_score"], 100.0)

        # Verify serviced bike is removed from Locked (<50%) and set to available/needs_service=0
        dash_after = self.client.get("/dashboard", headers=stf_hdr).json()
        self.assertEqual(dash_before["below_50_bikes"] - dash_after["below_50_bikes"], 1)
        mp_after = self.client.get("/maintenance/priority", headers=stf_hdr).json()
        self.assertNotIn(crit_bid, [b["bike_id"] for b in mp_after["critical_below_50"]])
        bike_now = self.client.get(f"/bikes/{crit_bid}", headers=stf_hdr).json()
        self.assertEqual(bike_now["status"], "available")
        self.assertEqual(int(bike_now["needs_service"]), 0)
        self.assertEqual(float(bike_now["maintenance_score"]), 100.0)

        # Verify the newly serviced bike itself can be dispatched & booked again cleanly
        with db_mod.db_cursor(commit=True) as cur:
            cur.execute("SELECT bike_id FROM bikes WHERE bike_type = %s AND status = 'available' AND bike_id <> %s", (crit_tier, crit_bid))
            other_ids = [r["bike_id"] for r in cur.fetchall()]
            if other_ids:
                cur.execute(f"UPDATE bikes SET status = 'maintenance' WHERE bike_type = %s AND status = 'available' AND bike_id <> %s", (crit_tier, crit_bid))
        try:
            r_srv_bk = self.client.post("/auth/customer-signup", json={"name": "Service Rider", "phone": "9811199003", "preferred_role": "individual"})
            srv_uid = r_srv_bk.json()["user"]["user_id"]
            srv_hdr = {"X-Customer-Token": r_srv_bk.json()["customer_token"]}
            r_book = self.client.post("/bookings", headers=srv_hdr, json={
                "user_id": srv_uid, "user_type": "individual", "bike_type": crit_tier, "booked_hours": 1
            })
            self.assertEqual(r_book.status_code, 200, r_book.text)
            self.assertEqual(r_book.json()["booking"]["bike_id"], crit_bid)
        finally:
            with db_mod.db_cursor(commit=True) as cur:
                if other_ids:
                    cur.execute(f"UPDATE bikes SET status = 'available' WHERE bike_id IN ({','.join(['%s']*len(other_ids))})", tuple(other_ids))

    # ── 8. Decimal Financials, Separate Pending Estimates & Overpayment Guard
    def test_08_financial_separation_decimal_and_vendor_payouts(self):
        stf_hdr = {"X-Staff-Token": self._staff_login().json()["staff_token"]}

        # Dashboard polling must be strictly read-only (zero ledger row growth)
        with db_mod.db_cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM financial_ledger")
            cnt_before = cur.fetchone()["cnt"]
        dash = self.client.get("/dashboard", headers=stf_hdr).json()
        self.assertGreater(dash["estimated_pending_total"], 0)
        with db_mod.db_cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM financial_ledger")
            cnt_after = cur.fetchone()["cnt"]
        self.assertEqual(cnt_before, cnt_after, "GET /dashboard must not mutate financial_ledger")

        # Vendor balance overpayment rejected cleanly
        vlist = self.client.get("/vendors", headers=stf_hdr).json()
        v = vlist[0]
        over_amt = round(v["amount_left"] + 500.0, 2)
        self.assertEqual(self.client.post(f"/vendors/{v['vendor_id']}/payout", headers=stf_hdr, json={"amount": over_amt}).status_code, 400)
        self.assertEqual(self.client.post(f"/vendors/{v['vendor_id']}/payout", headers=stf_hdr, json={"amount": -100}).status_code, 400)

        # Exact decimal payout + idempotency
        r_pay1 = self.client.post(f"/vendors/{v['vendor_id']}/payout", headers=stf_hdr, json={"amount": 1234.56, "idempotency_key": "vp-unique-1"})
        r_pay2 = self.client.post(f"/vendors/{v['vendor_id']}/payout", headers=stf_hdr, json={"amount": 1234.56, "idempotency_key": "vp-unique-1"})
        self.assertEqual(r_pay1.status_code, 200)
        self.assertEqual(r_pay2.status_code, 200)
        self.assertTrue(r_pay2.json().get("idempotent_replay"))

    # ── 9. ML Multi-Model Forecast, Fallback & Local Chart Assets ─────────
    def test_09_ml_metrics_fallback_and_local_charts(self):
        stf_hdr = {"X-Staff-Token": self._staff_login().json()["staff_token"]}
        m = self.client.get("/models/metrics", headers=stf_hdr).json()
        self.assertIn("chronological_future_test", m["demand_forecasting"])
        self.assertGreater(m["demand_forecasting"]["ensemble"]["r2"], 0.90)

        for off in (0, 1, 2):
            rp = self.client.get(f"/demand/predict?day_offset={off}&hours_ahead=24", headers=stf_hdr)
            self.assertEqual(rp.status_code, 200)
            row0 = rp.json()[0]
            self.assertIn("predicted_rf", row0)
            self.assertIn("predicted_hgb", row0)
            self.assertIn("predicted_et", row0)
            self.assertIn("Reference Weather", row0["weather"]["source"])

        # Model missing fallback test
        orig_mdl = main_mod.demand_model
        try:
            main_mod.demand_model = None
            r_fb = self.client.get("/demand/predict?hours_ahead=6", headers=stf_hdr)
            self.assertEqual(r_fb.status_code, 200)
            self.assertEqual(len(r_fb.json()), 6)
        finally:
            main_mod.demand_model = orig_mdl

        # Verify local JS Chart library & interactive canvas portals served offline cleanly
        chart_js = os.path.join(BASE_DIR, "frontend", "vendor", "chart.umd.min.js")
        self.assertTrue(os.path.exists(chart_js))
        with open(os.path.join(BASE_DIR, "frontend", "dashboard.html"), encoding="utf-8") as f:
            dash_html = f.read()
        with open(os.path.join(BASE_DIR, "frontend", "dashboard.js"), encoding="utf-8") as f:
            dash_js = f.read()
        with open(os.path.join(BASE_DIR, "frontend", "customer.html"), encoding="utf-8") as f:
            cust_html = f.read()
        with open(os.path.join(BASE_DIR, "frontend", "customer.js"), encoding="utf-8") as f:
            cust_js = f.read()
        self.assertIn('src="vendor/chart.umd.min.js"', dash_html)
        self.assertIn('src="dashboard.js"', dash_html)
        self.assertIn('src="customer.js"', cust_html)
        self.assertNotIn("<script>", dash_html)
        self.assertNotIn("<script>", cust_html)
        self.assertNotIn("cdn.jsdelivr.net", dash_html)
        self.assertIn("closeStaffLoginOverlay", dash_html + dash_js)
        self.assertIn("nav-bookings-btn", dash_html)
        self.assertIn("stacked: false", dash_js)
        self.assertIn("/bookings/group", cust_js)
        self.assertNotIn('type="password"', cust_html)
        self.assertEqual(self.client.get("/portal/dashboard.html").status_code, 200)
        self.assertEqual(self.client.get("/portal/dashboard.js").status_code, 200)
        self.assertEqual(self.client.get("/portal/customer.html").status_code, 200)
        self.assertEqual(self.client.get("/portal/customer.js").status_code, 200)
        self.assertEqual(self.client.get("/staff").status_code, 200)
        self.assertEqual(self.client.get("/dashboard.js").status_code, 200)
        self.assertEqual(self.client.get("/customer").status_code, 200)
        self.assertEqual(self.client.get("/customer.js").status_code, 200)

    # ── 10. Vercel Serverless Readiness, /health & Graceful 503 DB Guard ────
    def test_10_vercel_health_and_graceful_db_guard(self):
        # 1. /health reports connected DB & compact models
        rh = self.client.get("/health")
        self.assertEqual(rh.status_code, 200)
        hd = rh.json()
        self.assertEqual(hd["status"], "ok")
        self.assertTrue(hd["db_connected"])
        self.assertEqual(hd["fleet_size"], 2000)

        # 2. Browser Accept: text/html on / serves Customer Portal HTML while default / stays JSON
        r_html = self.client.get("/", headers={"Accept": "text/html,application/xhtml+xml"})
        self.assertEqual(r_html.status_code, 200)
        self.assertIn("text/html", r_html.headers.get("content-type", ""))
        r_json = self.client.get("/")
        self.assertEqual(r_json.status_code, 200)
        self.assertEqual(r_json.json()["fleet_size"], 2000)

        # 3. MYSQL_URL / DATABASE_URL parsing with SSL flag
        orig_url = os.environ.get("MYSQL_URL")
        try:
            os.environ["MYSQL_URL"] = "mysql://clouduser:s%40cret@db.aivencloud.com:25060/defaultdb?ssl-mode=REQUIRED"
            parsed = db_mod._parse_db_url()
            self.assertEqual(parsed["host"], "db.aivencloud.com")
            self.assertEqual(parsed["port"], "25060")
            self.assertEqual(parsed["user"], "clouduser")
            self.assertEqual(parsed["password"], "s@cret")
            self.assertEqual(parsed["database"], "defaultdb")
            self.assertTrue(parsed["ssl"])
        finally:
            if orig_url is None:
                os.environ.pop("MYSQL_URL", None)
            else:
                os.environ["MYSQL_URL"] = orig_url

        # 4. Simulated Vercel boot without MySQL env vars stays alive (200 HTML/health, 503 JSON on DB routes)
        orig_pw = os.environ.get("MYSQL_PASSWORD")
        orig_vercel = main_mod.IS_VERCEL
        orig_boot = main_mod._runtime_bootstrapped
        try:
            os.environ["MYSQL_PASSWORD"] = ""
            main_mod.IS_VERCEL = True
            main_mod._runtime_bootstrapped = False
            with TestClient(main_mod.app) as vclient:
                self.assertEqual(vclient.get("/", headers={"Accept": "text/html"}).status_code, 200)
                self.assertEqual(vclient.get("/customer").status_code, 200)
                self.assertEqual(vclient.get("/staff").status_code, 200)
                vh = vclient.get("/health").json()
                self.assertEqual(vh["status"], "degraded")
                self.assertFalse(vh["db_configured"])
                rp = vclient.get("/pricing")
                self.assertEqual(rp.status_code, 503)
                self.assertTrue(rp.json().get("setup_required"))
        finally:
            os.environ["MYSQL_PASSWORD"] = orig_pw
            main_mod.IS_VERCEL = orig_vercel
            main_mod._runtime_bootstrapped = orig_boot

        # 5. Chrome Private Network Access preflight + root index.html check
        r_pna = self.client.options(
            "/auth/staff-me",
            headers={
                "Origin": "https://bikeflow-demo.vercel.app",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Private-Network": "true",
            },
        )
        self.assertEqual(r_pna.status_code, 200)
        self.assertEqual(r_pna.headers.get("access-control-allow-private-network"), "true")
        self.assertEqual(r_pna.headers.get("access-control-allow-origin"), "https://bikeflow-demo.vercel.app")

        root_idx = os.path.join(os.path.dirname(BASE_DIR), "index.html")
        self.assertTrue(os.path.exists(root_idx))
        with open(root_idx, encoding="utf-8") as f:
            self.assertIn("bike_rental_mysql/frontend/dashboard.html", f.read())


if __name__ == "__main__":
    unittest.main(verbosity=2)
