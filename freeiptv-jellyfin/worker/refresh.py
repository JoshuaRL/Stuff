#!/usr/bin/env python3
import argparse, json, os, re, subprocess, sys, time, traceback
import html
import urllib.parse
import urllib.request
from pathlib import Path

BASE = Path(os.environ.get("FREEIPTV_DIR", "/home/joshua/stack/freeiptv"))
STATE_PATH = BASE / "state" / "state.json"
LOG = BASE / "state" / "refresh.log"
TARGET_URL = "https://freeiptv2023-d.ottc.xyz/"


def load_state():
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text())
        except Exception:
            pass
    return {}


def save_state(s):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=2, sort_keys=True) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(STATE_PATH)


def log(msg):
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def extract_creds(page_text, page_url):
    BAD = {"value","username","password","user","pass","test","example","your_username","your_password","changeme","none","null","undefined"}
    def ok_val(v):
        v=(v or "").strip()
        return len(v)>=4 and v.lower() not in BAD and not v.startswith("<") and not v.startswith("{")
    # page.content() serializes href/query separators as &amp;. Passing that
    # literal HTML to the IPTV server sends an "amp;password" parameter.
    page_text = html.unescape(page_text)
    page_url = html.unescape(page_url)
    def has_real_url_creds(url):
        try:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            return ok_val(q.get('username', [''])[0]) and ok_val(q.get('password', [''])[0])
        except ValueError:
            return False
    creds = {}
    text = page_text + " " + page_url
    m3u = re.findall(r'https?://[^\s"\'<>]+(?:get\.php\?[^\s"\'<>]*|\.m3u8?[^\s"\'<>]*)', text, re.I)
    for u in m3u:
        ul=u.lower()
        if has_real_url_creds(u) and any(k in ul for k in ['freeiptv','ottc','get.php','playlist','m3u']):
            # reject obvious placeholders
            if 'username=value' in ul or 'password=value' in ul or 'username=your' in ul:
                continue
            creds['upstream_m3u_url'] = u
            break
    if 'upstream_m3u_url' not in creds:
        for u in m3u:
            ul=u.lower()
            if not has_real_url_creds(u):
                continue
            if 'username=value' in ul or 'password=value' in ul:
                continue
            creds['upstream_m3u_url'] = u
            break
    host = re.search(r'(https?://[a-zA-Z0-9.-]+(?::\d+)?)(?=/[^\s"\'<>]*(?:get\.php|player_api|xmltv))', text)
    if host:
        creds['host'] = host.group(1)
    user = re.search(r'(?:username|user)[\"\'\s:=]+([A-Za-z0-9_@.\-]{4,})', page_text, re.I)
    pw = re.search(r'(?:password|pass)[\"\'\s:=]+([A-Za-z0-9_@.!#\-]{4,})', page_text, re.I)
    if user and ok_val(user.group(1)):
        creds['username'] = user.group(1)
    if pw and ok_val(pw.group(1)):
        creds['password'] = pw.group(1)
    # pull from m3u url params if present
    m3u_url = creds.get('upstream_m3u_url','')
    if m3u_url:
        try:
            import urllib.parse as up
            qs=up.parse_qs(up.urlparse(m3u_url).query)
            uu=qs.get('username',[''])[0]; pp=qs.get('password',[''])[0]
            if ok_val(uu): creds['username']=uu
            if ok_val(pp): creds['password']=pp
            parsed = up.urlparse(m3u_url)
            creds['host'] = f"{parsed.scheme}://{parsed.netloc}"
        except Exception: pass
    if creds.get('host') and creds.get('username') and creds.get('password'):
        query = urllib.parse.urlencode({'username': creds['username'], 'password': creds['password']})
        creds['xmltv_url'] = f"{creds['host']}/xmltv.php?{query}"
        if not creds.get('upstream_m3u_url'):
            creds['upstream_m3u_url'] = f"{creds['host']}/get.php?{query}&type=m3u_plus&output=ts"
    # require real creds: need password and (username or m3u with creds)
    has_pw = bool(creds.get('password'))
    has_user = bool(creds.get('username'))
    up = creds.get('upstream_m3u_url','')
    up_has_creds = has_real_url_creds(up)
    if not has_pw and not up_has_creds:
        return {}
    if not has_user and not up_has_creds:
        return {}
    if up and 'username=value' in up.lower():
        creds.pop('upstream_m3u_url',None)
        if not (has_user and has_pw and creds.get('host')):
            return {}
    return creds


