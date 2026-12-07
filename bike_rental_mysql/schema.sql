-- ═══════════════════════════════════════════════════════════════════════════
-- BikeFlow MySQL 8.0 Normalized Database Schema (3NF)
-- - 2,000-Bike Fleet, 6 Tiers (No 350cc), 3 Lease Vendors, Monthly Day Passes
-- - Scrypt Staff Auth, DB Session Tokens, Login Rate Limiting, Idempotency Keys
-- - Custody Hold for Missing Bikes, Decimal Currency Ledger
-- ═══════════════════════════════════════════════════════════════════════════

CREATE DATABASE IF NOT EXISTS bike_rental_db
  CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

USE bike_rental_db;

-- 1. Pre-Existing Fleet Lease Vendors (3 Vendors + CRUD extensible)
CREATE TABLE IF NOT EXISTS vendors (
    vendor_id          VARCHAR(16)  PRIMARY KEY,
    name               VARCHAR(120) NOT NULL,
    contact            VARCHAR(60)  NOT NULL,
    city               VARCHAR(60)  NOT NULL DEFAULT 'Hyderabad',
    fleet_split_pct    DECIMAL(5,2) NOT NULL DEFAULT 33.33,
    bikes_supplied     INT          NOT NULL DEFAULT 0,
    bike_types         VARCHAR(255) NOT NULL DEFAULT 'All Tiers',
    hire_rate_day_avg  DECIMAL(8,2) NOT NULL DEFAULT 42.00,
    monthly_contract   DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    amount_due         DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    amount_paid        DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    payment_deadline   DATE         NOT NULL,
    status             ENUM('active','paused') NOT NULL DEFAULT 'active',
    created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- 2. Dynamic Tier Pricing & Vendor Hire Costs (Admin Controlled)
CREATE TABLE IF NOT EXISTS pricing_config (
    tier_key           VARCHAR(32)  PRIMARY KEY,
    display_name       VARCHAR(64)  NOT NULL,
    category           ENUM('regular','community') NOT NULL,
    engine_cc          INT          NOT NULL,
    individual_rate    DECIMAL(8,2) NOT NULL,
    group_rate         DECIMAL(8,2) NOT NULL,
    community_rate     DECIMAL(8,2) NOT NULL,
    vendor_hire_day    DECIMAL(8,2) NOT NULL,
    service_cost       DECIMAL(8,2) NOT NULL DEFAULT 100.00,
    fine_per_hour      DECIMAL(8,2) NOT NULL DEFAULT 50.00,
    surge_multiplier   DECIMAL(4,2) NOT NULL DEFAULT 1.00,
    updated_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
);

-- 3. Monthly Pass Pricing Plans (Per Tier)
CREATE TABLE IF NOT EXISTS monthly_pass_plans (
    bike_type          VARCHAR(32)  PRIMARY KEY,
    monthly_price      DECIMAL(10,2) NULL,
    updated_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_monthly_pass_plan_tier FOREIGN KEY (bike_type) REFERENCES pricing_config(tier_key)
        ON UPDATE CASCADE ON DELETE RESTRICT
);

-- 4. Customers / Stakeholders Registry (Name + Phone — Passwordless per Customer UX)
CREATE TABLE IF NOT EXISTS users (
    user_id            VARCHAR(40)  PRIMARY KEY,
    name               VARCHAR(120) NOT NULL,
    user_type          ENUM('individual','group','community') NOT NULL,
    phone              VARCHAR(40)  DEFAULT '',
    created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- 5. Owner / Staff Accounts (Scrypt Password Hashing & RBAC)
CREATE TABLE IF NOT EXISTS staff_users (
    staff_id           VARCHAR(32)  PRIMARY KEY,
    username           VARCHAR(64)  NOT NULL UNIQUE,
    full_name          VARCHAR(120) NOT NULL,
    role               ENUM('owner','staff') NOT NULL DEFAULT 'owner',
    password_salt      VARCHAR(64)  NOT NULL,
    password_hash      VARCHAR(128) NOT NULL,
    is_active          TINYINT(1)   NOT NULL DEFAULT 1,
    created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- 6. Server-Side Persistent Authentication Sessions (Expiry & Logout Revocation)
CREATE TABLE IF NOT EXISTS auth_sessions (
    token_hash         VARCHAR(64)  PRIMARY KEY,
    actor_type         ENUM('staff','customer') NOT NULL,
    actor_id           VARCHAR(40)  NOT NULL,
    role               VARCHAR(32)  NOT NULL,
    expires_at         DATETIME     NOT NULL,
    revoked            TINYINT(1)   NOT NULL DEFAULT 0,
    created_at         DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_auth_sessions_exp (actor_type, actor_id, revoked, expires_at)
);

-- 7. Login Attempt Rate Limiting
CREATE TABLE IF NOT EXISTS login_rate_limits (
    rate_key           VARCHAR(128) PRIMARY KEY,
    attempts           INT          NOT NULL DEFAULT 0,
    window_start       DATETIME     NOT NULL
);

-- 8. Customer Monthly Passes
CREATE TABLE IF NOT EXISTS monthly_passes (
    pass_id                    VARCHAR(32)  PRIMARY KEY,
    user_id                    VARCHAR(40)  NOT NULL,
    user_type                  ENUM('individual','group','community') NOT NULL,
    bike_type                  VARCHAR(32)  NOT NULL,
    monthly_price              DECIMAL(10,2) NOT NULL,
    status                     ENUM('pending','active','cancel_requested','cancelled','expired') NOT NULL DEFAULT 'pending',
    requested_at               DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    activated_at               DATETIME     NULL,
    expires_at                 DATETIME     NULL,
    cancellation_requested_at  DATETIME     NULL,
    cancelled_at               DATETIME     NULL,
    INDEX idx_monthly_pass_user_status (user_id, status),
    INDEX idx_monthly_pass_expiry (status, expires_at),
    CONSTRAINT fk_monthly_pass_user FOREIGN KEY (user_id) REFERENCES users(user_id)
        ON UPDATE CASCADE ON DELETE RESTRICT,
    CONSTRAINT fk_monthly_pass_plan FOREIGN KEY (bike_type) REFERENCES monthly_pass_plans(bike_type)
        ON UPDATE CASCADE ON DELETE RESTRICT
);

-- 9. 2,000-Bike Fleet Inventory (with custody_hold for missing bikes)
CREATE TABLE IF NOT EXISTS bikes (
    bike_id            VARCHAR(16)  PRIMARY KEY,
    number_plate       VARCHAR(24)  NOT NULL UNIQUE,
    bike_type          VARCHAR(32)  NOT NULL,
    engine_cc          INT          NOT NULL,
    category           ENUM('regular','community') NOT NULL,
    vendor_id          VARCHAR(16)  NOT NULL,
    status             ENUM('available','in_use','in_return','maintenance','custody_hold') NOT NULL DEFAULT 'available',
    maintenance_score  DECIMAL(5,2) NOT NULL DEFAULT 100.00,
    needs_service      TINYINT(1)   NOT NULL DEFAULT 0,
    predicted_score    DECIMAL(5,2) NOT NULL DEFAULT 100.00,
    total_rides        INT          NOT NULL DEFAULT 0,
    total_hours        DECIMAL(10,2) NOT NULL DEFAULT 0.00,
    consecutive_rides  INT          NOT NULL DEFAULT 0,
    last_ride_end      DATETIME     NULL,
    last_service_date  DATE         NOT NULL,
    service_started_at DATETIME     NULL,
    current_booking_id VARCHAR(32)  NULL,
    INDEX idx_bikes_dispatch (bike_type, status, maintenance_score),
    INDEX idx_bikes_maint (needs_service, status, maintenance_score),
    INDEX idx_bikes_vendor (vendor_id),
    CONSTRAINT fk_bikes_vendor FOREIGN KEY (vendor_id) REFERENCES vendors(vendor_id)
        ON UPDATE CASCADE ON DELETE RESTRICT
);

-- 10. Rental Bookings Lifecycle (with Idempotency Key & Recovery Audit)
CREATE TABLE IF NOT EXISTS bookings (
    booking_id         VARCHAR(32)  PRIMARY KEY,
    group_booking_id   VARCHAR(36)  NULL,
    idempotency_key    VARCHAR(64)  NULL UNIQUE,
    user_id            VARCHAR(40)  NOT NULL,
    user_name          VARCHAR(120) NOT NULL,
    user_phone         VARCHAR(40)  NOT NULL DEFAULT '',
    user_type          ENUM('individual','group','community') NOT NULL,
    bike_id            VARCHAR(16)  NOT NULL,
    number_plate       VARCHAR(24)  NOT NULL,
    bike_type          VARCHAR(32)  NOT NULL,
    engine_cc          INT          NOT NULL,
    booked_hours       DECIMAL(6,2) NOT NULL,
    actual_hours       DECIMAL(6,2) NULL,
    hourly_rate        DECIMAL(8,2) NOT NULL,
    fare               DECIMAL(10,2) NOT NULL,
    fine               DECIMAL(10,2) NOT NULL DEFAULT 0.00,
    damage_fee         DECIMAL(10,2) NOT NULL DEFAULT 0.00,
    total_charge       DECIMAL(10,2) NOT NULL,
    condition_at_start DECIMAL(5,2) NOT NULL,
    condition_at_end   DECIMAL(5,2) NULL,
    start_time         DATETIME     NOT NULL,
    due_time           DATETIME     NOT NULL,
    return_time        DATETIME     NULL,
    recovered_at       DATETIME     NULL,
    inspection_notes   VARCHAR(255) NOT NULL DEFAULT '',
    status             ENUM('active','in_return','completed','disputed') NOT NULL DEFAULT 'active',
    INDEX idx_bookings_status (status, start_time),
    INDEX idx_bookings_user (user_id),
    INDEX idx_bookings_group (group_booking_id),
    CONSTRAINT fk_bookings_user FOREIGN KEY (user_id) REFERENCES users(user_id)
        ON UPDATE CASCADE ON DELETE RESTRICT,
    CONSTRAINT fk_bookings_bike FOREIGN KEY (bike_id) REFERENCES bikes(bike_id)
        ON UPDATE CASCADE ON DELETE RESTRICT
);

-- 11. Daily Monthly Pass Usage Tracking
CREATE TABLE IF NOT EXISTS monthly_pass_daily_uses (
    use_id       INT          AUTO_INCREMENT PRIMARY KEY,
    pass_id      VARCHAR(32)  NOT NULL,
    user_id      VARCHAR(40)  NOT NULL,
    service_date DATE         NOT NULL,
    booking_id   VARCHAR(32)  NOT NULL UNIQUE,
    created_at   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uq_monthly_pass_user_day (user_id, service_date),
    CONSTRAINT fk_monthly_pass_use_pass FOREIGN KEY (pass_id) REFERENCES monthly_passes(pass_id)
        ON UPDATE CASCADE ON DELETE RESTRICT,
    CONSTRAINT fk_monthly_pass_use_user FOREIGN KEY (user_id) REFERENCES users(user_id)
        ON UPDATE CASCADE ON DELETE RESTRICT,
    CONSTRAINT fk_monthly_pass_use_booking FOREIGN KEY (booking_id) REFERENCES bookings(booking_id)
        ON UPDATE CASCADE ON DELETE RESTRICT
);

-- 12. Maintenance & Service History (Fixed Rs. 100 Service Fee)
CREATE TABLE IF NOT EXISTS maintenance_logs (
    log_id             INT          AUTO_INCREMENT PRIMARY KEY,
    bike_id            VARCHAR(16)  NOT NULL,
    number_plate       VARCHAR(24)  NOT NULL,
    bike_type          VARCHAR(32)  NOT NULL,
    pre_score          DECIMAL(5,2) NOT NULL,
    post_score         DECIMAL(5,2) NOT NULL DEFAULT 100.00,
    service_cost       DECIMAL(8,2) NOT NULL DEFAULT 100.00,
    notes              VARCHAR(255) NOT NULL DEFAULT 'Routine preventive & wear restoration service',
    serviced_at        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_maint_date (serviced_at),
    CONSTRAINT fk_maint_bike FOREIGN KEY (bike_id) REFERENCES bikes(bike_id)
        ON UPDATE CASCADE ON DELETE CASCADE
);

-- 13. Realized Revenue vs Expenses Financial Ledger (Unique Idempotent References)
CREATE TABLE IF NOT EXISTS financial_ledger (
    entry_id           INT          AUTO_INCREMENT PRIMARY KEY,
    entry_type         ENUM('revenue','expense') NOT NULL,
    category           VARCHAR(64)  NOT NULL,
    sub_category       VARCHAR(64)  NOT NULL,
    reference_id       VARCHAR(64)  NULL UNIQUE,
    vendor_id          VARCHAR(16)  NULL,
    amount             DECIMAL(12,2) NOT NULL,
    description        VARCHAR(255) NOT NULL,
    entry_date         DATE         NOT NULL,
    created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_ledger_date_type (entry_date, entry_type),
    INDEX idx_ledger_cat (category, entry_type),
    CONSTRAINT fk_ledger_vendor FOREIGN KEY (vendor_id) REFERENCES vendors(vendor_id)
        ON UPDATE CASCADE ON DELETE SET NULL
);
