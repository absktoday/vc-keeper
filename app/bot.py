from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import tasks

from .storage import BotState, load_state, save_state

logger = logging.getLogger("vckeeper.bot")

# Give discord.py's built-in voice reconnect=True time to seamlessly resume
# before forcing a full disconnect + rejoin.
RESUME_GRACE_SECONDS = 30.0


def _format_duration(seconds: float) -> str:
    sec = max(0, int(seconds))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def _format_hours(seconds: float) -> str:
    sec = max(0, int(seconds))
    h, rem = divmod(sec, 3600)
    m = rem // 60
    return f"{h}h {m:02d}m"


class VoiceKeeperBot(discord.Client):
    """Multi-server Discord client that keeps one voice channel active per server."""

    def __init__(self) -> None:
        intents = discord.Intents.default()
        super().__init__(intents=intents)

        self.tree = app_commands.CommandTree(self)
        self.state: BotState = load_state()

        self.global_logs: deque[dict[str, str]] = deque(maxlen=50)
        self._guild_logs: dict[int, deque[dict[str, str]]] = defaultdict(
            lambda: deque(maxlen=50)
        )
        self._guild_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._session_started_at: dict[int, float] = {}
        self._last_flushed_at: dict[int, float] = {}
        self._disconnect_detected_at: dict[int, float] = {}
        self._manual_disconnect: set[int] = set()
        self._guild_errors: dict[int, Optional[str]] = {}
        self._last_error: Optional[str] = None
        self._initial_ready_done: bool = False

        self._register_commands()

    def _register_commands(self) -> None:
        @self.tree.command(name="join", description="Keep a voice channel active persistently")
        @app_commands.default_permissions(move_members=True)
        @app_commands.describe(channel="Voice channel to join (defaults to your current voice channel)")
        async def join_cmd(
            interaction: discord.Interaction,
            channel: Optional[discord.VoiceChannel] = None,
        ) -> None:
            if interaction.guild is None:
                await interaction.response.send_message(
                    "This command can only be used inside a server.",
                    ephemeral=True,
                )
                return

            target = channel
            if target is None:
                if (
                    isinstance(interaction.user, discord.Member)
                    and interaction.user.voice
                    and isinstance(interaction.user.voice.channel, discord.VoiceChannel)
                ):
                    target = interaction.user.voice.channel
                else:
                    await interaction.response.send_message(
                        "Join a voice channel first or specify one with `/join channel:<voice>`.",
                        ephemeral=True,
                    )
                    return

            await interaction.response.defer(ephemeral=True)
            ok, msg = await self.connect_to_channel(target.guild.id, target.id)
            if ok:
                gstate = self.state.get_guild(target.guild.id)
                embed = discord.Embed(
                    title="Voice Keeper Active",
                    description=f"Connected to {target.mention} and keeping it active.",
                    color=discord.Color.from_rgb(34, 197, 94),
                )
                embed.add_field(
                    name="Auto-reconnect",
                    value="Enabled" if gstate.auto_reconnect else "Disabled",
                    inline=True,
                )
                embed.add_field(
                    name="Mode",
                    value=f"{'Deafened' if gstate.self_deaf else 'Listening'} / {'Muted' if gstate.self_mute else 'Unmuted'}",
                    inline=True,
                )
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.followup.send(f"Could not join: {msg}", ephemeral=True)

        @self.tree.command(name="leave", description="Disconnect VC Keeper from this server's voice channel")
        @app_commands.default_permissions(move_members=True)
        async def leave_cmd(interaction: discord.Interaction) -> None:
            if interaction.guild is None:
                await interaction.response.send_message(
                    "This command can only be used inside a server.",
                    ephemeral=True,
                )
                return
            await interaction.response.defer(ephemeral=True)
            _, msg = await self.disconnect_from_voice(interaction.guild.id)
            await interaction.followup.send(msg, ephemeral=True)

        @self.tree.command(name="status", description="Show VC Keeper status and tracked hours for this server")
        async def status_cmd(interaction: discord.Interaction) -> None:
            if interaction.guild is None:
                await interaction.response.send_message(
                    "This command can only be used inside a server.",
                    ephemeral=True,
                )
                return

            status_data = self.get_status_payload(
                token_configured=True,
                guild_id=interaction.guild.id,
            )
            connected = status_data["connected"]

            embed = discord.Embed(
                title="VC Keeper Status",
                color=(
                    discord.Color.from_rgb(34, 197, 94)
                    if connected
                    else discord.Color.from_rgb(100, 116, 139)
                ),
            )
            if self.user:
                embed.set_thumbnail(url=str(self.user.display_avatar.url))

            if connected and status_data["active_channel"] and status_data["active_guild"]:
                ch = status_data["active_channel"]
                guild = status_data["active_guild"]
                embed.description = f"Connected to **#{ch['name']}** in **{guild['name']}**"
                embed.add_field(
                    name="Current session",
                    value=f"`{_format_duration(status_data['stats']['session_seconds'])}`",
                    inline=True,
                )
            else:
                embed.description = "Currently idle in this server."

            embed.add_field(
                name="Total tracked time",
                value=f"`{_format_hours(status_data['stats']['total_vc_seconds'])}`",
                inline=True,
            )
            embed.add_field(
                name="Reconnects",
                value=f"`{status_data['stats']['reconnect_count']}`",
                inline=True,
            )
            embed.add_field(
                name="Auto-reconnect",
                value="Enabled" if status_data["settings"]["auto_reconnect"] else "Disabled",
                inline=True,
            )
            embed.add_field(
                name="Gateway ping",
                value=f"`{status_data['latency_ms']} ms`" if status_data["latency_ms"] is not None else "`--`",
                inline=True,
            )

            await interaction.response.send_message(embed=embed, ephemeral=True)

    async def setup_hook(self) -> None:
        try:
            synced = await self.tree.sync()
            self.add_log("info", f"Synced {len(synced)} slash commands (/join, /leave, /status)")
        except Exception as exc:
            self.add_log("warn", f"Slash command sync failed: {exc}")

    def add_log(self, level: str, message: str, guild_id: Optional[int] = None) -> None:
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": level,
            "message": message,
        }
        self.global_logs.appendleft(entry)
        if guild_id is not None:
            self._guild_logs[guild_id].appendleft(entry)
        prefix = f"[guild={guild_id}] " if guild_id is not None else ""
        log_fn = getattr(logger, "warning" if level == "warn" else level, logger.info)
        log_fn(f"{prefix}{message}")

    async def _update_presence(self) -> None:
        if not self.is_ready():
            return
        active_vcs = [
            vc
            for vc in self.voice_clients
            if isinstance(vc, discord.VoiceClient) and vc.is_connected()
        ]
        try:
            if len(active_vcs) == 1:
                await self.change_presence(
                    status=discord.Status.online,
                    activity=discord.Activity(
                        type=discord.ActivityType.listening,
                        name="1 voice channel",
                    ),
                )
            elif len(active_vcs) > 1:
                await self.change_presence(
                    status=discord.Status.online,
                    activity=discord.Activity(
                        type=discord.ActivityType.listening,
                        name=f"{len(active_vcs)} voice channels",
                    ),
                )
            else:
                await self.change_presence(
                    status=discord.Status.idle,
                    activity=discord.Activity(
                        type=discord.ActivityType.watching,
                        name="for a voice channel",
                    ),
                )
        except Exception:
            pass

    def _flush_vc_time(self, guild_id: int) -> None:
        last = self._last_flushed_at.get(guild_id)
        if last is None:
            return
        now = time.monotonic()
        delta = max(0.0, now - last)
        gstate = self.state.get_guild(guild_id)
        gstate.total_vc_seconds += delta
        self._last_flushed_at[guild_id] = now
        save_state(self.state)

    def flush_all_vc_times(self) -> None:
        for guild_id in list(self._last_flushed_at.keys()):
            self._flush_vc_time(guild_id)

    def _start_session_clock(self, guild_id: int) -> None:
        now = time.monotonic()
        if guild_id not in self._session_started_at:
            self._session_started_at[guild_id] = now
        self._last_flushed_at[guild_id] = now
        self._disconnect_detected_at.pop(guild_id, None)

    def _stop_session_clock(self, guild_id: int) -> None:
        self._flush_vc_time(guild_id)
        self._session_started_at.pop(guild_id, None)
        self._last_flushed_at.pop(guild_id, None)

    def get_guild_voice_client(self, guild_id: int) -> Optional[discord.VoiceClient]:
        guild = self.get_guild(guild_id)
        if guild and isinstance(guild.voice_client, discord.VoiceClient):
            return guild.voice_client
        return None

    async def on_ready(self) -> None:
        self._last_error = None
        if not self.keep_alive_loop.is_running():
            self.keep_alive_loop.start()
        if not self.stats_flush_loop.is_running():
            self.stats_flush_loop.start()

        # on_ready also fires after routine Discord gateway re-identifies;
        # avoid touching active voice clients on subsequent resumes.
        if self._initial_ready_done:
            self.add_log("info", "Gateway session resumed")
            await self._update_presence()
            return

        self._initial_ready_done = True
        self.add_log("info", f"Logged in as {self.user}")

        rejoined = False
        for gid_str, gstate in list(self.state.guilds.items()):
            gid = int(gid_str)
            if gstate.auto_reconnect and gstate.channel_id and gid not in self._manual_disconnect:
                if self.get_guild(gid) is not None:
                    vc = self.get_guild_voice_client(gid)
                    if vc and vc.is_connected() and vc.channel.id == gstate.channel_id:
                        continue
                    await self.connect_to_channel(gid, gstate.channel_id, is_reconnect=False)
                    rejoined = True
        if not rejoined:
            await self._update_presence()

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if not self.user or member.id != self.user.id:
            return

        guild_id = member.guild.id
        gstate = self.state.get_guild(guild_id)

        if before.channel is not None and after.channel is None:
            self._stop_session_clock(guild_id)
            self._disconnect_detected_at[guild_id] = time.monotonic()
            self.add_log("warn", f"Disconnected from #{before.channel.name}", guild_id)
            await self._update_presence()

        elif before.channel is None and after.channel is not None:
            self._start_session_clock(guild_id)
            await self._update_presence()

        elif (
            before.channel is not None
            and after.channel is not None
            and before.channel.id != after.channel.id
        ):
            self.add_log(
                "info",
                f"Moved from #{before.channel.name} to #{after.channel.name}",
                guild_id,
            )
            await self._update_presence()
            if gstate.auto_reconnect and gstate.channel_id == before.channel.id:
                await asyncio.sleep(3)
                await self.connect_to_channel(guild_id, gstate.channel_id, is_reconnect=True)

    @tasks.loop(seconds=15)
    async def keep_alive_loop(self) -> None:
        if not self.is_ready():
            return

        now = time.monotonic()
        for gid_str, gstate in list(self.state.guilds.items()):
            guild_id = int(gid_str)
            if not gstate.auto_reconnect or not gstate.channel_id or guild_id in self._manual_disconnect:
                continue
            if self.get_guild(guild_id) is None:
                continue

            vc = self.get_guild_voice_client(guild_id)
            if vc and vc.is_connected() and vc.channel.id == gstate.channel_id:
                self._disconnect_detected_at.pop(guild_id, None)
                continue

            # Give discord.py's built-in voice resume a grace window before forcing rejoin
            first_seen = self._disconnect_detected_at.setdefault(guild_id, now)
            if now - first_seen < RESUME_GRACE_SECONDS:
                continue

            await self.connect_to_channel(guild_id, gstate.channel_id, is_reconnect=True)

    @tasks.loop(seconds=60)
    async def stats_flush_loop(self) -> None:
        for vc in list(self.voice_clients):
            if isinstance(vc, discord.VoiceClient) and vc.is_connected():
                self._flush_vc_time(vc.guild.id)

    async def connect_to_channel(
        self,
        guild_id: Optional[int],
        channel_id: int,
        is_reconnect: bool = False,
    ) -> tuple[bool, str]:
        if not self.is_ready():
            return False, "Bot is not connected to Discord yet."

        channel = self.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(channel_id)
            except Exception as exc:
                msg = f"Could not find channel {channel_id}: {exc}"
                if guild_id is not None:
                    self._guild_errors[guild_id] = msg
                self.add_log("error", msg, guild_id)
                return False, msg

        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            msg = "Selected channel is not a voice channel."
            if guild_id is not None:
                self._guild_errors[guild_id] = msg
            return False, msg

        if guild_id is not None and channel.guild.id != guild_id:
            return False, "Channel does not belong to the selected server."

        resolved_guild_id = channel.guild.id
        async with self._guild_locks[resolved_guild_id]:
            gstate = self.state.get_guild(resolved_guild_id)
            self._manual_disconnect.discard(resolved_guild_id)
            gstate.channel_id = channel.id
            save_state(self.state)

            vc = self.get_guild_voice_client(resolved_guild_id)
            try:
                if vc and vc.is_connected():
                    if vc.channel.id != channel.id:
                        await vc.move_to(channel)
                        self.add_log(
                            "info",
                            f"Switched to #{channel.name}",
                            resolved_guild_id,
                        )
                        await channel.guild.change_voice_state(
                            channel=channel,
                            self_deaf=gstate.self_deaf,
                            self_mute=gstate.self_mute,
                        )
                else:
                    if vc:
                        await vc.disconnect(force=True)
                    await channel.connect(
                        reconnect=True,
                        self_deaf=gstate.self_deaf,
                        self_mute=gstate.self_mute,
                    )
                    if is_reconnect:
                        gstate.reconnect_count += 1
                        save_state(self.state)
                        self.add_log(
                            "info",
                            f"Reconnected to #{channel.name}",
                            resolved_guild_id,
                        )
                    else:
                        self.add_log(
                            "info",
                            f"Connected to #{channel.name}",
                            resolved_guild_id,
                        )

                self._guild_errors[resolved_guild_id] = None
                self._start_session_clock(resolved_guild_id)
                await self._update_presence()
                return True, f"Connected to #{channel.name}"
            except Exception as exc:
                msg = f"Failed to join #{channel.name}: {exc}"
                self._guild_errors[resolved_guild_id] = msg
                self.add_log("error", msg, resolved_guild_id)
                return False, msg

    async def disconnect_from_voice(self, guild_id: int) -> tuple[bool, str]:
        async with self._guild_locks[guild_id]:
            self._manual_disconnect.add(guild_id)
            self._disconnect_detected_at.pop(guild_id, None)
            self._stop_session_clock(guild_id)

            vc = self.get_guild_voice_client(guild_id)
            if vc:
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass
                self.add_log("info", "Disconnected from voice channel by user", guild_id)
                await self._update_presence()
                return True, "Disconnected from voice channel."
            await self._update_presence()
            return True, "Already disconnected."

    async def update_settings(
        self,
        guild_id: int,
        auto_reconnect: Optional[bool] = None,
        self_deaf: Optional[bool] = None,
        self_mute: Optional[bool] = None,
    ) -> None:
        gstate = self.state.get_guild(guild_id)
        if auto_reconnect is not None:
            gstate.auto_reconnect = auto_reconnect
            if auto_reconnect:
                self._manual_disconnect.discard(guild_id)
        if self_deaf is not None:
            gstate.self_deaf = self_deaf
        if self_mute is not None:
            gstate.self_mute = self_mute
        save_state(self.state)

        vc = self.get_guild_voice_client(guild_id)
        if vc and vc.is_connected():
            await vc.guild.change_voice_state(
                channel=vc.channel,
                self_deaf=gstate.self_deaf,
                self_mute=gstate.self_mute,
            )
            self.add_log(
                "info",
                f"Updated voice state (deaf={gstate.self_deaf}, mute={gstate.self_mute})",
                guild_id,
            )

    def get_guilds_payload(
        self, allowed_guild_ids: Optional[set[str]] = None
    ) -> list[dict[str, Any]]:
        if not self.is_ready():
            return []

        result: list[dict[str, Any]] = []
        for guild in sorted(self.guilds, key=lambda g: g.name.lower()):
            if allowed_guild_ids is not None and str(guild.id) not in allowed_guild_ids:
                continue

            vc = self.get_guild_voice_client(guild.id)
            active_channel_id = vc.channel.id if (vc and vc.is_connected()) else None

            channels = []
            for ch in guild.voice_channels:
                perms = ch.permissions_for(guild.me) if guild.me else None
                can_connect = bool(perms and perms.view_channel and perms.connect)
                channels.append(
                    {
                        "id": str(ch.id),
                        "name": ch.name,
                        "category": ch.category.name if ch.category else "No category",
                        "member_count": len(ch.members),
                        "can_connect": can_connect,
                        "is_connected": ch.id == active_channel_id,
                    }
                )
            result.append(
                {
                    "id": str(guild.id),
                    "name": guild.name,
                    "icon_url": str(guild.icon.url) if guild.icon else None,
                    "is_connected": active_channel_id is not None,
                    "voice_channels": channels,
                }
            )
        return result

    def get_status_payload(
        self,
        token_configured: bool,
        guild_id: Optional[int] = None,
    ) -> dict[str, Any]:
        invite_url = None
        bot_info = None
        if self.user:
            invite_url = (
                f"https://discord.com/oauth2/authorize"
                f"?client_id={self.user.id}&permissions=1049600"
                f"&scope=bot%20applications.commands"
            )
            bot_info = {
                "id": str(self.user.id),
                "name": self.user.name,
                "avatar_url": str(self.user.display_avatar.url),
            }

        vc = self.get_guild_voice_client(guild_id) if guild_id is not None else None
        connected = bool(vc and vc.is_connected())
        gstate = self.state.get_guild(guild_id) if guild_id is not None else None

        session_seconds = 0.0
        unflushed = 0.0
        if connected and guild_id is not None and guild_id in self._session_started_at:
            now = time.monotonic()
            session_seconds = max(0.0, now - self._session_started_at[guild_id])
            last_flush = self._last_flushed_at.get(guild_id)
            if last_flush is not None:
                unflushed = max(0.0, now - last_flush)

        logs = list(self._guild_logs[guild_id]) if guild_id is not None else []
        last_error = (
            self._guild_errors.get(guild_id)
            if guild_id is not None
            else self._last_error
        )

        return {
            "token_configured": token_configured,
            "bot_ready": self.is_ready(),
            "bot": bot_info,
            "invite_url": invite_url,
            "latency_ms": round(self.latency * 1000) if self.is_ready() else None,
            "guild_id": str(guild_id) if guild_id is not None else None,
            "connected": connected,
            "active_guild": (
                {
                    "id": str(vc.guild.id),
                    "name": vc.guild.name,
                    "icon_url": str(vc.guild.icon.url) if vc.guild.icon else None,
                }
                if (connected and vc)
                else None
            ),
            "active_channel": (
                {
                    "id": str(vc.channel.id),
                    "name": vc.channel.name,
                    "member_count": len(vc.channel.members),
                }
                if (connected and vc)
                else None
            ),
            "saved_target": {
                "guild_id": str(guild_id) if guild_id is not None else None,
                "channel_id": str(gstate.channel_id) if (gstate and gstate.channel_id) else None,
            },
            "settings": {
                "auto_reconnect": gstate.auto_reconnect if gstate else True,
                "self_deaf": gstate.self_deaf if gstate else True,
                "self_mute": gstate.self_mute if gstate else True,
            },
            "stats": {
                "session_seconds": int(session_seconds),
                "total_vc_seconds": int((gstate.total_vc_seconds if gstate else 0.0) + unflushed),
                "reconnect_count": gstate.reconnect_count if gstate else 0,
            },
            "last_error": last_error,
            "logs": logs,
        }
