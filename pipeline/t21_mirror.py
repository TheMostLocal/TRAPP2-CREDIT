# ============================================================
#  >>> DESTINATION: TheMostLocal/TRAPP2-ANALYTICS  pipeline/t21_mirror.py
#                   TheMostLocal/TRAPP2-QUANT      quant/t21_mirror.py
#                   TheMostLocal/TRAPP2-CREDIT     pipeline/t21_mirror.py
#                   TheMostLocal/TRAPP2-OPTIONS    pipeline/t21_mirror.py
#  (the same file in each - TRAPP2-BOT keeps its z210 copy, whose functions this one keeps unchanged)
#
#  z211 - TRAPP2-1's FILES FROM ITS MIRROR, for every reader in the process. GitHub disabled TheMostLocal/TRAPP2-1 on
#  11-24 (review pending); its sixteen workflows run on the owner's computer (the local runner, z210), which publishes
#  data/ to a PUBLIC Supabase Storage bucket under the same paths:
#      https://raw.githubusercontent.com/TheMostLocal/TRAPP2-1/main/data/fx/rates.json
#   -> https://gixshznhazbnsnwzmyrr.supabase.co/storage/v1/object/public/mirror/TRAPP2-1/main/data/fx/rates.json
#  install() - one call at the top of a script (or a package's __init__) - makes urllib.request.urlopen try the mirror
#  first for a TRAPP2-1 raw URL, then GitHub as before (if the repository comes back nothing has to change). Every other
#  URL - the other books, Supabase, vendors - goes straight through, untouched. The caller gets a normal response (or
#  GitHub's own error, exactly as today), so no reader changes shape:
#    - only GETs; the caller's Authorization / Cookie headers are never sent to the mirror (a GitHub token stays on GitHub)
#    - the query string (cache-busters) is dropped on the mirror - its CDN serves prices / FX at most 60 s old
#    - GitHub's contents API for a TRAPP2-1 folder is answered from the runner's manifest (data/_runner/manifest.json)
#    - egress (the mirror is metered: Supabase free plan, 5 GB a month for the whole project, the app's tables included):
#      * a process keeps what it read in a disk cache ($RUNNER_TEMP, shared by a job's steps) - price history 8 h (it
#        changes once a night), FRED series / the Fed monitor / CBOE extras 1 h, everything else (prices, FX, the quad,
#        regime certainty, the tape) never cached
#      * JSON is asked for gzip-compressed (the caller still gets plain bytes)
#      * THE HISTORY GUARD: TRAPP2-1's daily histories come from the mirror only for the benchmark / tape series in
#        HISTORY_ALLOW (^GSPC, SPY, ^VIX, HYG ... - what factors, QUANT's tape and the early-warning read use). A bulk
#        read - derived.py's 164 macro instruments, ~34 MB a run, twice a weekday, ~1.5 GB a month - is left to GitHub
#        (404 while TRAPP2-1 is disabled -> the reader's own fallback, as since 11-24). T21_HISTORY=all lifts the guard
#        for a run; T21_HISTORY=SYM,SYM replaces the list.
#  Object names: characters the bucket refuses are written as "(" + UTF-8 hex + ")" - history/^GSPC.json ->
#  history/(5E)GSPC.json - the same rule as the runner's mirror.py and the app's mirror.js.
#  T21_MIRROR=off -> GitHub only; T21_MIRROR=<base url> -> another mirror (Cloudflare R2 ...).
#  One line at exit says what came from where: [t21-mirror] 9 file(s): 9 mirror (3 cached) · 0 GitHub · 0 missing
# ============================================================
import atexit
import email.message
import gzip
import hashlib
import io
import json
import os
import re
import socket
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.response

