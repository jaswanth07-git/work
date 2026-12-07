# ═══════════════════════════════════════════════════════════════════════════
#  BIKEFLOW — FASTAPI + MYSQL 8.0 BACKEND (HARDENED PRODUCTION EDITION)
#  - Scrypt Staff Auth + HttpOnly/SameSite Sessions + Rate Limiting + Logout
#  - Passwordless Customer Name+Phone Auth (Per User Req) + No Tier Eligibility Locks
#  - Strict Transactional Dispatch (FOR UPDATE), Idempotency Keys, 1-24h Bounds
#  - Missing Bike Custody Hold & Recovery Workflow + Mandatory 5-Min Service Timer
#  - Decimal Financial Accounting + Finalized vs Estimated Separation
#  - Full Multi-Model ML Ensemble + Chronological Metrics + Offline Local Charts
# ═══════════════════════════════════════════════════════════════════════════

import os
import json
import math
import hmac
import hashlib
import secrets
import threading
import uuid
import logging
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime, timedelta, timezone
from typing import Optional

import joblib
import httpx
import pandas as pd
import pymysql
from fastapi import FastAPI, HTTPException, Query, Depends, Request, Response, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from dotenv import load_dotenv

from app.db import db_cursor, serialize_row, serialize_rows, to_decimal, require_db_config, get_connection, MONEY_QUANT

INDIA_TIMEZONE = timezone(timedelta(hours=5, minutes=30))


def india_now():
    return datetime.now(INDIA_TIMEZONE).replace(tzinfo=None)


BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(BASE_DIR, ".env"))

logger = logging.getLogger(__name__)
IS_VERCEL = bool(os.getenv("VERCEL") or os.getenv("VERCEL_ENV"))
MDL_DIR = os.path.join(BASE_DIR, "models")
WEATHER_API_KEY = os.getenv("WEATHER_API_KEY", "").strip()
WEATHER_URL = "https://api.weatherapi.com/v1/current.json"
SESSION_TTL_HOURS = max(1, int(os.getenv("BIKEFLOW_SESSION_TTL_HOURS", "12")))
SERVICE_DURATION_SEC = 300
FLEET_SCALE = 1.65

# ── Load Trained ML Models Safely with Verified Fallback ──────────────────
def _safe_joblib_load(filename: str, fallback=None):
    path = os.path.join(MDL_DIR, filename)
    if os.path.exists(path):
        try:
            return joblib.load(path)
        except Exception as exc:
            logger.warning("Failed loading %s (%s); using fallback", filename, exc)
    return fallback


_load_heavy_ensemble = (not IS_VERCEL) or (os.getenv("BIKEFLOW_LOAD_FULL_ENSEMBLE", "").strip() == "1")
demand_hgb = _safe_joblib_load("demand_hgb.pkl")
demand_model = _safe_joblib_load("demand_model.pkl", fallback=demand_hgb) if _load_heavy_ensemble else demand_hgb
if demand_hgb is None:
    demand_hgb = demand_model
demand_rf = _safe_joblib_load("demand_rf.pkl", fallback=demand_model) if _load_heavy_ensemble else demand_model
demand_et = _safe_joblib_load("demand_et.pkl", fallback=demand_model) if _load_heavy_ensemble else demand_model
casual_model = _safe_joblib_load("casual_model.pkl", fallback=demand_hgb)
reg_model = _safe_joblib_load("registered_model.pkl", fallback=demand_hgb)
demand_lr = _safe_joblib_load("demand_lr_model.pkl")
demand_scaler = _safe_joblib_load("demand_scaler.pkl")
demand_features = _safe_joblib_load("demand_features.pkl", fallback=[
    "season", "yr", "hr", "holiday", "weekday", "workingday",
    "weathersit", "temp", "hum", "hour_sin", "hour_cos",
    "rush_hour", "workday_rush", "peak_commute", "comfortable_temp",
    "is_weekend", "temp_sq", "temp_hum_ratio", "slot_code",
    "bergen_avg_dur_min", "bergen_trip_share",
])

wear_model = _safe_joblib_load("wear_predictor.pkl")
svc_clf = _safe_joblib_load("service_classifier.pkl")
wear_features = _safe_joblib_load("wear_features.pkl", fallback=[
    "ride_hours", "engine_cc", "total_hours_before", "consecutive_rides", "condition_before"
])

_bergen_path = os.path.join(MDL_DIR, "bergen_hourly_profile.json")
BERGEN_PROFILE = json.load(open(_bergen_path, "r", encoding="utf-8")).get("hourly_profiles", {}) if os.path.exists(_bergen_path) else {}

_metrics_path = os.path.join(MDL_DIR, "model_metrics.json")
MODEL_METRICS = json.load(open(_metrics_path, "r", encoding="utf-8")) if os.path.exists(_metrics_path) else {}

_baseline_path = os.path.join(MDL_DIR, "baseline_weekday_hour.json")
BASELINE_PROFILE = json.load(open(_baseline_path, "r", encoding="utf-8")) if os.path.exists(_baseline_path) else {"global_mean": 189.0, "lookup": {}}

WEATHER_CODE_MAP = {
    1000: 1, 1003: 1, 1006: 2, 1009: 2, 1030: 2,
    1063: 3, 1180: 3, 1183: 3, 1186: 4, 1189: 4, 1192: 4, 1195: 4, 1273: 4,
}


# ── Auth, Scrypt Hashing & Session Security Helpers ───────────────────────
def hash_scrypt_password(password: str, salt_hex: Optional[str] = None) -> tuple[str, str]:
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return salt.hex(), digest.hex()


def verify_scrypt_password(password: str, salt_hex: str, expected_hash_hex: str) -> bool:
    try:
        _, candidate = hash_scrypt_password(password, salt_hex=salt_hex)
        return hmac.compare_digest(candidate, expected_hash_hex)
    except Exception:
        return False


def hash_session_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def enforce_rate_limit(rate_key: str, max_attempts: int = 10, window_minutes: int = 5):
    now = datetime.now()
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT attempts, window_start FROM login_rate_limits WHERE rate_key = %s FOR UPDATE", (rate_key,))
        row = cur.fetchone()
        if row:
            elapsed = (now - row["window_start"]).total_seconds()
            if elapsed < window_minutes * 60:
                if int(row["attempts"]) >= max_attempts:
                    retry_sec = int(window_minutes * 60 - elapsed)
                    raise HTTPException(429, f"Too many login attempts. Try again in {max(1, retry_sec)} seconds.")
                cur.execute("UPDATE login_rate_limits SET attempts = attempts + 1 WHERE rate_key = %s", (rate_key,))
            else:
                cur.execute("UPDATE login_rate_limits SET attempts = 1, window_start = %s WHERE rate_key = %s", (now, rate_key))
        else:
            cur.execute("INSERT INTO login_rate_limits (rate_key, attempts, window_start) VALUES (%s, 1, %s)", (rate_key, now))


def clear_rate_limit(cur, rate_key: str):
    cur.execute("DELETE FROM login_rate_limits WHERE rate_key = %s", (rate_key,))


def create_db_session(cur, actor_type: str, actor_id: str, role: str) -> str:
    raw_token = secrets.token_urlsafe(32)
    tok_hash = hash_session_token(raw_token)
    # Persistent session without automatic timeout (only ends on manual Sign Out or explicit DB revocation)
    expires_at = "2099-12-31 23:59:59"
    cur.execute(
        """INSERT INTO auth_sessions (token_hash, actor_type, actor_id, role, expires_at, revoked)
           VALUES (%s, %s, %s, %s, %s, 0)""",
        (tok_hash, actor_type, actor_id, role, expires_at),
    )
    return raw_token


def _extract_token(request: Request, actor_type: str, auth_header: Optional[str]) -> Optional[str]:
    if actor_type == "staff":
        tok = request.headers.get("X-Staff-Token") or request.cookies.get("bf_staff_session")
    else:
        tok = request.headers.get("X-Customer-Token") or request.cookies.get("bf_customer_session")
    if not tok and auth_header and auth_header.lower().startswith("bearer "):
        tok = auth_header[7:].strip()
    return tok.strip() if tok else None


def _resolve_session(token: Optional[str], expected_actor_type: Optional[str] = None) -> Optional[dict]:
    if not token:
        return None
    tok_hash = hash_session_token(token)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db_cursor() as cur:
        cur.execute(
            """SELECT actor_type, actor_id, role, expires_at, revoked
               FROM auth_sessions
               WHERE token_hash = %s AND revoked = 0 AND expires_at > %s""",
            (tok_hash, now_str),
        )
        sess = cur.fetchone()
    if not sess:
        return None
    if expected_actor_type and sess["actor_type"] != expected_actor_type:
        return None
    return {**sess, "token_hash": tok_hash}


def require_staff(
    request: Request,
    authorization: Optional[str] = Header(None),
) -> dict:
    token = _extract_token(request, "staff", authorization)
    sess = _resolve_session(token, expected_actor_type="staff")
    if not sess or sess["role"] not in ("owner", "staff"):
        raise HTTPException(401, "Staff authentication required. Please log in to Owner Console.")
    with db_cursor() as cur:
        cur.execute(
            "SELECT staff_id, username, full_name, role, is_active FROM staff_users WHERE staff_id = %s",
            (sess["actor_id"],),
        )
        stf = cur.fetchone()
    if not stf or not stf["is_active"]:
        raise HTTPException(401, "Staff account inactive or session invalid.")
    return {**stf, "token_hash": sess["token_hash"], "actor_type": "staff"}


def require_customer_or_staff(
    request: Request,
    authorization: Optional[str] = Header(None),
) -> dict:
    # Prefer explicit customer token/session first so concurrent localhost portals stay isolated
    cust_tok = _extract_token(request, "customer", authorization)
    if cust_tok:
        sess = _resolve_session(cust_tok, expected_actor_type="customer")
        if sess:
            return sess

    stf_tok = _extract_token(request, "staff", authorization)
    if stf_tok:
        stf_sess = _resolve_session(stf_tok, expected_actor_type="staff")
        if stf_sess:
            return {"actor_type": "staff", "actor_id": stf_sess["actor_id"], "role": stf_sess["role"], "token_hash": stf_sess["token_hash"]}
    raise HTTPException(401, "Please sign in with your Name & Phone Number first.")


# ── Utility & ML Feature Helpers ──────────────────────────────────────────
def get_slot_code(h: int) -> int:
    if 6 <= h <= 11:
        return 0
    if 12 <= h <= 16:
        return 1
    if 17 <= h <= 21:
        return 2
    return 3


def get_slot_name(h: int) -> str:
    if 6 <= h <= 11:
        return "Morning (06:00-11:59)"
    if 12 <= h <= 16:
        return "Afternoon (12:00-16:59)"
    if 17 <= h <= 21:
        return "Evening (17:00-21:59)"
    return "Night (22:00-05:59)"


def normalize_phone(p: str) -> str:
    digits = "".join(ch for ch in (p or "") if ch.isdigit())
    return digits[-10:] if len(digits) >= 10 else digits


def resolve_tier_rate(tier: dict, requested_user_type: str) -> Decimal:
    """Resolve effective hourly rate cleanly using Decimal with zero eligibility lock fallback."""
    col = {"individual": "individual_rate", "group": "group_rate", "community": "community_rate"}[requested_user_type]
    rate = to_decimal(tier[col])
    if rate <= Decimal("0.00"):
        comm_rate = to_decimal(tier["community_rate"])
        ind_rate = to_decimal(tier["individual_rate"])
        rate = comm_rate if comm_rate > Decimal("0.00") else ind_rate
    surge = to_decimal(tier["surge_multiplier"])
    return (rate * surge).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def estimate_ride_wear(ride_hrs: float, engine_cc: int, total_hours_before: float, consec: int, cond_start: float) -> float:
    """Shared ML + continuous-usage wear estimator reused by Active Bookings & Return Settlement."""
    fatigue_mult = 1.0 + (0.48 * max(0, consec - 1)) + (0.45 if ride_hrs > 4.0 else 0.0)
    base_rate = 0.58 if engine_cc >= 440 else 0.42
    rule_drop = ride_hrs * base_rate * fatigue_mult
    if wear_model is not None:
        feat_df = pd.DataFrame([{
            "ride_hours": ride_hrs,
            "engine_cc": engine_cc,
            "total_hours_before": total_hours_before,
            "consecutive_rides": consec,
            "condition_before": cond_start,
        }])[wear_features]
        ml_drop = float(wear_model.predict(feat_df)[0])
        return round(max(0.15, (0.5 * ml_drop + 0.5 * rule_drop)), 2)
    return round(max(0.15, rule_drop), 2)


def _predict_baseline(is_workingday: int, hr: int) -> int:
    key = f"{is_workingday}_{hr}"
    raw = BASELINE_PROFILE.get("lookup", {}).get(key, BASELINE_PROFILE.get("global_mean", 189.0))
    return max(10, int(round(float(raw) * FLEET_SCALE)))


def finalize_bike_settlement(cur, bk, bike, actual_hrs: float, damage_cost: Decimal, notes: str = "") -> dict:
    """Decimal-exact transactional settlement used when Staff verifies physical return or recovery."""
    is_pass_booking = bool(bk.get("monthly_pass_id"))
    now = india_now() if is_pass_booking else datetime.now()
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    today_str = now.strftime("%Y-%m-%d")

    booked_hrs_dec = to_decimal(bk["booked_hours"])
    actual_hrs_dec = to_decimal(actual_hrs)
    hr_rate_dec = to_decimal(bk["hourly_rate"])
    fine_rate_dec = to_decimal(bk["fine_per_hour"])
    base_fare_dec = to_decimal(bk["fare"])

    if is_pass_booking:
        returned_at = bk.get("return_time") or now
        due_at = bk["due_time"]
        extra_secs = max(0.0, (returned_at - due_at).total_seconds())
        extra_hrs_dec = to_decimal(extra_secs / 3600.0)
        base_fare_dec = Decimal("0.00")
        extra_fare_dec = Decimal("0.00")
        fine_dec = (extra_hrs_dec * fine_rate_dec).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    else:
        extra_hrs_dec = max(Decimal("0.00"), actual_hrs_dec - booked_hrs_dec)
        extra_fare_dec = (extra_hrs_dec * hr_rate_dec).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        fine_dec = (extra_hrs_dec * fine_rate_dec).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

    dmg_dec = max(Decimal("0.00"), to_decimal(damage_cost))
    total_charge_dec = (base_fare_dec + extra_fare_dec + fine_dec + dmg_dec).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

    cur_cond = float(bike["maintenance_score"])
    consec = int(bike["consecutive_rides"])
    final_drop = estimate_ride_wear(float(actual_hrs_dec), int(bike["engine_cc"]), float(bike["total_hours"]), consec, cur_cond)

    new_cond = round(max(0.0, cur_cond - final_drop), 2)
    ml_crit = 0
    if svc_clf is not None:
        ml_crit = int(svc_clf.predict(pd.DataFrame([{
            "ride_hours": float(actual_hrs_dec),
            "engine_cc": int(bike["engine_cc"]),
            "total_hours_before": float(bike["total_hours"]) + float(actual_hrs_dec),
            "consecutive_rides": consec,
            "condition_before": new_cond,
        }])[wear_features])[0])
    needs_svc = 1 if (new_cond < 50.0 or (ml_crit == 1 and new_cond < 52.0)) else 0
    next_status = "maintenance" if needs_svc == 1 else "available"

    cur.execute(
        """UPDATE bikes
           SET status = %s,
               maintenance_score = %s,
               predicted_score = %s,
               needs_service = %s,
               total_rides = total_rides + 1,
               total_hours = total_hours + %s,
               last_ride_end = %s,
               current_booking_id = NULL
           WHERE bike_id = %s""",
        (next_status, new_cond, new_cond, needs_svc, actual_hrs_dec, now_str, bike["bike_id"]),
    )
    cur.execute(
        """UPDATE bookings
           SET actual_hours = %s, fine = %s, damage_fee = %s, total_charge = %s,
               condition_at_end = %s, return_time = COALESCE(return_time, %s),
               inspection_notes = %s, status = 'completed'
           WHERE booking_id = %s""",
        (actual_hrs_dec, fine_dec, dmg_dec, total_charge_dec, new_cond, now_str, notes or "Physically inspected & verified", bk["booking_id"]),
    )

    ride_rev_dec = (base_fare_dec + extra_fare_dec).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    if ride_rev_dec > Decimal("0.00"):
        cur.execute(
            """INSERT IGNORE INTO financial_ledger (entry_type, category, sub_category, reference_id, vendor_id, amount, description, entry_date)
               VALUES ('revenue','Ride Revenue',%s,%s,%s,%s,%s,%s)""",
            (bk["bike_type"], f"RIDE-{bk['booking_id']}", bike["vendor_id"], ride_rev_dec, f"Rental ride by {bk['user_name']} ({bk['number_plate']})", today_str),
        )
    if fine_dec > Decimal("0.00"):
        f_desc = f"Settled late return fine ({extra_hrs_dec:.2f} hrs overdue) for {bk['number_plate']}"
        cur.execute(
            """INSERT INTO financial_ledger (entry_type, category, sub_category, reference_id, vendor_id, amount, description, entry_date)
               VALUES ('revenue','Late Fines','Overdue Penalty',%s,%s,%s,%s,%s)
               ON DUPLICATE KEY UPDATE amount = VALUES(amount), description = VALUES(description)""",
            (f"LATEFINE-{bk['booking_id']}", bike["vendor_id"], fine_dec, f_desc, today_str),
        )
    if dmg_dec > Decimal("0.00"):
        cur.execute(
            """INSERT IGNORE INTO financial_ledger (entry_type, category, sub_category, reference_id, vendor_id, amount, description, entry_date)
               VALUES ('revenue','Damage Compensation','Inspection Damage Fee',%s,%s,%s,%s,%s)""",
            (f"DMG-{bk['booking_id']}", bike["vendor_id"], dmg_dec, f"Customer damage recovery for {bk['number_plate']} ({notes or 'Inspection'})", today_str),
        )

    return {
        "booking_id": bk["booking_id"],
        "bike_id": bk["bike_id"],
        "number_plate": bk["number_plate"],
        "base_fare": float(base_fare_dec),
        "extra_fare": float(extra_fare_dec),
        "fine": float(fine_dec),
        "damage_fee": float(dmg_dec),
        "total_charge": float(total_charge_dec),
        "wear_drop_pct": final_drop,
        "new_condition_score": new_cond,
        "moved_to_maintenance": bool(needs_svc),
    }


