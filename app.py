"""
brAIght backend -- signup/login API backed by PostgreSQL.

Required environment:
  DATABASE_URL (recommended for Render), or DB_HOST, DB_PORT, DB_NAME,
  DB_USER, DB_PASSWORD and optionally DB_SSLMODE.
  ALLOWED_ORIGINS: comma-separated allowed frontend origins.

Required one-time database migration (run BEFORE deploying this file):

  ALTER TABLE users
    ADD COLUMN IF NOT EXISTS admin_session_hash TEXT,
    ADD COLUMN IF NOT EXISTS admin_session_last_active TIMESTAMPTZ;

  CREATE UNIQUE INDEX IF NOT EXISTS users_admin_session_hash_idx
    ON users (admin_session_hash) WHERE admin_session_hash IS NOT NULL;

Required one-time database migration for "My Tools" (run BEFORE deploying this file):

  ALTER TABLE learning_items
    ADD COLUMN IF NOT EXISTS item_type TEXT NOT NULL DEFAULT 'course'
    CHECK (item_type IN ('course', 'tool'));

Also run migration_progress.sql (user_resume, for "Resume course") before deploying.

Also run migration_audiobooks.sql (course_audiobook_files, for "Play Audio"; several audio books per course) before deploying.

Required one-time database migration for the learning cart and payments (migration_payments.sql,
run BEFORE deploying this file): creates user_cart and user_purchases.

Also run inactivate_stale_users.sql (user_tasks and task_popups, for "My Tasks" and its daily login popup)
before deploying. The same file creates the functions used by the daily cron job (inactivate_users.py).

Note: the admin_session_* columns now hold the single live session of EVERY
user (admins and regular users), despite the column names.

Run locally: python app.py
Render start command: gunicorn app:app
"""

import datetime
import decimal
import hashlib
import hmac
import io
import logging
import os
import re
import json
import secrets
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from functools import wraps

import psycopg
from flask import Flask, Response, g, jsonify, request, send_file
from flask_cors import CORS
from psycopg import errors as pg_errors
from psycopg.rows import dict_row
from werkzeug.security import check_password_hash, generate_password_hash

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("braight-backend")

app = Flask(__name__)
# Request bodies are capped at 256 KB everywhere except document uploads (see
# DOC_MAX_BYTES below), which may be a little over 5 MB with the form overhead.
SMALL_BODY_LIMIT = 256 * 1024
app.config["MAX_CONTENT_LENGTH"] = 6 * 1024 * 1024

_origins_env = os.environ.get(
    "ALLOWED_ORIGINS",
    "https://braight.in,https://www.braight.in,https://zesty-palmier-26ddfc.netlify.app"
).strip()
ALLOWED_ORIGINS = [o.strip().rstrip("/") for o in _origins_env.split(",") if o.strip()]
CORS(
    app,
    origins=ALLOWED_ORIGINS,
    allow_headers=["Content-Type", "Authorization"],
    methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
)

# ADMIN accounts can still log in if already present, but public signup is
# restricted to Student and Jobseeker.
ALLOWED_SIGNUP_TYPES = {"Student", "Jobseeker"}
ALLOWED_STATUS_VALUES = {"active", "inactive", "locked"}
MAX_FAILED_ATTEMPTS = 3

# Sessions (admins and regular users) are server-side and expire when idle. The
# pages log the user out after 3 minutes without any activity; the server allows a
# little longer (heartbeat interval + network latency) so the two never disagree.
SESSION_IDLE_TIMEOUT_SECONDS = 210

_DUMMY_HASH = generate_password_hash("not-a-real-password")


def get_connection():
    """Use the cloud provider's connection URL, or individual env vars."""
    url = os.environ.get("DATABASE_URL")
    if url:
        return psycopg.connect(url, connect_timeout=10)

    required = ("DB_HOST", "DB_NAME", "DB_USER", "DB_PASSWORD")
    missing = [name for name in required if not os.environ.get(name)]
    if missing:
        raise RuntimeError("Missing database environment variable(s): " + ", ".join(missing))

    kwargs = {
        "host": os.environ["DB_HOST"],
        "port": os.environ.get("DB_PORT", "5432"),
        "dbname": os.environ["DB_NAME"],
        "user": os.environ["DB_USER"],
        "password": os.environ["DB_PASSWORD"],
        "connect_timeout": 10,
    }
    sslmode = os.environ.get("DB_SSLMODE")
    if sslmode:
        kwargs["sslmode"] = sslmode
    return psycopg.connect(**kwargs)


# --------------------------------------------------------------------------
# Session helpers
# --------------------------------------------------------------------------

def _hash_token(token):
    """Only a SHA-256 hash of the session token is stored in the database."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _bearer_token():
    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return token.strip()


def _session_required(admin_only):
    """
    Build a decorator that allows the request only if it carries a valid,
    non-expired session token. Validation and the 'last active' refresh happen
    in one atomic UPDATE, so every authenticated call also keeps the session
    alive. With admin_only=True the session must also belong to an ADMIN
    account; any other user gets 403.
    """
    def decorator(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            token = _bearer_token()
            if not token:
                return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
            try:
                with get_connection() as conn, conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE users
                        SET admin_session_last_active = NOW()
                        WHERE admin_session_hash = %s
                          AND admin_session_last_active
                              > NOW() - (%s::int * INTERVAL '1 second')
                        RETURNING username, user_type
                        """,
                        (_hash_token(token), SESSION_IDLE_TIMEOUT_SECONDS),
                    )
                    row = cur.fetchone()
            except Exception:
                logger.exception("session check failed")
                return jsonify({"error": "Could not verify session."}), 500

            if row is None:
                return jsonify({
                    "error": "Your session has timed out. Please re-login.",
                    "code": "SESSION_EXPIRED",
                }), 401

            g.session_username = row[0]
            if admin_only and (row[1] or "").strip().upper() != "ADMIN":
                return jsonify({
                    "error": "Administrator access required.",
                    "code": "FORBIDDEN",
                }), 403
            return view(*args, **kwargs)

        return wrapper
    return decorator


require_session = _session_required(False)   # any logged-in user
require_admin = _session_required(True)      # ADMIN accounts only


@app.route("/api/health", methods=["GET"])
def health():
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1")
        return jsonify({"status": "ok"}), 200
    except Exception:
        logger.exception("health check failed")
        return jsonify({"status": "error"}), 500


@app.route("/api/signup", methods=["POST"])
def signup():
    data = request.get_json(silent=True) or {}
    first_name = (data.get("firstName") or "").strip()
    last_name = (data.get("lastName") or "").strip()
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    user_type = data.get("userType") or ""

    if not all([first_name, last_name, username, password, user_type]):
        return jsonify({"error": "All fields are required."}), 400
    if user_type not in ALLOWED_SIGNUP_TYPES:
        return jsonify({"error": "User type must be Student or Jobseeker."}), 400
    if len(password) < 8:
        return jsonify({"error": "Password must be at least 8 characters."}), 400

    password_hash = generate_password_hash(password)
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO users
                    (first_name, last_name, username, password_hash, user_type, status,
                     failed_login_attempts)
                VALUES (%s, %s, %s, %s, %s, 'active', 0)
                RETURNING id, first_name, last_name, username, user_type, created_at
                """,
                (first_name, last_name, username, password_hash, user_type),
            )
            row = cur.fetchone()
    except pg_errors.UniqueViolation:
        return jsonify({"error": "That username is already taken."}), 409
    except Exception:
        logger.exception("signup failed")
        return jsonify({"error": "Could not create account."}), 500

    user = {
        "id": row[0],
        "firstName": row[1],
        "lastName": row[2],
        "username": row[3],
        "userType": row[4],
        "createdAt": row[5].isoformat(),
    }
    return jsonify({"user": user}), 201


@app.route("/api/login", methods=["POST"])
def login():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""

    if not username or not password:
        return jsonify({"error": "Username and password are required."}), 400

    try:
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT id, first_name, last_name, username, password_hash, user_type,
                       status, last_login, created_at, failed_login_attempts,
                       (admin_session_hash IS NOT NULL
                        AND admin_session_last_active
                            > NOW() - (%s::int * INTERVAL '1 second')) AS has_active_session
                FROM users
                WHERE username = %s
                FOR UPDATE
                """,
                (SESSION_IDLE_TIMEOUT_SECONDS, username),
            )
            row = cur.fetchone()

            if row is None:
                check_password_hash(_DUMMY_HASH, password)
                return jsonify({"error": "Invalid username or password."}), 401

            status = (row["status"] or "").strip().lower()
            user_type = (row["user_type"] or "").strip()
            is_admin = user_type.upper() == "ADMIN"

            # Login only looks at the status column. Users are set to 'inactive' (after 60 days
            # without a login) by the scheduled database job, not here.
            if not is_admin:
                if status == "locked":
                    return jsonify({"error": "Your account is locked after three unsuccessful login attempts. Please contact the administrator."}), 403
                if status == "inactive":
                    return jsonify({"error": "Your account is inactive because there has been no activity for 60 days. Please contact the administrator."}), 403
                if status != "active":
                    return jsonify({"error": "Your account is not active. Please contact the administrator."}), 403

            if not check_password_hash(row["password_hash"], password):
                attempts = int(row["failed_login_attempts"] or 0) + 1
                if attempts >= MAX_FAILED_ATTEMPTS:
                    cur.execute(
                        "UPDATE users SET failed_login_attempts = %s, status = 'locked' WHERE id = %s",
                        (attempts, row["id"],),
                    )
                    return jsonify({"error": "Your account has been locked after three unsuccessful login attempts. Please contact the administrator."}), 403
                cur.execute(
                    "UPDATE users SET failed_login_attempts = %s WHERE id = %s",
                    (attempts, row["id"],),
                )
                remaining = MAX_FAILED_ATTEMPTS - attempts
                return jsonify({"error": f"Invalid username or password. {remaining} attempt(s) remaining before the account is locked."}), 401

            # Password is correct. Only one live session per user: refuse a
            # second login (without touching the existing session) while the
            # first one is still active. The row is locked FOR UPDATE above,
            # so two simultaneous logins cannot both get through.
            if row["has_active_session"]:
                return jsonify({
                    "error": "This account already has an active session. "
                             "Please log out from the other session, or wait for it to time out, and try again."
                }), 409

            session_token = secrets.token_urlsafe(32)
            cur.execute(
                """
                UPDATE users
                SET last_login = NOW(), failed_login_attempts = 0,
                    admin_session_hash = %s, admin_session_last_active = NOW()
                WHERE id = %s
                """,
                (_hash_token(session_token), row["id"]),
            )

            user = {
                "id": row["id"],
                "firstName": row["first_name"],
                "lastName": row["last_name"],
                "username": row["username"],
                "userType": row["user_type"],
            }
            # Stored by Login.html together with the user object.
            user["sessionToken"] = session_token
        return jsonify({"user": user}), 200
    except Exception:
        logger.exception("login failed")
        return jsonify({"error": "Login failed."}), 500


@app.route("/api/session/heartbeat", methods=["POST"])
@app.route("/api/admin/heartbeat", methods=["POST"])  # old path, kept for pages cached before the update
@require_session
def session_heartbeat():
    # require_session has already refreshed the session's last-active time.
    return jsonify({"status": "ok"}), 200


@app.route("/api/admin/profiles", methods=["GET"])
@require_admin
def admin_list_profiles():
    """All non-admin users, for the User Profile list page."""
    try:
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT first_name, last_name, username, user_type, last_login
                FROM users
                WHERE UPPER(TRIM(user_type)) IS DISTINCT FROM 'ADMIN'
                ORDER BY id ASC
                """
            )
            users = cur.fetchall()
        for u in users:
            if u["last_login"]:
                u["last_login"] = u["last_login"].isoformat()
        return jsonify({"users": users}), 200
    except Exception:
        logger.exception("admin_list_profiles failed")
        return jsonify({"error": "Could not retrieve users."}), 500


@app.route("/api/admin/profile", methods=["GET"])
@require_admin
def admin_get_profile():
    """
    Profile of ONE selected non-admin user (?username=...). Admin accounts are
    never returned by this endpoint; they get the same 404 as an unknown user.
    """
    username = (request.args.get("username") or "").strip()
    if not username:
        return jsonify({"error": "Username is required."}), 400
    try:
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT username, first_name, last_name, status, last_login,
                       address, city
                FROM users
                WHERE username = %s
                  AND UPPER(TRIM(user_type)) IS DISTINCT FROM 'ADMIN'
                """,
                (username,),
            )
            profile = cur.fetchone()
        if profile is None:
            return jsonify({"error": "User not found."}), 404
        if profile.get("last_login"):
            profile["last_login"] = profile["last_login"].isoformat()
        return jsonify({"profile": profile}), 200
    except Exception:
        logger.exception("admin_get_profile failed")
        return jsonify({"error": "Could not retrieve profile."}), 500


@app.route("/api/admin/active-sessions", methods=["GET"])
@require_admin
def admin_active_sessions():
    """
    Database sessions that are running a query right now (admins only).
    Read-only and fixed: the SQL below is the only thing ever executed here and
    nothing from the request is put into it. Note: PostgreSQL hides the query
    text and some columns of other roles' sessions unless this database user
    has the privileges to see them.
    """
    try:
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT pid, usename Username, datname DBName, client_addr, state, query
                FROM pg_stat_activity
                WHERE state = 'active'
                  AND pid <> pg_backend_pid()
                """
            )
            rows = cur.fetchall()
        for r in rows:
            # client_addr is an inet value (ipaddress object); make it JSON-friendly
            if r.get("client_addr") is not None:
                r["client_addr"] = str(r["client_addr"])
        return jsonify({"sessions": rows}), 200
    except Exception:
        logger.exception("admin_active_sessions failed")
        return jsonify({"error": "Could not retrieve active sessions."}), 500


@app.route("/api/session/logout", methods=["POST"])
@app.route("/api/admin/logout", methods=["POST"])  # old path, kept for pages cached before the update
def session_logout():
    """Release the caller's session immediately (no expiry check needed)."""
    token = _bearer_token()
    if token:
        try:
            with get_connection() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE users
                    SET admin_session_hash = NULL, admin_session_last_active = NULL
                    WHERE admin_session_hash = %s
                    """,
                    (_hash_token(token),),
                )
        except Exception:
            logger.exception("session_logout failed")
            return jsonify({"error": "Could not log out."}), 500
    return jsonify({"message": "Logged out."}), 200


@app.route("/api/admin/users", methods=["GET"])
@require_admin
def admin_get_users():
    try:
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT username, first_name, last_name, last_login, user_type, status
                FROM users
                ORDER BY id ASC
                """
            )
            users = cur.fetchall()
            for u in users:
                if u["last_login"]:
                    u["last_login"] = u["last_login"].isoformat()
        return jsonify({"users": users}), 200
    except Exception:
        logger.exception("admin_get_users failed")
        return jsonify({"error": "Could not retrieve users."}), 500