def validate_candidate(creds):
    """Bounded authentication/playlist canary before promoting account state."""
    url = creds.get('upstream_m3u_url') or creds.get('m3u_url')
    if not url:
        return False, 'candidate has no playlist URL'
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=60) as response:
            chunks = []
            total = channels = 0
            while True:
                chunk = response.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > 150 * 1024 * 1024:
                    return False, 'upstream playlist exceeds fetch limit'
                chunks.append(chunk)
                channels += chunk.count(b'#EXTINF')
                if channels >= 5010:
                    break
        body = b''.join(chunks)
        if b'#EXTM3U' not in body[:1024].upper() or not channels:
            return False, 'upstream playlist has no usable channels'
        return True, 'playlist validation passed'
    except Exception as error:
        # Do not put credential-bearing request URLs in state, logs or status.
        return False, 'playlist validation failed: ' + type(error).__name__ + ' status=' + str(getattr(error, 'code', None))


def try_click_turnstile(page):
    # Try clicking turnstile iframe checkbox/widget
    for frame in page.frames:
        url = (frame.url or "").lower()
        if "challenges.cloudflare.com" in url or "turnstile" in url:
            # click via page-level coordinates of the iframe element
            try:
                el = frame.frame_element()
                box = el.bounding_box()
                if box and box.get("width",0) > 20 and box.get("height",0) > 20:
                    page.mouse.click(box["x"] + box["width"]/2, box["y"] + box["height"]/2)
                    log(f"clicked turnstile frame box {box}")
                    return True
            except Exception as e:
                log(f"turnstile frame box click failed: {e}")
            try:
                cb = frame.locator("input[type='checkbox'], .ctp-checkbox-label, #challenge-stage, body")
                if cb.count() > 0:
                    cb.first.click(timeout=3000, force=True)
                    log("force-clicked turnstile element in frame")
                    return True
            except Exception as e:
                log(f"turnstile force click failed: {e}")
    # also try widget container on main page
    try:
        w = page.locator(".cf-turnstile, [name='cf-turnstile-response'], iframe[src*='turnstile'], iframe[src*='challenges']").first
        if w.count() > 0:
            box = w.bounding_box()
            if box:
                page.mouse.click(box["x"] + box["width"]/2, box["y"] + box["height"]/2)
                log("clicked turnstile container")
                return True
    except Exception:
        pass
    return False