async def get_weather(city: str = "Hyderabad") -> dict:
    hour_now = datetime.now().hour
    temp_mock = round(21.0 + 5.5 * math.sin(math.pi * (hour_now - 6) / 12.0), 1)
    if not WEATHER_API_KEY or WEATHER_API_KEY == "YOUR_WEATHERAPI_KEY_HERE":
        return {
            "temp_c": temp_mock,
            "humidity": 58,
            "weathersit": 1,
            "condition": "Clear Sky (Reference)",
            "wind_kph": 11.0,
            "is_live_weather": False,
            "source": "Reference Weather (Offline: WEATHER_API_KEY not configured)",
        }
    try:
        async with httpx.AsyncClient(timeout=3.5) as client:
            r = await client.get(WEATHER_URL, params={"key": WEATHER_API_KEY, "q": city})
            r.raise_for_status()
            d = r.json()
            code = d["current"]["condition"]["code"]
            return {
                "temp_c": d["current"]["temp_c"],
                "humidity": d["current"]["humidity"],
                "weathersit": WEATHER_CODE_MAP.get(code, 2),
                "condition": d["current"]["condition"]["text"],
                "wind_kph": d["current"].get("wind_kph", 10.0),
                "is_live_weather": True,
                "source": "WeatherAPI Live",
            }
    except httpx.HTTPStatusError as exc:
        source = f"Reference Weather (Fallback: HTTP {exc.response.status_code})"
    except httpx.RequestError as exc:
        source = f"Reference Weather (Fallback: {type(exc).__name__})"
    except (KeyError, TypeError, ValueError) as exc:
        source = f"Reference Weather (Fallback: Invalid payload {type(exc).__name__})"

    return {
        "temp_c": temp_mock,
        "humidity": 60,
        "weathersit": 1,
        "condition": "Partly Cloudy (Reference)",
        "wind_kph": 10.0,
        "is_live_weather": False,
        "source": source,
    }


def _build_demand_feature_dict(dt: datetime, temp_c: float, humidity: int, weathersit: int, holiday: int = 0) -> dict:
    hr = dt.hour
    weekday = dt.weekday()
    weekday_ds = (weekday + 1) % 7
    is_wknd = int(weekday >= 5)
    season = {12: 4, 1: 4, 2: 1, 3: 1, 4: 1, 5: 2, 6: 2, 7: 2, 8: 3, 9: 3, 10: 3, 11: 4}[dt.month]
    temp_n = round(temp_c / 41.0, 4)
    hum_n = round(humidity / 100.0, 4)
    is_rush = int(hr in [7, 8, 9, 17, 18, 19])
    workingday = int(weekday < 5 and holiday == 0)

    b_prof = BERGEN_PROFILE.get(f"{is_wknd}_{hr}", {})
    return {
        "season": season,
        "yr": 1,
        "hr": hr,
        "holiday": holiday,
        "weekday": weekday_ds,
        "workingday": workingday,
        "weathersit": weathersit,
        "temp": temp_n,
        "hum": hum_n,
        "hour_sin": round(math.sin(2 * math.pi * hr / 24.0), 6),
        "hour_cos": round(math.cos(2 * math.pi * hr / 24.0), 6),
        "rush_hour": is_rush,
        "workday_rush": workingday * is_rush,
        "peak_commute": int(workingday == 1 and hr in [8, 17, 18]),
        "comfortable_temp": int(0.40 <= temp_n <= 0.72),
        "is_weekend": is_wknd,
        "temp_sq": round(temp_n ** 2, 4),
        "temp_hum_ratio": round(temp_n / (hum_n + 0.01), 4),
        "slot_code": get_slot_code(hr),
        "bergen_avg_dur_min": float(b_prof.get("avg_dur_min", 10.3)),
        "bergen_trip_share": float(b_prof.get("trip_share_pct", 2.0)),
    }


def build_demand_features_row(dt: datetime, temp_c: float, humidity: int, weathersit: int, holiday: int = 0) -> pd.DataFrame:
    return pd.DataFrame([_build_demand_feature_dict(dt, temp_c, humidity, weathersit, holiday)])[demand_features]


app = FastAPI(
    title="BikeFlow — Hardened MySQL & ML Bike Rental Management System",
    description="MySQL 8.0 + Multi-Model ML Owner Decision Dashboard & Passwordless Customer Portal.",
    version="4.0.0",
)

_bootstrap_lock = threading.Lock()
_runtime_bootstrapped = False


