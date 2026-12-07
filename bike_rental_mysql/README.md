# BikeFlow — MySQL 8.0 & ML-Powered Bike Rental Management System

Minimal, transparent **Owner Decision Dashboard** and **Tile-Based Customer Booking Portal** backed by normalized **MySQL 8.0** persistence (`bike_rental_db`) and explainable scikit-learn ML models trained on **`hour.csv`** (17,379 hourly records) + **`bergen.csv`** (467,861 real trip durations).

---

## Key Features Implemented

1. **MySQL 8.0 Relational Architecture (3NF — `schema.sql`)**
   - 7 normalized tables with Foreign Keys, `UNIQUE` number plates, `ENUM` constraints, and dispatch indexes:
     `vendors`, `pricing_config`, `users`, `bikes` (2,000 rows), `bookings`, `maintenance_logs`, `financial_ledger`.
2. **2,000-Bike Fleet Across 6 CC Tiers (`350cc` Removed)**
   - `110cc` Regular (240) | `125cc` (325) | `150cc` (375) | `440cc` (140) | `650cc` (120) | `110cc_community` Dedicated (800).
   - Every bike has a unique Indian-format **Vehicle Number Plate** surfaced immediately to the customer for physical pickup.
3. **Revenue vs Expenses (Profit / Loss Decision Center)**
   - Dedicated navigation section computing live **Net Profit / Loss** and **Profit Margin %**.
   - Breakdown tables for **Where Profit Comes From** (by CC tier & late fines) vs **Where Expenses Go** (Vendor vehicle hire payouts + ₹100/bike service fees + operations) + **14-Day P&L Timeline Graphs**.
4. **3 Pre-Existing Lease Vendors (Random Names & Random Split)**
   - Automatically seeded with wholesale vehicle hire rates calibrated below retail hourly tariffs so the business operates profitably.
5. **Smart Maintenance & Continuous-Usage Wear Logic**
   - **Zero Idle Degradation**: Parked bikes never lose maintenance score.
   - **Continuous-Use Acceleration**: Back-to-back rentals without cooldown amplify wear depletion.
   - **Smart Condition Dispatch**: Picks available bikes with lowest condition (`>= 50%`) before `100%` bikes, utilizing them until `< 50%`.
   - **Critical `<50%` Lock & ₹100 Fixed Service**: Bikes below `50%` or in maintenance are blocked from booking and appear in a separate Maintenance Queue showing **Engine CC & Number Plate**; servicing costs a flat **₹100** (logged automatically into MySQL `financial_ledger`).
6. **Minimal Light-Theme UI with Tile Bookings & Corner Temp/Time**
   - Matches modern clean SaaS dashboard design with smooth hover animations across KPI tiles, tables, badges, and license plates.
   - Customer Portal renders tier cards & ride bookings as interactive **Tiles** and includes a corner live **Temperature + Clock** widget.

---

## Quick Start

```powershell
# 1. Install dependencies
pip install -r requirements.txt

# 2. Train ML models (hour.csv + bergen.csv) and seed MySQL 8.0 database (bike_rental_db)
python train_models.py

# 3. Verify all backend, ML, and MySQL rules end-to-end
python verify_all_endpoints.py

# 4. Start the FastAPI server
uvicorn app.main:app --reload --port 8000
```

- **Swagger API Docs**: `http://localhost:8000/docs`
- **Owner Decision Dashboard**: Open `frontend/dashboard.html`
- **Customer Booking Portal**: Open `frontend/customer.html`
