"""
MySQL 8.0 Database Connection, Decimal Currency & Schema Bootstrap Layer
- Requires explicit MySQL credentials via environment or .env (no silent hardcoded password fallback)
- Provides ACID transactional cursor wrapper and exact Decimal serialization helpers
"""
import os
import re
import ssl
from contextlib import contextmanager
from decimal import Decimal, ROUND_HALF_UP
from datetime import date, datetime
from urllib.parse import urlparse, parse_qs, unquote
import pymysql
from pymysql.cursors import DictCursor
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(BASE_DIR, ".env"))

MONEY_QUANT = Decimal("0.01")


def _parse_db_url():
    """Parse optional MYSQL_URL / DATABASE_URL fallback for cloud MySQL deployments."""
    raw = (os.getenv("MYSQL_URL") or os.getenv("DATABASE_URL") or "").strip()
    if not raw or "://" not in raw:
        return {}
    parsed = urlparse(raw)
    if not parsed.scheme.lower().startswith("mysql"):
        return {}
    qs = {k.lower(): v[-1] for k, v in parse_qs(parsed.query).items() if v}
    ssl_mode = (qs.get("ssl-mode") or qs.get("sslmode") or qs.get("ssl") or "").lower()
    return {
        "host": parsed.hostname or "",
        "port": str(parsed.port or 3306),
        "user": unquote(parsed.username or ""),
        "password": unquote(parsed.password) if parsed.password is not None else None,
        "database": (parsed.path or "").lstrip("/"),
        "ssl": ssl_mode in ("1", "true", "required", "verify_ca", "verify_identity"),
    }


def require_db_config():
    url_cfg = _parse_db_url()
    host = os.getenv("MYSQL_HOST", "").strip() or url_cfg.get("host", "")
    port_raw = os.getenv("MYSQL_PORT", "").strip() or url_cfg.get("port", "3306")
    user = os.getenv("MYSQL_USER", "").strip() or url_cfg.get("user", "")
    env_pass = os.getenv("MYSQL_PASSWORD")
    if env_pass is not None:
        password = env_pass
    else:
        password = url_cfg.get("password")
    database = os.getenv("MYSQL_DATABASE", "").strip() or url_cfg.get("database", "")

    missing = []
    if not host:
        missing.append("MYSQL_HOST")
    if not user:
        missing.append("MYSQL_USER")
    if password is None or password == "":
        missing.append("MYSQL_PASSWORD")
    if not database:
        missing.append("MYSQL_DATABASE")
    if missing:
        raise RuntimeError(
            f"Missing explicit MySQL configuration ({', '.join(missing)}). "
            "Configure them in .env or Vercel Environment Variables before starting BikeFlow."
        )
    if not re.fullmatch(r"[A-Za-z0-9_]+", database):
        raise ValueError(f"Unsafe MySQL database identifier: {database!r}")
    return host, int(port_raw), user, password, database


def _build_ssl_kwargs(host: str):
    """Build optional TLS context for managed cloud MySQL providers (Aiven, TiDB Cloud, RDS)."""
    url_cfg = _parse_db_url()
    ssl_flag = os.getenv("MYSQL_SSL", "").strip().lower()
    ca_val = os.getenv("MYSQL_SSL_CA", "").strip()
    verify_flag = os.getenv("MYSQL_SSL_VERIFY", "").strip().lower()

    if ssl_flag in ("0", "false", "no", "off", "disabled"):
        return None

    wants_ssl = ssl_flag in ("1", "true", "yes", "on", "required") or bool(ca_val) or bool(url_cfg.get("ssl"))
    if not wants_ssl:
        return None

    ctx = ssl.create_default_context()
    if ca_val:
        if "BEGIN CERTIFICATE" in ca_val:
            ctx.load_verify_locations(cadata=ca_val.replace("\\n", "\n"))
        elif os.path.isfile(ca_val):
            ctx.load_verify_locations(cafile=ca_val)
    elif verify_flag in ("0", "false", "no", "off") or ssl_flag in ("1", "true", "yes", "on", "required"):
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def to_decimal(val, default="0.00") -> Decimal:
    """Parse numeric or string value cleanly into quantized INR Decimal(0.01)."""
    if val is None or val == "":
        return Decimal(default).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    if isinstance(val, Decimal):
        d = val
    else:
        d = Decimal(str(val))
    if not d.is_finite():
        raise ValueError("Monetary values must be finite numbers")
    return d.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def serialize_row(row):
    """Convert Decimal and datetime/date values cleanly for JSON responses."""
    if row is None:
        return None
    out = {}
    for k, v in row.items():
        if isinstance(v, Decimal):
            out[k] = float(v)
        elif isinstance(v, datetime):
            out[k] = v.strftime("%Y-%m-%d %H:%M:%S")
        elif isinstance(v, date):
            out[k] = v.strftime("%Y-%m-%d")
        else:
            out[k] = v
    return out


