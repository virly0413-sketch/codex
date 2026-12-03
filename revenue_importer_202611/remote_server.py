"""Private OAuth broker: invitees authorize channels; only admins can query revenue."""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import secrets
import sqlite3
import time
from calendar import monthrange
from pathlib import Path
from urllib.parse import urlparse

from cryptography.fernet import Fernet
from flask import Flask, abort, jsonify, redirect, request

from revenue_core import CHANNEL_ID, CURRENCY, MONTH, SCOPES, YEAR


def token_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _page(title: str, body: str) -> str:
    return ("<!doctype html><html lang='zh-CN'><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>频道授权</title><style>body{font-family:system-ui,sans-serif;"
            "max-width:560px;margin:12vh auto;padding:24px;color:#17222e}"
            "main{border:1px solid #dbe1e8;border-radius:14px;padding:28px}"
            "button{background:#1467d9;color:white;border:0;border-radius:8px;"
            "padding:12px 22px;font-size:16px;cursor:pointer}p{line-height:1.7}"
            "small{color:#657687}</style><main><h1>" + html.escape(title) +
            "</h1>" + body + "</main></html>")


class GoogleOAuth:
    def __init__(self, client_file: Path, redirect_uri: str):
        self.client_file = client_file
        self.redirect_uri = redirect_uri

    def _flow(self, state: str | None = None):
        from google_auth_oauthlib.flow import Flow
        flow = Flow.from_client_secrets_file(str(self.client_file), scopes=SCOPES, state=state)
        flow.redirect_uri = self.redirect_uri
        return flow

    def authorization_url(self, state: str) -> str:
        url, returned_state = self._flow(state).authorization_url(
            access_type="offline", prompt="select_account consent"
        )
        if returned_state != state:
            raise RuntimeError("Google OAuth state mismatch")
        return url

    def exchange(self, code: str):
        flow = self._flow()
        flow.fetch_token(code=code)
        return flow.credentials

    def channel_identity(self, credentials):
        from googleapiclient.discovery import build
        api = build("youtube", "v3", credentials=credentials, cache_discovery=False)
        return api.channels().list(part="id,snippet", mine=True, maxResults=50).execute(num_retries=3).get("items", [])

    def serialize(self, credentials) -> str:
        return credentials.to_json()

    def deserialize(self, value: str):
        from google.oauth2.credentials import Credentials
        return Credentials.from_authorized_user_info(json.loads(value), scopes=SCOPES)

    def revenue(self, credentials, channel_id: str, year: int, month: int):
        from google.auth.transport.requests import Request
        from googleapiclient.discovery import build
        if not credentials.valid and credentials.expired and credentials.refresh_token:
            credentials.refresh(Request())
        if not credentials.valid:
            raise ValueError("授权已过期，请重新授权该频道。")
        last = monthrange(year, month)[1]
        api = build("youtubeAnalytics", "v2", credentials=credentials, cache_discovery=False)
        return api.reports().query(
            ids=f"channel=={channel_id}", startDate=f"{year}-{month:02d}-01",
            endDate=f"{year}-{month:02d}-{last:02d}", metrics="estimatedRevenue",
            dimensions="day", currency=CURRENCY, sort="day"
        ).execute(num_retries=3)


