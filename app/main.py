from __future__ import annotations

import asyncio
import logging
import os
import secrets
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)
logging.getLogger("discord.voice_client").setLevel(logging.INFO)
logging.getLogger("discord.gateway").setLevel(logging.INFO)
logging.getLogger("discord.http").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)

from .auth import (
    OAUTH_STATE_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    build_authorize_url,
    ensure_guild_access,
    exchange_code_for_session,
    get_session,
    oauth_config,
    require_session,
    session_store,
    sign_payload,
    verify_payload,
)
from .bot import VoiceKeeperBot

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
WEB_PASSWORD = os.getenv("WEB_PASSWORD", "").strip()
GITHUB_REPO_URL = os.getenv(
    "GITHUB_REPO_URL", "https://github.com/absktoday/vc-keeper"
).strip()
APP_VERSION = os.getenv("APP_VERSION", "dev").strip()
APP_COMMIT = os.getenv("APP_COMMIT", "").strip()[:7]
VERSION_LABEL = f"{APP_VERSION} ({APP_COMMIT})" if APP_COMMIT and APP_COMMIT != "unknown" else APP_VERSION
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

logger = logging.getLogger("vckeeper")
bot = VoiceKeeperBot()
security = HTTPBasic(auto_error=False)


def verify_fallback_auth(
    credentials: Optional[HTTPBasicCredentials] = Depends(security),
) -> None:
    """Used only when Discord OAuth2 is not configured and WEB_PASSWORD is set."""
    if oauth_config.enabled or not WEB_PASSWORD:
        return
    if credentials is None or not secrets.compare_digest(credentials.password, WEB_PASSWORD):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": 'Basic realm="VC Keeper"'},
        )


def get_auth_session(
    request: Request,
    _: None = Depends(verify_fallback_auth),
) -> Optional[dict]:
    return require_session(request)


async def _run_bot_task() -> None:
    try:
        await bot.start(DISCORD_TOKEN)
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        bot._last_error = f"Discord login failed: {exc}"
        bot.add_log("error", bot._last_error)


@asynccontextmanager
async def lifespan(_: FastAPI):
    logger.info("Starting VC Keeper %s", VERSION_LABEL)
    bot_task: Optional[asyncio.Task] = None
    if DISCORD_TOKEN:
        bot_task = asyncio.create_task(_run_bot_task())
    else:
        bot.add_log("warn", "DISCORD_TOKEN is not set in .env")
    try:
        yield
    finally:
        bot.flush_all_vc_times()
        if not bot.is_closed():
            await bot.close()
        if bot_task is not None:
            bot_task.cancel()
            try:
                await bot_task
            except asyncio.CancelledError:
                pass


app = FastAPI(title="VC Keeper", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class ConnectRequest(BaseModel):
    guild_id: str
    channel_id: str


class DisconnectRequest(BaseModel):
    guild_id: str


class SettingsRequest(BaseModel):
    guild_id: str
    auto_reconnect: Optional[bool] = None
    self_deaf: Optional[bool] = None
    self_mute: Optional[bool] = None


INDEX_HTML_TEMPLATE = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
LANDING_HTML_TEMPLATE = (STATIC_DIR / "landing.html").read_text(encoding="utf-8")


def _get_public_base_url(request: Request) -> str:
    if oauth_config.redirect_uri:
        parsed = urlparse(oauth_config.redirect_uri)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
    return str(request.base_url).rstrip("/")


def _get_invite_url() -> str:
    client_id = str(bot.user.id) if bot.user else oauth_config.client_id
    if client_id:
        return (
            f"https://discord.com/oauth2/authorize"
            f"?client_id={client_id}&permissions=1049600"
            f"&scope=bot%20applications.commands"
        )
    return "/auth/login"


def _render_landing(request: Request) -> HTMLResponse:
    base_url = _get_public_base_url(request)
    github_link = (
        f'<a href="{GITHUB_REPO_URL}" target="_blank" rel="noopener noreferrer">GitHub</a>'
        if GITHUB_REPO_URL.startswith(("https://", "http://"))
        else ""
    )
    html = (
        LANDING_HTML_TEMPLATE
        .replace("{{BASE_URL}}", base_url)
        .replace("{{INVITE_URL}}", _get_invite_url())
        .replace("{{GITHUB_LINK}}", github_link)
    )
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.get("/", dependencies=[Depends(verify_fallback_auth)])
async def index(request: Request) -> HTMLResponse:
    if oauth_config.enabled and get_session(request) is None:
        return _render_landing(request)
    base_url = _get_public_base_url(request)
    html = INDEX_HTML_TEMPLATE.replace("{{BASE_URL}}", base_url)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.get("/landing", dependencies=[Depends(verify_fallback_auth)])
async def landing(request: Request) -> HTMLResponse:
    return _render_landing(request)


@app.get("/auth/login")
async def auth_login():
    if not oauth_config.enabled:
        return RedirectResponse("/", status_code=302)
    state = secrets.token_urlsafe(24)
    signed_state = sign_payload({"state": state, "exp": int(time.time()) + 300})
    response = RedirectResponse(
        build_authorize_url(state),
        status_code=302,
        headers={"Cache-Control": "no-store"},
    )
    response.set_cookie(
        key=OAUTH_STATE_COOKIE_NAME,
        value=signed_state,
        max_age=300,
        path="/",
        httponly=True,
        samesite="lax",
        secure=oauth_config.cookie_secure,
    )
    return response


@app.get("/auth/callback")
async def auth_callback(request: Request, code: Optional[str] = None, state: Optional[str] = None):
    if not oauth_config.enabled:
        return RedirectResponse("/", status_code=302)
    if not code or not state:
        print("[oauth] Callback missing code or state", flush=True)
        return RedirectResponse("/?auth_error=missing_code", status_code=302)

    state_cookie = request.cookies.get(OAUTH_STATE_COOKIE_NAME)
    verified = verify_payload(state_cookie or "")
    if not verified or not secrets.compare_digest(verified.get("state", ""), state):
        print("[oauth] Callback state cookie missing or invalid", flush=True)
        return RedirectResponse("/?auth_error=invalid_state", status_code=302)

    try:
        session_id = await exchange_code_for_session(code)
    except HTTPException:
        return RedirectResponse("/?auth_error=oauth_failed", status_code=302)

    response = RedirectResponse("/", status_code=302, headers={"Cache-Control": "no-store"})
    response.delete_cookie(OAUTH_STATE_COOKIE_NAME, path="/")
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_id,
        max_age=SESSION_TTL_SECONDS,
        path="/",
        httponly=True,
        samesite="lax",
        secure=oauth_config.cookie_secure,
    )
    return response


