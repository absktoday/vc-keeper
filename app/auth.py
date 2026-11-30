from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode

import httpx
from fastapi import HTTPException, Request, status

DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_OAUTH_AUTHORIZE = "https://discord.com/oauth2/authorize"
DISCORD_OAUTH_TOKEN = "https://discord.com/api/oauth2/token"

SESSION_COOKIE_NAME = "vckeeper_session"
OAUTH_STATE_COOKIE_NAME = "vckeeper_oauth_state"
SESSION_TTL_SECONDS = 60 * 60 * 24 * 7  # 7 days

# Discord permission bits that allow managing the bot in a server:
# ADMINISTRATOR (0x8) | MANAGE_GUILD (0x20) | MOVE_MEMBERS (0x1000000)
ALLOWED_PERM_MASK = 0x8 | 0x20 | 0x1000000

DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
SESSIONS_FILE = DATA_DIR / "sessions.json"


class OAuthConfig:
    def __init__(self) -> None:
        self.client_id = os.getenv("DISCORD_CLIENT_ID", "").strip()
        self.client_secret = os.getenv("DISCORD_CLIENT_SECRET", "").strip()
        self.redirect_uri = os.getenv("DISCORD_REDIRECT_URI", "").strip()
        self.session_secret = (
            os.getenv("SESSION_SECRET", "").strip() or secrets.token_hex(32)
        )
        cookie_secure_env = os.getenv("COOKIE_SECURE", "").strip().lower()
        if cookie_secure_env in ("true", "1", "yes"):
            self.cookie_secure = True
        elif cookie_secure_env in ("false", "0", "no"):
            self.cookie_secure = False
        else:
            self.cookie_secure = self.redirect_uri.startswith("https://")

    @property
    def enabled(self) -> bool:
        return bool(self.client_id and self.client_secret and self.redirect_uri)


oauth_config = OAuthConfig()


class SessionStore:
    """Lightweight server-side session store so the browser cookie stays tiny (<64 bytes)."""

    def __init__(self) -> None:
        self._sessions: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not SESSIONS_FILE.exists():
            return
        try:
            raw = json.loads(SESSIONS_FILE.read_text(encoding="utf-8"))
            now = time.time()
            self._sessions = {
                sid: data
                for sid, data in raw.items()
                if isinstance(data, dict) and data.get("exp", 0) > now
            }
        except Exception:
            self._sessions = {}

    def _save(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = SESSIONS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._sessions), encoding="utf-8")
        tmp.replace(SESSIONS_FILE)

    def create(self, data: dict[str, Any]) -> str:
        sid = secrets.token_urlsafe(32)
        self._sessions[sid] = data
        self._prune()
        self._save()
        return sid

    def get(self, sid: str) -> Optional[dict[str, Any]]:
        data = self._sessions.get(sid)
        if not data:
            return None
        if data.get("exp", 0) < time.time():
            self._sessions.pop(sid, None)
            self._save()
            return None
        return data

    def delete(self, sid: str) -> None:
        if sid in self._sessions:
            self._sessions.pop(sid, None)
            self._save()

    def _prune(self) -> None:
        now = time.time()
        expired = [sid for sid, data in self._sessions.items() if data.get("exp", 0) < now]
        for sid in expired:
            self._sessions.pop(sid, None)


session_store = SessionStore()


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def sign_payload(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    encoded = _b64url_encode(raw)
    sig = hmac.new(
        oauth_config.session_secret.encode("utf-8"),
        encoded.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{encoded}.{_b64url_encode(sig)}"


def verify_payload(token: str) -> Optional[dict[str, Any]]:
    if not token or "." not in token:
        return None
    try:
        encoded, sig_b64 = token.rsplit(".", 1)
        expected_sig = hmac.new(
            oauth_config.session_secret.encode("utf-8"),
            encoded.encode("ascii"),
            hashlib.sha256,
        ).digest()
        provided_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, provided_sig):
            return None
        data = json.loads(_b64url_decode(encoded).decode("utf-8"))
        if data.get("exp", 0) < time.time():
            return None
        return data
    except Exception:
        return None


def build_authorize_url(state: str) -> str:
    params = urlencode(
        {
            "client_id": oauth_config.client_id,
            "redirect_uri": oauth_config.redirect_uri,
            "response_type": "code",
            "scope": "identify guilds",
            "state": state,
        }
    )
    return f"{DISCORD_OAUTH_AUTHORIZE}?{params}"


async def exchange_code_for_session(code: str) -> str:
    async with httpx.AsyncClient(timeout=15.0) as client:
        token_res = await client.post(
            DISCORD_OAUTH_TOKEN,
            data={
                "client_id": oauth_config.client_id,
                "client_secret": oauth_config.client_secret,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": oauth_config.redirect_uri,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if token_res.status_code != 200:
            print(
                f"[oauth] Token exchange failed ({token_res.status_code}): {token_res.text}",
                flush=True,
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Discord OAuth token exchange failed.",
            )
        access_token = token_res.json().get("access_token")
        if not access_token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Discord did not return an access token.",
            )

        headers = {"Authorization": f"Bearer {access_token}"}
        user_res = await client.get(f"{DISCORD_API_BASE}/users/@me", headers=headers)
        guilds_res = await client.get(f"{DISCORD_API_BASE}/users/@me/guilds", headers=headers)

        if user_res.status_code != 200 or guilds_res.status_code != 200:
            print(
                f"[oauth] Profile/guilds fetch failed: user={user_res.status_code}, guilds={guilds_res.status_code}",
                flush=True,
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Failed to fetch Discord profile or servers.",
            )

        user = user_res.json()
        guilds = guilds_res.json()

    allowed_guild_ids: list[str] = []
    for g in guilds:
        perms = int(g.get("permissions", 0))
        if g.get("owner") or (perms & ALLOWED_PERM_MASK):
            allowed_guild_ids.append(str(g["id"]))

    avatar_hash = user.get("avatar")
    if avatar_hash:
        avatar_url = f"https://cdn.discordapp.com/avatars/{user['id']}/{avatar_hash}.png?size=128"
    else:
        avatar_url = "/static/bot-avatar.jpg"

    session_data = {
        "user": {
            "id": str(user["id"]),
            "username": user.get("global_name") or user.get("username") or "Discord User",
            "avatar_url": avatar_url,
        },
        "allowed_guild_ids": allowed_guild_ids,
        "exp": int(time.time()) + SESSION_TTL_SECONDS,
    }
    sid = session_store.create(session_data)
    print(
        f"[oauth] Signed in {session_data['user']['username']} ({len(allowed_guild_ids)} manageable servers)",
        flush=True,
    )
    return sid


def get_session(request: Request) -> Optional[dict[str, Any]]:
    sid = request.cookies.get(SESSION_COOKIE_NAME)
    if not sid:
        return None
    return session_store.get(sid)


def require_session(request: Request) -> Optional[dict[str, Any]]:
    """Returns session dict when OAuth2 is enabled, or None when OAuth2 is disabled."""
    if not oauth_config.enabled:
        return None
    session = get_session(request)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Please sign in with Discord.",
        )
    return session


def ensure_guild_access(session: Optional[dict[str, Any]], guild_id: str) -> None:
    if session is None:
        return
    if str(guild_id) not in session.get("allowed_guild_ids", []):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to manage VC Keeper in this server.",
        )
