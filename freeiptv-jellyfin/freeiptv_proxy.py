#!/usr/bin/env python3
import json, os, threading, time, urllib.request, urllib.parse, subprocess, signal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("FREEIPTV_PORT", "8182"))
BASE = Path(os.environ.get("FREEIPTV_DIR", "/home/joshua/stack/freeiptv"))
STATE_PATH = BASE / "state" / "state.json"
PLAYLIST_CACHE = BASE / "state" / "playlist.m3u"
XMLTV_CACHE = BASE / "state" / "xmltv.xml"
REFRESH_LOG = BASE / "state" / "refresh.log"
UA = {"User-Agent": "Mozilla/5.0"}
CACHE_AGE = 300

_lock = threading.Lock()
_cache = {"time": 0.0, "body": b""}
_xmltv_cache = {"time": 0.0, "body": b""}

DEFAULT_STATE = {
    "status": "unconfigured",  # unconfigured|ok|refreshing|needs-human|error
    "m3u_url": "",
    "upstream_m3u_url": "",
    "username": "",
    "password": "",
    "host": "",
    "updated_at": 0,
    "last_error": "",
    "last_refresh": 0,
    "needs_human": False,
}


def load_state():
    if STATE_PATH.exists():
        try:
            s = json.loads(STATE_PATH.read_text())
            d = DEFAULT_STATE.copy(); d.update(s); return d
        except Exception:
            pass
    return DEFAULT_STATE.copy()


def save_state(s):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=2, sort_keys=True) + "\n")
    tmp.chmod(0o600)
    tmp.replace(STATE_PATH)


def fetch_upstream(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def get_playlist():
    with _lock:
        now = time.time()
        if _cache["body"] and now - _cache["time"] < CACHE_AGE:
            return _cache["body"], "cache"
        st = load_state()
        url = st.get("upstream_m3u_url") or st.get("m3u_url")
        if not url:
            if PLAYLIST_CACHE.exists():
                return PLAYLIST_CACHE.read_bytes(), "stale-cache"
            return None, "unconfigured"
        try:
            body = fetch_upstream(url)
            if body and b"#EXTM3U" in body[:1024].upper():
                _cache["body"] = body
                _cache["time"] = now
                PLAYLIST_CACHE.write_bytes(body)
                return body, "upstream"
        except Exception as e:
            st["last_error"] = f"playlist fetch: {e}"
            save_state(st)
        if _cache["body"]:
            return _cache["body"], "stale-memory"
        if PLAYLIST_CACHE.exists():
            return PLAYLIST_CACHE.read_bytes(), "stale-cache"
        return None, "error"


def get_xmltv():
    with _lock:
        now = time.time()
        if _xmltv_cache["body"] and now - _xmltv_cache["time"] < CACHE_AGE:
            return _xmltv_cache["body"], "cache"
        st = load_state()
        url = st.get("xmltv_url")
        if not url:
            if XMLTV_CACHE.exists():
                return XMLTV_CACHE.read_bytes(), "stale-cache"
            return None, "unconfigured"
        try:
            body = fetch_upstream(url)
            if body and (b"<tv" in body[:2048].lower() or b"<?xml" in body[:1024].lower()):
                _xmltv_cache["body"] = body
                _xmltv_cache["time"] = now
                XMLTV_CACHE.write_bytes(body)
                return body, "upstream"
        except Exception as e:
            st["last_error"] = f"xmltv fetch: {e}"
            save_state(st)
        if _xmltv_cache["body"]:
            return _xmltv_cache["body"], "stale-memory"
        if XMLTV_CACHE.exists():
            return XMLTV_CACHE.read_bytes(), "stale-cache"
        return None, "error"


def trigger_refresh(mode="auto"):
    st = load_state()
    if st.get("status") == "refreshing":
        return False, "already refreshing"
    st["status"] = "refreshing"
    st["needs_human"] = (mode == "human")
    st["last_error"] = ""
    save_state(st)
    logf = open(REFRESH_LOG, "ab")
    compose = str(BASE / "docker-compose.yml")
    if mode == "human":
        # stop any old human worker, then start fresh
        subprocess.Popen(["/usr/bin/docker","compose","-f",compose,"--profile","human","down"], stdout=logf, stderr=subprocess.STDOUT).wait()
        cmd = ["/usr/bin/docker","compose","-f",compose,"--profile","human","up","--build","-d","worker-human"]
    else:
        cmd = ["/usr/bin/docker","compose","-f",compose,"--profile","auto","run","--build","--rm","worker-auto"]
    subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT, start_new_session=True, cwd=str(BASE))
    return True, "started"


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="text/plain; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/admin/refresh":
            ok, msg = trigger_refresh("auto")
            self._send(200 if ok else 409, json.dumps({"ok": ok, "msg": msg}), "application/json")
        elif path == "/admin/refresh-human":
            ok, msg = trigger_refresh("human")
            self._send(200 if ok else 409, json.dumps({"ok": ok, "msg": msg}), "application/json")
        else:
            self._send(404, "not found")

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/playlist.m3u":
            body, src = get_playlist()
            if body is None:
                self._send(503, f"# error: no playlist ({src})\n", "audio/x-mpegurl")
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/x-mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Playlist-Source", src)
            self.end_headers()
            self.wfile.write(body)
            return
        if path in ("/xmltv.xml", "/epg.xml", "/xmltv"):
            body, src = get_xmltv()
            if body is None:
                self._send(503, f"# error: no xmltv ({src})\n", "text/plain; charset=utf-8")
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/xml; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Xmltv-Source", src)
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/status":
            st = load_state()
            safe = {k: v for k, v in st.items() if k not in ("password",)}
            if safe.get("username"):
                safe["username"] = safe["username"][:2] + "***"
            self._send(200, json.dumps(safe, indent=2), "application/json")
            return
        if path in ("/admin", "/admin/"):
            st = load_state()
            safe = {k: v for k, v in st.items() if k not in ("password",)}
            if safe.get("username"):
                safe["username"] = safe["username"][:2] + "***"
            needs = st.get("status") == "needs-human" or st.get("needs_human")
            novnc_default = os.environ.get("NOVNC_URL", "http://localhost:6080/vnc.html?autoconnect=1&resize=remote")
            novnc = novnc_default if needs else ""
            html = f"""<!doctype html><meta charset=utf-8><title>FreeIPTV</title>
<style>body{{font-family:system-ui;margin:2rem;max-width:900px}}pre{{background:#111;color:#eee;padding:1rem;overflow:auto}}button{{padding:.6rem 1rem;margin:.25rem}}.warn{{color:#b00;font-weight:700}}</style>
<h1>FreeIPTV Helper</h1>
<p>Status: <b>{st.get('status')}</b></p>
{'<p class="warn">Human action needed. Open the noVNC browser session and complete the Turnstile/button. The worker will capture credentials automatically.</p><p><a href="'+novnc+'" target="_blank">Open noVNC browser session</a></p>' if needs else ''}
<form method=post action=/admin/refresh><button type=submit>Refresh now (auto)</button></form>
<form method=post action=/admin/refresh-human><button type=submit>Start human-assisted refresh (noVNC)</button></form>
<h2>State</h2><pre>{json.dumps(safe, indent=2)}</pre>
<h2>Endpoints</h2><ul><li><code>/playlist.m3u</code> - stable Jellyfin M3U</li><li><code>/status</code> - JSON status</li></ul>
"""
            self._send(200, html, "text/html; charset=utf-8")
            return
        self._send(404, "not found")

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    st = load_state(); save_state(st)
    print(f"FreeIPTV helper listening on {PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
