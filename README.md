# MANHUNT

A web app for organizing **real-life manhunt games**: hunters versus fugitives, a live GPS map, a shrinking play zone, and an organizer who stays in control of everything.

It runs straight in the phone's browser (iPhone or Android). No app to install.

## Features

- **Waiting lobby**: players join with a game code and mark themselves ready, while the organizer tweaks the settings.
- **Random roles** (about 40% hunters) or teams picked manually by the organizer.
- **Live map** (Leaflet + OpenStreetMap) showing the play zone and the next zone as a dashed circle.
- **Shrinking zone** during the hunt. Staying outside the zone for too long means elimination.
- **GPS reveals**: at regular intervals, the approximate position of fugitives is shown to hunters.
- **Capture with confirmation** from the fugitive, who then becomes **corrupted** (a secret traitor) and can flag nearby fugitives to the hunters.
- **Random events** (flash reveal, counter-reveal), can be switched on or off.
- **Organizer dashboard**: settings, kick / eliminate / reinstate players, event log, movement traces, end-of-game stats.
- **Observer mode**: the organizer can supervise the game without playing.
- **Automatic reconnection**, screen kept awake, game state saved to disk.
- **Theme**: auto, light or dark.

## Security model

The **server is the single source of truth**. The phone only sends intentions ("I'm here", "I capture"...) and only receives what its role is allowed to see. Exact player positions are never sent to other players, only blurred approximate positions.

## Installation

Requires Python 3.10 or higher.

```bash
git clone https://github.com/9bghyzqbz4-hash/manhunt-app.git
cd manhunt-app
pip install -r requirements.txt
```

## Running

```bash
# Set your organizer PIN (6 digits or more)
export CODE_PIN_ADMIN=123456

uvicorn main:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips="*"
```

Then open `http://localhost:8000` in your browser.

If `CODE_PIN_ADMIN` is not set, a temporary PIN is generated and printed in the logs at startup.

> Mobile browsers **require HTTPS** for GPS (except on `localhost`). To play for real, host the app behind HTTPS (Render, Railway, Fly.io, or a tunnel such as Cloudflare Tunnel).

### Environment variables

| Variable | Purpose |
|---|---|
| `CODE_PIN_ADMIN` | PIN used to open the lobby as the organizer (recommended) |
| `MANHUNT_ORIGINES` | Comma-separated list of origins allowed to open the WebSocket, e.g. `mygame.onrender.com` |
| `MANHUNT_SAVE_PATH` | Path of the game save file |
| `MANHUNT_AVANCE_SEC`, `MANHUNT_CHASSE_SEC`, `MANHUNT_REVELATION_SEC`, `MANHUNT_REDUCTION_SEC` | Shortened durations, handy for testing |

## How to play

1. The organizer logs in with the PIN and gets a **game code**.
2. Players enter a nickname and that code, allow location access, and mark themselves "ready".
3. The game starts: fugitives get a head start, then the hunt begins.
4. Hunters capture fugitives within 30 m. Fugitives win if at least one is still free when the timer runs out.

Safety first: roads, cars and private property are not part of the game.

> Note: the interface is currently in French.

## Project structure

| File | Role |
|---|---|
| `main.py` | FastAPI + WebSocket server, anti-flood, PIN protection, saving |
| `manhunt_server.py` | Game engine: all the rules and the per-role filtered view |
| `index.html` | Mobile interface (map, buttons, dashboard) |
| `requirements.txt` | Python dependencies |

## Privacy

The save file (`manhunt_save.json`) contains **positions and roles**. It is excluded from the repository by `.gitignore`: never publish it.

## License

Released under the MIT License. See the [LICENSE](LICENSE) file.
