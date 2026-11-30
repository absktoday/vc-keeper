from __future__ import annotations

import asyncio
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .bot import VoiceKeeperBot

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
WEB_PASSWORD = os.getenv("WEB_PASSWORD", "").strip()
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

bot = VoiceKeeperBot()
security = HTTPBasic(auto_error=False)


def verify_auth(credentials: Optional[HTTPBasicCredentials] = Depends(security)) -> None:
    if not WEB_PASSWORD:
        return
    if credentials is None or not secrets.compare_digest(credentials.password, WEB_PASSWORD):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": 'Basic realm="VC Keeper"'},
        )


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
    bot_task: Optional[asyncio.Task] = None
    if DISCORD_TOKEN:
        bot_task = asyncio.create_task(_run_bot_task())
    else:
        bot.add_log("warn", "DISCORD_TOKEN is not set in .env")
    try:
        yield
    finally:
        if bot.get_active_voice_client() is not None:
            bot._stop_session_clock()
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
    guild_id: Optional[str] = None
    channel_id: str


class SettingsRequest(BaseModel):
    auto_reconnect: Optional[bool] = None
    self_deaf: Optional[bool] = None
    self_mute: Optional[bool] = None


@app.get("/", dependencies=[Depends(verify_auth)])
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/status", dependencies=[Depends(verify_auth)])
async def get_status():
    return bot.get_status_payload(token_configured=bool(DISCORD_TOKEN))


@app.get("/api/guilds", dependencies=[Depends(verify_auth)])
async def get_guilds():
    return {"guilds": bot.get_guilds_payload()}


@app.post("/api/connect", dependencies=[Depends(verify_auth)])
async def connect(req: ConnectRequest):
    try:
        channel_id = int(req.channel_id)
        guild_id = int(req.guild_id) if req.guild_id else None
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid channel or server ID.")

    ok, message = await bot.connect_to_channel(guild_id, channel_id)
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message}


@app.post("/api/disconnect", dependencies=[Depends(verify_auth)])
async def disconnect():
    ok, message = await bot.disconnect_from_voice()
    return {"ok": ok, "message": message}


@app.patch("/api/settings", dependencies=[Depends(verify_auth)])
async def update_settings(req: SettingsRequest):
    await bot.update_settings(
        auto_reconnect=req.auto_reconnect,
        self_deaf=req.self_deaf,
        self_mute=req.self_mute,
    )
    return {"ok": True, "settings": bot.get_status_payload(bool(DISCORD_TOKEN))["settings"]}
