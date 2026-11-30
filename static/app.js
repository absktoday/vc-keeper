const els = {
  botIdentity: document.getElementById("bot-identity"),
  inviteLink: document.getElementById("invite-link"),
  alertBanner: document.getElementById("alert-banner"),
  sessionHeading: document.getElementById("session-heading"),
  sessionSubtitle: document.getElementById("session-subtitle"),
  primaryActionBtn: document.getElementById("primary-action-btn"),
  metricSession: document.getElementById("metric-session"),
  metricTotal: document.getElementById("metric-total"),
  metricReconnects: document.getElementById("metric-reconnects"),
  metricPing: document.getElementById("metric-ping"),
  guildSelect: document.getElementById("guild-select"),
  channelList: document.getElementById("channel-list"),
  refreshBtn: document.getElementById("refresh-btn"),
  toggleReconnect: document.getElementById("toggle-reconnect"),
  toggleDeaf: document.getElementById("toggle-deaf"),
  toggleMute: document.getElementById("toggle-mute"),
  logList: document.getElementById("log-list"),
};

let latestStatus = null;
let guildsCache = [];
let selectedGuildId = null;
let liveSessionSeconds = 0;
let liveTotalSeconds = 0;
let isBusy = false;

function formatHMS(totalSeconds) {
  const sec = Math.max(0, Math.floor(totalSeconds));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

function formatTotalHours(totalSeconds) {
  const sec = Math.max(0, Math.floor(totalSeconds));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  return `${h}h ${String(m).padStart(2, "0")}m`;
}

function formatLogTime(isoString) {
  try {
    return new Date(isoString).toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  } catch {
    return isoString;
  }
}

async function apiFetch(url, options = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.detail || `Request failed (${res.status})`);
  }
  return data;
}

function showAlert(message) {
  if (!message) {
    els.alertBanner.hidden = true;
    els.alertBanner.textContent = "";
    return;
  }
  els.alertBanner.textContent = message;
  els.alertBanner.hidden = false;
}

function renderStatus(status) {
  latestStatus = status;
  liveSessionSeconds = status.stats.session_seconds;
  liveTotalSeconds = status.stats.total_vc_seconds;

  if (!status.token_configured) {
    els.botIdentity.textContent = "Token missing";
    showAlert("DISCORD_TOKEN is not set. Add it to your .env file and restart the container.");
  } else if (status.last_error) {
    showAlert(status.last_error);
  } else {
    showAlert("");
  }

  if (status.bot_ready && status.bot) {
    els.botIdentity.textContent = `Signed in as ${status.bot.name}`;
  } else if (status.token_configured) {
    els.botIdentity.textContent = "Connecting to Discord...";
  }

  if (status.invite_url) {
    els.inviteLink.href = status.invite_url;
    els.inviteLink.hidden = false;
  } else {
    els.inviteLink.hidden = true;
  }

  if (status.connected && status.active_channel && status.active_guild) {
    els.sessionHeading.textContent = `#${status.active_channel.name}`;
    els.sessionHeading.classList.add("is-connected");
    els.sessionSubtitle.textContent = `Connected in ${status.active_guild.name} (${status.active_channel.member_count} in channel)`;
    els.primaryActionBtn.textContent = "Disconnect";
    els.primaryActionBtn.className = "btn btn-danger";
    els.primaryActionBtn.disabled = isBusy;
  } else {
    els.sessionHeading.textContent = status.bot_ready ? "Idle" : "Offline";
    els.sessionHeading.classList.remove("is-connected");
    if (status.saved_target.channel_id) {
      els.sessionSubtitle.textContent = "Not currently in voice. Reconnect to your last channel or pick a new one.";
      els.primaryActionBtn.textContent = "Reconnect";
      els.primaryActionBtn.className = "btn btn-primary";
      els.primaryActionBtn.disabled = !status.bot_ready || isBusy;
    } else {
      els.sessionSubtitle.textContent = "Select a voice channel below to keep it active.";
      els.primaryActionBtn.textContent = "Connect";
      els.primaryActionBtn.className = "btn btn-primary";
      els.primaryActionBtn.disabled = true;
    }
  }

  els.metricSession.textContent = formatHMS(liveSessionSeconds);
  els.metricTotal.textContent = formatTotalHours(liveTotalSeconds);
  els.metricReconnects.textContent = String(status.stats.reconnect_count);
  els.metricPing.textContent = status.latency_ms !== null ? `${status.latency_ms} ms` : "--";

  els.toggleReconnect.checked = status.settings.auto_reconnect;
  els.toggleDeaf.checked = status.settings.self_deaf;
  els.toggleMute.checked = status.settings.self_mute;

  renderLogs(status.logs);
}

function renderLogs(logs) {
  els.logList.replaceChildren();
  if (!logs || logs.length === 0) {
    const li = document.createElement("li");
    li.className = "empty-state";
    li.textContent = "No events yet.";
    els.logList.appendChild(li);
    return;
  }

  for (const entry of logs) {
    const li = document.createElement("li");
    li.className = "log-item";

    const timeEl = document.createElement("span");
    timeEl.className = "log-time mono";
    timeEl.textContent = formatLogTime(entry.timestamp);

    const msgEl = document.createElement("span");
    if (entry.level === "error") msgEl.className = "log-msg-error";
    if (entry.level === "warn") msgEl.className = "log-msg-warn";
    msgEl.textContent = entry.message;

    li.append(timeEl, msgEl);
    els.logList.appendChild(li);
  }
}

