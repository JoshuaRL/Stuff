#!/usr/bin/env python3
import json, os, re, threading, time, urllib.request, urllib.parse, subprocess, signal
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
MAX_PLAYLIST_BYTES = 20 * 1024 * 1024  # 20MB kept on disk
MAX_PLAYLIST_FETCH_BYTES = 150 * 1024 * 1024  # allow large upstream, but we cap channels
MAX_XMLTV_BYTES = 120 * 1024 * 1024     # 120MB
MAX_CHANNELS = 5000

_lock = threading.RLock()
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


def fetch_upstream(url, max_bytes):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=60) as r:
        chunks = []
        total = 0
        while True:
            chunk = r.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"response too large: {total} bytes > {max_bytes}")
            chunks.append(chunk)
        return b"".join(chunks)




def derive_xmltv_url(st):
    m3u = st.get("upstream_m3u_url") or st.get("m3u_url") or ""
    if not m3u:
        return ""
    try:
        p = urllib.parse.urlparse(m3u)
        q = urllib.parse.parse_qs(p.query)
        u = q.get("username", [""])[0]
        pw = q.get("password", [""])[0]
        if u and pw:
            return f"{p.scheme}://{p.netloc}/xmltv.php?username={urllib.parse.quote(u)}&password={urllib.parse.quote(pw)}"
    except Exception:
        pass
    return ""
def count_channels(body):
    return body.count(b"#EXTINF")


BAD_CHANNEL_RE = re.compile(br'NOT BEGUN|NO EVENT|OFFLINE|PLACEHOLDER', re.I)

def filter_placeholder_channels(body):
    lines = body.splitlines(keepends=True)
    out=[]; i=0
    # keep header
    while i < len(lines):
        if lines[i].upper().startswith(b'#EXTINF'):
            break
        out.append(lines[i]); i+=1
    while i < len(lines):
        line=lines[i]
        if line.upper().startswith(b'#EXTINF'):
            block=[line]; i+=1
            while i < len(lines) and not lines[i].upper().startswith(b'#EXTINF'):
                block.append(lines[i])
                if lines[i].strip() and not lines[i].startswith(b'#'):
                    i+=1
                    break
                i+=1
            blob=b''.join(block)
            if not BAD_CHANNEL_RE.search(blob):
                out.extend(block)
        else:
            out.append(line); i+=1
    return b''.join(out)

def _stable_channel_id(name_bytes):
    import hashlib
    return b'freeiptv-' + hashlib.sha1(name_bytes.strip().lower()).hexdigest()[:16].encode()

def fill_empty_tvg_ids(body):
    # Jellyfin dedupes poorly when tvg-id is empty; generate stable IDs from name.
    def repl(m):
        line = m.group(0)
        if b'tvg-id=""' not in line and b"tvg-id=''" not in line:
            return line
        name_m = re.search(br'tvg-name="([^"]*)"', line)
        if name_m:
            name = name_m.group(1).strip()
        else:
            name_m2 = re.search(br',([^\r\n]*)', line)
            name = name_m2.group(1).strip() if name_m2 else b'unknown'
        if not name:
            name = b'unknown'
        new_id = _stable_channel_id(name)
        line = line.replace(b'tvg-id=""', b'tvg-id="' + new_id + b'"', 1)
        line = line.replace(b"tvg-id=''", b"tvg-id='" + new_id + b"'", 1)
        return line
    return re.sub(br'#EXTINF[^\r\n]*', repl, body)

def dedupe_channels(body):
    # keep first occurrence per tvg-id or name to prevent playlist dupes
    lines = body.splitlines(keepends=True)
    out = []
    i = 0
    seen = set()
    while i < len(lines):
        if lines[i].upper().startswith(b'#EXTINF'):
            break
        out.append(lines[i]); i += 1
    while i < len(lines):
        line = lines[i]
        if line.upper().startswith(b'#EXTINF'):
            block = [line]; i += 1
            while i < len(lines) and not lines[i].upper().startswith(b'#EXTINF'):
                block.append(lines[i])
                if lines[i].strip() and not lines[i].startswith(b'#'):
                    i += 1
                    break
                i += 1
            blob = b''.join(block)
            id_m = re.search(br'tvg-id="([^"]+)"', block[0])
            key = id_m.group(1).strip().lower() if id_m and id_m.group(1).strip() else None
            if not key:
                name_m = re.search(br'tvg-name="([^"]*)"', block[0])
                if name_m and name_m.group(1).strip():
                    key = b'name:' + name_m.group(1).strip().lower()
                else:
                    nm = re.search(br',([^\r\n]*)', block[0])
                    key = b'name:' + nm.group(1).strip().lower() if nm else None
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            out.extend(block)
        else:
            out.append(line); i += 1
    return b''.join(out)