@app.route("/api/admin/users/<username>/status", methods=["PUT"])
@require_admin
def admin_update_status(username):
    data = request.get_json(silent=True) or {}
    new_status = str(data.get("status", "active")).strip().lower()
    if new_status not in ALLOWED_STATUS_VALUES:
        return jsonify({"error": "Invalid status."}), 400
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE users
                SET status = %s, failed_login_attempts = 0
                WHERE username = %s
                """,
                (new_status, username),
            )
            updated = cur.rowcount
        if updated == 0:
            return jsonify({"error": "User not found."}), 404
        return jsonify({"message": "User status updated successfully."}), 200
    except Exception:
        logger.exception("admin_update_status failed")
        return jsonify({"error": "Could not update user status."}), 500


# ==========================================================================
# Program tables: cohorts, enrollments, progress, applications
# (tables are created by 001_program_tables.sql)
# ==========================================================================

COHORT_PROGRAMS = {"student", "jobseeker"}
COHORT_STATUSES = {"planned", "open", "running", "completed", "cancelled"}
ENROLLMENT_STATUSES = {"applied", "accepted", "active", "completed", "dropped", "rejected"}
APPLICATION_KINDS = {"jobseeker", "school", "contact"}
APPLICATION_STATUSES = {"new", "contacted", "accepted", "rejected", "closed"}

APPLICATIONS_MAX_PER_EMAIL_PER_HOUR = 3
APPLICATIONS_MAX_PER_HOUR = 100          # overall flood protection for the public form
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PROGRESS_KEY_RE = re.compile(r"^(milestone|session):([0-9]{1,2})$")


class InputError(ValueError):
    """A problem with the data the client sent (returned as HTTP 400)."""


def _bad_request(exc):
    return jsonify({"error": str(exc)}), 400


def _text(data, key, max_len, required=False, label=None):
    label = label or key
    value = data.get(key)
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise InputError(f"{label} must be text.")
    value = value.strip()
    if not value:
        if required:
            raise InputError(f"{label} is required.")
        return None
    if len(value) > max_len:
        raise InputError(f"{label} must be at most {max_len} characters.")
    return value


def _choice(data, key, allowed, default=None, label=None):
    label = label or key
    value = data.get(key)
    if value is None or value == "":
        if default is not None:
            return default
        raise InputError(f"{label} is required.")
    value = str(value).strip().lower()
    if value not in allowed:
        raise InputError(f"{label} must be one of: {', '.join(sorted(allowed))}.")
    return value


def _date(data, key, label=None):
    label = label or key
    value = data.get(key)
    if value in (None, ""):
        return None
    try:
        return datetime.date.fromisoformat(str(value).strip())
    except ValueError:
        raise InputError(f"{label} must be a date (YYYY-MM-DD).")


def _whole_number(value, label, minimum=1, maximum=None):
    if isinstance(value, bool):
        raise InputError(f"{label} must be a whole number.")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise InputError(f"{label} must be a whole number.")
    if number < minimum or (maximum is not None and number > maximum):
        limit = f"between {minimum} and {maximum}" if maximum is not None else f"at least {minimum}"
        raise InputError(f"{label} must be {limit}.")
    return number


def _optional_int_arg(name):
    raw = request.args.get(name)
    if raw in (None, ""):
        return None
    return _whole_number(raw, name, minimum=1)


def _optional_choice_arg(name, allowed):
    raw = (request.args.get(name) or "").strip().lower()
    if not raw:
        return None
    if raw not in allowed:
        raise InputError(f"{name} must be one of: {', '.join(sorted(allowed))}.")
    return raw


def _iso(value):
    return value.isoformat() if value is not None else None


def _normalize_type(user_type):
    return (user_type or "").strip().lower().replace(" ", "")


def _claim_progress(cur, user_id, cohort_id):
    """Attach ticks saved before enrollment (no cohort) to the cohort the user has just joined."""
    cur.execute(
        """
        UPDATE progress SET cohort_id = %s
        WHERE user_id = %s AND cohort_id IS NULL
          AND NOT EXISTS (
                SELECT 1 FROM progress p2
                WHERE p2.user_id = progress.user_id
                  AND p2.cohort_id = %s
                  AND p2.item_key = progress.item_key)
        """,
        (cohort_id, user_id, cohort_id),
    )


def _current_cohort(cur, user_id):
    """The cohort a user is currently in (accepted or active), newest first, or None."""
    cur.execute(
        """
        SELECT c.id, c.name, c.program, c.status
        FROM enrollments e
        JOIN cohorts c ON c.id = e.cohort_id
        WHERE e.user_id = %s AND e.status IN ('accepted', 'active')
        ORDER BY e.created_at DESC, e.id DESC
        LIMIT 1
        """,
        (user_id,),
    )
    return cur.fetchone()


# ---------------------------------------------------------------- cohorts --

def _cohort_fields(data):
    program = _choice(data, "program", COHORT_PROGRAMS, label="Program")
    name = _text(data, "name", 150, required=True, label="Name")
    school = _text(data, "school", 200, label="School")
    start_date = _date(data, "start_date", "Start date")
    end_date = _date(data, "end_date", "End date")
    if start_date and end_date and end_date < start_date:
        raise InputError("End date can't be before the start date.")
    sessions_total = _whole_number(data.get("sessions_total", 8), "Sessions", minimum=1, maximum=52)
    status = _choice(data, "status", COHORT_STATUSES, default="planned", label="Status")
    notes = _text(data, "notes", 2000, label="Notes")
    return program, name, school, start_date, end_date, sessions_total, status, notes


@app.route("/api/admin/cohorts", methods=["GET"])
@require_admin
def admin_list_cohorts():
    try:
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT c.id, c.program, c.name, c.school, c.start_date, c.end_date,
                       c.sessions_total, c.status, c.notes,
                       COUNT(e.id) AS enrollment_count
                FROM cohorts c
                LEFT JOIN enrollments e ON e.cohort_id = c.id
                GROUP BY c.id
                ORDER BY c.created_at DESC, c.id DESC
                """
            )
            cohorts = cur.fetchall()
        for c in cohorts:
            c["start_date"] = _iso(c["start_date"])
            c["end_date"] = _iso(c["end_date"])
        return jsonify({"cohorts": cohorts}), 200
    except Exception:
        logger.exception("admin_list_cohorts failed")
        return jsonify({"error": "Could not retrieve cohorts."}), 500


@app.route("/api/admin/cohorts", methods=["POST"])
@require_admin
def admin_create_cohort():
    data = request.get_json(silent=True) or {}
    try:
        fields = _cohort_fields(data)
    except InputError as exc:
        return _bad_request(exc)
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO cohorts
                    (program, name, school, start_date, end_date, sessions_total, status, notes)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                fields,
            )
            new_id = cur.fetchone()[0]
        return jsonify({"id": new_id, "message": "Cohort created."}), 201
    except pg_errors.UniqueViolation:
        return jsonify({"error": "A cohort with this program, name and school already exists."}), 409
    except Exception:
        logger.exception("admin_create_cohort failed")
        return jsonify({"error": "Could not create the cohort."}), 500


@app.route("/api/admin/cohorts/<int:cohort_id>", methods=["PUT"])
@require_admin
def admin_update_cohort(cohort_id):
    data = request.get_json(silent=True) or {}
    try:
        fields = _cohort_fields(data)
    except InputError as exc:
        return _bad_request(exc)
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT program FROM cohorts WHERE id = %s FOR UPDATE", (cohort_id,))
            row = cur.fetchone()
            if row is None:
                return jsonify({"error": "Cohort not found."}), 404
            if row[0] != fields[0]:
                cur.execute("SELECT COUNT(*) FROM enrollments WHERE cohort_id = %s", (cohort_id,))
                if cur.fetchone()[0] > 0:
                    return jsonify({"error": "The program can't be changed once users are enrolled."}), 409
            cur.execute(
                """
                UPDATE cohorts
                SET program = %s, name = %s, school = %s, start_date = %s, end_date = %s,
                    sessions_total = %s, status = %s, notes = %s
                WHERE id = %s
                """,
                (*fields, cohort_id),
            )
        return jsonify({"message": "Cohort updated."}), 200
    except pg_errors.UniqueViolation:
        return jsonify({"error": "A cohort with this program, name and school already exists."}), 409
    except Exception:
        logger.exception("admin_update_cohort failed")
        return jsonify({"error": "Could not update the cohort."}), 500


# ------------------------------------------------------------ enrollments --

@app.route("/api/admin/enrollments", methods=["GET"])
@require_admin
def admin_list_enrollments():
    try:
        cohort_id = _optional_int_arg("cohort_id")
        status = _optional_choice_arg("status", ENROLLMENT_STATUSES)
    except InputError as exc:
        return _bad_request(exc)
    try:
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT e.id, e.status, e.notes, e.created_at,
                       u.username, u.first_name, u.last_name, u.user_type,
                       c.id AS cohort_id, c.name AS cohort_name, c.program
                FROM enrollments e
                JOIN users u ON u.id = e.user_id
                JOIN cohorts c ON c.id = e.cohort_id
                WHERE (%s::bigint IS NULL OR e.cohort_id = %s::bigint)
                  AND (%s::text IS NULL OR e.status = %s::text)
                ORDER BY e.created_at DESC, e.id DESC
                LIMIT 1000
                """,
                (cohort_id, cohort_id, status, status),
            )
            rows = cur.fetchall()
        for r in rows:
            r["created_at"] = _iso(r["created_at"])
        return jsonify({"enrollments": rows}), 200
    except Exception:
        logger.exception("admin_list_enrollments failed")
        return jsonify({"error": "Could not retrieve enrollments."}), 500


@app.route("/api/admin/enrollments", methods=["POST"])
@require_admin
def admin_create_enrollment():
    data = request.get_json(silent=True) or {}
    try:
        username = _text(data, "username", 200, required=True, label="Username")
        cohort_id = _whole_number(data.get("cohort_id"), "Cohort")
        status = _choice(data, "status", ENROLLMENT_STATUSES, default="accepted", label="Status")
        notes = _text(data, "notes", 2000, label="Notes")
    except InputError as exc:
        return _bad_request(exc)
    try:
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT id, user_type FROM users WHERE username = %s", (username,))
            user = cur.fetchone()
            if user is None:
                return jsonify({"error": "User not found."}), 404
            kind = _normalize_type(user["user_type"])
            if kind == "admin":
                return jsonify({"error": "Administrators can't be enrolled in a cohort."}), 400

            cur.execute("SELECT id, program, status FROM cohorts WHERE id = %s", (cohort_id,))
            cohort = cur.fetchone()
            if cohort is None:
                return jsonify({"error": "Cohort not found."}), 404
            if cohort["status"] == "cancelled":
                return jsonify({"error": "This cohort is cancelled."}), 400
            if kind != cohort["program"]:
                return jsonify({"error": f"This user is a {user['user_type']} and can't join a {cohort['program']} cohort."}), 400

            cur.execute(
                """
                INSERT INTO enrollments (user_id, cohort_id, status, notes)
                VALUES (%s, %s, %s, %s)
                RETURNING id
                """,
                (user["id"], cohort_id, status, notes),
            )
            new_id = cur.fetchone()["id"]
            if status in ("accepted", "active"):
                _claim_progress(cur, user["id"], cohort_id)
        return jsonify({"id": new_id, "message": "User enrolled."}), 201
    except pg_errors.UniqueViolation:
        return jsonify({"error": "This user is already enrolled in that cohort."}), 409
    except Exception:
        logger.exception("admin_create_enrollment failed")
        return jsonify({"error": "Could not enroll the user."}), 500


@app.route("/api/admin/enrollments/<int:enrollment_id>", methods=["PUT"])
@require_admin
def admin_update_enrollment(enrollment_id):
    data = request.get_json(silent=True) or {}
    try:
        status = _choice(data, "status", ENROLLMENT_STATUSES, label="Status")
        notes = _text(data, "notes", 2000, label="Notes")
    except InputError as exc:
        return _bad_request(exc)
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE enrollments SET status = %s, notes = %s
                WHERE id = %s
                RETURNING user_id, cohort_id
                """,
                (status, notes, enrollment_id),
            )
            row = cur.fetchone()
            if row is None:
                return jsonify({"error": "Enrollment not found."}), 404
            if status in ("accepted", "active"):
                _claim_progress(cur, row[0], row[1])
        return jsonify({"message": "Enrollment updated."}), 200
    except Exception:
        logger.exception("admin_update_enrollment failed")
        return jsonify({"error": "Could not update the enrollment."}), 500


# --------------------------------------------------------------- progress --

@app.route("/api/progress", methods=["GET"])
@require_session
def get_my_progress():
    """The logged-in user's own ticks (for their current cohort, or none)."""
    try:
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT id FROM users WHERE username = %s", (g.session_username,))
            user = cur.fetchone()
            if user is None:
                return jsonify({"error": "User not found."}), 404
            cohort = _current_cohort(cur, user["id"])
            cohort_id = cohort["id"] if cohort else None
            cur.execute(
                """
                SELECT item_key FROM progress
                WHERE user_id = %s AND COALESCE(cohort_id, 0) = COALESCE(%s::bigint, 0)
                """,
                (user["id"], cohort_id),
            )
            items = [r["item_key"] for r in cur.fetchall()]
        cohort_out = None
        if cohort:
            cohort_out = {"name": cohort["name"], "program": cohort["program"], "status": cohort["status"]}
        return jsonify({"items": items, "cohort": cohort_out}), 200
    except Exception:
        logger.exception("get_my_progress failed")
        return jsonify({"error": "Could not load your progress."}), 500


@app.route("/api/progress", methods=["PUT"])
@require_session
def set_my_progress():
    """Tick or un-tick one item for the logged-in user."""
    data = request.get_json(silent=True) or {}
    item_key = str(data.get("item_key") or "").strip()
    done = data.get("done")
    match = _PROGRESS_KEY_RE.match(item_key)
    if not match or not isinstance(done, bool):
        return jsonify({"error": "item_key and done are required."}), 400
    number = int(match.group(2))
    limit = 20 if match.group(1) == "milestone" else 52
    if number < 1 or number > limit:
        return jsonify({"error": "Unknown item."}), 400
    try:
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT id FROM users WHERE username = %s", (g.session_username,))
            user = cur.fetchone()
            if user is None:
                return jsonify({"error": "User not found."}), 404
            cohort = _current_cohort(cur, user["id"])
            cohort_id = cohort["id"] if cohort else None
            if done:
                cur.execute(
                    """
                    INSERT INTO progress (user_id, cohort_id, item_key)
                    VALUES (%s, %s, %s)
                    ON CONFLICT DO NOTHING
                    """,
                    (user["id"], cohort_id, item_key),
                )
            else:
                cur.execute(
                    """
                    DELETE FROM progress
                    WHERE user_id = %s AND COALESCE(cohort_id, 0) = COALESCE(%s::bigint, 0)
                      AND item_key = %s
                    """,
                    (user["id"], cohort_id, item_key),
                )
        return jsonify({"ok": True}), 200
    except Exception:
        logger.exception("set_my_progress failed")
        return jsonify({"error": "Could not save your progress."}), 500


@app.route("/api/admin/progress", methods=["GET"])
@require_admin
def admin_progress_overview():
    """
    Completion per user for one cohort (?cohort_id=12) or for users who have
    ticks but no cohort (?cohort_id=none).
    """
    raw = (request.args.get("cohort_id") or "").strip().lower()
    try:
        cohort_id = None if raw == "none" else _whole_number(raw, "cohort_id")
    except InputError as exc:
        return _bad_request(exc)
    try:
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cohort = None
            if cohort_id is None:
                cur.execute(
                    """
                    SELECT u.username, u.first_name, u.last_name, u.user_type,
                           NULL::text AS enrollment_status,
                           COUNT(p.id) FILTER (WHERE split_part(p.item_key, ':', 1) = 'milestone') AS milestones_done,
                           COUNT(p.id) FILTER (WHERE split_part(p.item_key, ':', 1) = 'session') AS sessions_done,
                           MAX(p.completed_at) AS last_activity
                    FROM progress p
                    JOIN users u ON u.id = p.user_id
                    WHERE p.cohort_id IS NULL
                    GROUP BY u.id, u.username, u.first_name, u.last_name, u.user_type
                    ORDER BY u.first_name, u.last_name, u.username
                    """
                )
            else:
                cur.execute(
                    "SELECT id, name, program, sessions_total, status FROM cohorts WHERE id = %s",
                    (cohort_id,),
                )
                cohort = cur.fetchone()
                if cohort is None:
                    return jsonify({"error": "Cohort not found."}), 404
                cur.execute(
                    """
                    SELECT u.username, u.first_name, u.last_name, u.user_type,
                           en.status AS enrollment_status,
                           COUNT(p.id) FILTER (WHERE split_part(p.item_key, ':', 1) = 'milestone') AS milestones_done,
                           COUNT(p.id) FILTER (WHERE split_part(p.item_key, ':', 1) = 'session') AS sessions_done,
                           MAX(p.completed_at) AS last_activity
                    FROM enrollments en
                    JOIN users u ON u.id = en.user_id
                    LEFT JOIN progress p ON p.user_id = en.user_id AND p.cohort_id = en.cohort_id
                    WHERE en.cohort_id = %s AND en.status IN ('accepted', 'active', 'completed')
                    GROUP BY u.id, u.username, u.first_name, u.last_name, u.user_type, en.status
                    ORDER BY u.first_name, u.last_name, u.username
                    """,
                    (cohort_id,),
                )
            rows = cur.fetchall()
        for r in rows:
            r["last_activity"] = _iso(r["last_activity"])
        return jsonify({"cohort": cohort, "rows": rows}), 200
    except Exception:
        logger.exception("admin_progress_overview failed")
        return jsonify({"error": "Could not retrieve progress."}), 500