def _is_https(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto == "https" or request.url.scheme == "https"


def _ensure_runtime_bootstrapped():
    global _runtime_bootstrapped
    if _runtime_bootstrapped:
        return
    with _bootstrap_lock:
        if _runtime_bootstrapped:
            return
        require_db_config()
        with db_cursor(commit=True) as cur:
            cur.execute(
                """CREATE TABLE IF NOT EXISTS staff_users (
                       staff_id VARCHAR(32) PRIMARY KEY,
                       username VARCHAR(64) NOT NULL UNIQUE,
                       full_name VARCHAR(120) NOT NULL,
                       role ENUM('owner','staff') NOT NULL DEFAULT 'owner',
                       password_salt VARCHAR(64) NOT NULL,
                       password_hash VARCHAR(128) NOT NULL,
                       is_active TINYINT(1) NOT NULL DEFAULT 1,
                       created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                   )"""
            )
            cur.execute(
                """CREATE TABLE IF NOT EXISTS auth_sessions (
                       token_hash VARCHAR(64) PRIMARY KEY,
                       actor_type ENUM('staff','customer') NOT NULL,
                       actor_id VARCHAR(40) NOT NULL,
                       role VARCHAR(32) NOT NULL,
                       expires_at DATETIME NOT NULL,
                       revoked TINYINT(1) NOT NULL DEFAULT 0,
                       created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                       INDEX idx_auth_sessions_exp (actor_type, actor_id, revoked, expires_at)
                   )"""
            )
            cur.execute(
                """CREATE TABLE IF NOT EXISTS login_rate_limits (
                       rate_key VARCHAR(128) PRIMARY KEY,
                       attempts INT NOT NULL DEFAULT 0,
                       window_start DATETIME NOT NULL
                   )"""
            )
            cur.execute("SELECT COUNT(*) AS cnt FROM staff_users")
            if int(cur.fetchone()["cnt"]) == 0:
                admin_user = os.getenv("BIKEFLOW_ADMIN_USER", "admin").strip() or "admin"
                admin_pass = os.getenv("BIKEFLOW_ADMIN_PASSWORD", "Admin@2026").strip() or "Admin@2026"
                salt, digest = hash_scrypt_password(admin_pass)
                cur.execute(
                    """INSERT INTO staff_users (staff_id, username, full_name, role, password_salt, password_hash)
                       VALUES ('STF001', %s, 'BikeFlow Fleet Owner', 'owner', %s, %s)""",
                    (admin_user, salt, digest),
                )
            cur.execute(
                """SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES
                   WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME IN ('pricing_config', 'bikes', 'bookings')"""
            )
            present_tables = {r["TABLE_NAME"] for r in cur.fetchall()}
            missing_core = [t for t in ("pricing_config", "bikes", "bookings") if t not in present_tables]
            if missing_core:
                raise RuntimeError(
                    f"MySQL schema not initialized (missing tables: {', '.join(missing_core)}). "
                    "Import schema.sql and run train_models.py --seed-only against your MySQL database."
                )
            cur.execute(
                """INSERT IGNORE INTO monthly_pass_plans (bike_type)
                   SELECT tier_key FROM pricing_config"""
            )
            cur.execute(
                """SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS
                   WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'bookings' AND COLUMN_NAME = 'group_booking_id'"""
            )
            if int(cur.fetchone()["cnt"]) == 0:
                cur.execute("ALTER TABLE bookings ADD COLUMN group_booking_id VARCHAR(36) NULL, ADD INDEX idx_bookings_group (group_booking_id)")
        _runtime_bootstrapped = True


@app.middleware("http")
async def ensure_db_and_handle_errors(request: Request, call_next):
    path = request.url.path
    is_static_or_health = (
        request.method == "OPTIONS"
        or path in ("/health", "/weather/current", "/staff", "/customer", "/dashboard.html", "/customer.html", "/dashboard.js", "/customer.js")
        or path.startswith("/portal/")
        or path.startswith("/vendor/")
        or (path == "/" and "text/html" in (request.headers.get("accept") or "").lower())
    )
    try:
        if not _runtime_bootstrapped and not is_static_or_health:
            await run_in_threadpool(_ensure_runtime_bootstrapped)
        return await call_next(request)
    except (RuntimeError, pymysql.err.MySQLError) as exc:
        logger.warning("Database error on %s: %s", path, exc)
        detail = str(exc)
        if isinstance(exc, pymysql.err.ProgrammingError) and exc.args and exc.args[0] == 1146:
            detail = f"{exc}. Run schema.sql and train_models.py --seed-only against your Cloud MySQL database."
        return JSONResponse(
            status_code=503,
            content={"detail": detail, "setup_required": True},
        )


app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^(https?://(localhost|127\.0\.0\.1)(:\d+)?|https://([a-zA-Z0-9-]+\.)*vercel\.app|null)$",
    allow_credentials=True,
    allow_private_network=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")
if os.path.isdir(FRONTEND_DIR):
    app.mount("/portal", StaticFiles(directory=FRONTEND_DIR, html=True), name="portal")


@app.get("/staff", include_in_schema=False)
@app.get("/dashboard.html", include_in_schema=False)
def serve_staff_portal():
    return FileResponse(os.path.join(FRONTEND_DIR, "dashboard.html"))


@app.get("/customer", include_in_schema=False)
@app.get("/customer.html", include_in_schema=False)
def serve_customer_portal():
    return FileResponse(os.path.join(FRONTEND_DIR, "customer.html"))


@app.get("/dashboard.js", include_in_schema=False)
def serve_dashboard_js():
    return FileResponse(os.path.join(FRONTEND_DIR, "dashboard.js"), media_type="application/javascript")


@app.get("/customer.js", include_in_schema=False)
def serve_customer_js():
    return FileResponse(os.path.join(FRONTEND_DIR, "customer.js"), media_type="application/javascript")


@app.get("/vendor/{filename}", include_in_schema=False)
def serve_vendor_asset(filename: str):
    safe_name = os.path.basename(filename)
    full = os.path.join(FRONTEND_DIR, "vendor", safe_name)
    if not os.path.isfile(full):
        raise HTTPException(404, "Asset not found")
    return FileResponse(full, media_type="application/javascript")


# ── Pydantic Request Schemas ───────────────────────────────────────────────
class StaffLoginRequest(BaseModel):
    username: str
    password: str


class BikeStatusUpdate(BaseModel):
    status: str


class BookingCreate(BaseModel):
    user_id: str
    user_type: str
    bike_type: str
    booked_hours: Optional[float] = None
    hours: Optional[float] = None
    user_name: Optional[str] = None
    phone: Optional[str] = ""
    monthly_pass_id: Optional[str] = None
    idempotency_key: Optional[str] = Field(None, max_length=64)


class GroupBikeItem(BaseModel):
    bike_type: str
    quantity: int = Field(..., ge=1, le=50)


class GroupBookingCreate(BaseModel):
    user_id: str
    user_name: Optional[str] = None
    phone: Optional[str] = ""
    user_type: str = "group"
    items: list[GroupBikeItem]
    booked_hours: float
    idempotency_key: Optional[str] = Field(None, max_length=64)


class ReturnBike(BaseModel):
    actual_hours: Optional[float] = None


class VerifyReturnRequest(BaseModel):
    returned: bool
    damage_cost: float = 0.0
    notes: Optional[str] = ""
    confirm_direct_return: bool = False


class RecoverMissingRequest(BaseModel):
    damage_cost: float = 0.0
    notes: Optional[str] = ""


class CustomerLoginRequest(BaseModel):
    name: str
    phone: str
    preferred_role: Optional[str] = "individual"


class PricingTierItem(BaseModel):
    tier_key: str
    individual_rate: float
    group_rate: float
    community_rate: float
    vendor_hire_day: float
    fine_per_hour: float = 50.0
    surge_multiplier: float = 1.0


class PricingBulkUpdate(BaseModel):
    tiers: list[PricingTierItem]


class MonthlyPassPlanItem(BaseModel):
    bike_type: str
    monthly_price: Optional[float] = None


class MonthlyPassPlanUpdate(BaseModel):
    plans: list[MonthlyPassPlanItem]


class MonthlyPassRequest(BaseModel):
    user_id: str
    user_type: str
    bike_type: str


class VendorCreate(BaseModel):
    name: str
    contact: str
    city: str = "Hyderabad"
    bikes_supplied: int = 0
    bike_types: str = "110cc, 125cc"
    hire_rate_day_avg: float = 48.0


class VendorPayoutCreate(BaseModel):
    amount: float
    description: Optional[str] = None
    idempotency_key: Optional[str] = Field(None, max_length=64)


class UserCreate(BaseModel):
    user_id: str
    name: str
    user_type: str
    phone: Optional[str] = ""


@app.on_event("startup")
def ensure_runtime_tables_and_staff():
    if IS_VERCEL:
        # Defer DB connection on Vercel cold starts so static routes & diagnostics stay up even if DB isn't reachable yet.
        try:
            _ensure_runtime_bootstrapped()
        except (RuntimeError, pymysql.err.MySQLError) as exc:
            logger.warning("Deferred Vercel startup DB bootstrap: %s", exc)
        return
    _ensure_runtime_bootstrapped()


# ═══════════════════════════════════════════════════════════════════════════
# 1. SYSTEM HEALTH, CORNER WEATHER, CATALOG AVAILABILITY & STAFF AUTH
# ═══════════════════════════════════════════════════════════════════════════
@app.get("/health", tags=["System"])
def health_check():
    db_configured = True
    db_connected = False
    db_error = None
    fleet_size = None
    try:
        require_db_config()
    except Exception as exc:
        db_configured = False
        db_error = str(exc)

    if db_configured:
        try:
            with db_cursor() as cur:
                cur.execute("SELECT COUNT(*) AS cnt FROM bikes")
                fleet_size = int(cur.fetchone()["cnt"])
            db_connected = True
        except Exception as exc:
            db_error = str(exc)

    return {
        "status": "ok" if db_connected else "degraded",
        "platform": "vercel" if IS_VERCEL else "local",
        "db_configured": db_configured,
        "db_connected": db_connected,
        "db_error": db_error,
        "fleet_size": fleet_size,
        "compact_ml_mode": not _load_heavy_ensemble,
        "models_loaded": {
            "demand_hgb": demand_hgb is not None,
            "demand_model": demand_model is not None,
            "wear_predictor": wear_model is not None,
            "service_classifier": svc_clf is not None,
        },
    }


@app.get("/", tags=["System"])
def root(request: Request):
    accept = (request.headers.get("accept") or "").lower()
    if "text/html" in accept and os.path.isfile(os.path.join(FRONTEND_DIR, "customer.html")):
        return FileResponse(os.path.join(FRONTEND_DIR, "customer.html"))
    with db_cursor() as cur:
        cur.execute("SELECT COUNT(*) AS cnt FROM bikes")
        total = cur.fetchone()["cnt"]
    return {
        "system": "BikeFlow Admin & Customer System",
        "database": "MySQL 8.0",
        "fleet_size": total,
        "tiers": ["110cc", "125cc", "150cc", "440cc", "650cc", "110cc_community"],
        "service_cost_inr": 100.0,
        "portal_urls": {"owner": "/portal/dashboard.html", "customer": "/portal/customer.html"},
    }


@app.get("/weather/current", tags=["System"])
async def current_weather(city: str = Query("Hyderabad")):
    w = await get_weather(city)
    now = datetime.now()
    return {
        **w,
        "city": city,
        "local_time": now.strftime("%I:%M:%S %p"),
        "date_label": now.strftime("%a, %d %b %Y"),
    }


@app.get("/catalog/availability", tags=["Customer Fleet"])
def public_catalog_availability():
    """Safe public endpoint for Customer Portal (no user PII or owner financial profit exposed)."""
    with db_cursor() as cur:
        cur.execute(
            """SELECT COUNT(*) AS total_bikes,
                      SUM(status = 'available' AND needs_service = 0 AND maintenance_score >= 50.00) AS available_bikes,
                      ROUND(AVG(maintenance_score), 2) AS avg_fleet_health
               FROM bikes"""
        )
        summary = serialize_row(cur.fetchone())
        cur.execute(
            """SELECT bike_type, engine_cc, category,
                      COUNT(*) AS total,
                      SUM(status = 'available' AND needs_service = 0 AND maintenance_score >= 50.00) AS available,
                      SUM(status = 'maintenance' OR needs_service = 1 OR maintenance_score < 50.00) AS maintenance
               FROM bikes
               GROUP BY bike_type, engine_cc, category
               ORDER BY engine_cc ASC, category ASC"""
        )
        by_type = serialize_rows(cur.fetchall())
    return {
        "total_bikes": int(summary["total_bikes"] or 0),
        "available_bikes": int(summary["available_bikes"] or 0),
        "avg_fleet_health": float(summary["avg_fleet_health"] or 100.0),
        "fleet_by_type": by_type,
    }


@app.post("/auth/staff-login", tags=["Staff Auth"])
def staff_login(req: StaffLoginRequest, request: Request, response: Response):
    uname = (req.username or "").strip()
    pw = req.password or ""
    if not uname or not pw:
        raise HTTPException(400, "Username and password are required.")

    client_ip = request.client.host if request.client else "local"
    rate_key = f"staff:{uname.lower()}:{client_ip}"
    enforce_rate_limit(rate_key, max_attempts=8, window_minutes=5)
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM staff_users WHERE username = %s AND is_active = 1", (uname,))
        stf = cur.fetchone()
        if not stf or not verify_scrypt_password(pw, stf["password_salt"], stf["password_hash"]):
            raise HTTPException(401, "Invalid staff username or password.")
        clear_rate_limit(cur, rate_key)
        raw_token = create_db_session(cur, "staff", stf["staff_id"], stf["role"])

    response.set_cookie(
        key="bf_staff_session",
        value=raw_token,
        httponly=True,
        samesite="lax",
        secure=_is_https(request),
        max_age=315360000,
    )
    return {
        "message": f"Signed in as {stf['full_name']} ({stf['role']})",
        "staff_token": raw_token,
        "staff": {
            "staff_id": stf["staff_id"],
            "username": stf["username"],
            "full_name": stf["full_name"],
            "role": stf["role"],
        },
    }


@app.get("/auth/staff-me", tags=["Staff Auth"])
def staff_me(staff: dict = Depends(require_staff)):
    return {
        "staff_id": staff["staff_id"],
        "username": staff["username"],
        "full_name": staff["full_name"],
        "role": staff["role"],
    }


@app.post("/auth/staff-logout", tags=["Staff Auth"])
def staff_logout(request: Request, response: Response, authorization: Optional[str] = Header(None)):
    tok = _extract_token(request, "staff", authorization)
    if tok:
        tok_hash = hash_session_token(tok)
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE auth_sessions SET revoked = 1 WHERE token_hash = %s", (tok_hash,))
    response.delete_cookie("bf_staff_session")
    return {"message": "Staff session signed out and revoked."}


# ═══════════════════════════════════════════════════════════════════════════
# 2. OWNER DASHBOARD OVERVIEW & SEPARATED P&L FINANCIALS (READ-ONLY)
# ═══════════════════════════════════════════════════════════════════════════
def _compute_pending_estimates(cur, now: datetime) -> dict:
    """Computes live unsettled active fares, live accruing fines, and pending returns without mutating ledger."""
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    cur.execute(
        """SELECT bk.*, p.fine_per_hour, mp_use.pass_id AS monthly_pass_id
           FROM bookings bk
           JOIN pricing_config p ON p.tier_key = bk.bike_type
           LEFT JOIN monthly_pass_daily_uses mp_use ON mp_use.booking_id = bk.booking_id
           WHERE bk.status IN ('active', 'in_return')
           ORDER BY (bk.due_time < %s) DESC, bk.due_time ASC""",
        (now_str,),
    )
    open_raw = cur.fetchall()

    overdue_list = []
    in_use_list = []
    est_active_fares = Decimal("0.00")
    est_live_fines = Decimal("0.00")
    est_in_return_total = Decimal("0.00")

    for row in open_raw:
        if row["status"] == "in_return":
            est_in_return_total += to_decimal(row["total_charge"])
            continue

        start_dt = row["start_time"]
        due_dt = row["due_time"]
        booked_hrs = float(row["booked_hours"])
        fine_rate_dec = to_decimal(row["fine_per_hour"])
        fare_dec = to_decimal(row["fare"])
        est_active_fares += fare_dec

        is_over = due_dt < now
        excess_hrs = round((now - due_dt).total_seconds() / 3600.0, 2) if is_over else 0.0
        fine_acc_dec = (to_decimal(excess_hrs) * fine_rate_dec).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP) if is_over else Decimal("0.00")

        if is_over and fine_acc_dec > Decimal("0.00"):
            est_live_fines += fine_acc_dec
            overdue_list.append({
                "booking_id": row["booking_id"],
                "bike_id": row["bike_id"],
                "number_plate": row["number_plate"],
                "bike_type": row["bike_type"],
                "user_name": row["user_name"],
                "user_phone": row.get("user_phone") or "",
                "user_type": row["user_type"],
                "booked_hours": booked_hrs,
                "booked_window": f"{start_dt.strftime('%d %b %I:%M %p')} -> {due_dt.strftime('%d %b %I:%M %p')}",
                "excess_hours": excess_hrs,
                "fine_rate": float(fine_rate_dec),
                "fine_accrued": float(fine_acc_dec),
                "settlement_state": "Pending settlement on return",
            })

        in_use_list.append({
            "booking_id": row["booking_id"],
            "group_booking_id": row.get("group_booking_id"),
            "bike_id": row["bike_id"],
            "number_plate": row["number_plate"],
            "bike_type": row["bike_type"],
            "engine_cc": int(row["engine_cc"]),
            "user_name": row["user_name"],
            "user_phone": row.get("user_phone") or "",
            "user_type": row["user_type"],
            "booked_hours": booked_hrs,
            "due_time": due_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "time_slot": get_slot_name(start_dt.hour),
            "expected_revenue": float(fare_dec + fine_acc_dec),
            "is_overdue": is_over,
            "excess_hours": excess_hrs,
            "is_monthly_pass": bool(row.get("monthly_pass_id")),
        })

    est_total = (est_active_fares + est_live_fines + est_in_return_total).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    return {
        "in_use_list": in_use_list,
        "overdue_list": overdue_list,
        "estimated_active_fares": float(est_active_fares),
        "estimated_live_overdue_fines": float(est_live_fines),
        "estimated_in_return_charges": float(est_in_return_total),
        "estimated_pending_total": float(est_total),
    }


@app.get("/dashboard", tags=["Overview"])
def dashboard(staff: dict = Depends(require_staff)):
    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")
    with db_cursor() as cur:
        cur.execute(
            """SELECT
                   COUNT(*) AS total,
                   SUM(status = 'available' AND needs_service = 0 AND maintenance_score >= 50.00) AS available_cnt,
                   SUM(status = 'in_use') AS in_use_cnt,
                   SUM(status = 'in_return') AS in_return_cnt,
                   SUM(status = 'maintenance') AS maint_cnt,
                   SUM(status = 'custody_hold') AS custody_cnt,
                   SUM(status <> 'custody_hold' AND (maintenance_score < 50.00 OR needs_service = 1)) AS below_50_cnt,
                   ROUND(AVG(maintenance_score), 2) AS avg_health
               FROM bikes"""
        )
        fc = serialize_row(cur.fetchone())

        cur.execute("SELECT COUNT(*) AS total_users FROM users")
        total_users = int(cur.fetchone()["total_users"])

        cur.execute(
            """SELECT bike_type, engine_cc, category,
                      COUNT(*) AS total,
                      SUM(status = 'available') AS available,
                      SUM(status = 'in_use') AS in_use,
                      SUM(status = 'maintenance') AS maintenance,
                      SUM(status = 'custody_hold') AS custody_hold,
                      SUM(status <> 'custody_hold' AND (maintenance_score < 50.00 OR needs_service = 1)) AS below_50
               FROM bikes
               GROUP BY bike_type, engine_cc, category
               ORDER BY engine_cc ASC, category ASC"""
        )
        by_type = serialize_rows(cur.fetchall())

        est = _compute_pending_estimates(cur, now)

        cur.execute(
            """SELECT
                   COALESCE(SUM(CASE WHEN entry_type='revenue' THEN amount ELSE 0 END), 0) AS total_revenue,
                   COALESCE(SUM(CASE WHEN entry_type='expense' THEN amount ELSE 0 END), 0) AS total_expenses
               FROM financial_ledger"""
        )
        fin = cur.fetchone()
        rev_dec = to_decimal(fin["total_revenue"])
        exp_dec = to_decimal(fin["total_expenses"])

        cur.execute(
            """SELECT COALESCE(SUM(amount), 0) AS today_revenue
               FROM financial_ledger
               WHERE entry_type='revenue' AND entry_date = %s""",
            (today_str,),
        )
        today_rev_dec = to_decimal(cur.fetchone()["today_revenue"])

    net_dec = (rev_dec - exp_dec).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    margin = float(((net_dec / rev_dec) * Decimal("100")).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)) if rev_dec > Decimal("0.00") else 0.0

    return {
        "total_bikes": int(fc["total"] or 0),
        "total_users": total_users,
        "available_bikes": int(fc["available_cnt"] or 0),
        "in_use_bikes": int(fc["in_use_cnt"] or 0),
        "in_return_bikes": int(fc["in_return_cnt"] or 0),
        "custody_hold_bikes": int(fc["custody_cnt"] or 0),
        "maintenance_bikes": int(fc["maint_cnt"] or 0),
        "below_50_bikes": int(fc["below_50_cnt"] or 0),
        "avg_fleet_health": float(fc["avg_health"] or 100.0),
        "fleet_by_type": by_type,
        "bikes_in_use_list": est["in_use_list"][:100],
        "overdue_count": len(est["overdue_list"]),
        "total_live_overdue_fines": est["estimated_live_overdue_fines"],
        "estimated_active_fares": est["estimated_active_fares"],
        "estimated_in_return_charges": est["estimated_in_return_charges"],
        "estimated_pending_total": est["estimated_pending_total"],
        "overdue_bikes": est["overdue_list"],
        "today_revenue": float(today_rev_dec),
        "total_revenue": float(rev_dec),
        "total_expenses": float(exp_dec),
        "net_profit": float(net_dec),
        "profit_margin_pct": margin,
        "profit_status": "PROFIT" if net_dec >= Decimal("0.00") else "LOSS",
    }


@app.get("/financials/summary", tags=["Financials"])
def financial_summary(staff: dict = Depends(require_staff)):
    now = datetime.now()
    with db_cursor() as cur:
        cur.execute(
            """SELECT
                   COALESCE(SUM(CASE WHEN entry_type='revenue' THEN amount ELSE 0 END), 0) AS total_revenue,
                   COALESCE(SUM(CASE WHEN entry_type='expense' THEN amount ELSE 0 END), 0) AS total_expenses
               FROM financial_ledger"""
        )
        tot = cur.fetchone()
        total_rev_dec = to_decimal(tot["total_revenue"])
        total_exp_dec = to_decimal(tot["total_expenses"])

        cur.execute(
            """SELECT category, sub_category,
                      COUNT(*) AS entries,
                      ROUND(SUM(amount), 2) AS total_amount
               FROM financial_ledger
               WHERE entry_type = 'revenue'
               GROUP BY category, sub_category
               ORDER BY total_amount DESC"""
        )
        profit_sources = serialize_rows(cur.fetchall())

        cur.execute(
            """SELECT category, sub_category,
                      COUNT(*) AS entries,
                      ROUND(SUM(amount), 2) AS total_amount
               FROM financial_ledger
               WHERE entry_type = 'expense'
               GROUP BY category, sub_category
               ORDER BY total_amount DESC"""
        )
        expense_sources = serialize_rows(cur.fetchall())

        cur.execute(
            """SELECT entry_date,
                      ROUND(SUM(CASE WHEN entry_type='revenue' THEN amount ELSE 0 END), 2) AS revenue,
                      ROUND(SUM(CASE WHEN entry_type='expense' THEN amount ELSE 0 END), 2) AS expenses
               FROM financial_ledger
               GROUP BY entry_date
               ORDER BY entry_date ASC"""
        )
        timeline = []
        for r in serialize_rows(cur.fetchall()):
            rev_day = to_decimal(r["revenue"])
            exp_day = to_decimal(r["expenses"])
            net_day = (rev_day - exp_day).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            timeline.append({
                "date": r["entry_date"],
                "revenue": float(rev_day),
                "expenses": float(exp_day),
                "net_profit": float(net_day),
                "status": "PROFIT" if net_day >= Decimal("0.00") else "LOSS",
            })

        cur.execute(
            """SELECT entry_id, entry_type, category, sub_category, reference_id, amount, description, entry_date
               FROM financial_ledger
               ORDER BY entry_id DESC LIMIT 30"""
        )
        recent = serialize_rows(cur.fetchall())

        est = _compute_pending_estimates(cur, now)

    net_profit_dec = (total_rev_dec - total_exp_dec).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    margin = float(((net_profit_dec / total_rev_dec) * Decimal("100")).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)) if total_rev_dec > Decimal("0.00") else 0.0

    return {
        "total_revenue": float(total_rev_dec),
        "total_expenses": float(total_exp_dec),
        "net_profit": float(net_profit_dec),
        "profit_margin_pct": margin,
        "status": "PROFIT" if net_profit_dec >= Decimal("0.00") else "LOSS",
        "estimated_receivables": {
            "active_fares": est["estimated_active_fares"],
            "live_overdue_fines": est["estimated_live_overdue_fines"],
            "in_return_pending": est["estimated_in_return_charges"],
            "total_estimated": est["estimated_pending_total"],
        },
        "profit_sources": profit_sources,
        "expense_sources": expense_sources,
        "timeline": timeline,
        "recent_ledger": recent,
    }


@app.get("/revenue", tags=["Financials"])
def get_revenue_alias(staff: dict = Depends(require_staff)):
    return financial_summary(staff)


# ═══════════════════════════════════════════════════════════════════════════
# 3. ML DEMAND FORECASTING & MODEL COMPARISON (FULL ENSEMBLE + FALLBACK)
# ═══════════════════════════════════════════════════════════════════════════
@app.get("/models/metrics", tags=["Machine Learning"])
def model_metrics(staff: dict = Depends(require_staff)):
    return MODEL_METRICS