def strip_logos(body):
    # remove tvg-logo and logo attributes to avoid Jellyfin hammering dead logo hosts
    body = re.sub(br'\s+tvg-logo="[^"]*"', b'', body)
    body = re.sub(br'\s+logo="[^"]*"', b'', body)
    return body

def trim_playlist(body, max_channels=MAX_CHANNELS):
    # Keep header + first max_channels entries. Entries are #EXTINF lines followed by URL line(s).
    lines = body.splitlines(keepends=True)
    out = []
    channels = 0
    i = 0
    # keep header lines before first EXTINF
    while i < len(lines):
        if lines[i].upper().startswith(b"#EXTINF"):
            break
        out.append(lines[i])
        i += 1
    while i < len(lines) and channels < max_channels:
        line = lines[i]
        if line.upper().startswith(b"#EXTINF"):
            out.append(line)
            i += 1
            # include following non-EXTINF, non-empty lines that belong to this entry (url, maybe #EXTGRP)
            while i < len(lines) and not lines[i].upper().startswith(b"#EXTINF"):
                out.append(lines[i])
                # break after we hit a url line (not starting with #)
                if lines[i].strip() and not lines[i].startswith(b"#"):
                    i += 1
                    break
                i += 1
            channels += 1
        else:
            i += 1
    if not any(l.upper().startswith(b"#EXTM3U") for l in out[:1]):
        out.insert(0, b"#EXTM3U\n")
    return b"".join(out)


def validate_playlist(body):
    if not body or b"#EXTM3U" not in body[:1024].upper():
        return False, "missing #EXTM3U"
    n = count_channels(body)
    if n == 0:
        return False, "no channels"
    if n > MAX_CHANNELS:
        return False, f"too many channels: {n} > {MAX_CHANNELS}"
    if len(body) > MAX_PLAYLIST_BYTES:
        return False, f"too large: {len(body)} bytes"
    return True, f"ok channels={n}"


def validate_xmltv(body):
    if not body or not (b"<tv" in body[:4096].lower() or b"<?xml" in body[:1024].lower()):
        return False, "missing xmltv root"
    if len(body) > MAX_XMLTV_BYTES:
        return False, f"too large: {len(body)} bytes"
    return True, "ok"


def get_playlist():
    with _lock:
        now = time.time()
        if _cache["body"] and now - _cache["time"] < CACHE_AGE:
            return _cache["body"], "cache"
        st = load_state()
        url = st.get("upstream_m3u_url") or st.get("m3u_url")
        if not url:
            if PLAYLIST_CACHE.exists():
                b = PLAYLIST_CACHE.read_bytes()
                ok, _ = validate_playlist(b)
                if ok:
                    return b, "stale-cache"
            return None, "unconfigured"
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=60) as r:
                chunks = []
                total = 0
                channels = 0
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    channels += chunk.count(b"#EXTINF")
                    chunks.append(chunk)
                    if channels >= MAX_CHANNELS + 10:
                        break
                    if total > MAX_PLAYLIST_FETCH_BYTES:
                        break
            body = dedupe_channels(fill_empty_tvg_ids(strip_logos(filter_placeholder_channels(b"".join(chunks)))))
            n = count_channels(body)
            if n > MAX_CHANNELS:
                body = trim_playlist(body, MAX_CHANNELS)
            if len(body) > MAX_PLAYLIST_BYTES:
                body = trim_playlist(body, MAX_CHANNELS)
            ok, reason = validate_playlist(body)
            if not ok:
                raise ValueError(f"playlist rejected: {reason}")
            _cache["body"] = body
            _cache["time"] = now
            PLAYLIST_CACHE.write_bytes(body)
            st["last_error"] = ""
            save_state(st)
            return body, "upstream"
        except Exception as e:
            st["last_error"] = f"playlist fetch: {e}"
            save_state(st)
        if _cache["body"]:
            return _cache["body"], "stale-memory"
        if PLAYLIST_CACHE.exists():
            b = PLAYLIST_CACHE.read_bytes()
            ok, _ = validate_playlist(b)
            if ok:
                return b, "stale-cache"
        return None, "error"