# ----------------------------------------------------------- applications --

@app.route("/api/public/cohorts", methods=["GET"])
def public_open_cohorts():
    """Jobseeker cohorts that are open for applications (no login needed; no personal data)."""
    try:
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT id, name, start_date
                FROM cohorts
                WHERE program = 'jobseeker' AND status = 'open'
                ORDER BY start_date NULLS LAST, id
                """
            )
            cohorts = cur.fetchall()
        for c in cohorts:
            c["start_date"] = _iso(c["start_date"])
        return jsonify({"cohorts": cohorts}), 200
    except Exception:
        logger.exception("public_open_cohorts failed")
        return jsonify({"error": "Could not retrieve cohorts."}), 500


@app.route("/api/applications", methods=["POST"])
def submit_application():
    """Public form: freshers application, school enquiry or general message."""
    data = request.get_json(silent=True) or {}

    # Spam trap: a hidden field that real visitors never fill in. Pretend it worked.
    if str(data.get("website") or "").strip():
        return jsonify({"message": "Thank you. We have received your message."}), 201

    try:
        kind = _choice(data, "kind", APPLICATION_KINDS, label="Type")
        full_name = _text(data, "full_name", 200, required=True, label="Name")
        email = _text(data, "email", 320, required=True, label="Email")
        if not _EMAIL_RE.match(email):
            raise InputError("Please enter a valid email address.")
        phone = _text(data, "phone", 40, label="Phone")
        organization = _text(data, "organization", 200, required=(kind == "school"),
                             label="School name" if kind == "school" else "Organization")
        city = _text(data, "city", 100, label="City")
        message = _text(data, "message", 5000, required=(kind == "contact"), label="Message")
        if data.get("consent") is not True:
            raise InputError("Please tick the box to agree to be contacted.")
        cohort_id = None
        if kind == "jobseeker" and data.get("cohort_id") not in (None, ""):
            cohort_id = _whole_number(data.get("cohort_id"), "Cohort")
    except InputError as exc:
        return _bad_request(exc)

    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM applications WHERE created_at > NOW() - INTERVAL '1 hour'")
            if cur.fetchone()[0] >= APPLICATIONS_MAX_PER_HOUR:
                return jsonify({"error": "We are receiving a lot of messages right now. Please try again later."}), 429
            cur.execute(
                """
                SELECT COUNT(*) FROM applications
                WHERE LOWER(email) = LOWER(%s) AND created_at > NOW() - INTERVAL '1 hour'
                """,
                (email,),
            )
            if cur.fetchone()[0] >= APPLICATIONS_MAX_PER_EMAIL_PER_HOUR:
                return jsonify({"error": "You have already sent a few messages recently. Please wait a while before sending another."}), 429
            if cohort_id is not None:
                cur.execute(
                    "SELECT 1 FROM cohorts WHERE id = %s AND program = 'jobseeker' AND status = 'open'",
                    (cohort_id,),
                )
                if cur.fetchone() is None:
                    return jsonify({"error": "That cohort is not open for applications."}), 400
            cur.execute(
                """
                INSERT INTO applications
                    (kind, full_name, email, phone, organization, city, message, cohort_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (kind, full_name, email, phone, organization, city, message, cohort_id),
            )
        return jsonify({"message": "Thank you. We have received your message and will get back to you soon."}), 201
    except Exception:
        logger.exception("submit_application failed")
        return jsonify({"error": "Could not send your message. Please try again."}), 500


@app.route("/api/admin/applications", methods=["GET"])
@require_admin
def admin_list_applications():
    try:
        status = _optional_choice_arg("status", APPLICATION_STATUSES)
        kind = _optional_choice_arg("kind", APPLICATION_KINDS)
    except InputError as exc:
        return _bad_request(exc)
    try:
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT a.id, a.kind, a.full_name, a.email, a.phone, a.organization, a.city,
                       a.message, a.status, a.admin_notes, a.created_at,
                       a.cohort_id, c.name AS cohort_name
                FROM applications a
                LEFT JOIN cohorts c ON c.id = a.cohort_id
                WHERE (%s::text IS NULL OR a.status = %s::text)
                  AND (%s::text IS NULL OR a.kind = %s::text)
                ORDER BY a.created_at DESC, a.id DESC
                LIMIT 500
                """,
                (status, status, kind, kind),
            )
            rows = cur.fetchall()
            cur.execute("SELECT status, COUNT(*) AS n FROM applications GROUP BY status")
            counts = {r["status"]: r["n"] for r in cur.fetchall()}
        for r in rows:
            r["created_at"] = _iso(r["created_at"])
        return jsonify({"applications": rows, "counts": counts}), 200
    except Exception:
        logger.exception("admin_list_applications failed")
        return jsonify({"error": "Could not retrieve applications."}), 500


@app.route("/api/admin/applications/<int:application_id>", methods=["PUT"])
@require_admin
def admin_update_application(application_id):
    data = request.get_json(silent=True) or {}
    try:
        status = _choice(data, "status", APPLICATION_STATUSES, label="Status")
        admin_notes = _text(data, "admin_notes", 5000, label="Notes")
    except InputError as exc:
        return _bad_request(exc)
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE applications SET status = %s, admin_notes = %s WHERE id = %s",
                (status, admin_notes, application_id),
            )
            if cur.rowcount == 0:
                return jsonify({"error": "Application not found."}), 404
        return jsonify({"message": "Application updated."}), 200
    except Exception:
        logger.exception("admin_update_application failed")
        return jsonify({"error": "Could not update the application."}), 500


@app.route("/api/change-password", methods=["POST"])
def change_password():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    old_password = data.get("oldPassword") or ""
    new_password = data.get("newPassword") or ""

    if not username or not old_password or not new_password:
        return jsonify({"error": "All fields are required."}), 400
    if len(new_password) < 8:
        return jsonify({"error": "New password must be at least 8 characters."}), 400
    if new_password == old_password:
        return jsonify({"error": "New password must be different from the current one."}), 400

    try:
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT password_hash FROM users WHERE username = %s FOR UPDATE",
                (username,),
            )
            row = cur.fetchone()
            if row is None:
                check_password_hash(_DUMMY_HASH, old_password)
                valid = False
            else:
                valid = check_password_hash(row["password_hash"], old_password)
            if valid:
                cur.execute(
                    "UPDATE users SET password_hash = %s WHERE username = %s",
                    (generate_password_hash(new_password), username),
                )
    except Exception:
        logger.exception("change-password failed")
        return jsonify({"error": "Could not change password."}), 500

    if not valid:
        return jsonify({"error": "Username or current password is incorrect."}), 401
    return jsonify({"message": "Password changed."}), 200


# --------------------------------------------------------------------------
# Forgot password: one-time reset link sent to the email on the account
# --------------------------------------------------------------------------
#
# Flow: Login page popup -> POST /api/forgot-password {username}
#       -> email with a link to SetPassword.html#token=...
#       -> SetPassword page -> POST /api/reset-password {token, newPassword}
#
# The link carries a random token; only its SHA-256 hash is stored, it expires
# after RESET_TOKEN_MINUTES and works once. The reply to the popup is always the
# same, whether or not the username exists, so it can't be used to find out who
# has an account. Mail goes out through an HTTPS email API (Resend), because
# Render's free web services block outgoing SMTP.
#
# Environment variables (Render -> Environment):
#   RESEND_API_KEY   API key from resend.com                      (required)
#   MAIL_FROM        e.g. "brAIght <no-reply@braight.in>"         (required; the domain must be verified in Resend)
#   SITE_URL         e.g. https://braight.in                      (default https://braight.in)

RESET_TOKEN_MINUTES = 30
RESET_COOLDOWN_SECONDS = 60       # at most one email per account per minute
RESET_MAX_PER_HOUR = 5            # ... and five per hour
RESET_MAX_PER_HOUR_ALL = 200      # overall ceiling, so the endpoint can't be used to flood the mail account
FORGOT_REPLY = {
    "message": "If that username exists and has an email address on file, "
               "we have sent a password reset link to it. The link works for "
               f"{RESET_TOKEN_MINUTES} minutes."
}


def _site_url():
    return os.environ.get("SITE_URL", "https://braight.in").strip().rstrip("/")


def _send_email(to_address, subject, text_body, html_body):
    """Send one email through Resend. Returns True on success, never raises."""
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    sender = os.environ.get("MAIL_FROM", "").strip()
    if not api_key or not sender:
        logger.error("Email not sent: RESEND_API_KEY and MAIL_FROM must be set.")
        return False
    payload = json.dumps({
        "from": sender,
        "to": [to_address],
        "subject": subject,
        "text": text_body,
        "html": html_body,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=payload,
        method="POST",
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "User-Agent": "braight-backend/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return 200 <= resp.status < 300
    except Exception:
        logger.exception("sending the reset email failed")
        return False


def _send_reset_email(to_address, first_name, token):
    link = _site_url() + "/SetPassword.html#token=" + token
    name = (first_name or "there").strip() or "there"
    text_body = (
        f"Hello {name},\n\n"
        "We received a request to reset your brAIght password. Open this link to choose a new one:\n\n"
        f"{link}\n\n"
        f"The link works once and expires in {RESET_TOKEN_MINUTES} minutes. "
        "If you did not ask for this, you can ignore this email; your password stays the same.\n\n"
        "brAIght"
    )
    safe_name = (name.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
    html_body = (
        f"<p>Hello {safe_name},</p>"
        "<p>We received a request to reset your brAIght password. "
        "Click the button to choose a new one:</p>"
        f'<p><a href="{link}" style="display:inline-block;background:#C89B5C;color:#17324F;'
        'font-weight:700;text-decoration:none;padding:12px 22px;border-radius:8px">Reset password</a></p>'
        f'<p>Or copy this link into your browser:<br><a href="{link}">{link}</a></p>'
        f"<p>The link works once and expires in {RESET_TOKEN_MINUTES} minutes. "
        "If you did not ask for this, you can ignore this email; your password stays the same.</p>"
        "<p>brAIght</p>"
    )
    _send_email(to_address, "Reset your brAIght password", text_body, html_body)


@app.route("/api/forgot-password", methods=["POST"])
def forgot_password():
    data = request.get_json(silent=True) or {}
    username = data.get("username")
    username = username.strip() if isinstance(username, str) else ""
    if not username or len(username) > 100:
        return jsonify({"error": "Please enter your username."}), 400

    job = None   # (email, first_name, token) to mail after the database work is done
    try:
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT id, first_name, email FROM users WHERE username = %s",
                (username,),
            )
            user = cur.fetchone()
            email = ((user or {}).get("email") or "").strip()
            if user and "@" in email:
                cur.execute(
                    """
                    SELECT
                      COUNT(*) FILTER (WHERE user_id = %s
                                       AND created_at > NOW() - make_interval(secs => %s)) AS recent,
                      COUNT(*) FILTER (WHERE user_id = %s) AS user_hour,
                      COUNT(*) AS all_hour
                    FROM password_resets
                    WHERE created_at > NOW() - INTERVAL '1 hour'
                    """,
                    (user["id"], RESET_COOLDOWN_SECONDS, user["id"]),
                )
                counts = cur.fetchone()
                if (counts["recent"] == 0
                        and counts["user_hour"] < RESET_MAX_PER_HOUR
                        and counts["all_hour"] < RESET_MAX_PER_HOUR_ALL):
                    token = secrets.token_urlsafe(32)
                    cur.execute(
                        """
                        INSERT INTO password_resets (user_id, token_hash, expires_at)
                        VALUES (%s, %s, NOW() + make_interval(mins => %s))
                        """,
                        (user["id"], _hash_token(token), RESET_TOKEN_MINUTES),
                    )
                    job = (email, user["first_name"], token)
    except Exception:
        logger.exception("forgot-password failed")
        return jsonify({"error": "Could not process the request. Please try again."}), 500

    if job:
        # Sent in the background so the reply takes the same time whether or not
        # the username exists.
        threading.Thread(target=_send_reset_email, args=job, daemon=True).start()
    return jsonify(FORGOT_REPLY), 200


@app.route("/api/reset-password", methods=["POST"])
def reset_password():
    data = request.get_json(silent=True) or {}
    token = data.get("token")
    new_password = data.get("newPassword")
    if not isinstance(token, str) or not token.strip() or len(token) > 200:
        return jsonify({"error": "This reset link is not valid."}), 400
    if not isinstance(new_password, str) or len(new_password) < 8:
        return jsonify({"error": "Password must be at least 8 characters."}), 400
    if len(new_password) > 200:
        return jsonify({"error": "Password is too long."}), 400

    try:
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            # Claim the token atomically: a second use (or a race) finds nothing.
            cur.execute(
                """
                UPDATE password_resets
                   SET used_at = NOW()
                 WHERE token_hash = %s AND used_at IS NULL AND expires_at > NOW()
                RETURNING user_id
                """,
                (_hash_token(token.strip()),),
            )
            row = cur.fetchone()
            if row is None:
                return jsonify({
                    "error": "This reset link is invalid or has expired. Please request a new one."
                }), 400
            # New password; also end any live session so whoever had the old password is out.
            cur.execute(
                """
                UPDATE users
                   SET password_hash = %s,
                       admin_session_hash = NULL,
                       admin_session_last_active = NULL
                 WHERE id = %s
                """,
                (generate_password_hash(new_password), row["user_id"]),
            )
            # Any other links still outstanding for this user stop working.
            cur.execute(
                "UPDATE password_resets SET used_at = NOW() WHERE user_id = %s AND used_at IS NULL",
                (row["user_id"],),
            )
    except Exception:
        logger.exception("reset-password failed")
        return jsonify({"error": "Could not reset the password. Please try again."}), 500
    return jsonify({"message": "Password updated. You can now log in."}), 200


# --------------------------------------------------------------------------
# My Payments (subscribed flag) and My Documents
# --------------------------------------------------------------------------

@app.before_request
def _limit_body_size():
    """Everything except the document upload only accepts small bodies."""
    if request.method == "POST" and request.path == "/api/tasks/voice":
        length = request.content_length
        if length is not None and length > VOICE_MAX_BYTES + 64 * 1024:
            return jsonify({"error": "That voice note is too long. Please keep it under %d seconds." % VOICE_MAX_SECONDS}), 413
        return None
    if (request.method in ("POST", "PUT") and request.path != "/api/documents"
            and not request.path.startswith("/api/admin/learning/media/")):
        length = request.content_length
        if length is not None and length > SMALL_BODY_LIMIT:
            return jsonify({"error": "Request too large."}), 413


@app.errorhandler(413)
def _too_large(_exc):
    return jsonify({"error": "That file is too large. The limit is 5 MB."}), 413


@app.route("/api/subscribe", methods=["POST"])
@require_session
def subscribe():
    """Called when a user opens My Payments: marks the account as subscribed."""
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute("UPDATE users SET subscribed = TRUE WHERE username = %s", (g.session_username,))
        return jsonify({"subscribed": True}), 200
    except Exception:
        logger.exception("subscribe failed")
        return jsonify({"error": "Could not update your subscription."}), 500


DOC_MAX_BYTES = 5 * 1024 * 1024          # per file
DOC_MAX_FILES = 20                       # per user
DOC_MAX_TOTAL_BYTES = 40 * 1024 * 1024   # per user, all files together
DOC_CATEGORIES = {"resume", "certificate", "id_proof", "other"}
_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_JPEG_OK = lambda b: b.startswith(b"\xff\xd8\xff")
# extension -> (content type we serve it as, check that the bytes really are that kind of file)
DOC_TYPES = {
    "pdf":  ("application/pdf", lambda b: b.startswith(b"%PDF-")),
    "png":  ("image/png", lambda b: b.startswith(b"\x89PNG\r\n\x1a\n")),
    "jpg":  ("image/jpeg", _JPEG_OK),
    "jpeg": ("image/jpeg", _JPEG_OK),
    "docx": (_DOCX, lambda b: b.startswith(b"PK\x03\x04")),
}
# Only these are ever shown inside the browser; everything else downloads.
DOC_INLINE_TYPES = {"application/pdf", "image/png", "image/jpeg"}


def require_subscribed(view):
    """Document endpoints are for subscribed users only (users.subscribed = TRUE).
    Use below @require_session. Anyone else gets 403 with code NOT_SUBSCRIBED."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        try:
            with get_connection() as conn, conn.cursor() as cur:
                cur.execute("SELECT subscribed FROM users WHERE username = %s", (g.session_username,))
                row = cur.fetchone()
        except Exception:
            logger.exception("subscription check failed")
            return jsonify({"error": "Could not check your subscription."}), 500
        if not row or row[0] is not True:
            return jsonify({
                "error": "You cannot view/upload documents currently. Please upgrade to premium to upload/view your documents.",
                "code": "NOT_SUBSCRIBED",
            }), 403
        return view(*args, **kwargs)
    return wrapper