DEFAULT_MIRROR = "https://gixshznhazbnsnwzmyrr.supabase.co/storage/v1/object/public/mirror"
REPOS = ("TRAPP2-1",)
_RAW = re.compile(r"^https://raw\.githubusercontent\.com/(?P<owner>[^/]+)/(?P<repo>[^/]+)/(?:refs/heads/)?main/(?P<path>[^?#]+)")
_API = re.compile(r"^https://api\.github\.com/repos/(?P<owner>[^/]+)/(?P<repo>[^/]+)/contents/?(?P<path>[^?#]*)")
KEY_SAFE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789/!-_.*'):&$@=;+,")
URL_SAFE = "/!-_.*'():&$@=;+,"
HISTORY_ALLOW = ("^GSPC", "SPY", "^VIX", "HYG", "TLT", "QQQ", "IWM", "DIA", "^IXIC", "^DJI", "^RUT", "^NYA", "^TNX")
TTL_RULES = (("data/history/", 8 * 3600), ("data/macro/quad", 0), ("data/macro/", 3600), ("data/fed/", 3600),
             ("data/extras/", 3600), ("data/", 0))
MANIFEST_TTL = 300
STATS = {"files": 0, "mirror": 0, "cached": 0, "github": 0, "missing": 0, "listings": 0, "held": 0}
_reported = []
_lock = threading.Lock()
_manifest = {"t": 0.0, "files": None}


def base():
    b = (os.environ.get("T21_MIRROR") or DEFAULT_MIRROR).strip().rstrip("/")
    return "" if b.lower() in ("off", "0", "none", "github") else b


def mirror_key(path):
    """The object name for a repo path (decoded): data/history/^GSPC.json -> data/history/(5E)GSPC.json."""
    return "".join(ch if ch in KEY_SAFE else "(" + ch.encode("utf-8").hex().upper() + ")" for ch in path)


def _match(url):
    m = _RAW.match(url or "")
    return m if m and m.group("repo") in REPOS else None


def handles(url):
    """True for a TRAPP2-1 raw GitHub URL."""
    return _match(url) is not None


def allowed(url):
    """False for a TRAPP2-1 daily history outside the guard's list (T21_HISTORY / HISTORY_ALLOW) - GitHub only."""
    m = _match(url)
    if not m:
        return True
    path = urllib.parse.unquote(m.group("path"))
    if not path.startswith("data/history/"):
        return True
    rule = (os.environ.get("T21_HISTORY") or "").strip()
    if rule.lower() == "all":
        return True
    allow = {x.strip().upper() for x in rule.split(",") if x.strip()} if rule else set(HISTORY_ALLOW)
    sym = path[len("data/history/"):]
    return (sym[:-5] if sym.endswith(".json") else sym).upper() in allow


def candidates(url):
    """[mirror url, GitHub url] for a TRAPP2-1 URL; [url] for anything else, with the mirror off, or a history file
    the guard leaves to GitHub."""
    m = _match(url)
    b = base()
    if not m or not b or not allowed(url):
        return [url]
    path = urllib.parse.unquote(m.group("path"))
    return [f"{b}/{m.group('repo')}/main/{urllib.parse.quote(mirror_key(path), safe=URL_SAFE)}", url]


def ttl(url):
    m = _match(url)
    if not m:
        return 0
    path = urllib.parse.unquote(m.group("path"))
    for p, s in TTL_RULES:
        if path.startswith(p):
            return s
    return 0


def _cache_path(url):
    d = os.path.join(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir(), "t21_mirror_cache")
    return os.path.join(d, hashlib.sha1(url.encode()).hexdigest() + ".json")


def _cache_read(url, keep):
    try:
        p = _cache_path(url)
        if time.time() - os.path.getmtime(p) < keep:
            with open(p, "rb") as f:
                return f.read()
    except Exception:
        pass
    return None


def _cache_write(url, raw):
    try:
        p = _cache_path(url)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p + ".tmp", "wb") as f:
            f.write(raw)
        os.replace(p + ".tmp", p)
    except Exception:
        pass


