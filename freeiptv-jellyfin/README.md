# FreeIPTV → Jellyfin helper

A small self-hosted helper that keeps a stable M3U/XMLTV endpoint for Jellyfin while refreshing FreeIPTV credentials behind the scenes.

## Why

- FreeIPTV accounts expire every 24 hours.
- Jellyfin should point at a stable local M3U/XMLTV URL, not an expiring upstream URL.
- Cloudflare Turnstile can make unattended refresh brittle, so the helper supports an auto refresh path plus a human-assisted fallback.

## Components

- `freeiptv_proxy.py` - stable local HTTP proxy/admin UI
  - `GET /playlist.m3u` - stable M3U for Jellyfin
  - `GET /xmltv.xml` - stable XMLTV/EPG proxy
  - `GET /status` - JSON status (password redacted)
  - `POST /admin/refresh` - trigger auto refresh
  - `POST /admin/refresh-human` - trigger human-assisted refresh
- `worker/refresh.py` - Patchright/Playwright worker that creates/refreshes account and captures creds
- `worker/start-assisted.sh` - launches Xvfb + noVNC + Chromium for human-assisted Turnstile completion
- `docker-compose.yml` - worker-auto and worker-human profiles
- `Dockerfile.worker` - Playwright/Patchright + Xvfb/noVNC image

## Safety/cleanup behavior (proxy)

- Rejects oversized/bad upstream playlists/XMLTV (size/channel caps) to protect Jellyfin.
- Filters placeholder channels (`NOT BEGUN`/`NO EVENT`/`OFFLINE`/`PLACEHOLDER`).
- Strips dead `tvg-logo`/`logo` URLs.
- De-duplicates channels and fills empty `tvg-id`s with stable name-based IDs (prevents Jellyfin dup/empty-ID issues).
- Attempts XMLTV channel-id remap by display-name match when upstream IDs/names differ (safe no-op when names don’t match).

## Jellyfin setup

1. Run `freeiptv_proxy.py` (systemd recommended).
2. Add M3U tuner: `http://<host>:8182/playlist.m3u`
3. Add XMLTV guide: `http://<host>:8182/xmltv.xml`

## Automation notes

- **Auto path:** Patchright persistent context in Xvfb, finds Turnstile, clicks create button, captures Xtream-style creds/M3U/XMLTV.
- **Human fallback:** noVNC browser session; user completes Turnstile/countdown; watcher auto-captures creds.
- **False-positive guard:** extractor rejects placeholder values like `username=value`.

## Attribution / sources

- **FreeIPTV / OTTC** - upstream free account source used by the worker: https://freeiptv2023-d.ottc.xyz/
- **Patchright** - Playwright-compatible patched browser automation used for the auto path: https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python
- **Playwright** - browser automation base/fallback: https://playwright.dev/
- **noVNC / websockify / Xvfb** - human-assisted browser fallback stack.

## Security / ops

- Do not commit `state/state.json` (contains credentials).
- Put the admin/proxy behind auth/VPN/reverse-proxy access control.
- Upstream credentials expire daily; monitor `/status` and refresh timer.
