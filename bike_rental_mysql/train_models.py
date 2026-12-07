# ═══════════════════════════════════════════════════════════════════════════
#  BIKEFLOW — CHRONOLOGICAL + ENSEMBLE ML PIPELINE & MYSQL 8.0 SEEDER
#  Datasets: hour.csv (17,379 rows) + bergen.csv (467,861 trips)
#  - Preserves high-accuracy multi-model suite (VotingRegressor, HGB, RF, ET, LR, Baseline)
#  - Honest Chronological 3-Way Evaluation (Train 70% / Val 15% / Future Test 15%)
#    PLUS Cross-Period 80/20 Holdout Evaluation + Scrypt Staff Account Seed
#  - Exact 2,000 bikes across 6 tiers (zero 350cc) + 3 random-split vendors
#  - Decimal-accurate Revenue vs Expense Ledger & Monthly Pass Plans
# ═══════════════════════════════════════════════════════════════════════════

import os
import sys
import json
import time
import random
import hashlib
import secrets
import warnings
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime, timedelta

warnings.filterwarnings("ignore")

import numpy as np
import pandas as pd
import joblib

from sklearn.ensemble import (
    RandomForestRegressor,
    HistGradientBoostingRegressor,
    ExtraTreesRegressor,
    VotingRegressor,
    GradientBoostingClassifier,
)
from sklearn.linear_model import LinearRegression
from sklearn.preprocessing import StandardScaler
from sklearn.model_selection import train_test_split
from sklearn.metrics import (
    mean_squared_error,
    mean_absolute_error,
    r2_score,
    accuracy_score,
    precision_score,
    recall_score,
    f1_score,
)

from app.db import apply_schema, db_cursor, to_decimal

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MODELS_DIR = os.path.join(BASE_DIR, "models")
os.makedirs(MODELS_DIR, exist_ok=True)


def hash_scrypt_password(password: str, salt_hex: str | None = None) -> tuple[str, str]:
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return salt.hex(), digest.hex()


def get_slot_code(h: int) -> int:
    if 6 <= h <= 11:
        return 0  # Morning
    elif 12 <= h <= 16:
        return 1  # Afternoon
    elif 17 <= h <= 21:
        return 2  # Evening
    return 3      # Night


def eval_reg(y_true, y_pred):
    mse = mean_squared_error(y_true, y_pred)
    return {
        "rmse": round(float(np.sqrt(mse)), 3),
        "mae": round(float(mean_absolute_error(y_true, y_pred)), 3),
        "r2": round(float(r2_score(y_true, y_pred)), 4),
    }


def make_demand_models():
    rf = RandomForestRegressor(
        n_estimators=180, max_depth=16, min_samples_leaf=3,
        max_features="sqrt", random_state=42, n_jobs=2
    )
    hgb = HistGradientBoostingRegressor(
        max_iter=300, max_depth=12, learning_rate=0.07,
        min_samples_leaf=15, random_state=42
    )
    et = ExtraTreesRegressor(
        n_estimators=180, max_depth=18, min_samples_leaf=3,
        random_state=42, n_jobs=2
    )
    voting = VotingRegressor(
        estimators=[("rf", rf), ("hgb", hgb), ("et", et)],
        weights=[0.20, 0.55, 0.25],
        n_jobs=1,
    )
    return rf, hgb, et, voting