def _predict_batch_hours(dts: list[datetime], weather: dict) -> list[dict]:
    if not dts:
        return []
    bases = [_predict_baseline(int(dt.weekday() < 5), dt.hour) for dt in dts]
    if demand_model is None:
        return [
            {
                "ens": b, "rf": b, "hgb": b, "et": b,
                "lr": b, "cas": max(4, int(b * 0.25)), "reg": max(8, int(b * 0.75)),
                "baseline": b,
            }
            for b in bases
        ]

    X = pd.DataFrame([_build_demand_feature_dict(dt, weather["temp_c"], weather["humidity"], weather["weathersit"]) for dt in dts])[demand_features]
    ens_arr = [max(12, int(round(float(v) * FLEET_SCALE))) for v in demand_model.predict(X)]
    rf_arr = [max(12, int(round(float(v) * FLEET_SCALE))) for v in demand_rf.predict(X)] if demand_rf is not None else ens_arr
    hgb_arr = [max(12, int(round(float(v) * FLEET_SCALE))) for v in demand_hgb.predict(X)] if demand_hgb is not None else ens_arr
    et_arr = [max(12, int(round(float(v) * FLEET_SCALE))) for v in demand_et.predict(X)] if demand_et is not None else ens_arr
    if demand_lr is not None and demand_scaler is not None:
        X_sc = demand_scaler.transform(X)
        lr_arr = [max(10, int(round(float(v) * FLEET_SCALE))) for v in demand_lr.predict(X_sc)]
    else:
        lr_arr = bases
    cas_arr = [max(4, int(round(float(v) * FLEET_SCALE))) for v in casual_model.predict(X)] if casual_model is not None else [max(4, int(e * 0.25)) for e in ens_arr]
    reg_arr = [max(8, int(round(float(v) * FLEET_SCALE))) for v in reg_model.predict(X)] if reg_model is not None else [max(8, int(e * 0.75)) for e in ens_arr]

    return [
        {
            "ens": ens_arr[i], "rf": rf_arr[i], "hgb": hgb_arr[i], "et": et_arr[i],
            "lr": lr_arr[i], "cas": cas_arr[i], "reg": reg_arr[i], "baseline": bases[i],
        }
        for i in range(len(dts))
    ]


def _predict_single_hour(dt: datetime, weather: dict) -> dict:
    return _predict_batch_hours([dt], weather)[0]


@app.get("/demand/predict", tags=["Machine Learning"])
async def predict_demand(
    city: str = Query("Hyderabad"),
    hours_ahead: int = Query(24, ge=1, le=24),
    day_offset: int = Query(0, ge=0, le=2),
    staff: dict = Depends(require_staff),
):
    weather = await get_weather(city)
    now = datetime.now()
    base_dt = now if day_offset == 0 else (now + timedelta(days=day_offset)).replace(hour=0, minute=0, second=0, microsecond=0)
    day_labels = {0: "Today", 1: "Tomorrow", 2: "Day After Tomorrow"}
    dts = [base_dt + timedelta(hours=offset) for offset in range(hours_ahead)]
    batch = await run_in_threadpool(_predict_batch_hours, dts, weather)
    return [
        {
            "day_offset": day_offset,
            "day_label": day_labels.get(day_offset, dt.strftime("%a, %d %b")),
            "target_date": dt.strftime("%Y-%m-%d"),
            "hour_offset": offset,
            "hour_label": dt.strftime("%I %p").lstrip("0"),
            "timestamp": dt.strftime("%Y-%m-%d %H:00"),
            "slot_code": get_slot_code(dt.hour),
            "predicted_cnt": m["ens"],
            "predicted_rf": m["rf"],
            "predicted_hgb": m["hgb"],
            "predicted_et": m["et"],
            "lr_baseline": m["lr"],
            "weekday_hour_baseline": m["baseline"],
            "predicted_casual": m["cas"],
            "predicted_registered": m["reg"],
            "weather": weather,
        }
        for offset, (dt, m) in enumerate(zip(dts, batch))
    ]


@app.get("/demand/slots", tags=["Machine Learning"])
async def demand_slots(
    city: str = Query("Hyderabad"),
    day_offset: int = Query(0, ge=0, le=2),
    staff: dict = Depends(require_staff),
):
    weather = await get_weather(city)
    target_day = datetime.now() + timedelta(days=day_offset)
    slots_meta = [
        ("Morning (06:00 - 11:59)", 9, "09:00 AM"),
        ("Afternoon (12:00 - 16:59)", 14, "02:00 PM"),
        ("Evening (17:00 - 21:59)", 19, "07:00 PM"),
        ("Night (22:00 - 05:59)", 23, "11:00 PM"),
    ]
    dts = [target_day.replace(hour=hr, minute=0, second=0, microsecond=0) for _, hr, _ in slots_meta]
    batch = await run_in_threadpool(_predict_batch_hours, dts, weather)
    out = []
    for (name, _, rep), m in zip(slots_meta, batch):
        ens = max(25, m["ens"])
        out.append({
            "slot_name": name,
            "representative_hour": rep,
            "forecast_demand": ens,
            "predicted_casual": m["cas"],
            "predicted_registered": m["reg"],
            "recommended_readiness": {
                "110cc_and_125cc": min(565, int(ens * 0.30)),
                "150cc_sport": min(375, int(ens * 0.22)),
                "440cc_and_650cc": min(260, int(ens * 0.14)),
                "110cc_community": min(800, int(ens * 0.34)),
            },
        })
    return {"target_date": target_day.strftime("%Y-%m-%d (%a)"), "day_offset": day_offset, "weather": weather, "slots": out}


# ═══════════════════════════════════════════════════════════════════════════
# 4. 2,000-BIKE FLEET INVENTORY (CUSTODY HOLD & ACTIVE RENTAL PROTECTION)
# ═══════════════════════════════════════════════════════════════════════════
@app.get("/bikes", tags=["Fleet"])
def list_bikes(
    bike_type: Optional[str] = None,
    status: Optional[str] = None,
    below_50: Optional[bool] = None,
    search: Optional[str] = None,
    limit: int = Query(150, ge=1, le=2000),
    staff: dict = Depends(require_staff),
):
    conds = []
    params = []
    if bike_type:
        conds.append("b.bike_type = %s")
        params.append(bike_type)
    if status:
        conds.append("b.status = %s")
        params.append(status)
    if below_50:
        conds.append("(b.maintenance_score < 50.00 OR b.needs_service = 1) AND b.status <> 'custody_hold'")
    if search:
        conds.append("(b.bike_id LIKE %s OR b.number_plate LIKE %s)")
        like_q = f"%{search.strip()}%"
        params.extend([like_q, like_q])

    where_sql = f"WHERE {' AND '.join(conds)}" if conds else ""
    sql = f"""
        SELECT b.*, v.name AS vendor_name
        FROM bikes b
        JOIN vendors v ON v.vendor_id = b.vendor_id
        {where_sql}
        ORDER BY b.maintenance_score ASC, b.bike_id ASC
        LIMIT %s
    """
    params.append(limit)
    now = datetime.now()
    with db_cursor() as cur:
        cur.execute(sql, tuple(params))
        rows = serialize_rows(cur.fetchall())
    for b in rows:
        if b.get("service_started_at"):
            started = datetime.strptime(b["service_started_at"], "%Y-%m-%d %H:%M:%S")
            b["in_service_timer"] = True
            b["timer_remaining_sec"] = max(0, SERVICE_DURATION_SEC - int((now - started).total_seconds()))
        else:
            b["in_service_timer"] = False
            b["timer_remaining_sec"] = 0
    return rows


@app.get("/customer/bikes/{bike_type}", tags=["Customer Fleet"])
def customer_bikes_by_tier(bike_type: str, limit: int = Query(2000, ge=1, le=2000)):
    """Show rentable and maintenance bikes in a tier, excluding active and missing-custody bikes."""
    with db_cursor() as cur:
        cur.execute(
            """SELECT b.bike_id, b.number_plate, b.bike_type, b.engine_cc, b.status,
                      b.maintenance_score, b.total_rides, b.total_hours
               FROM bikes b
               WHERE b.bike_type = %s AND b.status IN ('available', 'maintenance')
               ORDER BY FIELD(b.status, 'available', 'maintenance'), b.maintenance_score DESC, b.bike_id
               LIMIT %s""",
            (bike_type, limit),
        )
        return serialize_rows(cur.fetchall())


@app.get("/bikes/{bike_id}", tags=["Fleet"])
def get_bike(bike_id: str, staff: dict = Depends(require_staff)):
    with db_cursor() as cur:
        cur.execute(
            """SELECT b.*, v.name AS vendor_name
               FROM bikes b JOIN vendors v ON v.vendor_id = b.vendor_id
               WHERE b.bike_id = %s""",
            (bike_id,),
        )
        bike = serialize_row(cur.fetchone())
    if not bike:
        raise HTTPException(404, f"Bike {bike_id} not found")
    return bike


@app.put("/bikes/{bike_id}/status", tags=["Fleet"])
def update_bike_status(bike_id: str, req: BikeStatusUpdate, staff: dict = Depends(require_staff)):
    if req.status not in ("available", "maintenance"):
        raise HTTPException(400, "Manual status transitions only support 'available' or 'maintenance'.")
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT bike_id, status, maintenance_score, current_booking_id FROM bikes WHERE bike_id = %s FOR UPDATE", (bike_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, f"Bike {bike_id} not found")
        if row["status"] in ("in_use", "in_return") or row["current_booking_id"]:
            raise HTTPException(409, f"Bike {bike_id} has an active rental/return workflow and cannot be edited manually.")
        if row["status"] == "custody_hold":
            raise HTTPException(409, f"Bike {bike_id} is in missing-bike custody hold. Complete custody recovery workflow first.")
        if req.status == "available" and float(row["maintenance_score"]) < 50.0:
            raise HTTPException(400, f"Bike {bike_id} is below 50% score ({row['maintenance_score']}%). Complete Rs.100 service first.")
        cur.execute("UPDATE bikes SET status = %s WHERE bike_id = %s", (req.status, bike_id))
    return {"bike_id": bike_id, "new_status": req.status}


# ═══════════════════════════════════════════════════════════════════════════
# 5. MAINTENANCE (ACTIVE RENTAL GUARD + MANDATORY 5-MIN TIMER ENFORCEMENT)
# ═══════════════════════════════════════════════════════════════════════════
@app.get("/maintenance/ai-schedule", tags=["Maintenance"])
async def maintenance_ai_schedule(city: str = Query("Hyderabad"), staff: dict = Depends(require_staff)):
    weather = await get_weather(city)
    now = datetime.now()

    with db_cursor() as cur:
        cur.execute("SELECT COUNT(*) AS avail_cnt FROM bikes WHERE status = 'available' AND maintenance_score >= 50.00")
        avail_healthy = int(cur.fetchone()["avail_cnt"])
        cur.execute("SELECT COUNT(*) AS crit_cnt FROM bikes WHERE status <> 'custody_hold' AND (maintenance_score < 50.00 OR needs_service = 1 OR status = 'maintenance')")
        crit_cnt = int(cur.fetchone()["crit_cnt"])

    dts = [now + timedelta(hours=offset) for offset in range(24)]
    batch = await run_in_threadpool(_predict_batch_hours, dts, weather)
    hourly_forecast = []
    for dt, pred_row in zip(dts, batch):
        pred = pred_row["ens"]
        hourly_forecast.append({
            "hour": dt.hour,
            "label": dt.strftime("%I:00 %p"),
            "slot": get_slot_name(dt.hour),
            "predicted_demand": pred,
            "surplus_bikes": max(0, avail_healthy - pred),
        })

    best_idx = 0
    best_sum = 10**9
    for i in range(len(hourly_forecast)):
        s = sum(hourly_forecast[(i + k) % 24]["predicted_demand"] for k in range(3))
        if s < best_sum:
            best_sum = s
            best_idx = i

    win_hours = [hourly_forecast[(best_idx + k) % 24] for k in range(3)]
    avg_win_demand = round(best_sum / 3.0)
    peak_hr = max(hourly_forecast, key=lambda x: x["predicted_demand"])

    return {
        "best_window": f"{win_hours[0]['label']} - {win_hours[-1]['label']}",
        "slot_name": win_hours[0]["slot"],
        "forecasted_demand_during_window": avg_win_demand,
        "healthy_available_bikes": avail_healthy,
        "surplus_capacity": max(0, avail_healthy - avg_win_demand),
        "critical_bikes_waiting": crit_cnt,
        "disruption_risk_pct": 0.0 if avail_healthy > avg_win_demand + crit_cnt else round((avg_win_demand / max(1, avail_healthy)) * 10.0, 1),
        "avoid_peak_window": f"{peak_hr['label']} ({peak_hr['predicted_demand']} predicted rentals)",
        "ai_recommendation": (
            f"Best time to send {crit_cnt} critical bikes to service: {win_hours[0]['label']} to {win_hours[-1]['label']} "
            f"({win_hours[0]['slot']}), when ML demand drops to ~{avg_win_demand} bikes/hr vs {avail_healthy:,} healthy bikes available. "
            f"Avoid peak rush around {peak_hr['label']}."
        ),
    }


@app.get("/maintenance/priority", tags=["Maintenance"])
def maintenance_priority(staff: dict = Depends(require_staff)):
    now = datetime.now()
    with db_cursor() as cur:
        cur.execute(
            """SELECT b.bike_id, b.number_plate, b.bike_type, b.engine_cc,
                      b.maintenance_score, b.status, b.total_rides, b.total_hours,
                      b.consecutive_rides, b.last_service_date, b.service_started_at, v.name AS vendor_name
               FROM bikes b
               JOIN vendors v ON v.vendor_id = b.vendor_id
               WHERE b.status <> 'custody_hold'
                 AND b.status <> 'in_use'
                 AND b.status <> 'in_return'
                 AND (b.maintenance_score < 50.00 OR b.needs_service = 1 OR b.status = 'maintenance')
               ORDER BY (b.service_started_at IS NOT NULL) DESC, b.maintenance_score ASC"""
        )
        below_50 = serialize_rows(cur.fetchall())

        for b in below_50:
            if b.get("service_started_at"):
                started = datetime.strptime(b["service_started_at"], "%Y-%m-%d %H:%M:%S")
                rem = max(0, SERVICE_DURATION_SEC - int((now - started).total_seconds()))
                b["in_service_timer"] = True
                b["timer_remaining_sec"] = rem
            else:
                b["in_service_timer"] = False
                b["timer_remaining_sec"] = 0

        cur.execute(
            """SELECT b.bike_id, b.number_plate, b.bike_type, b.engine_cc,
                      b.maintenance_score, b.status, b.total_rides, b.total_hours,
                      b.consecutive_rides, b.last_service_date
               FROM bikes b
               WHERE b.maintenance_score >= 50.00 AND b.maintenance_score <= 65.00 AND b.status = 'available'
               ORDER BY b.maintenance_score ASC
               LIMIT 40"""
        )
        dispatch_next = serialize_rows(cur.fetchall())

        cur.execute("SELECT * FROM maintenance_logs ORDER BY serviced_at DESC LIMIT 25")
        logs = serialize_rows(cur.fetchall())

    return {
        "service_cost_per_bike": 100.0,
        "critical_threshold_pct": 50.0,
        "below_50_count": len(below_50),
        "critical_below_50": below_50,
        "dispatch_next_queue": dispatch_next,
        "service_logs": logs,
    }


@app.post("/maintenance/start/{bike_id}", tags=["Maintenance"])
def start_service_timer(bike_id: str, staff: dict = Depends(require_staff)):
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db_cursor(commit=True) as cur:
        cur.execute(
            "SELECT bike_id, number_plate, status, service_started_at, current_booking_id FROM bikes WHERE bike_id = %s FOR UPDATE",
            (bike_id,),
        )
        bike = cur.fetchone()
        if not bike:
            raise HTTPException(404, f"Bike {bike_id} not found")
        if bike["status"] in ("in_use", "in_return") or bike["current_booking_id"]:
            raise HTTPException(409, f"Cannot service bike {bike_id}: active rental or return check is in progress.")
        if bike["status"] == "custody_hold":
            raise HTTPException(409, f"Cannot service bike {bike_id}: bike is in custody hold pending physical recovery.")
        if bike["service_started_at"]:
            started = bike["service_started_at"] if isinstance(bike["service_started_at"], datetime) else datetime.strptime(str(bike["service_started_at"]), "%Y-%m-%d %H:%M:%S")
            rem = max(0, SERVICE_DURATION_SEC - int((datetime.now() - started).total_seconds()))
            return {
                "message": f"5-minute service bay already running for {bike_id} ({bike['number_plate']})",
                "bike_id": bike_id,
                "number_plate": bike["number_plate"],
                "duration_seconds": rem,
            }
        cur.execute(
            "UPDATE bikes SET status = 'maintenance', needs_service = 1, service_started_at = %s WHERE bike_id = %s",
            (now_str, bike_id),
        )
    return {
        "message": f"5-minute service bay started for {bike_id} ({bike['number_plate']})",
        "bike_id": bike_id,
        "number_plate": bike["number_plate"],
        "duration_seconds": SERVICE_DURATION_SEC,
    }


@app.post("/maintenance/start-all", tags=["Maintenance"])
def start_all_critical_services(staff: dict = Depends(require_staff)):
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db_cursor(commit=True) as cur:
        cur.execute(
            """SELECT bike_id, number_plate
               FROM bikes
               WHERE (maintenance_score < 50.00 OR needs_service = 1 OR status = 'maintenance')
                 AND service_started_at IS NULL
                 AND status NOT IN ('in_use', 'in_return', 'custody_hold')
                 AND current_booking_id IS NULL
               FOR UPDATE"""
        )
        targets = cur.fetchall()
        if targets:
            cur.execute(
                """UPDATE bikes
                   SET status = 'maintenance', service_started_at = %s
                   WHERE (maintenance_score < 50.00 OR needs_service = 1 OR status = 'maintenance')
                     AND service_started_at IS NULL
                     AND status NOT IN ('in_use', 'in_return', 'custody_hold')
                     AND current_booking_id IS NULL""",
                (now_str,),
            )
    return {
        "message": f"Started 5-minute service bay timer for {len(targets)} critical bikes.",
        "count": len(targets),
        "bike_ids": [t["bike_id"] for t in targets],
        "duration_seconds": SERVICE_DURATION_SEC,
    }