def _clean_filename(raw):
    name = (raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable() and ch not in '<>:"|?*').strip(" .")
    if len(name) > 200:
        stem, dot, ext = name.rpartition(".")
        name = (stem[: 200 - len(ext) - 1] + "." + ext) if dot else name[:200]
    return name


def _doc_view(row):
    return {
        "id": row["id"],
        "filename": row["filename"],
        "category": row["category"],
        "size": row["size_bytes"],
        "contentType": row["content_type"],
        "inline": row["content_type"] in DOC_INLINE_TYPES,
        "uploadedAt": _iso(row["uploaded_at"]),
    }


@app.route("/api/documents", methods=["GET"])
@require_session
@require_subscribed
def list_documents():
    try:
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT d.id, d.filename, d.category, d.size_bytes, d.content_type, d.uploaded_at
                FROM user_documents d JOIN users u ON u.id = d.user_id
                WHERE u.username = %s
                ORDER BY d.uploaded_at DESC, d.id DESC
                """,
                (g.session_username,),
            )
            rows = cur.fetchall()
        return jsonify({
            "documents": [_doc_view(r) for r in rows],
            "limits": {"maxBytes": DOC_MAX_BYTES, "maxFiles": DOC_MAX_FILES},
        }), 200
    except Exception:
        logger.exception("list_documents failed")
        return jsonify({"error": "Could not load your documents."}), 500


@app.route("/api/documents", methods=["POST"])
@require_session
@require_subscribed
def upload_document():
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return jsonify({"error": "Please choose a file."}), 400
    name = _clean_filename(upload.filename)
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    spec = DOC_TYPES.get(ext)
    if not name or spec is None:
        return jsonify({"error": "Only PDF, PNG, JPG and DOCX files can be uploaded."}), 400
    category = (request.form.get("category") or "other").strip()
    if category not in DOC_CATEGORIES:
        return jsonify({"error": "Please choose a valid document type."}), 400

    data = upload.read(DOC_MAX_BYTES + 1)
    if not data:
        return jsonify({"error": "That file is empty."}), 400
    if len(data) > DOC_MAX_BYTES:
        return jsonify({"error": "That file is too large. The limit is 5 MB."}), 413
    content_type, looks_right = spec
    if not looks_right(data):
        return jsonify({"error": "That file does not look like a real ." + ext + " file."}), 400

    try:
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            # Lock the user's row so two simultaneous uploads can't both slip past the limits.
            cur.execute("SELECT id FROM users WHERE username = %s FOR UPDATE", (g.session_username,))
            user = cur.fetchone()
            if user is None:
                return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
            cur.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(size_bytes), 0) AS total FROM user_documents WHERE user_id = %s",
                (user["id"],),
            )
            used = cur.fetchone()
            if used["n"] >= DOC_MAX_FILES:
                return jsonify({"error": f"You can keep up to {DOC_MAX_FILES} documents. Delete one to upload another."}), 409
            if used["total"] + len(data) > DOC_MAX_TOTAL_BYTES:
                return jsonify({"error": "You have reached your storage limit. Delete a document to upload another."}), 409
            cur.execute(
                """
                INSERT INTO user_documents (user_id, filename, content_type, category, size_bytes, data)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id, filename, category, size_bytes, content_type, uploaded_at
                """,
                (user["id"], name, content_type, category, len(data), data),
            )
            row = cur.fetchone()
        return jsonify({"document": _doc_view(row)}), 201
    except Exception:
        logger.exception("upload_document failed")
        return jsonify({"error": "Could not save the document."}), 500


@app.route("/api/documents/<int:doc_id>/file", methods=["GET"])
@require_session
@require_subscribed
def get_document_file(doc_id):
    """Returns the file to its owner only. ?download=1 forces a download."""
    try:
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT d.filename, d.content_type, d.data
                FROM user_documents d JOIN users u ON u.id = d.user_id
                WHERE d.id = %s AND u.username = %s
                """,
                (doc_id, g.session_username),
            )
            row = cur.fetchone()
    except Exception:
        logger.exception("get_document_file failed")
        return jsonify({"error": "Could not load the document."}), 500
    if row is None:
        return jsonify({"error": "Document not found."}), 404

    as_download = request.args.get("download") == "1" or row["content_type"] not in DOC_INLINE_TYPES
    resp = send_file(
        io.BytesIO(bytes(row["data"])),
        mimetype=row["content_type"],
        as_attachment=as_download,
        download_name=row["filename"],
    )
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "private, no-store"
    resp.headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
    return resp


@app.route("/api/documents/<int:doc_id>", methods=["DELETE"])
@require_session
@require_subscribed
def delete_document(doc_id):
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM user_documents
                WHERE id = %s AND user_id = (SELECT id FROM users WHERE username = %s)
                """,
                (doc_id, g.session_username),
            )
            if cur.rowcount == 0:
                return jsonify({"error": "Document not found."}), 404
        return jsonify({"message": "Document deleted."}), 200
    except Exception:
        logger.exception("delete_document failed")
        return jsonify({"error": "Could not delete the document."}), 500


# --------------------------------------------------------------------------
# My Learning
# --------------------------------------------------------------------------
#
# learning_items   courses: 'external' (a link to a course on another site) and
#                  'braight' (our own courses, made of learning_lessons)
# user_learning    each user's saved / subscribed / progress per course
# user_lesson_done lessons a user has finished
# Trending articles come from the public DEV Community API and are cached for an hour.

LEARNING_KINDS = {"external", "braight"}
LEARNING_ITEM_TYPES = {"course", "tool"}      # a tool is a Braight item shown on My Tools instead of My Learning
LEARNING_TOPICS = {"python", "genai", "data", "other"}
LEARNING_LEVELS = {"beginner", "intermediate", "advanced"}
LEARNING_AUDIENCES = {"student", "jobseeker", "both"}
LEARNING_MEDIA_TYPES = {"video", "audio", "article"}
LEARNING_STATUSES = {"none", "in_progress", "completed"}

LEARNING_LIST_SQL = """
    SELECT i.id, i.kind, i.item_type, i.title, i.provider, i.url, i.topic, i.level, i.duration_text,
           i.price, i.description, i.audience, i.featured,
           (SELECT COUNT(*) FROM learning_lessons l WHERE l.item_id = i.id AND l.active) AS lesson_count,
           (SELECT COUNT(*) FROM learning_lessons l
              JOIN user_lesson_done d ON d.lesson_id = l.id AND d.user_id = %s
             WHERE l.item_id = i.id AND l.active) AS done_count,
           COALESCE(ul.saved, FALSE) AS saved,
           (up.user_id IS NOT NULL) AS subscribed,      -- "subscribed" now means: paid for
           (uc.user_id IS NOT NULL) AS in_cart,
           COALESCE(ul.status, 'none') AS status,
           ul.saved_at, up.paid_at AS subscribed_at, ul.started_at, ul.completed_at,
           ur.lesson_id AS resume_lesson_id,
           (SELECT COUNT(*) FROM course_audiobook_files ab WHERE ab.item_id = i.id) AS audiobook_count
    FROM learning_items i
    LEFT JOIN user_learning ul ON ul.item_id = i.id AND ul.user_id = %s
    LEFT JOIN user_purchases up ON up.item_id = i.id AND up.user_id = %s
    LEFT JOIN user_cart uc ON uc.item_id = i.id AND uc.user_id = %s
    LEFT JOIN user_resume ur ON ur.item_id = i.id AND ur.user_id = %s
    WHERE i.active AND (i.audience = 'both' OR i.audience = %s) AND i.item_type = %s
    ORDER BY (i.kind = 'braight') DESC, i.featured DESC, i.sort_order, i.id
"""

LEARNING_VISIBLE_ITEM_SQL = """
    SELECT id, kind, item_type FROM learning_items
    WHERE id = %s AND active AND (audience = 'both' OR audience = %s)
"""

LEARNING_STATE_LOCK_SQL = """
    SELECT saved, subscribed, status, saved_at, subscribed_at, started_at, completed_at
    FROM user_learning WHERE user_id = %s AND item_id = %s FOR UPDATE
"""

LEARNING_STATE_SAVE_SQL = """
    UPDATE user_learning
       SET saved = %s, subscribed = %s, status = %s,
           saved_at = %s, subscribed_at = %s, started_at = %s, completed_at = %s
     WHERE user_id = %s AND item_id = %s
"""

LEARNING_LESSONS_SQL = """
    SELECT l.id, l.position, l.title, l.media_type, l.media_url, l.duration_min, l.description,
           (d.user_id IS NOT NULL) AS done
    FROM learning_lessons l
    LEFT JOIN user_lesson_done d ON d.lesson_id = l.id AND d.user_id = %s
    WHERE l.item_id = %s AND l.active
    ORDER BY l.position, l.id
"""


def _learning_who():
    """(user id, 'student' | 'jobseeker' | other) for the logged-in user, or (None, None)."""
    with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT id, user_type FROM users WHERE username = %s", (g.session_username,))
        row = cur.fetchone()
    if not row:
        return None, None
    return row["id"], (row["user_type"] or "").strip().lower().replace(" ", "")


MAX_PRICE = decimal.Decimal("10000000")


def _price_amount(text):
    """The rupee amount in an admin's free-text price ("Rs 499", "1,499", "499.50"); 0 for "Free" or nothing."""
    m = re.search(r"\d[\d,]*(?:\.\d+)?", text or "")
    if not m:
        return decimal.Decimal("0.00")
    try:
        value = decimal.Decimal(m.group(0).replace(",", ""))
    except decimal.InvalidOperation:
        return decimal.Decimal("0.00")
    return min(value, MAX_PRICE).quantize(decimal.Decimal("0.01"))


def _learning_item_view(r):
    # The link to an outside course is only sent once the course has been paid for (tools are free).
    has_access = bool(r["subscribed"]) or r["item_type"] == "tool"
    return {
        "id": r["id"], "kind": r["kind"], "itemType": r["item_type"], "title": r["title"], "provider": r["provider"],
        "url": (r["url"] if has_access else ""), "amount": float(_price_amount(r["price"])),
        "inCart": bool(r["in_cart"]), "resumeLessonId": r["resume_lesson_id"],
        "hasAudiobook": int(r.get("audiobook_count") or 0) > 0, "audiobookCount": int(r.get("audiobook_count") or 0), "topic": r["topic"], "level": r["level"], "duration": r["duration_text"],
        "price": r["price"], "description": r["description"], "audience": r["audience"],
        "featured": r["featured"],
        "lessonCount": int(r["lesson_count"]), "doneCount": int(r["done_count"]),
        "saved": bool(r["saved"]), "subscribed": bool(r["subscribed"]), "status": r["status"],
        "savedAt": _iso(r["saved_at"]), "subscribedAt": _iso(r["subscribed_at"]),
        "startedAt": _iso(r["started_at"]), "completedAt": _iso(r["completed_at"]),
    }


def _learning_apply_status(state, new_status, now):
    """Change status and keep started_at / completed_at in step with it."""
    state["status"] = new_status
    if new_status == "none":
        state["started_at"] = None
        state["completed_at"] = None
    elif new_status == "in_progress":
        state["started_at"] = state["started_at"] or now
        state["completed_at"] = None
    else:
        state["started_at"] = state["started_at"] or now
        state["completed_at"] = state["completed_at"] or now


def _learning_load_state(cur, user_id, item_id):
    """Make sure the user has a row for this course, lock it and return it as a dict."""
    cur.execute(
        "INSERT INTO user_learning (user_id, item_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
        (user_id, item_id),
    )
    cur.execute(LEARNING_STATE_LOCK_SQL, (user_id, item_id))
    return dict(cur.fetchone())


def _learning_store_state(cur, user_id, item_id, st):
    cur.execute(
        LEARNING_STATE_SAVE_SQL,
        (st["saved"], st["subscribed"], st["status"], st["saved_at"], st["subscribed_at"],
         st["started_at"], st["completed_at"], user_id, item_id),
    )


def _learning_state_view(st):
    return {
        "saved": bool(st["saved"]), "subscribed": bool(st["subscribed"]), "status": st["status"],
        "savedAt": _iso(st["saved_at"]), "subscribedAt": _iso(st["subscribed_at"]),
        "startedAt": _iso(st["started_at"]), "completedAt": _iso(st["completed_at"]),
    }


@app.route("/api/learning", methods=["GET"])
@require_session
def learning_list():
    try:
        user_id, program = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(LEARNING_LIST_SQL, (user_id, user_id, user_id, user_id, user_id, program, "course"))
            rows = cur.fetchall()
        return jsonify({"items": [_learning_item_view(r) for r in rows]}), 200
    except Exception:
        logger.exception("learning_list failed")
        return jsonify({"error": "Could not load your learning page."}), 500


@app.route("/api/tools", methods=["GET"])
@require_session
def tools_list():
    """Tools (Braight items made by an admin with 'New tool'), for the My Tools page.
    Their lessons, state and media use the same /api/learning/... routes as courses."""
    try:
        user_id, program = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(LEARNING_LIST_SQL, (user_id, user_id, user_id, user_id, user_id, program, "tool"))
            rows = cur.fetchall()
        return jsonify({"items": [_learning_item_view(r) for r in rows]}), 200
    except Exception:
        logger.exception("tools_list failed")
        return jsonify({"error": "Could not load your tools."}), 500