def _report():
    if (STATS["files"] or STATS["listings"]) and not _reported:
        _reported.append(1)
        print(f"[t21-mirror] {STATS['files']} file(s): {STATS['mirror']} mirror ({STATS['cached']} cached) · "
              f"{STATS['github']} GitHub · {STATS['missing']} missing"
              + (f" · {STATS['held']} history file(s) left to GitHub by the egress guard (T21_HISTORY=all reads them)"
                 if STATS["held"] else "")
              + (f" · {STATS['listings']} folder listing(s) from the runner's manifest" if STATS["listings"] else "")
              + ("" if base() else " (mirror off)"), flush=True)


atexit.register(_report)


def _decode(raw, headers):
    if (headers.get("Content-Encoding") or "").lower() == "gzip":
        return gzip.decompress(raw)
    return raw


def _response(url, body, ctype="application/json"):
    msg = email.message.Message()
    msg["Content-Type"] = ctype
    msg["Content-Length"] = str(len(body))
    return urllib.response.addinfourl(io.BytesIO(body), msg, url, 200)


# ---------------------------------------------------------------- the z210 API (TRAPP2-BOT's explicit readers) -----
def _get(url, timeout, ua):
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept-Encoding": "gzip"})
    opener = getattr(urllib.request.urlopen, "_t21_orig", urllib.request.urlopen)   # install()ed: not routed twice
    with opener(req, timeout=timeout) as r:
        raw = _decode(r.read(), r.headers)
    return json.loads(raw.decode("utf-8"))


def fetch_json(url, timeout=30, ua="valuatio", log=None):
    """A TRAPP2-1 JSON file: the mirror (or this job's cache of it), else GitHub; None when neither has it."""
    STATS["files"] += 1
    held = handles(url) and not allowed(url)
    STATS["held"] += 1 if held else 0
    cands = candidates(url)
    keep = ttl(url)
    for i, u in enumerate(cands):
        mirror = i == 0 and len(cands) > 1
        if mirror and keep:
            raw = _cache_read(u, keep)
            if raw is not None:
                try:
                    d = json.loads(raw.decode("utf-8"))
                    STATS["mirror"] += 1
                    STATS["cached"] += 1
                    return d
                except Exception:
                    pass
        try:
            d = _get(u, timeout, ua)
        except urllib.error.HTTPError as e:
            if not mirror and e.code != 404 and log:
                log(f"  ! HTTP {e.code} for {u}")
            continue
        except Exception as e:
            if not mirror and log:
                log(f"  ! fetch failed {u}: {e}")
            continue
        STATS["mirror" if mirror else "github"] += 1
        if mirror and keep:
            _cache_write(u, json.dumps(d).encode())
        return d
    STATS["missing"] += 0 if held else 1
    return None


# ---------------------------------------------------------------- z211: every urlopen in the process ---------------
def _manifest_files(opener, timeout):
    """[{path, size, sha256, t}] from the runner's manifest - cached 5 min per process; None when unreadable."""
    with _lock:
        if _manifest["files"] is not None and time.time() - _manifest["t"] < MANIFEST_TTL:
            return _manifest["files"]
    b = base()
    files = None
    if b:
        try:
            req = urllib.request.Request(f"{b}/TRAPP2-1/main/data/_runner/manifest.json",
                                         headers={"User-Agent": "valuatio", "Accept-Encoding": "gzip"})
            with opener(req, timeout=timeout) as r:
                doc = json.loads(_decode(r.read(), r.headers).decode("utf-8"))
            files = [f for f in (doc.get("files") or []) if isinstance(f, dict) and f.get("path")]
        except Exception:
            files = None
    with _lock:
        _manifest.update(t=time.time(), files=files)
    return files


def manifest_times(opener=None, timeout=30):
    """{repo path: datetime string of the runner's last change to it} - for freshness checks (data_health)."""
    files = _manifest_files(opener or urllib.request.urlopen, timeout)
    return {f["path"]: f.get("t") for f in files} if files else None