@app.post("/maintenance/complete/{bike_id}", tags=["Maintenance"])
def complete_service(bike_id: str, staff: dict = Depends(require_staff)):
    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM bikes WHERE bike_id = %s FOR UPDATE", (bike_id,))
        bike = cur.fetchone()
        if not bike:
            raise HTTPException(404, f"Bike {bike_id} not found")
        if bike["status"] in ("in_use", "in_return", "custody_hold"):
            raise HTTPException(409, f"Cannot complete maintenance while bike {bike_id} is in status '{bike['status']}'.")
        if not bike["service_started_at"]:
            raise HTTPException(409, f"Mandatory 5-minute service timer has not been started for {bike_id}.")

        started = bike["service_started_at"] if isinstance(bike["service_started_at"], datetime) else datetime.strptime(str(bike["service_started_at"]), "%Y-%m-%d %H:%M:%S")
        elapsed = (now - started).total_seconds()
        if elapsed < SERVICE_DURATION_SEC:
            rem = int(math.ceil(SERVICE_DURATION_SEC - elapsed))
            raise HTTPException(
                409,
                f"Mandatory 5-minute service still in progress for {bike_id} ({rem}s remaining).",
            )

        pre_score = float(bike["maintenance_score"])
        cur.execute(
            """UPDATE bikes
               SET maintenance_score = 100.00,
                   predicted_score = 100.00,
                   needs_service = 0,
                   consecutive_rides = 0,
                   service_started_at = NULL,
                   status = 'available',
                   last_service_date = %s
               WHERE bike_id = %s""",
            (today_str, bike_id),
        )
        cur.execute(
            """INSERT INTO maintenance_logs (bike_id, number_plate, bike_type, pre_score, post_score, service_cost, notes, serviced_at)
               VALUES (%s,%s,%s,%s,100.00,100.00,'Full restoration & safety service (Rs.100 fixed fee)',%s)""",
            (bike_id, bike["number_plate"], bike["bike_type"], pre_score, now.strftime("%Y-%m-%d %H:%M:%S")),
        )
        svc_ref = f"SVC-{bike_id}-{now.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:4]}"
        cur.execute(
            """INSERT INTO financial_ledger (entry_type, category, sub_category, reference_id, vendor_id, amount, description, entry_date)
               VALUES ('expense','Bike Service Fee','Rs.100/Bike Maintenance',%s,%s,100.00,%s,%s)""",
            (
                svc_ref,
                bike["vendor_id"],
                f"Service fee for {bike_id} ({bike['number_plate']}, {bike['bike_type']}) restored from {pre_score}% to 100%",
                today_str,
            ),
        )

    return {
        "message": f"Bike {bike_id} ({bike['number_plate']}) serviced for ₹100 and restored to 100% health.",
        "bike_id": bike_id,
        "number_plate": bike["number_plate"],
        "service_cost": 100.0,
        "new_score": 100.0,
    }


# ═══════════════════════════════════════════════════════════════════════════
# 6. PASSWORDLESS CUSTOMER AUTH (NO ELIGIBILITY LOCK!), BOOKING, RETURN & CUSTODY
# ═══════════════════════════════════════════════════════════════════════════
@app.post("/auth/customer-login", tags=["Customer Auth"])
def customer_login(req: CustomerLoginRequest, request: Request, response: Response):
    cname = (req.name or "").strip()
    cphone = (req.phone or "").strip()
    norm_p = normalize_phone(cphone)
    if not cname or len(norm_p) < 7:
        raise HTTPException(400, "Please enter a valid full name and phone number (minimum 7 digits).")

    client_ip = request.client.host if request.client else "local"
    rate_key = f"cust:{norm_p}:{client_ip}"
    enforce_rate_limit(rate_key, max_attempts=15, window_minutes=5)
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM users")
        all_users = cur.fetchall()
        matched = next(
            (
                user for user in all_users
                if normalize_phone(user.get("phone") or "") == norm_p
                and user["name"].strip().casefold() == cname.casefold()
            ),
            None,
        )
        if not matched:
            raise HTTPException(404, "No account matches that name and phone. Please create an account first.")

        clear_rate_limit(cur, rate_key)
        uid = matched["user_id"]
        uname = matched["name"]
        uphone = matched["phone"] or cphone
        utype = matched["user_type"]
        cur.execute("SELECT COUNT(*) AS cnt FROM bookings WHERE user_id = %s AND status = 'active'", (uid,))
        act_cnt = int(cur.fetchone()["cnt"])
        raw_token = create_db_session(cur, "customer", uid, utype)

    response.set_cookie(
        key="bf_customer_session",
        value=raw_token,
        httponly=True,
        samesite="lax",
        secure=_is_https(request),
        max_age=315360000,
    )
    return {
        "message": f"Welcome back, {uname}!",
        "customer_token": raw_token,
        "user": {
            "user_id": uid,
            "name": uname,
            "phone": uphone,
            "user_type": utype,
            "is_new": False,
        },
        "active_bookings_count": act_cnt,
    }


@app.post("/auth/customer-signup", tags=["Customer Auth"])
def customer_signup(req: CustomerLoginRequest, request: Request, response: Response):
    cname = (req.name or "").strip()
    cphone = (req.phone or "").strip()
    norm_p = normalize_phone(cphone)
    if not cname or len(norm_p) < 7:
        raise HTTPException(400, "Please enter a valid full name and phone number (minimum 7 digits).")

    role = req.preferred_role if req.preferred_role in ("individual", "group", "community") else "individual"
    client_ip = request.client.host if request.client else "local"
    rate_key = f"cust_signup:{norm_p}:{client_ip}"
    enforce_rate_limit(rate_key, max_attempts=15, window_minutes=5)
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM users")
        for user in cur.fetchall():
            if normalize_phone(user.get("phone") or "") == norm_p:
                if user["name"].strip().casefold() == cname.casefold():
                    raise HTTPException(409, "An account already exists. Please log in instead.")
                raise HTTPException(409, "That phone number is already registered. Please log in with the account name.")

        clear_rate_limit(cur, rate_key)
        uid = f"USR-{uuid.uuid4().hex[:6].upper()}"
        cur.execute(
            "INSERT INTO users (user_id, name, user_type, phone) VALUES (%s,%s,%s,%s)",
            (uid, cname, role, cphone),
        )
        raw_token = create_db_session(cur, "customer", uid, role)

    response.set_cookie(
        key="bf_customer_session",
        value=raw_token,
        httponly=True,
        samesite="lax",
        secure=_is_https(request),
        max_age=315360000,
    )
    return {
        "message": f"Account created & signed in as {cname}",
        "customer_token": raw_token,
        "user": {
            "user_id": uid,
            "name": cname,
            "phone": cphone,
            "user_type": role,
            "is_new": True,
        },
        "active_bookings_count": 0,
    }


@app.get("/auth/customer-me", tags=["Customer Auth"])
def customer_me(actor: dict = Depends(require_customer_or_staff)):
    if actor["actor_type"] != "customer":
        raise HTTPException(401, "No active customer session.")
    with db_cursor() as cur:
        cur.execute("SELECT user_id, name, phone, user_type FROM users WHERE user_id = %s", (actor["actor_id"],))
        u = cur.fetchone()
    if not u:
        raise HTTPException(401, "Customer account not found.")
    return {"user": serialize_row(u)}


@app.post("/auth/customer-logout", tags=["Customer Auth"])
def customer_logout(request: Request, response: Response, authorization: Optional[str] = Header(None)):
    tok = _extract_token(request, "customer", authorization)
    if tok:
        tok_hash = hash_session_token(tok)
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE auth_sessions SET revoked = 1 WHERE token_hash = %s", (tok_hash,))
    response.delete_cookie("bf_customer_session")
    return {"message": "Customer signed out."}


@app.get("/bookings/my", tags=["Bookings"])
def my_active_bookings(
    user_id: Optional[str] = None,
    status: str = Query("active"),
    actor: dict = Depends(require_customer_or_staff),
):
    target_uid = (user_id or "").strip() or (actor["actor_id"] if actor["actor_type"] == "customer" else "")
    if actor["actor_type"] == "customer" and target_uid != actor["actor_id"]:
        raise HTTPException(403, "You may only view your own active rentals.")
    if not target_uid:
        return []

    st_filter = status.strip() if status in ("active", "in_return", "disputed", "completed") else None
    where_clause = "WHERE b.user_id = %s AND b.status = %s" if st_filter else "WHERE b.user_id = %s"
    params = (target_uid, st_filter) if st_filter else (target_uid,)

    with db_cursor() as cur:
        cur.execute(
            f"""SELECT b.*, p.fine_per_hour, mp_use.pass_id AS monthly_pass_id
               FROM bookings b
               JOIN pricing_config p ON p.tier_key = b.bike_type
               LEFT JOIN monthly_pass_daily_uses mp_use ON mp_use.booking_id = b.booking_id
               {where_clause}
               ORDER BY b.start_time DESC""",
            params,
        )
        rows = serialize_rows(cur.fetchall())

    now = datetime.now()
    for r in rows:
        start_dt = datetime.strptime(r["start_time"], "%Y-%m-%d %H:%M:%S")
        due_dt = datetime.strptime(r["due_time"], "%Y-%m-%d %H:%M:%S")
        r["time_slot"] = get_slot_name(start_dt.hour)
        r["booked_window"] = f"{start_dt.strftime('%d %b %I:%M %p')} -> {due_dt.strftime('%d %b %I:%M %p')}"
        r["is_monthly_pass"] = bool(r.get("monthly_pass_id"))
        if r.get("status") == "completed":
            r["charge_state"] = "billed"
            r["elapsed_hours"] = float(r.get("actual_hours") or r["booked_hours"])
            fine_dec = to_decimal(r.get("fine") or 0)
            extra_dec = to_decimal(r.get("overtime_fare") or 0)
            dmg_dec = to_decimal(r.get("damage_fee") or 0)
            tot_dec = to_decimal(r.get("total_charge") or (to_decimal(r["fare"]) + extra_dec + fine_dec + dmg_dec))
            r["is_overdue"] = fine_dec > Decimal("0.00")
            r["overdue_hrs"] = max(0.0, round(float(r["elapsed_hours"]) - float(r["booked_hours"]), 2))
            r["accrued_fine"] = float(fine_dec)
            r["extra_fare"] = float(extra_dec)
            r["damage_fee"] = float(dmg_dec)
            r["total_with_fine"] = float(tot_dec)
            r["total_charge"] = float(tot_dec)
        else:
            r["charge_state"] = "estimated"
            row_now = india_now() if r.get("monthly_pass_id") else now
            booked_hrs = float(r["booked_hours"])
            elapsed_hrs = round(max(booked_hrs, (row_now - start_dt).total_seconds() / 3600.0), 2)
            over_h = max(0.0, round((row_now - due_dt).total_seconds() / 3600.0, 2))
            extra_fare_dec = (to_decimal(max(0.0, elapsed_hrs - booked_hrs)) * to_decimal(r["hourly_rate"])).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP) if over_h > 0 else Decimal("0.00")
            fine_dec = (to_decimal(over_h) * to_decimal(r["fine_per_hour"])).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            total_dec = (to_decimal(r["fare"]) + extra_fare_dec + fine_dec).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            r["elapsed_hours"] = elapsed_hrs
            r["is_overdue"] = over_h > 0
            r["overdue_hrs"] = over_h
            r["accrued_fine"] = float(fine_dec)
            r["extra_fare"] = float(extra_fare_dec)
            r["damage_fee"] = 0.0
            r["total_with_fine"] = float(total_dec)
    return rows


@app.get("/bookings", tags=["Bookings"])
def list_bookings(
    status: str = Query("active"),
    limit: int = Query(120, ge=1, le=500),
    staff: dict = Depends(require_staff),
):
    """Admin view filtered by status (active / in_return / completed / disputed / all)."""
    where_sql = "WHERE b.status = %s" if status in ("active", "in_return", "completed", "disputed") else ""
    params = (status, limit) if where_sql else (limit,)
    with db_cursor() as cur:
        cur.execute(
            f"""SELECT b.*, p.fine_per_hour, bk.total_hours AS bike_total_hours, bk.consecutive_rides,
                       bk.status AS bike_status, mp_use.pass_id AS monthly_pass_id
                FROM bookings b
                JOIN pricing_config p ON p.tier_key = b.bike_type
                JOIN bikes bk ON bk.bike_id = b.bike_id
                LEFT JOIN monthly_pass_daily_uses mp_use ON mp_use.booking_id = b.booking_id
                {where_sql}
                ORDER BY (b.due_time < NOW()) DESC, b.start_time DESC
                LIMIT %s""",
            params,
        )
        rows = serialize_rows(cur.fetchall())

    now = datetime.now()
    for r in rows:
        start_dt = datetime.strptime(r["start_time"], "%Y-%m-%d %H:%M:%S")
        due_dt = datetime.strptime(r["due_time"], "%Y-%m-%d %H:%M:%S")
        row_now = india_now() if r.get("monthly_pass_id") else now
        booked_hrs = float(r["booked_hours"])
        r["time_slot"] = get_slot_name(start_dt.hour)
        r["booked_window"] = f"{start_dt.strftime('%I:%M %p')} - {due_dt.strftime('%I:%M %p')}"

        if r["status"] in ("active", "in_return"):
            ref_now = datetime.strptime(r["return_time"], "%Y-%m-%d %H:%M:%S") if (r["status"] == "in_return" and r.get("return_time")) else row_now
            over_h = max(0.0, round((ref_now - due_dt).total_seconds() / 3600.0, 2))
            r["is_overdue"] = over_h > 0
            r["overdue_hrs"] = over_h
            r["accrued_fine"] = float(r["fine"]) if r["status"] == "in_return" else float((to_decimal(over_h) * to_decimal(r["fine_per_hour"])).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP))
            r["expected_money"] = float(to_decimal(r["total_charge"]) if r["status"] == "in_return" else (to_decimal(r["fare"]) + to_decimal(r["accrued_fine"])))

            elapsed_hrs = float(r["actual_hours"] or max(booked_hrs, round((ref_now - start_dt).total_seconds() / 3600.0, 2)))
            est_drop = estimate_ride_wear(
                elapsed_hrs,
                int(r["engine_cc"]),
                float(r["bike_total_hours"]),
                int(r["consecutive_rides"]),
                float(r["condition_at_start"]),
            )
            r["est_wear_drop"] = est_drop
            r["est_end_health"] = round(max(0.0, float(r["condition_at_start"]) - est_drop), 2)
        else:
            r["is_overdue"] = False
            r["overdue_hrs"] = 0.0
            r["accrued_fine"] = float(r["fine"])
            r["expected_money"] = float(r["total_charge"])
            r["est_wear_drop"] = round(max(0.0, float(r["condition_at_start"]) - float(r["condition_at_end"] or r["condition_at_start"])), 2)
            r["est_end_health"] = float(r["condition_at_end"] or r["condition_at_start"])
    return rows