# --------------------------------------------------------------------------
# Guides: reading pages that only paying users can open
# --------------------------------------------------------------------------
#
# The text of each guide lives in guides/<slug>.json next to this file and is only ever sent
# by /api/guides/<slug>, never published on the website. An admin adds a guide to a Braight
# course as a lesson of type "Article" whose link is  guide:<slug>  (for example
# guide:python-for-starters). A user can read it when they have paid for a course that has such
# a lesson. Admin accounts can always read it, to preview it.

GUIDE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "guides")
_GUIDE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,60}$")


def _load_guides():
    found = {}
    try:
        names = sorted(os.listdir(GUIDE_DIR))
    except OSError:
        return found
    for name in names:
        slug = name[:-5]
        if not name.endswith(".json") or not _GUIDE_SLUG_RE.match(slug):
            continue
        try:
            with open(os.path.join(GUIDE_DIR, name), encoding="utf-8") as fh:
                data = json.load(fh)
            if data.get("slug") == slug and isinstance(data.get("sections"), list):
                found[slug] = data
        except (OSError, ValueError):
            logger.exception("could not load guide %s", name)
    return found


GUIDES = _load_guides()


@app.route("/api/guides/<slug>", methods=["GET"])
@require_session
def guide_get(slug):
    guide = GUIDES.get(slug)
    if guide is None:
        return jsonify({"error": "Guide not found."}), 404
    try:
        user_id, program = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        allowed = program == "admin"
        if not allowed:
            with get_connection() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT 1
                    FROM learning_lessons l
                    JOIN learning_items i ON i.id = l.item_id
                    JOIN user_purchases p ON p.item_id = i.id AND p.user_id = %s
                    WHERE (l.media_url = %s OR l.media_url LIKE %s)   -- guide:<slug>, or a saved link to Guide.html
                      AND l.active AND i.active AND i.item_type = 'course'
                      AND (i.audience = 'both' OR i.audience = %s)
                    LIMIT 1
                    """,
                    (user_id, "guide:" + slug, "https://%/Guide.html?g=" + slug, program))
                allowed = cur.fetchone() is not None
        if not allowed:
            return jsonify({"error": "This guide is part of a course. Pay for the course to read it.",
                            "code": "PAYMENT_REQUIRED"}), 403
        resp = jsonify(guide)
        resp.headers["Cache-Control"] = "private, no-store"
        return resp, 200
    except Exception:
        logger.exception("guide_get failed")
        return jsonify({"error": "Could not load the guide."}), 500


# --------------------------------------------------------------------------
# Cart and payments for courses
# --------------------------------------------------------------------------
#
# user_cart       courses a user added to their cart
# user_purchases  courses a user has paid for ("subscribed"); one row per user and course
#
# A course's price is the admin's free-text Price (see _price_amount); "Free" costs 0.
# PAYMENT GATEWAY: /api/payments/pay currently accepts the payment when the user types the exact
# total. Replace the marked block in payments_pay() with the real gateway check later.

def _has_paid(cur, user_id, item_id):
    cur.execute("SELECT 1 FROM user_purchases WHERE user_id = %s AND item_id = %s", (user_id, item_id))
    return cur.fetchone() is not None


def _payable_courses(cur, user_id, program, ids):
    """Courses this user may buy (visible, active, not paid yet), in a stable order."""
    ids = [int(i) for i in ids][:100]
    if not ids:
        return []
    cur.execute(
        """
        SELECT i.id, i.kind, i.title, i.provider, i.price, i.duration_text
        FROM learning_items i
        WHERE i.id = ANY(%s) AND i.active AND i.item_type = 'course'
          AND (i.audience = 'both' OR i.audience = %s)
          AND NOT EXISTS (SELECT 1 FROM user_purchases p WHERE p.user_id = %s AND p.item_id = i.id)
        ORDER BY i.id
        """,
        (ids, program, user_id))
    return cur.fetchall()


def _order_view(rows):
    total = decimal.Decimal("0.00")
    items = []
    for r in rows:
        amount = _price_amount(r["price"])
        total += amount
        items.append({"id": r["id"], "title": r["title"], "provider": r["provider"], "kind": r["kind"],
                      "duration": r["duration_text"], "price": r["price"], "amount": float(amount)})
    return {"items": items, "total": float(total), "currency": "INR"}, total


def _cart_ids(cur, user_id):
    cur.execute("SELECT item_id FROM user_cart WHERE user_id = %s ORDER BY added_at, item_id", (user_id,))
    return [r["item_id"] for r in cur.fetchall()]


def _ids_from(value):
    """A list of positive whole numbers from JSON, or None if the input is not that."""
    if not isinstance(value, list) or len(value) > 100:
        return None
    out = []
    for v in value:
        if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
            return None
        out.append(v)
    return out


@app.route("/api/cart", methods=["GET"])
@require_session
def cart_list():
    try:
        user_id, program = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            view, _ = _order_view(_payable_courses(cur, user_id, program, _cart_ids(cur, user_id)))
        return jsonify(view), 200
    except Exception:
        logger.exception("cart_list failed")
        return jsonify({"error": "Could not load your cart."}), 500


@app.route("/api/cart/<int:item_id>", methods=["PUT"])
@require_session
def cart_add(item_id):
    try:
        user_id, program = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            if not _payable_courses(cur, user_id, program, [item_id]):
                return jsonify({"error": "This course is not available to add."}), 404
            cur.execute("INSERT INTO user_cart (user_id, item_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                        (user_id, item_id))
        return jsonify({"inCart": True}), 200
    except Exception:
        logger.exception("cart_add failed")
        return jsonify({"error": "Could not add it to your cart."}), 500


@app.route("/api/cart/<int:item_id>", methods=["DELETE"])
@require_session
def cart_remove_one(item_id):
    try:
        user_id, _ = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM user_cart WHERE user_id = %s AND item_id = %s", (user_id, item_id))
        return jsonify({"inCart": False}), 200
    except Exception:
        logger.exception("cart_remove_one failed")
        return jsonify({"error": "Could not remove it from your cart."}), 500


@app.route("/api/cart/remove", methods=["POST"])
@require_session
def cart_remove_many():
    """Remove several selected courses from the cart in one go."""
    ids = _ids_from((request.get_json(silent=True) or {}).get("ids"))
    if not ids:
        return jsonify({"error": "Choose at least one course to remove."}), 400
    try:
        user_id, _ = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM user_cart WHERE user_id = %s AND item_id = ANY(%s)", (user_id, ids))
        return jsonify({"removed": ids}), 200
    except Exception:
        logger.exception("cart_remove_many failed")
        return jsonify({"error": "Could not remove them from your cart."}), 500


def _payment_courses(cur, user_id, program, source):
    """What a payment is for: the whole cart ({"source": "cart"}) or one course ({"item": 12})."""
    if source.get("source") == "cart":
        return _payable_courses(cur, user_id, program, _cart_ids(cur, user_id))
    item = source.get("item")
    if isinstance(item, int) and not isinstance(item, bool) and item > 0:
        return _payable_courses(cur, user_id, program, [item])
    return None


@app.route("/api/payments/summary", methods=["GET"])
@require_session
def payments_summary():
    """The courses and total for the My Payments page: ?source=cart or ?item=<id>."""
    source = {"source": request.args.get("source")}
    if request.args.get("item", "").isdigit():
        source["item"] = int(request.args["item"])
    try:
        user_id, program = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            rows = _payment_courses(cur, user_id, program, source)
        if rows is None:
            return jsonify({"error": "Nothing to pay for."}), 400
        view, _ = _order_view(rows)
        return jsonify(view), 200
    except Exception:
        logger.exception("payments_summary failed")
        return jsonify({"error": "Could not load your payment."}), 500


@app.route("/api/payments/pay", methods=["POST"])
@require_session
def payments_pay():
    data = request.get_json(silent=True) or {}
    try:
        typed = decimal.Decimal(str(data.get("amount", "")).replace(",", "").strip())
        if not typed.is_finite():
            raise decimal.InvalidOperation
    except decimal.InvalidOperation:
        return jsonify({"error": "Please enter the amount as a number."}), 400
    try:
        user_id, program = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            rows = _payment_courses(cur, user_id, program, data)
            if rows is None:
                return jsonify({"error": "Nothing to pay for."}), 400
            if not rows:
                return jsonify({"error": "There is nothing left to pay for. You may have paid already."}), 409
            view, total = _order_view(rows)       # the total always comes from the server's prices
            # ---- PAYMENT GATEWAY (placeholder) ----------------------------------------
            # For now a payment counts as made when the typed amount equals the total.
            # Replace this check with the real gateway's confirmation.
            if typed.quantize(decimal.Decimal("0.01")) != total:
                return jsonify({"error": "Please enter the exact total: Rs %s." % format(total, ",.2f")}), 400
            # ----------------------------------------------------------------------------
            order_ref = secrets.token_hex(8)
            for r in rows:
                cur.execute(
                    """
                    INSERT INTO user_purchases (user_id, item_id, item_title, amount, order_ref)
                    VALUES (%s, %s, %s, %s, %s) ON CONFLICT (user_id, item_id) DO NOTHING
                    """,
                    (user_id, r["id"], r["title"], _price_amount(r["price"]), order_ref))
            cur.execute("DELETE FROM user_cart WHERE user_id = %s AND item_id = ANY(%s)",
                        (user_id, [r["id"] for r in rows]))
        view["orderRef"] = order_ref
        return jsonify(view), 200
    except Exception:
        logger.exception("payments_pay failed")
        return jsonify({"error": "Could not complete the payment."}), 500



@app.route("/api/learning/<int:item_id>/state", methods=["PUT"])
@require_session
def learning_set_state(item_id):
    data = request.get_json(silent=True) or {}
    changes = {}
    if "subscribed" in data:
        return jsonify({"error": "Courses are paid for on the My Payments page."}), 400
    for key in ("saved",):
        if key in data:
            if not isinstance(data[key], bool):
                return jsonify({"error": f"{key} must be true or false."}), 400
            changes[key] = data[key]
    if "status" in data:
        if data["status"] not in LEARNING_STATUSES:
            return jsonify({"error": "status must be none, in_progress or completed."}), 400
        changes["status"] = data["status"]
    if not changes:
        return jsonify({"error": "Nothing to change."}), 400
    try:
        user_id, program = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        now = datetime.datetime.now(datetime.timezone.utc)
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(LEARNING_VISIBLE_ITEM_SQL, (item_id, program))
            item = cur.fetchone()
            if item is None:
                return jsonify({"error": "Course not found."}), 404
            if "status" in changes and item["item_type"] == "course" and not _has_paid(cur, user_id, item_id):
                return jsonify({"error": "Pay for this course first."}), 403
            st = _learning_load_state(cur, user_id, item_id)
            for key in ("saved",):
                if key in changes and changes[key] != st[key]:
                    st[key] = changes[key]
                    st[key + "_at"] = now if changes[key] else None
            if "status" in changes and changes["status"] != st["status"]:
                _learning_apply_status(st, changes["status"], now)
            _learning_store_state(cur, user_id, item_id, st)
        return jsonify(_learning_state_view(st)), 200
    except Exception:
        logger.exception("learning_set_state failed")
        return jsonify({"error": "Could not save that change."}), 500


@app.route("/api/learning/<int:item_id>/lessons", methods=["GET"])
@require_session
def learning_lessons(item_id):
    try:
        user_id, program = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(LEARNING_VISIBLE_ITEM_SQL, (item_id, program))
            item = cur.fetchone()
            if item is None or item["kind"] != "braight":
                return jsonify({"error": "Course not found."}), 404
            if item["item_type"] == "course" and not _has_paid(cur, user_id, item_id):
                return jsonify({"error": "Pay for this course to open it.", "code": "PAYMENT_REQUIRED"}), 403
            cur.execute(LEARNING_LESSONS_SQL, (user_id, item_id))
            rows = cur.fetchall()
        return jsonify({"lessons": [{
            "id": r["id"], "position": r["position"], "title": r["title"],
            "mediaType": r["media_type"], "mediaUrl": r["media_url"],
            "durationMin": r["duration_min"], "description": r["description"], "done": bool(r["done"]),
        } for r in rows]}), 200
    except Exception:
        logger.exception("learning_lessons failed")
        return jsonify({"error": "Could not load the lessons."}), 500


@app.route("/api/learning/<int:item_id>/audiobook", methods=["GET"])
@require_session
def learning_audiobook(item_id):
    """The audio books linked to a course (in sort order), for a user who has paid for the course."""
    try:
        user_id, program = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(LEARNING_VISIBLE_ITEM_SQL, (item_id, program))
            item = cur.fetchone()
            if item is None or item["item_type"] != "course":
                return jsonify({"error": "Course not found."}), 404
            if not _has_paid(cur, user_id, item_id):
                return jsonify({"error": "Pay for this course to play its audio book.", "code": "PAYMENT_REQUIRED"}), 403
            cur.execute("SELECT id, media_url, title FROM course_audiobook_files WHERE item_id = %s ORDER BY sort_order, id", (item_id,))
            rows = cur.fetchall()
        if not rows:
            return jsonify({"error": "This course has no audio book."}), 404
        exp = int(time.time()) + MEDIA_LINK_SECONDS
        tracks = []
        for r in rows:
            t = {"id": r["id"], "title": r["title"] or ""}
            mid = _upload_id(r["media_url"])
            if mid is not None:
                t["path"] = "/api/learning/media/%d?e=%d&t=%s" % (mid, exp, _media_sig(mid, exp))
            else:
                t["url"] = r["media_url"]
            tracks.append(t)
        return jsonify({"tracks": tracks}), 200
    except Exception:
        logger.exception("learning_audiobook failed")
        return jsonify({"error": "Could not load the audio book."}), 500


@app.route("/api/learning/<int:item_id>/resume", methods=["PUT"])
@require_session
def learning_resume(item_id):
    """Remember the lesson a user has been reading for a while, so the course says "Resume course"."""
    data = request.get_json(silent=True) or {}
    lesson_id = data.get("lessonId")
    if not isinstance(lesson_id, int) or isinstance(lesson_id, bool) or lesson_id <= 0:
        return jsonify({"error": "lessonId must be a whole number."}), 400
    try:
        user_id, program = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        now = datetime.datetime.now(datetime.timezone.utc)
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(LEARNING_VISIBLE_ITEM_SQL, (item_id, program))
            item = cur.fetchone()
            if item is None or item["kind"] != "braight":
                return jsonify({"error": "Course not found."}), 404
            if item["item_type"] == "course" and not _has_paid(cur, user_id, item_id):
                return jsonify({"error": "Pay for this course to open it.", "code": "PAYMENT_REQUIRED"}), 403
            cur.execute("SELECT 1 FROM learning_lessons WHERE id = %s AND item_id = %s AND active", (lesson_id, item_id))
            if cur.fetchone() is None:
                return jsonify({"error": "Lesson not found."}), 404
            cur.execute(
                """
                INSERT INTO user_resume (user_id, item_id, lesson_id, updated_at) VALUES (%s, %s, %s, %s)
                ON CONFLICT (user_id, item_id) DO UPDATE SET lesson_id = EXCLUDED.lesson_id, updated_at = EXCLUDED.updated_at
                """,
                (user_id, item_id, lesson_id, now))
            st = _learning_load_state(cur, user_id, item_id)     # a course being read counts as started
            if st["status"] == "none":
                _learning_apply_status(st, "in_progress", now)
                _learning_store_state(cur, user_id, item_id, st)
        return jsonify({"resumeLessonId": lesson_id}), 200
    except Exception:
        logger.exception("learning_resume failed")
        return jsonify({"error": "Could not save your place."}), 500


@app.route("/api/learning/lessons/<int:lesson_id>/done", methods=["PUT"])
@require_session
def learning_lesson_done(lesson_id):
    data = request.get_json(silent=True) or {}
    done = data.get("done")
    if not isinstance(done, bool):
        return jsonify({"error": "done must be true or false."}), 400
    try:
        user_id, program = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        now = datetime.datetime.now(datetime.timezone.utc)
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT l.item_id FROM learning_lessons l JOIN learning_items i ON i.id = l.item_id
                WHERE l.id = %s AND l.active AND i.active AND i.kind = 'braight'
                  AND (i.audience = 'both' OR i.audience = %s)
                  AND (i.item_type = 'tool' OR EXISTS (SELECT 1 FROM user_purchases p WHERE p.user_id = %s AND p.item_id = i.id))
                """,
                (lesson_id, program, user_id),
            )
            row = cur.fetchone()
            if row is None:
                return jsonify({"error": "Lesson not found."}), 404
            item_id = row["item_id"]
            st = _learning_load_state(cur, user_id, item_id)   # also locks this user's row for the course
            if done:
                cur.execute(
                    "INSERT INTO user_lesson_done (user_id, lesson_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (user_id, lesson_id),
                )
            else:
                cur.execute("DELETE FROM user_lesson_done WHERE user_id = %s AND lesson_id = %s", (user_id, lesson_id))
            cur.execute(
                """
                SELECT COUNT(*) AS total,
                       COUNT(d.user_id) AS finished
                FROM learning_lessons l
                LEFT JOIN user_lesson_done d ON d.lesson_id = l.id AND d.user_id = %s
                WHERE l.item_id = %s AND l.active
                """,
                (user_id, item_id),
            )
            counts = cur.fetchone()
            total, finished = int(counts["total"]), int(counts["finished"])
            if total > 0 and finished == total:
                wanted = "completed"
            elif finished > 0:
                wanted = "in_progress"
            elif st["status"] == "completed":
                wanted = "in_progress"      # un-ticked everything after finishing
            else:
                wanted = st["status"]
            if wanted != st["status"]:
                _learning_apply_status(st, wanted, now)
                _learning_store_state(cur, user_id, item_id, st)
        return jsonify({"itemId": item_id, "status": st["status"], "doneCount": finished, "lessonCount": total}), 200
    except Exception:
        logger.exception("learning_lesson_done failed")
        return jsonify({"error": "Could not save that change."}), 500


