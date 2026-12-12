#!/usr/bin/python3 -I
"""arch-v3-local: on-demand filter for the [arch-v3] pacman repo (no daemon).

systemd socket activation with Accept=yes starts one short-lived instance per pacman
connection (fd 3); it answers one HTTP request and exits.

GET /arch-v3.db, /arch-v3.files
    Downloads the signed arch-v3 db from GitHub, verifies it with gpgv against the
    pinned repo key, and serves only packages that are exact v3 rebuilds of the
    *current* Arch version (fresh core/extra db from the Arch mirror) and that no
    CachyOS repo ships. Stale builds are therefore never offered: pacman falls back
    to the next repo ([core]/[extra]). On any error an empty db is served (same
    fallback, never a stale db). Build demand is handled outside this program: the
    user unit arch-v3-request-builds.path runs update-list.sh when pacman stores the db.
GET /<package file>[.sig]
    302 redirect to the GitHub release asset, only for file names in the db served
    last. pacman verifies every package signature with its keyring.
Everything else: 404. Only constant https upstreams; no secrets in this file.
"""
import base64
import email.utils
import http.server
import io
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO = "arch-v3"
GH = "https://github.com/Teynz/arch-v3-repo/releases/download/repo/"
ARCH = "https://geo.mirror.pkgbuild.com/{0}/os/x86_64/{0}.db"   # Arch's CDN (Arch dbs are unsigned)
FPR = "961B79D8618A4C989D5296C9991A2D2746959E13"                 # arch-v3-repo signing key
KEY = Path(__file__).resolve().with_name("arch-v3-repo.asc")
SYNC = Path("/var/lib/pacman/sync")
CACHE = Path(os.environ.get("CACHE_DIRECTORY") or tempfile.mkdtemp(prefix="arch-v3-local-"))
SERVED = CACHE / "served.json"   # package file names of the db served last (redirect allow-list)
TIMEOUT = 30
MAX_DOWNLOAD = 64 << 20        # compressed
MAX_UNPACKED = 512 << 20       # decompressed db contents
MEMBER_RE = re.compile(r"([A-Za-z0-9@._+:-]+)(?:/(desc|files))?/?")   # dir = name-[epoch:]ver-rel
FILE_RE = re.compile(r"/([A-Za-z0-9@._+-]+\.pkg\.tar\.(?:zst|xz|gz)(?:\.sig)?)")


def log(msg):
    print(msg, file=sys.stderr, flush=True)


class HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise urllib.error.URLError(f"refusing non-https redirect to {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# no ProxyHandler (ignores proxy env), no file:/ftp: handlers; TLS with system CAs and hostname check
_opener = urllib.request.OpenerDirector()
for _h in (urllib.request.HTTPSHandler(context=ssl.create_default_context()), HttpsOnlyRedirects(),
           urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor()):
    _opener.add_handler(_h)


def fetch(url, cache=None):
    """GET an https URL (size-limited). cache: file name in CACHE, revalidated with If-Modified-Since."""
    assert url.startswith("https://")
    req = urllib.request.Request(url, headers={"User-Agent": "arch-v3-local"})
    cpath = CACHE / cache if cache else None
    if cpath and cpath.is_file():
        req.add_header("If-Modified-Since", email.utils.formatdate(cpath.stat().st_mtime, usegmt=True))
    try:
        with _opener.open(req, timeout=TIMEOUT) as r:
            data = r.read(MAX_DOWNLOAD + 1)
            lm = r.headers.get("Last-Modified")
    except urllib.error.HTTPError as e:
        if e.code == 304 and cpath:
            return cpath.read_bytes()
        raise
    if len(data) > MAX_DOWNLOAD:
        raise ValueError(f"{url}: larger than {MAX_DOWNLOAD} bytes")
    if cpath:
        tmp = cpath.with_name(f".{cache}.{os.getpid()}")
        tmp.write_bytes(data)
        mtime = email.utils.parsedate_to_datetime(lm).timestamp() if lm else time.time()
        os.utime(tmp, (mtime, mtime))
        os.replace(tmp, cpath)
    return data


def dearmor(text):
    body = text.split("-----BEGIN PGP PUBLIC KEY BLOCK-----", 1)[1].split("-----END PGP PUBLIC KEY BLOCK-----", 1)[0]
    lines = body.strip().splitlines()
    lines = lines[lines.index("") + 1:] if "" in lines else lines     # drop armor headers
    return base64.b64decode("".join(l for l in lines if not l.startswith("=")), validate=True)


def verify(data, sig):
    """True only if sig is a valid detached signature over data by the pinned key."""
    with tempfile.TemporaryDirectory() as d:
        kr, df, sf = Path(d, "kr.gpg"), Path(d, "data"), Path(d, "data.sig")
        kr.write_bytes(dearmor(KEY.read_text()))
        df.write_bytes(data)
        sf.write_bytes(sig)
        r = subprocess.run(["gpgv", "--homedir", d, "--status-fd", "1", "--keyring", str(kr), str(sf), str(df)],
                           capture_output=True, text=True, timeout=TIMEOUT, env={"PATH": "/usr/bin", "HOME": d})
    return r.returncode == 0 and re.search(rf"^\[GNUPG:\] VALIDSIG {FPR} ", r.stdout, re.M) is not None


def read_db(data):
    """pacman db/files tarball -> {dirname: {"desc": {field: [values]}, "members": [(TarInfo, bytes|None)]}}"""
    out, total = {}, 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as t:
        for m in t:
            mm = MEMBER_RE.fullmatch(m.name)
            if not mm or not (m.isdir() or m.isfile()) or (m.isdir() != (mm.group(2) is None)):
                raise ValueError(f"unexpected db member {m.name!r}")
            total += m.size
            if total > MAX_UNPACKED:
                raise ValueError("db too large")
            e = out.setdefault(mm.group(1), {"desc": {}, "members": []})
            f = t.extractfile(m) if m.isfile() else None
            content = f.read() if f else None
            e["members"].append((m, content))
            if mm.group(2) == "desc":
                key = None
                for line in (content or b"").decode().splitlines():
                    if line.startswith("%") and line.endswith("%"):
                        key = line.strip("%")
                        e["desc"][key] = []
                    elif line and key:
                        e["desc"][key].append(line)
    return out


def field(entry, key):
    v = entry["desc"].get(key)
    return v[0] if v else None


def versions(path):
    """{pkgname: version} of a db file; parsed result cached in CACHE per (path, size, mtime)."""
    st = path.stat()
    key = [str(path), st.st_size, st.st_mtime_ns]
    cfile = CACHE / f"versions-{path.name}.json"
    try:
        c = json.loads(cfile.read_text())
        if c["key"] == key:
            return c["v"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    v = {field(e, "NAME"): field(e, "VERSION") for e in read_db(path.read_bytes()).values() if field(e, "NAME")}
    tmp = cfile.with_name(f".{cfile.name}.{os.getpid()}")
    tmp.write_text(json.dumps({"key": key, "v": v}))
    os.replace(tmp, cfile)
    return v


def local_db(name):
    p = SYNC / f"{name}.db"
    return versions(p) if p.is_file() else {}


def v3_version(arch_version):
    """Version build.sh gives our rebuild: pkgrel N -> N.1, N.M -> N.(M+1)."""
    m = re.fullmatch(r"(.+)-(\d+)(?:\.(\d+))?", arch_version)
    if not m:
        return None
    rel = f"{m[2]}.{int(m[3]) + 1}" if m[3] else f"{m[2]}.1"
    return f"{m[1]}-{rel}"


def vercmp(a, b):
    return int(subprocess.run(["vercmp", a, b], capture_output=True, text=True, timeout=TIMEOUT,
                              check=True, env={"PATH": "/usr/bin"}).stdout)


def upstream(kind):
    """Verified arch-v3 db (kind 'db' or 'files') from GitHub."""
    data = fetch(GH + f"{REPO}.{kind}")
    if not verify(data, fetch(GH + f"{REPO}.{kind}.sig")):
        raise ValueError(f"{REPO}.{kind}: signature invalid or not by {FPR}")
    return read_db(data)


def keep_set(v3db):
    """dirnames of entries that are current v3 rebuilds of Arch packages CachyOS does not ship."""
    arch = {}
    for r in ("core", "extra"):
        fetch(ARCH.format(r), cache=f"arch-{r}.db")
        arch.update(versions(CACHE / f"arch-{r}.db"))
    local = {**local_db("core"), **local_db("extra")}            # what pacman synced last time
    cachy = set()
    for p in SYNC.glob("cachyos*.db"):                             # verified by pacman (signed dbs)
        cachy |= versions(p).keys()
    keep = set()
    for d, e in v3db.items():
        name, ver = field(e, "NAME"), field(e, "VERSION")
        av = arch.get(name)
        if not name or not av or name in cachy or ver != v3_version(av):
            continue
        lv = local.get(name)
        if lv and lv != av and vercmp(lv, av) > 0:   # pacman's mirror is ahead of ours: not sure, skip
            continue
        keep.add(d)
    return keep


def build(kind):
    """Filtered db as .tar.gz bytes; empty db on any error (pacman then falls back to Arch)."""
    buf = io.BytesIO()
    try:
        v3db = upstream("db")
        keep = keep_set(v3db)
        src = v3db if kind == "db" else upstream("files")
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            for d in sorted(keep & src.keys()):
                for m, content in src[d]["members"]:
                    t.addfile(m, io.BytesIO(content) if content is not None else None)
        if kind == "db":
            write_served(sorted(field(v3db[d], "FILENAME") for d in keep if field(v3db[d], "FILENAME")))
        log(f"{REPO}.{kind}: serving {len(keep & src.keys())} of {len(src)} packages")
    except Exception as ex:     # fail safe: never a stale db
        log(f"{REPO}.{kind}: ERROR {type(ex).__name__}: {ex} - serving an empty db")
        if kind == "db":
            write_served([])
        buf = io.BytesIO()
        tarfile.open(fileobj=buf, mode="w:gz").close()
    return buf.getvalue()


def write_served(names):
    tmp = SERVED.with_name(f".{SERVED.name}.{os.getpid()}")
    tmp.write_text(json.dumps(names))
    os.replace(tmp, SERVED)


def served():
    try:
        return set(json.loads(SERVED.read_text()))
    except (OSError, ValueError):
        return set()


class Handler(http.server.BaseHTTPRequestHandler):
    server_version, sys_version = "arch-v3-local", ""
    timeout = TIMEOUT

    def do_HEAD(self):
        self.do_GET(head=True)

    def do_GET(self, head=False):
        path = urllib.parse.urlsplit(self.path).path
        if path in (f"/{REPO}.db", f"/{REPO}.files"):
            kind = path.rsplit(".", 1)[1]
            body = build(kind)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head:
                self.wfile.write(body)
            return
        m = FILE_RE.fullmatch(path)
        if m:
            f = m[1]
            if (f[:-4] if f.endswith(".sig") else f) in served():
                self.send_response(302)
                self.send_header("Location", GH + urllib.parse.quote(f))
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        self.send_error(404)

    def log_message(self, format, *args):  # noqa: A002 (base class signature)
        log(f"{self.address_string()} {format % args}")


def main():
    if os.environ.get("LISTEN_FDS") != "1" or os.environ.get("LISTEN_PID") != str(os.getpid()):
        sys.exit("start via arch-v3-local.socket (Accept=yes); no standalone server mode")
    conn = socket.socket(fileno=3)
    peer = conn.getpeername()
    if peer[0] not in ("127.0.0.1", "::1"):
        conn.close()
        sys.exit(f"refusing non-loopback peer {peer[0]}")
    Handler(conn, peer, None)  # type: ignore[arg-type]  # one request, no server object needed
    conn.close()


if __name__ == "__main__":
    main()
