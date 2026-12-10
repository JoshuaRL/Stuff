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

Keep the `worker/` directory when deploying: Dockerfile COPY instructions and
Compose bind mounts both use it. Top-level `refresh.py` and `start-assisted.sh`
are compatibility entry points, not standalone worker distributions. Review
upstream automation/terms and keep noVNC/admin endpoints private.

## Safety/cleanup behavior (proxy)

- Rejects oversized/bad upstream playlists/XMLTV (size/channel caps) to protect Jellyfin.
- Filters placeholder channels (`NOT BEGUN`/`NO EVENT`/`OFFLINE`/`PLACEHOLDER`).
- Strips dead `tvg-logo`/`logo` URLs.
- De-duplicates channels and fills empty `tvg-id`s with stable name-based IDs (prevents Jellyfin dup/empty-ID issues).
- Attempts XMLTV channel-id remap by display-name match when upstream IDs/names differ (safe no-op when names don’t match).
- Remaps to the **actual `tvg-id` served by the playlist**, not a different generated ID; ambiguous names are left unchanged.
- Normalizes explicit country prefixes/separators and stream-quality suffixes. A
  uniquely identified guide can supply each SD/HD quality variant without changing
  tuner IDs. Regions, `+1` feeds and ambiguous guide identities are not guessed.
- Once matching channels exist, emits only matched/explicitly aligned channels and
  programmes, with bounded output; unrelated upstream guide entries are omitted.
- Rejects malformed XMLTV, non-TV XML and guides with no channels/programmes without replacing the last good cache. A retained cache cannot invent future programmes after its horizon expires.

## Jellyfin setup

1. Run `freeiptv_proxy.py` (systemd recommended).
2. Add M3U tuner: `http://<host>:8182/playlist.m3u`
3. Add XMLTV guide: `http://<host>:8182/xmltv.xml`

### Prevent a guide that empties between daily imports

The proxy refreshing credentials or its XMLTV cache does **not** make Jellyfin
import that guide. In Jellyfin **Dashboard → Scheduled Tasks → Refresh Guide**
(sometimes labeled **Refresh Guide Data**), change the interval trigger to
**every 4 hours**. Keep the task enabled and inspect its last result.

An upstream guide can contain less than a full day of future programmes. A
24-hour Jellyfin refresh can therefore leave gaps even when channels still play.
Four hours is a practical default, not a guarantee of provider coverage: inspect
programme times and per-channel coverage, not only HTTP 200 or task completion.

After a repair, verify both the M3U and XMLTV sources, then run the native guide
task once and confirm current/future programmes in Jellyfin. Do not restart
Jellyfin or interrupt recordings to refresh a guide. A failed FreeIPTV account,
an empty XMLTV feed or mismatched channel IDs must be fixed at the source first;
running the task more often cannot repair those conditions.

## Automation notes

- **Auto path:** Patchright persistent context in Xvfb, finds Turnstile, clicks create button, captures Xtream-style creds/M3U/XMLTV.
- **Human fallback:** noVNC browser session; user completes Turnstile/countdown; watcher auto-captures creds.
- **False-positive guard:** extractor rejects placeholder values like `username=value`.
- HTML-escaped URL separators (`&amp;`) are decoded before credential extraction;
  otherwise an upstream request can contain `amp;password` and fail authentication.
- A bounded playlist canary must pass before new credentials replace saved ones.
  Failed candidates retain previous credentials and do not log request URLs.

## Regression tests

```sh
python3 -m unittest discover -s freeiptv-jellyfin/tests -v
```

Run from the repository root. Fixtures are synthetic; tests need no credentials,
browser, Docker, network or running Jellyfin. They cover HTML URL decoding,
placeholder rejection, transactional account promotion, channel-ID matching,
XML escaping, empty/malformed guides and last-good-cache preservation. They are
not proof of tomorrow's upstream availability or a completed unattended login.

## Attribution / sources

- **FreeIPTV / OTTC** - upstream free account source used by the worker: https://freeiptv2023-d.ottc.xyz/
- **Patchright** - Playwright-compatible patched browser automation used for the auto path: https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python
- **Playwright** - browser automation base/fallback: https://playwright.dev/
- **noVNC / websockify / Xvfb** - human-assisted browser fallback stack.

## Security / ops

- Do not commit `state/state.json` (contains credentials).
- Put the admin/proxy behind auth/VPN/reverse-proxy access control.
- Upstream credentials expire daily; monitor `/status` and refresh timer.