# ---- Trending articles (DEV Community public API, cached) -----------------

TRENDING_TTL_SECONDS = 3600
TRENDING_STALE_SECONDS = 24 * 3600
TRENDING_SOURCES = (          # (our topic, DEV Community tag)
    ("python", "python"),
    ("genai", "ai"),
    ("genai", "llm"),
)
_trending_cache = {"at": 0.0, "topics": {"python": [], "genai": []}}
_trending_lock = threading.Lock()


def _fetch_dev_articles(tag):
    url = "https://dev.to/api/articles?" + urllib.parse.urlencode({"tag": tag, "top": 7, "per_page": 12})
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "braight-backend/1.0"})
    with urllib.request.urlopen(req, timeout=6) as resp:
        body = resp.read(1024 * 1024)
    return json.loads(body.decode("utf-8"))


def _clean_trending(topic, raw):
    """Keep only the few fields we show, and only links that point at dev.to."""
    items = []
    for a in raw if isinstance(raw, list) else []:
        if not isinstance(a, dict):
            continue
        link = a.get("url")
        title = a.get("title")
        if not isinstance(link, str) or not link.startswith("https://dev.to/") or not isinstance(title, str) or not title.strip():
            continue
        user = a.get("user") if isinstance(a.get("user"), dict) else {}
        reactions = a.get("public_reactions_count", a.get("positive_reactions_count", 0))
        minutes = a.get("reading_time_minutes")
        items.append({
            "title": title.strip()[:200],
            "url": link,
            "source": "DEV Community",
            "author": str(user.get("name") or "")[:100] or None,
            "publishedAt": a.get("published_at") if isinstance(a.get("published_at"), str) else None,
            "reactions": reactions if isinstance(reactions, int) and not isinstance(reactions, bool) else 0,
            "readMinutes": minutes if isinstance(minutes, int) and not isinstance(minutes, bool) else None,
            "topic": topic,
        })
    return items


def _refresh_trending():
    """Fetch all sources in parallel. Returns the new topic lists, or None if nothing could be fetched."""
    def one(source):
        topic, tag = source
        try:
            return topic, _clean_trending(topic, _fetch_dev_articles(tag))
        except Exception:
            logger.warning("trending fetch failed for tag %s", tag, exc_info=True)
            return topic, None
    with ThreadPoolExecutor(max_workers=len(TRENDING_SOURCES)) as pool:
        results = list(pool.map(one, TRENDING_SOURCES))
    topics = {"python": [], "genai": []}
    got_any = False
    for topic, items in results:
        if items is not None:
            got_any = True
            topics[topic].extend(items)
    if not got_any:
        return None
    for topic, items in topics.items():
        seen, unique = set(), []
        for it in sorted(items, key=lambda x: x["reactions"], reverse=True):
            if it["url"] not in seen:
                seen.add(it["url"])
                unique.append(it)
        topics[topic] = unique[:6]
    return topics


# ---- Public course list for the AIssist helper (no login needed, nothing private in it) ----
# It only says what is on offer: titles, level, duration and price. Never the course links or any user data.
_CATALOG_CACHE = {"at": 0.0, "data": None}
CATALOG_CACHE_SECONDS = 60


@app.route("/api/public/catalog", methods=["GET"])
def public_catalog():
    now = time.time()
    cached = _CATALOG_CACHE["data"]
    if cached is not None and now - _CATALOG_CACHE["at"] < CATALOG_CACHE_SECONDS:
        return jsonify({"items": cached})
    try:
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("""
                SELECT i.kind, i.item_type, i.title, i.provider, i.topic, i.level, i.duration_text, i.price,
                       i.description, i.audience,
                       (SELECT COUNT(*) FROM learning_lessons l WHERE l.item_id = i.id AND l.active) AS lesson_count
                FROM learning_items i
                WHERE i.active
                ORDER BY (i.kind = 'braight') DESC, i.featured DESC, i.sort_order, i.id
                LIMIT 100""")
            rows = cur.fetchall()
    except Exception:
        logger.exception("public_catalog failed")
        return jsonify({"error": "Could not load the course list."}), 500
    items = [{
        "type": r["item_type"], "kind": r["kind"], "title": r["title"], "provider": r["provider"] or "",
        "topic": r["topic"], "level": r["level"], "duration": r["duration_text"] or "",
        "price": r["price"] or "", "free": _price_amount(r["price"]) == 0,
        "audience": r["audience"], "lessons": int(r["lesson_count"] or 0),
        "description": (r["description"] or "")[:300],
    } for r in rows]
    _CATALOG_CACHE["at"], _CATALOG_CACHE["data"] = now, items
    return jsonify({"items": items})


@app.route("/api/learning/trending", methods=["GET"])
@require_session
def learning_trending():
    import time
    now = time.time()
    with _trending_lock:
        age = now - _trending_cache["at"]
        if age >= TRENDING_TTL_SECONDS:
            fresh = _refresh_trending()
            if fresh is not None:
                _trending_cache["topics"] = fresh
                _trending_cache["at"] = now
                age = 0
            elif age >= TRENDING_STALE_SECONDS:
                _trending_cache["topics"] = {"python": [], "genai": []}   # too old to show
            # failed: keep showing the last good list; try again on the next request
        topics = _trending_cache["topics"]
        have = any(topics.values())
    return jsonify({"topics": topics, "available": have}), 200


# ---- Admin: manage the catalogue and Braight's own lessons ----------------

def _https_url(data, key, label, required=False):
    value = _text(data, key, 500, required=required, label=label)
    if value is None:
        return None
    parts = urllib.parse.urlsplit(value)
    if parts.scheme != "https" or not parts.netloc or any(ch.isspace() for ch in value):
        raise InputError(f"{label} must be a full web address starting with https://")
    return value


_MEDIA_PATH_RE = re.compile(r"^media/[A-Za-z0-9][A-Za-z0-9._ \-/]{0,300}$")


_UPLOAD_RE = re.compile(r"^upload:[0-9]{1,12}$")
_GUIDE_LINK_RE = re.compile(r"^https://(?:www\.)?braight\.in/Guide\.html\?g=([a-z0-9][a-z0-9-]{0,60})$", re.I)


def _media_url(data, media_type):
    value = _text(data, "media_url", 500, required=True, label="Media link")
    if media_type == "article":
        # a pasted link to the website's own Guide.html page is stored as guide:<slug>
        m = _GUIDE_LINK_RE.match(value)
        if m:
            value = "guide:" + m.group(1)
    if media_type == "article" and value.startswith("guide:"):
        if value[6:] not in GUIDES:
            raise InputError("Unknown guide. Available guides: " + ", ".join("guide:" + k for k in sorted(GUIDES)))
        return value
    if value.startswith("https://"):
        return _https_url(data, "media_url", "Media link", required=True)
    if _UPLOAD_RE.match(value):
        if media_type == "article":
            raise InputError("An article must be a link starting with https://")
        return value
    if media_type == "article":
        raise InputError("An article link must start with https://")
    if not _MEDIA_PATH_RE.match(value) or ".." in value or "//" in value:
        raise InputError("Media link must start with https://, or be a file on the website such as media/lesson-1.mp4")
    return value


def _bool_field(data, key, default):
    if key not in data:
        return default
    if not isinstance(data[key], bool):
        raise InputError(f"{key} must be true or false.")
    return data[key]


def _learning_item_fields(data, existing_kind=None, existing_type=None):
    item_type = existing_type or _choice(data, "item_type", LEARNING_ITEM_TYPES, default="course", label="Type")
    if item_type == "tool":
        kind = "braight"                       # a tool is always a Braight item
        if not existing_kind and data.get("kind") not in (None, "", "braight"):
            raise InputError("A tool must be a Braight item.")
    else:
        kind = existing_kind or _choice(data, "kind", LEARNING_KINDS, label="Kind")
    fields = {
        "item_type": item_type,
        "title": _text(data, "title", 200, required=True, label="Title"),
        "provider": "brAIght" if item_type == "tool" else _text(data, "provider", 100, label="Provider"),
        "topic": _choice(data, "topic", LEARNING_TOPICS, default="python", label="Topic"),
        "level": _choice(data, "level", LEARNING_LEVELS, default="beginner", label="Level"),
        "duration_text": _text(data, "duration", 40, label="Duration"),
        "price": _text(data, "price", 40, label="Price"),
        "description": _text(data, "description", 1000, label="Description"),
        "audience": _choice(data, "audience", LEARNING_AUDIENCES, default="both", label="Audience"),
        "featured": _bool_field(data, "featured", False),
        "active": _bool_field(data, "active", True),
        "sort_order": _whole_number(data.get("sort_order", 0), "Sort order", minimum=-100000, maximum=100000),
    }
    fields["url"] = _https_url(data, "url", "Course link", required=(kind == "external")) if kind == "external" else None
    return kind, fields


