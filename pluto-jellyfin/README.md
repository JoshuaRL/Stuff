# Pluto TV → Jellyfin helper

Small local proxy that makes Pluto TV stable in Jellyfin by serving a playlist with local, non-expiring channel URLs and redirecting each channel to a fresh Pluto session token on play.

## Why

- Pluto stream URLs include a session/JWT that expires (~24h).
- Jellyfin reads M3U tuner URLs and keeps them; expired tokens break playback.
- This helper serves stable local `/ch/<id>.m3u8` URLs and does a 302 to Pluto with a current token at play time.

## Endpoints

- `GET /playlist.m3u` - M3U for Jellyfin M3U Tuner
- `GET /xmltv.xml` - XMLTV guide (proxied from i.mjh.nz)
- `GET /ch/<id>.m3u8` - proxied HLS (fresh Pluto token; rewrites playlists/segments; returns a media playlist variant for DVR/ffmpeg compatibility)

## Jellyfin setup

1. Run `pluto_proxy.py` (systemd, Docker, or screen).
2. Jellyfin → Dashboard → Live TV → Tuners → add **M3U Tuner**: `http://<host>:8181/playlist.m3u`
3. Add **XMLTV** guide data: `http://<host>:8181/xmltv.xml` (or `https://i.mjh.nz/PlutoTV/us.xml`)

### Guide refresh is separate from stream-token renewal

In Jellyfin **Dashboard → Scheduled Tasks → Refresh Guide** (or **Refresh Guide
Data**), use an interval of **4 hours**, rather than relying on a daily import.
Pluto's XMLTV feed can provide less than 24 hours of future listings; a daily
import can run out before the next refresh. Inspect the actual programme horizon
and the native task's last result; no interval guarantees upstream availability.

The helper's 30-minute stream-token renewal does not import XMLTV into Jellyfin.
Do not create a new login or restart Jellyfin to refresh the guide. Verify the
source contains current/future programmes, run the native guide task once after
a repair, and check Jellyfin's guide. When sharing guide providers with another
tuner, inspect each source separately: one failed source can coexist with a
completed task and working Pluto listings.

## Attribution / sources

- **Pluto TV** - channel/service source: https://pluto.tv/
- **Matt Huisman / i.mjh.nz** - Pluto TV XMLTV/EPG feed used for guide data and channel IDs: https://i.mjh.nz/PlutoTV/
- Channel/session bootstrap comes from Pluto's public boot/stitcher endpoints as used by the helper.

## Notes

- Default region is `us`; change `REGION` and `GUIDE_URL` for other regions supported by i.mjh.nz.
- Session/token is refreshed periodically (30 min) to avoid stale-token 401s during playback/recording.
- This is a personal/self-hosted helper; review Pluto/i.mjh.nz terms before redistribution or commercial use.