def try_playwright(mode, cdp=""):
    try:
        from patchright.sync_api import sync_playwright
        log("using patchright")
    except Exception:
        try:
            from playwright.sync_api import sync_playwright
            log("using playwright")
        except Exception as e:
            log(f"playwright not available: {e}")
            return None, f"playwright not available: {e}"

    headed = True  # always headed; use xvfb-run for auto
    with sync_playwright() as p:
        browser = None
        context = None
        page = None
        own_browser = False
        if cdp:
            try:
                browser = p.chromium.connect_over_cdp(cdp)
                context = browser.contexts[0] if browser.contexts else browser.new_context()
                # find existing page on target or use first
                for pg in context.pages:
                    if "freeiptv" in (pg.url or "") or "ottc" in (pg.url or ""):
                        page = pg
                        break
                if not page and context.pages:
                    page = context.pages[0]
                if not page:
                    page = context.new_page()
                log(f"connected via CDP, url={page.url}")
            except Exception as e:
                return None, f"cdp connect failed: {e}"
        else:
            user_data = str(BASE / "state" / "browser-profile")
            try:
                context = p.chromium.launch_persistent_context(
                    user_data_dir=user_data,
                    headless=not headed,
                    no_viewport=True,
                    ignore_default_args=["--enable-automation"],
                    args=["--no-sandbox", "--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage", "--lang=en-US"],
                )
                browser = context
                page = context.pages[0] if context.pages else context.new_page()
                own_browser = True
            except Exception as e:
                log(f"persistent context failed, falling back: {e}")
                browser = p.chromium.launch(
                    headless=not headed,
                    ignore_default_args=["--enable-automation"],
                    args=["--no-sandbox", "--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage", "--lang=en-US"],
                )
                context = browser.new_context(
                    viewport={"width": 1280, "height": 800},
                    locale="en-US",
                )
                page = context.new_page()
                own_browser = True
        try:
            if not cdp:
                log(f"navigating {TARGET_URL}")
                page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(6000)

            # Attempt to solve/click turnstile and create button
            clicked_create = False
            max_auto = 30 if mode == "human" else 90
            for i in range(max_auto):
                if cdp and mode == "human":
                    break
                try:
                    page.evaluate("""() => { document.querySelectorAll('iframe[src*="challenges.cloudflare.com"],iframe[src*="turnstile"]').forEach(f => { f.style.width='300px'; f.style.height='65px'; f.style.opacity='1'; f.style.position='fixed'; f.style.bottom='10px'; f.style.right='10px'; f.style.zIndex='999999'; f.style.border='2px solid red'; }); }""")
                except Exception: pass
                if i % 3 == 0:
                    try_click_turnstile(page)
                try:
                    btn = page.locator("#create-btn, input[type='submit'][value*='Create'], button:has-text('Create free IPTV account'), button:has-text('Create')")
                    if btn.count() > 0:
                        b = btn.first
                        if b.is_visible() and b.is_enabled():
                            log("clicking create button")
                            b.click(timeout=5000)
                            clicked_create = True
                            break
                except Exception:
                    pass
                page.wait_for_timeout(2000)

            if not clicked_create and mode != "human":
                page.screenshot(path=str(BASE / "state" / "debug-fail.png"), full_page=True)
                open(BASE / "state" / "debug-fail.html", "w").write(page.content())
                browser.close()
                return None, "timed out waiting for create button/turnstile"
            if mode == "human":
                log("human mode: browser is open in noVNC - complete Turnstile and click Create. Credentials will be captured automatically.")

            # In CDP/human-watch mode, don't auto-click - user drives the browser
            if cdp and mode == "human":
                log("CDP watch mode: not auto-clicking, waiting for user to complete flow")
                clicked_create = True

            # Wait for result
            wait_iters = 900 if mode == "human" else 150  # 30 min for human
            for _ in range(wait_iters):
                try:
                    page.evaluate("""() => { document.querySelectorAll('iframe[src*="challenges.cloudflare.com"],iframe[src*="turnstile"]').forEach(f => { f.style.width='300px'; f.style.height='65px'; f.style.opacity='1'; f.style.position='fixed'; f.style.bottom='10px'; f.style.right='10px'; f.style.zIndex='999999'; f.style.border='2px solid red'; }); }""")
                except Exception: pass
                try:
                    content = page.content()
                    url = page.url
                except Exception:
                    page.wait_for_timeout(2000)
                    continue
                creds = extract_creds(content, url)
                if creds.get("upstream_m3u_url") or (creds.get("username") and creds.get("password")):
                    log(f"captured creds keys: {list(creds.keys())}")
                    if own_browser: browser.close()
                    return creds, None
                page.wait_for_timeout(2000)

            try: page.screenshot(path=str(BASE / "state" / "debug-timeout.png"), full_page=True)
            except Exception: pass
            try: open(BASE / "state" / "debug-timeout.html", "w").write(page.content())
            except Exception: pass
            if own_browser: browser.close()
            return None, "timed out waiting for credentials"
        except Exception as e:
            try:
                if page: page.screenshot(path=str(BASE / "state" / "debug-error.png"), full_page=True)
            except Exception:
                pass
            try:
                if own_browser and browser: browser.close()
            except Exception:
                pass
            return None, str(e)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["auto", "human"], default="auto")
    ap.add_argument("--cdp", default="")
    args = ap.parse_args()

    st = load_state()
    st["status"] = "refreshing"
    st["needs_human"] = (args.mode == "human")
    st["last_error"] = ""
    save_state(st)
    log(f"refresh start mode={args.mode}")

    creds, err = try_playwright(args.mode, cdp=args.cdp)
    if creds:
        valid, reason = validate_candidate(creds)
        if not valid:
            # Keep previously working credentials when a new capture is bad.
            log('refresh rejected: ' + reason)
            st['status'] = 'needs-human'
            st['needs_human'] = True
            st['last_error'] = reason
            save_state(st)
            return 1
        st.update({k: v for k, v in creds.items() if v})
        st["status"] = "ok"
        st["needs_human"] = False
        st["last_error"] = ""
        st["last_refresh"] = int(time.time())
        st["updated_at"] = int(time.time())
        save_state(st)
        log("refresh ok")
        return 0

    log(f"refresh failed: {err}")
    st["status"] = "needs-human"
    st["needs_human"] = True
    st["last_error"] = str(err)
    save_state(st)
    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        st = load_state()
        st["status"] = "error"
        st["last_error"] = traceback.format_exc()[-500:]
        save_state(st)
        traceback.print_exc()
        raise SystemExit(2)