@app.route("/api/admin/learning", methods=["GET"])
@require_admin
def admin_learning_list():
    try:
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT i.*,
                       (SELECT COUNT(*) FROM user_purchases p WHERE p.item_id = i.id) AS subscribers,
                       (SELECT COUNT(*) FROM user_learning u WHERE u.item_id = i.id AND u.saved) AS savers,
                       (SELECT COUNT(*) FROM user_learning u WHERE u.item_id = i.id AND u.status = 'completed') AS completers
                FROM learning_items i
                ORDER BY (i.kind = 'braight') DESC, i.sort_order, i.id
                """
            )
            items = cur.fetchall()
            cur.execute("SELECT * FROM learning_lessons ORDER BY item_id, position, id")
            lessons = cur.fetchall()
            cur.execute("SELECT id, item_id, media_url, title, sort_order FROM course_audiobook_files ORDER BY item_id, sort_order, id")
            books = {}
            for b in cur.fetchall():
                books.setdefault(b["item_id"], []).append({"id": b["id"], "url": b["media_url"], "title": b["title"] or "", "sortOrder": b["sort_order"]})
        by_item = {}
        for l in lessons:
            by_item.setdefault(l["item_id"], []).append({
                "id": l["id"], "position": l["position"], "title": l["title"], "mediaType": l["media_type"],
                "mediaUrl": l["media_url"], "durationMin": l["duration_min"], "description": l["description"],
                "active": l["active"],
            })
        out = []
        for i in items:
            out.append({
                "id": i["id"], "kind": i["kind"], "item_type": i["item_type"], "title": i["title"], "provider": i["provider"], "url": i["url"],
                "topic": i["topic"], "level": i["level"], "duration": i["duration_text"], "price": i["price"],
                "description": i["description"], "audience": i["audience"], "featured": i["featured"],
                "active": i["active"], "sort_order": i["sort_order"],
                "subscribers": int(i["subscribers"]), "savers": int(i["savers"]), "completers": int(i["completers"]),
                "lessons": by_item.get(i["id"], []),
                "audiobooks": books.get(i["id"], []),
            })
        return jsonify({"items": out, "itemTypes": sorted(LEARNING_ITEM_TYPES), "audiobookFiles": True}), 200
    except Exception:
        logger.exception("admin_learning_list failed")
        return jsonify({"error": "Could not load the learning content."}), 500


_ITEM_COLUMNS = ("kind", "item_type", "title", "provider", "url", "topic", "level", "duration_text", "price",
                 "description", "audience", "featured", "active", "sort_order")


@app.route("/api/admin/learning", methods=["POST"])
@require_admin
def admin_learning_create():
    data = request.get_json(silent=True) or {}
    try:
        kind, f = _learning_item_fields(data)
    except InputError as exc:
        return _bad_request(exc)
    f["kind"] = kind
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO learning_items (" + ", ".join(_ITEM_COLUMNS) + ") VALUES ("
                + ", ".join(["%s"] * len(_ITEM_COLUMNS)) + ") RETURNING id",
                tuple(f[c] for c in _ITEM_COLUMNS),
            )
            new_id = cur.fetchone()[0]
        return jsonify({"message": "Tool added." if f["item_type"] == "tool" else "Course added.", "id": new_id}), 201
    except pg_errors.UniqueViolation:
        return jsonify({"error": "A course with that link already exists."}), 409
    except Exception:
        logger.exception("admin_learning_create failed")
        return jsonify({"error": "Could not add the course."}), 500


@app.route("/api/admin/learning/<int:item_id>", methods=["PUT"])
@require_admin
def admin_learning_update(item_id):
    data = request.get_json(silent=True) or {}
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT kind, item_type FROM learning_items WHERE id = %s", (item_id,))
            row = cur.fetchone()
            if row is None:
                return jsonify({"error": "Course not found."}), 404
            try:
                kind, f = _learning_item_fields(data, existing_kind=row[0], existing_type=row[1])
            except InputError as exc:
                return _bad_request(exc)
            cols = [c for c in _ITEM_COLUMNS if c not in ("kind", "item_type")]   # these two never change
            cur.execute(
                "UPDATE learning_items SET " + ", ".join(f"{c} = %s" for c in cols) + " WHERE id = %s",
                tuple(f[c] for c in cols) + (item_id,),
            )
        return jsonify({"message": "Tool saved." if row[1] == "tool" else "Course saved."}), 200
    except pg_errors.UniqueViolation:
        return jsonify({"error": "A course with that link already exists."}), 409
    except Exception:
        logger.exception("admin_learning_update failed")
        return jsonify({"error": "Could not save the course."}), 500


def _lesson_fields(data):
    media_type = _choice(data, "media_type", LEARNING_MEDIA_TYPES, default="video", label="Type")
    duration = data.get("duration_min")
    return {
        "title": _text(data, "title", 200, required=True, label="Title"),
        "media_type": media_type,
        "media_url": _media_url(data, media_type),
        "duration_min": None if duration in (None, "") else _whole_number(duration, "Minutes", minimum=1, maximum=1000),
        "description": _text(data, "description", 1000, label="Description"),
        "position": _whole_number(data.get("position", 1), "Order", minimum=1, maximum=10000),
        "active": _bool_field(data, "active", True),
    }


_LESSON_COLUMNS = ("title", "media_type", "media_url", "duration_min", "description", "position", "active")


@app.route("/api/admin/learning/<int:item_id>/lessons", methods=["POST"])
@require_admin
def admin_lesson_create(item_id):
    data = request.get_json(silent=True) or {}
    try:
        f = _lesson_fields(data)
    except InputError as exc:
        return _bad_request(exc)
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT kind FROM learning_items WHERE id = %s", (item_id,))
            row = cur.fetchone()
            if row is None:
                return jsonify({"error": "Course not found."}), 404
            if row[0] != "braight":
                return jsonify({"error": "Lessons can only be added to Braight courses."}), 400
            bad = _check_upload(cur, f["media_url"], f["media_type"])
            if bad:
                return jsonify({"error": bad}), 400
            cur.execute(
                "INSERT INTO learning_lessons (item_id, " + ", ".join(_LESSON_COLUMNS) + ") VALUES (%s, "
                + ", ".join(["%s"] * len(_LESSON_COLUMNS)) + ") RETURNING id",
                (item_id,) + tuple(f[c] for c in _LESSON_COLUMNS),
            )
            new_id = cur.fetchone()[0]
        return jsonify({"message": "Lesson added.", "id": new_id}), 201
    except Exception:
        logger.exception("admin_lesson_create failed")
        return jsonify({"error": "Could not add the lesson."}), 500


@app.route("/api/admin/learning/lessons/<int:lesson_id>", methods=["PUT"])
@require_admin
def admin_lesson_update(lesson_id):
    data = request.get_json(silent=True) or {}
    try:
        f = _lesson_fields(data)
    except InputError as exc:
        return _bad_request(exc)
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT media_url FROM learning_lessons WHERE id = %s FOR UPDATE", (lesson_id,))
            old = cur.fetchone()
            if old is None:
                return jsonify({"error": "Lesson not found."}), 404
            bad = _check_upload(cur, f["media_url"], f["media_type"])
            if bad:
                return jsonify({"error": bad}), 400
            cur.execute(
                "UPDATE learning_lessons SET " + ", ".join(f"{c} = %s" for c in _LESSON_COLUMNS) + " WHERE id = %s",
                tuple(f[c] for c in _LESSON_COLUMNS) + (lesson_id,),
            )
            if old[0] != f["media_url"]:
                _drop_upload(cur, old[0])
        return jsonify({"message": "Lesson saved."}), 200
    except Exception:
        logger.exception("admin_lesson_update failed")
        return jsonify({"error": "Could not save the lesson."}), 500


@app.route("/api/admin/learning/lessons/<int:lesson_id>", methods=["DELETE"])
@require_admin
def admin_lesson_delete(lesson_id):
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM learning_lessons WHERE id = %s RETURNING media_url", (lesson_id,))
            row = cur.fetchone()
            if row is None:
                return jsonify({"error": "Lesson not found."}), 404
            _drop_upload(cur, row[0])
        return jsonify({"message": "Lesson deleted."}), 200
    except Exception:
        logger.exception("admin_lesson_delete failed")
        return jsonify({"error": "Could not delete the lesson."}), 500


# --------------------------------------------------------------------------
# Delete a course, and uploaded lesson media (videos / podcasts stored in the database)
# --------------------------------------------------------------------------

MAX_AUDIOBOOKS = 30


def _audiobook_sort(data):
    return _whole_number(data.get("sort_order", 0), "Sort order", minimum=0, maximum=10000)


@app.route("/api/admin/learning/<int:item_id>/audiobooks", methods=["POST"])
@require_admin
def admin_audiobook_add(item_id):
    """Add one audio book (an uploaded audio file or an https link) to a course."""
    data = request.get_json(silent=True) or {}
    try:
        url = _media_url(data, "audio")
        title = _text(data, "title", 200, label="Title")
        sort_order = _audiobook_sort(data)
    except InputError as exc:
        return _bad_request(exc)
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT item_type FROM learning_items WHERE id = %s FOR UPDATE", (item_id,))
            row = cur.fetchone()
            if row is None or row[0] != "course":
                return jsonify({"error": "Please choose a course."}), 404
            bad = _check_upload(cur, url, "audio")
            if bad:
                if "lesson Type" in bad:
                    bad = "That file is a video. Please upload an audio file (.mp3, .m4a, .ogg or .wav)."
                return jsonify({"error": bad}), 400
            cur.execute("SELECT COUNT(*) FROM course_audiobook_files WHERE item_id = %s", (item_id,))
            if int(cur.fetchone()[0]) >= MAX_AUDIOBOOKS:
                return jsonify({"error": "A course can have up to %d audio books." % MAX_AUDIOBOOKS}), 400
            cur.execute("SELECT 1 FROM course_audiobook_files WHERE media_url = %s", (url,))
            if url.startswith("upload:") and cur.fetchone() is not None:
                return jsonify({"error": "That uploaded file is already linked to a course."}), 400
            cur.execute(
                "INSERT INTO course_audiobook_files (item_id, media_url, title, sort_order) VALUES (%s, %s, %s, %s) RETURNING id",
                (item_id, url, title, sort_order))
            new_id = cur.fetchone()[0]
        return jsonify({"message": "Audio book linked to the course.", "id": new_id}), 201
    except Exception:
        logger.exception("admin_audiobook_add failed")
        return jsonify({"error": "Could not link the audio book."}), 500


@app.route("/api/admin/learning/audiobooks/<int:book_id>", methods=["PUT"])
@require_admin
def admin_audiobook_update(book_id):
    """Edit an audio book: its title and sort order, and optionally replace its file or link (media_url)."""
    data = request.get_json(silent=True) or {}
    try:
        title = _text(data, "title", 200, label="Title")
        sort_order = _audiobook_sort(data)
        url = _media_url(data, "audio") if data.get("media_url") not in (None, "") else None
    except InputError as exc:
        return _bad_request(exc)
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT media_url FROM course_audiobook_files WHERE id = %s FOR UPDATE", (book_id,))
            row = cur.fetchone()
            if row is None:
                return jsonify({"error": "Audio book not found."}), 404
            old_url = row[0]
            if url is not None and url != old_url:
                bad = _check_upload(cur, url, "audio")
                if bad:
                    if "lesson Type" in bad:
                        bad = "That file is a video. Please upload an audio file (.mp3, .m4a, .ogg or .wav)."
                    return jsonify({"error": bad}), 400
                if url.startswith("upload:"):
                    cur.execute("SELECT 1 FROM course_audiobook_files WHERE media_url = %s", (url,))
                    if cur.fetchone() is not None:
                        return jsonify({"error": "That uploaded file is already linked to a course."}), 400
                cur.execute("UPDATE course_audiobook_files SET media_url = %s, title = %s, sort_order = %s WHERE id = %s",
                            (url, title, sort_order, book_id))
                _drop_upload(cur, old_url)              # the replaced file is no longer needed
            else:
                cur.execute("UPDATE course_audiobook_files SET title = %s, sort_order = %s WHERE id = %s", (title, sort_order, book_id))
        return jsonify({"message": "Audio book updated."}), 200
    except Exception:
        logger.exception("admin_audiobook_update failed")
        return jsonify({"error": "Could not update the audio book."}), 500


@app.route("/api/admin/learning/audiobooks/<int:book_id>", methods=["DELETE"])
@require_admin
def admin_audiobook_remove(book_id):
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM course_audiobook_files WHERE id = %s RETURNING media_url", (book_id,))
            row = cur.fetchone()
            if row is None:
                return jsonify({"error": "Audio book not found."}), 404
            _drop_upload(cur, row[0])
        return jsonify({"message": "Audio book removed."}), 200
    except Exception:
        logger.exception("admin_audiobook_remove failed")
        return jsonify({"error": "Could not remove the audio book."}), 500


@app.route("/api/admin/learning/<int:item_id>", methods=["DELETE"])
@require_admin
def admin_learning_delete(item_id):
    """Deletes the course, its lessons, every user's saved/subscribed/progress for it, and uploaded files."""
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT media_url FROM learning_lessons WHERE item_id = %s", (item_id,))
            urls = [r[0] for r in cur.fetchall()]
            cur.execute("SELECT media_url FROM course_audiobook_files WHERE item_id = %s", (item_id,))
            urls += [r[0] for r in cur.fetchall()]
            cur.execute("DELETE FROM learning_items WHERE id = %s", (item_id,))
            if cur.rowcount == 0:
                return jsonify({"error": "Course not found."}), 404
            for u in urls:
                _drop_upload(cur, u)
        return jsonify({"message": "Course deleted."}), 200
    except Exception:
        logger.exception("admin_learning_delete failed")
        return jsonify({"error": "Could not delete the course."}), 500


MEDIA_CHUNK_BYTES = 3 * 1024 * 1024
MEDIA_MAX_BYTES = 200 * 1024 * 1024        # one file
MEDIA_TOTAL_MAX_BYTES = 600 * 1024 * 1024  # all uploaded lesson files together
MEDIA_LINK_SECONDS = 6 * 3600
_MP3 = lambda b: b.startswith(b"ID3") or (len(b) > 1 and b[0] == 0xFF and (b[1] & 0xE0) == 0xE0)
_FTYP = lambda b: len(b) >= 8 and b[4:8] == b"ftyp"
# extension -> (content type, lesson type, check that the bytes really are that kind of file)
MEDIA_TYPES = {
    "mp4":  ("video/mp4", "video", _FTYP),
    "webm": ("video/webm", "video", lambda b: b.startswith(b"\x1a\x45\xdf\xa3")),
    "mp3":  ("audio/mpeg", "audio", _MP3),
    "m4a":  ("audio/mp4", "audio", _FTYP),
    "ogg":  ("audio/ogg", "audio", lambda b: b.startswith(b"OggS")),
    "wav":  ("audio/wav", "audio", lambda b: len(b) >= 12 and b[:4] == b"RIFF" and b[8:12] == b"WAVE"),
}


def _upload_id(url):
    return int(url.split(":", 1)[1]) if isinstance(url, str) and _UPLOAD_RE.match(url) else None


def _drop_upload(cur, url):
    """Remove the stored file a lesson pointed at (no-op for ordinary links)."""
    mid = _upload_id(url)
    if mid is not None:
        cur.execute("DELETE FROM lesson_media WHERE id = %s", (mid,))


def _check_upload(cur, url, media_type):
    """Returns an error message if the lesson points at an upload that is missing, unfinished or the wrong type."""
    mid = _upload_id(url)
    if mid is None:
        return None
    cur.execute("SELECT lesson_type, complete FROM lesson_media WHERE id = %s", (mid,))
    row = cur.fetchone()
    if row is None or row[1] is not True:
        return "That uploaded file was not found or did not finish uploading. Please upload it again."
    if row[0] != media_type:
        return "The uploaded file is a " + ("video" if row[0] == "video" else "podcast / audio") + ". Please set the lesson Type to match."
    return None


@app.route("/api/admin/learning/media", methods=["POST"])
@require_admin
def admin_media_start():
    data = request.get_json(silent=True) or {}
    try:
        name = _text(data, "filename", 200, required=True, label="File name")
        size = _whole_number(data.get("size"), "File size", minimum=1, maximum=MEDIA_MAX_BYTES)
    except InputError as exc:
        return _bad_request(exc)
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in MEDIA_TYPES:
        return jsonify({"error": "Allowed files: .mp4 .webm (video) and .mp3 .m4a .ogg .wav (audio)."}), 400
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "DELETE FROM lesson_media m WHERE m.created_at < NOW() - INTERVAL '2 days' "
                "AND NOT EXISTS (SELECT 1 FROM learning_lessons l WHERE l.media_url = 'upload:' || m.id) "
                "AND NOT EXISTS (SELECT 1 FROM course_audiobook_files a WHERE a.media_url = 'upload:' || m.id)")
            cur.execute("SELECT COALESCE(SUM(size_bytes), 0) FROM lesson_media")
            if int(cur.fetchone()[0]) + size > MEDIA_TOTAL_MAX_BYTES:
                return jsonify({"error": "The storage reserved for lesson files is full. Delete an unused lesson file or use a YouTube / Vimeo link."}), 400
            cur.execute(
                "INSERT INTO lesson_media (filename, content_type, lesson_type, size_bytes, chunk_bytes) "
                "VALUES (%s, %s, %s, %s, %s) RETURNING id",
                (name, MEDIA_TYPES[ext][0], MEDIA_TYPES[ext][1], size, MEDIA_CHUNK_BYTES))
            mid = cur.fetchone()[0]
        return jsonify({"id": mid, "chunkBytes": MEDIA_CHUNK_BYTES, "mediaType": MEDIA_TYPES[ext][1]}), 201
    except Exception:
        logger.exception("admin_media_start failed")
        return jsonify({"error": "Could not start the upload."}), 500


@app.route("/api/admin/learning/media/<int:mid>/chunk/<int:n>", methods=["PUT"])
@require_admin
def admin_media_chunk(mid, n):
    body = request.get_data(cache=False)
    if not body or len(body) > MEDIA_CHUNK_BYTES:
        return jsonify({"error": "Bad chunk size."}), 400
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT filename, size_bytes, complete FROM lesson_media WHERE id = %s FOR UPDATE", (mid,))
            m = cur.fetchone()
            if m is None or m[2]:
                return jsonify({"error": "Upload not found."}), 404
            cur.execute("SELECT COUNT(*), COALESCE(SUM(octet_length(data)), 0) FROM lesson_media_chunks WHERE media_id = %s", (mid,))
            count, have = cur.fetchone()
            if n != count or int(have) != n * MEDIA_CHUNK_BYTES:
                return jsonify({"error": "Chunk out of order. Please start the upload again."}), 409
            if int(have) + len(body) > m[1]:
                return jsonify({"error": "More data than the file size you declared."}), 400
            if n == 0:
                ext = m[0].rsplit(".", 1)[-1].lower()
                if not MEDIA_TYPES[ext][2](body[:16]):
                    return jsonify({"error": "That file does not look like a real ." + ext + " file."}), 400
            cur.execute("INSERT INTO lesson_media_chunks (media_id, n, data) VALUES (%s, %s, %s)", (mid, n, body))
        return jsonify({"ok": True}), 200
    except Exception:
        logger.exception("admin_media_chunk failed")
        return jsonify({"error": "Could not store that part of the file."}), 500


@app.route("/api/admin/learning/media/<int:mid>/finish", methods=["POST"])
@require_admin
def admin_media_finish(mid):
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT size_bytes, complete, lesson_type FROM lesson_media WHERE id = %s FOR UPDATE", (mid,))
            m = cur.fetchone()
            if m is None:
                return jsonify({"error": "Upload not found."}), 404
            cur.execute("SELECT COALESCE(SUM(octet_length(data)), 0) FROM lesson_media_chunks WHERE media_id = %s", (mid,))
            if int(cur.fetchone()[0]) != m[0]:
                return jsonify({"error": "The upload is incomplete. Please try again."}), 400
            cur.execute("UPDATE lesson_media SET complete = TRUE WHERE id = %s", (mid,))
        return jsonify({"url": "upload:%d" % mid, "mediaType": m[2]}), 200
    except Exception:
        logger.exception("admin_media_finish failed")
        return jsonify({"error": "Could not finish the upload."}), 500