@app.post("/bookings", tags=["Bookings"])
def create_booking(
    req: BookingCreate,
    x_idempotency_key: Optional[str] = Header(None),
    actor: dict = Depends(require_customer_or_staff),
):
    """
    Create booking cleanly:
    - Enforces Customer session matching user_id (or Staff)
    - REMOVED community eligibility lock (any customer can switch plans & rent any tier including 110cc_community!)
    - Enforces 1-24 hours finite validation + Idempotency Key duplicate protection
    - Uses Decimal currency + FOR UPDATE transactional lock
    """
    if actor["actor_type"] == "customer" and req.user_id != actor["actor_id"]:
        raise HTTPException(403, "Cannot create bookings for another customer account.")

    is_pass_booking = bool(req.monthly_pass_id)
    if req.user_type not in ("individual", "group", "community"):
        raise HTTPException(400, "user_type must be individual, group, or community")

    hrs = req.booked_hours if req.booked_hours is not None else (req.hours if req.hours is not None else (2.0 if not is_pass_booking else 0.0))
    if not is_pass_booking:
        if not isinstance(hrs, (int, float)) or not math.isfinite(hrs) or hrs < 1.0 or hrs > 24.0:
            raise HTTPException(400, "Rental duration must be a finite number between 1 and 24 hours.")

    idem_key = (req.idempotency_key or x_idempotency_key or "").strip() or None
    now = india_now() if is_pass_booking else datetime.now()
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")

    with db_cursor(commit=True) as cur:
        if idem_key:
            cur.execute("SELECT * FROM bookings WHERE idempotency_key = %s", (idem_key,))
            existing = cur.fetchone()
            if existing:
                return {
                    "message": f"Booking confirmed (idempotent replay)! Pick up bike {existing['number_plate']} ({existing['bike_id']})",
                    "idempotent_replay": True,
                    "booking": serialize_row(existing),
                }

        cur.execute("SELECT * FROM pricing_config WHERE tier_key = %s", (req.bike_type,))
        tier = cur.fetchone()
        if not tier:
            raise HTTPException(400, f"Unsupported bike tier: {req.bike_type}.")

        cur.execute("SELECT * FROM users WHERE user_id = %s FOR UPDATE", (req.user_id,))
        u = cur.fetchone()
        if not u:
            raise HTTPException(404, "Customer account not found. Please sign up first.")
        uname = req.user_name or u["name"]
        uphone = req.phone or u["phone"] or ""

        if is_pass_booking:
            cur.execute(
                "SELECT * FROM monthly_passes WHERE pass_id = %s AND user_id = %s FOR UPDATE",
                (req.monthly_pass_id, req.user_id),
            )
            pass_record = cur.fetchone()
            if not pass_record:
                raise HTTPException(404, "Monthly pass not found for this customer.")
            if pass_record["status"] not in ("active", "cancel_requested") or not pass_record["expires_at"] or pass_record["expires_at"] <= now:
                raise HTTPException(409, "This monthly pass is not active or has expired.")
            if pass_record["bike_type"] != req.bike_type:
                raise HTTPException(403, "The selected bike tier does not match this pass.")

            cutoff = now.replace(hour=21, minute=0, second=0, microsecond=0)
            if now >= cutoff:
                raise HTTPException(409, "Monthly pass pickups close at 9:00 PM local time.")

            cur.execute(
                "SELECT booking_id FROM monthly_pass_daily_uses WHERE user_id = %s AND service_date = %s FOR UPDATE",
                (req.user_id, now.date()),
            )
            if cur.fetchone():
                raise HTTPException(409, "This monthly pass has already been used today.")

            cur.execute(
                """SELECT booking_id FROM bookings
                   WHERE user_id = %s AND status IN ('active', 'in_return', 'disputed')
                   LIMIT 1 FOR UPDATE""",
                (req.user_id,),
            )
            if cur.fetchone():
                raise HTTPException(409, "Return your current bike and complete inspection before starting a pass ride.")

            due_dt = cutoff
            hrs = round((due_dt - now).total_seconds() / 3600.0, 2)
            if hrs <= 0:
                raise HTTPException(409, "Not enough time left before 9:00 PM return deadline.")
        else:
            # Individual customers can only rent one bike at a time; multi-bike rentals require Group booking
            if req.user_type == "individual":
                cur.execute(
                    """SELECT booking_id, number_plate, status FROM bookings
                       WHERE user_id = %s AND status IN ('active', 'in_return', 'disputed')
                       LIMIT 1 FOR UPDATE""",
                    (req.user_id,),
                )
                open_bk = cur.fetchone()
                if open_bk:
                    raise HTTPException(
                        409,
                        f"Individual customers can only book 1 bike at a time (you have {open_bk['number_plate']} [{open_bk['status']}]). Return your current bike or switch to Group booking.",
                    )
            due_dt = now + timedelta(hours=hrs)

        due_str = due_dt.strftime("%Y-%m-%d %H:%M:%S")

        cur.execute(
            """SELECT * FROM bikes
               WHERE bike_type = %s
                 AND status = 'available'
                 AND needs_service = 0
                 AND maintenance_score >= 50.00
                 AND current_booking_id IS NULL
               ORDER BY maintenance_score ASC, consecutive_rides DESC, bike_id ASC
               LIMIT 1 FOR UPDATE""",
            (req.bike_type,),
        )
        bike = cur.fetchone()
        if not bike:
            raise HTTPException(409, f"No bookable {req.bike_type} bikes available with >= 50% condition score.")

        last_end = bike["last_ride_end"]
        new_consec = (int(bike["consecutive_rides"]) + 1) if (last_end and (now - last_end).total_seconds() < 7200) else 1

        hrs_dec = to_decimal(hrs)
        if is_pass_booking:
            hourly_rate_dec = Decimal("0.00")
            fare_dec = Decimal("0.00")
        else:
            hourly_rate_dec = resolve_tier_rate(tier, req.user_type)
            fare_dec = (hourly_rate_dec * hrs_dec).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

        bk_id = f"BK-{now.strftime('%m%d')}-{uuid.uuid4().hex[:6].upper()}"

        cur.execute(
            """INSERT INTO bookings (booking_id, idempotency_key, user_id, user_name, user_phone, user_type, bike_id, number_plate, bike_type, engine_cc,
               booked_hours, actual_hours, hourly_rate, fare, fine, damage_fee, total_charge, condition_at_start, condition_at_end,
               start_time, due_time, return_time, inspection_notes, status)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NULL,%s,%s,0.00,0.00,%s,%s,NULL,%s,%s,NULL,'','active')""",
            (
                bk_id, idem_key, req.user_id, uname, uphone, req.user_type, bike["bike_id"], bike["number_plate"],
                bike["bike_type"], bike["engine_cc"], hrs_dec, hourly_rate_dec, fare_dec, fare_dec,
                float(bike["maintenance_score"]), now_str, due_str,
            ),
        )
        cur.execute(
            "UPDATE bikes SET status = 'in_use', consecutive_rides = %s, current_booking_id = %s WHERE bike_id = %s",
            (new_consec, bk_id, bike["bike_id"]),
        )
        if is_pass_booking:
            cur.execute(
                "INSERT INTO monthly_pass_daily_uses (pass_id, user_id, service_date, booking_id) VALUES (%s,%s,%s,%s)",
                (req.monthly_pass_id, req.user_id, now.date(), bk_id),
            )

    return {
        "message": (
            f"Monthly pass ride confirmed! Return bike by 9:00 PM. Pick up {bike['number_plate']} ({bike['bike_id']})."
            if is_pass_booking else f"Booking confirmed! Pick up bike {bike['number_plate']} ({bike['bike_id']})"
        ),
        "booking": {
            "booking_id": bk_id,
            "bike_id": bike["bike_id"],
            "number_plate": bike["number_plate"],
            "bike_type": bike["bike_type"],
            "engine_cc": int(bike["engine_cc"]),
            "user_id": req.user_id,
            "user_name": uname,
            "user_phone": uphone,
            "user_type": req.user_type,
            "booked_hours": float(hrs_dec),
            "hourly_rate": float(hourly_rate_dec),
            "fare": float(fare_dec),
            "is_monthly_pass": is_pass_booking,
            "monthly_pass_id": req.monthly_pass_id,
            "condition_at_start": float(bike["maintenance_score"]),
            "consecutive_use_count": new_consec,
            "start_time": now_str,
            "due_time": due_str,
        },
    }


@app.post("/bookings/group", tags=["Bookings"])
def create_group_booking(
    req: GroupBookingCreate,
    x_idempotency_key: Optional[str] = Header(None),
    actor: dict = Depends(require_customer_or_staff),
):
    """Transactional multi-tier group rental under a single group_booking_id (returned all at once later)."""
    if actor["actor_type"] == "customer" and req.user_id != actor["actor_id"]:
        raise HTTPException(403, "Cannot create bookings for another customer account.")
    if not req.items:
        raise HTTPException(400, "Select at least one bike tier and quantity for a group booking.")
    hrs = req.booked_hours
    if not isinstance(hrs, (int, float)) or not math.isfinite(hrs) or hrs < 1.0 or hrs > 24.0:
        raise HTTPException(400, "Rental duration must be a finite number between 1 and 24 hours.")

    merged_items: dict[str, int] = {}
    for item in req.items:
        merged_items[item.bike_type] = merged_items.get(item.bike_type, 0) + int(item.quantity)
    total_qty = sum(merged_items.values())
    if total_qty < 1 or total_qty > 50:
        raise HTTPException(400, "Group booking quantity must be between 1 and 50 bikes total.")

    idem_key = (req.idempotency_key or x_idempotency_key or "").strip() or None
    now = datetime.now()
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    hrs_dec = to_decimal(hrs)
    due_str = (now + timedelta(hours=hrs)).strftime("%Y-%m-%d %H:%M:%S")
    grp_id = f"GRP-{now.strftime('%m%d')}-{uuid.uuid4().hex[:6].upper()}"

    created_list = []
    total_fare_dec = Decimal("0.00")

    with db_cursor(commit=True) as cur:
        if idem_key:
            cur.execute("SELECT * FROM bookings WHERE idempotency_key LIKE %s ORDER BY booking_id ASC", (f"{idem_key[:48]}#%",))
            existing_rows = cur.fetchall()
            if existing_rows:
                ser = serialize_rows(existing_rows)
                tot_f = sum((to_decimal(r["fare"]) for r in existing_rows), Decimal("0.00"))
                return {
                    "message": f"Group booking replay confirmed ({len(ser)} bikes).",
                    "idempotent_replay": True,
                    "group_booking_id": ser[0].get("group_booking_id"),
                    "total_bikes": len(ser),
                    "total_fare": float(tot_f),
                    "booked_hours": float(hrs_dec),
                    "due_time": ser[0]["due_time"],
                    "bookings": ser,
                }

        cur.execute("SELECT * FROM users WHERE user_id = %s FOR UPDATE", (req.user_id,))
        u = cur.fetchone()
        if not u:
            raise HTTPException(404, "Customer account not found. Please sign up first.")
        uname = req.user_name or u["name"]
        uphone = req.phone or u["phone"] or ""

        seq_idx = 0
        for tkey, qty in merged_items.items():
            cur.execute("SELECT * FROM pricing_config WHERE tier_key = %s", (tkey,))
            tier = cur.fetchone()
            if not tier:
                raise HTTPException(400, f"Unsupported bike tier: {tkey}.")

            cur.execute(
                """SELECT * FROM bikes
                   WHERE bike_type = %s
                     AND status = 'available'
                     AND needs_service = 0
                     AND maintenance_score >= 50.00
                     AND current_booking_id IS NULL
                   ORDER BY maintenance_score ASC, consecutive_rides DESC, bike_id ASC
                   LIMIT %s FOR UPDATE""",
                (tkey, qty),
            )
            bikes = cur.fetchall()
            if len(bikes) < qty:
                raise HTTPException(409, f"Only {len(bikes)} bookable {tkey} bikes available (requested {qty}).")

            hourly_rate_dec = resolve_tier_rate(tier, "group")
            fare_dec = (hourly_rate_dec * hrs_dec).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

            for bike in bikes:
                seq_idx += 1
                bk_id = f"BK-{now.strftime('%m%d')}-{uuid.uuid4().hex[:6].upper()}"
                child_idem = f"{idem_key[:48]}#{seq_idx}" if idem_key else None
                last_end = bike["last_ride_end"]
                new_consec = (int(bike["consecutive_rides"]) + 1) if (last_end and (now - last_end).total_seconds() < 7200) else 1

                cur.execute(
                    """INSERT INTO bookings (booking_id, group_booking_id, idempotency_key, user_id, user_name, user_phone, user_type,
                       bike_id, number_plate, bike_type, engine_cc, booked_hours, actual_hours, hourly_rate, fare, fine, damage_fee,
                       total_charge, condition_at_start, condition_at_end, start_time, due_time, return_time, inspection_notes, status)
                       VALUES (%s,%s,%s,%s,%s,%s,'group',%s,%s,%s,%s,%s,NULL,%s,%s,0.00,0.00,%s,%s,NULL,%s,%s,NULL,'','active')""",
                    (
                        bk_id, grp_id, child_idem, req.user_id, uname, uphone,
                        bike["bike_id"], bike["number_plate"], bike["bike_type"], bike["engine_cc"],
                        hrs_dec, hourly_rate_dec, fare_dec, fare_dec, float(bike["maintenance_score"]),
                        now_str, due_str,
                    ),
                )
                cur.execute(
                    "UPDATE bikes SET status = 'in_use', consecutive_rides = %s, current_booking_id = %s WHERE bike_id = %s",
                    (new_consec, bk_id, bike["bike_id"]),
                )
                total_fare_dec += fare_dec
                created_list.append({
                    "booking_id": bk_id,
                    "group_booking_id": grp_id,
                    "bike_id": bike["bike_id"],
                    "number_plate": bike["number_plate"],
                    "bike_type": bike["bike_type"],
                    "engine_cc": int(bike["engine_cc"]),
                    "hourly_rate": float(hourly_rate_dec),
                    "fare": float(fare_dec),
                    "condition_at_start": float(bike["maintenance_score"]),
                })

    return {
        "message": f"Group booking {grp_id} confirmed for {len(created_list)} bikes under {uname}!",
        "group_booking_id": grp_id,
        "total_bikes": len(created_list),
        "total_fare": float(total_fare_dec.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)),
        "booked_hours": float(hrs_dec),
        "due_time": due_str,
        "bookings": created_list,
    }


def _compute_initiated_return_charges(bk: dict, req: Optional[ReturnBike], now: datetime) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    start_dt = bk["start_time"]
    booked_hrs_dec = to_decimal(bk["booked_hours"])
    if bk.get("monthly_pass_id"):
        actual_hrs_dec = to_decimal(max(0.01, (now - start_dt).total_seconds() / 3600.0))
        extra_hrs_dec = to_decimal(max(0.0, (now - bk["due_time"]).total_seconds() / 3600.0))
        extra_fare_dec = Decimal("0.00")
    else:
        elapsed = max(float(booked_hrs_dec), (now - start_dt).total_seconds() / 3600.0)
        actual_val = float(req.actual_hours) if (req and req.actual_hours and req.actual_hours > 0) else elapsed
        actual_hrs_dec = to_decimal(actual_val)
        extra_hrs_dec = max(Decimal("0.00"), actual_hrs_dec - booked_hrs_dec)
        extra_fare_dec = (extra_hrs_dec * to_decimal(bk["hourly_rate"])).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

    fine_dec = (extra_hrs_dec * to_decimal(bk["fine_per_hour"])).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    total_due_dec = (to_decimal(bk["fare"]) + extra_fare_dec + fine_dec).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    return actual_hrs_dec, extra_fare_dec, fine_dec, total_due_dec


@app.post("/bookings/{booking_id}/initiate-return", tags=["Bookings"])
def initiate_customer_return(
    booking_id: str,
    req: Optional[ReturnBike] = None,
    actor: dict = Depends(require_customer_or_staff),
):
    with db_cursor(commit=True) as cur:
        cur.execute(
            """SELECT bk.*, p.fine_per_hour, mp_use.pass_id AS monthly_pass_id
               FROM bookings bk JOIN pricing_config p ON p.tier_key = bk.bike_type
               LEFT JOIN monthly_pass_daily_uses mp_use ON mp_use.booking_id = bk.booking_id
               WHERE bk.booking_id = %s FOR UPDATE""",
            (booking_id,),
        )
        bk = cur.fetchone()
        if not bk:
            raise HTTPException(404, f"Booking {booking_id} not found")
        if actor["actor_type"] == "customer" and bk["user_id"] != actor["actor_id"]:
            raise HTTPException(403, "You may only initiate return for your own bookings.")
        if bk["status"] != "active":
            raise HTTPException(409, f"Booking is already in state '{bk['status']}'")
        if bk.get("group_booking_id"):
            raise HTTPException(409, "Group booking bikes must be returned all together as one group return.")

        now = india_now() if bk.get("monthly_pass_id") else datetime.now()
        now_str = now.strftime("%Y-%m-%d %H:%M:%S")
        if req and req.actual_hours is not None:
            if not math.isfinite(req.actual_hours) or req.actual_hours <= 0 or req.actual_hours > 720:
                raise HTTPException(400, "actual_hours must be positive and finite.")

        actual_hrs_dec, extra_fare_dec, fine_dec, total_due_dec = _compute_initiated_return_charges(bk, req, now)

        cur.execute(
            """UPDATE bookings
               SET actual_hours = %s, fine = %s, total_charge = %s, return_time = %s, status = 'in_return'
               WHERE booking_id = %s""",
            (actual_hrs_dec, fine_dec, total_due_dec, now_str, booking_id),
        )
        cur.execute("UPDATE bikes SET status = 'in_return' WHERE bike_id = %s", (bk["bike_id"],))

    return {
        "message": f"Return submitted for {bk['number_plate']}. Pending Staff physical bay inspection.",
        "booking_id": booking_id,
        "number_plate": bk["number_plate"],
        "actual_hours": float(actual_hrs_dec),
        "base_fare": float(bk["fare"]),
        "extra_fare": float(extra_fare_dec),
        "fine": float(fine_dec),
        "total_charge": float(total_due_dec),
        "status": "in_return",
    }


