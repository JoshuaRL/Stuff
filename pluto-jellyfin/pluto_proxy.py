#!/usr/bin/env python3
"""Local Pluto TV helper for Jellyfin.

Pluto stream links need a session token that expires after 24 hours, and
Jellyfin keeps the links it read from a playlist. So instead of putting the
token in the playlist, this serves links that never change and adds a fresh
token only when a channel is opened:

  GET /playlist.m3u   -> M3U for Jellyfin's M3U Tuner (stable local links)
  GET /ch/<id>.m3u8   -> 302 redirect to Pluto with a current session token

The token is renewed every 6 hours; the channel list is rebuilt from the
Pluto guide (XMLTV) at the same interval, so channel IDs match the guide.
"""
import json
import threading
import time
import urllib.parse
import urllib.request
import re
import uuid
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8181
REGION = "us"
GUIDE_URL = f"https://i.mjh.nz/PlutoTV/{REGION}.xml"
MAX_AGE = 30 * 60
UA = {"User-Agent": "Mozilla/5.0"}

_session_lock = threading.Lock()
_channels_lock = threading.Lock()
_session = {"time": 0.0, "stitcher": "", "query": ""}
_channels = {"time": 0.0, "list": []}

def get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
        return r.read()

def session():
    with _session_lock:
        if time.time() - _session["time"] > MAX_AGE:
            params = urllib.parse.urlencode({
                "appName": "web", "appVersion": "8.0.0", "deviceVersion": "122.0.0",
                "deviceModel": "web", "deviceMake": "chrome", "deviceType": "web",
                "clientID": str(uuid.uuid4()), "clientModelNumber": "1.0.0",
                "serverSideAds": "false",
            })
            boot = json.loads(get("https://boot.pluto.tv/v4/start?" + params))
            _session["stitcher"] = boot["servers"]["stitcher"]
            _session["query"] = (f"{boot['stitcherParams']}&jwt={boot['sessionToken']}"
                                 "&masterJWTPassthrough=true")
            _session["time"] = time.time()
        return _session["stitcher"], _session["query"]

def channels():
    with _channels_lock:
        if time.time() - _channels["time"] > MAX_AGE:
            root = ET.fromstring(get(GUIDE_URL))
            found = []
            for ch in root.findall("channel"):
                cid = ch.get("id") or ""
                name = (ch.findtext("display-name") or cid).replace(",", " ")
                icon = ch.find("icon")
                logo = icon.get("src", "") if icon is not None else ""
                found.append((cid, name, logo))
            _channels["list"] = found
            _channels["time"] = time.time()
        return _channels["list"]

import base64

def _is_allowed_upstream(url):
    try:
        u = urllib.parse.urlparse(url)
        return u.scheme in ("http","https") and (u.hostname or "").endswith("pluto.tv")
    except Exception:
        return False

def _proxy_url(host, upstream):
    tok = base64.urlsafe_b64encode(upstream.encode()).decode()
    return f"http://{host}/p?u={tok}"

def _rewrite_m3u8(body_text, base_url, host):
    out = []
    for line in body_text.splitlines():
        line = line.strip()
        if not line:
            out.append(line); continue
        if line.startswith("#"):
            # rewrite URI="..." in tags
            def repl(m):
                url = m.group(1)
                absu = urllib.parse.urljoin(base_url, url)
                if _is_allowed_upstream(absu):
                    return 'URI="' + _proxy_url(host, absu) + '"'
                return m.group(0)
            line = re.sub(r'URI="([^"]+)"', repl, line)
            out.append(line)
        else:
            absu = urllib.parse.urljoin(base_url, line)
            if _is_allowed_upstream(absu):
                out.append(_proxy_url(host, absu))
            else:
                out.append(line)
    return ("\n".join(out) + "\n").encode("utf-8")

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/playlist.m3u":
                host = self.headers.get("Host") or f"127.0.0.1:{PORT}"
                lines = ["#EXTM3U"]
                for cid, name, logo in channels():
                    lines.append(f'#EXTINF:-1 tvg-id="{cid}" tvg-name="{name}" '
                                 f'tvg-logo="{logo}" group-title="Pluto TV",{name}')
                    lines.append(f"http://{host}/ch/{cid}.m3u8")
                body = ("\n".join(lines) + "\n").encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "audio/x-mpegurl")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path in ("/xmltv.xml", "/epg.xml", "/xmltv"):
                body = get(GUIDE_URL)
                self.send_response(200)
                self.send_header("Content-Type", "application/xml; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path.startswith("/ch/") and path.endswith(".m3u8"):
                cid = path[len("/ch/"):-len(".m3u8")]
                if not cid.isalnum():
                    self.send_error(404)
                    return
                stitcher, query = session()
                upstream = f"{stitcher}/v2/stitch/hls/channel/{cid}/master.m3u8?{query}"
                body = get(upstream)
                host = self.headers.get("Host") or f"127.0.0.1:{PORT}"
                # rewrite playlist so all sub-requests come back through us (avoids UA/redirect issues)
                try:
                    text = body.decode("utf-8", errors="replace")
                    if "#EXTM3U" in text:
                        # if master playlist, pick first variant so ffmpeg/Jellyfin see a media playlist directly
                        if "#EXT-X-STREAM-INF" in text:
                            variant = None
                            for line in text.splitlines():
                                line=line.strip()
                                if line and not line.startswith('#'):
                                    variant = urllib.parse.urljoin(upstream, line)
                                    break
                            if variant and _is_allowed_upstream(variant):
                                upstream = variant
                                body = get(upstream)
                                text = body.decode("utf-8", errors="replace")
                        body = _rewrite_m3u8(text, upstream, host)
                except Exception:
                    pass
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == "/p":
                u = (qs.get("u") or [""])[0]
                if not u:
                    self.send_error(400); return
                try:
                    upstream = base64.urlsafe_b64decode(u.encode()).decode()
                except Exception:
                    self.send_error(400); return
                if not _is_allowed_upstream(upstream):
                    self.send_error(403); return
                body = get(upstream)
                host = self.headers.get("Host") or f"127.0.0.1:{PORT}"
                ct = "application/octet-stream"
                try:
                    text = body.decode("utf-8", errors="replace")
                    if "#EXTM3U" in text:
                        body = _rewrite_m3u8(text, upstream, host)
                        ct = "application/vnd.apple.mpegurl"
                except Exception:
                    pass
                self.send_response(200)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_error(404)
        except Exception as exc:  # network/API failure: tell the client, keep serving
            self.send_error(502, str(exc)[:200])

    def log_message(self, fmt, *args):
        pass

if __name__ == "__main__":
    print(f"Pluto helper listening on port {PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
