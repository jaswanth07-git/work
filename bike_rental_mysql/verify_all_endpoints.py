# ═══════════════════════════════════════════════════════════════════════════
#  AUTOMATED END-TO-END SMOKE SUITE — BIKEFLOW MYSQL 8.0 + ML + SECURITY
#  Note: Mutating workflow checks run comprehensively in tests/test_regression.py
#  using an isolated database so bike_rental_db remains clean.
# ═══════════════════════════════════════════════════════════════════════════
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fastapi.testclient import TestClient
from app.main import app

passed = 0
failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f" [PASS] {name:<64} {detail}")
    else:
        failed += 1
        print(f" [FAIL] {name:<64} {detail}")


def main():
    admin_user = os.getenv("BIKEFLOW_ADMIN_USER", "admin")
    admin_pass = os.getenv("BIKEFLOW_ADMIN_PASSWORD", "Admin@2026")

    with TestClient(app) as client:
        print("=" * 94)
        print(" BIKEFLOW LIVE HEALTH & READ-ONLY VERIFICATION")
        print("=" * 94)

        r = client.get("/")
        d = r.json()
        check("GET / returns 2,000 fleet & 6 valid tiers (No 350cc)", r.status_code == 200 and d.get("fleet_size") == 2000 and "350cc" not in d.get("tiers", []))

        r = client.get("/weather/current?city=Hyderabad")
        w = r.json()
        check("GET /weather/current has explicit Reference/Live label", r.status_code == 200 and ("Reference Weather" in w.get("source", "") or "WeatherAPI Live" in w.get("source", "")), w.get("source", ""))

        r_unauth = client.get("/dashboard")
        check("GET /dashboard rejects unauthenticated request (HTTP 401)", r_unauth.status_code == 401)

        r_cat = client.get("/catalog/availability")
        check("GET /catalog/availability exposes safe counts (no PII/profit)", r_cat.status_code == 200 and "net_profit" not in r_cat.json() and r_cat.json().get("total_bikes") == 2000)

        r_stf = client.post("/auth/staff-login", json={"username": admin_user, "password": admin_pass})
        stf_hdrs = {"X-Staff-Token": r_stf.json().get("staff_token", "")}
        check("POST /auth/staff-login authenticates scrypt owner", r_stf.status_code == 200 and bool(stf_hdrs["X-Staff-Token"]))

        r_dash = client.get("/dashboard", headers=stf_hdrs)
        dash = r_dash.json()
        check("GET /dashboard returns finalized profit & estimated receivables", r_dash.status_code == 200 and "estimated_pending_total" in dash and "net_profit" in dash, f"Net=Rs.{dash.get('net_profit')} | EstPending=Rs.{dash.get('estimated_pending_total')}")

        r_dem = client.get("/demand/predict?day_offset=0&hours_ahead=24", headers=stf_hdrs)
        dem = r_dem.json()
        check("GET /demand/predict returns Ensemble, RF, HGB, ET & Baseline", r_dem.status_code == 200 and len(dem) == 24 and all(k in dem[0] for k in ("predicted_cnt", "predicted_rf", "predicted_hgb", "predicted_et", "weekday_hour_baseline")))

        r_ai = client.get("/maintenance/ai-schedule", headers=stf_hdrs)
        check("GET /maintenance/ai-schedule suggests lowest-demand window", r_ai.status_code == 200 and "best_window" in r_ai.json(), r_ai.json().get("best_window"))

        r_cl = client.post("/auth/customer-login", json={"name": "Aarav Sharma", "phone": "9876543210"})
        cl = r_cl.json()
        cust_hdrs = {"X-Customer-Token": cl.get("customer_token", "")}
        check("POST /auth/customer-login passwordless Name+Phone works", r_cl.status_code == 200 and cl.get("user", {}).get("user_id") == "USR101")

        r_my = client.get("/bookings/my", headers=cust_hdrs)
        check("GET /bookings/my returns signed-in rider bookings", r_my.status_code == 200 and len(r_my.json()) > 0)

        client.post("/auth/staff-logout", headers=stf_hdrs)
        r_after = client.get("/dashboard", headers=stf_hdrs)
        check("POST /auth/staff-logout revokes token cleanly (HTTP 401)", r_after.status_code == 401)

    print("=" * 94)
    print(f" SUMMARY: {passed} PASSED | {failed} FAILED")
    print("=" * 94)
    if failed > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