@app.post("/bookings/group/{group_booking_id}/initiate-return", tags=["Bookings"])
def initiate_group_return(
    group_booking_id: str,
    req: Optional[ReturnBike] = None,
    actor: dict = Depends(require_customer_or_staff),
):
    """Returns ALL active bikes of a group booking together in a single transaction."""
    if req and req.actual_hours is not None:
        if not math.isfinite(req.actual_hours) or req.actual_hours <= 0 or req.actual_hours > 720:
            raise HTTPException(400, "actual_hours must be positive and finite.")

    now = datetime.now()
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    total_due_all = Decimal("0.00")
    plates = []

    with db_cursor(commit=True) as cur:
        cur.execute(
            """SELECT bk.*, p.fine_per_hour, NULL AS monthly_pass_id
               FROM bookings bk JOIN pricing_config p ON p.tier_key = bk.bike_type
               WHERE bk.group_booking_id = %s AND bk.status = 'active'
               ORDER BY bk.booking_id ASC FOR UPDATE""",
            (group_booking_id,),
        )
        rows = cur.fetchall()
        if not rows:
            raise HTTPException(404, f"No active bookings found for group {group_booking_id}.")
        if actor["actor_type"] == "customer" and any(r["user_id"] != actor["actor_id"] for r in rows):
            raise HTTPException(403, "You may only return your own group rentals.")

        for bk in rows:
            actual_hrs_dec, _, fine_dec, total_due_dec = _compute_initiated_return_charges(bk, req, now)
            total_due_all += total_due_dec
            plates.append(bk["number_plate"])
            cur.execute(
                """UPDATE bookings
                   SET actual_hours = %s, fine = %s, total_charge = %s, return_time = %s, status = 'in_return'
                   WHERE booking_id = %s""",
                (actual_hrs_dec, fine_dec, total_due_dec, now_str, bk["booking_id"]),
            )
            cur.execute("UPDATE bikes SET status = 'in_return' WHERE bike_id = %s", (bk["bike_id"],))

    return {
        "message": f"All {len(rows)} bikes for group {group_booking_id} submitted for hub inspection.",
        "group_booking_id": group_booking_id,
        "bike_count": len(rows),
        "number_plates": plates,
        "total_charge": float(total_due_all.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)),
        "status": "in_return",
    }


@app.post("/bookings/{booking_id}/verify-return", tags=["Bookings"])
def admin_verify_return(
    booking_id: str,
    req: VerifyReturnRequest,
    staff: dict = Depends(require_staff),
):
    if not math.isfinite(req.damage_cost) or req.damage_cost < 0 or req.damage_cost > 500000:
        raise HTTPException(400, "Damage cost must be between ₹0 and ₹500,000.")
    dmg_dec = to_decimal(req.damage_cost)

    with db_cursor(commit=True) as cur:
        cur.execute(
            """SELECT bk.*, p.fine_per_hour, mp_use.pass_id AS monthly_pass_id
               FROM bookings bk JOIN pricing_config p ON p.tier_key = bk.bike_type
               LEFT JOIN monthly_pass_daily_uses mp_use ON mp_use.booking_id = bk.booking_id
               WHERE bk.booking_id = %s FOR UPDATE""",
            (booking_id,),
        )
        bk = cur.fetchone()
        if not bk:
            raise HTTPException(404, f"Booking {booking_id} not found")
        if bk["status"] != "in_return":
            raise HTTPException(409, f"Customer must initiate return first; booking is in state '{bk['status']}'.")

        cur.execute("SELECT * FROM bikes WHERE bike_id = %s FOR UPDATE", (bk["bike_id"],))
        bike = cur.fetchone()

        if not req.returned:
            note = (req.notes or "CUSTODY HOLD: Customer initiated return online, bike NOT physically returned at bay.").strip()
            cur.execute(
                "UPDATE bookings SET status = 'disputed', inspection_notes = %s WHERE booking_id = %s",
                (note, booking_id),
            )
            cur.execute(
                "UPDATE bikes SET status = 'custody_hold', needs_service = 1, service_started_at = NULL, current_booking_id = NULL WHERE bike_id = %s",
                (bk["bike_id"],),
            )
            return {
                "message": f"Custody Hold Activated: {bk['number_plate']} NOT returned! Locked out of bookings & service batches.",
                "booking_id": booking_id,
                "number_plate": bk["number_plate"],
                "status": "disputed",
                "bike_status": "custody_hold",
                "returned": False,
            }

        actual_hrs = float(bk["actual_hours"] or bk["booked_hours"])
        res = finalize_bike_settlement(cur, bk, bike, actual_hrs, dmg_dec, req.notes or "")
        return {
            "message": f"Return verified for {bk['number_plate']}! Total settled: ₹{res['total_charge']} (Damage added to Profit: ₹{res['damage_fee']})",
            "returned": True,
            **res,
        }


@app.post("/bookings/{booking_id}/recover-missing", tags=["Bookings"])
def staff_recover_missing_bike(
    booking_id: str,
    req: RecoverMissingRequest,
    staff: dict = Depends(require_staff),
):
    """Recovers a disputed / missing-bike custody_hold vehicle safely back into inspected settlement."""
    if not math.isfinite(req.damage_cost) or req.damage_cost < 0 or req.damage_cost > 500000:
        raise HTTPException(400, "Damage/recovery charge must be between ₹0 and ₹500,000.")
    dmg_dec = to_decimal(req.damage_cost)
    now = datetime.now()
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")

    with db_cursor(commit=True) as cur:
        cur.execute(
            """SELECT bk.*, p.fine_per_hour, mp_use.pass_id AS monthly_pass_id
               FROM bookings bk JOIN pricing_config p ON p.tier_key = bk.bike_type
               LEFT JOIN monthly_pass_daily_uses mp_use ON mp_use.booking_id = bk.booking_id
               WHERE bk.booking_id = %s FOR UPDATE""",
            (booking_id,),
        )
        bk = cur.fetchone()
        if not bk:
            raise HTTPException(404, f"Booking {booking_id} not found")
        if bk["status"] != "disputed":
            raise HTTPException(409, f"Only disputed missing-bike cases can be recovered (current status: '{bk['status']}').")

        cur.execute("SELECT * FROM bikes WHERE bike_id = %s FOR UPDATE", (bk["bike_id"],))
        bike = cur.fetchone()

        actual_hrs = float(bk["actual_hours"] or bk["booked_hours"])
        note = (req.notes or "Physically recovered by hub team from custody hold").strip()
        res = finalize_bike_settlement(cur, bk, bike, actual_hrs, dmg_dec, note)
        cur.execute("UPDATE bookings SET recovered_at = %s WHERE booking_id = %s", (now_str, booking_id))

        # Any damaged custody vehicle is routed through maintenance before reuse
        if dmg_dec > Decimal("0.00"):
            cur.execute("UPDATE bikes SET status = 'maintenance', needs_service = 1 WHERE bike_id = %s", (bk["bike_id"],))
            res["moved_to_maintenance"] = True

    return {
        "message": f"Custody Hold cleared for {bk['number_plate']}! Recovered & settled total ₹{res['total_charge']}.",
        "recovered": True,
        **res,
    }


@app.post("/bookings/group/{group_booking_id}/verify-return", tags=["Bookings"])
def admin_verify_group_return(
    group_booking_id: str,
    req: VerifyReturnRequest,
    staff: dict = Depends(require_staff),
):
    """Staff verifies physical return or marks custody hold for ALL bikes in a group order at once."""
    if not math.isfinite(req.damage_cost) or req.damage_cost < 0 or req.damage_cost > 500000:
        raise HTTPException(400, "Damage cost must be between ₹0 and ₹500,000.")
    dmg_dec = to_decimal(req.damage_cost)

    with db_cursor(commit=True) as cur:
        cur.execute(
            """SELECT bk.*, p.fine_per_hour, NULL AS monthly_pass_id
               FROM bookings bk JOIN pricing_config p ON p.tier_key = bk.bike_type
               WHERE bk.group_booking_id = %s AND bk.status = 'in_return'
               ORDER BY bk.booking_id ASC FOR UPDATE""",
            (group_booking_id,),
        )
        rows = cur.fetchall()
        if not rows:
            raise HTTPException(404, f"No pending returns found for group {group_booking_id}.")

        if not req.returned:
            note = (req.notes or f"CUSTODY HOLD (Group {group_booking_id}): Bikes NOT physically returned at bay.").strip()
            for bk in rows:
                cur.execute("UPDATE bookings SET status = 'disputed', inspection_notes = %s WHERE booking_id = %s", (note, bk["booking_id"]))
                cur.execute(
                    "UPDATE bikes SET status = 'custody_hold', needs_service = 1, service_started_at = NULL, current_booking_id = NULL WHERE bike_id = %s",
                    (bk["bike_id"],),
                )
            return {
                "message": f"Custody Hold Activated for all {len(rows)} bikes in {group_booking_id}.",
                "group_booking_id": group_booking_id,
                "bike_count": len(rows),
                "status": "disputed",
                "bike_status": "custody_hold",
                "returned": False,
            }

        total_settled_dec = Decimal("0.00")
        settled_results = []
        for idx, bk in enumerate(rows):
            cur.execute("SELECT * FROM bikes WHERE bike_id = %s FOR UPDATE", (bk["bike_id"],))
            bike = cur.fetchone()
            actual_hrs = float(bk["actual_hours"] or bk["booked_hours"])
            child_dmg = dmg_dec if idx == 0 else Decimal("0.00")
            res = finalize_bike_settlement(cur, bk, bike, actual_hrs, child_dmg, req.notes or f"Group return verified ({group_booking_id})")
            total_settled_dec += to_decimal(res["total_charge"])
            settled_results.append(res)

    return {
        "message": f"Group return {group_booking_id} ({len(rows)} bikes) verified! Total settled: ₹{float(total_settled_dec):,.2f} (Damage: ₹{float(dmg_dec):,.2f})",
        "group_booking_id": group_booking_id,
        "bike_count": len(rows),
        "total_charge": float(total_settled_dec.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)),
        "damage_fee": float(dmg_dec),
        "returned": True,
        "results": settled_results,
    }


@app.post("/bookings/group/{group_booking_id}/recover-missing", tags=["Bookings"])
def staff_recover_group_missing(
    group_booking_id: str,
    req: RecoverMissingRequest,
    staff: dict = Depends(require_staff),
):
    if not math.isfinite(req.damage_cost) or req.damage_cost < 0 or req.damage_cost > 500000:
        raise HTTPException(400, "Damage/recovery charge must be between ₹0 and ₹500,000.")
    dmg_dec = to_decimal(req.damage_cost)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    with db_cursor(commit=True) as cur:
        cur.execute(
            """SELECT bk.*, p.fine_per_hour, NULL AS monthly_pass_id
               FROM bookings bk JOIN pricing_config p ON p.tier_key = bk.bike_type
               WHERE bk.group_booking_id = %s AND bk.status = 'disputed'
               ORDER BY bk.booking_id ASC FOR UPDATE""",
            (group_booking_id,),
        )
        rows = cur.fetchall()
        if not rows:
            raise HTTPException(404, f"No custody-hold bikes found for group {group_booking_id}.")

        total_settled_dec = Decimal("0.00")
        for idx, bk in enumerate(rows):
            cur.execute("SELECT * FROM bikes WHERE bike_id = %s FOR UPDATE", (bk["bike_id"],))
            bike = cur.fetchone()
            actual_hrs = float(bk["actual_hours"] or bk["booked_hours"])
            child_dmg = dmg_dec if idx == 0 else Decimal("0.00")
            note = (req.notes or f"Group {group_booking_id} physically recovered from custody hold").strip()
            res = finalize_bike_settlement(cur, bk, bike, actual_hrs, child_dmg, note)
            cur.execute("UPDATE bookings SET recovered_at = %s WHERE booking_id = %s", (now_str, bk["booking_id"]))
            if child_dmg > Decimal("0.00"):
                cur.execute("UPDATE bikes SET status = 'maintenance', needs_service = 1 WHERE bike_id = %s", (bk["bike_id"],))
            total_settled_dec += to_decimal(res["total_charge"])

    return {
        "message": f"Custody Hold cleared for group {group_booking_id} ({len(rows)} bikes)! Total settled: ₹{float(total_settled_dec):,.2f}",
        "group_booking_id": group_booking_id,
        "recovered": True,
        "bike_count": len(rows),
        "total_charge": float(total_settled_dec.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)),
    }


@app.put("/bookings/{booking_id}/return", tags=["Bookings"])
def direct_return_disabled(booking_id: str, staff: dict = Depends(require_staff)):
    raise HTTPException(
        409,
        "Direct bypass return is disabled. Customer must request return (/initiate-return) followed by staff physical inspection (/verify-return).",
    )


# ═══════════════════════════════════════════════════════════════════════════
# 7. PRICING, MONTHLY PASSES (NO COMMUNITY LOCK!), VENDORS & USERS
# ═══════════════════════════════════════════════════════════════════════════
@app.get("/pricing", tags=["Pricing & Vendors"])
def get_pricing():
    with db_cursor() as cur:
        cur.execute("SELECT * FROM pricing_config ORDER BY engine_cc ASC, category ASC")
        return serialize_rows(cur.fetchall())


@app.put("/pricing", tags=["Pricing & Vendors"])
def update_pricing(req: PricingBulkUpdate, staff: dict = Depends(require_staff)):
    with db_cursor(commit=True) as cur:
        for item in req.tiers:
            if any(x < 0 for x in (item.individual_rate, item.group_rate, item.community_rate, item.vendor_hire_day, item.fine_per_hour)) or item.surge_multiplier <= 0:
                raise HTTPException(400, f"Invalid negative pricing rate or surge for {item.tier_key}.")
            cur.execute(
                """UPDATE pricing_config
                   SET individual_rate=%s, group_rate=%s, community_rate=%s,
                       vendor_hire_day=%s, fine_per_hour=%s, surge_multiplier=%s
                   WHERE tier_key=%s""",
                (
                    to_decimal(item.individual_rate),
                    to_decimal(item.group_rate),
                    to_decimal(item.community_rate),
                    to_decimal(item.vendor_hire_day),
                    to_decimal(item.fine_per_hour),
                    round(float(item.surge_multiplier), 2),
                    item.tier_key,
                ),
            )
    return {"message": "All tier pricing & vendor hire rates saved to MySQL", "tiers": get_pricing()}


@app.get("/monthly-pass-plans", tags=["Monthly Passes"])
def get_monthly_pass_plans():
    with db_cursor(commit=True) as cur:
        cur.execute("INSERT IGNORE INTO monthly_pass_plans (bike_type) SELECT tier_key FROM pricing_config")
        cur.execute(
            """SELECT p.tier_key AS bike_type, p.display_name, p.engine_cc, p.category,
                      mp.monthly_price, mp.updated_at
               FROM pricing_config p
               JOIN monthly_pass_plans mp ON mp.bike_type = p.tier_key
               ORDER BY p.engine_cc, p.category"""
        )
        return serialize_rows(cur.fetchall())


@app.put("/monthly-pass-plans", tags=["Monthly Passes"])
def update_monthly_pass_plans(req: MonthlyPassPlanUpdate, staff: dict = Depends(require_staff)):
    with db_cursor(commit=True) as cur:
        for item in req.plans:
            if item.monthly_price is not None and (not math.isfinite(item.monthly_price) or item.monthly_price <= 0):
                raise HTTPException(400, "A monthly pass price must be greater than zero, or left blank to disable.")
            price_dec = to_decimal(item.monthly_price) if item.monthly_price is not None else None
            cur.execute(
                """INSERT INTO monthly_pass_plans (bike_type, monthly_price)
                   SELECT tier_key, %s FROM pricing_config WHERE tier_key = %s
                   ON DUPLICATE KEY UPDATE monthly_price = VALUES(monthly_price)""",
                (price_dec, item.bike_type),
            )
            if cur.rowcount == 0:
                cur.execute("SELECT tier_key FROM pricing_config WHERE tier_key = %s", (item.bike_type,))
                if not cur.fetchone():
                    raise HTTPException(404, f"Unknown bike category: {item.bike_type}")
    return {"message": "Monthly pass prices saved.", "plans": get_monthly_pass_plans()}


def expire_monthly_passes(cur, now):
    cur.execute(
        """UPDATE monthly_passes
           SET status = 'expired'
           WHERE status IN ('active', 'cancel_requested') AND expires_at <= %s""",
        (now.strftime("%Y-%m-%d %H:%M:%S"),),
    )