def create_app(config: dict | None = None, oauth=None) -> Flask:
    """Build app. No workbook is accepted or stored on this server."""
    config = config or {}
    base = (config.get("PUBLIC_BASE_URL") or os.environ.get("PUBLIC_BASE_URL") or "").rstrip("/")
    admin_key = config.get("ADMIN_API_KEY") or os.environ.get("ADMIN_API_KEY") or ""
    fernet_key = config.get("FERNET_KEY") or os.environ.get("FERNET_KEY") or ""
    db_path = Path(config.get("DATABASE_PATH") or os.environ.get("DATABASE_PATH") or "remote_data/authorizations.sqlite3")
    client_file = Path(config.get("GOOGLE_WEB_CLIENT_JSON") or os.environ.get("GOOGLE_WEB_CLIENT_JSON") or "web_client_secret.json")
    parsed = urlparse(base)
    if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1"}):
        raise ValueError("PUBLIC_BASE_URL 必须是 HTTPS 地址；本机测试可用 http://localhost。")
    if not parsed.netloc or parsed.path or parsed.query or parsed.fragment:
        raise ValueError("PUBLIC_BASE_URL 只能是站点根地址，例如 https://auth.example.com")
    if len(admin_key) < 32:
        raise ValueError("ADMIN_API_KEY 至少 32 个字符。")
    cipher = Fernet(fernet_key.encode("ascii") if isinstance(fernet_key, str) else fernet_key)
    if oauth is None:
        if not client_file.is_file():
            raise FileNotFoundError("缺少 Web 类型 OAuth 客户端 JSON：" + str(client_file))
        oauth = GoogleOAuth(client_file, base + "/oauth/callback")

    db_path.parent.mkdir(parents=True, exist_ok=True)

    def connection():
        db = sqlite3.connect(db_path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    with connection() as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS invites (
                token_hash TEXT PRIMARY KEY, expires_at INTEGER NOT NULL, created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS invite_channels (
                invite_hash TEXT NOT NULL, channel_id TEXT NOT NULL, channel_name TEXT NOT NULL,
                PRIMARY KEY (invite_hash, channel_id),
                FOREIGN KEY (invite_hash) REFERENCES invites(token_hash) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS oauth_states (
                state_hash TEXT PRIMARY KEY, invite_token TEXT NOT NULL, channel_id TEXT NOT NULL,
                expires_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS channel_tokens (
                channel_id TEXT PRIMARY KEY, display_name TEXT NOT NULL,
                encrypted_credentials BLOB NOT NULL, updated_at INTEGER NOT NULL
            );
        """)

    app = Flask(__name__)
    app.json.ensure_ascii = False
    app.config["MAX_CONTENT_LENGTH"] = 65536

    @app.after_request
    def headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
            "base-uri 'none'; frame-ancestors 'none'"
        )
        return response

    def admin_only():
        supplied = request.headers.get("X-Admin-Key", "")
        if not hmac.compare_digest(supplied, admin_key):
            abort(401)

    def valid_invite(db, raw_token: str):
        if len(raw_token) > 100:
            return None
        return db.execute("SELECT * FROM invites WHERE token_hash=? AND expires_at>?",
                          (token_hash(raw_token), int(time.time()))).fetchone()

    @app.get("/health")
    def health():
        return jsonify({"ok": True})

    @app.post("/admin/invites")
    def create_invite():
        admin_only()
        data = request.get_json(silent=True) or {}
        channels = data.get("channels")
        hours = data.get("expires_hours", 72)
        if not isinstance(hours, int) or not 1 <= hours <= 168:
            return jsonify({"error": "expires_hours must be between 1 and 168"}), 400
        if not isinstance(channels, list) or not 1 <= len(channels) <= 50:
            return jsonify({"error": "channels must contain 1 to 50 entries"}), 400
        pairs = []
        for entry in channels:
            if not isinstance(entry, dict):
                return jsonify({"error": "invalid channel"}), 400
            cid, name = entry.get("id"), entry.get("name")
            if not isinstance(cid, str) or not CHANNEL_ID.fullmatch(cid) or not isinstance(name, str) or not name.strip():
                return jsonify({"error": "each channel needs a UC... ID and name"}), 400
            pairs.append((cid, name.strip()[:120]))
        if len({cid for cid, _ in pairs}) != len(pairs):
            return jsonify({"error": "duplicate channel ID"}), 400
        raw = secrets.token_urlsafe(32)
        digest = token_hash(raw)
        now = int(time.time())
        with connection() as db:
            db.execute("INSERT INTO invites VALUES (?,?,?)", (digest, now + hours * 3600, now))
            db.executemany("INSERT INTO invite_channels VALUES (?,?,?)",
                           [(digest, cid, name) for cid, name in pairs])
        return jsonify({"invite_url": base + "/invite/" + raw, "expires_at": now + hours * 3600,
                        "channel_count": len(pairs)})

    @app.get("/invite/<raw_token>")
    def invite_page(raw_token):
        with connection() as db:
            invite = valid_invite(db, raw_token)
            if not invite:
                return _page("链接无效或已过期", "<p>请联系发送链接的人获取新链接。</p>"), 404
            entries = db.execute("""SELECT ic.channel_id, ic.channel_name, ct.channel_id IS NOT NULL AS done
                FROM invite_channels ic LEFT JOIN channel_tokens ct ON ic.channel_id=ct.channel_id
                WHERE ic.invite_hash=? ORDER BY ic.rowid""", (invite["token_hash"],)).fetchall()
        pending = [row for row in entries if not row["done"]]
        if not pending:
            return _page("授权完成", "<p>此链接对应的频道均已授权。你可以关闭页面。</p>")
        next_name = html.escape(pending[0]["channel_name"])
        body = (f"<p>需要授权的频道：<b>{next_name}</b></p>"
                f"<p>已完成 {len(entries)-len(pending)}/{len(entries)} 个。"
                "请在 Google 页面选择拥有该频道权限的账号或品牌账号。</p>"
                f"<form method='post' action='/invite/{html.escape(raw_token, quote=True)}/start'>"
                "<button type='submit'>前往 Google 授权</button></form>"
                "<p><small>此页面不展示收益或表格内容。</small></p>")
        if request.args.get("error") == "wrong_channel":
            body = "<p>刚才选中的账号不属于目标频道，请重新选择。</p>" + body
        return _page("频道授权", body)

    @app.post("/invite/<raw_token>/start")
    def start_oauth(raw_token):
        with connection() as db:
            invite = valid_invite(db, raw_token)
            if not invite:
                abort(404)
            row = db.execute("""SELECT ic.channel_id FROM invite_channels ic
                LEFT JOIN channel_tokens ct ON ic.channel_id=ct.channel_id
                WHERE ic.invite_hash=? AND ct.channel_id IS NULL ORDER BY ic.rowid LIMIT 1""",
                (invite["token_hash"],)).fetchone()
            if not row:
                return redirect("/invite/" + raw_token, code=303)
            channel_id = row["channel_id"]
            state = secrets.token_urlsafe(32)
            db.execute("INSERT INTO oauth_states VALUES (?,?,?,?)",
                       (token_hash(state), raw_token, channel_id, int(time.time()) + 600))
        try:
            url = oauth.authorization_url(state)
        except Exception:
            app.logger.exception("Unable to start Google OAuth")
            return _page("授权暂不可用", "<p>请稍后重试或联系管理员。</p>"), 502
        return redirect(url, code=303)

    @app.get("/oauth/callback")
    def callback():
        state = request.args.get("state", "")
        code = request.args.get("code", "")
        if not state or not code:
            return _page("授权未完成", "<p>Google 未返回授权结果，请返回原链接重试。</p>"), 400
        with connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM oauth_states WHERE state_hash=? AND expires_at>?",
                             (token_hash(state), int(time.time()))).fetchone()
            if not row:
                abort(400)
            db.execute("DELETE FROM oauth_states WHERE state_hash=?", (token_hash(state),))
        raw_token, expected_id = row["invite_token"], row["channel_id"]
        with connection() as db:
            if not valid_invite(db, raw_token):
                abort(400)
        try:
            credentials = oauth.exchange(code)
            items = oauth.channel_identity(credentials)
            matched = next((item for item in items if item.get("id") == expected_id), None)
            if not matched:
                return redirect("/invite/" + raw_token + "?error=wrong_channel", code=303)
            if not getattr(credentials, "refresh_token", None):
                return _page("授权未完成", "<p>Google 未返回持续授权，请联系管理员重新授权。</p>"), 400
            encrypted = cipher.encrypt(oauth.serialize(credentials).encode("utf-8"))
            with connection() as db:
                db.execute("""INSERT INTO channel_tokens VALUES (?,?,?,?)
                    ON CONFLICT(channel_id) DO UPDATE SET display_name=excluded.display_name,
                    encrypted_credentials=excluded.encrypted_credentials, updated_at=excluded.updated_at""",
                    (expected_id, matched.get("snippet", {}).get("title", expected_id), encrypted, int(time.time())))
        except Exception:
            app.logger.exception("Google OAuth callback failed")
            return _page("授权暂未完成", "<p>请返回原链接重试，或联系管理员。</p>"), 502
        return redirect("/invite/" + raw_token, code=303)

    @app.post("/admin/status")
    def status():
        admin_only()
        data = request.get_json(silent=True) or {}
        ids = data.get("channel_ids", [])
        if not isinstance(ids, list) or len(ids) > 100 or any(not isinstance(i, str) or not CHANNEL_ID.fullmatch(i) for i in ids):
            return jsonify({"error": "invalid channel_ids"}), 400
        with connection() as db:
            known = {r["channel_id"] for r in db.execute("SELECT channel_id FROM channel_tokens").fetchall()}
        return jsonify({"authorized_ids": [cid for cid in ids if cid in known]})

    @app.post("/admin/revenue")
    def revenue():
        admin_only()
        data = request.get_json(silent=True) or {}
        cid = data.get("channel_id")
        year, month = data.get("year", YEAR), data.get("month", MONTH)
        if not isinstance(cid, str) or not CHANNEL_ID.fullmatch(cid) or type(year) is not int or type(month) is not int or not (2020 <= year <= 2100 and 1 <= month <= 12):
            return jsonify({"error": "invalid request"}), 400
        with connection() as db:
            row = db.execute("SELECT encrypted_credentials FROM channel_tokens WHERE channel_id=?", (cid,)).fetchone()
        if not row:
            return jsonify({"status": "not_authorized", "channel_id": cid}), 404
        try:
            credentials = oauth.deserialize(cipher.decrypt(row["encrypted_credentials"]).decode("utf-8"))
            report = oauth.revenue(credentials, cid, year, month)
            encrypted = cipher.encrypt(oauth.serialize(credentials).encode("utf-8"))
            with connection() as db:
                db.execute("UPDATE channel_tokens SET encrypted_credentials=?, updated_at=? WHERE channel_id=?",
                           (encrypted, int(time.time()), cid))
            return jsonify({"status": "ok", "channel_id": cid, "currency": CURRENCY, "report": report})
        except Exception as exc:
            app.logger.exception("Revenue API failed for %s", cid)
            return jsonify({"status": "error", "channel_id": cid, "error": str(exc)[:300]}), 502

    return app


if __name__ == "__main__":
    create_app().run(host="127.0.0.1", port=5000)
