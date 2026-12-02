# VC Keeper

A lightweight, self-hosted Discord bot and web dashboard for keeping voice channels persistently active on a Raspberry Pi or any Docker host.

![VC Keeper Dashboard](static/dashboard-preview.png)

## Features
- **Multi-Server Voice Persistence**: Holds one voice channel per server simultaneously with independent timers, settings, and activity logs, plus a 15-second seamless voice-resume grace window before forcing a full rejoin.
- **Discord OAuth2 Authentication**: Users sign in with Discord and only see and control servers where they are the owner or have **Administrator**, **Manage Server**, or **Move Members** permissions.
- **Discord Slash Commands & Live Presence**:
  - `/join [channel]` — Join your current or chosen voice channel (requires **Move Members**).
  - `/leave` — Disconnect cleanly from this server's voice channel (requires **Move Members**).
  - `/status` — Ephemeral Discord embed showing the active channel, session timer, total tracked hours, and gateway ping.
- **Minimal Permissions & Low Overhead**: Requests only `View Channels` and `Connect`. Joins self-deafened and self-muted by default.

## Self-Host with Docker

### 1. Create a Discord Application
1. Go to the [Discord Developer Portal](https://discord.com/developers/applications) and create an application.
2. *(Optional)* Upload `static/bot-avatar.jpg` as the **App Icon** and **Bot Avatar**.
3. Under **Bot**, copy your bot token (`DISCORD_TOKEN`).
4. Under **OAuth2**:
   - Copy **Client ID** (`DISCORD_CLIENT_ID`) and **Client Secret** (`DISCORD_CLIENT_SECRET`).
   - Add your callback URL under **Redirects**: `https://your-domain.com/auth/callback`.

### 2. Configure Environment
```bash
cp .env.example .env
```
Edit `.env` and fill in your credentials. Generate a `SESSION_SECRET` with:
```bash
openssl rand -hex 32
```

| Variable | Required | Description |
| --- | --- | --- |
| `DISCORD_TOKEN` | Yes | Discord bot token |
| `DISCORD_CLIENT_ID` | For OAuth2 | Discord application Client ID |
| `DISCORD_CLIENT_SECRET` | For OAuth2 | Discord application Client Secret |
| `DISCORD_REDIRECT_URI` | For OAuth2 | Public callback URL (`https://your-domain.com/auth/callback`) |
| `SESSION_SECRET` | For OAuth2 | Random hex secret used to sign OAuth state cookies |
| `WEB_PORT` | No | Host port mapped to container port `8080` (default: `8080`) |
| `WEB_PASSWORD` | No | Optional HTTP Basic Auth fallback when OAuth2 is not configured |

### 3. Pull and Run (Prebuilt Multi-Arch Image)
Prebuilt `linux/amd64` and `linux/arm64` (Raspberry Pi 3/4/5 64-bit) images are published automatically to GitHub Container Registry (`ghcr.io/absktoday/vc-keeper:latest`). You only need `docker-compose.yml` and `.env` on your Raspberry Pi:
```bash
docker compose pull
docker compose up -d
```
Point your reverse proxy (Nginx, Caddy, Traefik, Cloudflare Tunnel, etc.) to `http://127.0.0.1:8080`. The container runs `uvicorn` with `--proxy-headers` enabled.

## Useful Commands
- Update to the latest image: `docker compose pull && docker compose up -d`
- View logs: `docker compose logs -f`
- Restart: `docker compose restart`
- Stop: `docker compose down`

## License
Licensed under the **O'Saasy License Agreement** — see [LICENSE](LICENSE) for full terms. You are free to use, modify, and self-host VC Keeper, but you may not offer it to third parties as a competing hosted SaaS product.