@app.route("/api/admin/learning/media/<int:mid>", methods=["DELETE"])
@require_admin
def admin_media_abort(mid):
    """Throw away an upload that was cancelled or failed (only if no lesson uses it)."""
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM lesson_media m WHERE m.id = %s "
                        "AND NOT EXISTS (SELECT 1 FROM learning_lessons l WHERE l.media_url = 'upload:' || m.id) "
                        "AND NOT EXISTS (SELECT 1 FROM course_audiobook_files a WHERE a.media_url = 'upload:' || m.id)", (mid,))
        return jsonify({"ok": True}), 200
    except Exception:
        logger.exception("admin_media_abort failed")
        return jsonify({"error": "Could not remove the upload."}), 500


def _media_secret():
    key = os.environ.get("MEDIA_SECRET") or os.environ.get("DB_PASSWORD") or os.environ.get("DATABASE_URL") or ""
    return hashlib.sha256(("braight-media|" + key).encode("utf-8")).digest()


def _media_sig(mid, exp):
    return hmac.new(_media_secret(), ("%d.%d" % (mid, exp)).encode("ascii"), hashlib.sha256).hexdigest()


@app.route("/api/learning/lessons/<int:lesson_id>/media", methods=["GET"])
@require_session
def learning_lesson_media(lesson_id):
    """A logged-in user who may see this lesson gets a short-lived link for its uploaded file
    (<video> and <audio> cannot send the login header, so the link carries a signed expiry)."""
    try:
        user_id, program = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT l.media_url FROM learning_lessons l JOIN learning_items i ON i.id = l.item_id
                WHERE l.id = %s AND l.active AND i.active AND i.kind = 'braight'
                  AND (i.audience = 'both' OR i.audience = %s)
                  AND (i.item_type = 'tool' OR EXISTS (SELECT 1 FROM user_purchases p WHERE p.user_id = %s AND p.item_id = i.id))
                """, (lesson_id, program, user_id))
            row = cur.fetchone()
        mid = _upload_id(row[0]) if row else None
        if mid is None:
            return jsonify({"error": "Lesson not found."}), 404
        exp = int(time.time()) + MEDIA_LINK_SECONDS
        return jsonify({"path": "/api/learning/media/%d?e=%d&t=%s" % (mid, exp, _media_sig(mid, exp))}), 200
    except Exception:
        logger.exception("learning_lesson_media failed")
        return jsonify({"error": "Could not open this lesson."}), 500


@app.route("/api/learning/media/<int:mid>", methods=["GET"])
def learning_media_file(mid):
    try:
        exp = int(request.args.get("e", "0"))
    except ValueError:
        exp = 0
    sig = request.args.get("t", "")
    if exp < time.time() or not hmac.compare_digest(sig, _media_sig(mid, exp)):
        return jsonify({"error": "This link has expired. Please reopen the lesson."}), 403
    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT content_type, size_bytes, chunk_bytes FROM lesson_media WHERE id = %s AND complete", (mid,))
            m = cur.fetchone()
    except Exception:
        logger.exception("learning_media_file failed")
        return jsonify({"error": "Could not load the file."}), 500
    if m is None:
        return jsonify({"error": "File not found."}), 404
    ctype, size, cs = m
    start, end, status = 0, size - 1, 200
    rng = request.headers.get("Range")
    if rng:
        mt = re.match(r"^bytes=(\d*)-(\d*)$", rng.strip())
        if not mt or (mt.group(1) == "" and mt.group(2) == ""):
            return Response(status=416, headers={"Content-Range": "bytes */%d" % size})
        if mt.group(1) == "":
            start = max(size - int(mt.group(2)), 0)
        else:
            start = int(mt.group(1))
            if mt.group(2):
                end = min(int(mt.group(2)), size - 1)
        if start > end or start >= size:
            return Response(status=416, headers={"Content-Range": "bytes */%d" % size})
        status = 206

    def generate():
        pos = start
        while pos <= end:
            n, off = divmod(pos, cs)
            take = min(cs - off, end - pos + 1)
            with get_connection() as conn, conn.cursor() as cur:
                cur.execute("SELECT substring(data FROM %s FOR %s) FROM lesson_media_chunks WHERE media_id = %s AND n = %s",
                            (off + 1, take, mid, n))
                row = cur.fetchone()
            if not row or row[0] is None:
                return
            yield bytes(row[0])
            pos += take

    headers = {
        "Content-Type": ctype, "Content-Length": str(end - start + 1), "Accept-Ranges": "bytes",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=3600",
        "Content-Security-Policy": "sandbox",
    }
    if status == 206:
        headers["Content-Range"] = "bytes %d-%d/%d" % (start, end, size)
    return Response(generate(), status=status, headers=headers)


# --------------------------------------------------------------------------
# My Tasks
# --------------------------------------------------------------------------
#
# user_tasks    a user's tasks, each for one day (task_date)
# task_popups   one row per user and day, created by the daily cron job (prepare_daily_task_popups()
#               in inactivate_stale_users.sql) for users who have open tasks that day. The popup is
#               shown once, at the first login after it was prepared, then shown_at is filled.
#
# "Today" is the date in India (Asia/Kolkata), the same as the database function uses.

TASK_TZ = "Asia/Kolkata"
MAX_TASKS_PER_DAY = 50
MAX_TASK_DAYS_AHEAD = 90


def _task_today(cur):
    cur.execute("SELECT (now() AT TIME ZONE %s)::date AS d", (TASK_TZ,))
    row = cur.fetchone()
    return row["d"] if isinstance(row, dict) else row[0]


# Voice notes: a task can carry one short recording, kept in the database (the web host's disk is
# wiped on every deploy, so files on disk would vanish). Only the task's owner can hear it.
VOICE_MAX_BYTES = 1024 * 1024            # one recording
VOICE_MAX_SECONDS = 90
VOICE_MAX_PER_USER = 100                 # recordings kept per user
VOICE_MAX_TOTAL_BYTES = 30 * 1024 * 1024  # all of one user's recordings together


def _task_view(r):
    return {"id": r["id"], "title": r["title"], "date": r["task_date"].isoformat(), "done": bool(r["done"]),
            "hasVoice": bool(r.get("has_voice"))}


def _voice_type(data):
    """The audio type of a recording judged by its first bytes (never by what the browser claims), or None."""
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "audio/webm"          # Chrome, Edge, Firefox (WebM / Matroska)
    if data[:4] == b"OggS":
        return "audio/ogg"
    if data[4:8] == b"ftyp":
        return "audio/mp4"           # Safari
    return None


@app.route("/api/tasks", methods=["GET"])
@require_session
def tasks_list():
    """Today's tasks and the tasks planned for the coming days."""
    try:
        user_id, _ = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            today = _task_today(cur)
            cur.execute(
                """
                SELECT t.id, t.title, t.task_date, t.done,
                       EXISTS (SELECT 1 FROM task_voice_notes v WHERE v.task_id = t.id) AS has_voice
                FROM user_tasks t
                WHERE t.user_id = %s AND t.task_date >= %s AND t.task_date <= %s
                ORDER BY t.task_date, t.done, t.id
                """,
                (user_id, today, today + datetime.timedelta(days=MAX_TASK_DAYS_AHEAD)))
            rows = cur.fetchall()
        return jsonify({"today": today.isoformat(), "maxDaysAhead": MAX_TASK_DAYS_AHEAD,
                        "tasks": [_task_view(r) for r in rows]}), 200
    except Exception:
        logger.exception("tasks_list failed")
        return jsonify({"error": "Could not load your tasks."}), 500


@app.route("/api/tasks", methods=["POST"])
@require_session
def tasks_add():
    """Add a task for today (the default) or for a day in the next 90 days."""
    data = request.get_json(silent=True) or {}
    try:
        title = _text(data, "title", 200, required=True, label="Task")
        day = _date(data, "date", label="Task date")
    except InputError as exc:
        return _bad_request(exc)
    try:
        user_id, _ = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            today = _task_today(cur)
            day = day or today
            if day < today:
                return jsonify({"error": "Please choose today or a later date."}), 400
            if day > today + datetime.timedelta(days=MAX_TASK_DAYS_AHEAD):
                return jsonify({"error": "Please choose a date within the next %d days." % MAX_TASK_DAYS_AHEAD}), 400
            cur.execute("SELECT COUNT(*) AS n FROM user_tasks WHERE user_id = %s AND task_date = %s", (user_id, day))
            if cur.fetchone()["n"] >= MAX_TASKS_PER_DAY:
                return jsonify({"error": "You can have up to %d tasks on one day." % MAX_TASKS_PER_DAY}), 400
            cur.execute(
                "INSERT INTO user_tasks (user_id, task_date, title) VALUES (%s, %s, %s) "
                "RETURNING id, title, task_date, done",
                (user_id, day, title))
            row = cur.fetchone()
        return jsonify({"task": _task_view(row)}), 201
    except Exception:
        logger.exception("tasks_add failed")
        return jsonify({"error": "Could not add the task."}), 500


@app.route("/api/tasks/<int:task_id>", methods=["PUT"])
@require_session
def tasks_set_done(task_id):
    """Tick a task off, or untick it. Body: {"done": true | false}."""
    done = (request.get_json(silent=True) or {}).get("done")
    if not isinstance(done, bool):
        return jsonify({"error": "done must be true or false."}), 400
    try:
        user_id, _ = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "UPDATE user_tasks SET done = %s, done_at = CASE WHEN %s THEN now() ELSE NULL END "
                "WHERE id = %s AND user_id = %s RETURNING id, title, task_date, done",
                (done, done, task_id, user_id))
            row = cur.fetchone()
        if row is None:
            return jsonify({"error": "Task not found."}), 404
        return jsonify({"task": _task_view(row)}), 200
    except Exception:
        logger.exception("tasks_set_done failed")
        return jsonify({"error": "Could not update the task."}), 500


@app.route("/api/tasks/<int:task_id>", methods=["DELETE"])
@require_session
def tasks_delete(task_id):
    try:
        user_id, _ = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM user_tasks WHERE id = %s AND user_id = %s", (task_id, user_id))
            if cur.rowcount == 0:
                return jsonify({"error": "Task not found."}), 404
        return jsonify({"message": "Task deleted."}), 200
    except Exception:
        logger.exception("tasks_delete failed")
        return jsonify({"error": "Could not delete the task."}), 500


@app.route("/api/tasks/voice", methods=["POST"])
@require_session
def tasks_add_voice():
    """
    Add a task together with its voice note, in one step.
    Form fields: audio (the recording), title (the task text), date (YYYY-MM-DD, optional), seconds (optional).
    """
    try:
        title = _text(request.form, "title", 200, required=True, label="Task")
        day = _date(request.form, "date", label="Task date")
    except InputError as exc:
        return _bad_request(exc)
    upload = request.files.get("audio")
    if upload is None:
        return jsonify({"error": "Please record your voice note first."}), 400
    data = upload.read(VOICE_MAX_BYTES + 1)
    if not data:
        return jsonify({"error": "That recording is empty."}), 400
    if len(data) > VOICE_MAX_BYTES:
        return jsonify({"error": "That voice note is too long. Please keep it under %d seconds." % VOICE_MAX_SECONDS}), 413
    ctype = _voice_type(data)
    if ctype is None:
        return jsonify({"error": "That does not look like a voice recording."}), 400
    try:
        seconds = max(0, min(VOICE_MAX_SECONDS, int(float(request.form.get("seconds") or 0))))
    except ValueError:
        seconds = 0
    try:
        user_id, _ = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            # Lock the user's row so two simultaneous saves cannot both slip past the limits.
            cur.execute("SELECT id FROM users WHERE id = %s FOR UPDATE", (user_id,))
            today = _task_today(cur)
            day = day or today
            if day < today:
                return jsonify({"error": "Please choose today or a later date."}), 400
            if day > today + datetime.timedelta(days=MAX_TASK_DAYS_AHEAD):
                return jsonify({"error": "Please choose a date within the next %d days." % MAX_TASK_DAYS_AHEAD}), 400
            cur.execute("SELECT COUNT(*) AS n FROM user_tasks WHERE user_id = %s AND task_date = %s", (user_id, day))
            if cur.fetchone()["n"] >= MAX_TASKS_PER_DAY:
                return jsonify({"error": "You can have up to %d tasks on one day." % MAX_TASKS_PER_DAY}), 400
            cur.execute("SELECT COUNT(*) AS n, COALESCE(SUM(size_bytes), 0) AS total FROM task_voice_notes WHERE user_id = %s",
                        (user_id,))
            used = cur.fetchone()
            if used["n"] >= VOICE_MAX_PER_USER:
                return jsonify({"error": "You can keep up to %d voice notes. Delete a task with a voice note to add another." % VOICE_MAX_PER_USER}), 409
            if used["total"] + len(data) > VOICE_MAX_TOTAL_BYTES:
                return jsonify({"error": "You have reached your voice note storage limit. Delete a task with a voice note to add another."}), 409
            cur.execute(
                "INSERT INTO user_tasks (user_id, task_date, title) VALUES (%s, %s, %s) "
                "RETURNING id, title, task_date, done",
                (user_id, day, title))
            row = cur.fetchone()
            cur.execute(
                "INSERT INTO task_voice_notes (task_id, user_id, content_type, duration_sec, size_bytes, data) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (row["id"], user_id, ctype, seconds, len(data), data))
            row["has_voice"] = True
        return jsonify({"task": _task_view(row)}), 201
    except Exception:
        logger.exception("tasks_add_voice failed")
        return jsonify({"error": "Could not save the voice task."}), 500


@app.route("/api/tasks/<int:task_id>/voice", methods=["GET"])
@require_session
def tasks_get_voice(task_id):
    """The voice note of one of the caller's own tasks."""
    try:
        user_id, _ = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT content_type, data FROM task_voice_notes WHERE task_id = %s AND user_id = %s",
                        (task_id, user_id))
            row = cur.fetchone()
        if row is None:
            return jsonify({"error": "There is no voice note for this task."}), 404
        return Response(bytes(row["data"]), status=200, headers={
            "Content-Type": row["content_type"], "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store", "Content-Security-Policy": "sandbox"})
    except Exception:
        logger.exception("tasks_get_voice failed")
        return jsonify({"error": "Could not load the voice note."}), 500


@app.route("/api/tasks/popup", methods=["POST"])
@require_session
def tasks_popup():
    """
    Called by the website right after login. If the daily cron job prepared a popup for this user
    today and it has not been shown yet, returns today's open tasks and marks the popup as shown
    (so it appears once a day). Otherwise returns {"popup": null}.
    """
    try:
        user_id, _ = _learning_who()
        if user_id is None:
            return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED"}), 401
        with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            today = _task_today(cur)
            cur.execute(
                "SELECT 1 FROM task_popups WHERE user_id = %s AND popup_date = %s AND shown_at IS NULL FOR UPDATE",
                (user_id, today))
            if cur.fetchone() is None:
                return jsonify({"popup": None}), 200
            cur.execute(
                "SELECT t.id, t.title, t.task_date, t.done, "
                "EXISTS (SELECT 1 FROM task_voice_notes v WHERE v.task_id = t.id) AS has_voice "
                "FROM user_tasks t WHERE t.user_id = %s AND t.task_date = %s AND NOT t.done ORDER BY t.id",
                (user_id, today))
            rows = cur.fetchall()
            if not rows:                       # everything was ticked off already: nothing to remind
                return jsonify({"popup": None}), 200
            cur.execute("UPDATE task_popups SET shown_at = now() WHERE user_id = %s AND popup_date = %s",
                        (user_id, today))
        return jsonify({"popup": {"date": today.isoformat(), "tasks": [_task_view(r) for r in rows]}}), 200
    except Exception:
        logger.exception("tasks_popup failed")
        return jsonify({"error": "Could not load your tasks."}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="127.0.0.1", port=port, debug=False)