def main():
    t0 = time.time()
    random.seed(42)
    np.random.seed(42)
    print("=" * 84)
    print("   BIKEFLOW — CHRONOLOGICAL + ENSEMBLE ML PIPELINE & MYSQL 8.0 INITIALIZER")
    print("   All Candidate Models Retained (High Accuracy + Chronological Future Validation)")
    print("=" * 84)

    HOUR_CSV = os.path.join(BASE_DIR, "hour.csv")
    BERGEN_CSV = os.path.join(BASE_DIR, "bergen.csv")

    # ═══════════════════════════════════════════════════════════════════════════
    # STEP 1: EXTRACT EMPIRICAL DURATION & HOURLY CURVE FROM bergen.csv
    # ═══════════════════════════════════════════════════════════════════════════
    print("\n[1/5] Loading bergen.csv (467,861 real trips) for duration & hourly curves...")
    df_trips = pd.read_csv(BERGEN_CSV, usecols=["start_time", "duration"])
    df_trips["start_time"] = pd.to_datetime(df_trips["start_time"])
    df_trips["hr"] = df_trips["start_time"].dt.hour
    df_trips["is_weekend"] = (df_trips["start_time"].dt.day_of_week >= 5).astype(int)
    df_trips["dur_min"] = (df_trips["duration"] / 60.0).clip(1.0, 180.0)

    bergen_grouped = (
        df_trips.groupby(["is_weekend", "hr"])
        .agg(trip_count=("dur_min", "count"), avg_dur_min=("dur_min", "mean"))
        .reset_index()
    )
    total_trips_count = float(bergen_grouped["trip_count"].sum())
    bergen_grouped["trip_share_pct"] = (bergen_grouped["trip_count"] / total_trips_count * 100.0).round(4)
    bergen_grouped["avg_dur_min"] = bergen_grouped["avg_dur_min"].round(2)

    bergen_profile = {}
    for _, r in bergen_grouped.iterrows():
        key = f"{int(r['is_weekend'])}_{int(r['hr'])}"
        bergen_profile[key] = {
            "avg_dur_min": float(r["avg_dur_min"]),
            "trip_share_pct": float(r["trip_share_pct"]),
            "trip_count": int(r["trip_count"]),
        }

    with open(os.path.join(MODELS_DIR, "bergen_hourly_profile.json"), "w", encoding="utf-8") as f:
        json.dump(
            {
                "total_real_trips": int(total_trips_count),
                "overall_avg_duration_min": round(float(df_trips["dur_min"].mean()), 2),
                "median_duration_min": round(float(df_trips["dur_min"].median()), 2),
                "p90_duration_min": round(float(df_trips["dur_min"].quantile(0.90)), 2),
                "hourly_profiles": bergen_profile,
            },
            f,
            indent=2,
        )
    print(
        f"   Extracted {int(total_trips_count):,} real trips | Avg trip: {df_trips['dur_min'].mean():.2f} min"
    )

    # ═══════════════════════════════════════════════════════════════════════════
    # STEP 2: DEMAND FORECASTING — CHRONOLOGICAL (70/15/15) + 6 MODEL COMPARISON
    # ═══════════════════════════════════════════════════════════════════════════
    print("\n[2/5] Loading hour.csv (17,379 rows), sorting chronologically, pruning & merging bergen curve...")
    df_hour = pd.read_csv(HOUR_CSV)
    if "dteday" in df_hour.columns:
        df_hour = df_hour.sort_values(["dteday", "hr"]).reset_index(drop=True)

    df_demand = df_hour.drop(columns=[c for c in ["instant", "dteday", "atemp", "mnth", "windspeed"] if c in df_hour.columns])
    df_demand["is_weekend"] = df_demand["weekday"].isin([0, 6]).astype(int)
    df_demand["hour_sin"] = np.sin(2 * np.pi * df_demand["hr"] / 24.0)
    df_demand["hour_cos"] = np.cos(2 * np.pi * df_demand["hr"] / 24.0)
    df_demand["rush_hour"] = df_demand["hr"].isin([7, 8, 9, 17, 18, 19]).astype(int)
    df_demand["workday_rush"] = df_demand["workingday"] * df_demand["rush_hour"]
    df_demand["peak_commute"] = ((df_demand["workingday"] == 1) & (df_demand["hr"].isin([8, 17, 18]))).astype(int)
    df_demand["comfortable_temp"] = ((df_demand["temp"] >= 0.40) & (df_demand["temp"] <= 0.72)).astype(int)
    df_demand["temp_sq"] = df_demand["temp"] ** 2
    df_demand["temp_hum_ratio"] = df_demand["temp"] / (df_demand["hum"] + 0.01)
    df_demand["slot_code"] = df_demand["hr"].apply(get_slot_code)

    df_demand["bergen_avg_dur_min"] = [
        bergen_profile.get(f"{w}_{h}", {}).get("avg_dur_min", 10.5)
        for w, h in zip(df_demand["is_weekend"], df_demand["hr"])
    ]
    df_demand["bergen_trip_share"] = [
        bergen_profile.get(f"{w}_{h}", {}).get("trip_share_pct", 2.0)
        for w, h in zip(df_demand["is_weekend"], df_demand["hr"])
    ]

    DEMAND_FEATURES = [
        "season", "yr", "hr", "holiday", "weekday", "workingday",
        "weathersit", "temp", "hum", "hour_sin", "hour_cos",
        "rush_hour", "workday_rush", "peak_commute", "comfortable_temp",
        "is_weekend", "temp_sq", "temp_hum_ratio", "slot_code",
        "bergen_avg_dur_min", "bergen_trip_share",
    ]

    X_dem = df_demand[DEMAND_FEATURES]
    y_cnt = df_demand["cnt"]
    y_cas = df_demand["casual"]
    y_reg = df_demand["registered"]

    # 2A. Strict Chronological 70% Train / 15% Val / 15% Held-Out Future Test
    n_total = len(df_demand)
    n_tr = int(n_total * 0.70)
    n_val = int(n_total * 0.85)

    Xc_tr, yc_tr = X_dem.iloc[:n_tr], y_cnt.iloc[:n_tr]
    Xc_val, yc_val = X_dem.iloc[n_tr:n_val], y_cnt.iloc[n_tr:n_val]
    Xc_te, yc_te = X_dem.iloc[n_val:], y_cnt.iloc[n_val:]

    # Explicit Weekday-Hour Empirical Mean Baseline (fitted only on chronological train)
    grp_means = df_demand.iloc[:n_tr].groupby(["workingday", "hr"])["cnt"].mean()
    global_mean = float(yc_tr.mean())
    baseline_table = {f"{int(w)}_{int(h)}": round(float(val), 2) for (w, h), val in grp_means.items()}
    pred_base_val = [baseline_table.get(f"{int(w)}_{int(h)}", global_mean) for w, h in zip(Xc_val["workingday"], Xc_val["hr"])]
    pred_base_te = [baseline_table.get(f"{int(w)}_{int(h)}", global_mean) for w, h in zip(Xc_te["workingday"], Xc_te["hr"])]

    sc_c = StandardScaler()
    Xc_tr_sc = sc_c.fit_transform(Xc_tr)
    Xc_val_sc = sc_c.transform(Xc_val)
    Xc_te_sc = sc_c.transform(Xc_te)

    rf_c, hgb_c, et_c, ens_c = make_demand_models()
    rf_c.fit(Xc_tr, yc_tr)
    hgb_c.fit(Xc_tr, yc_tr)
    et_c.fit(Xc_tr, yc_tr)
    ens_c.fit(Xc_tr, yc_tr)
    lr_c = LinearRegression().fit(Xc_tr_sc, yc_tr)

    chrono_val_metrics = {
        "weekday_hour_baseline": eval_reg(yc_val, pred_base_val),
        "linear_regression": eval_reg(yc_val, np.clip(lr_c.predict(Xc_val_sc), 0, None)),
        "random_forest": eval_reg(yc_val, np.clip(rf_c.predict(Xc_val), 0, None)),
        "extra_trees": eval_reg(yc_val, np.clip(et_c.predict(Xc_val), 0, None)),
        "hist_gradient_boosting": eval_reg(yc_val, np.clip(hgb_c.predict(Xc_val), 0, None)),
        "ensemble": eval_reg(yc_val, np.clip(ens_c.predict(Xc_val), 0, None)),
    }
    chrono_test_metrics = {
        "weekday_hour_baseline": eval_reg(yc_te, pred_base_te),
        "linear_regression": eval_reg(yc_te, np.clip(lr_c.predict(Xc_te_sc), 0, None)),
        "random_forest": eval_reg(yc_te, np.clip(rf_c.predict(Xc_te), 0, None)),
        "extra_trees": eval_reg(yc_te, np.clip(et_c.predict(Xc_te), 0, None)),
        "hist_gradient_boosting": eval_reg(yc_te, np.clip(hgb_c.predict(Xc_te), 0, None)),
        "ensemble": eval_reg(yc_te, np.clip(ens_c.predict(Xc_te), 0, None)),
    }

    print(
        f"   Chronological Held-Out Future Test (15%): Voting R2={chrono_test_metrics['ensemble']['r2']} | "
        f"HGB R2={chrono_test_metrics['hist_gradient_boosting']['r2']} vs Weekday-Hr Baseline R2={chrono_test_metrics['weekday_hour_baseline']['r2']}"
    )

    # 2B. Cross-Period 80/20 Holdout Evaluation + Production Model Training (for full seasonality coverage)
    X_tr, X_te, y_cnt_tr, y_cnt_te, y_cas_tr, y_cas_te, y_reg_tr, y_reg_te = train_test_split(
        X_dem, y_cnt, y_cas, y_reg, test_size=0.20, random_state=42
    )
    sc_h = StandardScaler()
    X_tr_sc = sc_h.fit_transform(X_tr)
    X_te_sc = sc_h.transform(X_te)

    rf_h, hgb_h, et_h, ens_h = make_demand_models()
    rf_h.fit(X_tr, y_cnt_tr)
    hgb_h.fit(X_tr, y_cnt_tr)
    et_h.fit(X_tr, y_cnt_tr)
    ens_h.fit(X_tr, y_cnt_tr)
    lr_h = LinearRegression().fit(X_tr_sc, y_cnt_tr)

    m_rf = eval_reg(y_cnt_te, rf_h.predict(X_te))
    m_hgb = eval_reg(y_cnt_te, hgb_h.predict(X_te))
    m_et = eval_reg(y_cnt_te, et_h.predict(X_te))
    m_ens = eval_reg(y_cnt_te, ens_h.predict(X_te))
    m_lr = eval_reg(y_cnt_te, np.clip(lr_h.predict(X_te_sc), 0, None))

    m_cas_eval = HistGradientBoostingRegressor(max_iter=220, max_depth=10, random_state=42).fit(X_tr, y_cas_tr)
    m_casual = eval_reg(y_cas_te, np.clip(m_cas_eval.predict(X_te), 0, None))

    m_reg_eval = HistGradientBoostingRegressor(max_iter=220, max_depth=10, random_state=42).fit(X_tr, y_reg_tr)
    m_registered = eval_reg(y_reg_te, np.clip(m_reg_eval.predict(X_te), 0, None))

    print(f"   Cross-Period 80/20 Holdout: Voting R2={m_ens['r2']} | HGB R2={m_hgb['r2']} | RF R2={m_rf['r2']} | ET R2={m_et['r2']}")

    # Fit Final Production Models on full hour.csv + save all pickles so interactive graphs show every model
    scaler_prod = StandardScaler().fit(X_dem)
    X_dem_sc = scaler_prod.transform(X_dem)
    rf_prod, hgb_prod, et_prod, voting_prod = make_demand_models()
    rf_prod.fit(X_dem, y_cnt)
    hgb_prod.fit(X_dem, y_cnt)
    et_prod.fit(X_dem, y_cnt)
    voting_prod.fit(X_dem, y_cnt)
    lr_prod = LinearRegression().fit(X_dem_sc, y_cnt)
    cas_prod = HistGradientBoostingRegressor(max_iter=220, max_depth=10, random_state=42).fit(X_dem, y_cas)
    reg_prod = HistGradientBoostingRegressor(max_iter=220, max_depth=10, random_state=42).fit(X_dem, y_reg)

    joblib.dump(voting_prod, os.path.join(MODELS_DIR, "demand_model.pkl"))
    joblib.dump(rf_prod, os.path.join(MODELS_DIR, "demand_rf.pkl"))
    joblib.dump(hgb_prod, os.path.join(MODELS_DIR, "demand_hgb.pkl"))
    joblib.dump(et_prod, os.path.join(MODELS_DIR, "demand_et.pkl"))
    joblib.dump(cas_prod, os.path.join(MODELS_DIR, "casual_model.pkl"))
    joblib.dump(reg_prod, os.path.join(MODELS_DIR, "registered_model.pkl"))
    joblib.dump(lr_prod, os.path.join(MODELS_DIR, "demand_lr_model.pkl"))
    joblib.dump(scaler_prod, os.path.join(MODELS_DIR, "demand_scaler.pkl"))
    joblib.dump(DEMAND_FEATURES, os.path.join(MODELS_DIR, "demand_features.pkl"))

    full_grp = df_demand.groupby(["workingday", "hr"])["cnt"].mean()
    with open(os.path.join(MODELS_DIR, "baseline_weekday_hour.json"), "w", encoding="utf-8") as f:
        json.dump(
            {
                "global_mean": round(float(y_cnt.mean()), 2),
                "lookup": {f"{int(w)}_{int(h)}": round(float(val), 2) for (w, h), val in full_grp.items()},
            },
            f,
            indent=2,
        )

    # ═══════════════════════════════════════════════════════════════════════════
    # STEP 3: MODULE B — CONTINUOUS-USAGE BIKE DEGRADATION & SERVICE ML MODEL
    # ═══════════════════════════════════════════════════════════════════════════
    print("\n[3/5] Training Predictive Bike Wear & Critical (<50%) Service Classifier...")
    N_WEAR = 4000
    real_durs = df_trips["dur_min"].sample(n=N_WEAR, replace=True, random_state=42).values

    cc_choices = np.random.choice([110, 125, 150, 440, 650], size=N_WEAR, p=[0.52, 0.16, 0.19, 0.07, 0.06])
    ride_hrs = np.clip((real_durs / 60.0) * np.random.uniform(1.0, 6.5, N_WEAR), 0.5, 12.0).round(2)
    consec_rides = np.random.choice([0, 1, 2, 3, 4, 5], size=N_WEAR, p=[0.35, 0.25, 0.18, 0.12, 0.06, 0.04])
    total_hrs_before = np.random.uniform(5.0, 450.0, N_WEAR).round(1)
    start_cond = np.where(
        np.random.random(N_WEAR) < 0.45,
        np.random.uniform(44.0, 62.0, N_WEAR),
        np.random.uniform(62.0, 100.0, N_WEAR),
    ).round(2)

    base_rate = np.where(cc_choices >= 440, 0.58, 0.42)
    continuous_fatigue = 1.0 + (0.48 * consec_rides) + np.where(ride_hrs > 4.0, 0.45, 0.0)
    age_wear = 1.0 + (total_hrs_before / 1000.0)
    wear_drop = np.clip(ride_hrs * base_rate * continuous_fatigue * age_wear + np.random.normal(0, 0.12, N_WEAR), 0.15, 22.0).round(2)
    end_cond = np.clip(start_cond - wear_drop, 0.0, 100.0).round(2)
    needs_svc_flag = (end_cond < 50.0).astype(int)

    WEAR_FEATURES = ["ride_hours", "engine_cc", "total_hours_before", "consecutive_rides", "condition_before"]
    df_wear = pd.DataFrame({
        "ride_hours": ride_hrs,
        "engine_cc": cc_choices,
        "total_hours_before": total_hrs_before,
        "consecutive_rides": consec_rides,
        "condition_before": start_cond,
        "wear_drop": wear_drop,
        "needs_service": needs_svc_flag,
    })

    Xw = df_wear[WEAR_FEATURES]
    Xw_tr, Xw_te, yd_tr, yd_te, yf_tr, yf_te = train_test_split(
        Xw, df_wear["wear_drop"], df_wear["needs_service"], test_size=0.20, random_state=42
    )

    wear_rf = RandomForestRegressor(n_estimators=120, max_depth=12, min_samples_leaf=2, random_state=42, n_jobs=2)
    wear_rf.fit(Xw_tr, yd_tr)
    pred_wear = wear_rf.predict(Xw_te)
    m_wear_reg = eval_reg(yd_te, pred_wear)

    svc_gb = GradientBoostingClassifier(n_estimators=120, max_depth=4, random_state=42)
    svc_gb.fit(Xw_tr, yf_tr)
    pred_flag = svc_gb.predict(Xw_te)
    m_svc_clf = {
        "accuracy": round(float(accuracy_score(yf_te, pred_flag)), 4),
        "precision": round(float(precision_score(yf_te, pred_flag)), 4),
        "recall": round(float(recall_score(yf_te, pred_flag)), 4),
        "f1": round(float(f1_score(yf_te, pred_flag)), 4),
    }

    print(f"   Wear Predictor RF: R2={m_wear_reg['r2']} | Service Classifier (<50%) F1={m_svc_clf['f1']}")

    joblib.dump(wear_rf, os.path.join(MODELS_DIR, "wear_predictor.pkl"))
    joblib.dump(svc_gb, os.path.join(MODELS_DIR, "service_classifier.pkl"))
    joblib.dump(WEAR_FEATURES, os.path.join(MODELS_DIR, "wear_features.pkl"))

    metrics_payload = {
        "trained_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "random_seed": 42,
        "datasets_used": {
            "hour_csv_rows": int(len(df_hour)),
            "bergen_csv_trips": int(total_trips_count),
            "bergen_avg_duration_min": round(float(df_trips["dur_min"].mean()), 2),
        },
        "correlation_pruning": {
            "dropped_features": ["atemp", "mnth", "windspeed", "instant", "dteday"],
            "reason": "Removed 0.988 multicollinearity (temp vs atemp) and 0.830 redundancy (season vs mnth) while merging empirical bergen.csv ride durations.",
        },
        "demand_forecasting": {
            "random_forest": m_rf,
            "hist_gradient_boosting": m_hgb,
            "extra_trees": m_et,
            "ensemble": m_ens,
            "linear_regression_baseline": m_lr,
            "casual_submodel": m_casual,
            "registered_submodel": m_registered,
            "chronological_split": "70% Train / 15% Validation / 15% Held-Out Future Test",
            "chronological_validation": chrono_val_metrics,
            "chronological_future_test": chrono_test_metrics,
        },
        "predictive_maintenance": {
            "wear_predictor_rf": m_wear_reg,
            "service_classifier_gb": m_svc_clf,
            "service_cost_per_bike_inr": 100.0,
            "critical_threshold_pct": 50.0,
            "assumption_note": "Synthesized around 4,000 real bergen.csv durations + continuous-ride physics rules because CSV logs omit internal mechanic wear %.",
        },
    }
    with open(os.path.join(MODELS_DIR, "model_metrics.json"), "w", encoding="utf-8") as f:
        json.dump(metrics_payload, f, indent=2)

    seed_mysql()
    print(f"\nTotal pipeline time: {time.time() - t0:.1f}s")


