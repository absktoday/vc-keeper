from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
STATE_FILE = DATA_DIR / "state.json"


@dataclass
class BotState:
    guild_id: Optional[int] = None
    channel_id: Optional[int] = None
    auto_reconnect: bool = True
    self_deaf: bool = True
    self_mute: bool = True
    total_vc_seconds: float = 0.0
    reconnect_count: int = 0


def load_state() -> BotState:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not STATE_FILE.exists():
        return BotState()
    try:
        raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return BotState(
            guild_id=raw.get("guild_id"),
            channel_id=raw.get("channel_id"),
            auto_reconnect=bool(raw.get("auto_reconnect", True)),
            self_deaf=bool(raw.get("self_deaf", True)),
            self_mute=bool(raw.get("self_mute", True)),
            total_vc_seconds=float(raw.get("total_vc_seconds", 0.0)),
            reconnect_count=int(raw.get("reconnect_count", 0)),
        )
    except Exception:
        return BotState()


def save_state(state: BotState) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp_file = STATE_FILE.with_suffix(".tmp")
    tmp_file.write_text(json.dumps(asdict(state), indent=2), encoding="utf-8")
    tmp_file.replace(STATE_FILE)