def serialize_rows(rows):
    return [serialize_row(r) for r in rows]


def get_connection(use_db=True):
    host, port, user, password, database = require_db_config()
    connect_host = "127.0.0.1" if host.lower() == "localhost" else host
    ssl_ctx = _build_ssl_kwargs(connect_host)
    kwargs = dict(
        host=connect_host,
        port=port,
        user=user,
        password=password,
        charset="utf8mb4",
        cursorclass=DictCursor,
        autocommit=False,
        connect_timeout=10,
        read_timeout=30,
        write_timeout=30,
    )
    if ssl_ctx is not None:
        kwargs["ssl"] = ssl_ctx
    if use_db:
        kwargs["database"] = database
    try:
        return pymysql.connect(**kwargs)
    except pymysql.err.OperationalError as exc:
        msg = str(exc).lower()
        ssl_explicit = bool(os.getenv("MYSQL_SSL", "").strip())
        if (
            ssl_ctx is None
            and not ssl_explicit
            and connect_host not in ("127.0.0.1", "::1")
            and ("secure transport" in msg or "ssl" in msg or (exc.args and exc.args[0] in (3159, 1045)))
        ):
            fallback_ctx = ssl.create_default_context()
            fallback_ctx.check_hostname = False
            fallback_ctx.verify_mode = ssl.CERT_NONE
            kwargs["ssl"] = fallback_ctx
            return pymysql.connect(**kwargs)
        raise


@contextmanager
def db_cursor(commit=False):
    conn = get_connection(use_db=True)
    try:
        with conn.cursor() as cur:
            yield cur
        if commit:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def apply_schema(reset_data=False):
    """Create database & tables from schema.sql cleanly using configured MYSQL_DATABASE."""
    _, _, _, _, database = require_db_config()
    schema_path = os.path.join(BASE_DIR, "schema.sql")
    with open(schema_path, "r", encoding="utf-8") as f:
        sql_text = f.read()

    # Allow schema.sql to initialize custom isolated DBs (e.g. for regression tests)
    sql_text = re.sub(r"\bbike_rental_db\b", database, sql_text)
    stmts = []
    for stmt in [s.strip() for s in sql_text.split(";") if s.strip()]:
        lines = [ln for ln in stmt.splitlines() if not ln.strip().startswith("--")]
        clean_stmt = "\n".join(lines).strip()
        if clean_stmt:
            stmts.append(clean_stmt)

    managed_mode = False
    conn = get_connection(use_db=False)
    try:
        with conn.cursor() as cur:
            if reset_data:
                try:
                    cur.execute(f"DROP DATABASE IF EXISTS `{database}`;")
                except pymysql.err.OperationalError:
                    managed_mode = True
            if not managed_mode:
                try:
                    for clean_stmt in stmts:
                        cur.execute(clean_stmt)
                    conn.commit()
                    return
                except pymysql.err.OperationalError as exc:
                    if exc.args and exc.args[0] in (1044, 1045, 1227):
                        managed_mode = True
                    else:
                        raise
    finally:
        conn.close()

    # Managed Cloud MySQL fallback (e.g. Aiven defaultdb / TiDB) without DROP/CREATE DATABASE privilege
    conn = get_connection(use_db=True)
    try:
        with conn.cursor() as cur:
            if reset_data:
                for tbl in (
                    "monthly_pass_daily_uses",
                    "bookings",
                    "maintenance_logs",
                    "financial_ledger",
                    "bikes",
                    "monthly_passes",
                    "monthly_pass_plans",
                    "auth_sessions",
                    "login_rate_limits",
                    "staff_users",
                    "users",
                    "pricing_config",
                    "vendors",
                ):
                    cur.execute(f"DROP TABLE IF EXISTS `{tbl}`;")
            for clean_stmt in stmts:
                upper = clean_stmt.lstrip().upper()
                if upper.startswith("CREATE DATABASE") or upper.startswith("USE "):
                    continue
                cur.execute(clean_stmt)
        conn.commit()
    finally:
        conn.close()
