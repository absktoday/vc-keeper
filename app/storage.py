from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, Optional

DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
STATE_FILE = DATA_DIR / "state.json"


@dataclass
class GuildVoiceState:
    channel_id: Optional[int] = None
    auto_reconnect: bool = True
    self_deaf: bool = True
    self_mute: bool = True
    total_vc_seconds: float = 0.0
    reconnect_count: int = 0


@dataclass
class BotState:
    guilds: Dict[str, GuildVoiceState] = field(default_factory=dict)

    def get_guild(self, guild_id: int) -> GuildVoiceState:
        key = str(guild_id)
        if key not in self.guilds:
            self.guilds[key] = GuildVoiceState()
        return self.guilds[key]


def load_state() -> BotState:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not STATE_FILE.exists():
        return BotState()
    try:
        raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        # Migrate legacy single-guild format if present
        if "guilds" not in raw and raw.get("guild_id"):
            gid = str(raw["guild_id"])
            return BotState(
                guilds={
                    gid: GuildVoiceState(
                        channel_id=raw.get("channel_id"),
                        auto_reconnect=bool(raw.get("auto_reconnect", True)),
                        self_deaf=bool(raw.get("self_deaf", True)),
                        self_mute=bool(raw.get("self_mute", True)),
                        total_vc_seconds=float(raw.get("total_vc_seconds", 0.0)),
                        reconnect_count=int(raw.get("reconnect_count", 0)),
                    )
                }
            )

        guilds: Dict[str, GuildVoiceState] = {}
        for gid, gdata in raw.get("guilds", {}).items():
            guilds[str(gid)] = GuildVoiceState(
                channel_id=gdata.get("channel_id"),
                auto_reconnect=bool(gdata.get("auto_reconnect", True)),
                self_deaf=bool(gdata.get("self_deaf", True)),
                self_mute=bool(gdata.get("self_mute", True)),
                total_vc_seconds=float(gdata.get("total_vc_seconds", 0.0)),
                reconnect_count=int(gdata.get("reconnect_count", 0)),
            )
        return BotState(guilds=guilds)
    except Exception:
        return BotState()


def save_state(state: BotState) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    payload = {"guilds": {gid: asdict(gs) for gid, gs in state.guilds.items()}}
    tmp_file = STATE_FILE.with_suffix(".tmp")
    tmp_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp_file.replace(STATE_FILE)