function renderGuilds(guilds) {
  guildsCache = guilds;
  els.guildSelect.replaceChildren();

  if (!guilds.length) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = latestStatus && latestStatus.bot_ready
      ? "No servers found — invite the bot first"
      : "Waiting for bot connection...";
    els.guildSelect.appendChild(opt);
    els.guildSelect.disabled = true;
    renderChannels(null);
    return;
  }

  els.guildSelect.disabled = false;

  const activeGuildId = latestStatus?.active_guild?.id || latestStatus?.saved_target?.guild_id;
  if (!selectedGuildId || !guilds.some((g) => g.id === selectedGuildId)) {
    selectedGuildId = guilds.some((g) => g.id === activeGuildId)
      ? activeGuildId
      : guilds[0].id;
  }

  for (const guild of guilds) {
    const opt = document.createElement("option");
    opt.value = guild.id;
    opt.textContent = guild.name;
    opt.selected = guild.id === selectedGuildId;
    els.guildSelect.appendChild(opt);
  }

  const currentGuild = guilds.find((g) => g.id === selectedGuildId) || guilds[0];
  renderChannels(currentGuild);
}

function renderChannels(guild) {
  els.channelList.replaceChildren();

  if (!guild) {
    const p = document.createElement("p");
    p.className = "empty-state";
    p.textContent = latestStatus && latestStatus.bot_ready
      ? "Use the Invite bot button above to add this bot to your Discord server."
      : "Waiting for bot connection...";
    els.channelList.appendChild(p);
    return;
  }

  if (!guild.voice_channels.length) {
    const p = document.createElement("p");
    p.className = "empty-state";
    p.textContent = "No voice channels visible in this server.";
    els.channelList.appendChild(p);
    return;
  }

  for (const ch of guild.voice_channels) {
    const row = document.createElement("div");
    row.className = "channel-row";

    const info = document.createElement("div");
    info.className = "channel-info";

    const nameEl = document.createElement("div");
    nameEl.className = "channel-name";
    nameEl.textContent = `# ${ch.name}`;

    const metaEl = document.createElement("div");
    metaEl.className = "channel-meta";
    const people = ch.member_count === 1 ? "1 member" : `${ch.member_count} members`;
    metaEl.textContent = `${ch.category} — ${people}`;

    info.append(nameEl, metaEl);
    row.appendChild(info);

    if (ch.is_connected) {
      const badge = document.createElement("span");
      badge.className = "status-tag";
      badge.textContent = "Connected";
      row.appendChild(badge);
    } else {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn btn-secondary";
      btn.textContent = ch.can_connect ? "Connect" : "No permission";
      btn.disabled = !ch.can_connect || isBusy;
      btn.addEventListener("click", () => handleConnect(guild.id, ch.id));
      row.appendChild(btn);
    }

    els.channelList.appendChild(row);
  }
}

async function refreshAll() {
  try {
    const [status, guildsRes] = await Promise.all([
      apiFetch("/api/status"),
      apiFetch("/api/guilds"),
    ]);
    renderStatus(status);
    renderGuilds(guildsRes.guilds);
  } catch (err) {
    showAlert(err.message);
  }
}

async function handleConnect(guildId, channelId) {
  isBusy = true;
  try {
    showAlert("");
    await apiFetch("/api/connect", {
      method: "POST",
      body: JSON.stringify({ guild_id: guildId, channel_id: channelId }),
    });
    await refreshAll();
  } catch (err) {
    showAlert(err.message);
  } finally {
    isBusy = false;
    if (latestStatus) renderStatus(latestStatus);
  }
}

async function handleDisconnect() {
  isBusy = true;
  try {
    showAlert("");
    await apiFetch("/api/disconnect", { method: "POST" });
    await refreshAll();
  } catch (err) {
    showAlert(err.message);
  } finally {
    isBusy = false;
    if (latestStatus) renderStatus(latestStatus);
  }
}

async function handleSettingsChange() {
  try {
    await apiFetch("/api/settings", {
      method: "PATCH",
      body: JSON.stringify({
        auto_reconnect: els.toggleReconnect.checked,
        self_deaf: els.toggleDeaf.checked,
        self_mute: els.toggleMute.checked,
      }),
    });
    await refreshAll();
  } catch (err) {
    showAlert(err.message);
  }
}

els.primaryActionBtn.addEventListener("click", () => {
  if (!latestStatus) return;
  if (latestStatus.connected) {
    handleDisconnect();
  } else if (latestStatus.saved_target.channel_id) {
    handleConnect(
      latestStatus.saved_target.guild_id,
      latestStatus.saved_target.channel_id
    );
  }
});

els.guildSelect.addEventListener("change", (e) => {
  selectedGuildId = e.target.value;
  const guild = guildsCache.find((g) => g.id === selectedGuildId);
  renderChannels(guild || null);
});

els.refreshBtn.addEventListener("click", refreshAll);
els.toggleReconnect.addEventListener("change", handleSettingsChange);
els.toggleDeaf.addEventListener("change", handleSettingsChange);
els.toggleMute.addEventListener("change", handleSettingsChange);

// Tick live timers smoothly between polls
setInterval(() => {
  if (latestStatus && latestStatus.connected) {
    liveSessionSeconds += 1;
    liveTotalSeconds += 1;
    els.metricSession.textContent = formatHMS(liveSessionSeconds);
    els.metricTotal.textContent = formatTotalHours(liveTotalSeconds);
  }
}, 1000);

// Poll backend every 4 seconds
setInterval(refreshAll, 4000);

refreshAll();
