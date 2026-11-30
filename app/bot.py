from __future__ import annotations

import asyncio
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import tasks

from .storage import BotState, load_state, save_state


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
    """Discord client that stays persistently connected to a chosen voice channel."""

    def __init__(self) -> None:
        intents = discord.Intents.default()
        super().__init__(intents=intents)

        self.tree = app_commands.CommandTree(self)
        self.state: BotState = load_state()
        self.logs: deque[dict[str, str]] = deque(maxlen=50)
        self._connect_lock = asyncio.Lock()
        self._session_started_at: Optional[float] = None
        self._last_flushed_at: Optional[float] = None
        self._last_error: Optional[str] = None
        self._manual_disconnect: bool = False

        self._register_commands()

    def _register_commands(self) -> None:
        @self.tree.command(name="join", description="Keep a voice channel active persistently")
        @app_commands.describe(channel="Voice channel to join (defaults to your current voice channel)")
        async def join_cmd(
            interaction: discord.Interaction,
            channel: Optional[discord.VoiceChannel] = None,
        ) -> None:
            target = channel
            if target is None:
                if isinstance(interaction.user, discord.Member) and interaction.user.voice and isinstance(
                    interaction.user.voice.channel, discord.VoiceChannel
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
                embed = discord.Embed(
                    title="Voice Keeper Active",
                    description=f"Connected to {target.mention} and keeping it active.",
                    color=discord.Color.from_rgb(34, 197, 94),
                )
                embed.add_field(
                    name="Auto-reconnect",
                    value="Enabled" if self.state.auto_reconnect else "Disabled",
                    inline=True,
                )
                embed.add_field(
                    name="Mode",
                    value=f"{'Deafened' if self.state.self_deaf else 'Listening'} / {'Muted' if self.state.self_mute else 'Unmuted'}",
                    inline=True,
                )
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.followup.send(f"Could not join: {msg}", ephemeral=True)

        @self.tree.command(name="leave", description="Disconnect VC Keeper from the voice channel")
        async def leave_cmd(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True)
            _, msg = await self.disconnect_from_voice()
            await interaction.followup.send(msg, ephemeral=True)

        @self.tree.command(name="status", description="Show VC Keeper connection status and tracked hours")
        async def status_cmd(interaction: discord.Interaction) -> None:
            status = self.get_status_payload(token_configured=True)
            connected = status["connected"]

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

            if connected and status["active_channel"] and status["active_guild"]:
                ch = status["active_channel"]
                guild = status["active_guild"]
                embed.description = f"Connected to **#{ch['name']}** in **{guild['name']}**"
                embed.add_field(
                    name="Current session",
                    value=f"`{_format_duration(status['stats']['session_seconds'])}`",
                    inline=True,
                )
            else:
                embed.description = "Currently idle (not connected to a voice channel)."

            embed.add_field(
                name="Total tracked time",
                value=f"`{_format_hours(status['stats']['total_vc_seconds'])}`",
                inline=True,
            )
            embed.add_field(
                name="Reconnects",
                value=f"`{status['stats']['reconnect_count']}`",
                inline=True,
            )
            embed.add_field(
                name="Auto-reconnect",
                value="Enabled" if self.state.auto_reconnect else "Disabled",
                inline=True,
            )
            embed.add_field(
                name="Gateway ping",
                value=f"`{status['latency_ms']} ms`" if status["latency_ms"] is not None else "`--`",
                inline=True,
            )

            await interaction.response.send_message(embed=embed, ephemeral=True)

    async def setup_hook(self) -> None:
        try:
            synced = await self.tree.sync()
            self.add_log("info", f"Synced {len(synced)} slash commands (/join, /leave, /status)")
        except Exception as exc:
            self.add_log("warn", f"Slash command sync failed: {exc}")

    def add_log(self, level: str, message: str) -> None:
        self.logs.appendleft(
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "level": level,
                "message": message,
            }
        )

    async def _update_presence(self) -> None:
        if not self.is_ready():
            return
        vc = self.get_active_voice_client()
        try:
            if vc and vc.is_connected():
                await self.change_presence(
                    status=discord.Status.online,
                    activity=discord.Activity(
                        type=discord.ActivityType.listening,
                        name=f"#{vc.channel.name}",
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

    def _flush_vc_time(self) -> None:
        """Persist elapsed connected seconds into total_vc_seconds."""
        if self._last_flushed_at is None:
            return
        now = time.monotonic()
        delta = max(0.0, now - self._last_flushed_at)
        self.state.total_vc_seconds += delta
        self._last_flushed_at = now
        save_state(self.state)

    def _start_session_clock(self) -> None:
        now = time.monotonic()
        if self._session_started_at is None:
            self._session_started_at = now
        self._last_flushed_at = now

    def _stop_session_clock(self) -> None:
        self._flush_vc_time()
        self._session_started_at = None
        self._last_flushed_at = None

    def get_active_voice_client(self) -> Optional[discord.VoiceClient]:
        if not self.voice_clients:
            return None
        for vc in self.voice_clients:
            if isinstance(vc, discord.VoiceClient) and vc.is_connected():
                return vc
        return None

    async def on_ready(self) -> None:
        self._last_error = None
        self.add_log("info", f"Logged in as {self.user}")
        if not self.keep_alive_loop.is_running():
            self.keep_alive_loop.start()
        if not self.stats_flush_loop.is_running():
            self.stats_flush_loop.start()

        if self.state.auto_reconnect and self.state.channel_id and not self._manual_disconnect:
            await self.ensure_connected(is_reconnect=False)
        else:
            await self._update_presence()

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if not self.user or member.id != self.user.id:
            return

        if before.channel is not None and after.channel is None:
            self._stop_session_clock()
            self.add_log("warn", f"Disconnected from #{before.channel.name}")
            await self._update_presence()
            if self.state.auto_reconnect and self.state.channel_id and not self._manual_disconnect:
                await asyncio.sleep(3)
                await self.ensure_connected(is_reconnect=True)

        elif (
            before.channel is not None
            and after.channel is not None
            and before.channel.id != after.channel.id
        ):
            self.add_log(
                "info",
                f"Moved from #{before.channel.name} to #{after.channel.name}",
            )
            await self._update_presence()
            if self.state.auto_reconnect and self.state.channel_id == before.channel.id:
                await asyncio.sleep(2)
                await self.ensure_connected(is_reconnect=True)

    @tasks.loop(seconds=30)
    async def keep_alive_loop(self) -> None:
        if not self.is_ready():
            return
        if not self.state.auto_reconnect or not self.state.channel_id or self._manual_disconnect:
            return
        vc = self.get_active_voice_client()
        if vc is None or not vc.is_connected() or vc.channel.id != self.state.channel_id:
            await self.ensure_connected(is_reconnect=True)

    @tasks.loop(seconds=60)
    async def stats_flush_loop(self) -> None:
        if self.get_active_voice_client() is not None:
            self._flush_vc_time()

    async def ensure_connected(self, is_reconnect: bool = False) -> tuple[bool, str]:
        if not self.state.channel_id:
            return False, "No voice channel configured."
        return await self.connect_to_channel(
            self.state.guild_id,
            self.state.channel_id,
            is_reconnect=is_reconnect,
        )

    async def connect_to_channel(
        self,
        guild_id: Optional[int],
        channel_id: int,
        is_reconnect: bool = False,
    ) -> tuple[bool, str]:
        if not self.is_ready():
            return False, "Bot is not connected to Discord yet."

        async with self._connect_lock:
            channel = self.get_channel(channel_id)
            if channel is None:
                try:
                    channel = await self.fetch_channel(channel_id)
                except Exception as exc:
                    msg = f"Could not find channel {channel_id}: {exc}"
                    self._last_error = msg
                    self.add_log("error", msg)
                    return False, msg

            if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                msg = "Selected channel is not a voice channel."
                self._last_error = msg
                return False, msg

            self._manual_disconnect = False
            self.state.guild_id = channel.guild.id
            self.state.channel_id = channel.id
            save_state(self.state)

            for existing_vc in list(self.voice_clients):
                if existing_vc.guild.id != channel.guild.id:
                    await existing_vc.disconnect(force=True)

            vc = channel.guild.voice_client
            try:
                if vc and vc.is_connected():
                    if vc.channel.id != channel.id:
                        await vc.move_to(channel)
                        self.add_log("info", f"Switched to #{channel.name} in {channel.guild.name}")
                    await channel.guild.change_voice_state(
                        channel=channel,
                        self_deaf=self.state.self_deaf,
                        self_mute=self.state.self_mute,
                    )
                else:
                    if vc:
                        await vc.disconnect(force=True)
                    await channel.connect(
                        reconnect=True,
                        self_deaf=self.state.self_deaf,
                        self_mute=self.state.self_mute,
                    )
                    if is_reconnect:
                        self.state.reconnect_count += 1
                        save_state(self.state)
                        self.add_log(
                            "info",
                            f"Reconnected to #{channel.name} in {channel.guild.name}",
                        )
                    else:
                        self.add_log(
                            "info",
                            f"Connected to #{channel.name} in {channel.guild.name}",
                        )

                self._last_error = None
                self._start_session_clock()
                await self._update_presence()
                return True, f"Connected to #{channel.name}"
            except Exception as exc:
                msg = f"Failed to join #{channel.name}: {exc}"
                self._last_error = msg
                self.add_log("error", msg)
                return False, msg

    async def disconnect_from_voice(self) -> tuple[bool, str]:
        async with self._connect_lock:
            self._manual_disconnect = True
            self._stop_session_clock()
            disconnected_any = False
            for vc in list(self.voice_clients):
                try:
                    await vc.disconnect(force=True)
                    disconnected_any = True
                except Exception:
                    pass
            await self._update_presence()
            if disconnected_any:
                self.add_log("info", "Disconnected from voice channel by user")
                return True, "Disconnected from voice channel."
            return True, "Already disconnected."

    async def update_settings(
        self,
        auto_reconnect: Optional[bool] = None,
        self_deaf: Optional[bool] = None,
        self_mute: Optional[bool] = None,
    ) -> None:
        if auto_reconnect is not None:
            self.state.auto_reconnect = auto_reconnect
            if auto_reconnect:
                self._manual_disconnect = False
        if self_deaf is not None:
            self.state.self_deaf = self_deaf
        if self_mute is not None:
            self.state.self_mute = self_mute
        save_state(self.state)

        vc = self.get_active_voice_client()
        if vc and vc.is_connected():
            await vc.guild.change_voice_state(
                channel=vc.channel,
                self_deaf=self.state.self_deaf,
                self_mute=self.state.self_mute,
            )
            self.add_log(
                "info",
                f"Updated voice state (deaf={self.state.self_deaf}, mute={self.state.self_mute})",
            )

    def get_guilds_payload(self) -> list[dict[str, Any]]:
        if not self.is_ready():
            return []
        active_vc = self.get_active_voice_client()
        active_channel_id = active_vc.channel.id if active_vc else None

        result: list[dict[str, Any]] = []
        for guild in sorted(self.guilds, key=lambda g: g.name.lower()):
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
                    "voice_channels": channels,
                }
            )
        return result

    def get_status_payload(self, token_configured: bool) -> dict[str, Any]:
        active_vc = self.get_active_voice_client()
        connected = active_vc is not None

        session_seconds = 0.0
        unflushed = 0.0
        if connected and self._session_started_at is not None:
            now = time.monotonic()
            session_seconds = max(0.0, now - self._session_started_at)
            if self._last_flushed_at is not None:
                unflushed = max(0.0, now - self._last_flushed_at)

        invite_url = None
        bot_info = None
        if self.user:
            # Permissions: View Channel (1024) + Connect (1048576) = 1049600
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

        return {
            "token_configured": token_configured,
            "bot_ready": self.is_ready(),
            "bot": bot_info,
            "invite_url": invite_url,
            "latency_ms": round(self.latency * 1000) if self.is_ready() else None,
            "connected": connected,
            "active_guild": (
                {
                    "id": str(active_vc.guild.id),
                    "name": active_vc.guild.name,
                    "icon_url": str(active_vc.guild.icon.url) if active_vc.guild.icon else None,
                }
                if active_vc
                else None
            ),
            "active_channel": (
                {
                    "id": str(active_vc.channel.id),
                    "name": active_vc.channel.name,
                    "member_count": len(active_vc.channel.members),
                }
                if active_vc
                else None
            ),
            "saved_target": {
                "guild_id": str(self.state.guild_id) if self.state.guild_id else None,
                "channel_id": str(self.state.channel_id) if self.state.channel_id else None,
            },
            "settings": {
                "auto_reconnect": self.state.auto_reconnect,
                "self_deaf": self.state.self_deaf,
                "self_mute": self.state.self_mute,
            },
            "stats": {
                "session_seconds": int(session_seconds),
                "total_vc_seconds": int(self.state.total_vc_seconds + unflushed),
                "reconnect_count": self.state.reconnect_count,
            },
            "last_error": self._last_error,
            "logs": list(self.logs),
        }
