import csv
import hashlib
import hmac
import io
import sys
import calendar
import json
import os
import re
import secrets
import sqlite3
import time
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import click
import psycopg
import pyotp
import webauthn
import qrcode
from cryptography.fernet import Fernet
from flask import (Flask, abort, flash, g, has_request_context, jsonify, redirect, render_template, request,
                   send_file, session, url_for)
from psycopg.rows import dict_row
from qrcode.image.svg import SvgPathImage
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

from . import logos, ai as ai_helpers
from . import backup as backups
from . import business as business_pages
from . import receipts as receipt_ocr
from . import simplefin
from . import statements as statement_pdf
from . import mailer
from . import websearch
from . import papers
from . import payoff
from .finance import (recurring_flows, bill_covers, name_words, project_balance, step_flow, retirement_projection, columns as column_layout, ASSET_KINDS, CATEGORIES, DEBTS, ESSENTIAL, INSTITUTIONS, KIND_GROUPS, KINDS, MAX_FILE, MONTHS_PER,
                      NON_SPENDING, SAVINGS_KINDS, add_months, allocate, goal_progress, goal_speedup, months_between, savings_plan,
                      budget_status, category_slot, cents, columns, day, detect_recurring, donut, flow_ratio, guess_category,
                      merchant_aliases, merchant_key, paired_columns, rule_pattern, import_rows, keyed_rows, label, next_due, parse_ofx,
                      plan_values, preset_range, scenario, FORECAST_EVERY, FORECAST_KINDS, forecast, forecast_settled,
                      month_from_index, month_index, BUSINESS_TYPES, TAX_EXTRA_KINDS, TAX_GUESS, TAX_KINDS,
                      home_office, pay_ahead_date, PAY_AHEAD_DAYS, tax_deductible, trim_progress, SUB_CADENCES, cancel_check, sub_step, sub_upcoming)


# The household's time zone sets "today", month boundaries and every time shown. Admin can change it.
TIME_ZONES = {"America/Los_Angeles": "Pacific", "America/Denver": "Mountain",
              "America/Phoenix": "Arizona (no daylight saving)", "America/Chicago": "Central",
              "America/New_York": "Eastern", "America/Anchorage": "Alaska", "Pacific/Honolulu": "Hawaii",
              "UTC": "UTC"}
DEFAULT_ZONE = os.environ.get("TZ") if os.environ.get("TZ") in TIME_ZONES else "America/Los_Angeles"
SESSION_SECONDS = 8 * 3600  # a sign-in lasts this long, then the passkey or code is asked for again


def create_app(config=None):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("APP_SECRET"),
        MFA_KEY=os.environ.get("MFA_KEY"),
        DATABASE_URL=os.environ.get("DATABASE_URL"),
        TRUSTED_HOSTS=[host for host in (os.environ.get("APP_HOST", "localhost"), os.environ.get("BIND_IP"),
                                         *os.environ.get("PUBLIC_HOST", "").split(",")) if host and host.strip()],
        SESSION_COOKIE_NAME="__Host-household",
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        PERMANENT_SESSION_LIFETIME=timedelta(seconds=SESSION_SECONDS),
        SESSION_REFRESH_EACH_REQUEST=False,
        MAX_CONTENT_LENGTH=receipt_ocr.MAX_RECEIPT + 65536,
        # Werkzeug also applies this to its read buffer while a file streams in, so it must be well above
        # the 64 KB chunk size or binary uploads (PDFs, photos) are refused as too large.
        MAX_FORM_MEMORY_SIZE=500_000,
        MAX_FORM_PARTS=32,
        BACKUP_DIR=os.environ.get("BACKUP_DIR", "/backups"),
        BACKUP_SCRYPT_N=backups.SCRYPT_N,
        # Passkeys belong to one web address: the public name when there is one.
        PASSKEY_HOST=(os.environ.get("PASSKEY_HOST") or os.environ.get("PUBLIC_HOST", "").split(",")[0].strip()
                      or os.environ.get("APP_HOST", "localhost")).lower(),
    )
    app.config.update(config or {})
    app.config.setdefault("PASSKEY_ORIGIN", f"https://{app.config['PASSKEY_HOST']}")
    if not app.config["SECRET_KEY"] or len(app.config["SECRET_KEY"]) < 32:
        raise RuntimeError("APP_SECRET must be a random secret of at least 32 characters.")
    if not app.config["DATABASE_URL"] and not app.config.get("SQLITE_PATH"):
        raise RuntimeError("Configure DATABASE_URL or an explicit local development database.")
    cipher = Fernet(app.config["MFA_KEY"].encode())
    password_method = "pbkdf2:sha256:1000000"
    dummy_hash = generate_password_hash(secrets.token_hex(32), method=password_method)
    if not app.config.get("SQLITE_PATH"):
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

    def db():
        if "db" not in g:
            if app.config.get("SQLITE_PATH"):
                conn = sqlite3.connect(app.config["SQLITE_PATH"])
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys = ON")
            else:
                conn = psycopg.connect(app.config["DATABASE_URL"], row_factory=dict_row, connect_timeout=5)
            g.db = conn
        return g.db

    def sql(query, params=()):
        conn = db()
        return conn.execute(query if isinstance(conn, sqlite3.Connection) else query.replace("?", "%s"), params)

    @app.teardown_appcontext
    def close_db(error):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    @app.cli.command("init-db")
    def init_db():
        schema = Path(__file__).with_name("schema.sql").read_text()
        with db().transaction() if not isinstance(db(), sqlite3.Connection) else db():
            for statement in schema.split(";"):
                if statement.strip():
                    sql(statement)
            # One-time move of the original two spouse logins into the users table, as admins.
            sql("""INSERT INTO app_user (id, username, name, password, secret, last_step, version, role, slot,
                                         active, must_change, created)
                   SELECT 'household-' || slot, username, name, password, secret, last_step, version, 'admin', slot,
                          1, 0, ? FROM spouse
                   WHERE slot NOT IN (SELECT slot FROM app_user WHERE slot IS NOT NULL)
                   AND username NOT IN (SELECT username FROM app_user)""", (datetime.now(timezone.utc).isoformat(),))

    USERNAME = r"[a-z0-9._-]{3,40}"

    def password_problem(password):
        if not 12 <= len(password) <= 256:
            return "Use a password of 12–256 characters."
        return None

    def hash_password(password):
        return generate_password_hash(password, method=password_method)

    @app.cli.command("set-user")
    @click.argument("slot", type=click.IntRange(1, 2))
    @click.argument("username")
    @click.argument("name")
    @click.option("--password", default=None, hide_input=True, help="The password (asked for when left out).")
    @click.option("--password-stdin", is_flag=True, help="Read the password from standard input (for scripts).")
    def set_user(slot, username, name, password, password_stdin):
        """Create or reset one of the two household members (an admin) from the server console."""
        if password_stdin:
            password = sys.stdin.readline().rstrip("\r\n")
        elif password is None:
            password = click.prompt("Password", hide_input=True, confirmation_prompt=True)
        if not re.fullmatch(USERNAME, username) or password_problem(password):
            raise click.ClickException("Use a lowercase username (3–40 characters) and a password of 12–256 characters.")
        try:
            name = label(name)
            existing = sql("SELECT id FROM app_user WHERE slot=?", (slot,)).fetchone()
            if existing:
                sql("""UPDATE app_user SET username=?, name=?, password=?, version=version+1, active=1,
                       must_change=0, role='admin' WHERE id=?""", (username, name, hash_password(password), existing["id"]))
            else:
                sql("""INSERT INTO app_user (id, username, name, password, role, slot, created)
                       VALUES (?, ?, ?, ?, 'admin', ?, ?)""",
                    (uuid4().hex, username, name, hash_password(password), slot, datetime.now(timezone.utc).isoformat()))
            db().commit()
        except (ValueError, psycopg.IntegrityError, sqlite3.IntegrityError) as exc:
            raise click.ClickException("Check the display name and choose a unique username.") from exc
        click.echo("Login saved. Existing sessions were revoked. Existing MFA is retained.")

    @app.cli.command("set-admin")
    @click.argument("username")
    @click.argument("name")
    @click.password_option()
    def set_admin(username, name, password):
        """Recovery: create an admin, or make an existing user an active admin with a new password."""
        if not re.fullmatch(USERNAME, username) or password_problem(password):
            raise click.ClickException("Use a lowercase username (3–40 characters) and a password of 12–256 characters.")
        name = label(name)
        if sql("""UPDATE app_user SET name=?, password=?, role='admin', active=1, must_change=0, version=version+1
                  WHERE username=?""", (name, hash_password(password), username)).rowcount == 0:
            sql("INSERT INTO app_user (id, username, name, password, role, created) VALUES (?, ?, ?, ?, 'admin', ?)",
                (uuid4().hex, username, name, hash_password(password), datetime.now(timezone.utc).isoformat()))
        db().commit()
        click.echo("Admin saved. Existing sessions for this user were revoked.")

    @app.cli.command("reset-mfa")
    @click.argument("who")
    @click.confirmation_option(prompt="Reset this user's authenticator and revoke their sessions?")
    def reset_mfa(who):
        """Reset an authenticator by household slot (1 or 2) or username."""
        column = "slot" if who in ("1", "2") else "username"
        if not sql(f"UPDATE app_user SET secret=NULL,last_step=-1,version=version+1 WHERE {column}=?",
                   (int(who) if column == "slot" else who,)).rowcount:
            raise click.ClickException("No such user.")
        sql(f"DELETE FROM passkey WHERE user_id IN (SELECT id FROM app_user WHERE {column}=?)",
            (int(who) if column == "slot" else who,))
        db().commit()
        click.echo("Authenticator and passkeys reset. The user must sign in and enroll again.")

    def audit(action, detail, account=None, actor=None):
        sql("INSERT INTO audit VALUES (?, ?, ?, ?, ?, ?)",
            (uuid4().hex, datetime.now(timezone.utc).isoformat(), actor or g.user["username"],
             account, action, detail))

    @app.errorhandler(413)
    def too_large(_error):
        limit = {"statement_upload": statement_pdf.MAX_STATEMENT,
                 "asset_documents_upload": papers.MAX_UPLOAD, "business_documents_upload": papers.MAX_UPLOAD}.get(request.endpoint, receipt_ocr.MAX_RECEIPT)
        flash(f"That file is too large to upload (the limit is {limit // 1_000_000} MB).", "error")
        back = request.referrer or ""
        same_site = urllib.parse.urlsplit(back).netloc == request.host
        return redirect(back if same_site else url_for("dashboard"))

    def household_zone():
        row = sql("SELECT value FROM household_setting WHERE name='time_zone'").fetchone()
        return row["value"] if row and row["value"] in TIME_ZONES else DEFAULT_ZONE

    def apply_zone():
        """Run this process in the household's chosen time zone, so date.today() and local times follow it.
        With no choice saved, the server's own zone (TZ in compose.yaml) stays as it is."""
        row = sql("SELECT value FROM household_setting WHERE name='time_zone'").fetchone()
        zone = row["value"] if row and row["value"] in TIME_ZONES else None
        if zone and os.environ.get("TZ") != zone:
            os.environ["TZ"] = zone
            time.tzset()
        return zone

    def local_stamp(value):
        """A stored timestamp (UTC or with an offset) in the household's zone; None for a plain date."""
        if isinstance(value, datetime):
            moment = value
        else:
            text = str(value or "").strip()
            if len(text) <= 10:
                return None
            try:
                moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
        zone = os.environ.get("TZ")
        return moment.astimezone(ZoneInfo(zone)) if zone in TIME_ZONES else moment.astimezone()

    @app.template_filter("day")
    def day_filter(value):
        moment = local_stamp(value)
        return moment.strftime("%Y-%m-%d") if moment else str(value or "")[:10]

    @app.template_filter("weekday_date")
    def weekday_date_filter(value):
        """An ISO date as "Fri, Dec 18", with the year when it isn't this year."""
        try:
            day = date.fromisoformat(str(value)[:10])
        except ValueError:
            return str(value or "")
        return day.strftime("%a, %b %-d" if day.year == date.today().year else "%a, %b %-d, %Y")

    @app.template_filter("clock")
    def clock_filter(value):
        moment = local_stamp(value)
        return moment.strftime("%-I:%M %p") if moment else ""

    @app.template_filter("when")
    def when_filter(value):
        moment = local_stamp(value)
        return moment.strftime("%Y-%m-%d %-I:%M %p") if moment else str(value or "")[:16].replace("T", " ")

    def local_path(url):
        """The path and query of a same-site URL, or None, so a redirect can never leave the site."""
        parts = urllib.parse.urlsplit(url or "")
        if parts.netloc != request.host or not parts.path.startswith("/") or parts.path.startswith("//"):
            return None
        return parts.path + ("?" + parts.query if parts.query else "")

    def signed_in_now():
        return bool(session.get("uid") and session.get("verified")
                    and time.time() - session.get("verified_at", 0) <= SESSION_SECONDS)

    def to_login(back=None, message=None):
        session.clear()
        if back and back.startswith("/") and not back.startswith("//"):
            session["after_login"] = back[:500]
        if message:
            flash(message, "error")
        return redirect(url_for("login"))

    @app.before_request
    def guard():
        if request.endpoint in {None, "static", "health", "manifest", "service_worker"}:
            return
        if request.endpoint == "statement_upload":  # statements can be much larger than receipt photos
            request.max_content_length = statement_pdf.MAX_STATEMENT + 65536
        if request.endpoint in ("asset_documents_upload", "business_documents_upload"):
            request.max_content_length = papers.MAX_UPLOAD + 65536
        if request.endpoint == "admin_backup_restore" and session.get("admin_until", 0) > time.time():
            request.max_content_length = RESTORE_MAX  # only for an unlocked admin session
        apply_zone()
        auth_pages = {"login", "mfa", "mfa_qr", "logout"}

        def signed_out():
            if request.method == "POST":  # say so, since what was sent (maybe a receipt photo) was not saved
                return to_login(local_path(request.referrer), "You were signed out, so that wasn't saved. "
                                "Sign in and try again.")
            return to_login(request.full_path.rstrip("?") if request.endpoint not in auth_pages else None)

        if request.method == "POST":
            expected = session.get("csrf", "")
            candidate = request.form.get("csrf", "")
            if not expected or not candidate.isascii() or not hmac.compare_digest(expected, candidate):
                # Nothing is saved. Usually the sign-in ran out while the page sat open (a phone app
                # left on the receipt camera), so say that and come back here after signing in.
                back = local_path(request.referrer)
                app.logger.warning("Form check failed on %s: session token %s, form token %s, signed in %s, "
                                   "%s bytes, fields %s, files %s, %s", request.path,
                                   "present" if expected else "missing", "present" if candidate else "missing",
                                   signed_in_now(), request.content_length, sorted(request.form.keys())[:10],
                                   sorted(request.files.keys())[:5], request.user_agent.string[:120])
                if request.endpoint not in auth_pages and not signed_in_now():
                    return signed_out()
                flash("That page was out of date, so nothing was saved. Please try again.", "error")
                return redirect(back or url_for("login" if request.endpoint in auth_pages else "dashboard"))
        session.setdefault("csrf", secrets.token_urlsafe(32))
        g.user = None
        if "uid" in session:
            g.user = sql("SELECT * FROM app_user WHERE id=?", (session["uid"],)).fetchone()
            if (not g.user or not g.user["active"] or g.user["version"] != session.get("version")
                    or (session.get("verified") and time.time() - session.get("verified_at", 0) > SESSION_SECONDS)):
                return signed_out()
        elif "slot" in session:  # a session from before user management: sign in again
            return signed_out()
        if request.endpoint not in auth_pages and (
                not g.user or not session.get("verified") or not g.user["secret"]):
            if g.user:
                return redirect(url_for("mfa"))
            return signed_out()
        if g.user and session.get("verified"):
            open_to_all = {"my_account", "logout", "mfa", "mfa_qr", "login"}
            if g.user["must_change"] and request.endpoint not in open_to_all:
                return redirect(url_for("my_account"))
            if g.user["role"] == "viewer" and request.method == "POST" and request.endpoint not in open_to_all:
                abort(403, "Your account is view-only. Ask an admin for edit access.")
            if request.endpoint.startswith("admin_"):
                if g.user["role"] != "admin":
                    abort(403, "Only admins can manage users.")
                if request.endpoint != "admin_verify" and session.get("admin_until", 0) < time.time():
                    return redirect(url_for("admin_verify"))

    @app.after_request
    def headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'self'; img-src 'self' blob:; script-src 'self'; "
            "manifest-src 'self'; worker-src 'self'; connect-src 'self'; form-action 'self'; "
            "base-uri 'none'; frame-ancestors 'none'")
        return response

    @app.get("/health")
    def health():
        sql("SELECT id FROM app_user LIMIT 1")
        return "ok\n"

    def rate_limit(identity, cap):
        bucket = int(time.time()) // 300
        row = sql("""INSERT INTO throttle VALUES (?, ?, 1)
                     ON CONFLICT (identity) DO UPDATE SET attempts=CASE
                     WHEN throttle.bucket=excluded.bucket THEN throttle.attempts+1 ELSE 1 END,
                     bucket=excluded.bucket RETURNING attempts""", (identity, bucket)).fetchone()
        sql("DELETE FROM throttle WHERE bucket < ?", (bucket - 12,))
        db().commit()
        if row["attempts"] > cap:
            abort(429, "Too many attempts. Try again in five minutes.")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            rate_limit("login:" + (request.remote_addr or "local"), 15)
            username = request.form.get("username", "").strip().lower()[:40]
            # Also cap attempts per username, so guesses spread over many addresses still stop.
            rate_limit("login-user:" + username, 30)
            password = request.form.get("password", "")
            user = sql("SELECT * FROM app_user WHERE username=?", (username,)).fetchone()
            if (len(password) <= 256 and check_password_hash(user["password"] if user else dummy_hash, password)
                    and user and user["active"]):
                after = session.get("after_login")
                session.clear()
                session.update(uid=user["id"], version=user["version"], started=int(time.time()))
                if after:
                    session["after_login"] = after
                session.permanent = True
                return redirect(url_for("mfa"))
            flash("Username or password did not match.", "error")
        return render_template("auth.html", mode="login")

    def enrollment():
        if not g.user or time.time() - session.get("started", 0) > 600:
            session.clear()
            return None
        return g.user

    def pending_secret():
        # Bind enrollment to this password-authenticated session without putting the seed in plaintext in a cookie.
        if "pending" not in session:
            session["pending"] = cipher.encrypt(pyotp.random_base32().encode()).decode()
        return cipher.decrypt(session["pending"].encode()).decode()

    @app.get("/mfa/qr")
    def mfa_qr():
        user = enrollment()
        if not user or user["secret"]:
            abort(404)
        uri = pyotp.TOTP(pending_secret()).provisioning_uri(name=user["username"], issuer_name="Household Finance")
        svg = qrcode.make(uri, image_factory=SvgPathImage)
        content = io.BytesIO()
        svg.save(content)
        content.seek(0)
        return send_file(content, mimetype="image/svg+xml")

    # ------------------------------------------------------------------ passkeys
    def passkeys_here():
        """Passkeys only work at the address they were made for."""
        return request.host.split(":")[0].lower() == app.config["PASSKEY_HOST"]

    def user_passkeys(user_id):
        return [dict(r) for r in sql("SELECT * FROM passkey WHERE user_id=? ORDER BY created", (user_id,))]

    def passkey_descriptors(keys):
        known = {t.value for t in webauthn.helpers.structs.AuthenticatorTransport}
        return [webauthn.helpers.structs.PublicKeyCredentialDescriptor(
            id=webauthn.base64url_to_bytes(k["id"]),
            transports=[webauthn.helpers.structs.AuthenticatorTransport(t) for t in k["transports"].split(",") if t in known] or None)
            for k in keys]

    def remember_challenge(user_id, purpose, challenge):
        now = int(time.time())
        sql("DELETE FROM passkey_challenge WHERE created < ? OR (user_id=? AND purpose=?)", (now - 600, user_id, purpose))
        token = secrets.token_urlsafe(16)
        sql("INSERT INTO passkey_challenge VALUES (?, ?, ?, ?, ?)",
            (token, webauthn.helpers.bytes_to_base64url(challenge), user_id, purpose, now))
        db().commit()
        session[f"passkey_{purpose}"] = token

    def take_challenge(user_id, purpose):
        """The challenge this session was given for ``purpose``, used up so it works only once."""
        token = session.pop(f"passkey_{purpose}", "")
        row = sql("SELECT * FROM passkey_challenge WHERE id=? AND user_id=? AND purpose=? AND created >= ?",
                  (token, user_id, purpose, int(time.time()) - 600)).fetchone()
        if not row or not sql("DELETE FROM passkey_challenge WHERE id=?", (token,)).rowcount:
            return None
        return webauthn.base64url_to_bytes(row["challenge"])

    def passkey_request(user, purpose):
        """Options (JSON) for the browser to sign in with one of ``user``'s passkeys, or None."""
        keys = user_passkeys(user["id"])
        if not keys or not passkeys_here():
            return None
        options = webauthn.generate_authentication_options(
            rp_id=app.config["PASSKEY_HOST"], allow_credentials=passkey_descriptors(keys),
            user_verification=webauthn.helpers.structs.UserVerificationRequirement.REQUIRED)
        remember_challenge(user["id"], purpose, options.challenge)
        return webauthn.options_to_json(options)

    PASSKEY_FRESH = 15 * 60  # adding a passkey right after signing in needs no extra code

    PASSKEY_ERRORS = (ValueError, KeyError, TypeError, webauthn.helpers.exceptions.WebAuthnException)

    def check_passkey(user, raw, purpose):
        """True when ``raw`` (the browser's answer, JSON) signs the challenge this session was given with one
        of ``user``'s passkeys, verified by face, fingerprint or device PIN."""
        challenge = take_challenge(user["id"], purpose)
        if not challenge or not raw or len(raw) > 20000:
            return False
        try:
            key = sql("SELECT * FROM passkey WHERE id=? AND user_id=?", (json.loads(raw)["id"], user["id"])).fetchone()
            if not key:
                return False
            result = webauthn.verify_authentication_response(
                credential=raw, expected_challenge=challenge, expected_rp_id=app.config["PASSKEY_HOST"],
                expected_origin=app.config["PASSKEY_ORIGIN"], credential_public_key=webauthn.base64url_to_bytes(key["public_key"]),
                credential_current_sign_count=key["sign_count"], require_user_verification=True)
        except PASSKEY_ERRORS:
            return False
        sql("UPDATE passkey SET sign_count=?, last_used=? WHERE id=?",
            (result.new_sign_count, datetime.now(timezone.utc).isoformat(), key["id"]))
        return True

    def finish_sign_in(how):
        audit("Sign-in", how)
        db().commit()
        session.pop("pending", None)
        session.pop("started", None)
        session["verified"] = True
        session["verified_at"] = int(time.time())
        session["csrf"] = secrets.token_urlsafe(32)
        return redirect(session.pop("after_login", None) or url_for("dashboard"))

    @app.route("/mfa", methods=["GET", "POST"])
    def mfa():
        if session.get("verified") and g.user and g.user["secret"]:
            return redirect(url_for("dashboard"))
        user = enrollment()
        if not user:
            return redirect(url_for("login"))
        seed = cipher.decrypt(user["secret"].encode()).decode() if user["secret"] else pending_secret()
        if request.method == "POST" and request.form.get("credential") and user["secret"]:
            rate_limit(f"mfa:{user['id']}", 10)
            if check_passkey(user, request.form["credential"], "signin"):
                sql("UPDATE app_user SET last_login=? WHERE id=?", (datetime.now().astimezone().isoformat(), user["id"]))
                return finish_sign_in("Passkey verified")
            db().commit()
            flash("That passkey didn't work. Try again, or use your authenticator code.", "error")
            return redirect(url_for("mfa"))
        if request.method == "POST":
            rate_limit(f"mfa:{user['id']}", 10)
            code = request.form.get("code", "")
            if re.fullmatch(r"[0-9]{6}", code):
                current = int(time.time()) // 30
                totp = pyotp.TOTP(seed)
                for step in (current, current - 1, current + 1):
                    if not hmac.compare_digest(totp.at(step * 30), code):
                        continue
                    updated = sql("""UPDATE app_user SET secret=?, last_step=?, last_login=? WHERE id=? AND version=?
                                     AND last_step<? AND COALESCE(secret,'')=?""",
                                  (user["secret"] or session["pending"], step, datetime.now().astimezone().isoformat(),
                                   user["id"], user["version"], step, user["secret"] or ""))
                    if updated.rowcount:
                        return finish_sign_in("Authenticator verified")
                    break
            flash("Enter a current authenticator code that has not been used.", "error")
        return render_template("auth.html", mode="mfa", seed=None if user["secret"] else seed,
                               passkey=passkey_request(user, "signin") if user["secret"] else None)

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.template_filter("money")
    def money(value):
        value = Decimal(value) / 100
        return f"-${-value:,.2f}" if value < 0 else f"${value:,.2f}"

    @app.template_filter("short_money")
    def short_money(value):
        value = Decimal(value) / 100
        if abs(value) >= 1_000_000:
            return f"${value / 1_000_000:,.2f}".rstrip("0").rstrip(".") + "M"
        if abs(value) >= 1000:
            return f"${value / 1000:,.1f}k".replace(".0k", "k")
        return f"${value:,.0f}"

    app.jinja_env.filters["cat"] = category_slot

    def get_account(account_id):
        account = sql("SELECT * FROM account WHERE id=?", (account_id,)).fetchone()
        if not account:
            abort(404)
        return account

    def balance(account, ending):
        delta = sql("SELECT COALESCE(SUM(amount),0) AS total FROM entry LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry WHERE account=? AND posted<=? AND excluded_entry.entry IS NULL",
                    (account["id"], ending)).fetchone()["total"]
        return int(account["opening"] + delta)  # PostgreSQL sums BIGINT as numeric (Decimal)

    def bank_view(account, current):
        """What the bank last said beyond posted transactions: its available balance (for cash
        accounts), remaining credit (for credit cards) and pending items. ``current`` is the
        account's recorded balance."""
        row = sql("SELECT * FROM bank_available WHERE account=?", (account["id"],)).fetchone()
        limit = sql("SELECT amount FROM credit_limit WHERE account=?", (account["id"],)).fetchone()
        if not row and not limit:
            return None
        view = dict(row) if row else dict(available=None, pending_total=0, pending_count=0, as_of=None)
        view["show_available"] = view["available"] is not None and account["kind"] not in DEBTS
        view["as_of_label"] = view["stale"] = None
        if view.get("as_of"):  # when the bank's figures are from (SimpleFIN's own refresh time)
            when = datetime.fromisoformat(view["as_of"])
            view["as_of_label"] = when.astimezone().strftime("%a %b %-d, %-I:%M %p")
            view["stale"] = datetime.now(timezone.utc) - when > timedelta(hours=12)
        view["limit"] = limit["amount"] if limit else None
        view["credit"] = view["credit_source"] = None
        if account["kind"] == "Credit card":
            # Banks report a card's remaining credit with either sign. Some (Synchrony) always send 0,
            # which means "not reported", so the card's limit is used instead when it's known.
            if view["available"]:
                view["credit"], view["credit_source"] = abs(view["available"]), "bank"
            elif view["limit"] is not None:
                view["credit"] = max(0, view["limit"] + current + view["pending_total"])
                view["credit_source"] = "limit"
        return view

    CARD_COLORS = {"navy": "Navy", "black": "Black", "charcoal": "Charcoal", "blue": "Blue", "teal": "Teal",
                   "green": "Green", "red": "Red", "maroon": "Maroon", "orange": "Orange", "purple": "Purple",
                   "gold": "Gold", "silver": "Silver"}
    CARD_NETWORKS = ("", "Visa", "Mastercard", "American Express", "Discover", "Store card")

    def guess_network(text):
        words = text.casefold()
        for network, hints in (("Visa", ("visa",)), ("Mastercard", ("mastercard", "master card")),
                               ("American Express", ("american express", "amex")), ("Discover", ("discover",))):
            if any(h in words for h in hints):
                return network
        return ""

    def attach_card_styles(accounts):
        """Give each credit card in ``accounts`` its look: an uploaded picture or a colored card face."""
        cards = [a for a in accounts if a["kind"] == "Credit card"]
        if not cards:
            return accounts
        marks = ",".join("?" * len(cards))
        rows = {r["account"]: r for r in sql(f"""SELECT account, color, network, last4, mime, updated FROM card_style
                                                 WHERE account IN ({marks})""", [a["id"] for a in cards])}
        names = {r["account"]: r["remote_name"] for r in sql(f"""SELECT account, remote_name FROM bank_link
                                                                 WHERE account IN ({marks})""", [a["id"] for a in cards])}
        for a in cards:
            row = rows.get(a["id"])
            digits = re.search(r"(\d{4})\)?\s*$", a["name"]) or re.search(r"(\d{4})\)?\s*$", names.get(a["id"]) or "")
            network = row["network"] if row and row["network"] else guess_network(f"{a['name']} {names.get(a['id']) or ''}")
            a["style"] = dict(color=row["color"] if row else "navy", network=network,
                              last4=(row["last4"] if row and row["last4"] else (digits.group(1) if digits else "")),
                              has_image=bool(row and row["mime"]), version=(row["updated"][:19] if row else ""))
        return accounts

    def owner_labels():
        labels = {0: "Joint", 1: "Spouse 1", 2: "Spouse 2"}
        labels.update({row["slot"]: row["name"] for row in sql("SELECT slot,name FROM app_user WHERE slot IS NOT NULL")})
        return labels

    def requested_scope():
        scope = request.args.get("view", "all")
        if not (g.get("user") and g.user["slot"]):
            return "all"  # only the two household members own accounts
        return scope if scope in {"all", "mine", "spouse"} else "all"

    def scope_clause():
        scope = requested_scope()
        if scope == "all":
            return "", ()
        owner = g.user["slot"] if scope == "mine" else 3 - g.user["slot"]
        return " WHERE owner=?", (owner,)

    def show(template, **kwargs):
        return render_template(template, owners=owner_labels(), today=date.today().isoformat(),
                               scope=requested_scope(), **kwargs)

    def mutation(callback, endpoint, **values):
        try:
            callback()
            db().commit()
        except ValueError as exc:
            db().rollback()
            flash(str(exc), "error")
        return redirect(url_for(endpoint, **values))

    # Fixed words of encouragement for the overview, one a day. They never contain numbers:
    # every figure on the page comes from the ledger.
    AFFIRMATIONS = (
        "Every dollar you keep is a dollar working for the two of you.",
        "Small choices add up. You're building something together.",
        "Progress, not perfection. Looking at your money is already a win.",
        "You're in charge of where your money goes.",
        "A little saved today is a lot of calm later.",
        "Good habits are quiet. Keep going.",
        "Checking in like this is what people who save do.",
        "Your future selves will thank you for today.",
        "One good week makes the next one easier.",
        "Saving isn't about less. It's about room for what matters.",
        "You don't have to do everything at once. Just the next thing.",
        "Every payment and every dollar saved moves you forward.",
    )

    def debt_paid(owner, start, end):
        """Payments made toward cards and loans between two dates: a step forward, counted as one."""
        kinds = sorted(DEBTS)
        query = f"""SELECT COALESCE(SUM(entry.amount),0) AS total FROM entry JOIN account ON entry.account=account.id
                    LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
                    WHERE excluded_entry.entry IS NULL AND account.kind IN ({','.join('?' * len(kinds))})
                    AND entry.category='Transfer' AND entry.amount > 0 AND entry.posted BETWEEN ? AND ?"""
        params = [*kinds, start, end]
        if owner is not None:
            query += " AND account.owner=?"
            params.append(owner)
        return int(sql(query, params).fetchone()["total"])

    def month_cheer(owner, f, today):
        """The good news for the top of the overview, all computed from the ledger."""
        month_start = today.replace(day=1)
        days_left = ((month_start + timedelta(days=32)).replace(day=1) - today).days - 1
        less = f["prev_spent"] - f["spent"]
        good, note = False, None
        if f["prev_spent"] and less > 0 and (f["spent"] or f["income"]):
            headline, good = f"You've spent {money(less)} less than the same days last month.", True
        elif f["prev_spent"] and less < 0:
            headline = None
            note = (f"Spending is {money(-less)} above the same days last month, with {days_left} "
                    f"day{'s' if days_left != 1 else ''} to go. Every day is a fresh start.")
        elif f["prev_spent"] and f["spent"]:
            headline = "You're right on last month's pace."
        else:
            headline = "A fresh month. Here's to a good one."
        wins = []
        kept = f["income"] - f["spent"]
        if f["income"] and kept > 0:
            wins.append(f"You've kept {money(kept)} of this month's income so far.")
        for c, v, before in f.get("drops", [])[:2]:
            wins.append(f"{c} is {money(before - v)} lower than the same days last month.")
        saved = savings_added(savings_accounts(owner), month_start.isoformat(), today.isoformat())
        if saved > 0:
            wins.append(f"{money(saved)} added to savings this month.")
        paid = debt_paid(owner, month_start.isoformat(), today.isoformat())
        if paid > 0:
            wins.append(f"{money(paid)} paid toward cards and loans this month.")
        budgets, _, _ = budget_rows(month_start, (month_start + timedelta(days=32)).replace(day=1) - timedelta(days=1), owner=owner)
        on_track = sum(1 for b in budgets if b["status"] not in ("over", "close"))
        if budgets and on_track * 2 >= len(budgets):
            wins.append(f"{on_track} of {len(budgets)} budgets on track." if on_track < len(budgets)
                        else "Every budget is on track.")
        goals = [g for g in goals_with_progress() if not g["done"]]
        if goals:
            goal = max(goals, key=lambda g: g["percent"])
            if goal["percent"] > 0:
                wins.append(f"{goal['name']} is {goal['percent']}% of the way there.")
        if headline is None:  # spending is up: lead with the best thing that's going right
            if wins:
                headline, good = wins.pop(0), True
            else:
                headline, note = note, None
        return dict(headline=headline, good=good, note=note, wins=wins[:5], saved=saved, paid=paid, kept=kept,
                    days_left=days_left, affirmation=AFFIRMATIONS[today.toordinal() % len(AFFIRMATIONS)])

    @app.get("/")
    def dashboard():
        clause, params = scope_clause()
        owner = params[0] if params else None
        accounts = attach_card_styles([dict(row) for row in sql("SELECT * FROM account" + clause + " ORDER BY name", params)])
        today = date.today().isoformat()
        month = today[:7] + "-01"
        for account in accounts:
            account["balance"] = balance(account, today) if account["opened"] <= today else 0
            account["bank"] = bank_view(account, account["balance"])
            account["last_import"] = sql("""SELECT happened,detail,action FROM audit WHERE account=?
                                            AND action IN ('CSV import','OFX import','Bank sync')
                                            ORDER BY happened DESC LIMIT 1""", (account["id"],)).fetchone()
            account["latest_entry"] = sql("SELECT MAX(posted) AS posted FROM entry WHERE account=?",
                                          (account["id"],)).fetchone()["posted"]
        totals = {}
        for row in activity_rows(month, today, owner=params[0] if params else None):
            if row["category"] != "Transfer":
                totals[row["category"]] = totals.get(row["category"], 0) + row["amount"]
        monthly = [{"category": k, "total": v} for k, v in sorted(totals.items(), key=lambda kv: (kv[1], kv[0]))]
        bills = list(sql("""SELECT bill.*, account.name AS account_name FROM bill JOIN account ON bill.account=account.id
                            WHERE active=1 AND due<=? """ + ("AND owner=? " if params else "") +
                         "ORDER BY due LIMIT 8", ((date.today() + timedelta(days=30)).isoformat(), *params)))
        recent = list(sql("""SELECT entry.*, account.name AS account_name FROM entry
                             JOIN account ON entry.account=account.id
                             LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
                             WHERE excluded_entry.entry IS NULL AND posted<=? """
                          + ("AND owner=? " if params else "") +
                          "ORDER BY posted DESC,entry.id LIMIT 8", (today, *params)))
        spending = [row for row in monthly if row["total"] < 0]
        spend_max = max((-row["total"] for row in spending), default=1)
        income = sum(row["total"] for row in monthly if row["category"] == "Income")
        first, last = month_range()
        budget_list, _, _ = budget_rows(first, last, owner=params[0] if params else None)
        flow_start = first
        for _ in range(5):
            flow_start = (flow_start - timedelta(days=1)).replace(day=1)
        flow_rows, flow_totals, _, _ = monthly_flow(flow_start.isoformat(), today, owner=params[0] if params else None)
        flow_chart = paired_columns([(r["short"], r["income"], r["spending"]) for r in flow_rows], height=180)
        facts = month_facts(owner)
        savings = [a for a in accounts if a["kind"] in SAVINGS_KINDS]
        return show("dashboard.html", accounts=[a for a in accounts if a["kind"] not in DEBTS],
                    debts=[a for a in accounts if a["kind"] in DEBTS], bills=bills, budgets=budget_list, month_start=month,
                    cheer=month_cheer(owner, facts[0], date.today()), facts=facts[0],
                    savings_total=sum(a["balance"] for a in savings), savings_count=len(savings),
                    ai_ready=text_service() is not None, summary=current_summary(owner, facts),
                    flow_rows=flow_rows, flow_totals=flow_totals, flow_chart=flow_chart, this_flow=flow_rows[-1],
                    recent=recent, spending=spending, spend_max=spend_max,
                    month_label=date.today().strftime("%B %Y"),
                    income=income, spent=-sum(row["total"] for row in spending),
                    chart=donut([(row["category"], -row["total"]) for row in spending]))

    @app.post("/accounts")
    def add_account():
        def save():
            form = request.form
            kind, institution, owner = form.get("kind"), form.get("institution"), form.get("owner")
            if kind not in KINDS or institution not in INSTITUTIONS or owner not in ("0", "1", "2"):
                raise ValueError("Choose an account type, institution and owner.")
            account_id = uuid4().hex
            opening = cents(form.get("opening", ""))
            opened = day(form.get("opened", ""))
            if opened > date.today().isoformat():
                raise ValueError("Choose an opening date on or before today.")
            sql("INSERT INTO account VALUES (?, ?, ?, ?, ?, ?, ?)",
                (account_id, label(form.get("name", "")), institution, kind, int(owner), opening, opened))
            audit("Account created", kind, account_id)
            flash("Account added.", "success")

        return mutation(save, "accounts_index")

    @app.get("/accounts")
    def accounts_index():
        clause, params = scope_clause()
        today = date.today().isoformat()
        rows = attach_card_styles([dict(row) for row in sql("SELECT * FROM account" + clause + " ORDER BY name", params)])
        for account in rows:
            account["balance"] = balance(account, today) if account["opened"] <= today else 0
            account["synced"] = sql("SELECT 1 FROM bank_link WHERE account=?", (account["id"],)).fetchone() is not None
            account["bank"] = bank_view(account, account["balance"])
        groups = []
        for title, kinds in KIND_GROUPS:
            members = [a for a in rows if a["kind"] in kinds]
            if members:
                groups.append(dict(title=title, accounts=members, total=sum(a["balance"] for a in members)))
        return show("accounts.html", groups=groups, net=sum(a["balance"] for a in rows), debt_kinds=DEBTS)

    @app.get("/credit-cards")
    def credit_cards():
        """Every credit card: what's owed, the limit, credit left, and what it was used for this month."""
        cards, summary, month = card_rows(*scope_clause())
        return show("credit_cards.html", cards=cards, summary=summary, month=month)

    # ------------------------------------------------------------------ pay off debt
    LONG_LOANS = ("Mortgage", "Auto loan")  # usually paid on schedule, so left out of the plan unless chosen

    def debt_settings():
        row = sql("SELECT * FROM debt_plan WHERE id=1").fetchone()
        settings = dict(row) if row else dict(extra=0, strategy="avalanche", choices="{}", started=None, start_total=None)
        settings["choices"] = json.loads(settings["choices"] or "{}")
        return settings

    def debt_rows(settings=None):
        """Every debt account with what's owed today, its terms and promos, and whether it's in the plan."""
        settings = settings or debt_settings()
        today = date.today().isoformat()
        terms = {r["account"]: dict(r) for r in sql("SELECT * FROM debt_terms")}
        promos = {}
        whole = {r["promo"] for r in sql("SELECT promo FROM debt_promo_whole")}
        for r in sql("SELECT * FROM debt_promo ORDER BY ends"):
            promos.setdefault(r["account"], []).append(dict(r, deferred=bool(r["deferred"]), whole=r["id"] in whole,
                                                            months=payoff.months_until(date.today().replace(day=1), r["ends"])))
        kinds = sorted(DEBTS)
        latest = {}
        for f in sql("""SELECT id, account, ending, filename FROM statement_file WHERE ending IS NOT NULL
                        ORDER BY ending DESC, uploaded DESC"""):
            latest.setdefault(f["account"], dict(f))
        rows = []
        for account in attach_card_styles([dict(r) for r in sql(
                f"SELECT * FROM account WHERE kind IN ({','.join('?' * len(kinds))}) ORDER BY name", kinds)]):
            owed = -balance(account, today) if account["opened"] <= today else 0
            t = terms.get(account["id"], {})
            account.update(owed=owed, apr_bp=t.get("apr_bp"), minimum=t.get("minimum"), due_day=t.get("due_day"),
                           terms_source=t.get("source"), promos=[p for p in promos.get(account["id"], []) if p["ends"] >= today],
                           ended_promos=[p for p in promos.get(account["id"], []) if p["ends"] < today])
            account["statement"] = latest.get(account["id"])
            account["included"] = owed > 0 and bool(settings["choices"].get(account["id"], account["kind"] not in LONG_LOANS))
            for p in account["promos"]:
                if p["whole"]:  # follows the card: new purchases are at 0% too until it ends
                    p["balance"] = max(owed, 0)
                p["per_month"] = -(-min(p["balance"], max(owed, 0)) // max(p["months"], 1))
            rows.append(account)
        return rows

    def plan_debts(rows):
        return [dict(id=r["id"], name=r["name"], kind=r["kind"], balance=r["owed"], apr_bp=r["apr_bp"],
                     minimum=r["minimum"], promos=[dict(id=p["id"], balance=p["balance"], ends=p["ends"],
                                                       deferred=p["deferred"])
                                                  for p in payoff.distinct_promos(r["promos"], r["owed"])])
                for r in rows if r["included"]]

    def spare_money(rows):
        """A starting point for the extra payment: income minus spending over the last 3 full months.
        Loan payments are transfers, not spending, so known loan minimums are taken off."""
        first = (date.today().replace(day=1) - timedelta(days=1)).replace(day=1)
        start = first
        for _ in range(2):
            start = (start - timedelta(days=1)).replace(day=1)
        end = date.today().replace(day=1) - timedelta(days=1)
        months, totals, _, categories = monthly_flow(start.isoformat(), end.isoformat())
        loans = sum(r["minimum"] or 0 for r in rows if r["kind"] != "Credit card" and r["owed"] > 0)
        count = max(totals["months"], 1)
        spare = (totals["income"] - totals["spending"]) // count - loans
        flexible = [(c, v // count) for c, v in categories if c not in ESSENTIAL and v > 0][:3]
        return dict(months=totals["months"], income=totals["income"] // count, spending=totals["spending"] // count,
                    loans=loans, spare=spare, suggestion=max(0, spare // 2 // 2500 * 2500),
                    first=start.strftime("%B"), last=end.strftime("%B %Y"), flexible=flexible)

    def plan_view(rows, settings):
        debts = plan_debts(rows)
        if not debts:
            return None
        results = payoff.compare(debts, settings["extra"])
        best = payoff.best_plan(results)
        chosen = settings["strategy"] if settings["strategy"] in payoff.STRATEGIES else "avalanche"
        more = payoff.simulate(debts, settings["extra"] + 10000, chosen)
        names = {d["id"]: d["name"] for d in debts}
        start = results[chosen]["start"]
        for key, r in results.items():
            r["key"], r["date"] = key, payoff.month_label(start, r["months"] - 1) if r["finished"] else None
            r["first"] = next((o["name"] for o in r["order"] if o["months"]), None)
            for o in r["order"]:
                o["date"] = payoff.month_label(start, o["months"] - 1) if o["months"] else None
        this_month = [dict(name=names[i], account=i, amount=a, minimum=next(d for d in debts if d["id"] == i)["minimum"])
                      for i, a in (results[chosen]["schedule"][0].items() if results[chosen]["schedule"] else []) if a > 0]
        apart = payoff.first_difference(results)
        return dict(results=results, best=best, chosen=chosen, this_month=this_month, same=apart is None,
                    apart=payoff.month_label(start, apart) if apart else None,
                    more=dict(months=more["months"], interest=more["interest"],
                              date=payoff.month_label(start, more["months"] - 1) if more["finished"] else None),
                    minimums=results["minimum"]["budget"])

    def plan_facts(rows, view, settings, spare):
        """Plain sentences with every figure the AI may use."""
        r, chosen = view["results"], view["chosen"]
        title = lambda k: payoff.STRATEGIES[k][0]
        lines = []
        for d in rows:
            if d["included"]:
                rate = f"{d['apr_bp'] / 100:.2f}% APR" if d["apr_bp"] is not None else "interest rate not entered"
                minimum = f"minimum payment {money(d['minimum'])}" if d["minimum"] else "minimum payment not entered"
                lines.append(f"{d['name']} ({d['kind']}): {money(d['owed'])} owed, {rate}, {minimum}.")
                for p in d["promos"]:
                    lines.append(f"{d['name']} has a 0% promo of {money(p['balance'])} ending "
                                 f"{date.fromisoformat(p['ends']):%B %-d, %Y}"
                                 f"{' with deferred interest (if not paid in full by then, interest back to the purchase date is charged)' if p['deferred'] else ''}.")
        lines.append(f"Monthly amount for debts: {money(view['results'][chosen]['budget'])}, which is "
                     f"{money(view['results'][chosen]['budget'] - settings['extra'])} in minimums plus {money(settings['extra'])} extra.")
        for key in payoff.STRATEGIES:
            x = r[key]
            if x["finished"]:
                lines.append(f"{title(key)} plan: debt-free in {x['date']} ({x['months']} months), {money(x['interest'])} in interest, "
                             f"first debt paid off: {x['first']}.")
            else:
                lines.append(f"{title(key)} plan: not paid off within 50 years at this amount.")
            for p in x["promos"]:
                if p["left"]:
                    lines.append(f"{title(key)} plan leaves {money(p['left'])} of the {p['debt']} promo unpaid when it ends.")
        if r["minimum"]["finished"]:
            lines.append(f"Paying only the minimums: debt-free in {r['minimum']['date']} ({r['minimum']['months']} months), "
                         f"{money(r['minimum']['interest'])} in interest.")
        if view["best"]:
            deferred = any(p["deferred"] for d in rows if d["included"] for p in d["promos"])
            lines.append(f"Lowest-cost plan{' that clears every deferred-interest promo' if deferred else ''}: {title(view['best'])}.")
        lines.append(f"The household chose the {title(chosen)} plan.")
        # The differences the AI is likely to mention, worked out here so it never has to subtract.
        base = r[chosen]
        if base["finished"]:
            others = [(f"The {title(k)} plan", r[k]) for k in payoff.STRATEGIES if k != chosen]
            others.append(("Paying only the minimums", r["minimum"]))
            for label, x in others:
                if not x["finished"]:
                    continue
                cost = x["interest"] - base["interest"]
                months = x["months"] - base["months"]
                span = lambda n: f"{n} month{'s' if n != 1 else ''}"
                interest = (f"costs {money(cost)} more in interest than" if cost > 0 else
                            f"costs {money(-cost)} less in interest than" if cost < 0 else "costs the same interest as")
                timing = (f"finishes {span(months)} later" if months > 0 else
                          f"finishes {span(-months)} sooner" if months < 0 else "finishes the same month")
                lines.append(f"{label} {interest} the {title(chosen)} plan and {timing}.")
        more, base = view["more"], r[chosen]
        if more["date"] and base["finished"]:
            lines.append(f"Paying $100.00 more a month on the {title(chosen)} plan: debt-free in {more['date']} "
                         f"({base['months'] - more['months']} months sooner), saving {money(base['interest'] - more['interest'])} in interest.")
        for category, amount in spare["flexible"]:
            lines.append(f"{category} spending averaged {money(amount)} a month from {spare['first']} to {spare['last']}.")
        estimated = r[chosen]["estimated"]
        if estimated:
            lines.append("Minimum payments were estimated (not entered) for: " + ", ".join(estimated) + ".")
        return list(dict.fromkeys(lines))  # the same sentence twice adds nothing

    @app.get("/debt")
    def debt_plan():
        settings = debt_settings()
        rows = debt_rows(settings)
        view = plan_view(rows, settings)
        spare = spare_money(rows)
        explanation = None
        if view:
            lines = plan_facts(rows, view, settings, spare)
            cached = sql("SELECT * FROM debt_explanation WHERE id=1").fetchone()
            if cached:
                explanation = dict(cached, fresh=cached["digest"] == facts_digest(lines))
        included = [r for r in rows if r["included"]]
        progress = None
        if settings["started"] and settings["start_total"]:
            now = sum(r["owed"] for r in included)
            progress = dict(started=settings["started"], start_total=settings["start_total"], now=now,
                            down=settings["start_total"] - now,
                            pct=max(0, min(100, round((settings["start_total"] - now) * 100 / settings["start_total"]))))
        found = []
        if request.args.get("read"):  # read each debt's newest stored statement again, for review
            for r in rows:
                if r["owed"] > 0 and r["statement"]:
                    row = sql("SELECT content FROM statement_file WHERE id=?", (r["statement"]["id"],)).fetchone()
                    try:
                        terms = statement_pdf.read_terms(bytes(row["content"]))
                    except ValueError:
                        continue
                    terms["promos"] = [dict({"deferred": terms["deferred"]}, **p) for p in terms["promos"]]
                    found.append(dict(account=r, file=r["statement"], terms=terms))
        return show("debt.html", rows=rows, settings=settings, view=view, spare=spare, explanation=explanation, found=found,
                    reading=bool(request.args.get("read")),
                    strategies=payoff.STRATEGIES, total=sum(r["owed"] for r in included), progress=progress,
                    can_explain=text_service() is not None, long_loans=LONG_LOANS)

    @app.post("/debt/plan")
    def debt_plan_save():
        def save():
            form = request.form
            settings = debt_settings()
            extra = optional_cents(form.get("extra"), "extra payment") or 0
            strategy = form.get("strategy", "avalanche")
            if strategy not in payoff.STRATEGIES:
                raise ValueError("Choose a plan.")
            rows = debt_rows(settings)
            choices = {r["id"]: bool(form.get(f"include_{r['id']}")) for r in rows if r["owed"] > 0}
            started, start_total = settings["started"], settings["start_total"]
            if form.get("restart") or not started:
                settings["choices"] = choices
                started = date.today().isoformat()
                start_total = sum(r["owed"] for r in debt_rows(settings) if r["included"])
            sql("DELETE FROM debt_plan WHERE id=1")
            sql("INSERT INTO debt_plan VALUES (1, ?, ?, ?, ?, ?, ?)",
                (extra, strategy, json.dumps(choices), started, start_total, datetime.now(timezone.utc).isoformat()))
            audit("Debt plan updated", f"{payoff.STRATEGIES[strategy][0]}, {money(extra)} extra a month")
            flash("Plan saved.", "success")

        return mutation(save, "debt_plan")

    @app.post("/debt/choose")
    def debt_plan_choose():
        """Switch plans from its card. The extra payment, debts and progress stay as they are."""
        def save():
            settings, strategy = debt_settings(), request.form.get("strategy")
            if strategy not in payoff.STRATEGIES:
                raise ValueError("Choose a plan.")
            rows = debt_rows(settings)
            started, start_total = settings["started"], settings["start_total"]
            if not started:
                started, start_total = date.today().isoformat(), sum(r["owed"] for r in rows if r["included"])
            sql("DELETE FROM debt_plan WHERE id=1")
            sql("INSERT INTO debt_plan VALUES (1, ?, ?, ?, ?, ?, ?)",
                (settings["extra"], strategy, json.dumps(settings["choices"]), started, start_total, datetime.now(timezone.utc).isoformat()))
            name = payoff.STRATEGIES[strategy][0]
            audit("Debt plan updated", f"{name}, {money(settings['extra'])} extra a month")
            view = plan_view(rows, dict(settings, strategy=strategy))
            finish = view["results"][strategy]["date"] if view else None
            flash(f"{name} is now your plan." + (f" Debt-free by {finish}." if finish else ""), "success")

        return mutation(save, "debt_plan", _anchor="compare")

    @app.post("/debt/statement-terms")
    def debt_statement_terms():
        """Save the figures read from stored statements, for each card ticked on the review."""
        def save():
            saved = 0
            for account_id in request.form.getlist("account"):
                if not request.form.get(f"use_{account_id}"):
                    continue
                account = get_debt_account(account_id)
                file_id = request.form.get(f"file_{account_id}", "")
                if not sql("SELECT 1 FROM statement_file WHERE id=? AND account=?", (file_id, account_id)).fetchone():
                    abort(404)
                save_statement_terms(account, request.form, file_id, prefix=f"{account_id}_")
                saved += 1
            flash(f"Saved the figures for {saved} debt{'s' if saved != 1 else ''}." if saved else "Nothing was ticked to save.",
                  "success" if saved else "error")

        return mutation(save, "debt_plan")

    def get_debt_account(account_id):
        account = get_account(account_id)
        if account["kind"] not in DEBTS:
            abort(404)
        return account

    @app.post("/debt/<account_id>/terms")
    def debt_terms_save(account_id):
        account = get_debt_account(account_id)

        def save():
            form = request.form
            due = form.get("due_day", "").strip()
            if due and not due.isdigit():
                raise ValueError("The due day is a day of the month, 1 to 31.")
            set_debt_terms(account_id, percent_bp(form.get("apr")), optional_cents(form.get("minimum"), "minimum payment"),
                           int(due) if due else None, "manual")
            audit("Debt terms updated", "Interest rate and minimum payment", account_id)
            flash(f"Saved the terms for {account['name']}.", "success")

        return mutation(save, "debt_plan", _anchor=f"debt-{account_id}")

    @app.post("/debt/<account_id>/promo")
    def debt_promo_add(account_id):
        account = get_debt_account(account_id)

        def save():
            form = request.form
            whole = bool(form.get("whole"))
            if whole:  # the stored amount is only a record; the plan uses what's owed at the time
                amount = max(0, -balance(account, date.today().isoformat()))
            else:
                amount = optional_cents(form.get("balance"), "promo balance")
                if not amount:
                    raise ValueError("Enter the promo balance, or tick “Covers everything on the card”.")
            ends = day(form.get("ends", ""))
            if ends < date.today().isoformat():
                raise ValueError("That promo has already ended.")
            promo_id = uuid4().hex
            sql("INSERT INTO debt_promo VALUES (?, ?, ?, ?, ?, ?, 'manual', ?)",
                (promo_id, account_id, amount, ends, 1 if form.get("deferred") and not whole else 0,
                 label(form["note"], 120) if form.get("note", "").strip() else "", datetime.now(timezone.utc).isoformat()))
            if whole:
                sql("INSERT INTO debt_promo_whole VALUES (?)", (promo_id,))
            audit("Promo added", ("Whole balance" if whole else money(amount)) + f" until {ends}", account_id)
            flash("Promo added.", "success")

        return mutation(save, "debt_plan", _anchor=f"debt-{account['id']}")

    @app.post("/debt/promo/<promo_id>/remove")
    def debt_promo_remove(promo_id):
        row = sql("SELECT * FROM debt_promo WHERE id=?", (promo_id,)).fetchone() or abort(404)

        def save():
            sql("DELETE FROM debt_promo_whole WHERE promo=?", (promo_id,))
            sql("DELETE FROM debt_promo WHERE id=?", (promo_id,))
            audit("Promo removed", f"{money(row['balance'])} until {row['ends']}", row["account"])
            flash("Promo removed.", "success")

        return mutation(save, "debt_plan", _anchor=f"debt-{row['account']}")

    @app.post("/debt/explain")
    def debt_explain():
        rate_limit(f"debt-explain:{g.user['id']}", 6)
        service = text_service()
        settings = debt_settings()
        rows = debt_rows(settings)
        view = plan_view(rows, settings)
        if not service or not view:
            flash("Add a debt and set up an AI service first.", "error")
            return redirect(url_for("debt_plan"))
        lines = plan_facts(rows, view, settings, spare_money(rows))
        try:
            text = ai_helpers.explain_debt_plan(service, lines)
        except Exception as exc:
            app.logger.warning("Debt explanation failed: %s", exc)
            flash(str(exc) if "numbers" in str(exc) else f"{service['name']} couldn't explain the plan just now.", "error")
            return redirect(url_for("debt_plan", _anchor="explain"))
        sql("DELETE FROM debt_explanation WHERE id=1")
        sql("INSERT INTO debt_explanation VALUES (1, ?, ?, ?, ?)",
            (facts_digest(lines), text, service["name"], datetime.now().astimezone().isoformat()))
        audit("Debt plan explained", service["name"])
        db().commit()
        return redirect(url_for("debt_plan", _anchor="explain"))

    def card_rows(clause="", params=()):
        today = date.today().isoformat()
        month = today[:7] + "-01"
        where = (clause + " AND" if clause else " WHERE") + " kind='Credit card'"
        cards = attach_card_styles([dict(row) for row in sql("SELECT * FROM account" + where + " ORDER BY name", params)])
        for card in cards:
            card["balance"] = balance(card, today) if card["opened"] <= today else 0
            card["owed"] = max(0, -card["balance"])
            bank = card["bank"] = bank_view(card, card["balance"])
            card["credit"] = bank["credit"] if bank else None
            card["pending_total"] = bank["pending_total"] if bank else 0
            card["pending_count"] = bank["pending_count"] if bank else 0
            # The limit is what was entered, or worked out from the bank's figures (credit left + owed + pending).
            card["limit"] = None
            if bank and bank["credit_source"] == "limit":
                card["limit"] = bank["limit"]
            elif bank and bank["credit_source"] == "bank":
                card["limit"] = bank["credit"] - card["balance"] - card["pending_total"]
            card["used_pct"] = round(card["owed"] * 100 / card["limit"]) if card["limit"] else None
            rows = [r for r in activity_rows(month, today, account=card["id"]) if is_spending(r) and r["amount"] < 0]
            card["charged"] = -sum(r["amount"] for r in rows)
            card["purchases"] = len(rows)
            totals = {}
            for r in rows:
                totals[r["category"]] = totals.get(r["category"], 0) - r["amount"]
            card["top"] = sorted(totals.items(), key=lambda kv: -kv[1])[:3]
            card["paid"] = sum(r["amount"] for r in activity_rows(month, today, account=card["id"])
                               if r["amount"] > 0 and not is_spending(r))
        known = [c for c in cards if c["limit"]]
        total_limit = sum(c["limit"] for c in known)
        summary = dict(owed=sum(c["owed"] for c in cards), limit=total_limit,
                       available=sum(c["credit"] for c in known),
                       used_pct=round(sum(c["owed"] for c in known) * 100 / total_limit) if total_limit else None,
                       charged=sum(c["charged"] for c in cards), paid=sum(c["paid"] for c in cards),
                       unknown=[c for c in cards if not c["limit"]])
        return cards, summary, month

    # ------------------------------------------------------------------ assets
    LOAN_KINDS = ("Mortgage", "Auto loan", "Financing", "Other debt")

    def search_config():
        return sql("SELECT * FROM search_settings WHERE id=1").fetchone()

    def search_auth():
        row = sql("SELECT * FROM search_credential WHERE id=1").fetchone()
        return (row["username"], cipher.decrypt(row["secret"].encode()).decode()) if row else None

    def set_value(account, new_value, memo):
        """Move an asset's balance to ``new_value`` without counting as income or spending."""
        today = date.today().isoformat()
        delta = new_value - balance(account, today)
        if not delta:
            return 0
        if account["opened"] >= today:  # added today: correct the starting value instead
            sql("UPDATE account SET opening=opening+? WHERE id=?", (delta, account["id"]))
        else:
            sql("INSERT INTO entry VALUES (?, ?, ?, ?, ?, ?)",
                (uuid4().hex, account["id"], today, label(memo, 500), delta, "Transfer"))
        audit("Asset value updated", f"{money(new_value)} · {memo}", account["id"])
        return delta

    def get_asset(account_id):
        account = get_account(account_id)
        if account["kind"] not in ASSET_KINDS:
            abort(404)
        return account

    @app.get("/assets")
    def assets():
        clause, params = scope_clause()
        marks = ",".join("?" * len(ASSET_KINDS))
        where = (clause + " AND" if clause else " WHERE") + f" kind IN ({marks})"
        today = date.today().isoformat()
        rows = [dict(r) for r in sql("SELECT * FROM account" + where + " ORDER BY kind, name", (*params, *ASSET_KINDS))]
        loans = [dict(r) for r in sql(f"SELECT * FROM account WHERE kind IN ({','.join('?' * len(LOAN_KINDS))}) ORDER BY name",
                                      LOAN_KINDS)]
        for loan in loans:
            loan["balance"] = balance(loan, today) if loan["opened"] <= today else 0
        loan_by_id = {loan["id"]: loan for loan in loans}
        for asset in rows:
            asset["value"] = balance(asset, today) if asset["opened"] <= today else 0
            detail = sql("SELECT * FROM asset_detail WHERE account=?", (asset["id"],)).fetchone()
            asset["detail"] = dict(detail) if detail else dict(description="", loan=None, purchase_price=None, purchase_date=None)
            asset["documents"] = sql("SELECT COUNT(*) AS n FROM asset_document WHERE account=?", (asset["id"],)).fetchone()["n"]
            asset["purchase"] = home["purchase"](asset["id"])
            asset["zillow"] = websearch.zillow_link(asset["detail"]["description"]) if asset["kind"] == "Property" else None
            asset["loan"] = loan_by_id.get(asset["detail"]["loan"])
            asset["equity"] = asset["value"] + asset["loan"]["balance"] if asset["loan"] else None
            last = sql("SELECT MAX(posted) AS posted FROM entry WHERE account=? AND memo LIKE ?",
                       (asset["id"], "Value update%")).fetchone()["posted"]
            asset["valued"] = last or asset["opened"]
            review = sql("SELECT * FROM asset_estimate WHERE account=? AND status='review' ORDER BY requested DESC LIMIT 1",
                         (asset["id"],)).fetchone()
            asset["estimate"] = dict(review, sources=json.loads(review["sources"])) if review else None
        total = sum(a["value"] for a in rows)
        owed = sum(a["loan"]["balance"] for a in rows if a["loan"])
        return show("assets.html", assets=rows, loans=loans, total=total, equity=total + owed,
                    can_lookup=bool(search_config() and text_service()), search_ready=bool(search_config()),
                    ai_ready=bool(text_service()), asset_kinds=ASSET_KINDS)

    def asset_detail_fields(form):
        description = " ".join((form.get("description") or "").split())[:300]
        loan = form.get("loan") or None
        if loan and get_account(loan)["kind"] not in LOAN_KINDS:
            raise ValueError("Choose a mortgage or loan account.")
        price = cents(form["purchase_price"]) if form.get("purchase_price", "").strip() else None
        bought = day(form["purchase_date"]) if form.get("purchase_date", "").strip() else None
        return description, loan, price, bought

    @app.post("/assets")
    def add_asset():
        def save():
            form = request.form
            kind = form.get("kind")
            if kind not in ASSET_KINDS:
                raise ValueError("Choose what kind of asset this is.")
            value = cents(form.get("value", ""))
            if value < 0:
                raise ValueError("Enter what it's worth today as a positive amount.")
            description, loan, price, bought = asset_detail_fields(form)
            account_id = uuid4().hex
            sql("INSERT INTO account VALUES (?, ?, ?, ?, ?, ?, ?)",
                (account_id, label(form.get("name", ""), 120), "Other", kind, owner_value(form.get("owner", "0")),
                 value, date.today().isoformat()))
            sql("INSERT INTO asset_detail VALUES (?, ?, ?, ?, ?, ?)",
                (account_id, description, loan, price, bought, datetime.now(timezone.utc).isoformat()))
            audit("Asset added", f"{kind} · {money(value)}", account_id)
            flash("Asset added. It now counts toward net worth.", "success")

        return mutation(save, "assets")

    @app.post("/assets/<account_id>/details")
    def asset_details(account_id):
        get_asset(account_id)

        def save():
            description, loan, price, bought = asset_detail_fields(request.form)
            sql("""INSERT INTO asset_detail VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (account) DO UPDATE SET
                   description=excluded.description, loan=excluded.loan, purchase_price=excluded.purchase_price,
                   purchase_date=excluded.purchase_date, updated=excluded.updated""",
                (account_id, description, loan, price, bought, datetime.now(timezone.utc).isoformat()))
            audit("Asset details saved", description[:80], account_id)
            flash("Details saved.", "success")

        return mutation(save, "assets", _anchor=f"asset-{account_id}")

    @app.post("/assets/<account_id>/value")
    def asset_value(account_id):
        account = get_asset(account_id)

        def save():
            value = cents(request.form.get("value", ""))
            if value < 0:
                raise ValueError("Enter the value as a positive amount.")
            note = (request.form.get("note") or "").strip()
            set_value(account, value, "Value update" + (f": {note}" if note else " (entered by hand)"))
            flash(f"{account['name']} is now worth {money(value)}.", "success")

        return mutation(save, "assets", _anchor=f"asset-{account_id}")

    QUERIES = {"Property": ("{} home value estimate", "{} zestimate redfin estimate"),
               "Vehicle": ("{} value kelley blue book", "{} used price private party value"),
               "Other asset": ("{} value", "{} price sold")}

    @app.post("/assets/<account_id>/lookup")
    def asset_lookup(account_id):
        account = get_asset(account_id)

        def save():
            rate_limit(f"asset-lookup:{g.user['id']}", 10)
            detail = sql("SELECT * FROM asset_detail WHERE account=?", (account_id,)).fetchone()
            description = detail["description"] if detail else ""
            if len(description) < 8:
                raise ValueError("Add the details first: the full address for a home, or the year, make, model, "
                                 "trim and mileage for a vehicle.")
            config, service = search_config(), text_service()
            if not config or not service:
                raise ValueError("Looking up values needs web search and an AI service under Admin → AI services.")
            try:
                sources = websearch.gather(config["url"], [q.format(description) for q in QUERIES[account["kind"]]], auth=search_auth(),
                                           must_mention=websearch.address_words(description)
                                           if account["kind"] == "Property" else ())
                purchase = (f"{money(detail['purchase_price'])}" + (f" on {detail['purchase_date']}" if detail["purchase_date"] else "")
                            if detail and detail["purchase_price"] else None)
                found = ai_helpers.estimate_asset(service, account["kind"], description, sources, purchase)
            except (websearch.SearchError, RuntimeError, ValueError) as exc:
                raise ValueError(f"Couldn't get a value: {exc}") from exc
            except Exception as exc:  # the AI service being down or slow must not break the page
                app.logger.warning("Asset lookup failed: %s", exc)
                raise ValueError("Couldn't get a value: the AI service didn't answer. Try again later.") from exc
            sql("UPDATE asset_estimate SET status='dismissed' WHERE account=? AND status='review'", (account_id,))
            sql("INSERT INTO asset_estimate VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'review')",
                (uuid4().hex, account_id, datetime.now(timezone.utc).isoformat(), g.user["username"], found["value"],
                 found["low"], found["high"], found["summary"], json.dumps(found["sources"])))
            audit("Asset value looked up", f"{money(found['value'])} from {len(found['sources'])} source(s)", account_id)
            flash("Found an estimate. Check the sources below before accepting it.", "success")

        return mutation(save, "assets", _anchor=f"asset-{account_id}")

    @app.post("/estimates/<estimate_id>/<action>")
    def asset_estimate_action(estimate_id, action):
        row = sql("SELECT * FROM asset_estimate WHERE id=? AND status='review'", (estimate_id,)).fetchone() or abort(404)
        account = get_asset(row["account"])

        def save():
            if action == "accept":
                hosts = sorted({urllib.parse.urlsplit(s["url"]).hostname or "" for s in json.loads(row["sources"])})
                set_value(account, row["value"], "Value update: estimate from " + ", ".join(h.removeprefix("www.") for h in hosts))
                sql("UPDATE asset_estimate SET status='accepted' WHERE id=?", (estimate_id,))
                flash(f"{account['name']} is now worth {money(row['value'])}.", "success")
            elif action == "dismiss":
                sql("UPDATE asset_estimate SET status='dismissed' WHERE id=?", (estimate_id,))
                audit("Asset estimate dismissed", money(row["value"]), account["id"])
            else:
                abort(404)

        return mutation(save, "assets", _anchor=f"asset-{account['id']}")

    @app.get("/accounts/<account_id>")
    def account_page(account_id):
        account = attach_card_styles([dict(get_account(account_id))])[0]
        page = max(1, min(100000, request.args.get("page", 1, type=int)))
        search = request.args.get("q", "").strip()[:60]
        query = "SELECT entry.*, excluded_entry.entry AS excluded FROM entry LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry WHERE account=? ORDER BY posted DESC,id"
        matches = None
        if search:  # searches the account's whole history, then pages through what matched
            names = merchant_names()
            found = [e for e in attach_labels([dict(e) for e in sql(query, (account_id,))]) if matches_search(e, search, names)]
            matches = len(found)
            entries = found[(page - 1) * 50:page * 50 + 1]
        else:
            entries = attach_labels([dict(e) for e in sql(query + " LIMIT 51 OFFSET ?", (account_id, (page - 1) * 50))])
        statements = [dict(row) for row in sql("SELECT * FROM statement WHERE account=? ORDER BY ending DESC LIMIT 24",
                                               (account_id,))]
        for row in statements:
            row["expected"] = balance(account, row["ending"])
        logs = list(sql("SELECT * FROM audit WHERE account=? ORDER BY happened DESC LIMIT 20", (account_id,)))
        current = balance(account, date.today().isoformat())
        files = list(sql("""SELECT id, uploaded, filename, ending, closing, credit_limit, status FROM statement_file
                            WHERE account=? ORDER BY uploaded DESC""", (account_id,)))
        review = next((f for f in files if f["status"] == "review"), None)
        review_terms = None
        if review:
            review_terms = sql("SELECT * FROM statement_terms WHERE file=?", (review["id"],)).fetchone()
            review_terms = dict(review_terms, promos=json.loads(review_terms["promos"])) if review_terms else None
        pdfs = {f["ending"]: f["id"] for f in files if f["status"] == "recorded"}
        compared = {row["ending"] for row in sql("SELECT ending FROM statement WHERE account=?", (account_id,))}
        kept = [dict(f, compared=f["ending"] in compared) for f in files if f["status"] == "recorded"]
        pending = list(sql("SELECT * FROM pending_entry WHERE account=? ORDER BY COALESCE(seen, '') DESC, memo", (account_id,)))
        ids = [e["id"] for e in entries[:50]]
        links = {}
        if ids:
            marks = ",".join("?" * len(ids))
            for row in sql(f"""SELECT entry_link.*, loan.name AS loan_name, src.account AS from_id, origin.name AS from_name
                               FROM entry_link JOIN account loan ON loan.id=entry_link.account
                               LEFT JOIN entry src ON src.id=entry_link.source LEFT JOIN account origin ON origin.id=src.account
                               WHERE entry_link.source IN ({marks}) OR entry_link.payment IN ({marks})
                                  OR entry_link.interest IN ({marks})""", (*ids, *ids, *ids)):
                for key in ("source", "payment", "interest"):
                    if row[key] in ids:
                        links[row[key]] = dict(row, role=key)
        # Payments can only be applied after a loan's opening balance, so older transfers get no link.
        can_apply = min((l["opened"] for l in hand_loans(exclude=account_id)), default=None)
        project_list = project_choices()
        in_project = {}
        if ids and project_list:
            for row in sql(f"SELECT entry, project FROM project_item WHERE entry IN ({','.join('?' * len(ids))})", ids):
                in_project[row["entry"]] = row["project"]
        return show("account.html", project_list=project_list, in_project=in_project, links=links, can_apply=can_apply, search=search, matches=matches, account=account, entries=entries[:50], statements=statements,
                    logs=logs, page=page, more=len(entries) > 50, categories=CATEGORIES,
                    current=current, bank=bank_view(account, current), pending=pending,
                    in_use=account_in_use(account_id), kinds=KINDS, card_colors=CARD_COLORS, card_networks=CARD_NETWORKS, review=review, review_terms=review_terms, pdfs=pdfs, debts=DEBTS, kept=kept)

    @app.post("/accounts/<account_id>/card")
    def card_look(account_id):
        account = get_account(account_id)

        def save():
            if account["kind"] != "Credit card":
                raise ValueError("Card pictures are for credit card accounts.")
            row = sql("SELECT * FROM card_style WHERE account=?", (account_id,)).fetchone()
            now = datetime.now(timezone.utc).isoformat()
            if not row:
                sql("INSERT INTO card_style (account, updated) VALUES (?, ?)", (account_id, now))
            action = request.form.get("action")
            if action == "picture":
                upload = request.files.get("file")
                if not upload or not upload.filename:
                    raise ValueError("Choose a picture of the card.")
                content, mime = receipt_ocr.card_image(upload.stream.read(receipt_ocr.MAX_CARD_IMAGE + 1))
                sql("UPDATE card_style SET content=?, mime=?, updated=? WHERE account=?", (content, mime, now, account_id))
                audit("Card picture added", account["name"], account_id)
                flash("Card picture saved.", "success")
            elif action == "remove-picture":
                sql("UPDATE card_style SET content=NULL, mime=NULL, updated=? WHERE account=?", (now, account_id))
                audit("Card picture removed", account["name"], account_id)
                flash("Card picture removed. The card face is shown instead.", "success")
            else:
                color = request.form.get("color", "navy")
                network = request.form.get("network", "")
                last4 = request.form.get("last4", "").strip()
                if color not in CARD_COLORS or network not in CARD_NETWORKS:
                    raise ValueError("Choose a color and network from the lists.")
                if last4 and not re.fullmatch(r"\d{4}", last4):
                    raise ValueError("Enter only the last 4 digits of the card number.")
                sql("UPDATE card_style SET color=?, network=?, last4=?, updated=? WHERE account=?",
                    (color, network, last4, now, account_id))
                audit("Card face updated", account["name"], account_id)
                flash("Card look saved.", "success")

        return mutation(save, "account_page", account_id=account_id)

    @app.get("/accounts/<account_id>/card.img")
    def card_picture(account_id):
        row = sql("SELECT content, mime FROM card_style WHERE account=? AND content IS NOT NULL", (account_id,)).fetchone()
        if not row:
            abort(404)
        return send_file(io.BytesIO(bytes(row["content"])), mimetype=row["mime"])

    def ledger_fields(account, posted, amount):
        if not account["opened"] < posted <= date.today().isoformat() or not amount:
            raise ValueError("Transactions need a nonzero amount and a date after the opening balance through today.")

    @app.post("/accounts/<account_id>/edit")
    def edit_account(account_id):
        account = get_account(account_id)

        def save():
            owner = request.form.get("owner")
            if owner not in ("0", "1", "2"):
                raise ValueError("Choose an owner.")
            kind = request.form.get("kind", account["kind"])
            if kind not in KINDS:
                raise ValueError("Choose an account type.")
            sql("UPDATE account SET name=?,owner=?,kind=? WHERE id=?",
                (label(request.form.get("name", "")), int(owner), kind, account_id))
            if kind == "Credit card" and "credit_limit" in request.form:
                raw = request.form["credit_limit"].strip()
                sql("DELETE FROM credit_limit WHERE account=?", (account_id,))
                if raw:
                    limit = cents(raw)
                    if limit < 0:
                        raise ValueError("Enter the credit limit as a positive amount.")
                    sql("INSERT INTO credit_limit VALUES (?, ?)", (account_id, limit))
            audit("Account updated", "Name, type or ownership updated", account_id)
            flash("Account details saved.", "success")

        return mutation(save, "account_page", account_id=account_id)

    def account_in_use(account_id):
        """Why an account can't be deleted, or None if nothing refers to it."""
        # Statements alone don't count: each sync records the bank's balance as one automatically.
        checks = (("entry", "it has transactions"), ("bill", "it has bills"),
                  ("savings_goal", "a savings goal uses it"), ("bank_link", "it is linked to a bank"),
                  ("statement_file", "it has uploaded statements"), ("asset_document", "documents are saved with it"))
        for table, reason in checks:
            if sql(f"SELECT 1 FROM {table} WHERE account=? LIMIT 1", (account_id,)).fetchone():
                return reason
        return None

    @app.post("/accounts/<account_id>/remove")
    def remove_account(account_id):
        account = get_account(account_id)

        reason = account_in_use(account_id)
        if reason:
            flash(f"This account can't be deleted because {reason}.", "error")
            return redirect(url_for("account_page", account_id=account_id))
        sql("DELETE FROM pending_entry WHERE account=?", (account_id,))
        sql("DELETE FROM bank_available WHERE account=?", (account_id,))
        sql("DELETE FROM statement WHERE account=?", (account_id,))
        sql("DELETE FROM credit_limit WHERE account=?", (account_id,))
        sql("DELETE FROM debt_terms WHERE account=?", (account_id,))
        sql("DELETE FROM debt_promo_whole WHERE promo IN (SELECT id FROM debt_promo WHERE account=?)", (account_id,))
        sql("DELETE FROM debt_promo WHERE account=?", (account_id,))
        sql("DELETE FROM card_style WHERE account=?", (account_id,))
        sql("DELETE FROM asset_estimate WHERE account=?", (account_id,))
        sql("DELETE FROM asset_detail WHERE account=?", (account_id,))
        sql("DELETE FROM asset_purchase WHERE account=?", (account_id,))
        sql("DELETE FROM asset_payment WHERE account=?", (account_id,))
        sql("DELETE FROM balance_floor WHERE account=?", (account_id,))
        sql("UPDATE asset_detail SET loan=NULL WHERE loan=?", (account_id,))
        sql("UPDATE project SET asset=NULL WHERE asset=?", (account_id,))
        sql("UPDATE audit SET account=NULL WHERE account=?", (account_id,))  # keep the history, drop the link
        sql("DELETE FROM pay_ahead WHERE account=?", (account_id,))
        sql("DELETE FROM retirement_account WHERE account=?", (account_id,))
        sql("DELETE FROM account WHERE id=?", (account_id,))
        audit("Account deleted", f"{account['name']} ({account['kind']}, empty)")
        db().commit()
        flash(f"Deleted {account['name']}.", "success")
        return redirect(url_for("accounts_index"))

    @app.post("/accounts/<account_id>/entry")
    def add_entry(account_id):
        account = get_account(account_id)

        def save():
            posted = day(request.form.get("posted", ""))
            amount = cents(request.form.get("amount", ""))
            category = request.form.get("category")
            if category not in CATEGORIES:
                raise ValueError("Choose a category.")
            ledger_fields(account, posted, amount)
            sql("INSERT INTO entry VALUES (?, ?, ?, ?, ?, ?)",
                (uuid4().hex, account_id, posted, label(request.form.get("memo", ""), 500), amount, category))
            audit("Manual transaction", posted, account_id)
            settle_bills()
            flash("Transaction added.", "success")

        return mutation(save, "account_page", account_id=account_id)

    def safe_back(value):
        """A same-site path to return to, or None."""
        return value if value and value.startswith("/") and not value.startswith("//") and "\\" not in value else None

    def entry_mutation(save, account_id, entry_id):
        if request.form.get("from") == "entry":
            return mutation(save, "entry_page", account_id=account_id, entry_id=entry_id,
                            back=safe_back(request.form.get("back")))
        return mutation(save, "account_page", account_id=account_id, page=request.args.get("page", 1, type=int))

    @app.get("/accounts/<account_id>/entry/<entry_id>")
    def entry_page(account_id, entry_id):
        account = get_account(account_id)
        entry = sql("SELECT * FROM entry WHERE id=? AND account=?", (entry_id, account_id)).fetchone() or abort(404)
        entry = dict(entry)
        entry["excluded"] = bool(sql("SELECT 1 FROM excluded_entry WHERE entry=?", (entry_id,)).fetchone())
        entry["receipt"] = sql("SELECT id, merchant FROM receipt WHERE entry=?", (entry_id,)).fetchone()
        fund = fund_map().get(entry_id)
        work = claimed()[0].get(entry_id)
        fsa = benefit_claims()[0].get(entry_id)
        tagged = sql("SELECT project FROM project_item WHERE entry=?", (entry_id,)).fetchone()
        entry["parts"] = split_map().get(entry_id) or []
        entry_tags = {r["tag"] for r in sql("SELECT tag FROM entry_tag WHERE entry=?", (entry_id,))}
        note_row = sql("SELECT * FROM entry_note WHERE entry=?", (entry_id,)).fetchone()
        key = merchant_key(entry["memo"])
        names = merchant_names()
        name = names.get(entry["memo"]) or key or entry["memo"]
        # Every other visit to the same place, from any account.
        history = [dict(r) for r in sql(
            """SELECT entry.id, entry.posted, entry.memo, entry.amount, entry.category, entry.account,
                      account.name AS account_name FROM entry JOIN account ON entry.account=account.id
               LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
               WHERE excluded_entry.entry IS NULL ORDER BY entry.posted DESC, entry.id""")
            if merchant_key(r["memo"]) == key]
        today = date.today()
        year_ago = (today - timedelta(days=365)).isoformat()
        month = today.isoformat()[:7]
        spent = [r for r in history if r["amount"] < 0]
        recent = [r for r in spent if r["posted"] > year_ago]
        first = min((r["posted"] for r in history), default=entry["posted"])
        since = date.fromisoformat(max(first, year_ago))
        span = max(1, min(12, (today.year - since.year) * 12 + today.month - since.month + 1))
        stats = dict(
            visits=len(history), first=first,
            total_year=-sum(r["amount"] for r in recent), visits_year=len(recent),
            average=(-sum(r["amount"] for r in spent) // len(spent)) if spent else 0,
            this_month=-sum(r["amount"] for r in spent if r["posted"][:7] == month),
            monthly=-sum(r["amount"] for r in recent) // span, months=span,
            same_category=sum(1 for r in history if r["category"] == entry["category"]))
        others = [r for r in history if r["id"] != entry_id][:12]
        original = sql("SELECT memo FROM entry_original WHERE entry=?", (entry_id,)).fetchone()
        fund_id = sql("SELECT fund FROM fund_item WHERE entry=?", (entry_id,)).fetchone()
        fund_list = [dict(r) for r in sql("SELECT id, name FROM fund ORDER BY created DESC")]
        if original:  # a description someone typed beats the guessed merchant name
            name = entry["memo"]
        own = sql("SELECT * FROM tax_mark WHERE entry=?", (entry_id,)).fetchone()
        rule = sql("SELECT * FROM tax_rule WHERE merchant=?", (key or entry["memo"],)).fetchone()
        tax = dict(own or (rule if entry["amount"] < 0 and entry["category"] != "Transfer" else None) or {},
                   own=bool(own), rule=dict(rule) if rule else None)
        return show(
            "entry.html", account=account, entry=entry, name=name, stats=stats, others=others,
            categories=CATEGORIES, fund=fund, work=work, fsa=fsa, tax=tax, tax_kinds=TAX_KINDS,
            business_types=BUSINESS_TYPES, merchant=key or entry["memo"], split_rows=SPLIT_ROWS,
            tag_list=[dict(r, on=r["id"] in entry_tags) for r in sql("SELECT id, name FROM tag ORDER BY name")],
            note=dict(note_row) if note_row else None,
            tagged=tagged["project"] if tagged else None, project_list=project_choices(),
            original=original["memo"] if original else None, fund_list=fund_list,
            fund_id=fund_id["fund"] if fund_id else None,
            back=safe_back(request.args.get("back")))

    @app.post("/accounts/<account_id>/entry/<entry_id>/describe")
    def entry_describe(account_id, entry_id):
        def save():
            row = sql("SELECT id, memo FROM entry WHERE account=? AND id=?", (account_id, entry_id)).fetchone()
            if not row:
                abort(404)
            original = sql("SELECT memo FROM entry_original WHERE entry=?", (entry_id,)).fetchone()
            text = " ".join(request.form.get("memo", "").split())[:200]
            if not text or (original and text == original["memo"]):
                if original:  # blank puts back what the bank said
                    sql("UPDATE entry SET memo=? WHERE id=?", (original["memo"], entry_id))
                    sql("DELETE FROM entry_original WHERE entry=?", (entry_id,))
                    audit("Description changed", f"Back to the bank's: {original['memo'][:80]}", account_id)
                return
            if text == row["memo"]:
                return
            sql("""INSERT INTO entry_original VALUES (?, ?, ?, ?) ON CONFLICT (entry)
                   DO UPDATE SET updated=excluded.updated, updated_by=excluded.updated_by""",
                (entry_id, row["memo"], datetime.now(timezone.utc).isoformat(), g.user["username"]))
            sql("UPDATE entry SET memo=? WHERE id=?", (text, entry_id))
            audit("Description changed", f"{(original or row)['memo'][:60]} → {text[:80]}", account_id)

        return entry_mutation(save, account_id, entry_id)

    @app.post("/accounts/<account_id>/entry/<entry_id>/fund")
    def entry_fund(account_id, entry_id):
        def save():
            row = sql("SELECT id, memo, amount FROM entry WHERE account=? AND id=?", (account_id, entry_id)).fetchone()
            if not row:
                abort(404)
            current = sql("SELECT fund, role FROM fund_item WHERE entry=?", (entry_id,)).fetchone()
            if current and current["role"] == "source":
                raise ValueError("This deposit is the money a fund started with, so it can't also be paid from one.")
            chosen = request.form.get("fund", "")
            if chosen:
                fund = get_fund(chosen)
                if row["amount"] >= 0:
                    raise ValueError("Only money going out can be paid from a fund.")
                sql("""INSERT INTO fund_item VALUES (?, ?, 'spend') ON CONFLICT (entry)
                       DO UPDATE SET fund=excluded.fund""", (entry_id, chosen))
                audit("Fund updated", f"{fund['name']} · {row['memo'][:60]}", account_id)
            elif current and sql("DELETE FROM fund_item WHERE entry=?", (entry_id,)).rowcount:
                audit("Fund updated", f"Removed · {row['memo'][:60]}", account_id)

        return entry_mutation(save, account_id, entry_id)

    @app.post("/accounts/<account_id>/entry/<entry_id>/category")
    def categorize(account_id, entry_id):
        get_account(account_id)

        def save():
            category = request.form.get("category")
            if category not in CATEGORIES:
                raise ValueError("Choose a category.")
            if sql("SELECT 1 FROM entry_split WHERE entry=?", (entry_id,)).fetchone():
                raise ValueError("This transaction is split. Change the split, or undo it to use one category.")
            if not sql("UPDATE entry SET category=? WHERE id=? AND account=?",
                       (category, entry_id, account_id)).rowcount:
                abort(404)
            audit("Category changed", category, account_id)

        return entry_mutation(save, account_id, entry_id)

    def clean_tag(text):
        return " ".join(text.split())[:40]

    def find_or_make_tag(name):
        """The id of the tag called ``name`` (any capitalization), made if it's new."""
        for row in sql("SELECT id, name FROM tag"):
            if row["name"].casefold() == name.casefold():
                return row["id"]
        tag_id = uuid4().hex
        sql("INSERT INTO tag VALUES (?, ?, ?)", (tag_id, name, datetime.now(timezone.utc).isoformat()))
        return tag_id

    @app.post("/accounts/<account_id>/entry/<entry_id>/labels")
    def entry_labels(account_id, entry_id):
        def save():
            row = sql("SELECT id, memo FROM entry WHERE account=? AND id=?", (account_id, entry_id)).fetchone()
            if not row:
                abort(404)
            known = {r["id"] for r in sql("SELECT id FROM tag")}
            chosen = {t for t in request.form.getlist("tag") if t in known}
            new = [clean_tag(t) for t in request.form.get("new_tags", "").split(",")]
            for name in (n for n in new if n):
                chosen.add(find_or_make_tag(name))
            before = {r["tag"] for r in sql("SELECT tag FROM entry_tag WHERE entry=?", (entry_id,))}
            for tag_id in before - chosen:
                sql("DELETE FROM entry_tag WHERE entry=? AND tag=?", (entry_id, tag_id))
            for tag_id in chosen - before:
                sql("INSERT INTO entry_tag VALUES (?, ?)", (entry_id, tag_id))
            note = request.form.get("note", "").strip()[:2000]
            old = sql("SELECT note FROM entry_note WHERE entry=?", (entry_id,)).fetchone()
            if note and (not old or old["note"] != note):
                sql("""INSERT INTO entry_note VALUES (?, ?, ?, ?) ON CONFLICT (entry)
                       DO UPDATE SET note=excluded.note, updated=excluded.updated, updated_by=excluded.updated_by""",
                    (entry_id, note, datetime.now(timezone.utc).isoformat(), g.user["username"]))
            elif not note and old:
                sql("DELETE FROM entry_note WHERE entry=?", (entry_id,))
            changed = before != chosen or (old["note"] if old else "") != note
            if changed:
                names = {r["id"]: r["name"] for r in sql("SELECT id, name FROM tag")}
                tags = ", ".join(sorted(names[t] for t in chosen)) or "no tags"
                audit("Tags and note", f"{row['memo'][:60]} · {tags}" + (" · note" if note else ""), account_id)
                flash("Tags and note saved.", "success")

        return entry_mutation(save, account_id, entry_id)

    @app.get("/tags")
    def tags_page():
        rows = []
        for tag in sql("SELECT id, name FROM tag ORDER BY name"):
            stats = sql("""SELECT COUNT(*) AS n, COALESCE(SUM(CASE WHEN entry.amount < 0 THEN -entry.amount ELSE 0 END), 0) AS spent,
                                     MIN(entry.posted) AS first, MAX(entry.posted) AS last
                              FROM entry_tag JOIN entry ON entry.id=entry_tag.entry
                              LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
                              WHERE entry_tag.tag=? AND excluded_entry.entry IS NULL""", (tag["id"],)).fetchone()
            rows.append(dict(tag, count=stats["n"], spent=int(stats["spent"]), first=stats["first"], last=stats["last"]))
        return show("tags.html", tags=rows)

    @app.route("/settings/logos", methods=["GET", "POST"])
    def company_logos():
        """Which company each bill's logo comes from, with a way to name the website of ones the app doesn't know."""
        if request.method == "POST":
            action = request.form.get("action")
            if action == "refresh":
                found = refresh_logos(logo_payees(), seconds=90)
                audit("Company logos looked up", f"{found} found")
                flash(f"Found {found} new logo{'s' if found != 1 else ''}." if found else
                      "No new logos found. Sites that don't offer an icon keep their letter.", "success")
                return redirect(url_for("company_logos"))
            name = request.form.get("name", "").strip()
            key = name.casefold()
            if not name or len(name) > 120:
                abort(400)
            typed = request.form.get("domain", "").strip()
            if not typed:
                sql("DELETE FROM payee_site WHERE name=?", (key,))
                audit("Company logo website cleared", name)
                flash(f"{name} uses its usual logo again.", "success")
            else:
                domain = logos.clean_domain(typed)
                if not domain:
                    flash("That doesn't look like a website. Type just the address, like example.com.", "error")
                    return redirect(url_for("company_logos"))
                sql("""INSERT INTO payee_site VALUES (?, ?, ?) ON CONFLICT (name)
                       DO UPDATE SET domain=excluded.domain, updated=excluded.updated""",
                    (key, domain, datetime.now(timezone.utc).isoformat()))
                db().commit()
                refresh_logos([name], seconds=20)  # a typed website wins over the bank's
                audit("Company logo website set", f"{name} · {domain}")
                have = sql("SELECT image FROM company_logo WHERE domain=?", (domain,)).fetchone()
                flash(f"{name} now uses the logo from {domain}." if have and have["image"] else
                      f"Saved. {domain} didn't offer a logo the app can use, so {name} keeps its letter.", "success")
            db().commit()
            return redirect(url_for("company_logos"))
        rows = []
        for name, bank in logo_payees():
            domain = logo_domain(name, bank)
            row = sql("SELECT image FROM company_logo WHERE domain=?", (domain,)).fetchone() if domain else None
            custom = sql("SELECT domain FROM payee_site WHERE name=?", (name.casefold(),)).fetchone()
            rows.append(dict(name=name, domain=domain, custom=custom["domain"] if custom else "",
                             from_bank=bool(domain and not custom and domain not in logos.known_domains(name)),
                             has_logo=bool(row and row["image"]), tried=row is not None))
        return show("company_logos.html", rows=rows)

    @app.get("/logos/<domain>.png")
    def logo_image(domain):
        row = sql("SELECT image FROM company_logo WHERE domain=?", (domain,)).fetchone()
        if not row or not row["image"]:
            abort(404)
        response = send_file(io.BytesIO(bytes(row["image"])), mimetype="image/png")
        response.headers["Cache-Control"] = "private, max-age=86400"
        return response

    @app.post("/tags/<tag_id>")
    def tag_change(tag_id):
        def save():
            tag = sql("SELECT * FROM tag WHERE id=?", (tag_id,)).fetchone() or abort(404)
            if request.form.get("action") == "delete":
                count = sql("DELETE FROM entry_tag WHERE tag=?", (tag_id,)).rowcount
                sql("DELETE FROM tag WHERE id=?", (tag_id,))
                audit("Tag deleted", f"{tag['name']} · taken off {count} transaction{'s' if count != 1 else ''}")
                flash(f"“{tag['name']}” was deleted. The transactions themselves are unchanged.", "success")
                return
            name = clean_tag(request.form.get("name", "").replace(",", " "))
            if not name:
                raise ValueError("Give the tag a name.")
            if name == tag["name"]:
                return
            clash = next((r for r in sql("SELECT id, name FROM tag") if r["name"].casefold() == name.casefold() and r["id"] != tag_id), None)
            if clash:  # renaming onto another tag merges the two
                sql("""INSERT INTO entry_tag SELECT entry, ? FROM entry_tag WHERE tag=?
                       AND entry NOT IN (SELECT entry FROM entry_tag WHERE tag=?)""", (clash["id"], tag_id, clash["id"]))
                sql("DELETE FROM entry_tag WHERE tag=?", (tag_id,))
                sql("DELETE FROM tag WHERE id=?", (tag_id,))
                audit("Tags merged", f"{tag['name']} → {clash['name']}")
                flash(f"“{tag['name']}” was merged into “{clash['name']}”.", "success")
                return
            sql("UPDATE tag SET name=? WHERE id=?", (name, tag_id))
            audit("Tag renamed", f"{tag['name']} → {name}")
            flash(f"Renamed to “{name}”.", "success")

        return mutation(save, "tags_page")

    SPLIT_ROWS = 6  # part lines offered on the transaction page

    def read_split(form, total):
        """The parts typed on the transaction page as (category, amount, note), with the amount signed like
        ``total``. One line may leave its amount blank to take whatever is left."""
        lines, blank = [], None
        for i in range(SPLIT_ROWS):
            category = form.get(f"category{i}", "")
            raw = form.get(f"amount{i}", "").strip()
            note = " ".join(form.get(f"note{i}", "").split())[:120]
            if not category and not raw:
                continue
            if category not in CATEGORIES or category == "Uncategorized":
                raise ValueError(f"Choose a category for part {len(lines) + 1}.")
            if raw:
                amount = abs(cents(raw))
                if not amount:
                    raise ValueError(f"Part {len(lines) + 1} needs an amount more than $0.")
            elif blank is None:
                blank, amount = len(lines), None
            else:
                raise ValueError("Only one part can leave its amount blank to take what's left.")
            lines.append([category, amount, note])
        whole = abs(total)
        given = sum(line[1] for line in lines if line[1] is not None)
        if blank is not None:
            if given >= whole:
                raise ValueError(f"The other parts already add up to {money(given)}, so nothing is left for the blank one.")
            lines[blank][1] = whole - given
        elif given != whole:
            gap = whole - given
            raise ValueError(f"The parts add up to {money(given)}, but the transaction is {money(whole)}. "
                             + (f"{money(gap)} still needs a category." if gap > 0 else f"That's {money(-gap)} too much."))
        if len(lines) < 2:
            raise ValueError("A split needs at least two parts. To use one category, choose it under Category instead.")
        sign = -1 if total < 0 else 1
        return [(c, sign * a, n) for c, a, n in lines]

    @app.post("/accounts/<account_id>/entry/<entry_id>/split")
    def entry_split(account_id, entry_id):
        def save():
            row = sql("SELECT id, memo, amount FROM entry WHERE account=? AND id=?", (account_id, entry_id)).fetchone()
            if not row:
                abort(404)
            if not row["amount"]:
                raise ValueError("A $0 transaction can't be split.")
            if request.form.get("action") == "undo":
                parts = split_map().get(entry_id)
                if parts:
                    sql("DELETE FROM entry_split WHERE entry=?", (entry_id,))
                    audit("Split removed", f"{row['memo'][:60]} · back to {parts_main(parts)}", account_id)
                    flash(f"The split was undone. The whole amount is now {parts_main(parts)}.", "success")
                return
            parts = read_split(request.form, row["amount"])
            sql("DELETE FROM entry_split WHERE entry=?", (entry_id,))
            for i, (category, amount, note) in enumerate(parts):
                sql("INSERT INTO entry_split VALUES (?, ?, ?, ?, ?)", (entry_id, i, category, amount, note))
            main = parts_main([dict(category=c, amount=a) for c, a, _ in parts])
            sql("UPDATE entry SET category=? WHERE id=?", (main, entry_id))
            audit("Split saved", f"{row['memo'][:60]} · " + ", ".join(f"{c} {money(abs(a))}" for c, a, _ in parts), account_id)
            flash(f"Split into {len(parts)} parts.", "success")

        return entry_mutation(save, account_id, entry_id)

    def parts_main(parts):
        """The category of the biggest part (the first one on a tie), which the transaction shows in lists."""
        return max(parts, key=lambda p: (abs(p["amount"]), -parts.index(p)))["category"]

    @app.post("/accounts/<account_id>/entry/<entry_id>/project")
    def entry_project(account_id, entry_id):
        def save():
            row = sql("SELECT id, memo FROM entry WHERE account=? AND id=?", (account_id, entry_id)).fetchone()
            if not row:
                abort(404)
            chosen = request.form.get("project", "")
            if chosen:
                project = get_project(chosen)
                sql("""INSERT INTO project_item VALUES (?, ?) ON CONFLICT (entry)
                       DO UPDATE SET project=excluded.project""", (entry_id, chosen))
                audit("Project updated", f"{project['name']} · {row['memo'][:60]}", account_id)
            elif sql("DELETE FROM project_item WHERE entry=?", (entry_id,)).rowcount:
                audit("Project updated", f"Removed · {row['memo'][:60]}", account_id)

        return entry_mutation(save, account_id, entry_id)

    @app.post("/accounts/<account_id>/entry/<entry_id>/status")
    def entry_status(account_id, entry_id):
        def save():
            row = sql("SELECT id,posted FROM entry WHERE account=? AND id=?", (account_id, entry_id)).fetchone()
            if not row:
                abort(404)
            status = request.form.get("status")
            if status == "exclude":
                result = sql("INSERT INTO excluded_entry VALUES (?) ON CONFLICT (entry) DO NOTHING", (entry_id,))
            elif status == "include":
                result = sql("DELETE FROM excluded_entry WHERE entry=?", (entry_id,))
            else:
                abort(400)
            if result.rowcount:
                audit("Entry excluded" if status == "exclude" else "Entry restored", row["posted"], account_id)

        return entry_mutation(save, account_id, entry_id)

    # ---------------------------------------------------- payments applied to loans tracked by hand
    def hand_loans(exclude=None):
        """Debts with no bank feed, so payments to them have to be entered here."""
        return [dict(r) for r in sql("""SELECT * FROM account WHERE kind IN ({}) AND id NOT IN
                                        (SELECT account FROM bank_link WHERE account IS NOT NULL) ORDER BY name"""
                                     .format(",".join("?" * len(DEBTS))), tuple(sorted(DEBTS)))
                if r["id"] != exclude]

    def loan_interest(loan, posted):
        """Estimated interest charged on ``loan`` up to a payment on ``posted``: simple daily interest
        on what was owed, since its last payment (or a month before, for the first one recorded). Personal and consolidation loans
        usually work this way; the lender's own figure can differ by a little. Returns dict(amount, apr_bp,
        days, owed, since), or None when the loan has no interest rate entered."""
        terms = sql("SELECT apr_bp FROM debt_terms WHERE account=?", (loan["id"],)).fetchone()
        if not terms or terms["apr_bp"] is None:
            return None
        before = (date.fromisoformat(posted) - timedelta(days=1)).isoformat()
        last = sql("""SELECT MAX(posted) AS posted FROM entry LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
                      WHERE account=? AND amount>0 AND posted<? AND excluded_entry.entry IS NULL""",
                   (loan["id"], posted)).fetchone()["posted"]
        if last:
            since = last
        else:  # no payment on record yet: a monthly loan has been charging interest since the payment a month before
            paid = date.fromisoformat(posted)
            prior = payoff.months_after(paid.replace(day=1), -1)
            since = prior.replace(day=min(paid.day, calendar.monthrange(prior.year, prior.month)[1])).isoformat()
        owed = max(0, -balance(loan, before))
        days = max(0, (date.fromisoformat(posted) - date.fromisoformat(since)).days)
        return dict(amount=round(owed * terms["apr_bp"] * days / (10000 * 365)), apr_bp=terms["apr_bp"],
                    days=days, owed=owed, since=since)

    def payment_source(account_id, entry_id):
        row = sql("SELECT * FROM entry WHERE account=? AND id=?", (account_id, entry_id)).fetchone() or abort(404)
        if row["amount"] >= 0 or row["category"] != "Transfer":
            abort(400)
        return row

    def same_payment(loan, source):
        """A payment already entered on the loan by hand: same amount within 5 days, not linked yet."""
        posted = date.fromisoformat(source["posted"])
        return sql("""SELECT * FROM entry WHERE account=? AND amount=? AND posted BETWEEN ? AND ?
                      AND id NOT IN (SELECT payment FROM entry_link) ORDER BY posted LIMIT 1""",
                   (loan["id"], -source["amount"], (posted - timedelta(days=5)).isoformat(),
                    (posted + timedelta(days=5)).isoformat())).fetchone()

    @app.route("/accounts/<account_id>/entry/<entry_id>/apply", methods=["GET", "POST"])
    def apply_payment(account_id, entry_id):
        account = get_account(account_id)
        source = payment_source(account_id, entry_id)
        if sql("SELECT 1 FROM entry_link WHERE source=?", (entry_id,)).fetchone():
            flash("That payment is already applied to a loan.", "error")
            return redirect(url_for("account_page", account_id=account_id))
        loans = hand_loans(exclude=account_id)
        if not loans:
            flash("There's no loan without a bank feed to apply it to. Add the loan as an account first.", "error")
            return redirect(url_for("account_page", account_id=account_id))
        chosen = request.values.get("loan") or loans[0]["id"]
        loan = next((l for l in loans if l["id"] == chosen), None) or abort(400)
        existing = same_payment(loan, source)
        estimate = loan_interest(loan, source["posted"])
        if request.method == "POST":
            def save():
                if source["posted"] <= loan["opened"]:
                    raise ValueError(f"This payment is on or before {loan['opened']}, when {loan['name']}'s opening "
                                     "balance was taken, so that balance already includes it.")
                if source["posted"] > date.today().isoformat():
                    raise ValueError("That payment is dated in the future.")
                interest = cents(request.form.get("interest") or "0")
                if interest < 0 or interest > -source["amount"] * 10:
                    raise ValueError("Enter the interest charged as a positive amount, or 0.")
                now = datetime.now(timezone.utc).isoformat()
                if existing and request.form.get("use_existing"):
                    payment, added = existing["id"], 0
                else:
                    payment, added = uuid4().hex, 1
                    sql("INSERT INTO entry VALUES (?, ?, ?, ?, ?, ?)",
                        (payment, loan["id"], source["posted"], f"Payment from {account['name']}"[:500],
                         -source["amount"], "Transfer"))
                interest_id = None
                if interest:
                    interest_id = uuid4().hex
                    sql("INSERT INTO entry VALUES (?, ?, ?, ?, ?, ?)",
                        (interest_id, loan["id"], source["posted"], "Interest charged", -interest, "Interest & fees"))
                sql("INSERT INTO entry_link VALUES (?, ?, ?, ?, ?, ?)",
                    (entry_id, loan["id"], payment, interest_id, added, now))
                audit("Payment applied", f"{money(-source['amount'])} on {source['posted']} to {loan['name']}"
                      + (f", {money(interest)} interest" if interest else ""), loan["id"])
                flash(f"Applied to {loan['name']}: {money(-source['amount'])} payment"
                      + (f" and {money(interest)} interest" if interest else "") + ".", "success")

            return mutation(save, "account_page", account_id=loan["id"])
        return show("apply_payment.html", account=account, source=source, loans=loans, loan=loan,
                    estimate=estimate, existing=existing, too_early=source["posted"] <= loan["opened"])

    @app.post("/links/<entry_id>/undo")
    def undo_payment_link(entry_id):
        link = sql("SELECT * FROM entry_link WHERE source=? OR payment=?", (entry_id, entry_id)).fetchone() or abort(404)
        removed = [e for e in (link["payment"] if link["added"] else None, link["interest"]) if e]
        for e in removed:
            sql("DELETE FROM excluded_entry WHERE entry=?", (e,))
            sql("DELETE FROM entry_original WHERE entry=?", (e,))
            sql("DELETE FROM entry_split WHERE entry=?", (e,))
            sql("DELETE FROM entry_tag WHERE entry=?", (e,))
            sql("DELETE FROM entry_note WHERE entry=?", (e,))
            sql("DELETE FROM entry WHERE id=?", (e,))
        sql("DELETE FROM entry_link WHERE source=?", (link["source"],))
        audit("Payment unapplied", f"{len(removed)} loan entr{'y' if len(removed) == 1 else 'ies'} removed", link["account"])
        db().commit()
        flash("Payment unapplied" + (" and the entries it added to the loan were removed." if removed else "."), "success")
        back = request.form.get("next")
        return redirect(url_for("account_page", account_id=back) if back and sql(
            "SELECT 1 FROM account WHERE id=?", (back,)).fetchone() else url_for("account_page", account_id=link["account"]))

    def read_csv(shopping=False):
        upload = request.files.get("file")
        if not upload:
            raise ValueError("Choose a CSV file.")
        mode = "signed" if shopping else request.form.get("mode", "signed")
        if mode not in {"signed", "invert", "split"}:
            raise ValueError("Choose an amount format.")
        columns = {key: request.form.get(key, "").strip() for key in ("date", "memo", "amount", "credit", "reference")}
        return import_rows(upload.stream.read(MAX_FILE + 1), columns, mode, shopping=shopping)

    def household_rules():
        return [(row["pattern"], row["category"]) for row in
                sql("SELECT pattern,category FROM category_rule ORDER BY LENGTH(pattern) DESC, pattern")]

    def insert_rows(account, rows, *, strict=True, skip_out_of_range=False):
        """Insert keyed rows into the ledger with automatic categories. Returns count added."""
        rules = household_rules()
        inserted = skipped = 0
        for entry_id, posted, memo, amount in keyed_rows(account["id"], rows):
            if skip_out_of_range and not (account["opened"] < posted <= date.today().isoformat() and amount):
                skipped += 1
                continue
            ledger_fields(account, posted, amount)
            category = guess_category(memo, rules) or "Uncategorized"
            result = sql("INSERT INTO entry VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO NOTHING",
                         (entry_id, account["id"], posted, memo, amount, category))
            if not result.rowcount and strict:
                prior = sql("""SELECT entry.posted, COALESCE(entry_original.memo, entry.memo) AS memo, entry.amount
                               FROM entry LEFT JOIN entry_original ON entry_original.entry=entry.id
                               WHERE entry.id=?""", (entry_id,)).fetchone()
                if (prior["posted"], prior["memo"].casefold(), prior["amount"]) != (posted, memo.casefold(), amount):
                    raise ValueError("A transaction ID already exists with different data. Review the file.")
            inserted += result.rowcount
        return inserted, skipped

    def file_import(account_id, reader, kind):
        account = get_account(account_id)
        try:
            rows = reader()
            inserted, _ = insert_rows(account, rows)
            matched = match_receipts()
            settle_bills()
            db().commit()
            refresh_suggestions()
            summary = f"{inserted} added · {len(rows) - inserted} already present"
            if matched:
                summary += f" · {matched} receipt{'s' if matched != 1 else ''} matched"
            audit(f"{kind} import", summary, account_id)
            db().commit()
            flash(summary, "success")
        except ValueError as exc:
            db().rollback()
            audit(f"{kind} rejected", "Check the file format, dates or repeated IDs.", account_id)
            db().commit()
            flash(str(exc), "error")
        return redirect(url_for("account_page", account_id=account_id))

    @app.post("/accounts/<account_id>/import")
    def ledger_import(account_id):
        return file_import(account_id, read_csv, "CSV")

    @app.post("/accounts/<account_id>/import-ofx")
    def ofx_import(account_id):
        def reader():
            upload = request.files.get("file")
            if not upload:
                raise ValueError("Choose an OFX or QFX file.")
            return parse_ofx(upload.stream.read(MAX_FILE + 1))

        return file_import(account_id, reader, "OFX")

    @app.post("/accounts/<account_id>/statement")
    def statement(account_id):
        account = get_account(account_id)

        def save():
            ending = day(request.form.get("ending", ""))
            if not account["opened"] <= ending <= date.today().isoformat():
                raise ValueError("Choose a statement date from opening through today.")
            observed = cents(request.form.get("observed", ""))
            sql("""INSERT INTO statement VALUES (?, ?, ?) ON CONFLICT (account,ending)
                   DO UPDATE SET observed=excluded.observed""", (account_id, ending, observed))
            audit("Statement recorded", ending, account_id)
            flash("Statement recorded. Compare the statement and ledger below.", "success")

        return mutation(save, "account_page", account_id=account_id)

    def get_statement_file(file_id):
        row = sql("SELECT * FROM statement_file WHERE id=?", (file_id,)).fetchone()
        return row or abort(404)

    @app.post("/accounts/<account_id>/statement/upload")
    def statement_upload(account_id):
        account = get_account(account_id)

        def save():
            upload = request.files.get("file")
            if not upload or not upload.filename:
                raise ValueError("Choose the statement PDF.")
            payload = upload.stream.read(statement_pdf.MAX_STATEMENT + 1)
            found = statement_pdf.read_statement(payload)
            # Only one statement waits for review per account; a new upload replaces it.
            terms = statement_pdf.read_terms(payload) if account["kind"] in DEBTS else None
            sql("DELETE FROM statement_terms WHERE file IN (SELECT id FROM statement_file WHERE account=? AND status='review')",
                (account_id,))
            sql("DELETE FROM statement_file WHERE account=? AND status='review'", (account_id,))
            file_id = uuid4().hex
            sql("""INSERT INTO statement_file (id, account, uploaded, actor, filename, content, ending, closing, credit_limit)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (file_id, account_id, datetime.now(timezone.utc).isoformat(), g.user["username"],
                 label(upload.filename, 200), payload, found["ending"], found["closing"], found["credit_limit"]))
            if terms:
                sql("INSERT INTO statement_terms VALUES (?, ?, ?, ?, ?)",
                    (file_id, terms["apr_bp"], terms["minimum"], terms["due"],
                     json.dumps([dict({"deferred": terms["deferred"]}, **p) for p in terms["promos"]])))
            audit("Statement uploaded", label(upload.filename, 200), account_id)
            if not found["has_text"]:
                flash("This PDF has no text to read (it may be a scan). Type the figures from it below.", "error")
            elif None in (found["ending"], found["closing"]):
                flash("Some figures couldn't be found in the PDF. Fill in the blanks below from the statement.", "error")
            else:
                flash("Statement read. Check the figures below against the PDF, then record it.", "success")

        return mutation(save, "account_page", account_id=account_id, _anchor="reconcile")

    def percent_bp(raw):
        """'29.99' or '29.99%' as 2999 hundredths of a percent; blank is None."""
        raw = (raw or "").strip().rstrip("%").strip()
        if not raw:
            return None
        try:
            value = round(float(raw) * 100)
        except ValueError:
            raise ValueError("Enter the interest rate as a percentage, like 29.99.") from None
        if not 0 <= value <= 9999:
            raise ValueError("Enter an interest rate between 0% and 99.99%.")
        return value

    def optional_cents(raw, what):
        if not (raw or "").strip():
            return None
        value = cents(raw)
        if value < 0:
            raise ValueError(f"Enter the {what} as a positive amount.")
        return value

    def set_debt_terms(account_id, apr_bp, minimum, due_day, source):
        if due_day is not None and not 1 <= due_day <= 31:
            raise ValueError("The due day is a day of the month, 1 to 31.")
        sql("DELETE FROM debt_terms WHERE account=?", (account_id,))
        if apr_bp is not None or minimum is not None or due_day is not None:
            sql("INSERT INTO debt_terms VALUES (?, ?, ?, ?, ?, ?)",
                (account_id, apr_bp, minimum, due_day, source, datetime.now(timezone.utc).isoformat()))

    def save_statement_terms(account, form, file_id, prefix=""):
        """Use the interest rate, minimum payment, due day and promos checked on a statement review.
        ``prefix`` picks one card's fields when several are reviewed in one form."""
        field = lambda name: form.get(prefix + name, "")
        due = field("due").strip()
        set_debt_terms(account["id"], percent_bp(field("apr")), optional_cents(field("minimum"), "minimum payment"),
                       date.fromisoformat(day(due)).day if due else None, "statement")
        promos = []
        for n in range(8):
            if not field(f"promo_{n}"):
                continue
            ends = day(field(f"promo_ends_{n}"))
            amount = optional_cents(field(f"promo_balance_{n}"), "promo balance")
            if amount:
                promos.append((ends, amount, 1 if field(f"promo_deferred_{n}") else 0))
        # A statement lists every promo still running, so it replaces the promos taken from earlier statements.
        sql("""DELETE FROM debt_promo_whole WHERE promo IN
               (SELECT id FROM debt_promo WHERE account=? AND source='statement')""", (account["id"],))
        sql("DELETE FROM debt_promo WHERE account=? AND source='statement'", (account["id"],))
        for ends, amount, deferred in promos:
            sql("INSERT INTO debt_promo VALUES (?, ?, ?, ?, ?, '', 'statement', ?)",
                (uuid4().hex, account["id"], amount, ends, deferred, datetime.now(timezone.utc).isoformat()))
        audit("Debt terms updated", f"From statement: {len(promos)} promo(s)", account["id"])

    @app.post("/statements/<file_id>/record")
    def statement_record(file_id):
        row = get_statement_file(file_id)
        account = get_account(row["account"])

        def save():
            form = request.form
            ending = day(form.get("ending", ""))
            if ending > date.today().isoformat():
                raise ValueError("The closing date can't be in the future.")
            limit = cents(form["credit_limit"]) if form.get("credit_limit", "").strip() else None
            if limit is not None and limit < 0:
                raise ValueError("Enter the credit limit as a positive amount.")
            if limit is not None and account["kind"] == "Credit card" and form.get("save_limit"):
                sql("DELETE FROM credit_limit WHERE account=?", (account["id"],))
                sql("INSERT INTO credit_limit VALUES (?, ?)", (account["id"], limit))
            if account["kind"] in DEBTS and form.get("save_terms"):
                save_statement_terms(account, form, file_id)
            if form.get("keep_only"):
                # E.g. a statement from before this account's records in the app begin: keep it for reference only.
                printed = cents(form["closing"]) if form.get("closing", "").strip() else None
                sql("UPDATE statement_file SET ending=?, closing=?, credit_limit=?, status='recorded' WHERE id=?",
                    (ending, printed, limit, file_id))
                audit("Statement kept", f"{ending} PDF, not compared", account["id"])
                flash("Statement PDF kept for reference. It wasn't compared with the ledger.", "success")
                return
            if ending < account["opened"]:
                raise ValueError(f"This statement closes on {ending}, before this account's records in the app begin "
                                 f"({account['opened']}), so there is nothing to compare it with. Use “Keep the PDF "
                                 "without comparing” instead.")
            printed = cents(form.get("closing", ""))
            # Statements print what's owed on a card or loan as a positive number; the ledger stores it as negative.
            observed = -printed if account["kind"] in DEBTS else printed
            sql("""INSERT INTO statement VALUES (?, ?, ?) ON CONFLICT (account,ending)
                   DO UPDATE SET observed=excluded.observed""", (account["id"], ending, observed))
            sql("UPDATE statement_file SET ending=?, closing=?, credit_limit=?, status='recorded' WHERE id=?",
                (ending, printed, limit, file_id))
            audit("Statement recorded", f"{ending} from PDF", account["id"])
            expected = balance(account, ending)
            flash("Statement recorded and it matches the ledger." if expected == observed else
                  f"Statement recorded. The ledger differs by {money(observed - expected)} on {ending}; "
                  "see the table below.", "success" if expected == observed else "error")

        return mutation(save, "account_page", account_id=account["id"], _anchor="reconcile")

    @app.post("/accounts/<account_id>/statements/<ending>/remove")
    def statement_remove(account_id, ending):
        get_account(account_id)
        if not sql("DELETE FROM statement WHERE account=? AND ending=?", (account_id, ending)).rowcount:
            abort(404)
        audit("Statement removed", ending, account_id)
        db().commit()
        flash(f"Removed the {ending} statement. Any PDF uploaded with it is still listed below.", "success")
        return redirect(url_for("account_page", account_id=account_id, _anchor="reconcile"))

    @app.post("/statements/<file_id>/delete")
    def statement_file_delete(file_id):
        """Delete a kept statement PDF. A statement recorded from it stays (remove that separately)."""
        row = get_statement_file(file_id)
        sql("DELETE FROM statement_terms WHERE file=?", (file_id,))
        sql("DELETE FROM statement_file WHERE id=?", (file_id,))
        audit("Statement PDF deleted", f"{row['filename']} ({row['ending'] or 'no date'})", row["account"])
        db().commit()
        flash(f"Deleted {row['filename']}.", "success")
        return redirect(url_for("account_page", account_id=row["account"], _anchor="reconcile"))

    @app.post("/statements/<file_id>/discard")
    def statement_discard(file_id):
        row = get_statement_file(file_id)
        if row["status"] == "review":
            sql("DELETE FROM statement_terms WHERE file=?", (file_id,))
        sql("DELETE FROM statement_file WHERE id=? AND status='review'", (file_id,))
        audit("Statement upload discarded", row["filename"], row["account"])
        db().commit()
        return redirect(url_for("account_page", account_id=row["account"], _anchor="reconcile"))

    @app.get("/statements/<file_id>/pdf")
    def statement_file_pdf(file_id):
        row = get_statement_file(file_id)
        return send_file(io.BytesIO(bytes(row["content"])), mimetype="application/pdf", as_attachment=True,
                         download_name=f"statement-{row['ending'] or 'unread'}.pdf")

    def create_bill(account, name, amount, due, cadence):
        bill_id = uuid4().hex
        sql("INSERT INTO bill VALUES (?, ?, ?, ?, ?, ?, 1)", (bill_id, account["id"], name, amount, due, cadence))
        sql("INSERT INTO bill_anchor VALUES (?, ?)", (bill_id, int(due[-2:])))
        audit("Recurring bill created", name, account["id"])
        return bill_id

    def settle_bills(actor=None):
        """Advance a bill's due date when a matching payment (within 10% of the amount,
        posted a week either side of the due date) appears in its account."""
        settled = 0
        today = date.today()
        due_soon = with_payees([dict(b) for b in sql("""SELECT bill.*, bill_anchor.day FROM bill JOIN bill_anchor ON bill.id=bill_anchor.bill
                                                        WHERE active=1 AND due<=?""", ((today + timedelta(days=7)).isoformat(),))])
        for bill in due_soon:
            due = bill["due"]
            for _ in range(24):
                start = (date.fromisoformat(due) - timedelta(days=7)).isoformat()
                end = min(date.fromisoformat(due) + timedelta(days=7), today).isoformat()
                found = list(sql("""SELECT entry.id, entry.posted, entry.memo, entry.amount FROM entry
                                 LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
                                 LEFT JOIN bill_payment ON entry.id=bill_payment.entry
                                 WHERE entry.account=? AND excluded_entry.entry IS NULL AND bill_payment.entry IS NULL
                                 AND entry.amount BETWEEN ? AND ? AND entry.posted BETWEEN ? AND ?
                                 ORDER BY entry.posted, entry.id""",
                              (bill["account"], -int(bill["amount"] * 1.1), -int(bill["amount"] * 0.9), start, end)))
                # Only a payment to this bill's payee counts, so another charge of about the same amount
                # (a phone bill next to a streaming one) doesn't mark it paid.
                payment = next((p for p in found if bill_covers(bill, bill["account"], merchant_key(p["memo"]), -p["amount"])),
                               None if bill["strict"] else (found[0] if found else None))
                if not payment:
                    break
                sql("INSERT INTO bill_payment VALUES (?, ?, ?)", (payment["id"], bill["id"], due))
                due = next_due(due, bill["day"], bill["cadence"])
                settled += 1
                audit("Bill paid", f"{bill['name']} · next due {due}", bill["account"], actor=actor)
            if due != bill["due"]:
                sql("UPDATE bill SET due=? WHERE id=?", (due, bill["id"]))
        return settled

    @app.route("/bills", methods=["GET", "POST"])
    def bills():
        if request.method == "POST":
            def save():
                account = get_account(request.form.get("account", ""))
                name = label(request.form.get("name", ""))
                amount = cents(request.form.get("amount", ""))
                due = day(request.form.get("due", ""))
                cadence = request.form.get("cadence")
                if cadence not in ("Monthly", "Quarterly", "Yearly") or amount <= 0:
                    raise ValueError("Choose a frequency and enter a positive amount.")
                create_bill(account, name, amount, due, cadence)
                settle_bills()
                flash("Recurring bill added.", "success")

            return mutation(save, "bills")
        clause, params = scope_clause()
        rows = list(sql("SELECT bill.*,account.name AS account_name FROM bill JOIN account ON bill.account=account.id"
                        + clause + " ORDER BY active DESC,due", params))
        return show("bills.html", bills=rows, accounts=list(sql("SELECT id,name FROM account ORDER BY name")))

    @app.post("/bills/<bill_id>/<action>")
    def update_bill(bill_id, action):
        def save():
            row = sql("""SELECT bill.*,bill_anchor.day FROM bill JOIN bill_anchor ON bill.id=bill_anchor.bill
                         WHERE bill.id=?""", (bill_id,)).fetchone()
            if not row or action not in {"advance", "pause", "resume"}:
                abort(404)
            if action == "advance":
                original = day(request.form.get("due", ""))
                result = sql("UPDATE bill SET due=? WHERE id=? AND active=1 AND due=?",
                             (next_due(original, row["day"], row["cadence"]), bill_id, original))
                if not result.rowcount:
                    raise ValueError("The bill changed. Review its current due date.")
            else:
                sql("UPDATE bill SET active=? WHERE id=?", (int(action == "resume"), bill_id))
            audit("Bill schedule updated", row["name"], row["account"])

        return mutation(save, "inbox" if request.form.get("next") == "inbox" else "bills")

    @app.route("/shopping", methods=["GET", "POST"])
    def shopping():
        if request.method == "POST":
            def save():
                owner = request.form.get("owner")
                if owner not in ("0", "1", "2"):
                    raise ValueError("Choose an owner.")
                inserted = 0
                rows = read_csv(shopping=True)
                for ordered, memo, amount, reference in rows:
                    count = sql("INSERT INTO shopping VALUES (?, ?, ?, ?, ?) ON CONFLICT (id) DO NOTHING",
                                (reference, ordered, amount, memo, int(owner))).rowcount
                    if not count:
                        prior = sql("SELECT * FROM shopping WHERE id=?", (reference,)).fetchone()
                        if (prior["ordered"], prior["amount"], prior["memo"], prior["owner"]) != (
                                ordered, amount, memo, int(owner)):
                            raise ValueError("An order ID already exists with different data. Use unique order-line IDs.")
                    inserted += count
                summary = f"{inserted} added · {len(rows) - inserted} already present"
                audit("Amazon order import", summary)
                flash(summary, "success")

            return mutation(save, "shopping")
        clause, params = scope_clause()
        page = max(1, min(100000, request.args.get("page", 1, type=int)))
        rows = list(sql("SELECT * FROM shopping" + clause + " ORDER BY ordered DESC,id LIMIT 51 OFFSET ?",
                        (*params, (page - 1) * 50)))
        return show("shopping.html", orders=rows[:50], more=len(rows) > 50, page=page)

    @app.get("/planner")
    def planner():
        # The home purchase planner was replaced by Projects once the house was bought.
        return redirect(url_for("projects"))

    # ------------------------------------------------------------------ projects
    PROJECT_KINDS = {"improvement": "Improvement (may add value)", "repair": "Repair or upkeep", "other": "Other household project"}
    PROJECT_STATUS = {"idea": "Idea", "planned": "Planned", "active": "In progress", "done": "Done"}

    def project_choices():
        """Projects to tag transactions with: unfinished first, then finished ones."""
        rows = [dict(r) for r in sql("SELECT id, name, status FROM project")]
        return sorted(rows, key=lambda p: (p["status"] == "done", p["name"].casefold()))

    def get_project(project_id):
        return sql("SELECT * FROM project WHERE id=?", (project_id,)).fetchone() or abort(404)

    def project_lines(project_id):
        return [dict(row) for row in sql(
            """SELECT entry.id, entry.posted, entry.memo, entry.amount, entry.category, account.name AS account_name,
                      account.id AS account_id
               FROM project_item JOIN entry ON entry.id=project_item.entry JOIN account ON account.id=entry.account
               WHERE project_item.project=? ORDER BY entry.posted, entry.id""", (project_id,))]

    def project_waiting(project_id):
        """Receipts tagged with the project whose bank charge hasn't arrived yet. Reports count them until it does."""
        return [dict(row) for row in sql(
            """SELECT receipt.id, receipt.purchased, receipt.merchant, receipt.total, receipt.category
               FROM receipt_project JOIN receipt ON receipt.id=receipt_project.receipt
               WHERE receipt_project.project=? AND receipt.entry IS NULL AND receipt.total IS NOT NULL
               ORDER BY receipt.purchased, receipt.id""", (project_id,))]

    def project_view(row):
        project = dict(row)
        lines = project_lines(project["id"])
        project["lines"] = lines
        project["waiting"] = project_waiting(project["id"])
        project["spent"] = -sum(l["amount"] for l in lines) + sum(r["total"] for r in project["waiting"])
        project["asset_row"] = sql("SELECT * FROM account WHERE id=?", (project["asset"],)).fetchone() if project["asset"] else None
        advice = sql("""SELECT * FROM project_advice WHERE project=? AND status IN ('review','accepted')
                        ORDER BY requested DESC LIMIT 1""", (project["id"],)).fetchone()
        project["advice"] = dict(advice, sources=json.loads(advice["sources"])) if advice else None
        return project

    def project_fields(form):
        kind, status = form.get("kind"), form.get("status", "idea")
        if kind not in PROJECT_KINDS or status not in PROJECT_STATUS:
            raise ValueError("Choose the kind of project and where it stands.")
        asset = form.get("asset") or None
        if asset and get_account(asset)["kind"] not in ASSET_KINDS:
            raise ValueError("Choose a home, vehicle or other asset.")
        budget = cents(form["budget"]) if form.get("budget", "").strip() else None
        value = cents(form["value_added"]) if form.get("value_added", "").strip() else None
        if (budget is not None and budget < 0) or (value is not None and value < 0):
            raise ValueError("Enter amounts as positive numbers.")
        return (label(form.get("name", ""), 120), kind, status, asset, budget,
                " ".join((form.get("notes") or "").split())[:600], value)

    @app.route("/projects", methods=["GET", "POST"])
    def projects():
        if request.method == "POST":
            try:
                name, kind, status, asset, budget, notes, value = project_fields(request.form)
                project_id = uuid4().hex
                sql("""INSERT INTO project (id, name, kind, status, asset, budget, notes, value_added, created)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (project_id, name, kind, status, asset, budget, notes, value, datetime.now(timezone.utc).isoformat()))
                audit("Project added", name)
                db().commit()
                return redirect(url_for("project_page", project_id=project_id))
            except ValueError as exc:
                db().rollback()
                flash(str(exc), "error")
                return redirect(url_for("projects"))
        order = {"active": 0, "planned": 1, "idea": 2, "done": 3}
        rows = sorted((project_view(r) for r in sql("SELECT * FROM project")),
                      key=lambda p: (order[p["status"]], p["name"].casefold()))
        year = date.today().strftime("%Y")
        assets_list = list(sql(f"SELECT id, name, kind FROM account WHERE kind IN ({','.join('?' * len(ASSET_KINDS))}) ORDER BY name",
                               ASSET_KINDS))
        return show("projects.html", projects=rows, kinds=PROJECT_KINDS, statuses=PROJECT_STATUS, assets=assets_list,
                    open_budget=sum(p["budget"] or 0 for p in rows if p["status"] in ("planned", "active")),
                    spent_year=sum(-l["amount"] for p in rows for l in p["lines"] if l["posted"][:4] == year)
                    + sum(r["total"] for p in rows for r in p["waiting"] if (r["purchased"] or "")[:4] == year),
                    value_added=sum(p["value_added"] or 0 for p in rows if p["value_applied"]))

    @app.get("/projects/<project_id>")
    def project_page(project_id):
        project = project_view(get_project(project_id))
        taken = {row["entry"] for row in sql("SELECT entry FROM project_item")}
        search = request.args.get("q", "").strip()[:60]
        pick = """SELECT entry.id, entry.posted, entry.memo, entry.amount, entry.category, entry.account,
                         account.name AS account_name
                  FROM entry JOIN account ON account.id=entry.account
                  LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
                  WHERE excluded_entry.entry IS NULL"""
        if search:
            # Everything matching, back to the start of the history, refunds included so returns can count.
            names = merchant_names()
            candidates = [dict(row) for row in sql(pick + " ORDER BY entry.posted DESC, entry.id")
                          if row["id"] not in taken and row["category"] not in NON_SPENDING
                          and matches_search(row, search, names)]
        else:
            since = (date.today() - timedelta(days=365)).isoformat()
            candidates = [dict(row) for row in sql(pick + " AND entry.amount<0 AND entry.posted>=? ORDER BY entry.posted DESC LIMIT 400",
                                                   (since,))
                          if row["id"] not in taken and row["category"] not in NON_SPENDING]
            # Home improvement and shopping purchases first: they're most likely to belong to a project.
            candidates.sort(key=lambda c: c["category"] not in ("Home improvement", "Shopping"))  # stable: newest first within
        assets_list = list(sql(f"SELECT id, name, kind FROM account WHERE kind IN ({','.join('?' * len(ASSET_KINDS))}) ORDER BY name",
                               ASSET_KINDS))
        return show("project.html", project=project, candidates=candidates[:200 if search else 80], found=len(candidates),
                    search=search, kinds=PROJECT_KINDS,
                    statuses=PROJECT_STATUS, assets=assets_list, can_advise=bool(search_config() and text_service()))

    def project_place(project):
        """City and state of the linked home, for local figures; never the street address."""
        if not project["asset"]:
            return ""
        detail = sql("SELECT description FROM asset_detail WHERE account=?", (project["asset"],)).fetchone()
        parts = [p.strip() for p in (detail["description"] if detail else "").split(",") if p.strip()]
        return ", ".join(parts[1:3]) if len(parts) >= 3 else ""

    @app.post("/projects/<project_id>/<action>")
    def project_action(project_id, action):
        project = get_project(project_id)

        def save():
            if action == "add":
                added = 0
                for entry_id in request.form.getlist("entry")[:200]:
                    if sql("SELECT 1 FROM entry WHERE id=?", (entry_id,)).fetchone():
                        added += sql("INSERT INTO project_item VALUES (?, ?) ON CONFLICT (entry) DO NOTHING",
                                     (entry_id, project_id)).rowcount
                if not added:
                    raise ValueError("Tick the purchases that were for this project.")
                audit("Project updated", f"{project['name']} · {added} purchases")
                flash(f"{added} purchase{'s' if added != 1 else ''} added to {project['name']}.", "success")
            elif action == "remove":
                sql("DELETE FROM project_item WHERE entry=? AND project=?", (request.form.get("entry", ""), project_id))
            elif action == "edit":
                name, kind, status, asset, budget, notes, value = project_fields(request.form)
                if project["value_applied"]:
                    value, asset = project["value_added"], project["asset"]  # already added to that asset's value
                finished = project["finished"] or (date.today().isoformat() if status == "done" else None)
                sql("""UPDATE project SET name=?, kind=?, status=?, asset=?, budget=?, notes=?, value_added=?, finished=?
                       WHERE id=?""", (name, kind, status, asset, budget, notes, value,
                                       finished if status == "done" else None, project_id))
                audit("Project saved", f"{name} · {PROJECT_STATUS[status]}")
                flash("Project saved.", "success")
            elif action == "apply-value":
                if project["value_applied"] or not project["asset"] or not project["value_added"]:
                    raise ValueError("Set the asset and the value it added first.")
                asset = get_asset(project["asset"])
                set_value(asset, balance(asset, date.today().isoformat()) + project["value_added"],
                          f"Value update: {project['name']} project")
                sql("UPDATE project SET value_applied=1 WHERE id=?", (project_id,))
                flash(f"Added {money(project['value_added'])} to {asset['name']}'s value.", "success")
            elif action == "advise":
                rate_limit(f"project-advice:{g.user['id']}", 10)
                config, service = search_config(), text_service()
                if not config or not service:
                    raise ValueError("This needs web search and an AI service under Admin → AI services.")
                what = f"{project['name']}" + (f" ({project['notes']})" if project["notes"] else "")
                place = project_place(project)
                queries = [f"{project['name']} cost vs value {place}".strip(),
                           f"{project['name']} home improvement return on investment resale value"]
                try:
                    sources = websearch.gather(config["url"], queries, auth=search_auth())
                    found = ai_helpers.project_advice(service, what, place, sources)
                except (websearch.SearchError, RuntimeError, ValueError) as exc:
                    raise ValueError(f"Couldn't get advice: {exc}") from exc
                except Exception as exc:  # the AI service being down or slow must not break the page
                    app.logger.warning("Project advice failed: %s", exc)
                    raise ValueError("Couldn't get advice: the AI service didn't answer. Try again later.") from exc
                sql("UPDATE project_advice SET status='dismissed' WHERE project=? AND status='review'", (project_id,))
                sql("INSERT INTO project_advice VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'review')",
                    (uuid4().hex, project_id, datetime.now(timezone.utc).isoformat(), g.user["username"],
                     found["cost_low"], found["cost_high"], found["value_low"], found["value_high"], found["recoup"],
                     found["summary"], json.dumps(found["sources"])))
                audit("Project value advice", project["name"])
                flash("Here's what public sources say. Check the links before relying on it.", "success")
            elif action in ("accept-advice", "dismiss-advice"):
                advice = sql("SELECT * FROM project_advice WHERE project=? AND status='review' ORDER BY requested DESC LIMIT 1",
                             (project_id,)).fetchone() or abort(404)
                if action == "accept-advice":
                    expected = None
                    if advice["value_low"] is not None:
                        expected = (advice["value_low"] + advice["value_high"]) // 2
                    elif advice["recoup"] is not None and project["budget"]:
                        expected = project["budget"] * advice["recoup"] // 100
                    sql("UPDATE project_advice SET status='dismissed' WHERE project=? AND status='accepted'", (project_id,))
                    sql("UPDATE project_advice SET status='accepted' WHERE id=?", (advice["id"],))
                    if expected and not project["value_applied"]:
                        sql("UPDATE project SET value_added=? WHERE id=?", (expected, project_id))
                    flash("Saved." + (f" Expected value added: {money(expected)}." if expected else ""), "success")
                else:
                    sql("UPDATE project_advice SET status='dismissed' WHERE id=?", (advice["id"],))
            elif action == "delete":
                sql("DELETE FROM project_item WHERE project=?", (project_id,))
                sql("DELETE FROM project_advice WHERE project=?", (project_id,))
                sql("DELETE FROM receipt_project WHERE project=?", (project_id,))
                sql("DELETE FROM project WHERE id=?", (project_id,))
                audit("Project deleted", project["name"])
                flash("Project deleted. Its purchases stay in your accounts.", "success")
            else:
                abort(404)

        return mutation(save, "projects" if action == "delete" else "project_page",
                        **({} if action == "delete" else {"project_id": project_id}))

    @app.get("/activity")
    def activity():
        return show("activity.html", logs=list(sql(
            """SELECT audit.*,account.name AS account_name FROM audit LEFT JOIN account ON account.id=audit.account
               ORDER BY happened DESC LIMIT 100""")))

    # ------------------------------------------------------------------ spending data
    OUTSIDE = "Paid outside the app"
    MATCH_DAYS = 6  # the other side of a transfer can post a few days earlier or later

    def unmatched_transfers(start, end):
        """Transfers out of an account (category Transfer) posted between start and end that have no
        deposit or payment of the same amount within MATCH_DAYS in another account in the app, so the
        money went somewhere the app can't see. Returns {entry id: merchant}. Each deposit pairs with
        one transfer at most."""
        key = ("unmatched", start, end)
        cache = g.setdefault("transfer_cache", {})
        if key in cache:
            return cache[key]
        lo = (date.fromisoformat(start) - timedelta(days=MATCH_DAYS)).isoformat()
        hi = (date.fromisoformat(end) + timedelta(days=MATCH_DAYS)).isoformat()
        rows = list(sql("""SELECT entry.id, entry.account, entry.posted, entry.memo, entry.amount, entry.category
                           FROM entry LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
                           WHERE excluded_entry.entry IS NULL AND entry.posted BETWEEN ? AND ?""", (lo, hi)))
        deposits = {}
        for r in rows:
            if r["amount"] > 0:
                deposits.setdefault(r["amount"], []).append(r)
        used, result = set(), {}
        for out in sorted((r for r in rows if r["category"] == "Transfer" and r["amount"] < 0),
                          key=lambda r: (r["posted"], r["id"])):
            when = date.fromisoformat(out["posted"])
            best = None
            for d in deposits.get(-out["amount"], []):
                if d["id"] in used or d["account"] == out["account"]:
                    continue
                gap = abs((date.fromisoformat(d["posted"]) - when).days)
                if gap <= MATCH_DAYS:
                    rank = (gap, d["category"] != "Transfer")
                    if best is None or rank < best[0]:
                        best = (rank, d)
            if best:
                used.add(best[1]["id"])
            elif start <= out["posted"] <= end:
                result[out["id"]] = merchant_key(out["memo"])
        cache[key] = result
        return result

    def transfer_rules():
        return {r["merchant"]: bool(r["spending"]) for r in sql("SELECT merchant, spending FROM transfer_rule")}

    def outside_spending(start, end):
        """The unmatched transfers that count as spending: all of them, except merchants marked
        “Not spending” on the Transfers page."""
        rules = transfer_rules()
        return {i for i, merchant in unmatched_transfers(start, end).items() if rules.get(merchant, True)}

    def month_rows(start, end, owner=None):
        """activity_rows for adding up months. A paycheck chosen on the Cash flow page that arrives in a month's last
        days counts on the 1st of the next, the month it pays for; ``paid_on`` is then the day it really arrived."""
        chosen = {(r["account"], r["source"]) for r in sql("SELECT account, source FROM pay_ahead")}
        if not chosen:
            return activity_rows(start, end, owner=owner)
        rows = []
        for row in activity_rows((date.fromisoformat(start) - timedelta(days=PAY_AHEAD_DAYS)).isoformat(), end, owner=owner):
            if row["category"] == "Income" and (row["account"], merchant_key(row["memo"])) in chosen:
                counts = pay_ahead_date(row["posted"])
                if counts:
                    row = dict(row, posted=counts, paid_on=row["posted"])
            if start <= row["posted"] <= end:
                rows.append(row)
        return rows

    def paid_ahead(rows):
        """The paychecks counted from the month before, for a note beside the total: amount and dates, or None."""
        early = [r for r in rows if r.get("paid_on")]
        days = [date.fromisoformat(d) for d in sorted({r["paid_on"] for r in early})]
        return dict(amount=sum(r["amount"] for r in early), days=" and ".join(f"{d:%B} {d.day}" for d in days)) if early else None

    def activity_rows(start, end, owner=None, account=None, include_funds=False):
        """Ledger entries plus confirmed receipts that have not been matched to a ledger
        entry yet, so a photographed purchase counts right away and is not double counted
        once the card transaction arrives."""
        query = """SELECT entry.id, entry.posted, entry.memo, entry.amount, entry.category,
                          entry.account, account.name AS account_name, account.owner, receipt.id AS receipt
                   FROM entry JOIN account ON entry.account=account.id
                   LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
                   LEFT JOIN receipt ON receipt.entry=entry.id
                   WHERE excluded_entry.entry IS NULL AND entry.posted BETWEEN ? AND ?"""
        params = [start, end]
        if owner is not None:
            query += " AND account.owner=?"
            params.append(owner)
        if account:
            query += " AND entry.account=?"
            params.append(account)
        rows = [dict(row, source="Ledger") for row in sql(query, params)]
        outside = outside_spending(start, end)
        for row in rows:
            if row["id"] in outside:  # money that left for an account the app doesn't track
                row["category"], row["outside"] = OUTSIDE, True
        if not account:
            query = """SELECT id, purchased AS posted, merchant AS memo, total, category, owner
                       FROM receipt WHERE entry IS NULL AND status='confirmed' AND total IS NOT NULL
                       AND purchased BETWEEN ? AND ?"""
            params = [start, end]
            if owner is not None:
                query += " AND owner=?"
                params.append(owner)
            for row in sql(query, params):
                rows.append(dict(id=row["id"], posted=row["posted"], memo=row["memo"] or "Receipt",
                                 amount=-row["total"], category=row["category"], account=None,
                                 account_name="Receipt · not yet matched", owner=row["owner"],
                                 receipt=row["id"], source="Receipt"))
        work_entries, work_receipts = claimed()
        fsa_entries, fsa_receipts = benefit_claims()
        funded = fund_map()
        kept = []
        for row in rows:
            ledger = row["source"] == "Ledger"
            fund = funded.get(row["id"]) if ledger else None
            row["fund"], row["fund_role"] = (fund if fund else (None, None))
            if fund and not include_funds:
                continue  # paid from (or the arrival of) a gift or other set-aside money: not regular cash flow
            status = work_entries.get(row["id"]) if ledger else work_receipts.get(row["id"])
            if status == "reimbursed":
                continue  # paid back by an employer: not household spending
            row["work"] = status is not None
            fsa = fsa_entries.get(row["id"]) if ledger else fsa_receipts.get(row["id"])
            row["fsa"] = fsa[0] if fsa else None
            if fsa and fsa[0] == "reimbursed":
                row["amount"] = min(0, row["amount"] + fsa[1])  # only the unreimbursed part is household spending
                if row["amount"] == 0:
                    continue
            kept.append(row)
        attach_labels(kept)
        kept = expand_splits(kept)
        kept.sort(key=lambda r: (r["posted"], r["id"], r.get("part", 0)), reverse=True)
        return kept

    def tag_map():
        """Entry id -> its tag names, alphabetical."""
        tags = {}
        for row in sql("SELECT entry_tag.entry, tag.name FROM entry_tag JOIN tag ON tag.id=entry_tag.tag ORDER BY tag.name"):
            tags.setdefault(row["entry"], []).append(row["name"])
        return tags

    def attach_labels(rows):
        """Give ledger rows (dicts) their ``tags`` (names) and ``notes`` (the note written on it, or "")."""
        tags = tag_map()
        notes = {r["entry"]: r["note"] for r in sql("SELECT entry, note FROM entry_note")}
        for row in rows:
            ledger = row.get("source", "Ledger") == "Ledger"
            row["tags"] = tags.get(row["id"], []) if ledger else []
            row["notes"] = notes.get(row["id"], "") if ledger else ""
        return rows

    def split_map():
        """Entry id -> its parts (category, amount, note) in order, for every split transaction."""
        parts = {}
        for row in sql("SELECT entry, category, amount, note FROM entry_split ORDER BY entry, part"):
            parts.setdefault(row["entry"], []).append(dict(category=row["category"], amount=row["amount"], note=row["note"]))
        return parts

    def scale_parts(amounts, total):
        """``amounts`` shrunk or grown in proportion to add up to ``total`` exactly, in whole cents."""
        whole = sum(amounts)
        if not whole or whole == total:
            return list(amounts)
        out = [int(a * total / whole) for a in amounts]
        out[-1] += total - sum(out)
        return out

    def expand_splits(rows):
        """A split transaction becomes one row per part, each with its own category and amount, so every
        total that adds up categories counts each part where it belongs. Each part keeps the transaction's
        id; ``part`` numbers them and ``split`` says how many there are."""
        splits = split_map()
        if not splits:
            return rows
        out = []
        for row in rows:
            parts = splits.get(row["id"]) if row["source"] == "Ledger" and not row.get("outside") else None
            if not parts:
                out.append(row)
                continue
            # An FSA reimbursement can lower the amount that counts; the parts shrink in proportion.
            amounts = scale_parts([p["amount"] for p in parts], row["amount"])
            for i, (part, amount) in enumerate(zip(parts, amounts)):
                if amount:
                    out.append(dict(row, category=part["category"], amount=amount, note=part["note"],
                                    part=i, split=len(parts)))
        return out

    def match_receipts():
        """Link confirmed, unmatched receipts to a ledger charge of the same amount posted
        0–7 days after the purchase. Only unambiguous matches are linked automatically."""
        linked = 0
        pending = list(sql("""SELECT id,purchased,total,category FROM receipt
                              WHERE entry IS NULL AND status='confirmed' AND total IS NOT NULL
                              AND purchased IS NOT NULL"""))
        for receipt in pending:
            start = date.fromisoformat(receipt["purchased"])
            candidates = list(sql(
                """SELECT entry.id, entry.posted, entry.category FROM entry
                   LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
                   LEFT JOIN receipt ON receipt.entry=entry.id
                   WHERE excluded_entry.entry IS NULL AND receipt.id IS NULL AND entry.amount=?
                   AND entry.posted BETWEEN ? AND ? ORDER BY entry.posted""",
                (-receipt["total"], (start - timedelta(days=1)).isoformat(),
                 (start + timedelta(days=7)).isoformat())))
            if not candidates:
                continue
            distance = lambda row: abs((date.fromisoformat(row["posted"]) - start).days)
            best = min(distance(row) for row in candidates)
            closest = [row for row in candidates if distance(row) == best]
            if len(closest) != 1:
                continue
            link_receipt(receipt, closest[0])
            linked += 1
        return linked

    def carry_project(receipt_id, entry_id):
        """A project chosen on the receipt moves to its bank transaction once they're linked."""
        row = sql("SELECT project FROM receipt_project WHERE receipt=?", (receipt_id,)).fetchone()
        if row:
            if not sql("SELECT entry FROM project_item WHERE entry=?", (entry_id,)).fetchone():
                sql("INSERT INTO project_item VALUES (?, ?)", (entry_id, row["project"]))
            sql("DELETE FROM receipt_project WHERE receipt=?", (receipt_id,))

    def receipt_project_id(receipt):
        if receipt["entry"]:
            row = sql("SELECT project FROM project_item WHERE entry=?", (receipt["entry"],)).fetchone()
        else:
            row = sql("SELECT project FROM receipt_project WHERE receipt=?", (receipt["id"],)).fetchone()
        return row["project"] if row else None

    def tag_receipt_project(receipt, project_id):
        """Tag the receipt (or its transaction, once linked) with a project; an empty choice removes the tag."""
        if receipt["entry"]:
            if project_id:
                sql("""INSERT INTO project_item VALUES (?, ?) ON CONFLICT (entry)
                       DO UPDATE SET project=excluded.project""", (receipt["entry"], project_id))
            else:
                sql("DELETE FROM project_item WHERE entry=?", (receipt["entry"],))
        elif project_id:
            sql("""INSERT INTO receipt_project VALUES (?, ?) ON CONFLICT (receipt)
                   DO UPDATE SET project=excluded.project""", (receipt["id"], project_id))
        else:
            sql("DELETE FROM receipt_project WHERE receipt=?", (receipt["id"],))

    def link_receipt(receipt, entry):
        sql("UPDATE receipt SET entry=? WHERE id=?", (entry["id"], receipt["id"]))
        carry_project(receipt["id"], entry["id"])
        if receipt["category"] != "Uncategorized":
            sql("UPDATE entry SET category=? WHERE id=? AND id NOT IN (SELECT entry FROM entry_split)",
                (receipt["category"], entry["id"]))

    # ------------------------------------------------------------------ receipts
    def get_receipt(receipt_id):
        row = sql("SELECT * FROM receipt WHERE id=?", (receipt_id,)).fetchone()
        if not row:
            abort(404)
        return row

    def store_receipt(upload, owner):
        payload = upload.stream.read(receipt_ocr.MAX_RECEIPT + 1)
        if not payload:
            raise ValueError("Choose a receipt photo or PDF.")
        content, mime = receipt_ocr.normalize(payload)
        original = None
        if mime == "image/jpeg":  # crop to the paper and even out the light, like a scanner app
            tidied = receipt_ocr.tidy(content)
            if tidied:
                original, content = content, tidied
        fields, engine, error = receipt_ocr.read_receipt(content, mime, household_rules(), engines=ai_engines())
        receipt_id = uuid4().hex
        confident = bool(fields.get("total") and fields.get("purchased") and fields.get("is_receipt", True))
        filename = re.sub(r"[^A-Za-z0-9._ -]", "", upload.filename or "receipt")[:120] or "receipt"
        sql("""INSERT INTO receipt (id, uploaded, actor, owner, filename, mime, merchant, purchased, total,
               tax, category, payment, items, ocr_text, engine, status) VALUES
               (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (receipt_id, datetime.now().astimezone().isoformat(), g.user["username"], owner, filename, mime,
             fields.get("merchant") or "", fields.get("purchased"), fields.get("total"), fields.get("tax"),
             fields.get("category") or "Uncategorized", fields.get("payment") or "",
             json.dumps(fields.get("items") or []), fields.get("text") or "", engine,
             "confirmed" if confident else "review"))
        sql("INSERT INTO receipt_file VALUES (?, ?)", (receipt_id, content))
        if original:
            sql("INSERT INTO receipt_original VALUES (?, ?)", (receipt_id, original))
        audit("Receipt uploaded", f"{engine} · {fields.get('merchant') or filename}")
        return receipt_id, fields, error, confident

    def owner_value(raw):
        if raw not in ("0", "1", "2"):
            raise ValueError("Choose an owner.")
        return int(raw)

    @app.route("/receipts", methods=["GET", "POST"])
    def receipts():
        if request.method == "POST":
            uploads = [u for u in request.files.getlist("file") if u and u.filename]
            if not uploads:
                flash("Choose a receipt photo or PDF.", "error")
                return redirect(url_for("receipts"))
            if len(uploads) > 5:
                flash("Upload at most five receipts at a time.", "error")
                return redirect(url_for("receipts"))
            created = []
            for upload in uploads:
                try:
                    owner = owner_value(request.form.get("owner", str(g.user["slot"] or 0)))
                    receipt_id, fields, error, confident = store_receipt(upload, owner)
                    fsa = request.form.get("benefit")
                    if fsa and any(b["id"] == fsa for b in open_benefits()):
                        if add_benefit_item(fsa, "receipt", receipt_id):
                            item = sql("SELECT id FROM benefit_item WHERE kind='receipt' AND ref=?", (receipt_id,)).fetchone()
                            check_claim(item["id"])
                        session["last_benefit"] = fsa
                    elif "benefit" in request.form:
                        session.pop("last_benefit", None)
                    trip = request.form.get("report")
                    if trip and sql("SELECT id FROM expense_report WHERE id=? AND status='open'", (trip,)).fetchone():
                        sql("INSERT INTO expense_item (kind, ref, report) VALUES ('receipt', ?, ?)", (receipt_id, trip))
                        session["last_trip"] = trip
                    elif "report" in request.form:
                        session.pop("last_trip", None)
                    chosen = request.form.get("project")
                    if chosen and any(p["id"] == chosen and p["status"] != "done" for p in project_choices()):
                        tag_receipt_project(dict(id=receipt_id, entry=None), chosen)
                        session["last_project"] = chosen
                    elif "project" in request.form:
                        session.pop("last_project", None)
                    matched = match_receipts()
                    db().commit()
                    created.append(receipt_id)
                    if error:
                        flash(error, "error")
                    elif confident:
                        message = (f"Read {fields.get('merchant') or 'receipt'}: "
                                   f"{money(fields['total'])} · {fields.get('category')}")
                        flash(message + (" · matched to a bank transaction" if matched else ""), "success")
                    else:
                        flash("Receipt saved. Check the amount and date.", "success")
                except ValueError as exc:
                    db().rollback()
                    flash(f"{upload.filename}: {exc}", "error")
            if len(created) == 1:
                return redirect(url_for("receipt_page", receipt_id=created[0]))
            return redirect(url_for("receipts"))
        status = request.args.get("status", "")
        query, params = "SELECT * FROM receipt", []
        if status in ("review", "confirmed"):
            query += " WHERE status=?"
            params.append(status)
        page = max(1, min(100000, request.args.get("page", 1, type=int)))
        rows = list(sql(query + " ORDER BY COALESCE(purchased, uploaded) DESC, uploaded DESC LIMIT 51 OFFSET ?",
                        (*params, (page - 1) * 50)))
        counts = {row["status"]: row["n"] for row in sql("SELECT status, COUNT(*) AS n FROM receipt GROUP BY status")}
        return show("receipts.html", benefits_open=open_benefits(), receipts=rows[:50], more=len(rows) > 50, page=page, status=status,
                    counts=counts, engine=engine_name())

    def engine_name():
        engines = ai_engines()
        if engines:
            return engines[0][0]
        return "Tesseract" if receipt_ocr.tesseract_enabled() else None

    def open_trips():
        return list(sql("SELECT id, name, starts, ends FROM expense_report WHERE status='open' ORDER BY starts DESC"))

    @app.get("/receipts/capture")
    def receipt_capture():
        return show("capture.html", engine=engine_name(), trips=open_trips(), benefits_open=open_benefits(),
                    projects_open=[p for p in project_choices() if p["status"] != "done"],
                    project_choice=request.args.get("project") or session.get("last_project"),
                    benefit_choice=request.args.get("benefit") or session.get("last_benefit"),
                    trip=request.args.get("report") or session.get("last_trip"))

    @app.get("/receipts/<receipt_id>")
    def receipt_page(receipt_id):
        receipt = get_receipt(receipt_id)
        linked = None
        candidates = []
        if receipt["entry"]:
            linked = sql("""SELECT entry.*, account.name AS account_name FROM entry JOIN account
                            ON entry.account=account.id WHERE entry.id=?""", (receipt["entry"],)).fetchone()
        elif receipt["total"] and receipt["purchased"]:
            start = date.fromisoformat(receipt["purchased"])
            low, high = -int(receipt["total"] * 1.25) - 100, -int(receipt["total"] * 0.8) + 100
            candidates = list(sql(
                """SELECT entry.*, account.name AS account_name FROM entry JOIN account ON entry.account=account.id
                   LEFT JOIN receipt ON receipt.entry=entry.id
                   LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
                   WHERE receipt.id IS NULL AND excluded_entry.entry IS NULL
                   AND entry.amount BETWEEN ? AND ? AND entry.posted BETWEEN ? AND ?
                   ORDER BY ABS(entry.amount + ?), entry.posted LIMIT 8""",
                (low, high, (start - timedelta(days=3)).isoformat(), (start + timedelta(days=10)).isoformat(),
                 receipt["total"])))
        accounts = list(sql("SELECT id,name,opened FROM account ORDER BY name"))
        trip_row = sql("""SELECT expense_report.id, expense_report.name FROM expense_item
                          JOIN expense_report ON expense_item.report=expense_report.id
                          WHERE (expense_item.kind='receipt' AND expense_item.ref=?)
                          OR (expense_item.kind='entry' AND expense_item.ref=?)""",
                       (receipt_id, receipt["entry"] or "")).fetchone()
        return show("receipt.html", receipt=receipt, items=json.loads(receipt["items"] or "[]"),
                    trips=open_trips(), trip=trip_row, benefits_open=open_benefits(),
                    benefit_row=sql("""SELECT benefit_item.status, benefit_item.amount, benefit_account.id, benefit_account.name
                                       FROM benefit_item JOIN benefit_account ON benefit_item.account=benefit_account.id
                                       WHERE (benefit_item.kind='receipt' AND benefit_item.ref=?)
                                       OR (benefit_item.kind='entry' AND benefit_item.ref=?)""",
                                    (receipt_id, receipt["entry"] or "")).fetchone(),
                    linked=linked, candidates=candidates, accounts=accounts,
                    project_list=project_choices(), project_tag=receipt_project_id(receipt),
                    has_original=bool(sql("SELECT receipt FROM receipt_original WHERE receipt=?", (receipt_id,)).fetchone()),
                    categories=[c for c in CATEGORIES if c != "Transfer"])

    @app.get("/receipts/<receipt_id>/original")
    def receipt_original_file(receipt_id):
        get_receipt(receipt_id)
        row = sql("SELECT content FROM receipt_original WHERE receipt=?", (receipt_id,)).fetchone() or abort(404)
        return send_file(io.BytesIO(bytes(row["content"])), mimetype="image/jpeg", download_name="original.jpg")

    @app.post("/receipts/<receipt_id>/photo")
    def receipt_photo(receipt_id):
        """Switch between the cleaned-up photo and the one as taken."""
        receipt = get_receipt(receipt_id)

        def save():
            current = sql("SELECT content FROM receipt_file WHERE receipt=?", (receipt_id,)).fetchone()
            original = sql("SELECT content FROM receipt_original WHERE receipt=?", (receipt_id,)).fetchone()
            if request.form.get("use") == "original":
                if not original:
                    raise ValueError("This receipt has only the photo as taken.")
                sql("UPDATE receipt_file SET content=? WHERE receipt=?", (original["content"], receipt_id))
                sql("DELETE FROM receipt_original WHERE receipt=?", (receipt_id,))
                audit("Receipt photo", f"Original photo · {receipt['merchant'] or receipt['filename']}")
                flash("Now showing the photo as you took it.", "success")
                return
            if original or not current or receipt["mime"] != "image/jpeg":
                raise ValueError("This photo can't be cleaned up.")
            tidied = receipt_ocr.tidy(bytes(current["content"]))
            if not tidied:
                raise ValueError("Couldn't find the edges of the receipt, so the photo was kept as it is. "
                                 "A darker background behind the receipt helps.")
            sql("INSERT INTO receipt_original VALUES (?, ?)", (receipt_id, current["content"]))
            sql("UPDATE receipt_file SET content=? WHERE receipt=?", (tidied, receipt_id))
            audit("Receipt photo", f"Cleaned up · {receipt['merchant'] or receipt['filename']}")
            flash("Photo cropped and cleaned up. The original is kept.", "success")

        return mutation(save, "receipt_page", receipt_id=receipt_id)

    @app.post("/receipts/<receipt_id>/project")
    def receipt_project(receipt_id):
        receipt = get_receipt(receipt_id)

        def save():
            chosen = request.form.get("project", "")
            project = get_project(chosen) if chosen else None
            tag_receipt_project(receipt, chosen or None)
            audit("Project updated", f"{project['name'] if project else 'Removed'} · receipt {receipt['merchant'][:60]}",
                  None)
            flash(f"Added to {project['name']}." if project else "Removed from the project.", "success")

        return mutation(save, "receipt_page", receipt_id=receipt_id)

    @app.get("/receipts/<receipt_id>/file")
    def receipt_file(receipt_id):
        receipt = get_receipt(receipt_id)
        row = sql("SELECT content FROM receipt_file WHERE receipt=?", (receipt_id,)).fetchone()
        if not row:
            abort(404)
        pdf = receipt["mime"] == "application/pdf"
        return send_file(io.BytesIO(bytes(row["content"])), mimetype=receipt["mime"], as_attachment=pdf,
                         download_name=("receipt.pdf" if pdf else "receipt.jpg"))

    @app.post("/receipts/<receipt_id>")
    def save_receipt(receipt_id):
        receipt = get_receipt(receipt_id)

        def save():
            form = request.form
            merchant = label(form.get("merchant", ""), 120)
            purchased = day(form.get("purchased", ""))
            if purchased > date.today().isoformat():
                raise ValueError("The purchase date cannot be in the future.")
            total = cents(form.get("total", ""))
            if total <= 0:
                raise ValueError("Enter the receipt total as a positive amount. Use a negative ledger entry for refunds.")
            tax = cents(form["tax"]) if form.get("tax", "").strip() else None
            category = form.get("category")
            if category not in CATEGORIES:
                raise ValueError("Choose a category.")
            notes = form.get("notes", "").strip()[:1000]
            sql("""UPDATE receipt SET merchant=?, purchased=?, total=?, tax=?, category=?, owner=?, notes=?,
                   status='confirmed' WHERE id=?""",
                (merchant, purchased, total, tax, category, owner_value(form.get("owner")), notes, receipt_id))
            if receipt["entry"]:
                sql("UPDATE entry SET category=? WHERE id=? AND id NOT IN (SELECT entry FROM entry_split)",
                    (category, receipt["entry"]))
            if form.get("remember"):
                pattern = re.sub(r"\s*(#|store|no\.?)\s*[0-9-]+.*$", "", merchant, flags=re.I).strip()[:80]
                if len(pattern) >= 3:
                    sql("""INSERT INTO category_rule VALUES (?, ?, ?) ON CONFLICT (pattern)
                           DO UPDATE SET category=excluded.category""", (uuid4().hex, pattern.casefold(), category))
            matched = match_receipts() if not receipt["entry"] else 0
            audit("Receipt saved", f"{merchant} · {money(total)} · {category}")
            flash("Receipt saved." + (" Matched to a bank transaction." if matched else ""), "success")

        return mutation(save, "receipt_page", receipt_id=receipt_id)

    @app.post("/receipts/<receipt_id>/link")
    def link_receipt_route(receipt_id):
        receipt = get_receipt(receipt_id)

        def save():
            entry_id = request.form.get("entry", "")
            if entry_id == "":
                sql("UPDATE receipt SET entry=NULL WHERE id=?", (receipt_id,))
                audit("Receipt unlinked", receipt["merchant"])
                return
            entry = sql("""SELECT entry.* FROM entry LEFT JOIN receipt ON receipt.entry=entry.id
                           WHERE entry.id=? AND receipt.id IS NULL""", (entry_id,)).fetchone()
            if not entry:
                raise ValueError("That transaction is already linked to another receipt.")
            link_receipt(receipt, entry)
            audit("Receipt linked", receipt["merchant"], entry["account"])
            flash("Receipt linked to the transaction.", "success")

        return mutation(save, "receipt_page", receipt_id=receipt_id)

    @app.post("/receipts/<receipt_id>/record")
    def record_receipt(receipt_id):
        receipt = get_receipt(receipt_id)

        def save():
            if receipt["entry"] or not receipt["total"] or not receipt["purchased"]:
                raise ValueError("Save a total and date first. Linked receipts are already in the ledger.")
            account = get_account(request.form.get("account", ""))
            ledger_fields(account, receipt["purchased"], -receipt["total"])
            entry_id = uuid4().hex
            sql("INSERT INTO entry VALUES (?, ?, ?, ?, ?, ?)",
                (entry_id, account["id"], receipt["purchased"], receipt["merchant"] or "Receipt",
                 -receipt["total"], receipt["category"]))
            sql("UPDATE receipt SET entry=?, status='confirmed' WHERE id=?", (entry_id, receipt_id))
            carry_project(receipt_id, entry_id)
            audit("Receipt recorded", receipt["merchant"], account["id"])
            flash(f"Recorded in {account['name']}.", "success")

        return mutation(save, "receipt_page", receipt_id=receipt_id)

    @app.post("/receipts/<receipt_id>/rescan")
    def rescan_receipt(receipt_id):
        receipt = get_receipt(receipt_id)

        def save():
            row = sql("SELECT content FROM receipt_file WHERE receipt=?", (receipt_id,)).fetchone()
            fields, engine, error = receipt_ocr.read_receipt(bytes(row["content"]), receipt["mime"], household_rules(),
                                                             engines=ai_engines())
            if error or engine == "Manual":
                raise ValueError(error or "No OCR engine is configured.")
            sql("""UPDATE receipt SET merchant=?, purchased=?, total=?, tax=?, category=?, payment=?, items=?,
                   ocr_text=?, engine=? WHERE id=?""",
                (fields.get("merchant") or receipt["merchant"], fields.get("purchased") or receipt["purchased"],
                 fields.get("total") or receipt["total"], fields.get("tax"), fields.get("category"),
                 fields.get("payment") or "", json.dumps(fields.get("items") or []), fields.get("text") or "",
                 engine, receipt_id))
            audit("Receipt rescanned", engine)
            flash(f"Receipt read again with {engine}.", "success")

        return mutation(save, "receipt_page", receipt_id=receipt_id)

    @app.post("/receipts/<receipt_id>/delete")
    def delete_receipt(receipt_id):
        receipt = get_receipt(receipt_id)
        sql("DELETE FROM receipt_file WHERE receipt=?", (receipt_id,))
        sql("DELETE FROM receipt_project WHERE receipt=?", (receipt_id,))
        sql("DELETE FROM receipt_original WHERE receipt=?", (receipt_id,))
        sql("DELETE FROM receipt WHERE id=?", (receipt_id,))
        audit("Receipt deleted", receipt["merchant"] or receipt["filename"])
        db().commit()
        flash("Receipt deleted. Its ledger transaction, if any, was kept.", "success")
        return redirect(url_for("receipts"))

    # ------------------------------------------------------------------ reports
    def report_csv(rows):
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["Date", "Description", "Category", "Account", "Owner", "Amount", "Source", "Has receipt", "Tags", "Note"])
        owners = owner_labels()
        for row in rows:
            note = " · ".join(n for n in (row.get("notes"), row.get("note")) if n)  # its note, and a split part's
            writer.writerow([row["posted"], row["memo"], row["category"], row["account_name"],
                             owners.get(row["owner"], ""), f"{Decimal(row['amount']) / 100:.2f}",
                             row["source"], "yes" if row["receipt"] else "", ", ".join(row.get("tags") or ()), note])
        return out.getvalue()

    def report_title(start, end, chosen, account, search, include_funds, tag=None):
        """What a report covers, in words, for the printout and the email."""
        parts = [f"tagged {tag['name']}"] if tag else []
        scope = requested_scope()
        if scope != "all":
            parts.append(owner_labels().get(g.user["slot"] if scope == "mine" else 3 - g.user["slot"], "") + "'s accounts")
        if account:
            parts.append(get_account(account)["name"])
        if chosen:
            parts.append(", ".join(chosen))
        if search:
            parts.append(f"matching “{search}”")
        if include_funds:
            parts.append("including money from funds")
        return fmt_period(start, end), parts

    def report_recipients():
        """Household members with an email address saved under My account."""
        return list(sql("""SELECT app_user.id, app_user.name, mail_preference.email FROM app_user
                           JOIN mail_preference ON mail_preference.user_id=app_user.id
                           WHERE app_user.active=1 AND mail_preference.email<>'' ORDER BY app_user.name"""))

    @app.route("/reports", methods=["GET", "POST"])
    def reports():
        args = request.args
        preset = args.get("preset", "")
        try:
            if preset == "all":
                earliest = sql("""SELECT MIN(d) AS d FROM (SELECT MIN(posted) AS d FROM entry
                                  UNION ALL SELECT MIN(purchased) AS d FROM receipt) dates""").fetchone()["d"]
                start, end = earliest or date.today().isoformat(), date.today().isoformat()
            elif preset:
                start, end = preset_range(preset)
            elif args.get("q", "").strip() and (args.get("range") == "all" or (not args.get("start") and not args.get("end"))):
                # The quick search looks through everything, not just this month.
                earliest = sql("""SELECT MIN(d) AS d FROM (SELECT MIN(posted) AS d FROM entry
                                  UNION ALL SELECT MIN(purchased) AS d FROM receipt) dates""").fetchone()["d"]
                start, end = earliest or date.today().isoformat(), date.today().isoformat()
            else:
                default_start, default_end = preset_range("month")
                start = day(args.get("start") or default_start)
                end = day(args.get("end") or default_end)
        except ValueError:
            start, end = preset_range("month")
            flash("Dates must be YYYY-MM-DD.", "error")
        if start > end:
            start, end = end, start
        chosen = [c for c in args.getlist("category") if c in CATEGORIES or c == OUTSIDE]
        account = args.get("account") or None
        if account:
            get_account(account)
        default_group = "merchant" if len(chosen) == 1 else "category"
        group = args.get("group") if args.get("group") in ("category", "month", "merchant", "account") else default_group
        clause, params = scope_clause()
        include_funds = args.get("funds") == "1"
        rows = activity_rows(start, end, owner=params[0] if params else None, account=account, include_funds=include_funds)
        if chosen:
            rows = [r for r in rows if r["category"] in chosen]
        tag_list = [dict(r) for r in sql("SELECT id, name FROM tag ORDER BY name")]
        tag = next((t for t in tag_list if t["id"] == args.get("tag")), None)
        if tag:
            rows = [r for r in rows if tag["name"] in r.get("tags", ())]
        search = args.get("q", "").strip()[:60]
        if search:
            names = merchant_names()
            rows = [r for r in rows if matches_search(r, search, names)]
        # Uncategorized money coming in is far more likely a payment or deposit than a refund.
        spend_rows = [r for r in rows if is_spending(r)]
        spending = -sum(r["amount"] for r in spend_rows)
        income = sum(r["amount"] for r in rows if r["category"] == "Income")
        key = {
            "category": lambda r: r["category"],
            "month": lambda r: r["posted"][:7],
            "merchant": lambda r: merchant_key(r["memo"]),
            "account": lambda r: r["account_name"],
        }[group]
        groups = {}
        for row in spend_rows:
            bucket = groups.setdefault(key(row), {"name": key(row), "total": 0, "count": 0})
            bucket["total"] -= row["amount"]
            bucket["count"] += 1
        ordered = sorted(groups.values(), key=(lambda b: b["name"]) if group == "month" else (lambda b: -b["total"]))
        if args.get("format") == "csv" and request.method == "GET":
            response = app.response_class(report_csv(rows), mimetype="text/csv")
            response.headers["Content-Disposition"] = f'attachment; filename="spending-{start}-to-{end}.csv"'
            return response
        days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
        by_month = {}
        for row in spend_rows:
            by_month[row["posted"][:7]] = by_month.get(row["posted"][:7], 0) - row["amount"]
        months, cursor = [], date.fromisoformat(start).replace(day=1)
        while cursor.isoformat()[:7] <= end[:7]:
            months.append((cursor.strftime("%b %y" if start[:4] != end[:4] else "%b"), by_month.get(cursor.isoformat()[:7], 0)))
            cursor = (cursor + timedelta(days=32)).replace(day=1)
        by_category = {}
        for row in spend_rows:
            by_category[row["category"]] = by_category.get(row["category"], 0) - row["amount"]
        period, covers = report_title(start, end, chosen, account, search, include_funds, tag)
        query = "&".join(part for part in request.query_string.decode().split("&")
                         if part and not part.startswith("format="))
        if request.method == "POST":  # email this report, with every transaction attached as a spreadsheet
            def send():
                person = next((r for r in report_recipients() if r["id"] == request.form.get("to")), None)
                if not person:
                    raise ValueError("Choose who to send it to. People need an email address under My account.")
                subject = f"Household Finance report: {period}"
                body = [subject, *covers, "", f"Spent: {money(spending)}", f"Income: {money(income)}",
                        f"Transactions: {len(rows)}", "", f"By {group}:"]
                body += [f"  {b['name']}: {money(b['total'])}" for b in ordered[:15]]
                body += ["", "Every transaction is in the attached spreadsheet.", app_link("/reports?" + query)]
                try:
                    send_mail(person["email"], subject, "\n".join(body),
                              html=render_template("email/report.html", period=period, covers=covers, spending=spending,
                                                   income=income, count=len(rows), group=group, groups=ordered[:15],
                                                   more=max(0, len(ordered) - 15), name=person["name"],
                                                   sender=g.user["name"], link=app_link, report_path="/reports?" + query),
                              attachments=[(f"spending-{start}-to-{end}.csv", report_csv(rows).encode(), "text/csv")])
                except mailer.MailError as exc:
                    raise ValueError(str(exc)) from exc
                audit("Report emailed", f"{period} to {person['name']}")
                flash(f"Report sent to {person['name']} ({person['email']}).", "success")

            try:
                send()
                db().commit()
            except ValueError as exc:
                db().rollback()
                flash(str(exc), "error")
            return redirect(url_for("reports") + ("?" + query if query else ""))
        # A range the person chose (dates or a preset), which the search box then stays within.
        picked = bool(preset or (args.get("start") and args.get("range") != "all"))
        context = dict(trend=columns(months) if len(months) > 1 else None, search=search, picked=picked,
                       include_funds=include_funds, funds_paid=funds_paid(start, end, params[0] if params else None),
                       chart=donut(list(by_category.items())), start=start, end=end, chosen=chosen, account=account, group=group,
                       rows=rows[:1000], truncated=len(rows) > 1000, count=len(rows), spending=spending,
                       income=income, groups=ordered, group_max=max((b["total"] for b in ordered), default=1) or 1,
                       per_day=spending // days if days else 0, days=days, categories=(*CATEGORIES, OUTSIDE),
                       accounts=list(sql("SELECT id,name FROM account ORDER BY name")), query=query,
                       period=period, covers=covers, tag_list=tag_list, tag=tag)
        if args.get("format") == "print":
            return show("report_print.html", printed=date.today().strftime("%b %-d, %Y"), **dict(context, rows=rows[:3000],
                        truncated=len(rows) > 3000))
        mail = mail_config()
        return show("reports.html", can_email=bool(mail and mail["enabled"]), email_to=report_recipients(), **context)

    @app.get("/reports/compare")
    def compare_months():
        """Two months side by side: totals, every category, and the merchants that changed most."""
        today = date.today()
        this_month = today.replace(day=1)
        earliest = sql("SELECT MIN(posted) AS d FROM entry").fetchone()["d"]
        year_back = add_months(this_month, -12)
        first_month = min(date.fromisoformat(earliest).replace(day=1), year_back) if earliest else year_back
        choices, cursor = [], this_month
        while cursor >= first_month and len(choices) < 36:
            choices.append((cursor.isoformat()[:7], cursor.strftime("%B %Y") + (" (so far)" if cursor == this_month else "")))
            cursor = (cursor - timedelta(days=1)).replace(day=1)
        valid = {key for key, _ in choices}
        last_month = (this_month - timedelta(days=1)).replace(day=1)
        default_a = last_month if last_month.isoformat()[:7] in valid else this_month
        default_b = (default_a - timedelta(days=1)).replace(day=1)
        a_key = request.args.get("a") if request.args.get("a") in valid else default_a.isoformat()[:7]
        b_key = request.args.get("b") if request.args.get("b") in valid else default_b.isoformat()[:7]
        full = request.args.get("full") == "1"
        clause, params = scope_clause()
        owner = params[0] if params else None

        def month(key, cut_day=None):
            first, last = month_range(key)
            if last > today:
                last = today
            partial = last < month_range(key)[1]
            if cut_day:
                last = min(last, first.replace(day=min(cut_day, month_range(key)[1].day)))
                partial = True
            rows = month_rows(first.isoformat(), last.isoformat(), owner=owner)
            spend = [r for r in rows if is_spending(r)]
            cats, shops = {}, {}
            for r in spend:
                cats[r["category"]] = cats.get(r["category"], 0) - r["amount"]
                name = merchant_key(r["memo"])
                shops[name] = shops.get(name, 0) - r["amount"]
            return dict(key=key, first=first.isoformat(), last=last.isoformat(), partial=partial,
                        label=first.strftime("%B %Y"), short=first.strftime("%b"),
                        through=f"{first:%b} {first.day}–{last.day}" if partial else None,
                        spent=-sum(r["amount"] for r in spend), count=len(spend),
                        income=sum(r["amount"] for r in rows if r["category"] == "Income"), ahead=paid_ahead(rows),
                        categories=cats, merchants=shops)

        a = month(a_key)
        # A month still in progress is compared with the same days of the other month, unless asked otherwise.
        cut = int(a["last"][8:]) if a["partial"] and b_key != a_key and not full else None
        b = month(b_key, cut)
        if a["short"] == b["short"]:
            a["short"], b["short"] = a["key"], b["key"]
        top = max([*a["categories"].values(), *b["categories"].values(), 1])
        categories = sorted(
            (dict(name=c, a=a["categories"].get(c, 0), b=b["categories"].get(c, 0),
                  change=a["categories"].get(c, 0) - b["categories"].get(c, 0))
             for c in set(a["categories"]) | set(b["categories"])),
            key=lambda r: (-max(r["a"], r["b"]), r["name"]))
        merchants = sorted(
            (dict(name=m, a=a["merchants"].get(m, 0), b=b["merchants"].get(m, 0),
                  change=a["merchants"].get(m, 0) - b["merchants"].get(m, 0))
             for m in set(a["merchants"]) | set(b["merchants"])),
            key=lambda r: -abs(r["change"]))
        merchants = [m for m in merchants if abs(m["change"]) >= 100][:10]
        return show("compare.html", a=a, b=b, choices=choices, categories=categories, merchants=merchants,
                    top=top, change=a["spent"] - b["spent"], cut=cut, full=full,
                    in_progress=a_key == this_month.isoformat()[:7] and b_key != a_key)

    # ------------------------------------------------------------------ transfers to accounts not in the app
    def outside_groups(months=6):
        """Unmatched transfers from the last ``months`` months, grouped by merchant, newest first."""
        start = (date.today() - timedelta(days=round(months * 30.44))).isoformat()
        unmatched = unmatched_transfers(start, date.today().isoformat())
        rules, owners = transfer_rules(), owner_labels()
        groups = {}
        if unmatched:
            marks = ",".join("?" * len(unmatched))
            for row in sql(f"""SELECT entry.id, entry.posted, entry.memo, entry.amount, account.name AS account_name,
                                      account.owner FROM entry JOIN account ON account.id=entry.account
                               WHERE entry.id IN ({marks}) ORDER BY entry.posted DESC""", tuple(unmatched)):
                merchant = unmatched[row["id"]]
                group = groups.setdefault(merchant, dict(merchant=merchant, total=0, count=0, latest=row["posted"],
                                                         memo=row["memo"], accounts=set(), people=set(),
                                                         decided=merchant in rules, spending=rules.get(merchant, True)))
                group["total"] -= row["amount"]
                group["count"] += 1
                group["accounts"].add(row["account_name"])
                group["people"].add(owners.get(row["owner"], ""))
        return sorted(groups.values(), key=lambda g_: (g_["decided"], -g_["total"]))

    @app.route("/transfers", methods=["GET", "POST"])
    def transfers():
        if request.method == "POST":
            def save():
                merchant = request.form.get("merchant", "").strip()[:120]
                choice = request.form.get("spending")
                if not merchant or choice not in ("0", "1"):
                    abort(400)
                sql("""INSERT INTO transfer_rule VALUES (?, ?, ?) ON CONFLICT (merchant)
                       DO UPDATE SET spending=excluded.spending, updated=excluded.updated""",
                    (merchant, int(choice), datetime.now(timezone.utc).isoformat()))
                audit("Transfer rule saved", f"{merchant}: {'counts as spending' if choice == '1' else 'not spending'}")
                flash(f"{merchant}: {'counted as spending' if choice == '1' else 'not counted as spending'}.", "success")

            return mutation(save, "transfers")
        return show("transfers.html", groups=outside_groups(), match_days=MATCH_DAYS, outside=OUTSIDE)

    # ------------------------------------------------------------------ category rules
    @app.route("/rules", methods=["GET", "POST"])
    def rules():
        if request.method == "POST":
            def save():
                pattern = label(request.form.get("pattern", ""), 80).casefold()
                category = request.form.get("category")
                if category not in CATEGORIES or len(pattern) < 2:
                    raise ValueError("Enter at least two characters and choose a category.")
                sql("""INSERT INTO category_rule VALUES (?, ?, ?) ON CONFLICT (pattern)
                       DO UPDATE SET category=excluded.category""", (uuid4().hex, pattern, category))
                audit("Category rule saved", f"{pattern} → {category}")
                flash("Rule saved. Use “Apply rules” to update existing uncategorized transactions.", "success")

            return mutation(save, "rules")
        uncategorized = list(sql("""SELECT memo, COUNT(*) AS n, SUM(amount) AS total FROM entry
                                    WHERE category='Uncategorized' GROUP BY memo ORDER BY n DESC, memo LIMIT 25"""))
        return show("rules.html", rules=list(sql("SELECT * FROM category_rule ORDER BY pattern")),
                    categories=CATEGORIES, uncategorized=uncategorized)

    @app.post("/rules/<rule_id>/delete")
    def delete_rule(rule_id):
        sql("DELETE FROM category_rule WHERE id=?", (rule_id,))
        audit("Category rule deleted", rule_id[:8])
        db().commit()
        return redirect(url_for("rules"))

    @app.post("/rules/apply")
    def apply_rules():
        rules_list = household_rules()
        changed = 0
        for row in list(sql("SELECT id, memo FROM entry WHERE category='Uncategorized'")):
            category = guess_category(row["memo"], rules_list)
            if category:
                changed += sql("UPDATE entry SET category=? WHERE id=?", (category, row["id"])).rowcount
        audit("Category rules applied", f"{changed} transactions categorized")
        db().commit()
        flash(f"{changed} uncategorized transactions were categorized.", "success")
        return redirect(url_for("rules"))

    # ------------------------------------------------------------------ bank connections
    def access_url(connection):
        return cipher.decrypt(connection["secret"].encode()).decode()

    @app.route("/connections", methods=["GET", "POST"])
    def connections():
        if request.method == "POST":
            def save():
                token = request.form.get("token", "").strip()
                if not token or len(token) > 2000:
                    raise ValueError("Paste the setup token from SimpleFIN.")
                url = simplefin.claim(token)
                connection_id = uuid4().hex
                sql("INSERT INTO bank_connection VALUES (?, ?, ?, ?, ?, NULL, '')",
                    (connection_id, "SimpleFIN", simplefin.describe_access(url),
                     cipher.encrypt(url.encode()).decode(), datetime.now(timezone.utc).isoformat()))
                db().commit()  # keep the claimed token even if the first fetch fails
                discover(sql("SELECT * FROM bank_connection WHERE id=?", (connection_id,)).fetchone())
                audit("Bank connected", "SimpleFIN")
                flash("Connected. Link each bank account below, then sync.", "success")

            return mutation(save, "connections")
        rows = []
        for connection in sql("SELECT * FROM bank_connection ORDER BY created"):
            links = list(sql("""SELECT bank_link.*, account.name AS account_name, account.kind AS account_kind,
                                       account.owner AS account_owner FROM bank_link
                                LEFT JOIN account ON bank_link.account=account.id
                                WHERE connection=? ORDER BY remote_org, remote_name""", (connection["id"],)))
            rows.append((connection, [dict(link, ledger=None) for link in links]))
        names = {}
        for _, links in rows:
            for link in links:
                if link["account"]:
                    names[link["remote_name"]] = names.get(link["remote_name"], 0) + 1
        for _, links in rows:
            for link in links:
                if link["account"] and link["balance_date"]:
                    acct = get_account(link["account"])
                    link["ledger"] = balance(acct, link["balance_date"])
                link["kind_choice"] = link["account_kind"] or guess_kind(link)
                link["owner_choice"] = link["account_owner"] if link["account"] else 0
                # The same card can arrive through two institutions (e.g. Amazon and Synchrony).
                link["twin"] = bool(link["account"]) and names.get(link["remote_name"], 0) > 1
        return show("connections.html", connections=rows, link_form=LINK_FORM,
                    accounts=list(sql("SELECT id,name FROM account ORDER BY name")),
                    stale=stale_banks(), gaps=missing_transactions(), simplefin_site=simplefin_site())

    def guess_kind(link):
        words = f"{link['remote_name']} {link['remote_org']}".casefold()
        if (link["balance"] or 0) < 0 or any(w in words for w in ("card", "credit", "visa", "mastercard", "amex")):
            return "Credit card"
        if "saving" in words:
            return "Savings"
        return "Checking"

    def discover(connection):
        accounts, errors = simplefin.fetch(access_url(connection), date.today() - timedelta(days=7))
        for remote in accounts:
            sql("""INSERT INTO bank_link (connection, remote, remote_name, remote_org, balance, balance_date)
                   VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (connection, remote) DO UPDATE SET
                   remote_name=excluded.remote_name, remote_org=excluded.remote_org,
                   balance=excluded.balance, balance_date=excluded.balance_date""",
                (connection["id"], remote["id"], remote["name"], remote["org"], remote["balance"],
                 remote["balance_date"]))
        if accounts:  # an empty answer may be an outage, so never forget accounts on one
            # Unlinked accounts the bank no longer reports (e.g. removed on SimpleFIN) drop off the Banks page.
            reported = [remote["id"] for remote in accounts]
            sql(f"""DELETE FROM bank_link WHERE connection=? AND account IS NULL
                    AND remote NOT IN ({",".join("?" * len(reported))})""", (connection["id"], *reported))
        return errors

    LINK_FORM = "links-3"  # bump when the Banks page form changes, so an outdated open page can't save

    @app.post("/connections/<connection_id>/link")
    def link_accounts(connection_id):
        connection = sql("SELECT * FROM bank_connection WHERE id=?", (connection_id,)).fetchone() or abort(404)

        def save():
            if request.form.get("form") != LINK_FORM:
                raise ValueError("This page was out of date (the app was updated after you opened it), so nothing "
                                 "was saved. Reload the page and make your changes again.")
            history = request.form.get("history", "90")
            days = int(history) if history in ("30", "90", "180", "365", "730") else 90
            links = list(sql("SELECT * FROM bank_link WHERE connection=?", (connection_id,)))
            fresh = {}
            for link in links:
                choice = request.form.get(f"account-{link['remote']}", "")
                if choice == "new":
                    kind = request.form.get(f"kind-{link['remote']}")
                    if kind not in KINDS:
                        raise ValueError("Choose an account type for each new account.")
                    owner = owner_value(request.form.get(f"owner-{link['remote']}", "0"))
                    name = label(request.form.get(f"name-{link['remote']}", "") or link["remote_name"], 120)
                    fresh[link["remote"]] = (kind, owner, link, name)
                elif choice == "":
                    sql("UPDATE bank_link SET account=NULL WHERE connection=? AND remote=?", (connection_id, link["remote"]))
                else:
                    account = get_account(choice)
                    sql("UPDATE bank_link SET account=? WHERE connection=? AND remote=?",
                        (choice, connection_id, link["remote"]))
                    if choice == link["account"]:
                        kind = request.form.get(f"kind-{link['remote']}", account["kind"])
                        owner = owner_value(request.form.get(f"owner-{link['remote']}", str(account["owner"])))
                        if kind not in KINDS:
                            raise ValueError("Choose an account type for each account.")
                        name = label(request.form.get(f"name-{link['remote']}", "") or account["name"], 120)
                        if (kind, owner, name) != (account["kind"], account["owner"], account["name"]):
                            sql("UPDATE account SET kind=?, owner=?, name=? WHERE id=?", (kind, owner, name, choice))
                            audit("Account updated", f"{name} · {kind} · {owner_labels()[owner]}", choice)
            if fresh:
                start = date.today() - timedelta(days=days)
                remote_accounts, _ = simplefin.fetch(access_url(connection), start)
                by_id = {a["id"]: a for a in remote_accounts}
                for remote_id, (kind, owner, link, name) in fresh.items():
                    remote = by_id.get(remote_id)
                    if not remote or remote["balance"] is None:
                        raise ValueError(f"SimpleFIN did not return {link['remote_name']}. Try again later.")
                    txns = [t for t in remote["transactions"] if t[1] <= date.today().isoformat()]
                    opened = (date.fromisoformat(min(t[1] for t in txns)) - timedelta(days=1)).isoformat() \
                        if txns else (date.fromisoformat(remote["balance_date"]) - timedelta(days=1)).isoformat()
                    opening = remote["balance"] - sum(t[3] for t in txns if t[1] <= remote["balance_date"])
                    account_id = uuid4().hex
                    institution = next((i for i in INSTITUTIONS if i.casefold() in remote["org"].casefold()), "Other")
                    sql("INSERT INTO account VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (account_id, name, institution, kind, owner, opening, opened))
                    sql("UPDATE bank_link SET account=? WHERE connection=? AND remote=?",
                        (account_id, connection_id, remote_id))
                    audit("Account created", f"{kind} from SimpleFIN", account_id)
            db().commit()
            result = sync_connection(sql("SELECT * FROM bank_connection WHERE id=?", (connection_id,)).fetchone(),
                                     g.user["username"], days=days)
            flash(result, "success")

        return mutation(save, "connections")

    def save_pending(account_id, remote):
        """Keep the bank's latest pending items and available balance for display only;
        they never count in balances, reports or budgets until they post."""
        pending = remote.get("pending") or []
        sql("DELETE FROM pending_entry WHERE account=?", (account_id,))
        for txn_id, seen, memo, amount in pending:
            sql("INSERT INTO pending_entry VALUES (?, ?, ?, ?, ?) ON CONFLICT (account,id) DO NOTHING",
                (account_id, txn_id, seen, memo, amount))
        sql("""INSERT INTO bank_available VALUES (?, ?, ?, ?, ?) ON CONFLICT (account) DO UPDATE SET
               available=excluded.available, pending_total=excluded.pending_total,
               pending_count=excluded.pending_count, as_of=excluded.as_of""",
            (account_id, remote.get("available"), sum(item[3] for item in pending), len(pending),
             remote.get("refreshed") or datetime.now(timezone.utc).isoformat()))

    STALE_BANK_HOURS = 30  # SimpleFIN refreshes about once a day; past this its daily refresh was missed

    def stale_banks(now=None):
        """Banks whose data SimpleFIN hasn't refreshed in over STALE_BANK_HOURS, oldest first, as
        dicts (org, accounts, as_of, hours). Syncing can't fix this; the connection has to be
        refreshed on the SimpleFIN website."""
        now = now or datetime.now(timezone.utc)
        banks = {}
        for row in sql("""SELECT bank_link.remote_org AS org, account.name AS name, bank_available.as_of AS as_of
                          FROM bank_available JOIN bank_link ON bank_link.account=bank_available.account
                          JOIN account ON account.id=bank_available.account ORDER BY account.name"""):
            try:
                when = datetime.fromisoformat(row["as_of"])
            except (TypeError, ValueError):
                continue
            when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
            hours = int((now - when).total_seconds() // 3600)
            if hours < STALE_BANK_HOURS:
                continue
            bank = banks.setdefault(row["org"], dict(org=row["org"], accounts=[], as_of=when, hours=hours))
            bank["accounts"].append(row["name"])
            if when < bank["as_of"]:
                bank["as_of"], bank["hours"] = when, hours
        return sorted(banks.values(), key=lambda b: b["as_of"])

    GAP_KINDS = ("Checking", "Savings", "Credit card")
    GAP_DAYS = 7  # banks can take a few days to post, so a shorter gap isn't a problem yet

    def missing_transactions(today=None):
        """Linked checking, savings and card accounts whose bank balance changed after their newest
        transaction, with nothing to explain it, as dicts (account, name, org, since, first, last,
        changed). An account nobody uses keeps the same balance, so it never shows up here.
        Loans and investments change value without transactions, so they're skipped."""
        today = today or date.today()
        found = []
        for row in sql(f"""SELECT account.id AS id, account.name AS name, bank_link.remote_org AS org,
                                  (SELECT MAX(posted) FROM entry WHERE entry.account=account.id) AS newest
                           FROM bank_link JOIN account ON account.id=bank_link.account
                           WHERE account.kind IN ({",".join("?" * len(GAP_KINDS))}) ORDER BY account.name""",
                       GAP_KINDS):
            seen = [(r["ending"], r["observed"]) for r in sql(
                "SELECT ending, observed FROM statement WHERE account=? AND ending>? AND ending<=? ORDER BY ending",
                (row["id"], row["newest"] or "", today.isoformat()))]
            if len({observed for _, observed in seen}) < 2:
                continue
            since = row["newest"] or seen[0][0]
            changed = next(ending for ending, observed in seen if observed != seen[0][1])
            if (today - date.fromisoformat(since)).days < GAP_DAYS:
                continue
            found.append(dict(account=row["id"], name=row["name"], org=row["org"], since=since,
                              first=seen[0][1], last=seen[-1][1], changed=changed, has_any=bool(row["newest"])))
        return found

    def simplefin_site():
        """The SimpleFIN website where connections are fixed, from the connection's host."""
        row = sql("SELECT label FROM bank_connection WHERE provider='SimpleFIN' ORDER BY created LIMIT 1").fetchone()
        host = (row["label"] if row else "") or "beta-bridge.simplefin.org"
        return f"https://{host}/" if "." in host and "/" not in host else "https://beta-bridge.simplefin.org/"

    def forget_unlinked_pending():
        linked = "SELECT account FROM bank_link WHERE account IS NOT NULL"
        sql(f"DELETE FROM pending_entry WHERE account NOT IN ({linked})")
        sql(f"DELETE FROM bank_available WHERE account NOT IN ({linked})")

    def sync_connection(connection, actor, days=None):
        links = {row["remote"]: row for row in sql(
            "SELECT * FROM bank_link WHERE connection=? AND account IS NOT NULL", (connection["id"],))}
        if not links:
            return "No bank accounts are linked yet."
        if days:
            start = date.today() - timedelta(days=days)
        elif connection["last_sync"]:
            start = date.fromisoformat(connection["last_sync"][:10]) - timedelta(days=10)
        else:
            start = date.today() - timedelta(days=90)
        try:
            remote_accounts, errors = simplefin.fetch(access_url(connection), start)
        except simplefin.SimpleFINError as exc:
            sql("UPDATE bank_connection SET last_status=? WHERE id=?", (str(exc), connection["id"]))
            db().commit()
            raise
        added = 0
        for remote in remote_accounts:
            link = links.get(remote["id"])
            if not link:
                continue
            account = get_account(link["account"])
            rows = [(posted, memo, amount, "simplefin:" + txn_id)
                    for txn_id, posted, memo, amount in remote["transactions"]]
            inserted, _ = insert_rows(account, rows, strict=False, skip_out_of_range=True)
            added += inserted
            sql("UPDATE bank_link SET balance=?, balance_date=?, remote_name=? WHERE connection=? AND remote=?",
                (remote["balance"], remote["balance_date"], remote["name"], connection["id"], remote["id"]))
            if remote["balance"] is not None and account["opened"] <= remote["balance_date"] <= date.today().isoformat():
                sql("""INSERT INTO statement VALUES (?, ?, ?) ON CONFLICT (account,ending)
                       DO UPDATE SET observed=excluded.observed""", (account["id"], remote["balance_date"], remote["balance"]))
            save_pending(account["id"], remote)
            audit("Bank sync", f"{inserted} added", account["id"], actor=actor)
        forget_unlinked_pending()
        matched = match_receipts()
        settle_bills(actor)
        db().commit()
        refresh_suggestions()
        status = f"{added} new transactions" + (f" · {matched} receipts matched" if matched else "")
        if errors:
            status += " · Bank messages: " + "; ".join(errors)[:400]
        sql("UPDATE bank_connection SET last_sync=?, last_status=? WHERE id=?",
            (datetime.now(timezone.utc).isoformat(), status, connection["id"]))
        db().commit()
        return status

    def backfill_connection(connection, actor, days=365):
        """Pull the oldest history SimpleFIN has and extend each linked account back to it.

        The opening balance moves back with the start date, so every balance from the old
        start date onward stays exactly the same."""
        links = {row["remote"]: row for row in sql(
            "SELECT * FROM bank_link WHERE connection=? AND account IS NOT NULL", (connection["id"],))}
        if not links:
            return "No bank accounts are linked yet."
        remote_accounts, errors = simplefin.fetch(access_url(connection), date.today() - timedelta(days=days))
        notes = []
        for remote in remote_accounts:
            link = links.get(remote["id"])
            if not link:
                continue
            account = get_account(link["account"])
            older = [(posted, memo, amount, "simplefin:" + txn_id)
                     for txn_id, posted, memo, amount in remote["transactions"]
                     if posted <= account["opened"] and amount]
            if not older:
                continue
            opened = (date.fromisoformat(min(row[0] for row in older)) - timedelta(days=1)).isoformat()
            opening = account["opening"] - sum(row[2] for row in older)
            sql("UPDATE account SET opening=?, opened=? WHERE id=?", (opening, opened, account["id"]))
            inserted, _ = insert_rows(get_account(account["id"]), older, strict=False, skip_out_of_range=True)
            first = date.fromisoformat(opened) + timedelta(days=1)
            audit("History extended", f"{inserted} older transactions back to {first.isoformat()}; "
                  f"start {account['opened']} → {opened}, opening {account['opening']} → {opening}",
                  account["id"], actor=actor)
            notes.append(f"{account['name']}: {inserted} from {first.strftime('%b %-d, %Y')}")
        if not notes:
            db().commit()
            starts = sorted({(date.fromisoformat(get_account(l["account"])["opened"]) + timedelta(days=1))
                             for l in links.values()})
            since = f" Your accounts already go back to {starts[0].strftime('%b %-d, %Y')}." if starts else ""
            return "Nothing older was available: you already have everything SimpleFIN has." + since
        matched = match_receipts()
        settle_bills(actor)
        db().commit()
        refresh_suggestions()
        status = "Older history added · " + " · ".join(notes)
        if matched:
            status += f" · {matched} receipts matched"
        if errors:
            status += " · Bank messages: " + "; ".join(errors)[:300]
        return status

    @app.post("/connections/<connection_id>/backfill")
    def backfill_now(connection_id):
        connection = sql("SELECT * FROM bank_connection WHERE id=?", (connection_id,)).fetchone() or abort(404)
        try:
            flash(backfill_connection(connection, g.user["username"]), "success")
        except simplefin.SimpleFINError as exc:
            db().rollback()
            flash(str(exc), "error")
        return redirect(url_for("connections"))

    @app.post("/connections/<connection_id>/sync")
    def sync_now(connection_id):
        connection = sql("SELECT * FROM bank_connection WHERE id=?", (connection_id,)).fetchone() or abort(404)
        try:
            discover(connection)
            db().commit()
            flash(sync_connection(connection, g.user["username"]), "success")
        except simplefin.SimpleFINError as exc:
            db().rollback()
            flash(str(exc), "error")
        return redirect(url_for("connections"))

    @app.post("/connections/<connection_id>/delete")
    def delete_connection(connection_id):
        sql("DELETE FROM bank_link WHERE connection=?", (connection_id,))
        sql("DELETE FROM bank_connection WHERE id=?", (connection_id,))
        forget_unlinked_pending()
        audit("Bank disconnected", "SimpleFIN")
        db().commit()
        flash("Connection removed. Imported transactions and accounts were kept. "
              "Also revoke the token on the SimpleFIN website.", "success")
        return redirect(url_for("connections"))

    @app.cli.command("sync")
    def sync_cli():
        """Sync every bank connection (run from cron)."""
        apply_zone()
        failures = 0
        for connection in list(sql("SELECT * FROM bank_connection")):
            try:
                discover(connection)
                click.echo(f"{connection['label']}: {sync_connection(connection, 'scheduled sync')}")
                for bank in stale_banks():
                    click.echo(f"  {bank['org']}: SimpleFIN data is {bank['hours']} hours old "
                               f"(last from the bank {bank['as_of']:%Y-%m-%d %H:%M} UTC). Refresh it on the SimpleFIN website.")
                for gap in missing_transactions():
                    click.echo(f"  {gap['name']} ({gap['org']}): balance changed since {gap['since']} "
                               "but no transactions came through.")
            except (simplefin.SimpleFINError, ValueError) as exc:
                db().rollback()
                failures += 1
                click.echo(f"{connection['label']}: {exc}", err=True)
        if failures:
            raise SystemExit(1)

    # ------------------------------------------------------------------ installable app
    @app.get("/manifest.webmanifest")
    def manifest():
        response = send_file(Path(__file__).with_name("static") / "manifest.webmanifest",
                             mimetype="application/manifest+json")
        return response

    @app.get("/sw.js")
    def service_worker():
        response = send_file(Path(__file__).with_name("static") / "sw.js", mimetype="text/javascript")
        response.headers["Service-Worker-Allowed"] = "/"
        return response

    # ------------------------------------------------------------------ budgets
    def is_spending(row):
        # Uncategorized money coming in is far more likely a payment or deposit than a refund.
        return row["category"] not in NON_SPENDING and not (row["category"] == "Uncategorized" and row["amount"] > 0)

    def month_range(raw=None):
        try:
            first = date.fromisoformat((raw or "") + "-01") if raw else date.today().replace(day=1)
        except ValueError:
            first = date.today().replace(day=1)
        last = (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        return first, last

    def budget_rows(first, last, owner=None):
        spent = {}
        for row in activity_rows(first.isoformat(), last.isoformat(), owner=owner):
            if is_spending(row):
                spent[row["category"]] = spent.get(row["category"], 0) - row["amount"]
        rows = []
        budgets = list(sql("SELECT * FROM budget ORDER BY category"))
        carried = rollover_carry(budgets, first, owner)
        for budget in budgets:
            used = max(0, spent.get(budget["category"], 0))
            carry = carried.get(budget["category"])
            available = budget["amount"] + (carry or 0)
            info = budget_status(used, max(available, 0), date.today(), first, last)
            if available <= 0:  # earlier months used up this month's budget and more
                info.update(share=1.0 if used else 0, percent=100 if used else 0, left=available - used,
                            status="over" if used or available < 0 else "ok", ahead=bool(used))
            rows.append(dict(info, category=budget["category"], base=budget["amount"],
                             rollover=carry is not None, carry=carry or 0))
        order = {"over": 0, "close": 1, "ok": 2}
        rows.sort(key=lambda r: (order[r["status"]], -r["share"]))
        budgeted = {r["category"] for r in rows}
        unbudgeted = sum(v for k, v in spent.items() if k not in budgeted and v > 0)
        return rows, unbudgeted, spent

    def expected_income(first, last, today=None):
        """Income for the month from ``first`` to ``last``: what has come in so far plus the paychecks expected
        after today (money categorized Income that arrives on a schedule). Returns (total, received, paychecks)."""
        today = today or date.today()
        received = 0
        if first <= today:
            received = sum(r["amount"] for r in activity_rows(first.isoformat(), min(last, today).isoformat())
                           if r["category"] == "Income")
        paychecks = []
        if last > today:
            for item in balance_outlook(days=(last - today).days, today=today):
                for step in item["steps"]:
                    if step.get("category") == "Income" and step["amount"] > 0 and step["day"] > today.isoformat() \
                            and step["day"] >= first.isoformat():
                        paychecks.append(dict(day=step["day"], name=step["name"], amount=step["amount"],
                                              account=item["account"]["name"]))
        paychecks.sort(key=lambda p: p["day"])
        return received + sum(p["amount"] for p in paychecks), received, paychecks

    def bill_categories():
        """Bill id -> the category of its most recent payment, when one is linked."""
        found = {}
        for row in sql("""SELECT bill_payment.bill, entry.category FROM bill_payment JOIN entry ON entry.id=bill_payment.entry
                          ORDER BY entry.posted"""):
            found[row["bill"]] = row["category"]
        return found

    PLAN_LOOKBACK = 3  # months of history for the spending that has no budget

    def month_plan_numbers(first):
        """Everything the monthly plan needs for the month starting ``first``."""
        last = add_months(first, 1) - timedelta(days=1)
        today = date.today()
        month = first.isoformat()[:7]
        override = sql("SELECT * FROM month_plan WHERE month=?", (month,)).fetchone()
        expected, received, paychecks = expected_income(first, last, today)
        if not received and not paychecks:  # nothing on a schedule yet: the recent average
            start, end = full_months(PLAN_LOOKBACK)
            income_rows = [r["amount"] for r in activity_rows(start, end) if r["category"] == "Income"]
            expected = sum(income_rows) // PLAN_LOOKBACK
        income = override["income"] if override else expected

        budgets = {b["category"]: b["amount"] for b in sql("SELECT * FROM budget ORDER BY category")}
        categories = bill_categories()
        anchors = {r["bill"]: r["day"] for r in sql("SELECT bill, day FROM bill_anchor")}
        monthly, set_aside, covered = [], [], []
        for bill in sql("SELECT * FROM bill WHERE active=1 ORDER BY name"):
            category = categories.get(bill["id"])
            months = MONTHS_PER.get(bill["cadence"], 1)
            due = bill["due"]
            while due < first.isoformat():  # the first due date on or after the month starts
                due = next_due(due, anchors.get(bill["id"], date.fromisoformat(bill["due"]).day), bill["cadence"])
            line = dict(name=bill["name"], amount=-(-bill["amount"] // months), full=bill["amount"], cadence=bill["cadence"],
                        category=category, due=due, due_now=due <= last.isoformat(), source="Bill")
            if category in budgets:
                covered.append(line)
            elif months > 1:
                set_aside.append(line)
            else:
                monthly.append(line)
        bill_names = {b["name"].casefold() for b in sql("SELECT name FROM bill WHERE active=1")}
        for charge in recurring_charges():
            if not charge["active"] or charge["state"] is not None or charge["name"].casefold() in bill_names:
                continue
            line = dict(name=charge["name"], amount=charge["monthly"], full=None, cadence=charge.get("cadence"),
                        category=charge["category"], due=None, due_now=False, source="Regular charge")
            (covered if charge["category"] in budgets else monthly).append(line)
        monthly.sort(key=lambda l: -l["amount"])
        set_aside.sort(key=lambda l: l["due"])

        # Everyday spending outside the budgets and outside the bills and charges above, on average.
        start, end = full_months(PLAN_LOOKBACK)
        outside = sum(-r["amount"] for r in activity_rows(start, end)
                      if is_spending(r) and r["category"] not in budgets and r["category"] not in (OUTSIDE, "Transfer"))
        fixed_outside = sum(l["amount"] for l in monthly) + sum(l["amount"] for l in set_aside)
        other = max(0, outside // PLAN_LOOKBACK - fixed_outside)
        other = other // 1000 * 1000  # it's an estimate: round down to $10

        goals = [g for g in goals_with_progress() if not g["done"]]
        dated = [g for g in goals if g["monthly"]]
        undated = [g for g in goals if not g["monthly"]]
        totals = dict(bills=sum(l["amount"] for l in monthly), set_aside=sum(l["amount"] for l in set_aside),
                      budgets=sum(budgets.values()), goals=sum(g["monthly"] for g in dated), other=other)
        planned = sum(totals.values())
        return dict(month=month, first=first, last=last, income=income, expected=expected, received=received,
                    paychecks=paychecks, override=override, monthly=monthly, set_aside=set_aside, covered=covered,
                    budgets=budgets, goals=dated, undated=undated, totals=totals, planned=planned,
                    left=income - planned, lookback=PLAN_LOOKBACK)

    @app.route("/budgets/plan", methods=["GET", "POST"])
    def month_plan():
        this_month = date.today().replace(day=1)
        choices = {"this": this_month, "next": add_months(this_month, 1)}
        which = request.values.get("month") if request.values.get("month") in choices else "this"
        first = choices[which]
        if request.method == "POST":
            month = first.isoformat()[:7]
            raw = request.form.get("income", "").strip()
            if request.form.get("action") == "clear" or not raw:
                sql("DELETE FROM month_plan WHERE month=?", (month,))
                audit("Monthly plan income reset", month)
                flash("Back to the paychecks the app expects.", "success")
            else:
                try:
                    income = cents(raw)
                    if income < 0:
                        raise ValueError
                except ValueError:
                    flash("Enter the income as an amount, for example 6,500.", "error")
                    return redirect(url_for("month_plan", month=which))
                sql("""INSERT INTO month_plan VALUES (?, ?, ?, ?) ON CONFLICT (month) DO UPDATE SET
                       income=excluded.income, updated=excluded.updated, updated_by=excluded.updated_by""",
                    (month, income, datetime.now(timezone.utc).isoformat(), g.user["name"]))
                audit("Monthly plan income set", f"{month} · {money(income)}")
                flash("Expected income saved for this month.", "success")
            db().commit()
            return redirect(url_for("month_plan", month=which))
        return show("month_plan.html", plan=month_plan_numbers(first), which=which,
                    month_names={k: v.strftime("%B") for k, v in choices.items()})

    ROLLOVER_MONTHS = 24  # how far back a rollover keeps counting

    def rollover_carry(budgets, first, owner=None):
        """Category -> what carries into the month starting ``first`` for budgets set to roll over: each full
        month since rollover was turned on adds what was left of its budget, or takes away what went past it.
        Uses each budget's amount today for the earlier months too. Budgets that don't roll over are left out."""
        since = {r["category"]: r["since"] for r in sql("SELECT category, since FROM budget_rollover")}
        amounts = {b["category"]: b["amount"] for b in budgets if b["category"] in since}
        if not amounts:
            return {}
        earliest = add_months(first, -ROLLOVER_MONTHS).isoformat()[:7]
        start = max(earliest, min(since[c] for c in amounts))
        carry = {c: 0 for c in amounts}
        if start >= first.isoformat()[:7]:
            return carry
        spent = {}
        for row in activity_rows(f"{start}-01", (first - timedelta(days=1)).isoformat(), owner=owner):
            if row["category"] in amounts and is_spending(row):
                key = (row["category"], row["posted"][:7])
                spent[key] = spent.get(key, 0) - row["amount"]
        month = date.fromisoformat(f"{start}-01")
        while month < first:
            label = month.isoformat()[:7]
            for category, amount in amounts.items():
                if label >= max(since[category], earliest):
                    carry[category] += amount - max(0, spent.get((category, label), 0))
            month = add_months(month, 1)
        return carry

    @app.route("/budgets", methods=["GET", "POST"])
    def budgets():
        if request.method == "POST":
            def save():
                category = request.form.get("category")
                if category not in CATEGORIES or category in NON_SPENDING:
                    raise ValueError("Choose a spending category.")
                amount = cents(request.form.get("amount", ""))
                if amount <= 0:
                    raise ValueError("Enter a monthly amount above zero.")
                sql("""INSERT INTO budget VALUES (?, ?) ON CONFLICT (category)
                       DO UPDATE SET amount=excluded.amount""", (category, amount))
                audit("Budget set", f"{category} · {money(amount)} a month")
                note = ""
                if request.form.get("rollover_shown"):  # only forms with the checkbox change it
                    on = bool(sql("SELECT 1 FROM budget_rollover WHERE category=?", (category,)).fetchone())
                    if request.form.get("rollover") and not on:
                        sql("INSERT INTO budget_rollover VALUES (?, ?)", (category, date.today().isoformat()[:7]))
                        audit("Budget rollover on", category)
                        note = " What's left at the end of this month carries into the next."
                    elif not request.form.get("rollover") and on:
                        sql("DELETE FROM budget_rollover WHERE category=?", (category,))
                        audit("Budget rollover off", category)
                        note = " Each month now starts fresh."
                flash(f"{category} budget set to {money(amount)} a month.{note}", "success")

            return mutation(save, "budgets", month=request.args.get("month"))
        first, last = month_range(request.args.get("month"))
        clause, params = scope_clause()
        rows, unbudgeted, spent = budget_rows(first, last, owner=params[0] if params else None)
        # Suggestions: average monthly spending over the three full months before this one.
        history_start = (first - timedelta(days=1)).replace(day=1)
        for _ in range(2):
            history_start = (history_start - timedelta(days=1)).replace(day=1)
        history = {}
        for row in activity_rows(history_start.isoformat(), (first - timedelta(days=1)).isoformat()):
            if is_spending(row):
                history[row["category"]] = history.get(row["category"], 0) - row["amount"]
        suggest = {k: -(-v // 3 // 1000) * 1000 for k, v in history.items() if v > 0}
        budgeted = {r["category"] for r in rows}
        candidates = sorted(((c, suggest.get(c, 0), spent.get(c, 0)) for c in CATEGORIES
                             if c not in NON_SPENDING and c not in budgeted),
                            key=lambda item: (-item[1], item[0]))
        total = sum(r["amount"] for r in rows)
        total_spent = sum(r["spent"] for r in rows)
        prev = (first - timedelta(days=1)).strftime("%Y-%m")
        nxt = (last + timedelta(days=1)).strftime("%Y-%m")
        return show("budgets.html", rows=rows, unbudgeted=unbudgeted, candidates=candidates, suggest=suggest,
                    month=first.strftime("%Y-%m"), month_label=first.strftime("%B %Y"), prev=prev,
                    next=nxt if last < date.today() else None, total=total, total_spent=total_spent,
                    overall=budget_status(total_spent, total, date.today(), first, last) if total else None)

    @app.post("/budgets/delete")
    def delete_budget():
        category = request.form.get("category", "")
        if sql("DELETE FROM budget WHERE category=?", (category,)).rowcount:
            audit("Budget removed", category)
        sql("DELETE FROM budget_rollover WHERE category=?", (category,))
        db().commit()
        return redirect(url_for("budgets"))

    # ------------------------------------------------------------------ recurring charges
    def with_payees(bills):
        """Add what identifies each bill's payee. A bill named after its merchant ("Hulu") is known by its
        name alone, and ``strict`` says a payment from another merchant can't be it. A bill with a name of its
        own ("Rent") is known by the merchants of payments already matched to it (``payees``); before the
        first payment any merchant of the right amount will do."""
        if not bills:
            return bills
        since = (date.today() - timedelta(days=400)).isoformat()
        merchants, paid = {}, {}
        for account in {b["account"] for b in bills}:
            merchants[account] = {merchant_key(r["memo"]) for r in sql(
                "SELECT DISTINCT memo FROM entry WHERE account=? AND amount<0 AND posted>=?", (account, since))}
        marks = ",".join("?" * len(bills))
        for row in sql(f"""SELECT bill_payment.bill, entry.memo FROM bill_payment JOIN entry ON entry.id=bill_payment.entry
                          WHERE bill_payment.bill IN ({marks})""", [b["id"] for b in bills]):
            paid.setdefault(row["bill"], set()).add(merchant_key(row["memo"]))
        for bill in bills:
            own = name_words(bill["name"])
            named = any(own & name_words(m) for m in merchants[bill["account"]])
            bill["payees"] = set() if named else paid.get(bill["id"], set())
            bill["strict"] = named or bool(bill["payees"])
        return bills

    def recurring_charges():
        since = (date.today() - timedelta(days=400)).isoformat()
        entries = [dict(row) for row in sql(
            """SELECT entry.posted, entry.memo, entry.amount, entry.category, entry.account FROM entry
               LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
               WHERE excluded_entry.entry IS NULL AND entry.posted>=?""", (since,))]
        states = {row["key"]: dict(row) for row in sql("SELECT * FROM recurring_state")}
        names = {row["id"]: row["name"] for row in sql("SELECT id,name FROM account")}
        bills_now = with_payees([dict(b) for b in sql("SELECT id, account, amount, name FROM bill WHERE active=1")])
        found = detect_recurring(entries)
        for item in found:
            item["state"] = states.get(item["key"], {}).get("state")
            item["account_name"] = names.get(item["account"], "")
            # A bill you already set up by hand counts as tracking this charge.
            if item["state"] is None and any(bill_covers(b, item["account"], item["name"], item["last"]) for b in bills_now):
                item["state"] = "tracked"
        return found

    @app.get("/recurring")
    def recurring():
        found = recurring_charges()
        active = [r for r in found if r["active"] and r["state"] != "dismissed"]
        linked = {row["match_key"] for row in sql("SELECT match_key FROM subscription WHERE match_key IS NOT NULL")}
        return show("recurring.html", active=active, linked=linked,
                    stopped=[r for r in found if not r["active"] and r["state"] != "dismissed"],
                    dismissed=[r for r in found if r["state"] == "dismissed"],
                    monthly=sum(r["monthly"] for r in active), yearly=sum(r["yearly"] for r in active))

    @app.post("/recurring/<action>")
    def recurring_action(action):
        key = request.form.get("key", "")
        back = request.form.get("next") if request.form.get("next") in ("inbox", "recurring") else "recurring"

        def save():
            item = next((r for r in recurring_charges() if r["key"] == key), None)
            if not item or action not in ("track", "dismiss", "restore"):
                abort(404)
            now = datetime.now(timezone.utc).isoformat()
            if action == "restore":
                sql("DELETE FROM recurring_state WHERE key=?", (key,))
                return
            bill_id = None
            if action == "track":
                if not item["bill_cadence"]:
                    raise ValueError("Only monthly, quarterly and yearly charges can be tracked as bills.")
                bill_id = create_bill(get_account(item["account"]), label(item["name"], 120), item["last"],
                                      item["next_date"], item["bill_cadence"])
                flash(f"{item['name']} added to Bills, next due {item['next_date']}.", "success")
            sql("""INSERT INTO recurring_state VALUES (?, ?, ?, ?) ON CONFLICT (key)
                   DO UPDATE SET state=excluded.state, bill=excluded.bill, updated=excluded.updated""",
                (key, "tracked" if action == "track" else "dismissed", bill_id, now))
            audit("Recurring charge " + ("tracked" if action == "track" else "dismissed"), item["name"])

        return mutation(save, back)

    # ------------------------------------------------------------------ subscriptions
    SUB_STATUS = {"keep": "Keeping", "review": "Thinking about it", "cancel": "Plan to cancel", "cancelled": "Cancelled"}

    def subscription_rows(today=None, charges_found=None):
        """Saved subscriptions with their current amount, next charge, trial and cancellation check."""
        today = today or date.today()
        subs = [dict(row) for row in sql("SELECT * FROM subscription ORDER BY name")]
        if not subs:
            return []
        found = {r["key"]: r for r in (charges_found if charges_found is not None else recurring_charges())}
        keys = {s["match_key"] for s in subs if s["match_key"]}
        history = {}
        if keys:
            since = (today - timedelta(days=800)).isoformat()
            for row in sql("""SELECT entry.posted, entry.memo, entry.amount FROM entry
                              LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
                              WHERE excluded_entry.entry IS NULL AND entry.amount<0 AND entry.posted>=?""", (since,)):
                key = merchant_key(row["memo"]).casefold()
                if key in keys:
                    history.setdefault(key, []).append((row["posted"], -row["amount"]))
        people, stale = owner_labels(), (today - timedelta(days=180)).isoformat()
        for sub in subs:
            item = found.get(sub["match_key"]) if sub["match_key"] else None
            charges = sorted(history.get(sub["match_key"], []))
            sub["charge"] = item
            sub["last_charge"] = charges[-1][0] if charges else None
            sub["increase"] = item["increase"] if item and item["active"] else None
            sub["current"] = item["typical"] if item and item["varies"] else (charges[-1][1] if charges else sub["amount"])
            per_year = SUB_CADENCES[sub["cadence"]]
            sub["yearly"] = round(sub["current"] * per_year)
            sub["monthly"] = round(sub["current"] * per_year / 12)
            sub["owner_name"] = people.get(sub["owner"], "Joint")
            sub["status_name"] = SUB_STATUS[sub["status"]]
            sub["trial"] = sub["trial_ends"] if sub["trial_ends"] and sub["trial_ends"] >= today.isoformat() else None
            nxt = None
            if sub["status"] != "cancelled":
                if sub["trial"]:
                    nxt = date.fromisoformat(sub["trial"])
                elif sub["renews"]:
                    nxt = sub_upcoming(sub["renews"], sub["cadence"], today)
                elif charges:
                    nxt = sub_upcoming(sub_step(date.fromisoformat(charges[-1][0]), sub["cadence"]).isoformat(),
                                       sub["cadence"], today)
            sub["next"] = nxt.isoformat() if nxt else None
            sub["days_to_next"] = (nxt - today).days if nxt else None
            sub["check"] = (cancel_check(sub["cancelled_on"], sub["cadence"], charges, today)
                            if sub["status"] == "cancelled" and sub["cancelled_on"] else None)
            sub["stale"] = sub["status"] in ("keep", "review") and sub["reviewed"][:10] < stale
        return subs

    def subscription_reminders(subs, today=None):
        """Things worth a heads-up: trials ending, yearly renewals, plans to cancel and charges after cancelling."""
        today = today or date.today()
        skip, out = dismissed("subscription"), []
        for sub in subs:
            if sub["status"] == "cancelled":
                check = sub["check"]
                if check and check["state"] == "charged":
                    out.append(dict(sub=sub, kind="charged", date=check["date"], key=f"{sub['id']}:charged:{check['date']}"))
                continue
            days = sub["days_to_next"]
            if sub["trial"] and days is not None and days <= 5:
                out.append(dict(sub=sub, kind="trial", date=sub["trial"], key=f"{sub['id']}:trial:{sub['trial']}"))
            elif days is not None and days <= 14 and (sub["status"] == "cancel" or sub["cadence"] in ("Quarterly", "Yearly")):
                out.append(dict(sub=sub, kind="cancel" if sub["status"] == "cancel" else "renewal", date=sub["next"],
                                key=f"{sub['id']}:renewal:{sub['next']}"))
        return [r for r in out if r["key"] not in skip]

    def subscription_fields(form, existing=None):
        name = label(form.get("name", ""), 120)
        if not name:
            raise ValueError("Give the subscription a name.")
        try:
            amount = cents(form.get("amount", ""))
        except ValueError:
            raise ValueError("Enter the amount it charges, like 15.49.")
        if amount < 0:
            raise ValueError("Enter the amount it charges, like 15.49.")
        cadence = form.get("cadence")
        if cadence not in SUB_CADENCES:
            raise ValueError("Choose how often it charges.")
        status = form.get("status") or (existing or {}).get("status") or "keep"
        if status not in SUB_STATUS:
            raise ValueError("Choose what you want to do with it.")
        dates = {}
        for field in ("renews", "trial_ends", "cancelled_on"):
            raw = (form.get(field) or "").strip()
            if raw:
                try:
                    date.fromisoformat(raw)
                except ValueError:
                    raise ValueError("Use dates from the date picker.")
            dates[field] = raw or None
        url = (form.get("cancel_url") or "").strip()[:500]
        if url and not re.match(r"https?://[^\s<>\"']+$", url):
            raise ValueError("The cancel link must start with https:// or http://.")
        if status == "cancelled" and not dates["cancelled_on"]:
            dates["cancelled_on"] = (existing or {}).get("cancelled_on") or date.today().isoformat()
        if status != "cancelled":
            dates["cancelled_on"] = None
        return dict(name=name, amount=amount, cadence=cadence, owner=owner_value(form.get("owner", "0")), status=status,
                    cancel_url=url, note=" ".join((form.get("note") or "").split())[:300], **dates)

    @app.route("/subscriptions", methods=["GET", "POST"])
    def subscriptions():
        if request.method == "POST":
            def save():
                key = (request.form.get("key") or "").strip()
                form = request.form.to_dict()
                if key:
                    item = next((r for r in recurring_charges() if r["key"] == key), None)
                    if not item:
                        raise ValueError("That charge wasn't found. It may have been renamed.")
                    if sql("SELECT 1 FROM subscription WHERE match_key=?", (key,)).fetchone():
                        raise ValueError(f"{item['name']} is already on your subscriptions list.")
                    account = sql("SELECT owner FROM account WHERE id=?", (item["account"],)).fetchone()
                    form.setdefault("name", item["name"])
                    form.setdefault("amount", f"{item['last'] / 100:.2f}")
                    form.setdefault("cadence", item["cadence"])
                    form.setdefault("owner", str(account["owner"] if account else 0))
                fields = subscription_fields(form)
                now = datetime.now(timezone.utc).isoformat()
                sql("""INSERT INTO subscription (id, name, match_key, amount, cadence, owner, status, renews, trial_ends,
                       cancel_url, note, cancelled_on, reviewed, created, created_by)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (uuid4().hex, fields["name"], key or None, fields["amount"], fields["cadence"], fields["owner"],
                     fields["status"], fields["renews"], fields["trial_ends"], fields["cancel_url"], fields["note"],
                     fields["cancelled_on"], now, now, g.user["name"]))
                audit("Subscription added", fields["name"])
                flash(f"{fields['name']} added to your subscriptions.", "success")

            back = "recurring" if request.form.get("next") == "recurring" else "subscriptions"
            return mutation(save, back)
        charges = recurring_charges()
        subs = subscription_rows(charges_found=charges)
        linked = {s["match_key"] for s in subs if s["match_key"]}
        live = [s for s in subs if s["status"] != "cancelled"]
        cancelled = [s for s in subs if s["status"] == "cancelled"]
        saved = [s for s in cancelled if not (s["check"] and s["check"]["state"] == "charged")]
        found = [r for r in charges if r["active"] and r["state"] != "dismissed" and r["key"] not in linked]
        return show("subscriptions.html",
                    deciding=[s for s in live if s["status"] in ("review", "cancel")],
                    keeping=[s for s in live if s["status"] == "keep"], cancelled=cancelled,
                    monthly=sum(s["monthly"] for s in live), yearly=sum(s["yearly"] for s in live),
                    saved_yearly=sum(s["yearly"] for s in saved), saved_count=len(saved),
                    stale=[s for s in live if s["stale"]], reminders=subscription_reminders(subs),
                    likely=[r for r in found if r["category"] == "Subscriptions"],
                    other_count=sum(1 for r in found if r["category"] != "Subscriptions"),
                    cadences=list(SUB_CADENCES), statuses=SUB_STATUS)

    def get_subscription(sub_id):
        return dict(sql("SELECT * FROM subscription WHERE id=?", (sub_id,)).fetchone() or abort(404))

    @app.post("/subscriptions/<sub_id>")
    def update_subscription(sub_id):
        sub = get_subscription(sub_id)

        def save():
            fields = subscription_fields(request.form, sub)
            sql("""UPDATE subscription SET name=?, amount=?, cadence=?, owner=?, status=?, renews=?, trial_ends=?,
                   cancel_url=?, note=?, cancelled_on=?, reviewed=? WHERE id=?""",
                (fields["name"], fields["amount"], fields["cadence"], fields["owner"], fields["status"], fields["renews"],
                 fields["trial_ends"], fields["cancel_url"], fields["note"], fields["cancelled_on"],
                 datetime.now(timezone.utc).isoformat(), sub_id))
            audit("Subscription updated", f"{fields['name']} · {SUB_STATUS[fields['status']]}")
            flash(f"{fields['name']} saved.", "success")

        return mutation(save, "subscriptions")

    @app.post("/subscriptions/<sub_id>/status")
    def subscription_status(sub_id):
        sub = get_subscription(sub_id)
        status = request.form.get("status")

        def save():
            now = datetime.now(timezone.utc).isoformat()
            if status == "reviewed":
                sql("UPDATE subscription SET reviewed=? WHERE id=?", (now, sub_id))
                return
            if status not in SUB_STATUS:
                abort(400)
            cancelled_on = None
            if status == "cancelled":
                raw = request.form.get("cancelled_on") or date.today().isoformat()
                try:
                    cancelled_on = date.fromisoformat(raw).isoformat()
                except ValueError:
                    raise ValueError("Use a date from the date picker.")
            sql("UPDATE subscription SET status=?, cancelled_on=?, reviewed=? WHERE id=?", (status, cancelled_on, now, sub_id))
            audit("Subscription " + ("cancelled" if status == "cancelled" else "updated"), f"{sub['name']} · {SUB_STATUS[status]}")
            if status == "cancelled":
                flash(f"Nice work. {sub['name']} is marked cancelled, and the app will watch for any further charges.", "success")

        back = "inbox" if request.form.get("next") == "inbox" else "subscriptions"
        return mutation(save, back)

    @app.post("/subscriptions/reviewed")
    def subscriptions_reviewed():
        now = datetime.now(timezone.utc).isoformat()
        changed = sql("UPDATE subscription SET reviewed=? WHERE status IN ('keep','review') AND reviewed<?",
                      (now, (date.today() - timedelta(days=180)).isoformat())).rowcount
        if changed:
            audit("Subscriptions reviewed", f"{changed} looked at")
        db().commit()
        flash("Thanks for checking in on your subscriptions.", "success")
        return redirect(url_for(request.form.get("next") if request.form.get("next") == "inbox" else "subscriptions"))

    @app.post("/subscriptions/<sub_id>/delete")
    def delete_subscription(sub_id):
        sub = get_subscription(sub_id)
        sql("DELETE FROM subscription WHERE id=?", (sub_id,))
        audit("Subscription removed", sub["name"])
        db().commit()
        flash(f"{sub['name']} removed from your subscriptions.", "success")
        return redirect(url_for("subscriptions"))

    # ------------------------------------------------------------------ cash flow
    def monthly_flow(start, end, owner=None):
        """Income, spending and the ratio between them, month by month."""
        months, cursor = {}, date.fromisoformat(start).replace(day=1)
        while cursor.isoformat()[:7] <= end[:7]:
            month_end = (cursor + timedelta(days=32)).replace(day=1) - timedelta(days=1)
            months[cursor.isoformat()[:7]] = dict(month=cursor.isoformat()[:7], label=cursor.strftime("%b %Y"),
                                                  first=cursor.isoformat(), last=min(month_end.isoformat(), end),
                                                  short=cursor.strftime("%b"), income=0, spending=0,
                                                  unsorted=0, unsorted_count=0)
            cursor = (cursor + timedelta(days=32)).replace(day=1)
        sources, categories = {}, {}
        for row in month_rows(start, end, owner=owner):
            bucket = months.get(row["posted"][:7])
            if bucket is None:
                continue
            if row["category"] == "Income":
                bucket["income"] += row["amount"]
                key = merchant_key(row["memo"])
                sources[key] = sources.get(key, 0) + row["amount"]
            elif row["category"] == "Uncategorized" and row["amount"] > 0:
                bucket["unsorted"] += row["amount"]
                bucket["unsorted_count"] += 1
            elif is_spending(row):
                bucket["spending"] -= row["amount"]
                categories[row["category"]] = categories.get(row["category"], 0) - row["amount"]
        rows = list(months.values())
        # Skip months before any data exists so they don't drag down the averages.
        while len(rows) > 1 and not (rows[0]["income"] or rows[0]["spending"] or rows[0]["unsorted"]):
            rows.pop(0)
        # The month the history starts in only counts if it starts at the beginning: bank feeds often
        # begin mid-month (90 days back), and a few days of data would pull every average down. It's also short a
        # paycheck when pay from the month before should count in it.
        first_seen = sql("SELECT MIN(posted) AS d FROM entry").fetchone()["d"]
        if len(rows) > 1 and first_seen and first_seen[:7] == rows[0]["month"] and (
                int(first_seen[8:10]) > 3 or sql("SELECT 1 FROM pay_ahead").fetchone()):
            rows.pop(0)
        for row in rows:
            row["net"] = row["income"] - row["spending"]
            row.update(flow_ratio(row["income"], row["spending"]))
        income = sum(r["income"] for r in rows)
        spending = sum(r["spending"] for r in rows)
        totals = dict(income=income, spending=spending, net=income - spending, **flow_ratio(income, spending),
                      unsorted=sum(r["unsorted"] for r in rows), unsorted_count=sum(r["unsorted_count"] for r in rows),
                      months=len(rows), avg_income=income // max(len(rows), 1), avg_spending=spending // max(len(rows), 1))
        return rows, totals, sorted(sources.items(), key=lambda kv: -kv[1]), \
            sorted(((k, v) for k, v in categories.items() if v > 0), key=lambda kv: -kv[1])

    # ------------------------------------------------------------------ balance forecast
    OUTLOOK_KINDS = ("Checking", "Savings", "Money market", "PayPal")
    WARN_DAYS = 14  # the Inbox and reminders mention a low point this close

    def balance_outlook(days=60, today=None, owner=None):
        """For each checking, savings and PayPal account in use: where its balance is heading, day by day,
        from today's balance (plus anything pending), its active bills and the money that comes in or goes out
        of it on a schedule. Worked out from the ledger every time, never stored."""
        today = today or date.today()
        key = ("outlook", days, today.isoformat(), owner)
        cache = g.setdefault("outlook_cache", {})
        if key in cache:
            return cache[key]
        since = (today - timedelta(days=200)).isoformat()
        recent = (today - timedelta(days=60)).isoformat()
        floors = {r["account"]: r["floor"] for r in sql("SELECT account, floor FROM balance_floor")}
        anchors = {r["bill"]: r["day"] for r in sql("SELECT bill, day FROM bill_anchor")}
        marks = ",".join("?" * len(OUTLOOK_KINDS))
        query = f"SELECT * FROM account WHERE kind IN ({marks})" + (" AND owner=?" if owner is not None else "") + " ORDER BY name"
        out = []
        for account in sql(query, (*OUTLOOK_KINDS, *([owner] if owner is not None else []))):
            account = dict(account)
            entries = [dict(r) for r in sql("""SELECT entry.posted, entry.memo, entry.amount, entry.category FROM entry
                                              LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
                                              WHERE entry.account=? AND excluded_entry.entry IS NULL AND entry.posted BETWEEN ? AND ?""",
                                           (account["id"], since, today.isoformat()))]
            if not any(e["posted"] >= recent for e in entries):
                continue  # not in use lately
            bills = with_payees([dict(b) for b in sql("SELECT * FROM bill WHERE account=? AND active=1", (account["id"],))])
            flows = [f for f in recurring_flows(entries, today)
                     # A bill set up by hand covers the matching charge.
                     if not (f["amount"] < 0 and any(bill_covers(b, account["id"], f["name"], -f["amount"], 0.15) for b in bills))]
            end = today + timedelta(days=days)
            events = []
            for flow in flows:
                when = date.fromisoformat(flow["next"])
                while when <= end:
                    events.append(dict(day=when.isoformat(), amount=flow["amount"], name=flow["name"], category=flow["category"],
                                       source=f"Usually {flow['cadence'].lower()}" if flow["cadence"] != "Twice a month" else "Usually twice a month",
                                       incoming=flow["amount"] > 0))
                    when = step_flow(when, flow["step"])
            for bill in bills:
                due = bill["due"]
                when = max(due, today.isoformat())  # an overdue bill is still to come out
                while when <= end.isoformat():
                    events.append(dict(day=when, amount=-bill["amount"], name=bill["name"],
                                       source="Overdue bill" if due < today.isoformat() else "Bill", incoming=False))
                    due = next_due(due, anchors.get(bill["id"], date.fromisoformat(bill["due"]).day), bill["cadence"])
                    when = due
            pending = int(sql("SELECT COALESCE(SUM(amount),0) AS total FROM pending_entry WHERE account=?",
                              (account["id"],)).fetchone()["total"])
            start = balance(account, today.isoformat()) + pending
            floor = floors.get(account["id"], 0)
            result = project_balance(start, events, today, days, floor)
            out.append(dict(account=account, start=start, pending=pending, floor=floor, custom_floor=account["id"] in floors,
                            flows=flows, **result))
        cache[key] = out
        return out

    def low_balance_warnings(today=None):
        """Accounts whose balance is heading below its warning level within WARN_DAYS days."""
        today = today or date.today()
        soon = (today + timedelta(days=WARN_DAYS)).isoformat()
        return [a for a in balance_outlook(WARN_DAYS + 1, today) if a["below"] and a["below"] <= soon]

    def outlook_chart(item, width=600, height=120):
        """Points for a small line chart of one account's forecast, and where the warning line sits."""
        values = [v for _, v in item["series"]]
        low, high = min(values), max(values)
        pad = max((high - low) * 0.15, abs(high) * 0.02, 1000)
        top, bottom = high + pad, low - pad
        # The warning line is drawn when it's close enough to matter; a far-off one would flatten the chart.
        near = item["floor"] >= low - max(high - low, abs(high) * 0.1)
        if near:
            top, bottom = max(top, item["floor"] + pad), min(bottom, item["floor"] - pad)
        span = (top - bottom) or 1
        y = lambda v: round(height - 8 - (v - bottom) * (height - 16) / span, 1)
        step = width / max(1, len(values) - 1)
        return dict(width=width, height=height, points=" ".join(f"{round(i * step, 1)},{y(v)}" for i, v in enumerate(values)),
                    floor_y=y(item["floor"]) if near else None)

    @app.route("/cashflow/ahead", methods=["GET", "POST"])
    def balance_forecast():
        if request.method == "POST":
            def save():
                account = get_account(request.form.get("account", ""))
                raw = request.form.get("floor", "").strip()
                if not raw:
                    if sql("DELETE FROM balance_floor WHERE account=?", (account["id"],)).rowcount:
                        audit("Low-balance warning", "Back to below $0.00", account["id"])
                    flash(f"{account['name']} warns again only if it's heading below $0.00.", "success")
                    return
                floor = cents(raw)
                if floor < 0:
                    raise ValueError("Enter the lowest balance you're comfortable with, like 500.")
                sql("""INSERT INTO balance_floor VALUES (?, ?) ON CONFLICT (account)
                       DO UPDATE SET floor=excluded.floor""", (account["id"], floor))
                audit("Low-balance warning", f"Below {money(floor)}", account["id"])
                flash(f"You'll get a heads-up when {account['name']} is heading below {money(floor)}.", "success")

            return mutation(save, "balance_forecast", days=request.args.get("days"))
        days = request.args.get("days", 60, type=int)
        days = days if days in (30, 60, 90) else 60
        clause, params = scope_clause()
        items = balance_outlook(days, owner=params[0] if params else None)
        for item in items:
            item["chart"] = outlook_chart(item)
        return show("balance_forecast.html", items=items, days=days)

    @app.get("/cashflow")
    def cashflow():
        preset = request.args.get("preset", "12-months")
        start, end = preset_range(preset)
        clause, params = scope_clause()
        rows, totals, sources, categories = monthly_flow(start, end, owner=params[0] if params else None)
        complete = [r for r in rows if r["income"] > 0]
        best = min(complete, key=lambda r: r["ratio"]) if complete else None
        worst = max(complete, key=lambda r: r["ratio"]) if complete else None
        label = (lambda r: r["short"]) if len(rows) <= 12 and start[:4] == end[:4] else (lambda r: r["short"] + " " + r["month"][2:4])
        return show("cashflow.html", rows=rows, totals=totals, funds_paid=funds_paid(start, end, params[0] if params else None), sources=sources[:8], categories=categories[:8],
                    chart=paired_columns([(label(r), r["income"], r["spending"]) for r in rows]),
                    best=best, worst=worst, start=start, end=end, preset=preset, paychecks=month_end_pay(), pay_days=PAY_AHEAD_DAYS)

    def month_end_pay():
        """Income of $100 or more that arrived in a month's last days during the past year, and whatever is already chosen."""
        chosen = {(r["account"], r["source"]) for r in sql("SELECT account, source FROM pay_ahead")}
        names = {r["id"]: r["name"] for r in sql("SELECT id, name FROM account")}
        found, today = {key: dict(last="", amount=0) for key in chosen}, date.today()
        for r in activity_rows((today - timedelta(days=365)).isoformat(), today.isoformat()):
            key = (r["account"], merchant_key(r["memo"]))
            if r["category"] == "Income" and r["account"] and pay_ahead_date(r["posted"]) and (r["amount"] >= 10000 or key in chosen) \
                    and r["posted"] > found.get(key, {"last": ""})["last"]:
                found[key] = dict(last=r["posted"], amount=r["amount"])
        return sorted((dict(v, value=f"{account}|{source}", account=account, source=source, account_name=names[account],
                            chosen=(account, source) in chosen) for (account, source), v in found.items()),
                      key=lambda p: (-p["amount"], p["source"]))

    @app.post("/cashflow/paychecks")
    def save_pay_ahead():
        picked, offered = set(request.form.getlist("pay")), month_end_pay()
        sql("DELETE FROM pay_ahead")
        keep = [p for p in offered if p["value"] in picked]
        for p in keep:
            sql("INSERT INTO pay_ahead VALUES (?, ?)", (p["account"], p["source"]))
        audit("Month-end pay", ", ".join(p["source"] for p in keep) or "counted in the month it arrives")
        db().commit()
        flash("Saved. Month-end pay from " + ", ".join(p["source"] for p in keep) + " now counts toward the next month." if keep
              else "Saved. All pay counts in the month it arrives.", "success")
        return redirect(url_for("cashflow", preset=request.form.get("preset") or None, _anchor="paychecks"))

    # ------------------------------------------------------------------ savings
    def savings_accounts(owner=None):
        marks = ",".join("?" * len(SAVINGS_KINDS))
        query = f"SELECT * FROM account WHERE kind IN ({marks})"
        params = list(SAVINGS_KINDS)
        if owner is not None:
            query += " AND owner=?"
            params.append(owner)
        today = date.today().isoformat()
        rows = [dict(row) for row in sql(query + " ORDER BY name", params)]
        for account in rows:
            account["balance"] = balance(account, today) if account["opened"] <= today else 0
        return rows

    def savings_added(accounts, start, end):
        """Net money added to the given accounts between two dates (deposits, interest and
        growth minus withdrawals)."""
        if not accounts:
            return 0
        marks = ",".join("?" * len(accounts))
        return int(sql(f"""SELECT COALESCE(SUM(entry.amount),0) AS total FROM entry
                       LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
                       WHERE excluded_entry.entry IS NULL AND entry.account IN ({marks})
                       AND entry.posted BETWEEN ? AND ?""",
                   (*[a["id"] for a in accounts], start, end)).fetchone()["total"])

    # ------------------------------------------------------------------ retirement
    def retirement_accounts():
        """Retirement accounts, plus investment accounts ticked to count toward retirement."""
        ticked = {row["account"] for row in sql("SELECT account FROM retirement_account")}
        today = date.today().isoformat()
        rows = []
        for account in sql("SELECT * FROM account WHERE kind IN ('Retirement', 'Investment') ORDER BY name"):
            account = dict(account)
            account["counted"] = account["kind"] == "Retirement" or account["id"] in ticked
            account["balance"] = balance(account, today) if account["opened"] <= today else 0
            rows.append(account)
        return rows

    def retirement_view():
        today = date.today()
        names = owner_labels()
        accounts = retirement_accounts()
        counted = [a for a in accounts if a["counted"]]
        year_start = today.replace(month=1, day=1).isoformat()
        plans = {row["slot"]: dict(row) for row in sql("SELECT * FROM retirement_plan")}
        people = []
        for slot in (1, 2):
            mine = [a for a in counted if a["owner"] == slot]
            plan = plans.get(slot) or dict(slot=slot, birth_year=None, retire_age=None, monthly=0, employer=0,
                                           return_bp=None, yearly_limit=None)
            person = dict(slot=slot, name=names[slot], accounts=mine, plan=plan,
                          balance=sum(a["balance"] for a in mine),
                          added=sum(max(0, savings_added([a], year_start, today.isoformat())) for a in mine)
                          if mine else 0)
            age = today.year - plan["birth_year"] if plan["birth_year"] else None
            person["age"] = age
            ready = age is not None and plan["retire_age"] and plan["return_bp"] is not None
            if ready:
                years = max(0, plan["retire_age"] - age)
                monthly = (plan["monthly"] or 0) + (plan["employer"] or 0)
                path = retirement_projection(person["balance"], monthly, plan["return_bp"], years)
                extra = retirement_projection(0, 10000, plan["return_bp"], years)[-1]  # $100 more a month
                person.update(years=years, path=path, projected=path[-1], per_hundred=extra,
                              retire_year=today.year + years)
            people.append(person)
        joint = [a for a in counted if a["owner"] not in (1, 2)]
        total = sum(a["balance"] for a in counted)
        # Balances at each of the last 12 month ends, plus today.
        history, end = [], today.replace(day=1) - timedelta(days=1)
        for _ in range(12):
            history.append((end.strftime("%b"), sum(balance(a, end.isoformat()) for a in counted if a["opened"] <= end.isoformat())))
            end = end.replace(day=1) - timedelta(days=1)
        history = list(reversed(history)) + [("Now", total)]
        # Combined projection by year, as far as the later retirement.
        ready = [p for p in people if p.get("path")]
        projection = None
        if ready:
            span = max(p["years"] for p in ready)
            # Joint accounts, and anyone without a plan yet, count at today's balance.
            flat = sum(a["balance"] for a in joint) + sum(p["balance"] for p in people if not p.get("path"))
            yearly = [sum(p["path"][min(i, p["years"])] for p in ready) + flat for i in range(span + 1)]
            step = max(1, (span + 11) // 12)
            points = [(str(today.year + i), yearly[i]) for i in range(0, span + 1, step)]
            if points[-1][0] != str(today.year + span):
                points.append((str(today.year + span), yearly[-1]))
            projection = column_layout(points)
        return dict(people=people, joint=joint, total=total, accounts=accounts,
                    added=sum(p["added"] for p in people) + (sum(max(0, savings_added([a], year_start, today.isoformat()))
                                                                for a in joint)),
                    history=column_layout(history), projection=projection, year=today.year,
                    year_ago=history[0][1] if history else 0)

    @app.get("/retirement")
    def retirement():
        return show("retirement.html", **retirement_view())

    @app.post("/retirement/plan/<int:slot>")
    def retirement_plan(slot):
        if slot not in (1, 2):
            abort(404)

        def save():
            form = request.form
            def whole(name, low, high, label_text):
                raw = form.get(name, "").strip()
                if not raw:
                    return None
                if not raw.isdigit() or not low <= int(raw) <= high:
                    raise ValueError(f"Enter {label_text} between {low} and {high}.")
                return int(raw)
            def amount(name):
                raw = form.get(name, "").strip()
                value = cents(raw) if raw else 0
                if value < 0:
                    raise ValueError("Enter amounts as positive numbers.")
                return value
            this_year = date.today().year
            birth = whole("birth_year", this_year - 100, this_year - 14, "a birth year")
            retire = whole("retire_age", 40, 90, "a retirement age")
            rate_raw = form.get("return_pct", "").strip().rstrip("%")
            try:
                rate = round(float(rate_raw) * 100) if rate_raw else None
            except ValueError:
                raise ValueError("Enter the expected yearly return as a percent, like 5.") from None
            if rate is not None and not -500 <= rate <= 1500:
                raise ValueError("Enter an expected yearly return between -5% and 15%.")
            limit_raw = form.get("yearly_limit", "").strip()
            limit = cents(limit_raw) if limit_raw else None
            sql("""INSERT INTO retirement_plan VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (slot) DO UPDATE SET
                   birth_year=excluded.birth_year, retire_age=excluded.retire_age, monthly=excluded.monthly,
                   employer=excluded.employer, return_bp=excluded.return_bp, yearly_limit=excluded.yearly_limit,
                   updated=excluded.updated""",
                (slot, birth, retire, amount("monthly"), amount("employer"), rate,
                 limit if limit and limit > 0 else None, datetime.now(timezone.utc).isoformat()))
            audit("Retirement plan", f"{owner_labels()[slot]}'s assumptions updated")
            flash("Saved. The projection uses these numbers.", "success")

        return mutation(save, "retirement")

    @app.post("/retirement/accounts")
    def retirement_counted():
        def save():
            chosen = set(request.form.getlist("account"))
            investments = [a for a in retirement_accounts() if a["kind"] == "Investment"]
            sql("DELETE FROM retirement_account")
            for account in investments:
                if account["id"] in chosen:
                    sql("INSERT INTO retirement_account VALUES (?)", (account["id"],))
            audit("Retirement plan", f"{len(chosen & {a['id'] for a in investments})} investment account(s) counted")
            flash("Saved which investment accounts count toward retirement.", "success")

        return mutation(save, "retirement")

    def full_months(count):
        """The last ``count`` complete calendar months, as (start, end) ISO dates."""
        end = date.today().replace(day=1) - timedelta(days=1)
        start = end.replace(day=1)
        for _ in range(count - 1):
            start = (start - timedelta(days=1)).replace(day=1)
        return start.isoformat(), end.isoformat()

    def goals_with_progress():
        balances = {a["id"]: a["balance"] for a in savings_accounts()}
        for row in sql("SELECT id, opening, opened FROM account"):
            balances.setdefault(row["id"], balance(row, date.today().isoformat()))
        return goal_progress([dict(row) for row in sql("SELECT * FROM savings_goal")], balances)

    def essential_monthly(months=6):
        start, end = full_months(months)
        total = sum(-r["amount"] for r in activity_rows(start, end) if r["category"] in ESSENTIAL and is_spending(r))
        return max(0, total // months)

    @app.route("/savings", methods=["GET", "POST"])
    def savings():
        if request.method == "POST":
            def save():
                form = request.form
                target = cents(form.get("target", ""))
                if target <= 0:
                    raise ValueError("Enter a target above zero.")
                target_date = day(form["target_date"]) if form.get("target_date", "").strip() else None
                account = form.get("account") or None
                if account:
                    get_account(account)
                saved = cents(form["saved"]) if form.get("saved", "").strip() and not account else 0
                priority = form.get("priority", "1")
                if priority not in ("1", "2", "3"):
                    raise ValueError("Choose a priority.")
                goal_id = form.get("goal") or uuid4().hex
                values = (label(form.get("name", ""), 80), target, target_date, account, saved, int(priority))
                if form.get("goal"):
                    if not sql("UPDATE savings_goal SET name=?, target=?, target_date=?, account=?, saved=?, priority=? WHERE id=?",
                               (*values, goal_id)).rowcount:
                        abort(404)
                    flash("Goal saved.", "success")
                else:
                    sql("INSERT INTO savings_goal VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (goal_id, *values, datetime.now(timezone.utc).isoformat()))
                    flash(f"Goal “{values[0]}” added.", "success")
                audit("Savings goal saved", values[0])

            return mutation(save, request.form.get("next") if request.form.get("next") == "savings_plan" else "savings")
        clause, params = scope_clause()
        owner = params[0] if params else None
        accounts = savings_accounts(owner)
        month_start, today = date.today().replace(day=1).isoformat(), date.today().isoformat()
        for account in accounts:
            account["added_month"] = savings_added([account], month_start, today)
        six_start, six_end = full_months(6)
        added_avg = savings_added(accounts, six_start, six_end) // 6
        # Balance at each month end for the last 12 months.
        points, cursor = [], date.today().replace(day=1)
        for _ in range(11):
            cursor = (cursor - timedelta(days=1)).replace(day=1)
        while cursor <= date.today():
            month_end = min((cursor + timedelta(days=32)).replace(day=1) - timedelta(days=1), date.today())
            total = sum(balance(a, month_end.isoformat()) for a in accounts if a["opened"] <= month_end.isoformat())
            points.append((cursor.strftime("%b"), total))
            cursor = (cursor + timedelta(days=32)).replace(day=1)
        while len(points) > 1 and points[0][1] == 0:
            points.pop(0)
        goals = goals_with_progress()
        essentials = essential_monthly()
        total = sum(a["balance"] for a in accounts)
        return show("savings.html", tips=savings_tips(owner), accounts=accounts, total=total, added_month=sum(a["added_month"] for a in accounts),
                    added_avg=added_avg, trend=columns(points) if len(points) > 1 else None, goals=goals,
                    essentials=essentials, all_accounts=list(sql("SELECT id, name, kind FROM account ORDER BY name")),
                    savings_kinds=SAVINGS_KINDS)

    def savings_tips(owner=None, days=30, limit=3):
        """Where the last ``days`` of flexible spending went, by repeat merchant, and what redirecting it
        would do for the first unfinished goal. Every figure is worked out here from the ledger,
        never by an AI."""
        end = date.today()
        start = end - timedelta(days=days - 1)
        names, merchants = merchant_names(), {}
        for row in activity_rows(start.isoformat(), end.isoformat()):
            if owner is None:
                weight = 1
            else:
                weight = 1 if row["owner"] == owner else (0.5 if row["owner"] == 0 and row["account"] else 0)
            if not weight or not is_spending(row) or row["category"] in ESSENTIAL or row["category"] in (OUTSIDE, "Uncategorized"):
                continue
            name = names.get(row["memo"]) or merchant_key(row["memo"])
            item = merchants.setdefault(name, dict(merchant=name, category=row["category"], total=0, count=0))
            item["total"] += int(-row["amount"] * weight)
            item["count"] += row["amount"] < 0 and not row.get("part")  # a split purchase is one visit
        goals = [g for g in goals_with_progress() if not g["done"]]
        goals.sort(key=lambda g: (g["priority"], g["created"]))
        goal = goals[0] if goals else None
        tips = []
        for item in sorted(merchants.values(), key=lambda m: -m["total"]):
            # A habit, not a one-off like a hotel stay: at least two purchases, and $50 or more in all.
            if item["total"] < 5000 or item["count"] < 2 or len(tips) >= limit:
                continue
            half = item["total"] // 2
            tips.append(dict(item, half=half, goal=goal,
                             full_effect=goal_speedup(goal, item["total"]) if goal else None,
                             half_effect=goal_speedup(goal, half) if goal else None))
        return dict(tips=tips, days=days, goal=goal)

    GOAL_KINDS = {
        "emergency": dict(emoji="🛟", title="Emergency fund", blurb="A cushion for surprises like a car repair or a lost paycheck."),
        "vacation": dict(emoji="✈️", title="Vacation", blurb="A trip paid for before you go, not after."),
        "gifts": dict(emoji="🎁", title="Holidays & gifts", blurb="Birthdays and the holidays, without the January card bill."),
        "car": dict(emoji="🚗", title="Car", blurb="A down payment, a replacement, or repairs down the road."),
        "home": dict(emoji="🔨", title="Home project", blurb="A repair or improvement you know is coming."),
        "purchase": dict(emoji="🛍️", title="Big purchase", blurb="Furniture, a computer, anything worth saving up for."),
        "other": dict(emoji="⭐", title="Something else", blurb="Name it yourself."),
    }
    GOAL_WHEN = (("3", "3 months"), ("6", "6 months"), ("12", "1 year"), ("24", "2 years"), ("none", "No date"))

    @app.get("/savings/new")
    def goal_wizard():
        """A three-step way to add a goal: what it's for, how much and by when, then where the money is."""
        args = request.args
        kind = args.get("kind") if args.get("kind") in GOAL_KINDS else None
        essentials = essential_monthly() if kind == "emergency" else 0
        context = dict(kinds=GOAL_KINDS, kind=kind, when_options=GOAL_WHEN, essentials=essentials, step=1, error=None,
                       name=args.get("name", "").strip()[:80], target_text=args.get("target", "").strip(),
                       when=args.get("when", "6"), date_text=args.get("date", ""))
        if kind:
            context["step"] = 2
            if not context["name"]:
                context["name"] = GOAL_KINDS[kind]["title"] if kind != "other" else ""
            if not context["target_text"] and essentials:
                context["target_text"] = "%.2f" % (essentials * 3 / 100)
        if kind and args.get("review"):
            try:
                if not context["name"]:
                    raise ValueError("Give the goal a name.")
                target = cents(context["target_text"])
                if target <= 0:
                    raise ValueError("Enter how much you want to save.")
                today = date.today()
                if context["when"] == "date":
                    target_date = day(context["date_text"])
                    if target_date <= today.isoformat():
                        raise ValueError("Pick a date in the future.")
                elif context["when"] == "none":
                    target_date = None
                elif context["when"] in dict(GOAL_WHEN):
                    # "6 months" means six monthly deposits, this month included: done by the end of the sixth month.
                    last = add_months(today.replace(day=1), int(context["when"]) - 1)
                    target_date = last.replace(day=calendar.monthrange(last.year, last.month)[1]).isoformat()
                else:
                    raise ValueError("Choose when you'd like to reach it.")
            except (ValueError, KeyError) as exc:
                context["error"] = str(exc) if isinstance(exc, ValueError) else "Check the amount and date."
            else:
                months = months_between(today, date.fromisoformat(target_date)) if target_date else None
                accounts = savings_accounts()
                label_date = date.fromisoformat(target_date) if target_date else None
                context.update(step=3, target=target, target_date=target_date, months=months,
                               target_label=f"{label_date:%B} {label_date.day}, {label_date.year}" if label_date else None,
                               monthly=-(-target // months) if months else None, accounts=accounts,
                               all_accounts=list(sql("SELECT id, name, kind FROM account ORDER BY name")),
                               tips=savings_tips(limit=1)["tips"])
        return show("goal_wizard.html", **context)

    @app.post("/savings/<goal_id>/delete")
    def delete_goal(goal_id):
        row = sql("SELECT name FROM savings_goal WHERE id=?", (goal_id,)).fetchone() or abort(404)
        sql("DELETE FROM savings_goal WHERE id=?", (goal_id,))
        audit("Savings goal deleted", row["name"])
        db().commit()
        return redirect(url_for("savings"))

    def plan_inputs(lookback, who=None):
        """Average income, spending and fixed bills for the savings planner: for the household, or for one
        person (``who`` = 1 or 2) from the accounts they own plus half of anything in joint accounts."""
        start, end = full_months(lookback)
        rows, totals, _, _ = monthly_flow(start, end)
        months = max(totals["months"], 1)
        owners = {row["id"]: row["owner"] for row in sql("SELECT id, owner FROM account")}

        def share(owner):  # how much of an account's money counts for this view
            return 1 if who is None or owner == who else (0.5 if owner == 0 else 0)

        if who is None:
            income, spending, unsorted = totals["income"], totals["spending"], totals["unsorted_count"]
        else:
            _, mine, _, _ = monthly_flow(start, end, owner=who)
            _, joint, _, _ = monthly_flow(start, end, owner=0)
            income, spending = mine["income"] + joint["income"] // 2, mine["spending"] + joint["spending"] // 2
            unsorted = mine["unsorted_count"] + joint["unsorted_count"]
        fixed_items = []
        for b in sql("SELECT name, amount, cadence, account FROM bill WHERE active=1"):
            if share(owners.get(b["account"])):
                fixed_items.append((b["name"], round(b["amount"] // MONTHS_PER.get(b["cadence"], 1) * share(owners.get(b["account"])))))
        for charge in recurring_charges():
            if charge["active"] and charge["state"] is None and share(owners.get(charge["account"])):
                fixed_items.append((charge["name"], round(charge["monthly"] * share(owners.get(charge["account"])))))
        fixed_items.sort(key=lambda item: -item[1])
        fixed_default = sum(v for _, v in fixed_items)
        avg_spending = spending // months
        # Where cutting back is possible: spending outside essentials (and outside money the app can't
        # see the use of), per category, with the merchants most of it goes to.
        names, flexible = merchant_names(), {}
        for row in activity_rows(rows[0]["first"] if rows else start, end):  # the same months the averages use
            weight = share(row["owner"]) if row["account"] else (1 if who is None or row["owner"] == who else 0)
            if not weight or not is_spending(row) or row["category"] in ESSENTIAL or row["category"] in (OUTSIDE, "Uncategorized"):
                continue
            item = flexible.setdefault(row["category"], dict(category=row["category"], total=0, merchants={}))
            amount = -row["amount"] * weight
            item["total"] += amount
            merchant = names.get(row["memo"]) or merchant_key(row["memo"])
            item["merchants"][merchant] = item["merchants"].get(merchant, 0) + amount
        ways = []
        for item in flexible.values():
            monthly = int(item["total"] // months)
            if monthly < 2000:  # under $20 a month isn't worth a line
                continue
            top = sorted(item["merchants"].items(), key=lambda kv: -kv[1])[:2]
            ways.append(dict(category=item["category"], monthly=monthly,
                             merchants=[(m, int(v // months)) for m, v in top if v > 0]))
        ways.sort(key=lambda w: -w["monthly"])
        return dict(start=rows[0]["first"] if rows else start, end=end, months=totals["months"], income=income // months,
                    spending=avg_spending, fixed_items=fixed_items, fixed=fixed_default,
                    variable=max(0, avg_spending - fixed_default), unsorted=unsorted, ways=ways[:8])

    def weighted_spending(slot, start, end):
        """(date, category, amount) for spending from start to end: the household's when ``slot`` is 0,
        otherwise one person's own accounts plus half of joint ones, as in the planner."""
        out = []
        for row in activity_rows(start, end):
            if not is_spending(row):
                continue
            if not slot:
                weight = 1
            elif row["account"]:
                weight = 1 if row["owner"] == slot else (0.5 if row["owner"] == 0 else 0)
            else:
                weight = 1 if row["owner"] == slot else 0
            if weight:
                out.append((row["posted"], row["category"], -row["amount"] * weight))
        return out

    def trim_baseline(slot, category, lookback, cache):
        """What ``slot`` spent on ``category`` a month, as Ways to save shows it right now."""
        if slot not in cache:
            cache[slot] = {w["category"]: w["monthly"] for w in plan_inputs(lookback, slot or None)["ways"]}
        return cache[slot].get(category, 0)

    def start_trim(slot, category, lookback, cache, started=None):
        sql("""INSERT INTO plan_trim_start VALUES (?, ?, ?, ?) ON CONFLICT (who, category) DO NOTHING""",
            (slot, category, started or date.today().isoformat(), trim_baseline(slot, category, lookback, cache)))

    def trim_results(slots, lookback, today=None):
        """How each chosen cut-back is going, per category, adding up the chosen people's own figures."""
        today = today or date.today()
        chosen = [(slot, r["category"], r["pct"], r["updated"]) for slot in slots
                  for r in sql("SELECT category, pct, updated FROM plan_trim WHERE who=?", (slot,))]
        if not chosen:
            return {}
        starts = {(r["who"], r["category"]): dict(r) for r in sql("SELECT * FROM plan_trim_start")}
        cache, added = {}, False
        for slot, category, _, updated in chosen:  # cut-backs chosen before progress was tracked
            if (slot, category) not in starts:
                start_trim(slot, category, lookback, cache, updated[:10])
                added = True
        if added:
            db().commit()
            starts = {(r["who"], r["category"]): dict(r) for r in sql("SELECT * FROM plan_trim_start")}
        first_day = min(starts[(s, c)]["started"] for s, c, _, _ in chosen)
        spending = {slot: weighted_spending(slot, first_day, today.isoformat()) for slot in {c[0] for c in chosen}}
        month_first = today.replace(day=1).isoformat()
        sums = {}
        for slot, category, pct, _ in chosen:
            start = starts[(slot, category)]
            if not start["baseline"]:
                continue
            days = (today - date.fromisoformat(start["started"])).days + 1
            before = start["baseline"] * days / 30.44
            mine = [(d, a) for d, c, a in spending[slot] if c == category and d >= start["started"]]
            total = sums.setdefault(category, dict(spent=0, before=0, goal=0, month_spent=0, month_goal=0, days=0,
                                                   started=start["started"], pct=set(), month=False))
            total["spent"] += sum(a for _, a in mine)
            total["before"] += before
            total["goal"] += before * (100 - pct) / 100
            total["days"] = max(total["days"], days)
            total["started"] = min(total["started"], start["started"])
            total["pct"].add(pct)
            if start["started"] < month_first:  # a whole month of the cut-back to compare
                total["month"] = True
                total["month_spent"] += sum(a for d, a in mine if d >= month_first)
                total["month_goal"] += start["baseline"] * (100 - pct) / 100
        out = {}
        for category, t in sums.items():
            result = trim_progress(round(t["spent"]), round(t["before"]), round(t["goal"]),
                                   round(t["month_spent"]), round(t["month_goal"]), t["days"])
            out[category] = dict(result, started=t["started"], month=t["month"],
                                 stop=t["pct"] == {100})
        return out

    @app.get("/savings/plan")
    def savings_plan_page():
        args = request.args
        lookback = args.get("months", "6")
        lookback = int(lookback) if lookback in ("3", "6", "12") else 6
        start, end = full_months(lookback)
        people = {slot: name for slot, name in owner_labels().items() if slot in (1, 2)}
        who = int(args["who"]) if args.get("who") in ("1", "2") else None
        inputs = plan_inputs(lookback, who)
        avg_income, avg_spending = inputs["income"], inputs["spending"]
        fixed_items, fixed_default, variable_default = inputs["fixed_items"], inputs["fixed"], inputs["variable"]

        def money_arg(name, default):
            raw = args.get(name, "").strip()
            if not raw:
                return default, False
            try:
                return max(0, cents(raw)), True
            except ValueError:
                return default, False

        income, income_set = money_arg("income", avg_income)
        fixed, fixed_set = money_arg("fixed", fixed_default)
        variable, variable_set = money_arg("variable", variable_default)
        buffer_pct = args.get("buffer", "5")
        buffer_pct = int(buffer_pct) if buffer_pct in ("0", "5", "10", "15") else 5
        cut_pct = args.get("cut", "0")
        cut_pct = int(cut_pct) if cut_pct in ("0", "5", "10", "15", "20", "25") else 0
        # Cutting back on particular categories ("Dining: half"), chosen in Ways to save and saved per
        # person. The combined view adds up what each person chose for their own spending.
        def trims(slot):
            return {r["category"]: r["pct"] for r in sql("SELECT category, pct FROM plan_trim WHERE who=?", (slot,))}

        def trimmed(ways_list, chosen):
            return sum(w["monthly"] * chosen.get(w["category"], 0) // 100 for w in ways_list)

        person_inputs = {slot: plan_inputs(lookback, slot) for slot in people} if who is None else {}
        ways = [dict(w, options=[(p, w["monthly"] * p // 100) for p in (25, 50, 100)]) for w in inputs["ways"]]
        if who is not None or not people:
            cuts = trims(who or 0)
            for w in ways:
                w["cut"] = cuts.get(w["category"], 0)
                w["saved"] = w["monthly"] * w["cut"] // 100
        else:
            chosen = {slot: trims(slot) for slot in people}
            cuts = {}
            for w in ways:
                picks = {}
                w["saved"] = 0
                for slot, name in people.items():
                    mine = next((x for x in person_inputs[slot]["ways"] if x["category"] == w["category"]), None)
                    pct = chosen[slot].get(w["category"], 0)
                    if mine:
                        picks[name] = pct
                        w["saved"] += mine["monthly"] * pct // 100
                values = set(picks.values())
                w["cut"] = values.pop() if len(values) == 1 else None  # None: each person chose differently
                w["picks"] = picks if len(set(picks.values())) > 1 else {}
                if w["saved"]:
                    cuts[w["category"]] = w["cut"]
        category_cut = min(variable, sum(w["saved"] for w in ways))
        plan = savings_plan(income, fixed, variable - category_cut, buffer_pct, cut_pct)
        plan["category_cut"], plan["variable_before"] = category_cut, variable
        plan["cut_names"] = [w["category"] for w in ways if w["saved"]]
        goals = goals_with_progress()
        open_goals = [g for g in goals if not g["done"]]
        allocation, unassigned = allocate(open_goals, plan["safe"])
        months = max(inputs["months"], 1)
        if who is None:
            accounts = savings_accounts()
            actual = savings_added(accounts, start, end) // months
            saved_total = sum(a["balance"] for a in accounts)
        else:  # their own savings plus half of joint savings, matching how joint income and spending are split
            mine, joint = savings_accounts(who), savings_accounts(0)
            actual = (savings_added(mine, start, end) + savings_added(joint, start, end) // 2) // months
            saved_total = sum(a["balance"] for a in mine) + sum(a["balance"] for a in joint) // 2
        essentials = essential_monthly(lookback)
        # Each person's plan from their own numbers, with the same cushion and trim, for the combined view.
        each = [] if who is not None else [
            dict(slot=slot, name=name, plan=savings_plan(p["income"], p["fixed"],
                                                         p["variable"] - min(p["variable"], trimmed(p["ways"], trims(slot))),
                                                         buffer_pct, cut_pct))
            for slot, name in people.items() for p in [person_inputs[slot]]]
        top = max(plan["income"], plan["fixed"] + plan["variable"] + plan["buffer"], 1)
        results = trim_results([who] if who is not None else (list(people) or [0]), lookback)
        for w in ways:
            w["progress"] = results.get(w["category"])
        return show("savings_plan.html", plan=plan, trim_kept=sum(max(0, r["kept"]) for r in results.values() if r["status"] != "early"),
                    trim_count=len(results), month_name=date.today().strftime("%B"), lookback=lookback, start=inputs["start"],
                    end=end, months=inputs["months"], who=who, people=people, each=each, ways=ways, cuts=cuts,
                    joint_savings=bool(savings_accounts(0)),
                    avg_income=avg_income, avg_spending=avg_spending, fixed_items=fixed_items[:12],
                    fixed_default=fixed_default, variable_default=variable_default, income_set=income_set,
                    fixed_set=fixed_set, variable_set=variable_set, buffer_pct=buffer_pct, cut_pct=cut_pct,
                    goals=goals, allocation=allocation, unassigned=unassigned,
                    need_total=sum(g["monthly"] or 0 for g in open_goals), actual=actual,
                    essentials=essentials, saved_total=saved_total, top=top,
                    unsorted=inputs["unsorted"], all_accounts=list(sql("SELECT id, name, kind FROM account ORDER BY name")))

    @app.post("/savings/plan/trims")
    def save_plan_trims():
        """Save Ways to save choices for one person, or for each person from the combined view."""
        form = request.form
        people = [slot for slot in owner_labels() if slot in (1, 2)]
        who = int(form["who"]) if form.get("who") in ("1", "2") else None
        slots = [who] if who is not None else (people or [0])

        lookback = int(form["months"]) if form.get("months") in ("3", "6", "12") else 6

        def save():
            now, cache = datetime.now(timezone.utc).isoformat(), {}
            for raw in ([] if form.get("clear") else form.getlist("trim")):
                category, _, pct = raw.partition(":")
                if category not in CATEGORIES or pct == "keep":
                    continue
                for slot in slots:
                    if pct in ("25", "50", "100"):
                        sql("""INSERT INTO plan_trim VALUES (?, ?, ?, ?) ON CONFLICT (who, category)
                               DO UPDATE SET pct=excluded.pct, updated=excluded.updated""", (slot, category, int(pct), now))
                        start_trim(slot, category, lookback, cache)
                    else:
                        sql("DELETE FROM plan_trim WHERE who=? AND category=?", (slot, category))
                        sql("DELETE FROM plan_trim_start WHERE who=? AND category=?", (slot, category))
            if form.get("clear"):
                for slot in slots:
                    sql("DELETE FROM plan_trim WHERE who=?", (slot,))
                    sql("DELETE FROM plan_trim_start WHERE who=?", (slot,))
            audit("Savings plan cut-backs", "Cleared" if form.get("clear") else "Updated")

        keep = {k: form.get(k) for k in ("months", "buffer", "cut", "income", "fixed", "variable") if form.get(k)}
        return mutation(save, "savings_plan_page", who=who, _anchor="ways", **keep)

    # ------------------------------------------------------------------ plan ahead
    FORECAST_REACH = 60  # how many months ahead a change can start

    def forecast_months():
        """Month choices for a change: this month through five years out."""
        now = month_index(date.today().isoformat()[:7])
        return [(month_from_index(i), date(i // 12, i % 12 + 1, 1).strftime("%B %Y"))
                for i in range(now, now + FORECAST_REACH + 1)]

    def get_forecast(forecast_id):
        return sql("SELECT * FROM forecast WHERE id=?", (forecast_id,)).fetchone() or abort(404)

    def forecast_items(forecast_id):
        order = {"stop": 0, "cost": 1, "income": 2}
        return sorted((dict(r) for r in sql("SELECT * FROM forecast_item WHERE forecast=?", (forecast_id,))),
                      key=lambda i: (i["starts"], order[i["kind"]], i["name"].casefold()))

    def forecast_item_fields(form):
        kind = form.get("kind", "")
        every = form.get("every", "month")
        if kind not in FORECAST_KINDS or every not in FORECAST_EVERY:
            raise ValueError("Choose what kind of change this is.")
        name = label(form.get("name", ""), 120)
        if not name:
            raise ValueError("Give the change a name, like Mortgage or Rent.")
        if not form.get("amount", "").strip():
            raise ValueError("Enter the amount, like 1850.00." if kind != "stop" else
                             "Enter what it costs a month now, like 1850.00, or pick it from “Pick something you pay now”.")
        try:
            amount = cents(form.get("amount", ""))
            final = cents(form["final"]) if kind == "stop" and form.get("final", "").strip() else None
        except (ValueError, KeyError):
            raise ValueError("Enter amounts like 1850 or 1,850.00.") from None
        if amount <= 0 or (final is not None and final < 0):
            raise ValueError("Enter amounts as positive numbers.")
        months = {key for key, _ in forecast_months()}
        starts, ends = form.get("starts", ""), form.get("ends", "") or None
        if starts not in months or (ends and ends not in months):
            raise ValueError("Pick a month from the list.")
        if kind == "stop":
            every = "month"
        if every == "once":
            ends = None
        if ends and ends < starts:
            raise ValueError("The last month can't be before the first.")
        return dict(kind=kind, name=name, amount=amount, every=every, starts=starts, ends=ends, final=final,
                    estimate=1 if form.get("estimate") else 0, note=" ".join((form.get("note") or "").split())[:300])

    def stop_choices():
        """Regular costs the household pays now, to pick from when something will stop."""
        choices = []
        for b in sql("SELECT id, name, amount, cadence FROM bill WHERE active=1 ORDER BY name"):
            choices.append(dict(name=b["name"], monthly=b["amount"] // MONTHS_PER.get(b["cadence"], 1), source="Bill"))
        for r in recurring_charges():
            if r["active"] and r["state"] is None:
                choices.append(dict(name=r["name"], monthly=r["monthly"], source="Recurring charge"))
        return sorted(choices, key=lambda c: -c["monthly"])

    @app.route("/ahead", methods=["GET", "POST"])
    def forecasts():
        if request.method == "POST":
            name = label(request.form.get("name", ""), 120)
            if not name:
                flash("Give the plan a name, like Moving into the house.", "error")
                return redirect(url_for("forecasts"))
            forecast_id, now = uuid4().hex, datetime.now(timezone.utc).isoformat()
            sql("INSERT INTO forecast (id, name, lookback, notes, created, created_by, updated) VALUES (?, ?, 6, '', ?, ?, ?)",
                (forecast_id, name, now, g.user["name"], now))
            audit("Plan ahead created", name)
            db().commit()
            return redirect(url_for("forecast_page", forecast_id=forecast_id))
        rows = []
        for f in sql("SELECT * FROM forecast ORDER BY updated DESC"):
            items = forecast_items(f["id"])
            inputs = plan_inputs(f["lookback"])
            rows.append(dict(f, count=len(items), now=inputs["income"] - inputs["spending"],
                             settled=forecast_settled(inputs["income"], inputs["spending"], items) if items else None))
        return show("forecasts.html", plans=rows)

    @app.get("/ahead/<forecast_id>")
    def forecast_page(forecast_id):
        plan = dict(get_forecast(forecast_id))
        items = forecast_items(forecast_id)
        inputs = plan_inputs(plan["lookback"])
        income, spending = inputs["income"], inputs["spending"]
        this_month = month_index(date.today().isoformat()[:7])
        latest = max([month_index(i["ends"] or i["starts"]) for i in items] or [this_month])
        count = max(12, min(24, latest - this_month + 4))
        months = forecast(income, spending, items, month_from_index(this_month + 1), count)
        settled = forecast_settled(income, spending, items) if items else None
        goals = [g for g in goals_with_progress() if not g["done"]]
        debt = debt_settings()
        choices = forecast_months()
        names = dict(choices)
        top = max([max(m["income"], m["spending"]) for m in months] + [1])
        draft = session.pop("ahead_draft", None)
        draft = draft if draft and draft.get("plan") == forecast_id else {}
        return show("forecast.html", plan=plan, items=items, months=months, settled=settled, inputs=inputs, draft=draft,
                    now=dict(income=income, spending=spending, left=income - spending,
                             rate=(income - spending) / income if income > 0 else None),
                    month_choices=choices, month_names=names, kinds=FORECAST_KINDS, every=FORECAST_EVERY,
                    stops=stop_choices(), goals_need=sum(g["monthly"] or 0 for g in goals),
                    debt_extra=debt["extra"], top=top, tight=[m for m in months if m["left"] < 0],
                    accounts=list(sql("SELECT id, name, kind FROM account ORDER BY name")))

    @app.post("/ahead/<forecast_id>/<action>")
    def forecast_action(forecast_id, action):
        plan = get_forecast(forecast_id)
        form = request.form
        now = datetime.now(timezone.utc).isoformat()
        anchor = "changes"

        def touch():
            sql("UPDATE forecast SET updated=? WHERE id=?", (now, forecast_id))

        def save():
            nonlocal anchor
            if action == "add":
                fields = dict(form)
                typed = fields.get("name", "").strip()
                name, _, monthly = (form.get("pick") or "").rpartition("::")
                if name and monthly.isdigit():
                    # Picked from what the household pays now: that's something that stops.
                    fields.update(kind="stop", every="month", name=typed or name)
                elif fields.get("kind") == "stop" and typed:
                    # Typed the name of something paid now: use what it costs.
                    known = next((c for c in stop_choices() if c["name"].casefold() == typed.casefold()), None)
                    monthly = str(known["monthly"]) if known else ""
                if fields.get("kind") == "stop" and monthly.isdigit() and not fields.get("amount", "").strip():
                    fields["amount"] = f"{int(monthly) / 100:.2f}"
                f = forecast_item_fields(fields)
                sql("""INSERT INTO forecast_item (id, forecast, kind, name, amount, every, starts, ends, final, estimate,
                       note, bill, updated) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)""",
                    (uuid4().hex, forecast_id, f["kind"], f["name"], f["amount"], f["every"], f["starts"], f["ends"],
                     f["final"], f["estimate"], f["note"], now))
                audit("Plan ahead change added", f"{plan['name']} · {f['name']} {money(f['amount'])}")
            elif action == "settings":
                name = label(form.get("name", ""), 120) or plan["name"]
                lookback = int(form["lookback"]) if form.get("lookback") in ("3", "6", "12") else plan["lookback"]
                notes = " ".join((form.get("notes") or "").split())[:600]
                sql("UPDATE forecast SET name=?, lookback=?, notes=? WHERE id=?", (name, lookback, notes, forecast_id))
                audit("Plan ahead updated", name)
                anchor = "top"
            elif action == "copy":
                copy_id = uuid4().hex
                sql("INSERT INTO forecast (id, name, lookback, notes, created, created_by, updated) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (copy_id, label(f"{plan['name']} (copy)", 120), plan["lookback"], plan["notes"], now, g.user["name"], now))
                for i in forecast_items(forecast_id):
                    sql("""INSERT INTO forecast_item (id, forecast, kind, name, amount, every, starts, ends, final, estimate,
                           note, bill, updated) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)""",
                        (uuid4().hex, copy_id, i["kind"], i["name"], i["amount"], i["every"], i["starts"], i["ends"],
                         i["final"], i["estimate"], i["note"], now))
                audit("Plan ahead copied", plan["name"])
                flash("Copied. Change the numbers in the copy to compare the two.", "success")
                return copy_id
            elif action == "delete":
                sql("DELETE FROM forecast_item WHERE forecast=?", (forecast_id,))
                sql("DELETE FROM forecast WHERE id=?", (forecast_id,))
                audit("Plan ahead deleted", plan["name"])
                flash(f"Deleted {plan['name']}.", "success")
                return None
            else:
                abort(404)
            touch()
            return forecast_id

        try:
            target = save()
            db().commit()
        except ValueError as exc:
            db().rollback()
            if action == "add":  # shown next to the form, with what was typed still filled in
                session["ahead_draft"] = dict({k: v[:300] for k, v in form.items() if k != "csrf"},
                                              plan=forecast_id, error=str(exc))
                anchor = "add"
            else:
                flash(str(exc), "error")
            target = forecast_id
        if target is None:
            return redirect(url_for("forecasts"))
        return redirect(url_for("forecast_page", forecast_id=target, _anchor=anchor if target == forecast_id else None))

    @app.post("/ahead/<forecast_id>/item/<item_id>/<action>")
    def forecast_item_action(forecast_id, item_id, action):
        plan = get_forecast(forecast_id)
        item = sql("SELECT * FROM forecast_item WHERE id=? AND forecast=?", (item_id, forecast_id)).fetchone() or abort(404)
        now = datetime.now(timezone.utc).isoformat()

        def save():
            if action == "edit":
                f = forecast_item_fields(dict(request.form, kind=item["kind"]))
                sql("""UPDATE forecast_item SET name=?, amount=?, every=?, starts=?, ends=?, final=?, estimate=?, note=?,
                       updated=? WHERE id=?""",
                    (f["name"], f["amount"], f["every"], f["starts"], f["ends"], f["final"], f["estimate"], f["note"],
                     now, item_id))
                detail = f"{item['name']} {money(item['amount'])}"
                if f["amount"] != item["amount"]:
                    detail += f" → {money(f['amount'])}"
                audit("Plan ahead change updated", f"{plan['name']} · {detail}")
            elif action == "remove":
                sql("DELETE FROM forecast_item WHERE id=?", (item_id,))
                audit("Plan ahead change removed", f"{plan['name']} · {item['name']}")
            elif action == "bill":
                if item["kind"] != "cost" or item["every"] == "once" or item["bill"]:
                    raise ValueError("Only a monthly or yearly cost can become a bill.")
                account = get_account(request.form.get("account", ""))
                day = request.form.get("day", "1")
                day = int(day) if day.isdigit() and 1 <= int(day) <= 28 else 1
                due = f"{item['starts']}-{day:02d}"
                bill_id = create_bill(account, item["name"], item["amount"], due,
                                      "Monthly" if item["every"] == "month" else "Yearly")
                sql("UPDATE forecast_item SET bill=?, updated=? WHERE id=?", (bill_id, now, item_id))
                flash(f"{item['name']} added to Bills, first due {due}.", "success")
            else:
                abort(404)
            sql("UPDATE forecast SET updated=? WHERE id=?", (now, forecast_id))

        return mutation(save, "forecast_page", forecast_id=forecast_id, _anchor="changes")

    # ------------------------------------------------------------------ taxes
    def tax_years():
        row = sql("SELECT MIN(posted) AS first, MAX(posted) AS last FROM entry").fetchone()
        this = date.today().year
        first = int(row["first"][:4]) if row and row["first"] else this
        return list(range(this, min(first, this) - 1, -1))

    def tax_year_or_404(year):
        if year not in tax_years():
            abort(404)
        return year

    def tax_settings(year):
        row = sql("SELECT * FROM tax_year WHERE year=?", (year,)).fetchone()
        return dict(row) if row else dict(year=year, office_sqft=0, home_sqft=0, office_months=12, miles=0,
                                          mile_rate=0, notes="")

    def tax_entries(year):
        """Every counted transaction in ``year``, each with the tax mark that applies to it: its own,
        or the rule for its merchant (rules only mark money going out)."""
        marks = {r["entry"]: dict(r) for r in sql(
            """SELECT tax_mark.* FROM tax_mark JOIN entry ON tax_mark.entry=entry.id
               WHERE entry.posted BETWEEN ? AND ?""", (f"{year}-01-01", f"{year}-12-31"))}
        rules = {r["merchant"]: dict(r) for r in sql("SELECT * FROM tax_rule")}
        rows = []
        for r in sql("""SELECT entry.id, entry.posted, entry.memo, entry.amount, entry.category, entry.account,
                               account.name AS account_name FROM entry JOIN account ON entry.account=account.id
                        LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
                        WHERE excluded_entry.entry IS NULL AND entry.posted BETWEEN ? AND ?
                        ORDER BY entry.posted, entry.id""", (f"{year}-01-01", f"{year}-12-31")):
            r = dict(r)
            r["merchant"] = merchant_key(r["memo"]) or r["memo"]
            own = marks.get(r["id"])
            rule = rules.get(r["merchant"]) if not own and r["amount"] < 0 and r["category"] != "Transfer" else None
            r["mark"], r["by_rule"] = own or rule, bool(rule)
            rows.append(r)
        return rows

    def tax_summary(year):
        work, fsa = claimed()[0], benefit_claims()[0]
        entries = tax_entries(year)
        lines, skipped = [], []
        for r in entries:
            mark = r["mark"]
            if not mark or mark["kind"] == "none":
                continue
            if mark["kind"] == "business" and r["id"] in work:
                skipped.append(dict(r, why="It's on a work expense report, so your employer pays it back."))
                continue
            if mark["kind"] == "medical" and r["id"] in fsa:
                skipped.append(dict(r, why="It's claimed from an FSA or HRA."))
                continue
            paid = -r["amount"]  # a refund comes in positive and lowers the total
            lines.append(dict(r, kind=mark["kind"], type=mark["type"], share=mark["share"], paid=paid, extra=False,
                              counts=tax_deductible(paid, mark["kind"], mark["type"], mark["share"])))
        for x in sql("SELECT * FROM tax_extra WHERE year=? ORDER BY kind, created", (year,)):
            lines.append(dict(id=x["id"], posted=None, memo=x["name"], merchant=x["name"], account_name="Entered by hand",
                              kind=x["kind"], type=x["type"], share=100, paid=x["amount"], extra=True,
                              counts=tax_deductible(x["amount"], x["kind"], x["type"], 100)))
        totals = {kind: sum(line["counts"] for line in lines if line["kind"] == kind) for kind in TAX_EXTRA_KINDS}
        groups = {}
        for line in lines:
            if line["kind"] == "business":
                groups.setdefault(line["type"] or "Other", []).append(line)
        business = [dict(type=t, lines=ls, total=sum(line["counts"] for line in ls))
                    for t, ls in sorted(groups.items(), key=lambda kv: BUSINESS_TYPES.index(kv[0])
                                        if kv[0] in BUSINESS_TYPES else 99)]
        settings = tax_settings(year)
        mileage = settings["miles"] * settings["mile_rate"] // 10
        home_costs = totals["home"] + totals["property_tax"] + totals["mortgage_interest"]
        office = home_office(settings["office_sqft"], settings["home_sqft"], settings["office_months"], home_costs)
        candidates = {}
        for r in entries:
            if not r["mark"] and r["amount"] < 0 and r["category"] in TAX_GUESS:
                c = candidates.setdefault(r["merchant"], dict(merchant=r["merchant"], category=r["category"],
                                                              guess=TAX_GUESS[r["category"]], count=0, total=0))
                c["count"] += 1
                c["total"] -= r["amount"]
        received = biz.received(year)
        fees = sum(b["fees"] for b in received)
        return dict(
            business_income=received, payment_fees=fees,
            entries=entries, lines=lines, skipped=skipped, totals=totals, business=business, settings=settings,
            mileage=mileage, home_costs=home_costs, office=office,
            business_total=totals["business"] + mileage + fees + (office["amount"] if office else 0),
            itemized=totals["mortgage_interest"] + totals["property_tax"] + totals["charity"] + totals["medical"],
            candidates=sorted(candidates.values(), key=lambda c: -c["total"]))

    def tax_fields(form):
        """(kind, type, share) from a mark or rule form. kind '' means take the mark off."""
        kind = form.get("kind", "")
        if kind not in TAX_KINDS and kind not in ("", "none"):
            raise ValueError("Choose what this counts as.")
        type_ = form.get("type", "") if kind == "business" else ""
        if kind == "business" and type_ not in BUSINESS_TYPES:
            type_ = "Other"
        share = 100
        if kind == "business" and form.get("share", "").strip():
            try:
                share = int(form["share"].strip().rstrip("%"))
            except ValueError:
                raise ValueError("Enter the business share as a percent, like 50.") from None
            if not 1 <= share <= 100:
                raise ValueError("Enter the business share as a percent from 1 to 100.")
        return kind, type_, share

    def tax_redirect(fallback):
        return redirect(safe_back(request.form.get("back")) or fallback)

    @app.get("/taxes")
    def taxes():
        years = tax_years()
        today = date.today()
        default = today.year if today.month > 3 or len(years) == 1 else today.year - 1
        year = request.args.get("year", default, type=int)
        if year not in years:
            year = default
        summary = tax_summary(year)
        query = " ".join((request.args.get("q") or "").split())[:80]
        found = []
        if query:
            needle = query.casefold()
            found = [r for r in summary["entries"] if r["amount"] < 0 and r["category"] != "Transfer"
                     and (needle in r["memo"].casefold() or needle in r["merchant"].casefold())][-60:][::-1]
        return show("taxes.html", year=year, years=years, query=query, found=found,
                    rules=list(sql("SELECT * FROM tax_rule ORDER BY merchant")),
                    kinds=TAX_KINDS, extra_kinds=TAX_EXTRA_KINDS, business_types=BUSINESS_TYPES, **summary)

    @app.post("/taxes/mark")
    def tax_mark():
        form = request.form
        try:
            row = sql("SELECT id, memo, account FROM entry WHERE id=?", (form.get("entry", ""),)).fetchone() or abort(404)
            kind, type_, share = tax_fields(form)
            merchant = merchant_key(row["memo"]) or row["memo"]
            now = datetime.now(timezone.utc).isoformat()
            what = (TAX_KINDS.get(kind) or ("Not tax-related" if kind == "none" else "Not marked")) + \
                (f" · {type_}" if type_ else "") + (f" · {share}%" if share != 100 else "")
            if form.get("every"):
                if kind:
                    sql("""INSERT INTO tax_rule (merchant, kind, type, share, created) VALUES (?, ?, ?, ?, ?)
                           ON CONFLICT (merchant) DO UPDATE SET kind=excluded.kind, type=excluded.type,
                           share=excluded.share""", (merchant, kind, type_, share, now))
                else:
                    sql("DELETE FROM tax_rule WHERE merchant=?", (merchant,))
                sql("DELETE FROM tax_mark WHERE entry=?", (row["id"],))
                audit("Tax rule", f"Every {merchant[:60]} purchase · {what}")
            elif kind:
                sql("""INSERT INTO tax_mark (entry, kind, type, share, updated, updated_by) VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT (entry) DO UPDATE SET kind=excluded.kind, type=excluded.type, share=excluded.share,
                       updated=excluded.updated, updated_by=excluded.updated_by""",
                    (row["id"], kind, type_, share, now, g.user["name"]))
                audit("Tax mark", f"{row['memo'][:60]} · {what}", row["account"])
            elif sql("DELETE FROM tax_mark WHERE entry=?", (row["id"],)).rowcount:
                audit("Tax mark", f"{row['memo'][:60]} · {what}", row["account"])
            db().commit()
        except ValueError as exc:
            db().rollback()
            flash(str(exc), "error")
        return tax_redirect(url_for("taxes"))

    @app.post("/taxes/rule")
    def tax_rule():
        form = request.form
        try:
            merchant = label(form.get("merchant", ""), 200)
            kind, type_, share = tax_fields(form)
            if kind:
                sql("""INSERT INTO tax_rule (merchant, kind, type, share, created) VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT (merchant) DO UPDATE SET kind=excluded.kind, type=excluded.type,
                       share=excluded.share""", (merchant, kind, type_, share, datetime.now(timezone.utc).isoformat()))
            else:
                sql("DELETE FROM tax_rule WHERE merchant=?", (merchant,))
            audit("Tax rule", f"Every {merchant[:60]} purchase · " +
                  (TAX_KINDS.get(kind) or ("Not tax-related" if kind == "none" else "Removed")))
            db().commit()
        except ValueError as exc:
            db().rollback()
            flash(str(exc), "error")
        return tax_redirect(url_for("taxes"))

    @app.post("/taxes/<int:year>/settings")
    def tax_year_settings(year):
        tax_year_or_404(year)
        form = request.form

        def whole(name, low, high, message):
            raw = form.get(name, "").strip().replace(",", "") or "0"
            if not raw.isdigit() or not low <= int(raw) <= high:
                raise ValueError(message)
            return int(raw)

        def save():
            office = whole("office_sqft", 0, 10000, "Enter the office size in square feet, like 120.")
            home = whole("home_sqft", 0, 100000, "Enter the home's size in square feet, like 1800.")
            if office and home and office >= home:
                raise ValueError("The office has to be smaller than the whole home.")
            months = whole("office_months", 1, 12, "Enter how many months you used the office, from 1 to 12.")
            miles = whole("miles", 0, 500000, "Enter business miles as a whole number, like 1200.")
            rate = form.get("mile_rate", "").strip().rstrip("¢") or "0"
            if not re.fullmatch(r"\d{1,3}(\.\d)?", rate):
                raise ValueError("Enter the mileage rate in cents a mile, like 70 or 72.5.")
            rate = int(Decimal(rate) * 10)
            notes = " ".join((form.get("notes") or "").split())[:500]
            sql("""INSERT INTO tax_year (year, office_sqft, home_sqft, office_months, miles, mile_rate, notes, updated)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (year) DO UPDATE SET office_sqft=excluded.office_sqft,
                   home_sqft=excluded.home_sqft, office_months=excluded.office_months, miles=excluded.miles,
                   mile_rate=excluded.mile_rate, notes=excluded.notes, updated=excluded.updated""",
                (year, office, home, months, miles, rate, notes, datetime.now(timezone.utc).isoformat()))
            audit("Tax year settings", f"{year} · office {office} of {home} sq ft · {miles} miles")

        return mutation(save, "taxes", year=year, _anchor="office")

    @app.post("/taxes/<int:year>/extra")
    def tax_extra_add(year):
        tax_year_or_404(year)
        form = request.form

        def save():
            kind = form.get("kind", "")
            if kind not in TAX_EXTRA_KINDS:
                raise ValueError("Choose what this amount is.")
            name = label(form.get("name", "") or TAX_EXTRA_KINDS[kind], 120)
            try:
                amount = cents(form.get("amount", ""))
            except ValueError:
                raise ValueError("Enter the amount, like 4,250.00.") from None
            if amount <= 0:
                raise ValueError("Enter the amount as a positive number.")
            type_ = form.get("type", "") if kind == "business" else ""
            if kind == "business" and type_ not in BUSINESS_TYPES:
                type_ = "Other"
            sql("INSERT INTO tax_extra (id, year, kind, type, name, amount, created) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (uuid4().hex, year, kind, type_, name, amount, datetime.now(timezone.utc).isoformat()))
            audit("Tax amount added", f"{year} · {name} · {Decimal(amount) / 100:.2f}")

        return mutation(save, "taxes", year=year, _anchor="extra")

    @app.post("/taxes/<int:year>/extra/<extra_id>/remove")
    def tax_extra_remove(year, extra_id):
        row = sql("SELECT * FROM tax_extra WHERE id=? AND year=?", (extra_id, year)).fetchone() or abort(404)
        sql("DELETE FROM tax_extra WHERE id=?", (extra_id,))
        audit("Tax amount removed", f"{year} · {row['name']}")
        db().commit()
        return redirect(url_for("taxes", year=year, _anchor="extra"))

    @app.get("/taxes/<int:year>/export")
    def tax_export(year):
        tax_year_or_404(year)
        s = tax_summary(year)
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["Section", "Type", "Date", "Description", "Paid with", "Paid", "Business share", "Counts",
                         "Bank description"])
        money_text = lambda value: f"{Decimal(value) / 100:.2f}"
        for line in sorted(s["lines"], key=lambda l: (list(TAX_EXTRA_KINDS).index(l["kind"]), l["type"], l["posted"] or "")):
            writer.writerow([TAX_EXTRA_KINDS[line["kind"]], line["type"], line["posted"] or "", line["merchant"],
                             line["account_name"], money_text(line["paid"]),
                             f"{line['share']}%" if line["kind"] == "business" else "",
                             money_text(line["counts"]), "" if line["extra"] else line["memo"]])
        settings = s["settings"]
        writer.writerow([])
        writer.writerow(["Totals"])
        for kind, title in TAX_EXTRA_KINDS.items():
            if s["totals"][kind]:
                writer.writerow([title, "", "", "", "", "", "", money_text(s["totals"][kind])])
        for b in s["business_income"]:
            writer.writerow([f"Business income, {b['name']}", "Before payment fees", "", "", "", "", "", money_text(b["income"])])
        if s["payment_fees"]:
            writer.writerow(["Payment processing fees", "", "", "", "", "", "", money_text(s["payment_fees"])])
        if s["mileage"]:
            writer.writerow(["Business mileage", f"{settings['miles']} miles at {settings['mile_rate'] / 10:g}¢",
                             "", "", "", "", "", money_text(s["mileage"])])
        if s["office"]:
            o = s["office"]
            writer.writerow(["Home office, simplified method",
                             f"{min(settings['office_sqft'], 300)} sq ft × $5 × {settings['office_months']}/12",
                             "", "", "", "", "", money_text(o["simplified"])])
            if o["regular"] is not None:
                writer.writerow(["Home office, regular method",
                                 f"{o['share']:.1%} of {money_text(s['home_costs'])} × {settings['office_months']}/12",
                                 "", "", "", "", "", money_text(o["regular"])])
        response = app.response_class(out.getvalue(), mimetype="text/csv")
        response.headers["Content-Disposition"] = f'attachment; filename="taxes-{year}.csv"'
        return response

    # ------------------------------------------------------------------ expense reports
    WORK_HINTS = {"Travel", "Dining", "Gas & fuel", "Transport", "Auto & maintenance"}

    def get_report(report_id):
        row = sql("SELECT * FROM expense_report WHERE id=?", (report_id,)).fetchone()
        if not row:
            abort(404)
        return row

    def claimed():
        """Entry and receipt ids already on an expense report, with each one's report status."""
        entries, receipts = {}, {}
        for row in sql("""SELECT expense_item.kind, expense_item.ref, expense_report.status, receipt.entry AS linked
                          FROM expense_item JOIN expense_report ON expense_item.report=expense_report.id
                          LEFT JOIN receipt ON expense_item.kind='receipt' AND receipt.id=expense_item.ref"""):
            if row["kind"] == "entry":
                entries[row["ref"]] = row["status"]
            else:
                receipts[row["ref"]] = row["status"]
                if row["linked"]:
                    entries[row["linked"]] = row["status"]
        return entries, receipts

    def report_lines(report_id):
        lines, seen = [], set()
        for row in sql("""SELECT entry.id, entry.posted, entry.memo, entry.amount, entry.category,
                                 account.name AS account_name, receipt.id AS receipt, receipt.merchant,
                                 receipt.mime, expense_item.note
                          FROM expense_item JOIN entry ON expense_item.kind='entry' AND expense_item.ref=entry.id
                          JOIN account ON entry.account=account.id
                          LEFT JOIN receipt ON receipt.entry=entry.id
                          WHERE expense_item.report=?""", (report_id,)):
            seen.add(row["id"])
            lines.append(dict(key=f"entry:{row['id']}", posted=row["posted"], merchant=row["merchant"] or row["memo"],
                              memo=row["memo"], category=row["category"], account=row["account_name"],
                              amount=-row["amount"], receipt=row["receipt"], mime=row["mime"], note=row["note"]))
        for row in sql("""SELECT receipt.*, expense_item.note AS item_note, entry.posted AS entry_posted,
                                 entry.amount AS entry_amount, entry.memo AS entry_memo, account.name AS account_name
                          FROM expense_item JOIN receipt ON expense_item.kind='receipt' AND expense_item.ref=receipt.id
                          LEFT JOIN entry ON receipt.entry=entry.id LEFT JOIN account ON entry.account=account.id
                          WHERE expense_item.report=?""", (report_id,)):
            if row["entry"] and row["entry"] in seen:
                continue
            lines.append(dict(key=f"receipt:{row['id']}", posted=row["entry_posted"] or row["purchased"] or "",
                              merchant=row["merchant"] or "Receipt", memo=row["entry_memo"] or "",
                              category=row["category"], account=row["account_name"] or "Cash / not yet in a bank",
                              amount=-row["entry_amount"] if row["entry_amount"] is not None else (row["total"] or 0),
                              receipt=row["id"], mime=row["mime"], note=row["item_note"]))
        lines.sort(key=lambda line: (line["posted"], line["merchant"]))
        return lines

    def report_summary(lines):
        by_category = {}
        for line in lines:
            by_category[line["category"]] = by_category.get(line["category"], 0) + line["amount"]
        return dict(total=sum(line["amount"] for line in lines), count=len(lines),
                    missing=sum(1 for line in lines if not line["receipt"]),
                    categories=sorted(by_category.items(), key=lambda kv: -kv[1]))

    def report_fields(form):
        name = label(form.get("name", ""), 120)
        starts, ends = day(form.get("starts", "")), day(form.get("ends", ""))
        if ends < starts:
            raise ValueError("The trip must end on or after its start date.")
        return name, starts, ends, form.get("purpose", "").strip()[:500]

    @app.route("/expenses", methods=["GET", "POST"])
    def expenses():
        if request.method == "POST":
            try:
                name, starts, ends, purpose = report_fields(request.form)
                report_id = uuid4().hex
                now = datetime.now(timezone.utc).isoformat()
                sql("INSERT INTO expense_report VALUES (?, ?, ?, ?, ?, 'open', ?, ?)",
                    (report_id, name, starts, ends, purpose, now, now))
                audit("Expense report created", name)
                db().commit()
                return redirect(url_for("expense_report", report_id=report_id))
            except ValueError as exc:
                db().rollback()
                flash(str(exc), "error")
                return redirect(url_for("expenses"))
        reports_list = []
        for report in sql("SELECT * FROM expense_report ORDER BY starts DESC, created DESC"):
            reports_list.append(dict(report, **report_summary(report_lines(report["id"]))))
        outstanding = sum(r["total"] for r in reports_list if r["status"] != "reimbursed")
        return show("expenses.html", reports=reports_list, outstanding=outstanding)

    @app.get("/expenses/<report_id>")
    def expense_report(report_id):
        report = get_report(report_id)
        lines = report_lines(report_id)
        entries_claimed, receipts_claimed = claimed()
        candidates = []
        if report["status"] == "open":
            for row in sql("""SELECT entry.id, entry.posted, entry.memo, entry.amount, entry.category,
                                     account.name AS account_name, receipt.id AS receipt, receipt.merchant
                              FROM entry JOIN account ON entry.account=account.id
                              LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
                              LEFT JOIN receipt ON receipt.entry=entry.id
                              WHERE excluded_entry.entry IS NULL AND entry.amount<0 AND entry.posted BETWEEN ? AND ?
                              ORDER BY entry.posted, entry.memo""", (report["starts"], report["ends"])):
                if row["id"] in entries_claimed or row["category"] in NON_SPENDING:
                    continue
                candidates.append(dict(key=f"entry:{row['id']}", posted=row["posted"],
                                       merchant=row["merchant"] or row["memo"], category=row["category"],
                                       account=row["account_name"], amount=-row["amount"], receipt=row["receipt"],
                                       likely=row["category"] in WORK_HINTS))
            for row in sql("""SELECT * FROM receipt WHERE entry IS NULL AND total IS NOT NULL
                              AND purchased BETWEEN ? AND ? ORDER BY purchased""", (report["starts"], report["ends"])):
                if row["id"] in receipts_claimed:
                    continue
                candidates.append(dict(key=f"receipt:{row['id']}", posted=row["purchased"], merchant=row["merchant"],
                                       category=row["category"], account="Receipt only", amount=row["total"],
                                       receipt=row["id"], likely=True))
        return show("expense_report.html", report=report, lines=lines, summary=report_summary(lines),
                    candidates=candidates)

    def parse_item(raw):
        kind, _, ref = (raw or "").partition(":")
        if kind not in ("entry", "receipt") or not re.fullmatch(r"[0-9a-f]{32,64}", ref):
            raise ValueError("Unknown item.")
        return kind, ref

    @app.post("/expenses/<report_id>/add")
    def expense_add(report_id):
        report = get_report(report_id)

        def save():
            items = request.form.getlist("item")
            if not items:
                raise ValueError("Tick at least one transaction to add.")
            added = 0
            for raw in items[:500]:
                kind, ref = parse_item(raw)
                table = "entry" if kind == "entry" else "receipt"
                if not sql(f"SELECT id FROM {table} WHERE id=?", (ref,)).fetchone():
                    continue
                added += sql("""INSERT INTO expense_item (kind, ref, report) VALUES (?, ?, ?)
                                ON CONFLICT (kind, ref) DO NOTHING""", (kind, ref, report_id)).rowcount
            sql("UPDATE expense_report SET updated=? WHERE id=?", (datetime.now(timezone.utc).isoformat(), report_id))
            audit("Expense report updated", f"{report['name']} · {added} added")
            flash(f"{added} item{'s' if added != 1 else ''} added to {report['name']}.", "success")

        return mutation(save, "expense_report", report_id=report_id)

    @app.post("/expenses/<report_id>/remove")
    def expense_remove(report_id):
        get_report(report_id)

        def save():
            kind, ref = parse_item(request.form.get("item"))
            sql("DELETE FROM expense_item WHERE kind=? AND ref=? AND report=?", (kind, ref, report_id))

        return mutation(save, "expense_report", report_id=report_id)

    @app.post("/expenses/<report_id>/edit")
    def expense_edit(report_id):
        get_report(report_id)

        def save():
            name, starts, ends, purpose = report_fields(request.form)
            sql("UPDATE expense_report SET name=?, starts=?, ends=?, purpose=?, updated=? WHERE id=?",
                (name, starts, ends, purpose, datetime.now(timezone.utc).isoformat(), report_id))
            flash("Trip details saved.", "success")

        return mutation(save, "expense_report", report_id=report_id)

    @app.post("/expenses/<report_id>/status")
    def expense_status(report_id):
        report = get_report(report_id)

        def save():
            status = request.form.get("status")
            if status not in ("open", "submitted", "reimbursed"):
                raise ValueError("Unknown status.")
            sql("UPDATE expense_report SET status=?, updated=? WHERE id=?",
                (status, datetime.now(timezone.utc).isoformat(), report_id))
            audit("Expense report " + status, report["name"])
            flash({"open": "Report reopened.", "submitted": "Marked as submitted.",
                   "reimbursed": "Marked as reimbursed. These expenses no longer count toward household spending."}[status],
                  "success")

        return mutation(save, "expense_report", report_id=report_id)

    @app.post("/expenses/<report_id>/delete")
    def expense_delete(report_id):
        report = get_report(report_id)
        sql("DELETE FROM expense_item WHERE report=?", (report_id,))
        sql("DELETE FROM expense_report WHERE id=?", (report_id,))
        audit("Expense report deleted", report["name"])
        db().commit()
        flash("Expense report deleted. Its transactions and receipts were kept.", "success")
        return redirect(url_for("expenses"))

    @app.get("/expenses/<report_id>/export")
    def expense_export(report_id):
        report = get_report(report_id)
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["Date", "Merchant", "Category", "Paid with", "Amount", "Receipt", "Bank description"])
        for line in report_lines(report_id):
            writer.writerow([line["posted"], line["merchant"], line["category"], line["account"],
                             f"{Decimal(line['amount']) / 100:.2f}", "yes" if line["receipt"] else "missing", line["memo"]])
        response = app.response_class(out.getvalue(), mimetype="text/csv")
        safe = re.sub(r"[^A-Za-z0-9-]+", "-", report["name"]).strip("-")[:60] or "expense-report"
        response.headers["Content-Disposition"] = f'attachment; filename="{safe}-{report["starts"]}.csv"'
        return response

    @app.get("/expenses/<report_id>/print")
    def expense_print(report_id):
        report = get_report(report_id)
        lines = report_lines(report_id)
        return show("expense_print.html", report=report, lines=lines, summary=report_summary(lines),
                    printed=date.today().isoformat())

    @app.post("/receipts/<receipt_id>/expense")
    def receipt_expense(receipt_id):
        get_receipt(receipt_id)

        def save():
            report_id = request.form.get("report", "")
            sql("DELETE FROM expense_item WHERE kind='receipt' AND ref=?", (receipt_id,))
            if report_id:
                report = get_report(report_id)
                sql("INSERT INTO expense_item (kind, ref, report) VALUES ('receipt', ?, ?)", (receipt_id, report_id))
                flash(f"Added to {report['name']}.", "success")
            else:
                flash("Removed from the expense report.", "success")

        return mutation(save, "receipt_page", receipt_id=receipt_id)

    # ------------------------------------------------------------------ FSA & HRA
    BENEFIT_KINDS = {
        "Health FSA": {"Health"},
        "Limited-purpose FSA": {"Health"},
        "Dependent care FSA": {"Kids"},
        "HRA": {"Health"},
    }
    CLAIM_STATUS = {"to_submit": "To submit", "submitted": "Submitted", "reimbursed": "Reimbursed", "denied": "Denied"}

    def benefit_claims():
        """Entry/receipt id -> (status, claimed amount) for every FSA/HRA claim item."""
        entries, receipts = {}, {}
        for row in sql("""SELECT benefit_item.kind, benefit_item.ref, benefit_item.status, benefit_item.amount,
                                 receipt.entry AS linked
                          FROM benefit_item LEFT JOIN receipt
                          ON benefit_item.kind='receipt' AND receipt.id=benefit_item.ref"""):
            value = (row["status"], row["amount"])
            if row["kind"] == "entry":
                entries[row["ref"]] = value
            else:
                receipts[row["ref"]] = value
                if row["linked"]:
                    entries.setdefault(row["linked"], value)
        return entries, receipts

    def get_benefit(account_id):
        row = sql("SELECT * FROM benefit_account WHERE id=?", (account_id,)).fetchone()
        if not row:
            abort(404)
        return row

    def benefit_lines(account_id):
        lines, seen = [], set()
        for row in sql("""SELECT benefit_item.*, entry.posted, entry.memo, entry.amount AS charge, entry.category,
                                 account.name AS account_name, receipt.id AS receipt_id, receipt.merchant, receipt.mime
                          FROM benefit_item JOIN entry ON benefit_item.kind='entry' AND benefit_item.ref=entry.id
                          JOIN account ON entry.account=account.id LEFT JOIN receipt ON receipt.entry=entry.id
                          WHERE benefit_item.account=?""", (account_id,)):
            seen.add(row["ref"])
            lines.append(dict(row, merchant=row["merchant"] or row["memo"], charge=-row["charge"],
                              paid_with=row["account_name"], receipt=row["receipt_id"]))
        for row in sql("""SELECT benefit_item.*, receipt.purchased, receipt.merchant, receipt.total, receipt.category,
                                 receipt.mime, receipt.entry AS linked, entry.posted, entry.memo, entry.amount AS charge,
                                 account.name AS account_name
                          FROM benefit_item JOIN receipt ON benefit_item.kind='receipt' AND benefit_item.ref=receipt.id
                          LEFT JOIN entry ON receipt.entry=entry.id LEFT JOIN account ON entry.account=account.id
                          WHERE benefit_item.account=?""", (account_id,)):
            if row["linked"] and row["linked"] in seen:
                continue
            lines.append(dict(row, posted=row["posted"] or row["purchased"] or "", merchant=row["merchant"] or "Receipt",
                              charge=-row["charge"] if row["charge"] is not None else (row["total"] or 0),
                              paid_with=row["account_name"] or "Not yet matched to a bank charge",
                              receipt=row["ref"]))
        checks = {row["item"]: row for row in sql(
            """SELECT benefit_eligibility.* FROM benefit_eligibility JOIN benefit_item ON benefit_item.id=benefit_eligibility.item
               WHERE benefit_item.account=?""", (account_id,))}
        for line in lines:
            check = checks.get(line["id"])
            line["check"] = json.loads(check["detail"]) if check else None
            line["check_amount"] = check["eligible"] if check else None
            line["check_source"] = check["source"] if check else None
        lines.sort(key=lambda line: (line["posted"], line["merchant"]))
        return lines

    def benefit_summary(account, lines):
        totals = {key: sum(l["amount"] for l in lines if l["status"] == key) for key in CLAIM_STATUS}
        used = totals["to_submit"] + totals["submitted"] + totals["reimbursed"]
        today = date.today().isoformat()
        days_left = (date.fromisoformat(account["deadline"]) - date.today()).days if account["deadline"] else None
        return dict(totals, used=used, left=account["election"] - used if account["election"] else None,
                    missing=sum(1 for l in lines if not l["receipt"] and l["status"] in ("to_submit", "submitted")),
                    count=len(lines), days_left=days_left,
                    active=account["starts"] <= today <= (account["deadline"] or account["ends"]))

    def open_benefits():
        today = date.today().isoformat()
        return [row for row in sql("SELECT * FROM benefit_account ORDER BY starts DESC, name")
                if row["starts"] <= today <= (row["deadline"] or row["ends"])]

    def benefit_fields(form):
        kind = form.get("kind")
        if kind not in BENEFIT_KINDS:
            raise ValueError("Choose the type of account.")
        starts, ends = day(form.get("starts", "")), day(form.get("ends", ""))
        if ends < starts:
            raise ValueError("The plan year must end after it starts.")
        deadline = day(form["deadline"]) if form.get("deadline", "").strip() else None
        if deadline and deadline < ends:
            raise ValueError("The claim deadline is usually on or after the plan year ends.")
        election = cents(form["election"]) if form.get("election", "").strip() else 0
        return (kind, label(form.get("name", ""), 80), owner_value(form.get("owner", "0")), starts, ends, deadline,
                max(election, 0), form.get("provider", "").strip()[:80])

    @app.route("/benefits", methods=["GET", "POST"])
    def benefits():
        if request.method == "POST":
            try:
                values = benefit_fields(request.form)
                account_id = uuid4().hex
                sql("""INSERT INTO benefit_account (id, kind, name, owner, starts, ends, deadline, election, provider, created)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", (account_id, *values, datetime.now(timezone.utc).isoformat()))
                audit("FSA/HRA account created", values[1])
                db().commit()
                return redirect(url_for("benefit_account", account_id=account_id))
            except ValueError as exc:
                db().rollback()
                flash(str(exc), "error")
                return redirect(url_for("benefits"))
        accounts = []
        for row in sql("SELECT * FROM benefit_account ORDER BY starts DESC, name"):
            accounts.append(dict(row, **benefit_summary(row, benefit_lines(row["id"]))))
        year = date.today().year
        return show("benefits.html", accounts=accounts, kinds=list(BENEFIT_KINDS),
                    default_start=f"{year}-01-01", default_end=f"{year}-12-31", default_deadline=f"{year + 1}-03-31")

    @app.get("/benefits/<account_id>")
    def benefit_account(account_id):
        account = get_benefit(account_id)
        lines = benefit_lines(account_id)
        entries_claimed, receipts_claimed = benefit_claims()
        hints = BENEFIT_KINDS.get(account["kind"], {"Health"})
        candidates = []
        if (account["deadline"] or account["ends"]) >= date.today().isoformat():
            for row in sql("""SELECT entry.id, entry.posted, entry.memo, entry.amount, entry.category,
                                     account.name AS account_name, receipt.id AS receipt, receipt.merchant
                              FROM entry JOIN account ON entry.account=account.id
                              LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
                              LEFT JOIN receipt ON receipt.entry=entry.id
                              WHERE excluded_entry.entry IS NULL AND entry.amount<0 AND entry.posted BETWEEN ? AND ?
                              ORDER BY entry.posted DESC""", (account["starts"], account["ends"])):
                if row["id"] in entries_claimed or row["category"] not in hints | {"Uncategorized", "Shopping", "Personal care"}:
                    continue
                candidates.append(dict(key=f"entry:{row['id']}", posted=row["posted"], merchant=row["merchant"] or row["memo"],
                                       category=row["category"], paid_with=row["account_name"], amount=-row["amount"],
                                       receipt=row["receipt"], likely=row["category"] in hints))
            for row in sql("""SELECT * FROM receipt WHERE entry IS NULL AND total IS NOT NULL
                              AND purchased BETWEEN ? AND ? ORDER BY purchased DESC""", (account["starts"], account["ends"])):
                if row["id"] in receipts_claimed or row["category"] not in hints | {"Uncategorized", "Shopping", "Personal care"}:
                    continue
                candidates.append(dict(key=f"receipt:{row['id']}", posted=row["purchased"], merchant=row["merchant"],
                                       category=row["category"], paid_with="Receipt only", amount=row["total"],
                                       receipt=row["id"], likely=row["category"] in hints))
        return show("benefit_account.html", account=account, lines=lines, summary=benefit_summary(account, lines),
                    ai_name=(text_service() or {}).get("name"),
                    candidates=candidates[:200], statuses=CLAIM_STATUS, kinds=list(BENEFIT_KINDS), hints=sorted(hints))

    def add_benefit_item(account_id, kind, ref):
        if kind == "entry":
            row = sql("SELECT amount FROM entry WHERE id=?", (ref,)).fetchone()
            amount = -row["amount"] if row else None
        else:
            row = sql("SELECT total FROM receipt WHERE id=?", (ref,)).fetchone()
            amount = row["total"] if row else None
        if not amount or amount <= 0:
            return 0
        return sql("""INSERT INTO benefit_item (id, account, kind, ref, amount, created) VALUES (?, ?, ?, ?, ?, ?)
                      ON CONFLICT (kind, ref) DO NOTHING""",
                   (uuid4().hex, account_id, kind, ref, amount, datetime.now(timezone.utc).isoformat())).rowcount

    @app.post("/benefits/<account_id>/add")
    def benefit_add(account_id):
        account = get_benefit(account_id)

        def save():
            items = request.form.getlist("item")
            if not items:
                raise ValueError("Tick at least one expense to add.")
            added = sum(add_benefit_item(account_id, *parse_item(raw)) for raw in items[:500])
            audit("FSA/HRA claim items added", f"{account['name']} · {added}")
            flash(f"{added} expense{'s' if added != 1 else ''} added to {account['name']}.", "success")

        return mutation(save, "benefit_account", account_id=account_id)

    @app.post("/benefits/<account_id>/status")
    def benefit_status(account_id):
        account = get_benefit(account_id)

        def save():
            status = request.form.get("status")
            ids = request.form.getlist("line")
            if status not in CLAIM_STATUS and status != "remove":
                raise ValueError("Choose what to do with the ticked items.")
            if not ids:
                raise ValueError("Tick the items to update.")
            today = date.today().isoformat()
            changed = 0
            for line_id in ids[:500]:
                if status == "remove":
                    changed += sql("DELETE FROM benefit_item WHERE id=? AND account=?", (line_id, account_id)).rowcount
                    continue
                stamp = {"submitted": ", submitted=COALESCE(submitted, ?)", "reimbursed": ", reimbursed=COALESCE(reimbursed, ?)"}
                extra = stamp.get(status, "")
                params = (status, *([today] if extra else []), line_id, account_id)
                changed += sql(f"UPDATE benefit_item SET status=?{extra} WHERE id=? AND account=?", params).rowcount
            claim = request.form.get("claim_ref", "").strip()[:60]
            if claim and status != "remove":
                for line_id in ids[:500]:
                    sql("UPDATE benefit_item SET claim_ref=? WHERE id=? AND account=?", (claim, line_id, account_id))
            word = "removed" if status == "remove" else f"marked {CLAIM_STATUS[status].lower()}"
            audit("FSA/HRA claim items updated", f"{account['name']} · {changed} {word}")
            flash(f"{changed} item{'s' if changed != 1 else ''} {word}."
                  + (" Categorize the reimbursement deposit as Transfer." if status == "reimbursed" else ""), "success")

        return mutation(save, "benefit_account", account_id=account_id)

    @app.post("/benefits/<account_id>/line/<line_id>")
    def benefit_line(account_id, line_id):
        get_benefit(account_id)

        def save():
            amount = cents(request.form.get("amount", ""))
            if amount <= 0:
                raise ValueError("Enter the eligible amount.")
            sql("UPDATE benefit_item SET amount=?, claim_ref=? WHERE id=? AND account=?",
                (amount, request.form.get("claim_ref", "").strip()[:60], line_id, account_id))

        return mutation(save, "benefit_account", account_id=account_id)

    @app.post("/benefits/<account_id>/check")
    def benefit_check(account_id):
        get_benefit(account_id)
        if not text_service():
            flash("Add an AI service under Admin → AI services first.", "error")
            return redirect(url_for("benefit_account", account_id=account_id))
        wanted = request.form.get("line")
        lines = [l for l in benefit_lines(account_id) if l["status"] == "to_submit" and l["receipt"]
                 and (l["id"] == wanted if wanted else l["check"] is None)][:10]
        done = sum(1 for l in lines if check_claim(l["id"]) is not None)
        db().commit()
        flash(f"Checked {done} receipt{'s' if done != 1 else ''} for eligible items." if done else
              "Nothing could be checked. Only receipts with readable line items can be checked.",
              "success" if done else "error")
        return redirect(url_for("benefit_account", account_id=account_id))

    @app.post("/benefits/<account_id>/edit")
    def benefit_edit(account_id):
        get_benefit(account_id)

        def save():
            values = benefit_fields(request.form)
            sql("""UPDATE benefit_account SET kind=?, name=?, owner=?, starts=?, ends=?, deadline=?, election=?, provider=?
                   WHERE id=?""", (*values, account_id))
            flash("Account details saved.", "success")

        return mutation(save, "benefit_account", account_id=account_id)

    @app.post("/benefits/<account_id>/delete")
    def benefit_delete(account_id):
        account = get_benefit(account_id)
        sql("DELETE FROM benefit_item WHERE account=?", (account_id,))
        sql("DELETE FROM benefit_account WHERE id=?", (account_id,))
        audit("FSA/HRA account deleted", account["name"])
        db().commit()
        flash("Account deleted. Its transactions and receipts were kept.", "success")
        return redirect(url_for("benefits"))

    @app.get("/benefits/<account_id>/export")
    def benefit_export(account_id):
        account = get_benefit(account_id)
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["Date of service/purchase", "Provider or store", "Category", "Eligible amount", "Charge",
                         "Status", "Claim number", "Receipt", "Paid with"])
        for l in benefit_lines(account_id):
            writer.writerow([l["posted"], l["merchant"], l["category"], f"{Decimal(l['amount']) / 100:.2f}",
                             f"{Decimal(l['charge']) / 100:.2f}", CLAIM_STATUS[l["status"]], l["claim_ref"],
                             "yes" if l["receipt"] else "missing", l["paid_with"]])
        response = app.response_class(out.getvalue(), mimetype="text/csv")
        safe = re.sub(r"[^A-Za-z0-9-]+", "-", account["name"]).strip("-")[:60] or "fsa"
        response.headers["Content-Disposition"] = f'attachment; filename="{safe}-claims.csv"'
        return response

    @app.get("/benefits/<account_id>/print")
    def benefit_print(account_id):
        account = get_benefit(account_id)
        lines = benefit_lines(account_id)
        wanted = request.args.get("status", "to_submit")
        chosen = [l for l in lines if wanted == "all" or l["status"] == wanted]
        return show("benefit_print.html", account=account, lines=chosen, wanted=wanted, statuses=CLAIM_STATUS,
                    total=sum(l["amount"] for l in chosen), printed=date.today().isoformat())

    @app.post("/receipts/<receipt_id>/benefit")
    def receipt_benefit(receipt_id):
        get_receipt(receipt_id)

        def save():
            account_id = request.form.get("benefit", "")
            sql("DELETE FROM benefit_item WHERE kind='receipt' AND ref=? AND status='to_submit'", (receipt_id,))
            if account_id:
                account = get_benefit(account_id)
                if add_benefit_item(account_id, "receipt", receipt_id):
                    item = sql("SELECT id FROM benefit_item WHERE kind='receipt' AND ref=?", (receipt_id,)).fetchone()
                    amount = check_claim(item["id"])
                    flash(f"Added to {account['name']} as a claim to submit"
                          + (f"; {money(amount)} looks eligible." if amount is not None else "."), "success")
                else:
                    raise ValueError("Save the receipt total first, or it is already claimed.")
            else:
                flash("Removed from the FSA/HRA account.", "success")

        return mutation(save, "receipt_page", receipt_id=receipt_id)

    # ------------------------------------------------------------------ AI helpers
    def text_service():
        """The first enabled AI service, as a plain dict, for text questions (not receipts)."""
        for row in ai_rows():
            if row["enabled"]:
                return dict(kind=row["kind"], name=row["name"], url=row["url"], model=row["model"],
                            secret=service_secret(row), context=row["context"])
        if not ai_rows():
            if os.environ.get("OLLAMA_URL"):
                return dict(kind="ollama", name="Ollama", url=os.environ["OLLAMA_URL"],
                            model=os.environ.get("OLLAMA_MODEL") or receipt_ocr.DEFAULT_OLLAMA_MODEL, secret=None,
                            context=receipt_ocr.env_context())
            if receipt_ocr.claude_enabled():
                return dict(kind="claude", name="Claude", url="", model=os.environ.get("RECEIPT_MODEL")
                            or receipt_ocr.DEFAULT_CLAUDE_MODEL, secret=None)
        return None

    def refresh_suggestions(limit=40):
        """Ask the AI about uncategorized descriptions it hasn't seen yet. Returns how many were suggested."""
        service = text_service()
        if not service:
            return 0
        # One question per merchant (its latest description), not one per transaction.
        rows = [(group["memo"], group["total"], group["kind"]) for group in uncategorized_groups() if not group["suggested"]][:limit]
        if not rows:
            return 0
        try:
            found = ai_helpers.suggest_categories(service, rows)
        except Exception as exc:  # AI is optional: never break an import over it
            app.logger.warning("Category suggestions failed: %s", exc)
            return 0
        now = datetime.now(timezone.utc).isoformat()
        for memo, (category, merchant) in found.items():
            sql("""INSERT INTO category_suggestion VALUES (?, ?, ?, ?, ?) ON CONFLICT (memo)
                   DO UPDATE SET category=excluded.category, merchant=excluded.merchant,
                   source=excluded.source, created=excluded.created""", (memo, category, merchant, service["name"], now))
        return len(found)

    def check_claim(item_id):
        """Ask the AI which receipt line items on an FSA/HRA claim are eligible and set the eligible amount."""
        row = sql("""SELECT benefit_item.*, benefit_account.kind AS account_kind FROM benefit_item
                     JOIN benefit_account ON benefit_item.account=benefit_account.id WHERE benefit_item.id=?""",
                  (item_id,)).fetchone()
        if not row:
            return None
        if row["kind"] == "receipt":
            receipt = sql("SELECT * FROM receipt WHERE id=?", (row["ref"],)).fetchone()
        else:
            receipt = sql("SELECT * FROM receipt WHERE entry=?", (row["ref"],)).fetchone()
        items = json.loads(receipt["items"] or "[]") if receipt else []
        service = text_service()
        if not service or not items:
            return None
        try:
            checked = ai_helpers.check_eligibility(service, row["account_kind"], receipt["merchant"], items)
        except Exception as exc:
            app.logger.warning("Eligibility check failed: %s", exc)
            return None
        if not checked:
            return None
        amount = ai_helpers.eligible_amount(checked, receipt["total"], receipt["tax"])
        sql("""INSERT INTO benefit_eligibility VALUES (?, ?, ?, ?, ?) ON CONFLICT (item)
               DO UPDATE SET detail=excluded.detail, eligible=excluded.eligible, source=excluded.source,
               created=excluded.created""",
            (item_id, json.dumps(checked), amount, service["name"], datetime.now(timezone.utc).isoformat()))
        if amount and row["status"] == "to_submit":
            sql("UPDATE benefit_item SET amount=? WHERE id=?", (amount, item_id))
        return amount

    # ------------------------------------------------------------------ ask a question
    def merchant_names():
        return {row["memo"]: row["merchant"] for row in sql("SELECT memo, merchant FROM category_suggestion WHERE merchant<>''")}

    def matches_merchant(row, needle, names):
        if not needle:
            return True
        needle = needle.casefold()
        haystack = " ".join((row["memo"], names.get(row["memo"], ""), merchant_key(row["memo"]))).casefold()
        if needle in haystack or any(alias in haystack for alias in merchant_aliases(needle)):
            return True
        squashed = re.sub(r"[^a-z0-9]", "", needle)
        return bool(squashed) and squashed in re.sub(r"[^a-z0-9]", "", haystack)

    _AMOUNT_QUERY = re.compile(r"^-?\s*\$?\s*-?\s*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(\.[0-9]{1,2})?$")

    def matches_search(row, needle, names):
        """A description or merchant match, or an amount: "45.12" finds $45.12 in or out, and
        "45" or "$45" finds anything from $45.00 to $45.99."""
        found = _AMOUNT_QUERY.match(needle.strip())
        if found:
            whole = int(found.group(1).replace(",", ""))
            if found.group(2):
                if abs(row["amount"]) == whole * 100 + int(found.group(2)[1:].ljust(2, "0")):
                    return True
            elif abs(row["amount"]) // 100 == whole:
                return True
        if matches_merchant(row, needle, names):
            return True
        folded, keys = needle.casefold(), row.keys()  # a dict, or a database row without tags and notes
        notes = (row["notes"] if "notes" in keys else "") or ""
        tags = (row["tags"] if "tags" in keys else ()) or ()
        return folded in notes.casefold() or any(folded in t.casefold() for t in tags)

    def fmt_period(start, end):
        a, b = date.fromisoformat(start), date.fromisoformat(end)
        if a.year == b.year:
            return f"{a:%b} {a.day} – {b:%b} {b.day}, {b.year}"
        return f"{a:%b} {a.day}, {a.year} – {b:%b} {b.day}, {b.year}"

    def question_rows(spec, start, end, names):
        owner = None
        if spec["owner"] != "all" and g.user["slot"]:
            owner = g.user["slot"] if spec["owner"] == "mine" else 3 - g.user["slot"]
        account_id = None
        if spec["account"]:
            row = sql("SELECT id FROM account WHERE name=?", (spec["account"],)).fetchone()
            account_id = row["id"] if row else None
        result = []
        for row in activity_rows(start, end, owner=owner, account=account_id):
            if spec["categories"] and row["category"] not in spec["categories"]:
                continue
            if not matches_merchant(row, spec["merchant"], names):
                continue
            if spec["measure"] == "income":
                if row["category"] != "Income":
                    continue
                value = row["amount"]
            else:
                if not is_spending(row):
                    continue
                value = -row["amount"]
            result.append(dict(row, value=value, name=names.get(row["memo"]) or merchant_key(row["memo"])))
        return result, account_id, owner

    def answer_question(spec):
        names = merchant_names()
        rows, account_id, owner = question_rows(spec, spec["start"], spec["end"], names)
        total = sum(r["value"] for r in rows)
        verb = "received" if spec["measure"] == "income" else "spent"
        what = ""
        if spec["measure"] == "income":
            what = " in income"
        elif spec["categories"]:
            what = " on " + ", ".join(spec["categories"][:-1]) + (" and " if len(spec["categories"]) > 1 else "") + spec["categories"][-1]
        if spec["merchant"]:
            what += f" {'from' if spec['measure'] == 'income' else 'at'} {spec['merchant']}"
        if spec["account"]:
            what += f" with {spec['account']}"
        who = {"mine": "You", "spouse": owner_labels().get(owner, "Your spouse")}.get(spec["owner"], "You")
        period = fmt_period(spec["start"], spec["end"])
        answer = dict(spec=spec, rows=[], groups=[], total=total, count=len(rows), period=period, verb=verb,
                      what=what.strip(), who=who)
        if spec["intent"] == "compare":
            before, _, _ = question_rows(spec, spec["compare"][0], spec["compare"][1], names)
            before_total = sum(r["value"] for r in before)
            change = total - before_total
            answer.update(before_total=before_total, change=change, before_period=fmt_period(*spec["compare"]),
                          pct=(change / before_total) if before_total else None)
            now_by, then_by = {}, {}
            for r in rows:
                now_by[r["category"]] = now_by.get(r["category"], 0) + r["value"]
            for r in before:
                then_by[r["category"]] = then_by.get(r["category"], 0) + r["value"]
            diffs = [dict(name=k, now=now_by.get(k, 0), then=then_by.get(k, 0), change=now_by.get(k, 0) - then_by.get(k, 0))
                     for k in set(now_by) | set(then_by)]
            answer["groups"] = sorted(diffs, key=lambda d: -abs(d["change"]))[:8]
            answer["headline"] = (f"{who} {verb} {money(total)}{' ' + what.strip() if what else ''} in {period}, "
                                  f"{'up' if change > 0 else 'down'} {money(abs(change))}"
                                  + (f" ({abs(answer['pct']) * 100:.0f}%)" if answer["pct"] is not None else "")
                                  + f" from {money(before_total)} in {answer['before_period']}." if change else
                                  f"{who} {verb} {money(total)}{' ' + what.strip() if what else ''} in both periods.")
        else:
            answer["headline"] = (f"{who} {verb} {money(total)}{' ' + what.strip() if what else ''} from {period}"
                                  f" across {len(rows)} transaction{'s' if len(rows) != 1 else ''}."
                                  if rows else f"No {'income' if spec['measure'] == 'income' else 'spending'}"
                                  f"{' ' + what.strip() if what else ''} found from {period}.")
            if spec["intent"] in ("total", "breakdown"):
                key = {"category": lambda r: r["category"], "merchant": lambda r: r["name"],
                       "month": lambda r: r["posted"][:7], "account": lambda r: r["account_name"]}[spec["group_by"]]
                groups = {}
                for r in rows:
                    bucket = groups.setdefault(key(r), dict(name=key(r), total=0, count=0))
                    bucket["total"] += r["value"]
                    bucket["count"] += 1
                ordered = sorted(groups.values(), key=(lambda b: b["name"]) if spec["group_by"] == "month" else (lambda b: -b["total"]))
                answer["groups"] = ordered if spec["intent"] == "breakdown" else ordered[:5]
            if spec["intent"] == "largest":
                answer["rows"] = sorted(rows, key=lambda r: -r["value"])[:spec["limit"]]
                answer["headline"] = (f"The {len(answer['rows'])} largest {'payments' if spec['measure'] == 'income' else 'purchases'}"
                                      f"{' ' + what.strip() if what else ''} from {period}, out of {len(rows)} totaling {money(total)}."
                                      if rows else answer["headline"])
            elif spec["intent"] == "transactions":
                answer["rows"] = rows[:100]
        months = max(1, (date.fromisoformat(spec["end"]) - date.fromisoformat(spec["start"])).days / 30.44)
        answer["per_month"] = int(total / months) if months >= 1.5 and spec["intent"] != "compare" else None
        # Links from the answer (the whole report, or one category) keep its accounts, owner and merchant,
        # so the report shows the same transactions the answer counted.
        answer["scope"] = {k: v for k, v in dict(account=account_id, q=spec["merchant"] or None,
                                                  view=spec["owner"] if spec["owner"] != "all" and g.user["slot"] else None).items() if v}
        answer["report_url"] = url_for("reports", start=spec["start"], end=spec["end"], category=spec["categories"] or None,
                                       group=spec["group_by"] if spec["intent"] == "breakdown" else None, **answer["scope"])
        return answer

    EXAMPLES = ["How much did we spend eating out this summer?", "What did we spend at Costco this year?",
                "Where did our money go last month?", "Groceries this month vs last month",
                "Biggest purchases in the last 90 days", "How much income did we get this year?"]

    @app.get("/ask")
    def ask():
        question = request.args.get("q", "").strip()[:300]
        answer = error = None
        if question:
            service = text_service()
            if not service:
                error = "Set up an AI service under Admin → AI services to ask questions."
            else:
                accounts = [row["name"] for row in sql("SELECT name FROM account ORDER BY name")]
                spouse = owner_labels().get(3 - g.user["slot"]) if g.user["slot"] else None
                try:
                    spec = ai_helpers.interpret_question(service, question, date.today(), accounts,
                                                         g.user["name"], spouse)
                    answer = answer_question(spec)
                    history = [q for q in session.get("asked", []) if q != question]
                    session["asked"] = [question] + history[:5]
                except ValueError as exc:
                    error = str(exc)
                except Exception as exc:  # the AI service failed or returned something unusable
                    app.logger.warning("Question failed: %s", exc)
                    error = (f"{service['name']} is still loading its model. Ask again in a moment."
                             if "too long" in str(exc) else
                             f"{service['name']} couldn't answer just now. Try again, or check it under Admin → AI services.")
        return show("ask.html", question=question, answer=answer, error=error, examples=EXAMPLES,
                    recent=session.get("asked", []), ai_name=(text_service() or {}).get("name"))

    # ------------------------------------------------------------------ monthly summary
    def short_range(start, end):
        a, b = date.fromisoformat(start), date.fromisoformat(end)
        return f"{a:%b} {a.day}–{b.day}" if a.month == b.month else f"{a:%b} {a.day}–{b:%b} {b.day}"

    def pct_change(now, before):
        if not before:
            return None
        return round(100 * (now - before) / before)

    def month_facts(owner=None, today=None):
        """Everything worth saying about the month so far, computed from the ledger."""
        today = today or date.today()
        first = today.replace(day=1)
        prev_first = (first - timedelta(days=1)).replace(day=1)
        prev_end = min(prev_first + timedelta(days=today.day - 1), first - timedelta(days=1))
        now_rows = month_rows(first.isoformat(), today.isoformat(), owner=owner)
        prev_rows = month_rows(prev_first.isoformat(), prev_end.isoformat(), owner=owner)

        def totals(rows):
            spent, income, by_cat = 0, 0, {}
            for r in rows:
                if r["category"] == "Income":
                    income += r["amount"]
                elif is_spending(r):
                    spent -= r["amount"]
                    by_cat[r["category"]] = by_cat.get(r["category"], 0) - r["amount"]
            return spent, income, by_cat

        spent, income, by_cat = totals(now_rows)
        prev_spent, prev_income, prev_cat = totals(prev_rows)
        period, prev_period = short_range(first.isoformat(), today.isoformat()), short_range(prev_first.isoformat(), prev_end.isoformat())
        ahead = paid_ahead(now_rows)
        f = dict(month=f"{first:%B}", period=period, ahead=ahead, spent=spent, income=income, prev_period=prev_period,
                 prev_spent=prev_spent, change=pct_change(spent, prev_spent), count=sum(1 for r in now_rows if is_spending(r)))
        lines = []
        if not now_rows:
            lines.append(f"No transactions yet for {period}.")
            return f, lines
        change = f", {'up' if f['change'] > 0 else 'down'} {abs(f['change'])}%" if f["change"] else ""
        lines.append(f"Spending {period}: {money(spent)} ({prev_period}: {money(prev_spent)}{change})")
        if income:
            rate = round(100 * (income - spent) / income)
            f["rate"] = rate
            lines.append(f"Income {period}: {money(income)}" + (
                f" (including {money(ahead['amount'])} paid {ahead['days']}, which counts toward {first:%B})" if ahead else "") + "; " + (f"{rate}% of it left after spending" if rate >= 0
                                                                   else f"spending was {abs(rate)}% more than income"))
        top = sorted(by_cat.items(), key=lambda kv: -kv[1])[:3]
        f["top"] = top
        if top:
            lines.append("Biggest categories: " + "; ".join(f"{c} {money(v)}" for c, v in top))
        jumps = []
        for c, v in by_cat.items():
            before = prev_cat.get(c, 0)
            if v - before >= 5000 and (not before or (v - before) / before >= 0.25):
                jumps.append((c, v, before))
        jumps.sort(key=lambda j: -(j[1] - j[2]))
        f["jumps"] = jumps[:2]
        for c, v, before in jumps[:2]:
            lines.append(f"{c} rose to {money(v)} from {money(before)} in {prev_period}")
        # Categories that came down: the wins worth celebrating.
        drops = [(c, by_cat.get(c, 0), before) for c, before in prev_cat.items()
                 if before - by_cat.get(c, 0) >= 2500 and (before - by_cat.get(c, 0)) / before >= 0.2]
        drops.sort(key=lambda d: -(d[2] - d[1]))
        f["drops"] = drops[:3]
        for c, v, before in drops[:3]:
            lines.append(f"{c} fell to {money(v)} from {money(before)} in {prev_period}, {money(before - v)} less")
        biggest = sorted((r for r in now_rows if is_spending(r)), key=lambda r: r["amount"])[:2]
        names = merchant_names()
        f["biggest"] = [(names.get(r["memo"]) or merchant_key(r["memo"]), -r["amount"], r["work"]) for r in biggest]
        if biggest:
            lines.append("Largest purchases: " + "; ".join(
                f"{n} {money(v)}" + (" (work expense, to be reimbursed)" if w else "") for n, v, w in f["biggest"]))
        budget_list, _, _ = budget_rows(first, (first + timedelta(days=32)).replace(day=1) - timedelta(days=1), owner=owner)
        over = [b for b in budget_list if b["status"] == "over"]
        close = [b for b in budget_list if b["status"] == "close"]
        f["over"], f["close"] = over, close
        if over:
            lines.append("Over budget: " + "; ".join(f"{b['category']} by {money(-b['left'])}" for b in over))
        if close:
            lines.append("Close to budget: " + "; ".join(f"{b['category']} with {money(b['left'])} left" for b in close))
        increases = [r for r in recurring_charges() if r["active"] and r["increase"] and r["last_date"] >= first.isoformat()]
        f["increases"] = increases
        for r in increases[:2]:
            lines.append(f"{r['name']} price went up from {money(r['increase'][0])} to {money(r['increase'][1])}")
        fsa = [b for b in inbox_items(full=False)["fsa"]]
        f["fsa"] = fsa
        for b in fsa[:1]:
            lines.append(f"{b['name']}: {money(b['total'])} of claims not yet submitted"
                         + (f", deadline {b['deadline']}" if b["deadline"] and b["days_left"] <= 60 else ""))
        paid = funds_paid(first.isoformat(), today.isoformat(), owner)
        f["funds_paid"] = paid
        if paid:
            lines.append(f"Paid from gift or set-aside funds, not counted in spending above: {money(paid)}")
        uncategorized = sum(1 for r in now_rows if r["category"] == "Uncategorized")
        f["uncategorized"] = uncategorized
        if uncategorized:
            lines.append(f"{uncategorized} transactions this month are still uncategorized")
        return f, lines

    def plain_summary(f):
        """The no-AI summary: plain sentences built straight from the facts."""
        if not f.get("spent") and not f.get("income"):
            return f"Nothing recorded yet for {f['period']}."
        change = f.get("change")
        if change and change < 0:
            parts = [f"Nice work: you've spent {money(f['spent'])} so far in {f['month']}, "
                     f"{abs(change)}% less than the same days last month."]
        else:
            parts = [f"You've spent {money(f['spent'])} so far in {f['month']}"
                     + (f", {change}% more than the same days last month." if change else ".")]
        if f.get("drops"):
            c, v, before = f["drops"][0]
            parts.append(f"{c} is down to {money(v)} from {money(before)}.")
        if f.get("top"):
            c, v = f["top"][0]
            parts.append(f"{c} is the biggest category at {money(v)}.")
        if f.get("jumps"):
            c, v, before = f["jumps"][0]
            parts.append(f"{c} is up to {money(v)} from {money(before)}.")
        if f.get("over"):
            parts.append("Worth a look: " + ", ".join(b["category"] for b in f["over"]) + " went past budget.")
        if f.get("increases"):
            r = f["increases"][0]
            parts.append(f"{r['name']} went up from {money(r['increase'][0])} to {money(r['increase'][1])}.")
        if f.get("funds_paid"):
            parts.append(f"{money(f['funds_paid'])} was paid from funds and isn't counted.")
        if "rate" in f and f["rate"] is not None:
            parts.append(f"{f['rate']}% of this month's income is left after spending." if f["rate"] >= 0 else
                         f"Spending is {abs(f['rate'])}% more than income so far.")
        return " ".join(parts)

    def summary_key(owner):
        return f"{date.today():%Y-%m}:{owner if owner is not None else 'all'}"

    def facts_digest(lines):
        return hashlib.sha256("\n".join(lines).encode()).hexdigest()[:16]

    def write_ai_summary(owner=None):
        """Ask the AI to rewrite today's facts and cache it. Returns (text or None, error or None)."""
        service = text_service()
        if not service:
            return None, "No AI service is set up."
        f, lines = month_facts(owner)
        if len(lines) < 2:
            return None, "Not enough this month to summarize yet."
        try:
            text = ai_helpers.write_summary(service, lines)
        except Exception as exc:
            app.logger.warning("Summary failed: %s", exc)
            return None, str(exc) if "numbers" in str(exc) else f"{service['name']} couldn't write the summary just now."
        sql("""INSERT INTO summary_cache VALUES (?, ?, ?, ?, ?) ON CONFLICT (key)
               DO UPDATE SET digest=excluded.digest, text=excluded.text, source=excluded.source, created=excluded.created""",
            (summary_key(owner), facts_digest(lines), text, service["name"], datetime.now().astimezone().isoformat()))
        return text, None

    def current_summary(owner=None, facts=None):
        f, lines = facts or month_facts(owner)
        cached = sql("SELECT * FROM summary_cache WHERE key=?", (summary_key(owner),)).fetchone()
        fresh = cached is not None and cached["digest"] == facts_digest(lines)
        return dict(text=cached["text"] if fresh else plain_summary(f), ai=fresh, source=cached["source"] if fresh else None,
                    created=cached["created"] if fresh else None, stale=cached is not None and not fresh,
                    lines=lines, month=f["month"], can_write=text_service() is not None and len(lines) >= 2)

    @app.post("/summary/refresh")
    def summary_refresh():
        rate_limit(f"summary:{g.user['id']}", 6)
        clause, params = scope_clause()
        text, error = write_ai_summary(params[0] if params else None)
        db().commit()
        if error:
            flash(f"Kept the plain summary: {error}", "error")
        return redirect(url_for("dashboard", view=requested_scope() if requested_scope() != "all" else None))

    @app.cli.command("summarize")
    def summarize_cli():
        """Write this month's AI summary for the combined household (run nightly from cron)."""
        apply_zone()
        with app.test_request_context():
            g.user = None
            text, error = write_ai_summary(None)
            db().commit()
        click.echo(text or f"Skipped: {error}")

    # ------------------------------------------------------------------ funds (gifts, windfalls)
    def fund_map():
        """Entry id -> (fund name, role) for every transaction tied to a fund."""
        return {row["entry"]: (row["name"], row["role"]) for row in sql(
            "SELECT fund_item.entry, fund_item.role, fund.name FROM fund_item JOIN fund ON fund.id=fund_item.fund")}

    def get_fund(fund_id):
        row = sql("SELECT * FROM fund WHERE id=?", (fund_id,)).fetchone()
        if not row:
            abort(404)
        return row

    def fund_lines(fund_id):
        return [dict(row) for row in sql(
            """SELECT fund_item.role, entry.id, entry.posted, entry.memo, entry.amount, entry.category,
                      account.name AS account_name, account.id AS account_id
               FROM fund_item JOIN entry ON entry.id=fund_item.entry JOIN account ON account.id=entry.account
               WHERE fund_item.fund=? ORDER BY entry.posted, entry.id""", (fund_id,))]

    def fund_summary(fund, lines):
        received = fund["extra"] + sum(l["amount"] for l in lines if l["role"] == "source")
        spent = -sum(l["amount"] for l in lines if l["role"] == "spend")
        return dict(received=received, spent=spent, left=received - spent,
                    since=min((l["posted"] for l in lines if l["role"] == "source"), default=fund["created"][:10]))

    def funds_paid(start, end, owner=None):
        """Spending paid from funds in a period (left out of regular totals), for transparency."""
        return sum(-r["amount"] for r in activity_rows(start, end, owner=owner, include_funds=True)
                   if r.get("fund_role") == "spend")

    @app.route("/funds", methods=["GET", "POST"])
    def funds():
        if request.method == "POST":
            try:
                name = label(request.form.get("name", ""), 80)
                source = request.form.get("source") or None
                extra = cents(request.form["extra"]) if request.form.get("extra", "").strip() else 0
                if not source and extra <= 0:
                    raise ValueError("Pick the deposit the money arrived in, or enter the amount.")
                fund_id = uuid4().hex
                sql("INSERT INTO fund VALUES (?, ?, ?, ?, ?)", (fund_id, name, request.form.get("notes", "").strip()[:500],
                                                               max(extra, 0), datetime.now(timezone.utc).isoformat()))
                if source:
                    row = sql("SELECT id, amount FROM entry WHERE id=? AND amount>0", (source,)).fetchone()
                    if not row:
                        raise ValueError("Choose a deposit (money coming in).")
                    sql("INSERT INTO fund_item VALUES (?, ?, 'source') ON CONFLICT (entry) DO NOTHING", (source, fund_id))
                    if request.form.get("label_gift"):
                        sql("UPDATE entry SET category='Gift received' WHERE id=?", (source,))
                audit("Fund created", name)
                db().commit()
                return redirect(url_for("fund_page", fund_id=fund_id))
            except ValueError as exc:
                db().rollback()
                flash(str(exc), "error")
                return redirect(url_for("funds"))
        rows = []
        for fund in sql("SELECT * FROM fund ORDER BY created DESC"):
            rows.append(dict(fund, **fund_summary(fund, fund_lines(fund["id"]))))
        taken = fund_map()
        deposits = [dict(row) for row in sql(
            """SELECT entry.id, entry.posted, entry.memo, entry.amount, entry.category, account.name AS account_name
               FROM entry JOIN account ON account.id=entry.account
               LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
               WHERE excluded_entry.entry IS NULL AND entry.amount>=50000 AND entry.posted>=?
               ORDER BY entry.amount DESC LIMIT 40""", ((date.today() - timedelta(days=365)).isoformat(),))
            if row["id"] not in taken and account_kind(row) != "transfer-in"]
        return show("funds.html", funds=rows, deposits=deposits)

    def account_kind(row):
        # The receiving side of a move between your own accounts isn't new money.
        memo = row["memo"].casefold()
        return "transfer-in" if ("transfer from" in memo or "online transfer" in memo) and row["category"] == "Transfer" else ""

    @app.get("/funds/<fund_id>")
    def fund_page(fund_id):
        fund = get_fund(fund_id)
        lines = fund_lines(fund_id)
        summary = fund_summary(fund, lines)
        taken = fund_map()
        candidates = [dict(row) for row in sql(
            """SELECT entry.id, entry.posted, entry.memo, entry.amount, entry.category, account.name AS account_name
               FROM entry JOIN account ON account.id=entry.account
               LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
               WHERE excluded_entry.entry IS NULL AND entry.amount<0 AND entry.posted>=?
               ORDER BY entry.amount, entry.posted DESC LIMIT 150""", (summary["since"],))
            if row["id"] not in taken and row["category"] not in NON_SPENDING]
        return show("fund.html", fund=fund, lines=lines, summary=summary, candidates=candidates[:60])

    @app.post("/funds/<fund_id>/<action>")
    def fund_action(fund_id, action):
        fund = get_fund(fund_id)

        def save():
            if action == "add":
                ids = request.form.getlist("entry")[:200]
                if not ids:
                    raise ValueError("Tick the purchases paid with this money.")
                added = 0
                for entry_id in ids:
                    if sql("SELECT 1 FROM entry WHERE id=?", (entry_id,)).fetchone():
                        added += sql("INSERT INTO fund_item VALUES (?, ?, 'spend') ON CONFLICT (entry) DO NOTHING",
                                     (entry_id, fund_id)).rowcount
                audit("Fund updated", f"{fund['name']} · {added} purchases")
                flash(f"{added} purchase{'s' if added != 1 else ''} marked as paid from {fund['name']}. "
                      "They no longer count in your regular spending and cash flow.", "success")
            elif action == "remove":
                sql("DELETE FROM fund_item WHERE entry=? AND fund=?", (request.form.get("entry", ""), fund_id))
            elif action == "edit":
                extra = cents(request.form["extra"]) if request.form.get("extra", "").strip() else 0
                sql("UPDATE fund SET name=?, notes=?, extra=? WHERE id=?",
                    (label(request.form.get("name", ""), 80), request.form.get("notes", "").strip()[:500], max(extra, 0), fund_id))
                flash("Fund saved.", "success")
            elif action == "delete":
                sql("DELETE FROM fund_item WHERE fund=?", (fund_id,))
                sql("DELETE FROM fund WHERE id=?", (fund_id,))
                audit("Fund deleted", fund["name"])
                flash("Fund deleted. Its transactions count as regular spending again.", "success")
            else:
                abort(404)

        return mutation(save, "funds" if action == "delete" else "fund_page", **({} if action == "delete" else {"fund_id": fund_id}))

    # ------------------------------------------------------------------ inbox
    def dismissed(kind):
        return {row["key"] for row in sql("SELECT key FROM dismissal WHERE kind=?", (kind,))}

    def inbox_items(full=True):
        today = date.today()
        items = {}
        groups = uncategorized_groups()
        items["uncategorized"] = groups[:40]
        items["uncategorized_groups"] = len(groups)
        items["review"] = list(sql("SELECT * FROM receipt WHERE status='review' ORDER BY uploaded DESC"))
        skip = dismissed("receipt")
        items["unmatched"] = [row for row in sql(
            """SELECT * FROM receipt WHERE status='confirmed' AND entry IS NULL AND purchased<=?
               ORDER BY purchased""", ((today - timedelta(days=10)).isoformat(),)) if row["id"] not in skip]
        items["bills"] = list(sql(
            """SELECT bill.*, account.name AS account_name FROM bill JOIN account ON bill.account=account.id
               WHERE active=1 AND due<=? ORDER BY due""", ((today + timedelta(days=7)).isoformat(),)))
        stale = (today - timedelta(days=3)).isoformat()
        items["connections"] = [
            row for row in sql("SELECT * FROM bank_connection")
            if (row["last_status"] and not row["last_status"][:1].isdigit() and not row["last_status"].startswith("No bank"))
            or (row["last_status"] and "Bank messages:" in row["last_status"])
            or (row["last_sync"] and row["last_sync"][:10] < stale)]
        items["stale_banks"] = stale_banks()
        items["gaps"] = missing_transactions(today)
        items["low"] = low_balance_warnings(today)
        items["simplefin_site"] = simplefin_site()
        items["transfers"] = [grp for grp in outside_groups(2) if not grp["decided"]] if full else []
        items["fsa"] = []
        for row in sql("""SELECT benefit_account.id, benefit_account.name, benefit_account.deadline,
                                 benefit_account.ends, COUNT(*) AS n, SUM(benefit_item.amount) AS total
                          FROM benefit_item JOIN benefit_account ON benefit_item.account=benefit_account.id
                          WHERE benefit_item.status='to_submit'
                          GROUP BY benefit_account.id, benefit_account.name, benefit_account.deadline, benefit_account.ends"""):
            last_day = row["deadline"] or row["ends"]
            days_left = (date.fromisoformat(last_day) - today).days
            missing = sum(1 for l in benefit_lines(row["id"]) if l["status"] == "to_submit" and not l["receipt"])
            items["fsa"].append(dict(id=row["id"], name=row["name"], deadline=row["deadline"], count=row["n"],
                                     total=row["total"], missing=missing, days_left=days_left,
                                     urgent=days_left <= 30))
        items["business"] = biz.attention(today)
        items["closings"] = home["closings"](today)
        first, last = month_range()
        budgets_now, _, _ = budget_rows(first, last)
        items["budgets"] = [b for b in budgets_now if b["status"] in ("over", "close")]
        if full:
            charges = recurring_charges()
            found = [r for r in charges if r["active"] and r["state"] is None]
            skip = dismissed("increase")
            items["increases"] = [r for r in charges if r["active"] and r["increase"]
                                  and f"{r['key']}:{r['last_date']}" not in skip]
            items["suggestions"] = [r for r in found if r["bill_cadence"]][:8]
            subs = subscription_rows(charges_found=charges)
            items["subscriptions"] = subscription_reminders(subs)
            items["stale_subscriptions"] = [s for s in subs if s["stale"]]
        return items

    def attention_count(items):
        return (sum(1 for b in items.get("fsa", []) if b["urgent"])  # only nag near the claim deadline
                + len(items["uncategorized"]) + len(items["review"]) + len(items["unmatched"]) + len(items["bills"])
                + len(items["connections"]) + len(items.get("stale_banks", [])) + len(items.get("gaps", [])) + (1 if items.get("transfers") else 0)
                + len(items.get("low", []))
                + len(items["budgets"]) + len(items.get("increases", [])) + len(items.get("subscriptions", []))
                + len(items.get("business", [])) + len(items.get("closings", [])))

    @app.get("/inbox")
    def inbox():
        items = inbox_items()
        return show("inbox.html", items=items, total=attention_count(items), month_start=month_range()[0].isoformat(),
                    ai_name=(text_service() or {}).get("name"),
                    unsuggested=sum(1 for u in items["uncategorized"] if not u["suggested"]),
                    categories=[c for c in CATEGORIES if c != "Uncategorized"])

    def uncategorized_groups():
        """Uncategorized transactions grouped by merchant, so the same store across months is one row."""
        groups = {}
        for row in sql("""SELECT entry.memo, COUNT(*) AS n, SUM(entry.amount) AS total, MAX(entry.posted) AS latest,
                                 MAX(category_suggestion.category) AS suggested, MAX(category_suggestion.merchant) AS merchant,
                                 MAX(account.kind) AS kind
                          FROM entry JOIN account ON account.id=entry.account
                          LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
                          LEFT JOIN category_suggestion ON category_suggestion.memo=entry.memo
                          WHERE excluded_entry.entry IS NULL AND entry.category='Uncategorized'
                          GROUP BY entry.memo"""):
            key = merchant_key(row["memo"]).casefold()
            group = groups.setdefault(key, dict(key=key, label=merchant_key(row["memo"]), memos=[], n=0, total=0,
                                                latest="", suggested=None, merchant=None, memo=row["memo"], kind=row["kind"]))
            group["memos"].append(row["memo"])
            group["n"] += row["n"]
            group["total"] += row["total"]
            if row["latest"] > group["latest"]:
                group["latest"], group["memo"] = row["latest"], row["memo"]
            if row["suggested"] and not group["suggested"]:
                group["suggested"], group["merchant"] = row["suggested"], row["merchant"]
        for group in groups.values():
            group["label"] = group["merchant"] or group["label"]
            if group["suggested"] == "Income" and group["kind"] in ai_helpers.LOCKED_SAVINGS:
                group["suggested"] = "Transfer"  # also corrects suggestions made before the AI knew account types
            group["rule"] = rule_pattern(group["memo"])
        return sorted(groups.values(), key=lambda g: g["latest"], reverse=True)

    def apply_user_rules():
        """Apply the household's own rules to every uncategorized transaction, in any month."""
        rules_list, changed = household_rules(), 0
        for row in list(sql("SELECT id, memo FROM entry WHERE category='Uncategorized'")):
            guessed = guess_category(row["memo"], rules_list, builtin=False)
            if guessed:
                changed += sql("UPDATE entry SET category=? WHERE id=?", (guessed, row["id"])).rowcount
        return changed

    def categorize_group(group, category, remember):
        """Set every transaction in a merchant group; with ``remember``, save a rule and apply it retroactively."""
        changed = 0
        for memo in group["memos"]:
            changed += sql("UPDATE entry SET category=? WHERE memo=? AND category='Uncategorized'",
                           (category, memo)).rowcount
        rule = None
        if remember and group["rule"]:
            rule = group["rule"]
            sql("""INSERT INTO category_rule VALUES (?, ?, ?) ON CONFLICT (pattern)
                   DO UPDATE SET category=excluded.category""", (uuid4().hex, rule, category))
        return changed, rule

    @app.post("/inbox/categorize")
    def inbox_categorize():
        def save():
            category = request.form.get("category")
            if category not in CATEGORIES or category == "Uncategorized":
                raise ValueError("Choose a category.")
            key = request.form.get("group") or merchant_key(request.form.get("memo", "")).casefold()
            group = next((g for g in uncategorized_groups() if g["key"] == key), None)
            if not group:
                raise ValueError("Those transactions were already categorized.")
            changed, rule = categorize_group(group, category, bool(request.form.get("remember")))
            if rule:
                changed += apply_user_rules()
            audit("Category changed", f"{changed} × {group['label'][:60]} → {category}" + (f" · rule “{rule}”" if rule else ""))
            note = ""
            if request.form.get("remember"):
                note = (f" Future and past transactions containing “{rule}” will be {category} too." if rule else
                        " That description is too generic to make a rule from, so only these were changed.")
            flash(f"{changed} transaction{'s' if changed != 1 else ''} set to {category}.{note}", "success")

        return mutation(save, "inbox")

    @app.post("/inbox/suggest")
    def inbox_suggest():
        if not text_service():
            flash("Add an AI service under Admin → AI services first.", "error")
            return redirect(url_for("inbox"))
        found = refresh_suggestions()
        db().commit()
        flash(f"{found} suggestion{'s' if found != 1 else ''} ready. Check each one and tap Save." if found
              else "The AI service didn't return suggestions. Check it under Admin → AI services.",
              "success" if found else "error")
        return redirect(url_for("inbox"))

    @app.post("/inbox/accept-all")
    def inbox_accept_all():
        remember = bool(request.form.get("remember"))
        changed = merchants = 0
        rules = []
        for group in uncategorized_groups():
            if not group["suggested"]:
                continue
            count, rule = categorize_group(group, group["suggested"], remember)
            changed += count
            merchants += 1
            if rule:
                rules.append(rule)
        if rules:
            changed += apply_user_rules()
        audit("AI suggestions accepted", f"{changed} transactions · {merchants} merchants · {len(rules)} rules")
        db().commit()
        flash(f"{changed} transaction{'s' if changed != 1 else ''} from {merchants} merchant{'s' if merchants != 1 else ''} categorized."
              + (f" {len(rules)} rule{'s' if len(rules) != 1 else ''} saved, so these merchants are automatic from now on." if rules else ""),
              "success")
        return redirect(url_for("inbox"))

    @app.post("/inbox/dismiss")
    def inbox_dismiss():
        kind, key = request.form.get("kind", ""), request.form.get("key", "")
        if kind in ("receipt", "increase", "subscription") and key:
            sql("INSERT INTO dismissal VALUES (?, ?, ?) ON CONFLICT (kind, key) DO NOTHING",
                (kind, key[:300], datetime.now(timezone.utc).isoformat()))
            audit("Inbox item dismissed", kind)
            db().commit()
        return redirect(url_for("subscriptions" if request.form.get("next") == "subscriptions" else "inbox"))

    # ------------------------------------------------------------------ users & access
    ROLES = {"admin": "Admin", "member": "Full access", "viewer": "View only"}

    def check_code(user, code):
        """Verify a current authenticator code for a signed-in user and burn it so it can't be reused."""
        if not user["secret"] or not re.fullmatch(r"[0-9]{6}", code or ""):
            return False
        totp = pyotp.TOTP(cipher.decrypt(user["secret"].encode()).decode())
        current = int(time.time()) // 30
        for step in (current, current - 1, current + 1):
            if hmac.compare_digest(totp.at(step * 30), code):
                return bool(sql("UPDATE app_user SET last_step=? WHERE id=? AND last_step<?",
                                (step, user["id"], step)).rowcount)
        return False

    def temporary_password():
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
        return "-".join("".join(secrets.choice(alphabet) for _ in range(5)) for _ in range(4))

    def active_admins(excluding=None):
        return sql("SELECT COUNT(*) AS n FROM app_user WHERE role='admin' AND active=1 AND id<>?",
                   (excluding or "",)).fetchone()["n"]

    def get_user(user_id):
        row = sql("SELECT * FROM app_user WHERE id=?", (user_id,)).fetchone()
        if not row:
            abort(404)
        return row

    def slot_value(raw, user_id=None):
        if raw in ("", None):
            return None
        if raw not in ("1", "2"):
            raise ValueError("Choose a household member slot.")
        taken = sql("SELECT id, name FROM app_user WHERE slot=? AND id<>?", (int(raw), user_id or "")).fetchone()
        if taken:
            raise ValueError(f"{taken['name']} is already household member {raw}. Change them first.")
        return int(raw)

    @app.route("/admin/verify", methods=["GET", "POST"])
    def admin_verify():
        if request.method == "POST":
            rate_limit(f"admin:{g.user['id']}", 10)
            by_passkey = bool(request.form.get("credential"))
            if (check_passkey(g.user, request.form["credential"], "admin") if by_passkey
                    else check_code(g.user, request.form.get("code", ""))):
                session["admin_until"] = int(time.time()) + 15 * 60
                audit("Admin area unlocked", "Passkey confirmed" if by_passkey else "Authenticator confirmed")
                db().commit()
                return redirect(url_for("admin_users"))
            db().commit()
            flash("That passkey didn't work. Try again, or use your authenticator code." if by_passkey
                  else "Enter a current authenticator code that has not been used.", "error")
        return show("admin_verify.html", passkey=passkey_request(g.user, "admin"))

    @app.get("/admin")
    def admin_users():
        users = list(sql("SELECT * FROM app_user ORDER BY active DESC, slot IS NULL, slot, name"))
        free_slots = [s for s in (1, 2) if not any(u["slot"] == s for u in users)]
        log = list(sql("""SELECT * FROM audit WHERE action LIKE ? OR action LIKE ?
                          ORDER BY happened DESC LIMIT 15""", ("User %", "Admin %")))
        return show("admin_users.html", users=users, roles=ROLES, free_slots=free_slots, log=log,
                    unlocked_until=datetime.fromtimestamp(session.get("admin_until", 0)).strftime("%-I:%M %p"),
                    zones=TIME_ZONES, zone=household_zone(), now_local=datetime.now().strftime("%a %b %-d, %-I:%M %p"))

    @app.post("/admin/time-zone")
    def admin_time_zone():
        zone = request.form.get("zone", "")
        if zone not in TIME_ZONES:
            abort(400, "Choose a time zone from the list.")
        sql("""INSERT INTO household_setting VALUES ('time_zone', ?)
               ON CONFLICT (name) DO UPDATE SET value=excluded.value""", (zone,))
        audit("Admin time zone", TIME_ZONES[zone])
        db().commit()
        apply_zone()
        flash(f"Time zone set to {TIME_ZONES[zone]}. Dates and times now follow it.", "success")
        return redirect(url_for("admin_users") + "#time-zone")

    def show_credential(user, password, created):
        return show("admin_credential.html", person=user, password=password, created=created)

    @app.post("/admin/users")
    def admin_create_user():
        form = request.form
        try:
            username = form.get("username", "").strip().lower()
            if not re.fullmatch(USERNAME, username):
                raise ValueError("Use a username of 3–40 lowercase letters, digits, dots, dashes or underscores.")
            if sql("SELECT 1 FROM app_user WHERE username=?", (username,)).fetchone():
                raise ValueError("That username is taken.")
            role = form.get("role")
            if role not in ROLES:
                raise ValueError("Choose a role.")
            name = label(form.get("name", ""), 60)
            slot = slot_value(form.get("slot"))
            password = temporary_password()
            user_id = uuid4().hex
            sql("""INSERT INTO app_user (id, username, name, password, role, slot, must_change, created)
                   VALUES (?, ?, ?, ?, ?, ?, 1, ?)""",
                (user_id, username, name, hash_password(password), role, slot, datetime.now(timezone.utc).isoformat()))
            audit("User created", f"{username} · {ROLES[role]}")
            db().commit()
            return show_credential(get_user(user_id), password, True)
        except ValueError as exc:
            db().rollback()
            flash(str(exc), "error")
            return redirect(url_for("admin_users"))

    @app.post("/admin/users/<user_id>/edit")
    def admin_edit_user(user_id):
        person = get_user(user_id)

        def save():
            role = request.form.get("role")
            if role not in ROLES:
                raise ValueError("Choose a role.")
            if person["id"] == g.user["id"] and role != person["role"]:
                raise ValueError("You can't change your own role. Ask another admin.")
            if person["role"] == "admin" and role != "admin" and not active_admins(excluding=person["id"]):
                raise ValueError("Keep at least one active admin.")
            slot = slot_value(request.form.get("slot"), person["id"])
            name = label(request.form.get("name", ""), 60)
            bump = role != person["role"]
            sql(f"UPDATE app_user SET name=?, role=?, slot=?{', version=version+1' if bump else ''} WHERE id=?",
                (name, role, slot, person["id"]))
            audit("User updated", f"{person['username']} · {ROLES[role]}")
            flash(f"{name} saved." + (" Their sessions were signed out so the new role applies." if bump else ""), "success")

        return mutation(save, "admin_users")

    @app.post("/admin/users/<user_id>/password")
    def admin_reset_password(user_id):
        person = get_user(user_id)
        if person["id"] == g.user["id"]:
            flash("Change your own password on the My account page.", "error")
            return redirect(url_for("admin_users"))
        password = temporary_password()
        sql("UPDATE app_user SET password=?, must_change=1, version=version+1 WHERE id=?",
            (hash_password(password), person["id"]))
        audit("User password reset", person["username"])
        db().commit()
        return show_credential(person, password, False)

    @app.post("/admin/users/<user_id>/mfa")
    def admin_reset_mfa(user_id):
        person = get_user(user_id)

        def save():
            if person["id"] == g.user["id"]:
                raise ValueError("You can't reset your own authenticator here. Use the server console if it's lost.")
            sql("UPDATE app_user SET secret=NULL, last_step=-1, version=version+1 WHERE id=?", (person["id"],))
            sql("DELETE FROM passkey WHERE user_id=?", (person["id"],))
            audit("User authenticator reset", person["username"])
            flash(f"{person['name']} will scan a new QR code at their next sign-in.", "success")

        return mutation(save, "admin_users")

    @app.post("/admin/users/<user_id>/active")
    def admin_toggle_user(user_id):
        person = get_user(user_id)

        def save():
            if person["id"] == g.user["id"]:
                raise ValueError("You can't deactivate yourself.")
            if person["active"] and person["role"] == "admin" and not active_admins(excluding=person["id"]):
                raise ValueError("Keep at least one active admin.")
            sql("UPDATE app_user SET active=?, version=version+1 WHERE id=?", (0 if person["active"] else 1, person["id"]))
            audit("User " + ("deactivated" if person["active"] else "reactivated"), person["username"])
            flash(f"{person['name']} {'can no longer sign in' if person['active'] else 'can sign in again'}.", "success")

        return mutation(save, "admin_users")

    @app.post("/admin/users/<user_id>/delete")
    def admin_delete_user(user_id):
        person = get_user(user_id)

        def save():
            if person["id"] == g.user["id"]:
                raise ValueError("You can't delete yourself.")
            if person["role"] == "admin" and not active_admins(excluding=person["id"]):
                raise ValueError("Keep at least one active admin.")
            if person["slot"]:
                raise ValueError("Household members own accounts. Move them out of the household slot first, or deactivate them.")
            sql("DELETE FROM mail_preference WHERE user_id=?", (person["id"],))
            sql("DELETE FROM mail_log WHERE user_id=?", (person["id"],))
            sql("DELETE FROM passkey WHERE user_id=?", (person["id"],))
            sql("DELETE FROM app_user WHERE id=?", (person["id"],))
            audit("User deleted", person["username"])
            flash(f"{person['name']} was deleted. Their activity history is kept.", "success")

        return mutation(save, "admin_users")

    # ------------------------------------------------------------------ AI services
    AI_KINDS = {"ollama": "Your own AI server (Ollama)", "claude": "Claude (Anthropic cloud)"}

    def ai_rows():
        contexts = {r["service"]: r["tokens"] for r in sql("SELECT service, tokens FROM ai_service_context")}
        return [dict(row, context=contexts.get(row["id"])) for row in sql("SELECT * FROM ai_service ORDER BY priority, created")]

    def service_secret(row):
        return cipher.decrypt(row["secret"].encode()).decode() if row["secret"] else None

    def service_engine(row):
        secret = service_secret(row)
        if row["kind"] == "claude":
            return lambda payload, mime: receipt_ocr.ocr_claude(payload, mime, api_key=secret, model=row["model"])
        return lambda payload, mime: receipt_ocr.ocr_ollama(payload, mime, row["url"], row["model"], token=secret,
                                                            context=row.get("context"))

    def ai_engines():
        """Receipt engines in priority order: the admin's AI services, else environment settings."""
        rows = ai_rows()
        if not rows:
            return receipt_ocr.env_engines()
        return [(row["name"], service_engine(row)) for row in rows if row["enabled"]]

    def clean_url(raw):
        from urllib.parse import urlparse

        raw = raw.strip().rstrip("/")
        parsed = urlparse(raw)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.query or parsed.fragment:
            raise ValueError("Enter the server address like http://192.168.1.50:11434")
        return raw

    def service_fields(form, existing=None):
        kind = existing["kind"] if existing else form.get("kind")
        if kind not in AI_KINDS:
            raise ValueError("Choose a kind of AI service.")
        name = label(form.get("name", "") or AI_KINDS[kind].split(" (")[0], 60)
        model = form.get("model", "").strip() or (receipt_ocr.DEFAULT_OLLAMA_MODEL if kind == "ollama"
                                                 else receipt_ocr.DEFAULT_CLAUDE_MODEL)
        if not re.fullmatch(r"[A-Za-z0-9._:/@-]{1,100}", model):
            raise ValueError("Enter a model name such as qwen2.5vl:7b or claude-opus-5-5.")
        url = clean_url(form.get("url", "")) if kind == "ollama" else ""
        key = form.get("key", "").strip()
        if len(key) > 500 or any(ord(c) < 33 for c in key):
            raise ValueError("That key doesn't look right.")
        if kind == "claude" and not key and not (existing and existing["secret"]):
            raise ValueError("Paste the Anthropic API key for this service.")
        secret = cipher.encrypt(key.encode()).decode() if key else (existing["secret"] if existing else None)
        return kind, name, url, model, secret

    def context_field(form):
        """The context window from the form, in tokens, or None for Ollama's default."""
        raw = re.sub(r"[\s,]", "", form.get("context", "")).lower()
        if not raw:
            return None
        match = re.fullmatch(r"(\d+)(k?)", raw)
        tokens = int(match.group(1)) * (1024 if match.group(2) else 1) if match else 0
        if not 512 <= tokens <= 2_097_152:
            raise ValueError("Enter the context window in tokens, such as 8192 or 32k, or leave it blank for Ollama's default.")
        return tokens

    def save_context(service_id, tokens):
        sql("DELETE FROM ai_service_context WHERE service=?", (service_id,))
        if tokens:
            sql("INSERT INTO ai_service_context VALUES (?, ?)", (service_id, tokens))

    def run_test(row):
        secret = service_secret(row)
        try:
            if row["kind"] == "claude":
                status = receipt_ocr.test_claude(secret, row["model"])
            else:
                status = receipt_ocr.test_ollama(row["url"], row["model"], secret)
            ok = True
        except RuntimeError as exc:
            status, ok = str(exc)[:300], False
        sql("UPDATE ai_service SET last_status=?, last_checked=? WHERE id=?",
            (("✓ " if ok else "✗ ") + status, datetime.now().astimezone().isoformat(), row["id"]))
        return ok, status

    @app.get("/admin/ai")
    def admin_ai():
        rows = [dict(row, key_hint=("…" + service_secret(row)[-4:]) if row["secret"] else "") for row in ai_rows()]
        return show("admin_ai.html", services=rows, kinds=AI_KINDS, search=search_config(),
                    search_login=(search_auth() or (None,))[0], env=[name for name, _ in receipt_ocr.env_engines()],
                    tesseract=receipt_ocr.tesseract_enabled(), defaults=dict(
                        ollama=receipt_ocr.DEFAULT_OLLAMA_MODEL, claude=receipt_ocr.DEFAULT_CLAUDE_MODEL),
                    unlocked_until=datetime.fromtimestamp(session.get("admin_until", 0)).strftime("%-I:%M %p"))

    @app.post("/admin/search")
    def admin_search():
        def save():
            if request.form.get("action") == "remove":
                sql("DELETE FROM search_settings WHERE id=1")
                sql("DELETE FROM search_credential WHERE id=1")
                audit("Admin removed web search", "")
                flash("Web search removed.", "success")
                return
            url = (request.form.get("url") or "").strip().rstrip("/")
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                raise ValueError("Enter the SearXNG address, such as http://192.168.1.20:8080.")
            username = (request.form.get("username") or "").strip()[:200]
            password = request.form.get("password") or ""
            if not username:
                sql("DELETE FROM search_credential WHERE id=1")
            elif password:
                sql("""INSERT INTO search_credential VALUES (1, ?, ?) ON CONFLICT (id) DO UPDATE SET
                       username=excluded.username, secret=excluded.secret""", (username, cipher.encrypt(password.encode()).decode()))
            elif not sql("SELECT 1 FROM search_credential WHERE id=1").fetchone():
                raise ValueError("Enter the password for that username.")
            else:
                sql("UPDATE search_credential SET username=? WHERE id=1", (username,))
            now = datetime.now(timezone.utc).isoformat()
            try:
                results = websearch.search(url, "python programming language", auth=search_auth())
                status = f"✓ Connected · {len(results)} results for a test search"
                ok = True
            except websearch.SearchError as exc:
                status, ok = "✗ " + str(exc), False
            sql("""INSERT INTO search_settings VALUES (1, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET
                   url=excluded.url, last_status=excluded.last_status, last_checked=excluded.last_checked""", (url, status, now))
            audit("Admin saved web search", url)
            flash(f"Web search saved. {status}", "success" if ok else "error")

        return mutation(save, "admin_ai")

    @app.post("/admin/ai")
    def admin_ai_add():
        def save():
            kind, name, url, model, secret = service_fields(request.form)
            context = context_field(request.form) if kind == "ollama" else None
            priority = (sql("SELECT COALESCE(MAX(priority),0) AS p FROM ai_service").fetchone()["p"] or 0) + 1
            service_id = uuid4().hex
            sql("""INSERT INTO ai_service (id, kind, name, url, model, secret, priority, created)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (service_id, kind, name, url, model, secret, priority, datetime.now(timezone.utc).isoformat()))
            save_context(service_id, context)
            audit("Admin added AI service", f"{name} · {AI_KINDS[kind]}" + (f" · context {context}" if context else ""))
            ok, status = run_test(sql("SELECT * FROM ai_service WHERE id=?", (service_id,)).fetchone())
            flash(f"{name} added. {status}", "success" if ok else "error")

        return mutation(save, "admin_ai")

    @app.post("/admin/ai/models")
    def admin_ai_models():
        """The models on an Ollama server, for the model picker. Uses the address and token typed in the
        form, or the saved ones for an existing service. With ``model``, also its largest context window."""
        form = request.form
        row = sql("SELECT * FROM ai_service WHERE id=? AND kind='ollama'", (form.get("service", ""),)).fetchone()
        try:
            url = clean_url(form.get("url") or (row["url"] if row else ""))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        token = form.get("key", "").strip() or (service_secret(row) if row else None)
        try:
            models = receipt_ocr.ollama_models(url, token)
            model = form.get("model", "").strip()
            limit = receipt_ocr.ollama_context_limit(url, model, token) if model else None
        except RuntimeError as exc:
            return jsonify(error=str(exc)[:300]), 502
        return jsonify(models=models, limit=limit)

    def get_service(service_id):
        row = sql("SELECT * FROM ai_service WHERE id=?", (service_id,)).fetchone()
        if not row:
            abort(404)
        return row

    @app.post("/admin/ai/<service_id>/<action>")
    def admin_ai_action(service_id, action):
        row = get_service(service_id)

        def save():
            if action == "edit":
                kind, name, url, model, secret = service_fields(request.form, row)
                context = context_field(request.form) if kind == "ollama" else None
                sql("UPDATE ai_service SET name=?, url=?, model=?, secret=? WHERE id=?", (name, url, model, secret, row["id"]))
                save_context(row["id"], context)
                audit("Admin updated AI service", name + (f" · context {context}" if context else ""))
                ok, status = run_test(get_service(row["id"]))
                flash(f"{name} saved. {status}", "success" if ok else "error")
            elif action == "test":
                ok, status = run_test(row)
                flash(f"{row['name']}: {status}", "success" if ok else "error")
            elif action == "toggle":
                sql("UPDATE ai_service SET enabled=? WHERE id=?", (0 if row["enabled"] else 1, row["id"]))
                audit("Admin " + ("paused" if row["enabled"] else "resumed") + " AI service", row["name"])
            elif action in ("up", "down"):
                rows = ai_rows()
                index = next(i for i, r in enumerate(rows) if r["id"] == row["id"])
                other = index - 1 if action == "up" else index + 1
                if 0 <= other < len(rows):
                    rows[index], rows[other] = rows[other], rows[index]
                    for position, r in enumerate(rows, start=1):
                        sql("UPDATE ai_service SET priority=? WHERE id=?", (position, r["id"]))
            elif action == "delete":
                sql("DELETE FROM ai_service_context WHERE service=?", (row["id"],))
                sql("DELETE FROM ai_service WHERE id=?", (row["id"],))
                audit("Admin removed AI service", row["name"])
                flash(f"{row['name']} removed.", "success")
            else:
                abort(404)

        return mutation(save, "admin_ai")

    # ------------------------------------------------------------------ backups
    BACKUP_NAME = re.compile(r"household-\d{8}T\d{6}Z-(manual|nightly|before-deploy|before-restore)-[a-z0-9]{6}\.hfbackup")
    BACKUP_KINDS = {"manual": "Made here", "nightly": "Nightly", "before-deploy": "Before an update",
                    "before-restore": "Before a restore"}
    RESTORE_MAX = 2_000_000_000

    def backup_dir():
        path = Path(app.config["BACKUP_DIR"])
        path.mkdir(parents=True, exist_ok=True)
        return path

    def backup_key():
        row = sql("SELECT * FROM backup_key WHERE id=1").fetchone()
        return dict(row) if row else None

    def schema_tables():
        """Every table in the order schema.sql creates it, which is also a safe order for foreign keys."""
        text = Path(__file__).with_name("schema.sql").read_text()
        return re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", text)

    def table_columns(table):
        cursor = sql(f"SELECT * FROM {table} LIMIT 0")
        return [d[0] for d in cursor.description]

    def make_backup(kind, actor=None):
        """Write an encrypted backup of every table. Returns (path, row counts)."""
        key = backup_key()
        if not key:
            raise backups.BackupError("Set a backup password first (Admin → Backups).")
        tables = schema_tables()

        def contents():
            for table in tables:
                columns = table_columns(table)
                yield table, columns, (tuple(row[c] for c in columns) if isinstance(row, dict) else tuple(row)
                                       for row in sql(f"SELECT * FROM {table}"))

        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        name = f"household-{stamp}-{kind}-{secrets.token_hex(3)}{backups.SUFFIX}"
        folder = backup_dir()
        partial = folder / f".{name}.partial"
        import tempfile
        try:
            with tempfile.TemporaryFile() as plain:
                counts = backups.write_contents(plain, contents(), dict(
                    created=datetime.now(timezone.utc).isoformat(timespec="seconds"), kind=kind,
                    by=actor or (g.user["name"] if g.get("user") else "system"), tables=tables))
                plain.seek(0)
                with open(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as out:
                    backups.encrypt(plain, out, key)
            partial.rename(folder / name)
        finally:
            partial.unlink(missing_ok=True)
        audit("Backup made", f"{name} · {counts.get('entry', 0)} transactions", actor=actor)
        db().commit()
        return folder / name, counts

    def backup_files():
        found = []
        for path in backup_dir().glob("household-*" + backups.SUFFIX):
            match = BACKUP_NAME.fullmatch(path.name)
            if not match:
                continue
            try:
                with open(path, "rb") as f:
                    header, _ = backups.read_header(f)
            except (OSError, backups.BackupError):
                header = {}
            stat = path.stat()
            found.append(dict(name=path.name, kind=match.group(1), label=BACKUP_KINDS[match.group(1)],
                              size=stat.st_size, created=header.get("created") or "",
                              fingerprint=backups.fingerprint(header["key"]) if header.get("key") else None))
        return sorted(found, key=lambda b: b["name"][10:26], reverse=True)

    def prune_backups(keep_days):
        """Remove automatic backups older than ``keep_days``; manual ones stay until deleted, and the newest always stays."""
        files = backup_files()
        cutoff = datetime.now(timezone.utc) - timedelta(days=keep_days)
        removed = []
        for item in files[1:]:
            if item["kind"] == "manual":
                continue
            made = datetime.strptime(item["name"][10:26], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            if made < cutoff:
                (backup_dir() / item["name"]).unlink(missing_ok=True)
                removed.append(item["name"])
        return removed

    def read_backup_summary(path):
        counts, meta = {}, {}
        with open(path, "rb") as f:
            for table, *rest in backups.read_contents(f):
                if table == "meta":
                    meta = rest[0]
                else:
                    counts[table] = len(rest[1])
        return meta, counts

    def restore_contents(path):
        """Replace every table with the backup's rows, all in one transaction."""
        tables = schema_tables()
        known = {t: set(table_columns(t)) for t in tables}
        data = {}
        with open(path, "rb") as f:
            for table, *rest in backups.read_contents(f):
                if table != "meta" and table in known:
                    data[table] = rest
        conn = db()
        postgres = not isinstance(conn, sqlite3.Connection)
        try:
            for table in reversed(tables):
                sql(f"DELETE FROM {table}")
            for table in tables:
                if table not in data:
                    continue
                columns, rows = data[table]
                keep = [i for i, c in enumerate(columns) if c in known[table]]
                if not rows or not keep:
                    continue
                names = ", ".join(columns[i] for i in keep)
                marks = ", ".join(["%s" if postgres else "?"] * len(keep))
                values = [tuple(row[i] for i in keep) for row in rows]
                statement = f"INSERT INTO {table} ({names}) VALUES ({marks})"
                if postgres:
                    with conn.cursor() as cursor:
                        cursor.executemany(statement, values)
                else:
                    conn.executemany(statement, values)
        except Exception:
            conn.rollback()
            raise

    def restore_tmp(token):
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,64}", token or ""):
            abort(404)
        return Path("/tmp") / f"household-restore-{token}.gz"

    def forget_old_restores():
        for path in Path("/tmp").glob("household-restore-*.gz"):
            if time.time() - path.stat().st_mtime > 30 * 60:
                path.unlink(missing_ok=True)

    def from_public_address():
        hosts = {h.strip().lower() for h in os.environ.get("PUBLIC_HOST", "").split(",") if h.strip()}
        return request.host.split(":")[0].lower() in hosts

    def admin_page(template, **kwargs):
        return show(template, unlocked_until=datetime.fromtimestamp(session.get("admin_until", 0)).strftime("%-I:%M %p"),
                    **kwargs)

    @app.get("/admin/backups")
    def admin_backups():
        key = backup_key()
        files = backup_files()
        latest = next((f for f in files if key and f["fingerprint"] == key["fingerprint"]), None)
        return admin_page("admin_backups.html", key=key, files=files, latest=latest, kinds=BACKUP_KINDS,
                          public=from_public_address(), min_password=backups.MIN_PASSWORD)

    @app.post("/admin/backups/password")
    def admin_backup_password():
        def save():
            password = request.form.get("password", "")
            if len(password) > 256:
                raise ValueError("That password is too long.")
            if password != request.form.get("confirm", ""):
                raise ValueError("The two passwords don't match.")
            existing = backup_key()
            if existing and request.form.get("understand") != "1":
                raise ValueError("Tick the box to confirm that older backups will still need the old password.")
            try:
                key = backups.new_key(password, n=app.config["BACKUP_SCRYPT_N"])
            except backups.BackupError as exc:
                raise ValueError(str(exc)) from exc
            sql("DELETE FROM backup_key")
            sql("INSERT INTO backup_key VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)",
                (key["salt"], key["n"], key["r"], key["p"], key["public"], key["fingerprint"],
                 datetime.now(timezone.utc).isoformat(), g.user["name"]))
            audit("Backup password " + ("changed" if existing else "set"), f"Key {key['fingerprint']}")
            flash("Backup password saved. Store it in your password manager: without it, backups can't be opened, "
                  "and nobody can recover it.", "success")

        return mutation(save, "admin_backups")

    @app.post("/admin/backups/create")
    def admin_backup_create():
        try:
            path, counts = make_backup("manual")
            flash(f"Backup made: {counts.get('entry', 0)} transactions, {counts.get('account', 0)} accounts, "
                  f"{counts.get('receipt', 0)} receipts. Download it below to keep a copy somewhere else.", "success")
        except backups.BackupError as exc:
            flash(str(exc), "error")
        return redirect(url_for("admin_backups"))

    @app.get("/admin/backups/file/<name>")
    def admin_backup_download(name):
        if not BACKUP_NAME.fullmatch(name) or not (backup_dir() / name).is_file():
            abort(404)
        audit("Backup downloaded", name)
        db().commit()
        return send_file(backup_dir() / name, mimetype="application/octet-stream", as_attachment=True, download_name=name)

    @app.post("/admin/backups/file/<name>/delete")
    def admin_backup_delete(name):
        if not BACKUP_NAME.fullmatch(name):
            abort(404)
        if len(backup_files()) <= 1:
            flash("That's the only backup on the server, so it was kept.", "error")
            return redirect(url_for("admin_backups"))
        (backup_dir() / name).unlink(missing_ok=True)
        audit("Backup deleted", name)
        db().commit()
        flash("Backup deleted from the server.", "success")
        return redirect(url_for("admin_backups"))

    @app.post("/admin/backups/restore")
    def admin_backup_restore():
        if from_public_address():
            abort(403, "Restoring only works from your home network.")
        forget_old_restores()
        password = request.form.get("password", "")
        upload = request.files.get("file")
        name = request.form.get("name", "")
        rate_limit(f"restore:{g.user['id']}", 10)
        db().commit()
        token = secrets.token_urlsafe(24)
        target = restore_tmp(token)
        try:
            if upload and upload.filename:
                source = upload.stream
            elif BACKUP_NAME.fullmatch(name) and (backup_dir() / name).is_file():
                source = open(backup_dir() / name, "rb")
            else:
                raise backups.BackupError("Choose a backup file to upload, or one already on the server.")
            try:
                with open(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as out:
                    backups.decrypt(source, password, out)
            finally:
                if source is not getattr(upload, "stream", None):
                    source.close()
            read_backup_summary(target)  # make sure the contents are readable before asking to confirm
        except backups.BackupError as exc:
            target.unlink(missing_ok=True)
            flash(str(exc), "error")
            return redirect(url_for("admin_backups"))
        session["restore"] = token
        return redirect(url_for("admin_backup_confirm", token=token))

    @app.route("/admin/backups/restore/<token>", methods=["GET", "POST"])
    def admin_backup_confirm(token):
        if from_public_address():
            abort(403, "Restoring only works from your home network.")
        target = restore_tmp(token)
        if session.get("restore") != token or not target.is_file():
            flash("That restore expired. Choose the backup again.", "error")
            return redirect(url_for("admin_backups"))
        meta, counts = read_backup_summary(target)
        if request.method == "POST":
            rate_limit(f"restore:{g.user['id']}", 10)
            password = request.form.get("account_password", "")
            if len(password) > 256 or not check_password_hash(g.user["password"], password) \
                    or not check_code(g.user, request.form.get("code", "")):
                db().commit()
                flash("Enter your sign-in password and a current authenticator code.", "error")
                return redirect(url_for("admin_backup_confirm", token=token))
            actor = g.user["name"]
            safety = None
            if backup_key():
                try:
                    safety, _ = make_backup("before-restore", actor=actor)
                except backups.BackupError as exc:
                    flash(f"Couldn't save the current data first, so nothing was restored: {exc}", "error")
                    return redirect(url_for("admin_backups"))
            try:
                restore_contents(target)
                audit("Backup restored", f"From {meta.get('created', '?')} ({meta.get('kind', '?')}) · "
                      f"{counts.get('entry', 0)} transactions" + (f" · previous data saved as {safety.name}" if safety else ""),
                      actor=actor)
                db().commit()
            except Exception:
                db().rollback()
                app.logger.exception("Restore failed")
                flash("The restore failed and nothing was changed." + (f" Your data is also saved in {safety.name}." if safety else ""), "error")
                return redirect(url_for("admin_backups"))
            finally:
                target.unlink(missing_ok=True)
            session.clear()
            flash("Backup restored. Everyone has been signed out; sign in again."
                  + (" The data from before the restore was saved as a backup." if safety else ""), "success")
            return redirect(url_for("login"))
        people = counts.get("app_user", 0)
        return admin_page("admin_restore.html", token=token, meta=meta, counts=counts, people=people,
                          kinds=BACKUP_KINDS)

    @app.cli.command("backup")
    @click.option("--kind", type=click.Choice(["manual", "nightly", "before-deploy"]), default="manual")
    @click.option("--keep-days", type=int, default=None, help="Also remove automatic backups older than this.")
    def backup_cli(kind, keep_days):
        """Write an encrypted backup to BACKUP_DIR (exit 3 if no backup password is set)."""
        apply_zone()
        if not backup_key():
            click.echo("No backup password is set yet. Set one in Admin → Backups.", err=True)
            raise SystemExit(3)
        path, counts = make_backup(kind, actor="scheduled backup" if kind == "nightly" else "command line")
        click.echo(f"{path} ({path.stat().st_size // 1024} KB, {counts.get('entry', 0)} transactions)")
        if keep_days:
            for name in prune_backups(keep_days):
                click.echo(f"removed {name}")

    @app.cli.command("restore")
    @click.argument("path", type=click.Path(exists=True, dir_okay=False))
    def restore_cli(path):
        """Restore a backup file, replacing all current data (asks for the backup password)."""
        import tempfile
        password = click.prompt("Backup password", hide_input=True)
        with tempfile.NamedTemporaryFile(suffix=".gz") as plain:
            try:
                with open(path, "rb") as source:
                    backups.decrypt(source, password, plain)
                plain.flush()
                meta, counts = read_backup_summary(plain.name)
            except backups.BackupError as exc:
                raise click.ClickException(str(exc))
            click.echo(f"Backup from {meta.get('created')} ({meta.get('kind')}): {counts.get('account', 0)} accounts, "
                       f"{counts.get('entry', 0)} transactions, {counts.get('receipt', 0)} receipts, "
                       f"{counts.get('app_user', 0)} people.")
            click.confirm("Replace ALL current data with this backup?", abort=True)
            if backup_key():
                safety, _ = make_backup("before-restore", actor="command line")
                click.echo(f"Current data saved first as {safety}")
            restore_contents(plain.name)
            audit("Backup restored", f"From {meta.get('created')} via the command line", actor="command line")
            db().commit()
        click.echo("Restored.")

    # ------------------------------------------------------------------ email
    def mail_config():
        return sql("SELECT * FROM mail_settings WHERE id=1").fetchone()

    def app_link(path):
        hosts = [h.strip() for h in os.environ.get("PUBLIC_HOST", "").split(",") if h.strip()]
        return f"https://{hosts[0]}{path}" if hosts else path

    def send_mail(to, subject, body, html=None, attachments=(), **sender):
        """Send through the configured server. Raises mailer.MailError; records the outcome for Admin → Email."""
        config = mail_config()
        if not config or not config["enabled"]:
            raise mailer.MailError("Email isn't set up yet. An admin can set it up under Admin → Email.")
        password = cipher.decrypt(config["secret"].encode()).decode() if config["secret"] else ""
        now = datetime.now(timezone.utc).isoformat()
        try:
            refused = mailer.send(config, password, to, subject, body, html=html, attachments=attachments, **sender)
        except mailer.MailError as exc:
            sql("UPDATE mail_settings SET last_status=?, last_checked=? WHERE id=1", ("✗ " + str(exc)[:300], now))
            db().commit()
            raise
        sql("UPDATE mail_settings SET last_status=?, last_checked=? WHERE id=1", ("✓ Sent", now))
        db().commit()
        return refused

    LOGO_RETRY_DAYS = 30

    def logo_sites(name, bank=None):
        """Websites a payee's logo can come from, best first: one typed in on Settings → Company logos, else the
        well-known companies in its name, then, for a card or loan (or a fee on one), its bank."""
        row = sql("SELECT domain FROM payee_site WHERE name=?", ((name or "").casefold().strip(),)).fetchone()
        if row:
            return [row["domain"]]
        return list(dict.fromkeys(logos.known_domains(name) + (logos.known_domains(bank) if bank else [])))

    def logo_domain(name, bank=None):
        """The website the payee's logo comes from: the first that gave a logo, else the first not tried yet."""
        sites = logo_sites(name, bank)
        if len(sites) > 1:
            stored = {r["domain"]: bool(r["image"]) for r in sql(
                f"SELECT domain, image FROM company_logo WHERE domain IN ({','.join('?' * len(sites))})", sites)}
            return next((d for d in sites if stored.get(d)), next((d for d in sites if d not in stored), sites[0]))
        return sites[0] if sites else None

    def debt_banks():
        """{account id: bank name} for cards and loans, whose payments and fees can show the bank's logo."""
        return {r["id"]: r["institution"] for r in sql("SELECT id, kind, institution FROM account") if r["kind"] in DEBTS}

    def payee_pairs(payees):
        return [p if isinstance(p, tuple) else (p, None) for p in payees]

    def refresh_logos(payees, seconds=60):
        """Fetch logos not fetched yet (or that failed over a month ago) for these payees (names, or (name, bank)
        pairs), for up to ``seconds``. Returns how many new logos were found."""
        started, found = time.monotonic(), 0
        retry = (datetime.now(timezone.utc) - timedelta(days=LOGO_RETRY_DAYS)).isoformat()
        for domain in list(dict.fromkeys(d for n, b in payee_pairs(payees) for d in logo_sites(n, b))):
            if time.monotonic() - started > seconds:
                break
            row = sql("SELECT image, fetched FROM company_logo WHERE domain=?", (domain,)).fetchone()
            if row and (row["image"] or row["fetched"] > retry):
                continue
            image = logos.fetch(domain)
            sql("""INSERT INTO company_logo VALUES (?, ?, ?) ON CONFLICT (domain)
                   DO UPDATE SET image=excluded.image, fetched=excluded.fetched""",
                (domain, image, datetime.now(timezone.utc).isoformat()))
            db().commit()
            found += bool(image)
        return found

    def email_logos(payees):
        """{name: cid} for the payees (names, or (name, bank) pairs) that have a stored logo, and the (cid, png)
        pictures to attach."""
        by_domain, cids, pictures = {}, {}, []
        for name, bank in payee_pairs(payees):
            domain = logo_domain(name, bank)
            if not domain:
                continue
            if domain not in by_domain:
                row = sql("SELECT image FROM company_logo WHERE domain=?", (domain,)).fetchone()
                by_domain[domain] = None
                if row and row["image"]:
                    by_domain[domain] = f"logo{len(pictures) + 1}"
                    pictures.append((by_domain[domain], bytes(row["image"])))
            if by_domain[domain]:
                cids[name] = by_domain[domain]
        return cids, pictures

    def logo_payees():
        """(name, bank) for what shows in the emails with a logo: active bills, regular charges not yet added as bills,
        and cards and loans. ``bank`` is set for payments made from a card or loan account (such as its fees)."""
        banks = debt_banks()
        pairs = [(b["name"], banks.get(b["account"])) for b in sql("SELECT name, account FROM bill WHERE active=1 ORDER BY name")]
        pairs += [(r["name"], banks.get(r["account"])) for r in recurring_charges() if r["active"] and r["state"] is None]
        pairs += [(r["name"], r["institution"]) for r in sql("SELECT id, name, institution FROM account ORDER BY name")
                  if r["id"] in banks]
        return list(dict.fromkeys(pairs))

    REMIND_CHOICES = (1, 3, 5, 7, 14)

    def reminder_days(user_id):
        """How many days ahead this person's reminder email mentions bills (3 unless they chose otherwise)."""
        row = sql("SELECT days FROM reminder_lead WHERE user_id=?", (user_id,)).fetchone()
        return row["days"] if row else 3

    def reminder_lines(days=3):
        """What needs attention now, as dicts (key, kind, title, detail, text, amount, badge, when). Bills and regular
        charges due in the next ``days`` days come first. The key makes each reminder go out once."""
        items = inbox_items(full=False)
        today = date.today()
        lines = []

        def add(key, kind, title, detail, text=None, amount=None, badge=None, when=None):
            lines.append(dict(key=key, kind=kind, title=title, detail=detail, text=text or f"{title}: {detail}",
                              amount=amount, badge=badge, when=when))

        nice = lambda iso: date.fromisoformat(iso).strftime("%a, %b %-d")
        long_day = lambda iso: date.fromisoformat(iso).strftime("%A, %B %-d")
        badge_for = lambda iso: ("Overdue" if iso < today.isoformat() else "Today" if iso == today.isoformat()
                                 else "Tomorrow" if iso == (today + timedelta(days=1)).isoformat() else None)
        horizon = (today + timedelta(days=days)).isoformat()
        banks = debt_banks()
        for bill in sql("""SELECT bill.*, account.name AS account_name FROM bill JOIN account ON bill.account=account.id
                           WHERE active=1 AND due<=? ORDER BY due""", (horizon,)):
            when = "overdue since" if bill["due"] < today.isoformat() else "due"
            add(f"bill:{bill['id']}:{bill['due']}", "overdue" if when.startswith("overdue") else "bill", bill["name"],
                f"{when[:1].upper()}{when[1:]} {nice(bill['due'])} · {bill['account_name']}",
                f"{bill['name']}: {money(bill['amount'])} {when} {bill['due']} ({bill['account_name']})",
                amount=bill["amount"], badge=badge_for(bill["due"]), when=long_day(bill["due"]))
            lines[-1]["bank"] = banks.get(bill["account"])
        # Regular charges the app noticed but nobody added as a bill yet, so they still get a heads-up.
        for charge in recurring_charges():
            if charge["active"] and charge["state"] is None and today.isoformat() <= charge["next_date"] <= horizon:
                add(f"expected:{charge['key']}:{charge['next_date']}", "expected", charge["name"],
                    f"Usually charged around {nice(charge['next_date'])} · {charge['account_name']}",
                    f"{charge['name']}: about {money(charge['last'])} usually charged around {charge['next_date']} "
                    f"({charge['account_name']})",
                    amount=charge["last"], badge=badge_for(charge["next_date"]), when="Around " + long_day(charge["next_date"]))
                lines[-1]["bank"] = banks.get(charge["account"])
        lines.sort(key=lambda line: line["key"].split(":")[-1] if line["kind"] in ("bill", "overdue", "expected") else "")
        for conn in items["connections"]:
            status = conn["last_status"] or ""
            problem = (status if not status[:1].isdigit() else
                       status.split("Bank messages: ", 1)[1] if "Bank messages: " in status else "no sync for 3 days")
            add(f"sync:{conn['id']}:{problem[:80]}", "sync", f"Bank sync problem ({conn['label']})", problem)
        for bank in items["stale_banks"]:
            last = bank["as_of"].astimezone().strftime("%a, %b %-d %-I:%M %p")
            add(f"stale:{bank['org']}:{bank['as_of'].isoformat()}", "stale", f"{bank['org']} hasn't updated",
                f"SimpleFIN last got data from {bank['org']} {last} ({bank['hours']} hours ago). "
                "Refresh the connection on the SimpleFIN website",
                f"{bank['org']}: SimpleFIN data is {bank['hours']} hours old; refresh it on the SimpleFIN website")
        for gap in items.get("gaps", []):
            add(f"gap:{gap['account']}:{gap['since']}", "stale", f"{gap['name']} is missing transactions",
                f"The bank balance went from {money(gap['first'])} to {money(gap['last'])} after "
                f"{nice(gap['since'])}, but no transactions came through from {gap['org']}. "
                "Fix the connection on the SimpleFIN website, or import them from the bank")
        for low in items.get("low", []):
            name = low["account"]["name"]
            under = f", below the {money(low['floor'])} you set" if low["floor"] else ""
            if low["below"] == today.isoformat():
                detail = f"It's at {money(low['below_amount'])} today{under}"
            else:
                detail = (f"Heading to {money(low['below_amount'])} on {nice(low['below'])} with the bills and payments "
                          f"coming up{under}. A transfer before then would cover it")
            add(f"low:{low['account']['id']}:{low['below']}", "low", f"{name} may run low", detail,
                f"{name}: heading to {money(low['below_amount'])} on {low['below']}")
        month = today.strftime("%Y-%m")
        for budget in items["budgets"]:
            if budget["status"] == "over":
                add(f"budget:{budget['category']}:{month}", "budget", budget["category"],
                    f"{money(budget['spent'])} spent of a {money(budget['amount'])} budget, "
                    f"{money(budget['spent'] - budget['amount'])} over",
                    f"Budget over: {budget['category']}, {money(budget['spent'])} of {money(budget['amount'])}")
        for claim in items["fsa"]:
            if claim["urgent"]:
                add(f"fsa:{claim['id']}:{today.isocalendar()[1]}", "fsa", claim["name"],
                    f"{claim['count']} claim(s) for {money(claim['total'])} to submit, {claim['days_left']} days left")
        for item in items["closings"]:
            add(f"closing:{item['account']}:{item['closing']}", "closing", item["name"],
                f"Closing was set for {nice(item['closing'])}. Record the value and mortgage")
        for item in items["business"]:
            add(f"business:{item['key']}", "business", item["title"], item["detail"])
        cards, _, _ = card_rows()
        for card in cards:
            if card["used_pct"] is not None and card["used_pct"] >= 90:
                add(f"card:{card['id']}:{month}", "card", card["name"],
                    f"{card['used_pct']}% of its limit ({money(card['owed'])} owed)")
        soon = (today + timedelta(days=45)).isoformat()
        for debt in debt_rows():
            for p in debt["promos"]:
                if p["ends"] <= soon and debt["owed"] > 0:
                    left = min(p["balance"], debt["owed"])
                    warning = ", or interest back to the purchase date is added" if p["deferred"] else ""
                    add(f"promo:{p['id']}:{p['ends']}", "promo", debt["name"],
                        f"0% promo of {money(left)} ends {nice(p['ends'])}; pay it in full by then{warning}",
                        f"{debt['name']}: 0% promo of {money(left)} ends {p['ends']}{warning}")
        return lines

    def debt_status():
        """The saved debt plan in brief, for the weekly status; None without a saved plan."""
        settings = debt_settings()
        if not settings["started"]:
            return None
        rows = debt_rows(settings)
        view = plan_view(rows, settings)
        if not view:
            return None
        plan = view["results"][view["chosen"]]
        return dict(name=payoff.STRATEGIES[view["chosen"]][0], date=plan["date"], interest=plan["interest"],
                    owed=sum(r["owed"] for r in rows if r["included"]), payments=view["this_month"],
                    down=settings["start_total"] - sum(r["owed"] for r in rows if r["included"]),
                    started=settings["started"], at_risk=[p for p in plan["promos"] if p["left"]])

    def status_data():
        """Everything the weekly status shows: balances, cards, the month so far, budgets, bills and the Inbox."""
        today = date.today()
        accounts = attach_card_styles([dict(row) for row in sql("SELECT * FROM account ORDER BY name")])
        for account in accounts:
            account["balance"] = balance(account, today.isoformat()) if account["opened"] <= today.isoformat() else 0
            account["bank"] = bank_view(account, account["balance"])
            account["available"] = (account["bank"]["available"] if account["bank"] and account["bank"]["show_available"]
                                    and account["bank"]["available"] != account["balance"] else None)
        groups = []
        for title, kinds in KIND_GROUPS:
            members = [a for a in accounts if a["kind"] in kinds]
            if members:
                groups.append(dict(title=title, total=sum(a["balance"] for a in members), accounts=members))
        cards, card_summary, _ = card_rows()
        first, last = month_range()
        rows = month_rows(first.isoformat(), today.isoformat())
        spent = -sum(r["amount"] for r in rows if is_spending(r))
        income = sum(r["amount"] for r in rows if r["category"] == "Income")
        budgets_now, _, _ = budget_rows(first, last)
        for b in budgets_now:
            b["pct"] = min(100, round(b["spent"] * 100 / b["amount"])) if b["amount"] else 0
        bills = [dict(b) for b in sql("""SELECT bill.*, account.name AS account_name FROM bill JOIN account ON bill.account=account.id
                                         WHERE active=1 AND due<=? ORDER BY due""", ((today + timedelta(days=7)).isoformat(),))]
        for b in bills:
            b["day"] = date.fromisoformat(b["due"]).strftime("%a %b %-d")
        return dict(
            today=today, date_label=today.strftime("%A, %B %-d, %Y"), month_name=today.strftime("%B"),
            net_worth=sum(a["balance"] for a in accounts),
            assets=sum(a["balance"] for a in accounts if a["balance"] > 0),
            owed=-sum(a["balance"] for a in accounts if a["balance"] < 0),
            groups=groups, cards=cards, card_summary=card_summary, income=income, spent=spent, ahead=paid_ahead(rows),
            kept=(income - spent) if income else None, budgets=budgets_now, bills=bills, debt=debt_status(),
            cheer=month_cheer(None, month_facts(None)[0], today),
            inbox=attention_count(inbox_items(full=False)))

    def status_text(data=None):
        """The weekly status as plain text (the copy inside every status email)."""
        d = data or status_data()
        cheer = d["cheer"]
        out = [f"Household Finance status for {d['date_label']}", "", cheer["affirmation"], "", cheer["headline"]]
        out += [f"  + {w}" for w in cheer["wins"]]
        if cheer["note"]:
            out.append(cheer["note"])
        out.append("")
        for group in d["groups"]:
            out.append(f"{group['title']}: {money(group['total'])}")
            for a in group["accounts"]:
                extra = f" ({money(a['available'])} available at the bank)" if a["available"] is not None else ""
                out.append(f"  {a['name']}: {money(a['balance'])}{extra}")
            out.append("")
        out += [f"Net worth: {money(d['net_worth'])}", ""]
        summary = d["card_summary"]
        if d["cards"] and summary["limit"]:
            out += [f"Card credit: {money(summary['available'])} available of {money(summary['limit'])} in limits"
                    f" ({summary['used_pct']}% used)", ""]
        out += [f"{d['month_name']} so far: {money(d['income'])} in, {money(d['spent'])} spent",
                *([f"Money in includes {money(d['ahead']['amount'])} paid {d['ahead']['days']}."] if d["ahead"] else []), ""]
        if d["budgets"]:
            out.append("Budgets:")
            for b in d["budgets"]:
                note = {"over": " (over)", "close": " (close to the limit)"}.get(b["status"], "")
                out.append(f"  {b['category']}: {money(b['spent'])} of {money(b['amount'])}{note}")
            out.append("")
        if d["bills"]:
            out.append("Bills in the next 7 days:")
            out += [f"  {b['due']}  {b['name']}: {money(b['amount'])}" for b in d["bills"]]
            out.append("")
        if d.get("debt"):
            debt = d["debt"]
            progress = f"{money(debt['down'])} paid down since {debt['started']}, " if debt["down"] > 0 else ""
            out.append(f"Debt plan ({debt['name']}): {progress}debt-free by {debt['date'] or 'not in 50 years'}; "
                       f"{money(debt['owed'])} to go")
            out += [f"  This month: {money(p['amount'])} to {p['name']}" for p in debt["payments"]]
            out += [f"  Promo at risk: {money(p['left'])} of the {p['debt']} promo left when it ends {p['ends']}"
                    for p in debt["at_risk"]]
            out.append("")
        out.append(f"Inbox: {d['inbox']} item{'s' if d['inbox'] != 1 else ''} waiting. {app_link('/inbox')}")
        return "\n".join(out)

    def status_email(title="Weekly status"):
        """(text, html, pictures) for the status email; pictures are the company logos the html shows."""
        data = status_data()
        banks = debt_banks()
        cids, pictures = email_logos([(b["name"], banks.get(b["account"])) for b in data["bills"]] +
                                     [(p["name"], banks.get(p.get("account"))) for p in (data["debt"] or {}).get("payments", [])])
        return (status_text(data), render_template("email/status.html", d=data, title=title, link=app_link, logos=cids),
                pictures)

    def mail_footer_text():
        return (f"\n\nOpen the Inbox: {app_link('/inbox')}\n"
                f"Change what you receive under My account: {app_link('/account/settings')}\n")

    ALERT_DAYS = 4  # transactions posted this recently can still alert; banks post a few days late

    def alert_settings(user_id):
        row = sql("SELECT * FROM alert_setting WHERE user_id=?", (user_id,)).fetchone()
        return dict(row) if row else dict(large_charge=None, large_deposit=None, fees=0, whose="all")

    def alert_matches(setting, slot, since):
        """Transactions posted since ``since`` that a person's alerts are about, newest first, each with ``alert``
        (charge, deposit or fee). Moves between your own accounts and card payments (Transfer) never alert."""
        if not (setting["large_charge"] or setting["large_deposit"] or setting["fees"]):
            return []
        query = """SELECT entry.id, entry.posted, entry.memo, entry.amount, entry.category, entry.account,
                          account.name AS account_name, account.owner
                   FROM entry JOIN account ON account.id=entry.account
                   LEFT JOIN excluded_entry ON entry.id=excluded_entry.entry
                   WHERE excluded_entry.entry IS NULL AND entry.posted>=? AND entry.posted<=? AND entry.category<>'Transfer'"""
        params = [since, date.today().isoformat()]
        if setting["whose"] == "mine" and slot:
            query += " AND account.owner IN (0, ?)"
            params.append(slot)
        names, found = merchant_names(), []
        for row in sql(query + " ORDER BY entry.posted DESC, entry.id", params):
            row = dict(row, name=names.get(row["memo"]) or merchant_key(row["memo"]) or row["memo"])
            if setting["fees"] and row["category"] == "Interest & fees" and row["amount"] < 0:
                found.append(dict(row, alert="fee", name=row["memo"]))  # the bank's words say what the fee was for
            elif setting["large_charge"] and row["amount"] <= -setting["large_charge"]:
                found.append(dict(row, alert="charge"))
            elif setting["large_deposit"] and row["amount"] >= setting["large_deposit"]:
                found.append(dict(row, alert="deposit"))
        return found

    def alert_lines(person):
        """A person's alerts as reminder lines, keyed so each transaction alerts once."""
        since = (date.today() - timedelta(days=ALERT_DAYS)).isoformat()
        lines = []
        for row in alert_matches(alert_settings(person["user_id"]), person["slot"], since):
            when = date.fromisoformat(row["posted"]).strftime("%a, %b %-d")
            amount = money(abs(row["amount"]))
            title = {"charge": f"{amount} at {row['name']}", "deposit": f"{amount} from {row['name']}",
                     "fee": f"{amount} · {row['name']}"}[row["alert"]]
            word = {"charge": "Large charge", "deposit": "Money in", "fee": "Fee or interest"}[row["alert"]]
            lines.append(dict(key=f"alert:{row['id']}", kind=row["alert"], title=title, detail=f"{when} · {row['account_name']}",
                              text=f"{word}: {amount} {dict(deposit='from', charge='at').get(row['alert'], '·')} {row['name']} "
                                   f"({row['account_name']}, {row['posted']})", amount=None, badge=None, when=None,
                              name=row["name"], sum=abs(row["amount"])))
        return lines

    def recipients(kind):
        return list(sql(f"""SELECT mail_preference.*, app_user.name, app_user.slot FROM mail_preference
                            JOIN app_user ON app_user.id=mail_preference.user_id
                            WHERE app_user.active=1 AND mail_preference.{kind}=1 ORDER BY app_user.name"""))

    def send_notifications(weekly):
        """Email new reminders to everyone who wants them, and the weekly status when ``weekly``.
        Returns a list of (address, what) that were sent."""
        sent = []
        by_days = {}
        footer = mail_footer_text()
        try:
            refresh_logos(logo_payees())
        except Exception:  # a logo is a nicety; never let it stop the reminders
            app.logger.exception("Fetching company logos failed")
        for person in recipients("reminders"):
            days = reminder_days(person["user_id"])
            if days not in by_days:
                by_days[days] = reminder_lines(days)
            done = {row["item"] for row in sql("SELECT item FROM mail_log WHERE user_id=?", (person["user_id"],))}
            new = [item for item in by_days[days] + alert_lines(person) if item["key"] not in done]
            if not new:
                continue
            heading = f"{len(new)} thing{'s' if len(new) != 1 else ''} to look at"
            cids, pictures = email_logos([(item["title"], item.get("bank")) for item in new
                                          if item["kind"] in ("bill", "overdue", "expected")])
            send_mail(person["email"], f"Household Finance: {heading}",
                      "\n".join("• " + item["text"] for item in new) + footer,
                      html=render_template("email/reminders.html", items=new, heading=heading, name=person["name"],
                                           link=app_link, today=date.today(), days=days, logos=cids),
                      pictures=pictures)
            now = datetime.now(timezone.utc).isoformat()
            for key in [item["key"] for item in new]:
                sql("INSERT INTO mail_log VALUES (?, ?, ?) ON CONFLICT (user_id, item) DO NOTHING",
                    (person["user_id"], key, now))
            db().commit()
            sent.append((person["email"], f"{len(new)} reminder(s)"))
        if weekly:
            week = "weekly:{}-{:02d}".format(*date.today().isocalendar()[:2])
            email = None
            for person in recipients("weekly"):
                if sql("SELECT 1 FROM mail_log WHERE user_id=? AND item=?", (person["user_id"], week)).fetchone():
                    continue
                email = email or status_email(f"Week of {date.today().strftime('%B %-d')}")
                send_mail(person["email"], f"Household Finance: week of {date.today().strftime('%B %-d')}",
                          email[0] + footer, html=email[1], pictures=email[2])
                sql("INSERT INTO mail_log VALUES (?, ?, ?)", (person["user_id"], week, datetime.now(timezone.utc).isoformat()))
                db().commit()
                sent.append((person["email"], "weekly status"))
        # Forget reminders older than 120 days so the log stays small.
        sql("DELETE FROM mail_log WHERE sent < ?", ((datetime.now(timezone.utc) - timedelta(days=120)).isoformat(),))
        db().commit()
        return sent

    @app.cli.command("notify")
    @click.option("--weekly/--no-weekly", default=None, help="Send the weekly status (default: on Mondays).")
    def notify_cli(weekly):
        """Email reminders and, on Mondays, the weekly status (run daily from cron)."""
        apply_zone()
        if not mail_config():
            click.echo("Email isn't set up; nothing sent.")
            return
        weekly = date.today().weekday() == 0 if weekly is None else weekly
        try:
            sent = send_notifications(weekly)
        except mailer.MailError as exc:
            click.echo(f"Email failed: {exc}", err=True)
            raise SystemExit(1)
        for address, what in sent:
            click.echo(f"{address}: {what}")
        if not sent:
            click.echo("Nothing new to send.")

    @app.route("/admin/email", methods=["GET", "POST"])
    def admin_email():
        config = mail_config()
        if request.method == "POST":
            def save():
                form = request.form
                if form.get("action") == "test":
                    pref = sql("SELECT email FROM mail_preference WHERE user_id=?", (g.user["id"],)).fetchone()
                    to = pref["email"] if pref else None
                    if not to:
                        raise ValueError("Add your email address under My account first; the test goes there.")
                    try:
                        send_mail(to, "Household Finance test email",
                                  "This is a test from Household Finance. Email is working.\n",
                                  html=render_template("email/message.html", title="Email is working",
                                                       message="This is a test from Household Finance. Reminders and the "
                                                               "weekly status will look like this.", link=app_link))
                    except mailer.MailError as exc:
                        raise ValueError(str(exc)) from exc
                    audit("Admin sent test email", to)
                    flash(f"Test email sent to {to}.", "success")
                    return
                if form.get("action") == "toggle" and config:
                    sql("UPDATE mail_settings SET enabled=? WHERE id=1", (0 if config["enabled"] else 1,))
                    audit("Admin " + ("paused" if config["enabled"] else "resumed") + " email", "")
                    return
                host = form.get("host", "").strip()
                if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host):
                    raise ValueError("Enter the mail server's name, such as smtp.gmail.com.")
                try:
                    port = int(form.get("port", ""))
                except ValueError:
                    port = 0
                if not 1 <= port <= 65535:
                    raise ValueError("Enter the port, usually 587 or 465.")
                security = form.get("security")
                if security not in mailer.SECURITY:
                    raise ValueError("Choose how to secure the connection.")
                sender = mailer.valid_address(form.get("sender"))
                if not sender:
                    raise ValueError("Enter the address emails come from.")
                username = form.get("username", "").strip()[:254]
                new_password = form.get("password", "")
                secret = cipher.encrypt(new_password.encode()).decode() if new_password else (config["secret"] if config else None)
                sql("""INSERT INTO mail_settings (id, host, port, security, username, secret, sender) VALUES (1, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT (id) DO UPDATE SET host=excluded.host, port=excluded.port, security=excluded.security,
                       username=excluded.username, secret=excluded.secret, sender=excluded.sender""",
                    (host, port, security, username, secret, sender))
                audit("Admin saved email settings", f"{host}:{port}")
                flash("Email settings saved. Send a test to check them.", "success")

            return mutation(save, "admin_email")
        people = list(sql("""SELECT app_user.name, app_user.username, mail_preference.email, mail_preference.reminders,
                                    mail_preference.weekly FROM app_user
                             LEFT JOIN mail_preference ON mail_preference.user_id=app_user.id
                             WHERE app_user.active=1 ORDER BY app_user.name"""))
        return show("admin_email.html", config=config, security=mailer.SECURITY, people=people,
                    unlocked_until=datetime.fromtimestamp(session.get("admin_until", 0)).strftime("%-I:%M %p"))

    @app.route("/account/settings", methods=["GET", "POST"])
    def my_account():
        if request.method == "POST":
            action = request.form.get("action")
            if action == "password":
                rate_limit(f"password:{g.user['id']}", 10)
                current = request.form.get("current", "")
                new = request.form.get("new", "")
                if len(current) > 256 or not check_password_hash(g.user["password"], current):
                    flash("Your current password didn't match.", "error")
                elif problem := password_problem(new):
                    flash(problem, "error")
                elif new != request.form.get("confirm", ""):
                    flash("The new passwords don't match.", "error")
                elif new == current:
                    flash("Choose a password different from the current one.", "error")
                else:
                    sql("UPDATE app_user SET password=?, must_change=0, version=version+1 WHERE id=?",
                        (hash_password(new), g.user["id"]))
                    session["version"] = g.user["version"] + 1  # keep this session, sign out the others
                    audit("User changed password", g.user["username"])
                    db().commit()
                    flash("Password changed. Other devices were signed out.", "success")
                    return redirect(url_for("dashboard"))
            elif action == "email":
                address = request.form.get("email", "").strip()
                if not address:
                    sql("DELETE FROM mail_preference WHERE user_id=?", (g.user["id"],))
                    audit("User turned off email", g.user["username"])
                    db().commit()
                    flash("You won't receive emails.", "success")
                elif not mailer.valid_address(address):
                    flash("That doesn't look like an email address.", "error")
                else:
                    reminders, weekly = int(bool(request.form.get("reminders"))), int(bool(request.form.get("weekly")))
                    sql("""INSERT INTO mail_preference VALUES (?, ?, ?, ?) ON CONFLICT (user_id) DO UPDATE SET
                           email=excluded.email, reminders=excluded.reminders, weekly=excluded.weekly""",
                        (g.user["id"], address, reminders, weekly))
                    lead = request.form.get("remind_days", "")
                    if lead.isdigit() and int(lead) in REMIND_CHOICES:
                        sql("""INSERT INTO reminder_lead VALUES (?, ?, ?) ON CONFLICT (user_id) DO UPDATE SET
                               days=excluded.days, updated=excluded.updated""",
                            (g.user["id"], int(lead), datetime.now(timezone.utc).isoformat()))
                    audit("User saved email choices", g.user["username"])
                    db().commit()
                    flash("Email choices saved.", "success")
            elif action == "alerts":
                def limit(field):
                    raw = request.form.get(field, "").strip()
                    if not raw:
                        return None
                    value = cents(raw)
                    if value <= 0:
                        raise ValueError("Alert amounts must be more than $0. Leave a box empty to turn that alert off.")
                    return value
                try:
                    charge, deposit = limit("large_charge"), limit("large_deposit")
                except ValueError as exc:
                    flash(str(exc), "error")
                    return redirect(url_for("my_account") + "#alerts")
                fees = int(bool(request.form.get("fees")))
                whose = "mine" if request.form.get("whose") == "mine" else "all"
                sql("""INSERT INTO alert_setting VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (user_id) DO UPDATE SET
                       large_charge=excluded.large_charge, large_deposit=excluded.large_deposit, fees=excluded.fees,
                       whose=excluded.whose, updated=excluded.updated""",
                    (g.user["id"], charge, deposit, fees, whose, datetime.now(timezone.utc).isoformat()))
                parts = [f"charges over {money(charge)}" if charge else "", f"deposits over {money(deposit)}" if deposit else "",
                         "fees and interest" if fees else ""]
                audit("Alerts saved", ", ".join(p for p in parts if p) or "off")
                db().commit()
                flash("Alerts saved." if any(parts) else "Alerts are off.", "success")
                return redirect(url_for("my_account") + "#alerts")
            elif action == "email-now":
                rate_limit(f"email-now:{g.user['id']}", 5)
                pref = sql("SELECT email FROM mail_preference WHERE user_id=?", (g.user["id"],)).fetchone()
                if not pref:
                    flash("Add your email address first.", "error")
                else:
                    try:
                        text, html, pictures = status_email("Your status")
                        send_mail(pref["email"], "Household Finance status", text + mail_footer_text(), html=html,
                                  pictures=pictures)
                        flash(f"Status email sent to {pref['email']}.", "success")
                    except mailer.MailError as exc:
                        flash(str(exc), "error")
            elif action == "passkey-add":
                rate_limit(f"passkey:{g.user['id']}", 10)
                fresh = time.time() - session.get("verified_at", 0) < PASSKEY_FRESH
                challenge = take_challenge(g.user["id"], "register")
                raw = request.form.get("credential", "")
                if not fresh and not check_code(g.user, request.form.get("code", "")):
                    db().commit()
                    flash("Enter a current authenticator code to add a passkey.", "error")
                elif not challenge or not raw or len(raw) > 20000:
                    flash("The passkey wasn't saved. Try again.", "error")
                else:
                    try:
                        result = webauthn.verify_registration_response(
                            credential=raw, expected_challenge=challenge, expected_rp_id=app.config["PASSKEY_HOST"],
                            expected_origin=app.config["PASSKEY_ORIGIN"], require_user_verification=True)
                        transports = json.loads(raw).get("response", {}).get("transports") or []
                    except PASSKEY_ERRORS:
                        result = None
                    if not result:
                        flash("The passkey wasn't saved. Try again.", "error")
                    else:
                        name = " ".join((request.form.get("name") or "").split())[:60] or "Passkey"
                        key_id = webauthn.helpers.bytes_to_base64url(result.credential_id)
                        sql("""INSERT INTO passkey (id, user_id, name, public_key, sign_count, transports, created)
                               VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO NOTHING""",
                            (key_id, g.user["id"], name, webauthn.helpers.bytes_to_base64url(result.credential_public_key),
                             result.sign_count, ",".join(str(t) for t in transports if isinstance(t, str))[:100],
                             datetime.now(timezone.utc).isoformat()))
                        audit("User added a passkey", f"{g.user['username']} · {name}")
                        db().commit()
                        flash(f"Passkey “{name}” added. Next time, sign in with it instead of a code.", "success")
            elif action == "passkey-remove":
                row = sql("SELECT name FROM passkey WHERE id=? AND user_id=?",
                          (request.form.get("passkey", ""), g.user["id"])).fetchone()
                if row:
                    sql("DELETE FROM passkey WHERE id=? AND user_id=?", (request.form["passkey"], g.user["id"]))
                    audit("User removed a passkey", f"{g.user['username']} · {row['name']}")
                    db().commit()
                    flash(f"Passkey “{row['name']}” removed. Also delete it from that device's password settings.", "success")
            elif action == "signout-others":
                sql("UPDATE app_user SET version=version+1 WHERE id=?", (g.user["id"],))
                session["version"] = g.user["version"] + 1
                audit("User signed out other sessions", g.user["username"])
                db().commit()
                flash("Every other device was signed out.", "success")
            return redirect(url_for("my_account"))
        register = None
        if passkeys_here() and not g.user["must_change"]:
            keys = user_passkeys(g.user["id"])
            options = webauthn.generate_registration_options(
                rp_id=app.config["PASSKEY_HOST"], rp_name="Household Finance", user_id=g.user["id"].encode(),
                user_name=g.user["username"], user_display_name=g.user["name"],
                exclude_credentials=passkey_descriptors(keys),
                authenticator_selection=webauthn.helpers.structs.AuthenticatorSelectionCriteria(
                    resident_key=webauthn.helpers.structs.ResidentKeyRequirement.PREFERRED,
                    user_verification=webauthn.helpers.structs.UserVerificationRequirement.REQUIRED))
            remember_challenge(g.user["id"], "register", options.challenge)
            register = webauthn.options_to_json(options)
        alerts = alert_settings(g.user["id"])
        return show("account_settings.html", roles=ROLES, passkeys=user_passkeys(g.user["id"]), register=register,
                    passkey_host=app.config["PASSKEY_HOST"],
                    needs_code=time.time() - session.get("verified_at", 0) >= PASSKEY_FRESH, mail_pref=sql(
            "SELECT * FROM mail_preference WHERE user_id=?", (g.user["id"],)).fetchone(), mail_ready=bool(mail_config()),
                    remind_days=reminder_days(g.user["id"]), remind_choices=REMIND_CHOICES,
                    alerts=alerts, alert_preview=alert_matches(alerts, g.user["slot"], (date.today() - timedelta(days=30)).isoformat())[:8])

    home = papers.register(app, SimpleNamespace(
        sql=sql, show=show, mutation=mutation, audit=audit, balance=balance, money=money, get_account=get_account,
        get_asset=get_asset, set_value=set_value, set_debt_terms=set_debt_terms, percent_bp=percent_bp,
        text_service=text_service, rate_limit=rate_limit))

    # ------------------------------------------------------------------ business
    biz = business_pages.register(app, SimpleNamespace(
        sql=sql, db=db, show=show, mutation=mutation, audit=audit, cipher=cipher, owner_value=owner_value,
        owner_labels=owner_labels, send_mail=send_mail, mail_config=mail_config, tax_summary=tax_summary,
        tax_years=tax_years, apply_zone=apply_zone))

    @app.context_processor
    def constants():
        review = attention = 0
        if getattr(g, "user", None) and session.get("verified") and request.endpoint not in {"static", "receipt_file"}:
            review = sql("SELECT COUNT(*) AS n FROM receipt WHERE status='review'").fetchone()["n"]
            attention = attention_count(inbox_items(full=False))
        signed_in = has_request_context() and session.get("verified")
        ends = session.get("verified_at", 0) + SESSION_SECONDS if signed_in else None
        return dict(kinds=KINDS, institutions=INSTITUTIONS, review_count=review, attention_count=attention,
                    session_ends=ends)

    return app