@app.get("/auth/logout")
@app.post("/auth/logout")
async def auth_logout(request: Request):
    sid = request.cookies.get(SESSION_COOKIE_NAME)
    if sid:
        session_store.delete(sid)
    response = RedirectResponse("/", status_code=302, headers={"Cache-Control": "no-store"})
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return response


@app.get("/api/me", dependencies=[Depends(verify_fallback_auth)])
async def get_me(request: Request):
    if not oauth_config.enabled:
        payload = {"oauth_enabled": False, "authenticated": True, "user": None}
    else:
        session = get_session(request)
        if not session:
            payload = {"oauth_enabled": True, "authenticated": False, "user": None}
        else:
            payload = {
                "oauth_enabled": True,
                "authenticated": True,
                "user": session.get("user"),
            }
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@app.get("/api/guilds")
async def get_guilds(session: Optional[dict] = Depends(get_auth_session)):
    allowed = set(session["allowed_guild_ids"]) if session is not None else None
    return {"guilds": bot.get_guilds_payload(allowed_guild_ids=allowed)}


@app.get("/api/status")
async def get_status(
    guild_id: Optional[str] = Query(default=None),
    session: Optional[dict] = Depends(get_auth_session),
):
    resolved_guild_id: Optional[int] = None
    if guild_id:
        ensure_guild_access(session, guild_id)
        try:
            resolved_guild_id = int(guild_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid server ID.")
    return bot.get_status_payload(
        token_configured=bool(DISCORD_TOKEN),
        guild_id=resolved_guild_id,
    )


@app.post("/api/connect")
async def connect(
    req: ConnectRequest,
    session: Optional[dict] = Depends(get_auth_session),
):
    ensure_guild_access(session, req.guild_id)
    try:
        guild_id = int(req.guild_id)
        channel_id = int(req.channel_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid channel or server ID.")

    ok, message = await bot.connect_to_channel(guild_id, channel_id)
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message}


@app.post("/api/disconnect")
async def disconnect(
    req: DisconnectRequest,
    session: Optional[dict] = Depends(get_auth_session),
):
    ensure_guild_access(session, req.guild_id)
    try:
        guild_id = int(req.guild_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid server ID.")

    ok, message = await bot.disconnect_from_voice(guild_id)
    return {"ok": ok, "message": message}


@app.patch("/api/settings")
async def update_settings(
    req: SettingsRequest,
    session: Optional[dict] = Depends(get_auth_session),
):
    ensure_guild_access(session, req.guild_id)
    try:
        guild_id = int(req.guild_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid server ID.")

    await bot.update_settings(
        guild_id=guild_id,
        auto_reconnect=req.auto_reconnect,
        self_deaf=req.self_deaf,
        self_mute=req.self_mute,
    )
    return {
        "ok": True,
        "settings": bot.get_status_payload(bool(DISCORD_TOKEN), guild_id=guild_id)["settings"],
    }
