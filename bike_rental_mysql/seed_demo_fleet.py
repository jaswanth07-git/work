"""Add a small, repeatable demo fleet without resetting existing database data."""

import random
from datetime import date, datetime, timedelta
from decimal import Decimal

from app.db import db_cursor


TIERS = [
    ("110cc", "110cc Commuter", "regular", 110, Decimal("50.00"), Decimal("44.00"), Decimal("0.00"), Decimal("42.00"), "R110"),
    ("125cc", "125cc Executive", "regular", 125, Decimal("65.00"), Decimal("58.00"), Decimal("0.00"), Decimal("52.00"), "R125"),
    ("150cc", "150cc Sport Street", "regular", 150, Decimal("85.00"), Decimal("75.00"), Decimal("0.00"), Decimal("68.00"), "R150"),
    ("440cc", "440cc Heritage Cruiser", "regular", 440, Decimal("160.00"), Decimal("142.00"), Decimal("0.00"), Decimal("112.00"), "R440"),
    ("650cc", "650cc Twin Superbike", "regular", 650, Decimal("240.00"), Decimal("215.00"), Decimal("0.00"), Decimal("155.00"), "R650"),
    ("110cc_community", "110cc Community Fleet", "community", 110, Decimal("0.00"), Decimal("0.00"), Decimal("28.00"), Decimal("26.00"), "C110"),
]
TARGET_PER_TIER = 5
TARGET_STATUSES = ("available", "available", "available", "maintenance", "maintenance")
PLATE_REGIONS = ("TS-09", "TS-08", "TS-07", "KA-01", "KA-05", "MH-02")
PLATE_SERIES = ("BK", "RF", "EV", "CM", "MT", "XL")


def ensure_active_vendor(cur):
    cur.execute("SELECT vendor_id FROM vendors WHERE status = 'active' ORDER BY vendor_id LIMIT 1")
    row = cur.fetchone()
    if row:
        return row["vendor_id"]

    suffix = 1
    while True:
        vendor_id = f"DEMO{suffix:02d}"
        cur.execute("SELECT vendor_id FROM vendors WHERE vendor_id = %s", (vendor_id,))
        if not cur.fetchone():
            break
        suffix += 1

    cur.execute(
        """INSERT INTO vendors
           (vendor_id, name, contact, city, fleet_split_pct, bikes_supplied, bike_types,
            hire_rate_day_avg, monthly_contract, amount_due, amount_paid, payment_deadline)
           VALUES (%s, 'Demo Fleet Vendor', 'Not provided', 'Hyderabad', 100.00, 0,
                   'All Tiers', 42.00, 0.00, 0.00, 0.00, %s)""",
        (vendor_id, date.today() + timedelta(days=30)),
    )
    return vendor_id


def make_plate(existing_plates):
    while True:
        plate = (
            f"{random.choice(PLATE_REGIONS)}-{random.choice(PLATE_SERIES)}-"
            f"{random.randint(1000, 9999)}"
        )
        if plate not in existing_plates:
            existing_plates.add(plate)
            return plate


def seed_demo_fleet():
    with db_cursor(commit=True) as cur:
        vendor_id = ensure_active_vendor(cur)
        cur.executemany(
            """INSERT IGNORE INTO pricing_config
               (tier_key, display_name, category, engine_cc, individual_rate, group_rate,
                community_rate, vendor_hire_day)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
            [tier[:8] for tier in TIERS],
        )

        cur.execute("SELECT number_plate FROM bikes")
        existing_plates = {row["number_plate"] for row in cur.fetchall()}
        added = 0

        for tier_key, _, category, engine_cc, _, _, _, _, bike_code in TIERS:
            cur.execute("SELECT COUNT(*) AS bike_count FROM bikes WHERE bike_type = %s", (tier_key,))
            existing_count = cur.fetchone()["bike_count"]
            for index in range(existing_count, TARGET_PER_TIER):
                status = TARGET_STATUSES[index]
                score = round(random.uniform(65.0, 98.0), 2) if status == "available" else round(random.uniform(25.0, 49.0), 2)
                rides = random.randint(5, 85)
                last_service = date.today() - timedelta(days=random.randint(2, 60))
                last_ride_end = datetime.now() - timedelta(hours=random.randint(1, 120))
                bike_id = f"DM{bike_code}{index + 1:03d}"
                cur.execute(
                    """INSERT INTO bikes
                       (bike_id, number_plate, bike_type, engine_cc, category, vendor_id, status,
                        maintenance_score, needs_service, predicted_score, total_rides, total_hours,
                        consecutive_rides, last_ride_end, last_service_date)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (
                        bike_id,
                        make_plate(existing_plates),
                        tier_key,
                        engine_cc,
                        category,
                        vendor_id,
                        status,
                        score,
                        1 if status == "maintenance" else 0,
                        score,
                        rides,
                        round(random.uniform(8.0, 180.0), 2),
                        random.randint(0, 2),
                        last_ride_end,
                        last_service,
                    ),
                )
                added += 1

    print(f"Demo fleet ready: added {added} bikes across {len(TIERS)} categories.")


if __name__ == "__main__":
    seed_demo_fleet()