def seed_mysql():
    # ═══════════════════════════════════════════════════════════════════════════
    # STEP 4: INITIALIZE MYSQL DATABASE SCHEMA + STAFF AUTH + 3 VENDORS + 2,000 BIKES
    # ═══════════════════════════════════════════════════════════════════════════
    t_seed = time.time()
    db_name = os.getenv("MYSQL_DATABASE", "bike_rental_db")
    print(f"\n[4/5] Applying MySQL 8.0 schema ({db_name}) and seeding Vendors, Staff, Pricing & 2,000 Bikes...")
    apply_schema(reset_data=True)

    admin_user = os.getenv("BIKEFLOW_ADMIN_USER", "admin").strip() or "admin"
    admin_pass = os.getenv("BIKEFLOW_ADMIN_PASSWORD", "Admin@2026").strip() or "Admin@2026"
    s_salt, s_hash = hash_scrypt_password(admin_pass)

    vendor_name_pool = [
        "Apex Two-Wheeler Leasing Pvt Ltd",
        "Surya Fleet Mobility Partners",
        "VeloDrive Commercial Motors",
        "Deccan AutoLease Ventures",
        "Pragati Urban Wheels Co.",
        "NavaBharat Moto Leasing",
        "Sahyadri Fleet Rentals LLP",
    ]
    chosen_names = random.sample(vendor_name_pool, 3)
    weights = np.random.dirichlet([10.0, 10.0, 10.0])
    counts = [int(round(w * 2000)) for w in weights]
    counts[2] = 2000 - counts[0] - counts[1]
    splits = [round(c / 2000.0 * 100.0, 2) for c in counts]

    vendor_cities = random.sample(["Hyderabad", "Bengaluru", "Pune", "Chennai", "Mumbai"], 3)
    vendor_rows = [
        ("V001", chosen_names[0], "+91 98490 11220", vendor_cities[0], splits[0], counts[0], "110cc, 125cc, 150cc, 440cc, 650cc, Community", Decimal("51.00")),
        ("V002", chosen_names[1], "+91 99890 44312", vendor_cities[1], splits[1], counts[1], "110cc, 125cc, 150cc, 440cc, 650cc, Community", Decimal("49.50")),
        ("V003", chosen_names[2], "+91 91210 77834", vendor_cities[2], splits[2], counts[2], "110cc, 125cc, 150cc, 440cc, 650cc, Community", Decimal("48.00")),
    ]

    tier_specs = [
        ("110cc",           "110cc Commuter",          "regular",   110, 240, "R",  Decimal("50.00"),  Decimal("44.00"),   Decimal("0.00"), Decimal("42.00"), Decimal("1199.00")),
        ("125cc",           "125cc Executive",         "regular",   125, 325, "S",  Decimal("65.00"),  Decimal("58.00"),   Decimal("0.00"), Decimal("52.00"), Decimal("1499.00")),
        ("150cc",           "150cc Sport Street",      "regular",   150, 375, "P",  Decimal("85.00"),  Decimal("75.00"),   Decimal("0.00"), Decimal("68.00"), Decimal("1899.00")),
        ("440cc",           "440cc Heritage Cruiser",  "regular",   440, 140, "M", Decimal("160.00"), Decimal("142.00"),   Decimal("0.00"), Decimal("112.00"), Decimal("3499.00")),
        ("650cc",           "650cc Twin Superbike",    "regular",   650, 120, "H", Decimal("240.00"), Decimal("215.00"),   Decimal("0.00"), Decimal("155.00"), Decimal("4999.00")),
        ("110cc_community", "110cc Community Fleet",   "community", 110, 800, "C",   Decimal("0.00"),   Decimal("0.00"),  Decimal("28.00"), Decimal("26.00"), Decimal("699.00")),
    ]

    rto_prefixes = ["TS-09", "TS-08", "TS-07", "KA-01", "KA-05", "MH-02"]
    series_letters = ["BK", "RF", "EV", "CM", "MT", "XL"]

    bike_tuples = []
    vendor_pool = ["V001"] * counts[0] + ["V002"] * counts[1] + ["V003"] * counts[2]
    random.shuffle(vendor_pool)

    plate_counter = 1001
    v_idx = 0
    vendor_daily_lease = {"V001": Decimal("0.00"), "V002": Decimal("0.00"), "V003": Decimal("0.00")}

    for tkey, disp, cat, cc, cnt, prefix, ind_r, grp_r, com_r, v_day, _ in tier_specs:
        for i in range(cnt):
            bid = f"{prefix}{i + 1:03d}"
            vid = vendor_pool[v_idx]
            v_idx += 1
            vendor_daily_lease[vid] += v_day

            rto = rto_prefixes[plate_counter % len(rto_prefixes)]
            ser = series_letters[(plate_counter // 3) % len(series_letters)]
            plate = f"{rto}-{ser}-{plate_counter:04d}"
            plate_counter += 1

            rnd = np.random.random()
            if rnd < 0.042:
                cond = round(float(np.random.uniform(26.0, 49.2)), 2)
                status = "maintenance"
                needs_svc = 1
                consec = int(np.random.randint(3, 6))
                rides = int(np.random.randint(85, 220))
            elif rnd < 0.056:
                cond = round(float(np.random.uniform(55.0, 96.0)), 2)
                status = "in_use"
                needs_svc = 0
                consec = int(np.random.randint(1, 3))
                rides = int(np.random.randint(15, 90))
            else:
                if np.random.random() < 0.45:
                    cond = round(float(np.random.uniform(52.0, 88.0)), 2)
                    rides = int(np.random.randint(18, 95))
                    consec = int(np.random.randint(0, 3))
                else:
                    cond = 100.00
                    rides = int(np.random.randint(0, 12))
                    consec = 0
                status = "available"
                needs_svc = 0

            hrs = round(float(rides * np.random.uniform(1.1, 2.2)), 2)
            last_svc = (datetime.now() - timedelta(days=int(np.random.randint(2, 60)))).strftime("%Y-%m-%d")
            last_end = (datetime.now() - timedelta(minutes=int(np.random.randint(35, 1440)))).strftime("%Y-%m-%d %H:%M:%S") if rides > 0 else None

            bike_tuples.append((
                bid, plate, tkey, cc, cat, vid, status,
                cond, needs_svc, cond, rides, hrs, consec, last_end, last_svc, None, None
            ))

    deadline_str = (datetime.now() + timedelta(days=16)).strftime("%Y-%m-%d")
    updated_vendor_rows = []
    for vid, vname, contact, vcity, spct, bsup, btypes, _ in vendor_rows:
        daily_tot = vendor_daily_lease[vid]
        avg_rate = (daily_tot / Decimal(max(bsup, 1))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        monthly_tot = (daily_tot * Decimal("30.00")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        amt_due = monthly_tot
        amt_paid = (daily_tot * Decimal("14.00")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        updated_vendor_rows.append((
            vid, vname, contact, vcity, spct, bsup, btypes, avg_rate,
            monthly_tot, amt_due, amt_paid, deadline_str, "active"
        ))

    seed_users = [
        ("USR101", "Aarav Sharma", "individual", "+91 98765 43210"),
        ("USR102", "Priya Nair", "individual", "+91 98111 22334"),
        ("USR103", "Rohan Verma", "individual", "+91 98220 11001"),
        ("USR104", "Sneha Patel", "individual", "+91 98220 11002"),
        ("USR105", "Vikram Singh", "individual", "+91 98220 11003"),
        ("USR106", "Ananya Iyer", "individual", "+91 98220 11004"),
        ("USR107", "Karthik Menon", "individual", "+91 98220 11005"),
        ("USR108", "Divya Kulkarni", "individual", "+91 98220 11006"),
        ("USR109", "Arjun Deshmukh", "individual", "+91 98220 11007"),
        ("USR110", "Siddharth Joshi", "individual", "+91 98220 11008"),
        ("USR111", "Pooja Malhotra", "individual", "+91 98220 11009"),
        ("USR112", "Rahul Kapoor", "individual", "+91 98220 11010"),
        ("USR113", "Kavya Shetty", "individual", "+91 98220 11011"),
        ("USR114", "Nikhil Gupta", "individual", "+91 98220 11012"),
        ("USR115", "Tanya Bansal", "individual", "+91 98220 11013"),
        ("USR116", "Aditya Rao", "individual", "+91 98220 11014"),
        ("USR117", "Neha Chatterjee", "individual", "+91 98220 11015"),
        ("USR118", "Manish Tiwari", "individual", "+91 98220 11016"),
        ("USR119", "Shreya Nair", "individual", "+91 98220 11017"),
        ("USR120", "Varun Hegde", "individual", "+91 98220 11018"),
        ("GRP201", "Vikramaditya Rao", "group", "+91 99000 55443"),
        ("GRP202", "Nandini Sharma", "group", "+91 97400 88112"),
        ("COM301", "Ravi Kumar (Rapido Captain)", "community", "+91 95501 77221"),
        ("COM302", "Karthik Rao (Delivery Partner)", "community", "+91 96602 33998"),
        ("COM303", "Suresh Yadav (Swiggy Fleet)", "community", "+91 94401 22001"),
        ("COM304", "Imran Ali (Zomato Fleet)", "community", "+91 94401 22002"),
    ]

    with db_cursor(commit=True) as cur:
        cur.execute(
            """INSERT INTO staff_users (staff_id, username, full_name, role, password_salt, password_hash)
               VALUES ('STF001', %s, 'BikeFlow Fleet Owner', 'owner', %s, %s)""",
            (admin_user, s_salt, s_hash),
        )

        cur.executemany(
            """INSERT INTO vendors (vendor_id, name, contact, city, fleet_split_pct, bikes_supplied, bike_types, hire_rate_day_avg, monthly_contract, amount_due, amount_paid, payment_deadline, status)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            updated_vendor_rows,
        )

        cur.executemany(
            """INSERT INTO pricing_config (tier_key, display_name, category, engine_cc, individual_rate, group_rate, community_rate, vendor_hire_day, service_cost, fine_per_hour, surge_multiplier)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,100.00,50.00,1.00)""",
            [(t[0], t[1], t[2], t[3], t[6], t[7], t[8], t[9]) for t in tier_specs],
        )

        cur.executemany(
            "INSERT INTO monthly_pass_plans (bike_type, monthly_price) VALUES (%s,%s)",
            [(t[0], t[10]) for t in tier_specs],
        )

        cur.executemany(
            "INSERT INTO users (user_id, name, user_type, phone) VALUES (%s,%s,%s,%s)",
            seed_users,
        )

        cur.executemany(
            """INSERT INTO bikes (bike_id, number_plate, bike_type, engine_cc, category, vendor_id, status,
               maintenance_score, needs_service, predicted_score, total_rides, total_hours, consecutive_rides, last_ride_end, last_service_date, service_started_at, current_booking_id)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            bike_tuples,
        )

        in_use_bikes = [b for b in bike_tuples if b[6] == "in_use"]
        now = datetime.now()
        booking_inserts = []
        rate_map = {t[0]: (t[6], t[7], t[8]) for t in tier_specs}
        phone_map = {u[0]: u[3] for u in seed_users}

        individual_pool = [u for u in seed_users if u[2] == "individual" and u[0] != "USR102"]
        group_pool = [u for u in seed_users if u[2] == "group"]
        comm_pool = [u for u in seed_users if u[2] == "community"]
        ind_cursor = 0
        group_ids_seed = {
            group_pool[0][0]: f"GRP-{now.strftime('%m%d')}-A101",
            group_pool[1][0]: f"GRP-{now.strftime('%m%d')}-B202",
        }
        group_hours_seed = {group_pool[0][0]: Decimal("4"), group_pool[1][0]: Decimal("3")}
        group_start_seed = {
            group_pool[0][0]: now - timedelta(hours=1.5),
            group_pool[1][0]: now - timedelta(hours=5.2),
        }

        for idx, b in enumerate(in_use_bikes):
            bid, plate, btype, cc, cat = b[0], b[1], b[2], b[3], b[4]
            bk_id = f"BK-{now.strftime('%m%d')}-{idx + 1001}"
            is_seed_in_return = idx >= len(in_use_bikes) - 3
            grp_bk_id = None
            if cat == "community":
                chosen = comm_pool[idx % len(comm_pool)]
                uid, uname, utype = chosen[0], chosen[1], "community"
                hr_rate = rate_map[btype][2]
            else:
                # Seed both 1-bike individual riders AND multi-bike group orders
                if not is_seed_in_return and (idx in (2, 3, 4, 7, 8) or ind_cursor >= len(individual_pool)):
                    chosen = group_pool[0] if idx in (2, 3, 4) else group_pool[1]
                    uid, uname, utype = chosen[0], chosen[1], "group"
                    hr_rate = rate_map[btype][1]
                    grp_bk_id = group_ids_seed[uid]
                elif ind_cursor < len(individual_pool):
                    chosen = individual_pool[ind_cursor]
                    ind_cursor += 1
                    uid, uname, utype = chosen[0], chosen[1], "individual"
                    hr_rate = rate_map[btype][0]
                else:
                    chosen = group_pool[idx % len(group_pool)]
                    uid, uname, utype = chosen[0], chosen[1], "group"
                    hr_rate = rate_map[btype][1]
                    grp_bk_id = group_ids_seed[uid]
            uphone = phone_map.get(uid, "+91 98765 43210")

            if grp_bk_id:
                booked_hrs = group_hours_seed[uid]
                start_dt = group_start_seed[uid]
            else:
                booked_hrs = Decimal(str(random.choice([2, 3, 4, 5])))
                if idx < 6:
                    start_dt = now - timedelta(hours=float(booked_hrs) + 1.8 + (idx * 0.25))
                else:
                    start_dt = now - timedelta(hours=max(0.4, float(booked_hrs) - 1.2))
            due_dt = start_dt + timedelta(hours=float(booked_hrs))
            fare = (hr_rate * booked_hrs).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

            if is_seed_in_return:
                bk_status = "in_return"
                act_hrs = booked_hrs
                fine_val = Decimal("0.00")
                ret_dt_str = now.strftime("%Y-%m-%d %H:%M:%S")
                cur.execute("UPDATE bikes SET status = 'in_return', current_booking_id = %s WHERE bike_id = %s", (bk_id, bid))
            else:
                bk_status = "active"
                act_hrs = None
                fine_val = Decimal("0.00")
                ret_dt_str = None
                cur.execute("UPDATE bikes SET current_booking_id = %s WHERE bike_id = %s", (bk_id, bid))

            booking_inserts.append((
                bk_id, grp_bk_id, uid, uname, uphone, utype, bid, plate, btype, cc,
                booked_hrs, act_hrs, hr_rate, fare, fine_val, Decimal("0.00"), fare + fine_val,
                b[7], None, start_dt.strftime("%Y-%m-%d %H:%M:%S"), due_dt.strftime("%Y-%m-%d %H:%M:%S"), ret_dt_str, "", bk_status
            ))

        cur.executemany(
            """INSERT INTO bookings (booking_id, group_booking_id, user_id, user_name, user_phone, user_type, bike_id, number_plate, bike_type, engine_cc,
               booked_hours, actual_hours, hourly_rate, fare, fine, damage_fee, total_charge, condition_at_start, condition_at_end,
               start_time, due_time, return_time, inspection_notes, status)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            booking_inserts,
        )

        print("\n[5/5] Seeding 14-Day Decimal Financial Ledger (Finalized P&L + 3 Vendor Hire Payouts)...")
        ledger_rows = []
        maint_log_rows = []
        sample_serviced = [b for b in bike_tuples if b[6] == "available"][:35]

        for day_offset in range(13, -1, -1):
            dt_str = (now - timedelta(days=day_offset)).strftime("%Y-%m-%d")
            wknd_mult = Decimal("1.18") if (now - timedelta(days=day_offset)).weekday() >= 5 else Decimal("1.00")
            daily_rev_by_tier = [
                ("110cc", to_decimal(Decimal("240") * Decimal("3.1") * Decimal("50.00") * Decimal("0.65") * wknd_mult)),
                ("125cc", to_decimal(Decimal("325") * Decimal("3.0") * Decimal("65.00") * Decimal("0.62") * wknd_mult)),
                ("150cc", to_decimal(Decimal("375") * Decimal("2.9") * Decimal("85.00") * Decimal("0.60") * wknd_mult)),
                ("440cc", to_decimal(Decimal("140") * Decimal("2.4") * Decimal("160.00") * Decimal("0.55") * wknd_mult)),
                ("650cc", to_decimal(Decimal("120") * Decimal("2.3") * Decimal("240.00") * Decimal("0.52") * wknd_mult)),
                ("110cc_community", to_decimal(Decimal("800") * Decimal("5.2") * Decimal("28.00") * Decimal("0.72") * wknd_mult)),
            ]
            for tier_sub, amt in daily_rev_by_tier:
                ledger_rows.append((
                    "revenue", "Ride Revenue", tier_sub, f"DAILY-{dt_str}-{tier_sub}", None,
                    amt, f"Daily finalized rental fare revenue from {tier_sub} tier", dt_str
                ))

            fine_amt = to_decimal(round(float(np.random.uniform(3200, 5800)), 2))
            ledger_rows.append((
                "revenue", "Late Fines", "Overdue Penalty", f"FINE-{dt_str}", None,
                fine_amt, "Daily settled overdue penalty collected (Rs.50/hr)", dt_str
            ))

            for vrow in updated_vendor_rows:
                vid, vname, bsup = vrow[0], vrow[1], vrow[5]
                v_amt = to_decimal(vendor_daily_lease[vid])
                ledger_rows.append((
                    "expense", "Vendor Vehicle Hire", vname, f"VHIRE-{dt_str}-{vid}", vid,
                    v_amt, f"Daily fleet hire lease to {vname} ({bsup} bikes)", dt_str
                ))

            serviced_today = random.sample(sample_serviced, 18)
            svc_amt = to_decimal(len(serviced_today) * 100)
            ledger_rows.append((
                "expense", "Bike Service Fee", "Rs.100/Bike Maintenance", f"SVC-{dt_str}", None,
                svc_amt, f"Serviced {len(serviced_today)} bikes at fixed Rs.100/bike", dt_str
            ))
            if day_offset <= 4:
                for sb in serviced_today[:4]:
                    maint_log_rows.append((
                        sb[0], sb[1], sb[2], round(float(np.random.uniform(32.0, 48.5)), 2),
                        Decimal("100.00"), Decimal("100.00"), "Preventive wear & brake restoration (Rs.100)", f"{dt_str} 11:30:00"
                    ))

            ops_amt = to_decimal(round(float(np.random.uniform(9500, 12500)), 2))
            ledger_rows.append((
                "expense", "Operations & Charging", "Hub & Admin Overhead", f"OPS-{dt_str}", None,
                ops_amt, "Daily charging bay, staff & cloud telemetry overhead", dt_str
            ))

        cur.executemany(
            """INSERT INTO financial_ledger (entry_type, category, sub_category, reference_id, vendor_id, amount, description, entry_date)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            ledger_rows,
        )
        cur.executemany(
            """INSERT INTO maintenance_logs (bike_id, number_plate, bike_type, pre_score, post_score, service_cost, notes, serviced_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            maint_log_rows,
        )

    elapsed = time.time() - t_seed
    print("\n" + "=" * 84)
    print(f" MYSQL SEEDING COMPLETED IN {elapsed:.1f}s")
    print(f" - Staff Owner seeded: username='{admin_user}' (scrypt hashed)")
    print(f" - MySQL DB seeded with 2,000 bikes + {len(updated_vendor_rows)} Vendors + 6 Monthly Pass Plans + 14-Day Ledger")
    print("=" * 84)


if __name__ == "__main__":
    if "--seed-only" in sys.argv:
        seed_mysql()
    else:
        main()