def _listing(url, opener, timeout):
    """GitHub's contents API for a TRAPP2-1 folder, answered from the runner's manifest (None: not ours / unknown)."""
    m = _API.match(url or "")
    if not m or m.group("repo") not in REPOS or not base():
        return None
    files = _manifest_files(opener, timeout)
    if not files:
        return None
    d = urllib.parse.unquote(m.group("path")).strip("/")
    pre = d + "/" if d else ""
    owner, repo = m.group("owner"), m.group("repo")
    out, dirs = [], set()
    for f in files:
        p = f["path"]
        if not p.startswith(pre):
            continue
        rest = p[len(pre):]
        if "/" in rest:
            dirs.add(rest.split("/", 1)[0])
            continue
        out.append({"name": rest, "path": p, "type": "file", "size": f.get("size"), "sha": f.get("sha256"),
                    "download_url": f"https://raw.githubusercontent.com/{owner}/{repo}/main/{urllib.parse.quote(p)}"})
    out += [{"name": n, "path": pre + n, "type": "dir", "download_url": None} for n in sorted(dirs)]
    if not out:
        return None
    STATS["listings"] += 1
    return _response(url, json.dumps(out).encode())


def _from_mirror(full, req, opener, timeout):
    """A TRAPP2-1 raw URL opened on the mirror (cache first) -> response, or None (then GitHub)."""
    cands = candidates(full)
    if len(cands) < 2:
        return None
    mu, keep = cands[0], ttl(full)
    if keep:
        raw = _cache_read(mu, keep)
        if raw is not None:
            STATS["mirror"] += 1
            STATS["cached"] += 1
            return _response(full, raw)
    hdrs = {}
    if isinstance(req, urllib.request.Request):
        hdrs = {k: v for k, v in req.header_items() if k.lower() not in ("authorization", "cookie", "host", "accept-encoding")}
    if not any(k.lower() == "user-agent" for k in hdrs):
        hdrs["User-Agent"] = "valuatio"
    hdrs["Accept-Encoding"] = "gzip"                 # egress: JSON compresses ~5x; the caller gets it decoded
    try:
        r = opener(urllib.request.Request(mu, headers=hdrs), timeout=timeout)
    except Exception:
        return None
    try:
        raw = _decode(r.read(), r.headers)
        ctype = r.headers.get("Content-Type") or "application/json"
    except Exception:
        return None                                  # a broken body: GitHub next
    finally:
        r.close()
    STATS["mirror"] += 1
    if keep:
        _cache_write(mu, raw)
    return _response(full, raw, ctype)


def install():
    """Route this process's urllib.request.urlopen calls for TRAPP2-1 through the mirror (then GitHub). Idempotent;
    a no-op with T21_MIRROR=off. Returns True when installed."""
    cur = urllib.request.urlopen
    if getattr(cur, "_t21", False):
        return True
    if not base():
        return False
    orig = cur

    def urlopen(url, data=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, *args, **kwargs):
        t21, full, t = False, "", 60
        try:
            isreq = isinstance(url, urllib.request.Request)
            full = url.full_url if isreq else str(url)
            method = url.get_method() if isreq else ("POST" if data is not None else "GET")
            if method == "GET" and data is None and (not isreq or url.data is None):
                t = timeout if isinstance(timeout, (int, float)) else 60
                lst = _listing(full, orig, t)
                if lst is not None:
                    return lst
                t21 = handles(full)
        except Exception:
            t21 = False
        if not t21:
            return orig(url, data, timeout, *args, **kwargs)
        STATS["files"] += 1
        held = not allowed(full)                                 # the history guard: GitHub only, as before z211
        if held:
            STATS["held"] += 1
        else:
            try:
                r = _from_mirror(full, url, orig, t)
            except Exception:
                r = None
            if r is not None:
                return r
        try:
            r = orig(url, data, timeout, *args, **kwargs)        # GitHub, exactly as before (its error, if any)
        except Exception:
            if not held:
                STATS["missing"] += 1
            raise
        STATS["github"] += 1
        return r

    urlopen._t21 = True
    urlopen._t21_orig = orig
    urllib.request.urlopen = urlopen
    return True


def uninstall():
    """Tests: put the previous urlopen back."""
    cur = urllib.request.urlopen
    if getattr(cur, "_t21", False):
        urllib.request.urlopen = cur._t21_orig