@app.get("/monthly-passes/my", tags=["Monthly Passes"])
def my_monthly_passes(
    user_id: Optional[str] = Query(None),
    actor: dict = Depends(require_customer_or_staff),
):
    target_uid = (user_id or "").strip() or (actor["actor_id"] if actor["actor_type"] == "customer" else "")
    if actor["actor_type"] == "customer" and target_uid != actor["actor_id"]:
        raise HTTPException(403, "Cannot view another customer's passes.")
    if not target_uid:
        return []

    now = india_now()
    with db_cursor(commit=True) as cur:
        expire_monthly_passes(cur, now)
        cur.execute(
            """SELECT mp.*, p.display_name, p.engine_cc, p.category,
                      u.booking_id AS today_booking_id,
                      EXISTS(
                          SELECT 1 FROM bookings b
                          WHERE b.user_id = mp.user_id AND b.status IN ('active','in_return','disputed')
                      ) AS has_open_rental
               FROM monthly_passes mp
               JOIN pricing_config p ON p.tier_key = mp.bike_type
               LEFT JOIN monthly_pass_daily_uses u
                 ON u.pass_id = mp.pass_id AND u.service_date = %s
               WHERE mp.user_id = %s
               ORDER BY mp.requested_at DESC""",
            (now.date(), target_uid),
        )
        rows = serialize_rows(cur.fetchall())

    before_cutoff = now.time() < datetime.strptime("21:00", "%H:%M").time()
    for row in rows:
        row["used_today"] = bool(row.pop("today_booking_id"))
        row["has_open_rental"] = bool(row["has_open_rental"])
        row["can_use_today"] = (
            row["status"] in ("active", "cancel_requested")
            and not row["used_today"]
            and not row["has_open_rental"]
            and before_cutoff
        )
    return rows


@app.post("/monthly-passes", tags=["Monthly Passes"])
def request_monthly_pass(
    req: MonthlyPassRequest,
    actor: dict = Depends(require_customer_or_staff),
):
    if actor["actor_type"] == "customer" and req.user_id != actor["actor_id"]:
        raise HTTPException(403, "Cannot request a monthly pass for another account.")
    if req.user_type not in ("individual", "group", "community"):
        raise HTTPException(400, "user_type must be individual, group, or community")

    now = india_now()
    pass_id = f"MP-{now.strftime('%m%d')}-{uuid.uuid4().hex[:8].upper()}"
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT user_id FROM users WHERE user_id = %s FOR UPDATE", (req.user_id,))
        if not cur.fetchone():
            raise HTTPException(404, "Customer account not found. Please log in again.")

        expire_monthly_passes(cur, now)
        cur.execute(
            """SELECT pass_id FROM monthly_passes
               WHERE user_id = %s AND status IN ('pending','active','cancel_requested')
               LIMIT 1 FOR UPDATE""",
            (req.user_id,),
        )
        if cur.fetchone():
            raise HTTPException(409, "You already have a pending or active monthly pass.")

        cur.execute("SELECT monthly_price FROM monthly_pass_plans WHERE bike_type = %s FOR UPDATE", (req.bike_type,))
        plan = cur.fetchone()
        if not plan:
            raise HTTPException(400, f"Unknown bike category: {req.bike_type}")
        if plan["monthly_price"] is None or to_decimal(plan["monthly_price"]) <= Decimal("0.00"):
            raise HTTPException(409, "Monthly pricing is not configured for this bike category yet.")

        cur.execute(
            """INSERT INTO monthly_passes (pass_id, user_id, user_type, bike_type, monthly_price, status, requested_at)
               VALUES (%s,%s,%s,%s,%s,'pending',%s)""",
            (pass_id, req.user_id, req.user_type, req.bike_type, to_decimal(plan["monthly_price"]), now),
        )
    return {
        "message": "Pass request submitted. It becomes active after the owner confirms offline payment.",
        "pass_id": pass_id,
        "status": "pending",
        "monthly_price": float(plan["monthly_price"]),
    }


@app.get("/monthly-passes", tags=["Monthly Passes"])
def list_monthly_passes(staff: dict = Depends(require_staff)):
    now = india_now()
    with db_cursor(commit=True) as cur:
        expire_monthly_passes(cur, now)
        cur.execute(
            """SELECT mp.*, u.name AS user_name, u.phone AS user_phone,
                      p.display_name, p.engine_cc,
                      (SELECT COUNT(*) FROM monthly_pass_daily_uses daily_use
                       WHERE daily_use.pass_id = mp.pass_id) AS days_used
               FROM monthly_passes mp
               JOIN users u ON u.user_id = mp.user_id
               JOIN pricing_config p ON p.tier_key = mp.bike_type
               ORDER BY FIELD(mp.status, 'pending','cancel_requested','active','expired','cancelled'),
                        mp.requested_at DESC"""
        )
        return serialize_rows(cur.fetchall())


@app.post("/monthly-passes/{pass_id}/activate", tags=["Monthly Passes"])
def activate_monthly_pass(pass_id: str, staff: dict = Depends(require_staff)):
    now = india_now()
    expires = now + timedelta(days=30)
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM monthly_passes WHERE pass_id = %s FOR UPDATE", (pass_id,))
        mp = cur.fetchone()
        if not mp:
            raise HTTPException(404, "Monthly pass request not found.")
        if mp["status"] != "pending":
            raise HTTPException(409, f"Only pending requests can be activated; current status is {mp['status']}.")

        cur.execute(
            """SELECT pass_id FROM monthly_passes
               WHERE user_id = %s AND pass_id <> %s AND status IN ('active','cancel_requested')
               LIMIT 1 FOR UPDATE""",
            (mp["user_id"], pass_id),
        )
        if cur.fetchone():
            raise HTTPException(409, "Customer already has an active monthly pass.")

        cur.execute(
            "UPDATE monthly_passes SET status = 'active', activated_at = %s, expires_at = %s WHERE pass_id = %s",
            (now, expires, pass_id),
        )
        cur.execute(
            """INSERT IGNORE INTO financial_ledger (entry_type, category, sub_category, reference_id, vendor_id, amount, description, entry_date)
               VALUES ('revenue', 'Monthly Pass', %s, %s, NULL, %s, %s, %s)""",
            (mp["bike_type"], f"MP-{pass_id}", to_decimal(mp["monthly_price"]), f"Offline payment confirmed for monthly pass {pass_id}.", now.date()),
        )
    return {
        "message": "Payment confirmed and monthly pass activated.",
        "pass_id": pass_id,
        "status": "active",
        "activated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "expires_at": expires.strftime("%Y-%m-%d %H:%M:%S"),
    }


@app.post("/monthly-passes/{pass_id}/cancel-request", tags=["Monthly Passes"])
def request_monthly_pass_cancellation(
    pass_id: str,
    user_id: Optional[str] = Query(None),
    actor: dict = Depends(require_customer_or_staff),
):
    target_uid = (user_id or "").strip() or (actor["actor_id"] if actor["actor_type"] == "customer" else "")
    if actor["actor_type"] == "customer" and target_uid != actor["actor_id"]:
        raise HTTPException(403, "Cannot cancel another user's pass.")
    now = india_now()
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM monthly_passes WHERE pass_id = %s AND user_id = %s FOR UPDATE", (pass_id, target_uid))
        mp = cur.fetchone()
        if not mp:
            raise HTTPException(404, "Monthly pass not found.")
        if mp["status"] == "pending":
            cur.execute("UPDATE monthly_passes SET status = 'cancelled', cancelled_at = %s WHERE pass_id = %s", (now, pass_id))
            return {"message": "Pending pass request cancelled.", "status": "cancelled"}
        if mp["status"] == "active":
            cur.execute("UPDATE monthly_passes SET status = 'cancel_requested', cancellation_requested_at = %s WHERE pass_id = %s", (now, pass_id))
            return {"message": "Cancellation requested; remains active until owner review.", "status": "cancel_requested"}
        raise HTTPException(409, f"Cannot cancel pass from status '{mp['status']}'.")


@app.post("/monthly-passes/{pass_id}/cancel", tags=["Monthly Passes"])
def cancel_monthly_pass(pass_id: str, staff: dict = Depends(require_staff)):
    now = india_now()
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT status FROM monthly_passes WHERE pass_id = %s FOR UPDATE", (pass_id,))
        mp = cur.fetchone()
        if not mp:
            raise HTTPException(404, "Monthly pass not found.")
        if mp["status"] not in ("pending", "active", "cancel_requested"):
            raise HTTPException(409, f"Cannot cancel pass from status '{mp['status']}'.")
        cur.execute("UPDATE monthly_passes SET status = 'cancelled', cancelled_at = %s WHERE pass_id = %s", (now, pass_id))
    return {"message": "Monthly pass cancelled.", "status": "cancelled"}


@app.post("/monthly-passes/{pass_id}/keep-active", tags=["Monthly Passes"])
def keep_monthly_pass_active(pass_id: str, staff: dict = Depends(require_staff)):
    now = india_now()
    expired = False
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT status, expires_at FROM monthly_passes WHERE pass_id = %s FOR UPDATE", (pass_id,))
        mp = cur.fetchone()
        if not mp:
            raise HTTPException(404, "Monthly pass not found.")
        if mp["status"] != "cancel_requested":
            raise HTTPException(409, "Only passes with a cancellation request can be kept active.")
        if not mp["expires_at"] or mp["expires_at"] <= now:
            cur.execute("UPDATE monthly_passes SET status = 'expired' WHERE pass_id = %s", (pass_id,))
            expired = True
        else:
            cur.execute("UPDATE monthly_passes SET status = 'active', cancellation_requested_at = NULL WHERE pass_id = %s", (pass_id,))
    if expired:
        raise HTTPException(409, "Pass already expired.")
    return {"message": "Cancellation declined; pass remains active.", "status": "active"}


@app.get("/vendors", tags=["Pricing & Vendors"])
def list_vendors(staff: dict = Depends(require_staff)):
    with db_cursor() as cur:
        cur.execute(
            """SELECT v.*,
                      ROUND(GREATEST(0, v.amount_due - v.amount_paid), 2) AS amount_left,
                      DATEDIFF(v.payment_deadline, CURDATE()) AS days_to_deadline,
                      COALESCE(b_agg.live_bike_count, 0) AS live_bike_count,
                      COALESCE(f_agg.total_paid_inr, 0) AS total_paid_inr
               FROM vendors v
               LEFT JOIN (SELECT vendor_id, COUNT(*) AS live_bike_count FROM bikes GROUP BY vendor_id) b_agg
                 ON v.vendor_id = b_agg.vendor_id
               LEFT JOIN (SELECT vendor_id, ROUND(SUM(amount), 2) AS total_paid_inr FROM financial_ledger WHERE entry_type='expense' GROUP BY vendor_id) f_agg
                 ON v.vendor_id = f_agg.vendor_id
               ORDER BY v.vendor_id ASC"""
        )
        return serialize_rows(cur.fetchall())


@app.post("/vendors", tags=["Pricing & Vendors"])
def add_vendor(req: VendorCreate, staff: dict = Depends(require_staff)):
    if req.bikes_supplied < 0 or req.hire_rate_day_avg <= 0:
        raise HTTPException(400, "Invalid vendor bike count or hire rate.")
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT COUNT(*) AS cnt FROM vendors")
        nxt = cur.fetchone()["cnt"] + 1
        vid = f"V{nxt:03d}"
        monthly = (to_decimal(req.bikes_supplied) * to_decimal(req.hire_rate_day_avg) * Decimal("30.00")).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        dl = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")
        cur.execute(
            """INSERT INTO vendors (vendor_id, name, contact, city, fleet_split_pct, bikes_supplied, bike_types, hire_rate_day_avg, monthly_contract, amount_due, amount_paid, payment_deadline, status)
               VALUES (%s,%s,%s,%s,0.00,%s,%s,%s,%s,%s,0.00,%s,'active')""",
            (vid, req.name.strip(), req.contact.strip(), req.city.strip(), req.bikes_supplied, req.bike_types, to_decimal(req.hire_rate_day_avg), monthly, monthly, dl),
        )
    return {"message": "Vendor registered in MySQL", "vendor_id": vid}


@app.post("/vendors/{vendor_id}/payout", tags=["Pricing & Vendors"])
def record_vendor_payout(
    vendor_id: str,
    req: VendorPayoutCreate,
    x_idempotency_key: Optional[str] = Header(None),
    staff: dict = Depends(require_staff),
):
    if not isinstance(req.amount, (int, float)) or not math.isfinite(req.amount) or req.amount <= 0:
        raise HTTPException(400, "Payout amount must be a finite positive number.")
    pay_dec = to_decimal(req.amount)
    if pay_dec <= Decimal("0.00"):
        raise HTTPException(400, "Payout amount must be at least ₹0.01.")

    idem = (req.idempotency_key or x_idempotency_key or "").strip()
    today_str = datetime.now().strftime("%Y-%m-%d")

    with db_cursor(commit=True) as cur:
        if idem:
            ref_id = f"PAY-{vendor_id}-{idem[:36]}"
            cur.execute("SELECT entry_id, amount FROM financial_ledger WHERE reference_id = %s", (ref_id,))
            dup = cur.fetchone()
            if dup:
                cur.execute("SELECT name, amount_due, amount_paid FROM vendors WHERE vendor_id = %s", (vendor_id,))
                vd = cur.fetchone()
                rem_left = (to_decimal(vd["amount_due"]) - to_decimal(vd["amount_paid"])).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                return {
                    "message": f"Payout already recorded (idempotent replay) for {vd['name']}.",
                    "idempotent_replay": True,
                    "vendor_id": vendor_id,
                    "amount_paid_now": float(to_decimal(dup["amount"])),
                    "total_paid": float(to_decimal(vd["amount_paid"])),
                    "amount_left": float(rem_left),
                }
        else:
            ref_id = f"PAY-{vendor_id}-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"

        cur.execute("SELECT name, amount_due, amount_paid, payment_deadline FROM vendors WHERE vendor_id = %s FOR UPDATE", (vendor_id,))
        v = cur.fetchone()
        if not v:
            raise HTTPException(404, f"Vendor {vendor_id} not found")

        due_dec = to_decimal(v["amount_due"])
        paid_dec = to_decimal(v["amount_paid"])
        left_dec = max(Decimal("0.00"), (due_dec - paid_dec).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP))
        if left_dec <= Decimal("0.00"):
            raise HTTPException(409, f"{v['name']} balance is already fully paid (₹0.00 left).")
        if pay_dec > left_dec:
            raise HTTPException(400, f"Cannot pay ₹{pay_dec}: only ₹{left_dec:,.2f} is left before deadline {v['payment_deadline']}.")

        new_paid_dec = (paid_dec + pay_dec).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        new_left_dec = max(Decimal("0.00"), (due_dec - new_paid_dec).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP))

        cur.execute("UPDATE vendors SET amount_paid = %s WHERE vendor_id = %s", (new_paid_dec, vendor_id))
        cur.execute(
            """INSERT INTO financial_ledger (entry_type, category, sub_category, reference_id, vendor_id, amount, description, entry_date)
               VALUES ('expense','Vendor Vehicle Hire',%s,%s,%s,%s,%s,%s)""",
            (
                v["name"], ref_id, vendor_id, pay_dec,
                req.description or f"Partial/Full hire settlement to {v['name']} (Remaining: Rs.{new_left_dec:,.2f})", today_str,
            ),
        )

    return {
        "message": f"Paid ₹{float(pay_dec):,.2f} to {v['name']}. Amount Left: ₹{float(new_left_dec):,.2f}",
        "vendor_id": vendor_id,
        "amount_paid_now": float(pay_dec),
        "total_paid": float(new_paid_dec),
        "amount_left": float(new_left_dec),
    }


@app.get("/users", tags=["Users"])
def list_users(staff: dict = Depends(require_staff)):
    with db_cursor() as cur:
        cur.execute("SELECT * FROM users ORDER BY created_at DESC")
        return serialize_rows(cur.fetchall())


@app.get("/users/count", tags=["Users"])
def count_users(staff: dict = Depends(require_staff)):
    with db_cursor() as cur:
        cur.execute("SELECT COUNT(*) AS total_users FROM users")
        return {"total_users": int(cur.fetchone()["total_users"])}


@app.post("/users", tags=["Users"])
def create_user(req: UserCreate, staff: dict = Depends(require_staff)):
    if req.user_type not in ("individual", "group", "community"):
        raise HTTPException(400, "user_type must be individual, group, or community")
    with db_cursor(commit=True) as cur:
        cur.execute(
            """INSERT INTO users (user_id, name, user_type, phone)
               VALUES (%s,%s,%s,%s)
               ON DUPLICATE KEY UPDATE name=VALUES(name), user_type=VALUES(user_type), phone=VALUES(phone)""",
            (req.user_id, req.name, req.user_type, req.phone or ""),
        )
    return {"message": "User saved in MySQL", "user_id": req.user_id}
