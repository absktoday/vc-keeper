# VC Keeper

A lightweight Dockerized Discord bot with a web dashboard for keeping a Discord voice channel persistently active on a Raspberry Pi.

## Features
- **Web Dashboard**: Pick any server and voice channel, connect/disconnect in one click, and view live session duration, cumulative VC time, gateway ping, and activity logs.
- **Persistent Auto-Reconnect**: Automatically rejoins your selected voice channel after network blips, Discord voice server restarts, or Raspberry Pi reboots.
- **Low Resource Usage**: Self-deafens and self-mutes by default; runs the bot and FastAPI dashboard in a single lightweight Python container.
- **Optional Password Protection**: Set `WEB_PASSWORD` in `.env` to protect the dashboard with HTTP Basic Auth.

## Deploy on Raspberry Pi (Docker)

### 1. Install Docker (if not already installed)
```bash
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER
# Log out and back in for group changes to apply
```

### 2. Copy this project to your Raspberry Pi and configure `.env`
```bash
cp .env.example .env
nano .env
```
Paste your Discord bot token into `DISCORD_TOKEN`.

### 3. Build and start the container
```bash
docker compose up -d --build
```

### 4. Open the web dashboard
Visit:
```
http://<your-raspberry-pi-ip>:8080
```
1. Click **Invite bot to server** in the top-right (if you haven't added the bot to your server yet).
2. Choose your server from the dropdown and click **Connect** next to any voice channel.
3. The selected channel and settings are saved in `./data/state.json` and automatically restored across restarts.

## Useful Commands
- View logs: `docker compose logs -f`
- Restart: `docker compose restart`
- Stop: `docker compose down`
- Rebuild after edits: `docker compose up -d --build`