def _build_playlist_name_map():
    # map normalized channel name -> stable freeiptv id (matches fill_empty_tvg_ids)
    body = _cache.get("body")
    if not body and PLAYLIST_CACHE.exists():
        try:
            body = PLAYLIST_CACHE.read_bytes()
        except Exception:
            body = None
    if not body:
        try:
            body, _ = get_playlist()
        except Exception:
            body = None
    if not body:
        return {}
    name_map = {}
    for line in body.splitlines():
        if not line.upper().startswith(b'#EXTINF'):
            continue
        name_m = re.search(br'tvg-name="([^"]*)"', line)
        if name_m and name_m.group(1).strip():
            name = name_m.group(1).strip()
        else:
            nm = re.search(br',([^\r\n]*)', line)
            name = nm.group(1).strip() if nm else b''
        if not name:
            continue
        key = name.lower()
        if key not in name_map:
            name_map[key] = _stable_channel_id(name)
    return name_map

def remap_xmltv_ids(body):
    # remap XMLTV channel ids to our stable playlist ids by display-name match
    try:
        name_map = _build_playlist_name_map()
    except Exception:
        return body
    if not name_map:
        return body
    id_map = {}
    # collect channel blocks
    for m in re.finditer(br'<channel\b([^>]*)\bid="([^"]+)"([^>]*)>(.*?)</channel>', body, re.DOTALL | re.IGNORECASE):
        cid = m.group(2)
        block = m.group(0)
        dm = re.search(br'<display-name[^>]*>([^<]+)</display-name>', block, re.IGNORECASE)
        if not dm:
            continue
        name = dm.group(1).strip().lower()
        if name in name_map:
            id_map[cid] = name_map[name]
    if not id_map:
        return body
    # replace channel ids and programme refs
    def repl_channel(m):
        cid = m.group(2)
        if cid in id_map:
            return m.group(1) + id_map[cid] + m.group(3)
        return m.group(0)
    body = re.sub(br'(<channel\b[^>]*\bid=")([^"]+)(")', repl_channel, body)
    body = re.sub(br'(<programme\b[^>]*\bchannel=")([^"]+)(")', repl_channel, body)
    return body

def get_xmltv():
    with _lock:
        now = time.time()
        if _xmltv_cache["body"] and now - _xmltv_cache["time"] < CACHE_AGE:
            return _xmltv_cache["body"], "cache"
        st = load_state()
        urls = []
        if st.get("xmltv_url"):
            urls.append(st["xmltv_url"])
        derived = derive_xmltv_url(st)
        if derived and derived not in urls:
            urls.append(derived)
        if not urls:
            if XMLTV_CACHE.exists():
                b = XMLTV_CACHE.read_bytes()
                ok, _ = validate_xmltv(b)
                if ok:
                    return b, "stale-cache"
            return None, "unconfigured"
        last_err = None
        for url in urls:
            try:
                body = fetch_upstream(url, MAX_XMLTV_BYTES + 1)
                body = remap_xmltv_ids(body)
                ok, reason = validate_xmltv(body)
                if not ok:
                    raise ValueError(f"xmltv rejected: {reason}")
                _xmltv_cache["body"] = body
                _xmltv_cache["time"] = now
                XMLTV_CACHE.write_bytes(body)
                if st.get("xmltv_url") != url:
                    st["xmltv_url"] = url
                st["last_error"] = ""
                save_state(st)
                return body, "upstream"
            except Exception as e:
                last_err = e
        if last_err:
            st["last_error"] = f"xmltv fetch: {last_err}"
            save_state(st)
        if _xmltv_cache["body"]:
            return _xmltv_cache["body"], "stale-memory"
        if XMLTV_CACHE.exists():
            b = XMLTV_CACHE.read_bytes()
            ok, _ = validate_xmltv(b)
            if ok:
                return b, "stale-cache"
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
            self.send_header("X-Playlist-Channels", str(count_channels(body)))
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
            safe["limits"] = {"max_playlist_bytes": MAX_PLAYLIST_BYTES, "max_xmltv_bytes": MAX_XMLTV_BYTES, "max_channels": MAX_CHANNELS}
            # report cache state
            try:
                if PLAYLIST_CACHE.exists():
                    b = PLAYLIST_CACHE.read_bytes()
                    ok, reason = validate_playlist(b)
                    safe["playlist_cache"] = {"bytes": len(b), "channels": count_channels(b), "valid": ok, "reason": reason}
            except Exception:
                pass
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
<h2>Endpoints</h2><ul><li><code>/playlist.m3u</code> - stable Jellyfin M3U</li><li><code>/xmltv.xml</code> - stable XMLTV EPG</li><li><code>/status</code> - JSON status</li></ul>
<p>Safety: playlist max {MAX_PLAYLIST_BYTES//1024//1024}MB / {MAX_CHANNELS} channels, XMLTV max {MAX_XMLTV_BYTES//1024//1024}MB. Oversized/bad upstream is rejected to protect Jellyfin.</p>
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
