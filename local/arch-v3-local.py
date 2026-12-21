#!/usr/bin/python3 -I
"""arch-v3-local: on-demand filter for the [arch-v3] pacman repo (no daemon).

systemd socket activation with Accept=yes starts one short-lived instance per pacman
connection (fd 3); it answers one HTTP request and exits.

GET /arch-v3.db, /arch-v3.files
    Downloads the signed arch-v3 db from GitHub, verifies it with gpgv against the
    pinned repo key, and serves only pkgbases that no CachyOS repo ships and that are
    either exact v3 rebuilds of the current Arch version or lag <= 7 days behind
    official Arch per the signed, fresh state.txt. Stale (> 7 d), CachyOS-shipped,
    or unverified builds are omitted so pacman uses CachyOS or official [core]/[extra].
    On any db/signature/fetch error an empty db is served (fail safe). Build demand is
    handled outside this program: arch-v3-request-builds.path runs update-list.sh.
GET /<package file>[.sig]
    302 redirect to the GitHub release asset, only for file names in the TTL-aged
    allow-list of recently served dbs. pacman verifies every package signature.
Everything else: 404. Only constant https upstreams; no secrets in this file.
"""
import base64
import email.utils
import fcntl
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

try:
    import compression.zstd as _stdlib_zstd  # Python 3.14+ (PEP 784)
except ImportError:
    _stdlib_zstd = None

REPO = "arch-v3"
GH = "https://github.com/Teynz/arch-v3-repo/releases/download/repo/"
ARCH = "https://geo.mirror.pkgbuild.com/{0}/os/x86_64/{0}.db"   # Arch's CDN (Arch dbs are unsigned)
FPR = "961B79D8618A4C989D5296C9991A2D2746959E13"                 # arch-v3-repo signing key
KEY = Path(__file__).resolve().with_name("arch-v3-repo.asc")
SYNC = Path("/var/lib/pacman/sync")
CACHYOS_REPOS = ("cachyos-v3", "cachyos-core-v3", "cachyos-extra-v3", "cachyos")
CACHE = Path(os.environ["CACHE_DIRECTORY"]) if os.environ.get("CACHE_DIRECTORY") else None
TIMEOUT = 30
MAX_DOWNLOAD = 64 << 20        # compressed
MAX_UNPACKED = 128 << 20       # decompressed db contents (well under MemoryMax=1G)
MAX_TAR_BYTES = MAX_UNPACKED + (64 << 20)   # cap decompressed tar stream in zstd(1) fallback
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
MAX_LAG = 7 * 86400            # 7-day maximum lag behind official Arch
MAX_FUTURE_SKEW = 300          # 5-minute clock skew tolerance on signed timestamps
SERVED_TTL = 24 * 3600         # keep redirect allow-list entries for 24 h
MEMBER_RE = re.compile(r"([A-Za-z0-9@_+][A-Za-z0-9@._+~:-]*)(?:/(desc|files))?/?")   # dir = name-[epoch:]ver-rel
FILE_RE = re.compile(r"/([A-Za-z0-9@_+][A-Za-z0-9@._+~-]*\.pkg\.tar\.(?:zst|xz|gz)(?:\.sig)?)")
TIMEOUT_RE = re.compile(r"# timeout ([A-Za-z0-9@_][A-Za-z0-9@._+-]*) ([0-9]+) ([0-9]+) ([0-9]+)")
DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _cache_dir():
    global CACHE
    if CACHE is None:
        CACHE = Path(tempfile.mkdtemp(prefix="arch-v3-local-"))
    return CACHE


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


def _parse_http_date(val):
    if not val:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if dt is None or dt.tzinfo is None:
        return None
    return dt.timestamp()


def fetch(url, cache=None):
    """GET an https URL (size-limited). cache: file name in CACHE, revalidated with If-Modified-Since."""
    assert url.startswith("https://")
    req = urllib.request.Request(url, headers={"User-Agent": "arch-v3-local"})
    cpath = _cache_dir() / cache if cache else None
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
        mtime = _parse_http_date(lm)
        if mtime is not None:
            tmp = cpath.with_name(f".{cache}.{os.getpid()}")
            tmp.write_bytes(data)
            os.utime(tmp, (mtime, mtime))
            os.replace(tmp, cpath)
        else:
            cpath.unlink(missing_ok=True)
    return data


def dearmor(text):
    body = text.split("-----BEGIN PGP PUBLIC KEY BLOCK-----", 1)[1].split("-----END PGP PUBLIC KEY BLOCK-----", 1)[0]
    lines = body.strip().splitlines()
    lines = lines[lines.index("") + 1:] if "" in lines else lines     # drop armor headers
    return base64.b64decode("".join(l for l in lines if not l.startswith("=")), validate=True)


def _validsig_matches(stdout, fpr):
    for line in stdout.splitlines():
        parts = line.split()
        # [GNUPG:] VALIDSIG <sig_fpr> <date> <ts> <exp> <ver> <res> <pk_algo> <hash_algo> <class> [<primary_fpr>]
        if len(parts) >= 3 and parts[0] == "[GNUPG:]" and parts[1] == "VALIDSIG":
            if parts[2] == fpr or (len(parts) >= 12 and parts[11] == fpr):
                return True
    return False


def verify(data, sig):
    """True only if sig is a valid detached signature over data by the pinned key."""
    with tempfile.TemporaryDirectory() as d:
        kr, df, sf = Path(d, "kr.gpg"), Path(d, "data"), Path(d, "data.sig")
        kr.write_bytes(dearmor(KEY.read_text()))
        df.write_bytes(data)
        sf.write_bytes(sig)
        r = subprocess.run(["gpgv", "--homedir", d, "--status-fd", "1", "--keyring", str(kr), str(sf), str(df)],
                           capture_output=True, text=True, timeout=TIMEOUT, env={"PATH": "/usr/bin", "HOME": d})
    return r.returncode == 0 and _validsig_matches(r.stdout, FPR)


def _decompress_zstd(data):
    """Fallback zstd decompression via zstd(1) when stdlib tarfile lacks zstd (Python < 3.14)."""
    with tempfile.TemporaryDirectory() as d:
        src = Path(d, "db.zst")
        src.write_bytes(data)
        proc = subprocess.Popen(
            ["zstd", "-d", "-q", "-c", "--", str(src)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={"PATH": "/usr/bin:/bin", "HOME": d},
        )
        chunks = []
        total = 0
        deadline = time.monotonic() + TIMEOUT
        try:
            assert proc.stdout is not None and proc.stderr is not None
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_TAR_BYTES:
                    raise ValueError("db too large")
                if time.monotonic() > deadline:
                    raise TimeoutError("zstd decompression timed out")
                chunks.append(chunk)
            err = proc.stderr.read(4096)
            rc = proc.wait(timeout=max(0.1, deadline - time.monotonic()))
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        finally:
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()
        if rc != 0:
            raise tarfile.ReadError(f"zstd failed ({rc}): {err.decode('utf-8', 'replace').strip()}")
        return b"".join(chunks)


def read_db(data):
    """pacman db/files tarball -> {dirname: {"desc": {field: [values]}, "members": [(TarInfo, bytes|None)]}}"""
    out, total = {}, 0
    try:
        cm = tarfile.open(fileobj=io.BytesIO(data), mode="r:*")
    except tarfile.ReadError:
        if (_stdlib_zstd is not None and "zst" in tarfile.TarFile.OPEN_METH) or not data.startswith(ZSTD_MAGIC):
            raise
        cm = tarfile.open(fileobj=io.BytesIO(_decompress_zstd(data)), mode="r:")
    with cm as t:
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


def _entries_from_bytes(data):
    e = {}
    for entry in read_db(data).values():
        name = field(entry, "NAME")
        ver = field(entry, "VERSION")
        if name and ver:
            e[name] = (ver, field(entry, "BASE") or name)
    return e


def db_entries(path):
    """{pkgname: (version, pkgbase)} of a db file; parsed result cached in CACHE per (path, size, mtime)."""
    st = path.stat()
    key = [str(path), st.st_size, st.st_mtime_ns]
    cfile = _cache_dir() / f"entries-{path.name}.json"
    try:
        c = json.loads(cfile.read_text())
        if c["key"] == key:
            return {k: (v[0], v[1]) for k, v in c["e"].items()}
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        pass
    parsed = _entries_from_bytes(path.read_bytes())
    e = {k: [v[0], v[1]] for k, v in parsed.items()}
    tmp = cfile.with_name(f".{cfile.name}.{os.getpid()}")
    tmp.write_text(json.dumps({"key": key, "e": e}))
    os.replace(tmp, cfile)
    return parsed


def local_db(name):
    p = SYNC / f"{name}.db"
    return {k: v[0] for k, v in db_entries(p).items()} if p.is_file() else {}


def v3_version(arch_version):
    """Version build.sh gives our rebuild: pkgrel N -> N.0, N.M -> N.(M+1)."""
    m = re.fullmatch(r"(.+)-(\d+)(?:\.(\d+))?", arch_version)
    if not m:
        return None
    rel = f"{m[2]}.{int(m[3]) + 1}" if m[3] is not None else f"{m[2]}.0"
    return f"{m[1]}-{rel}"


def valid_v3_versions(arch_version):
    """Allowed v3 rebuild versions: N -> N.0 (plus legacy N.1 transition), N.M -> N.(M+1)."""
    m = re.fullmatch(r"(.+)-(\d+)(?:\.(\d+))?", arch_version)
    if not m:
        return ()
    if m[3] is not None:
        return (f"{m[1]}-{m[2]}.{int(m[3]) + 1}",)
    return (f"{m[1]}-{m[2]}.0", f"{m[1]}-{m[2]}.1")


def _parse_evr(evr):
    i, n = 0, len(evr)
    while i < n and "0" <= evr[i] <= "9":
        i += 1
    if i < n and evr[i] == ":":
        epoch = evr[:i] or "0"
        rest = evr[i + 1:]
    else:
        epoch = "0"
        rest = evr
    dash = rest.rfind("-")
    if dash != -1:
        return epoch, rest[:dash], rest[dash + 1:]
    return epoch, rest, None


def _is_ascii_digit(ch):
    return "0" <= ch <= "9"


def _is_ascii_alpha(ch):
    return ("a" <= ch <= "z") or ("A" <= ch <= "Z")


def _is_ascii_alnum(ch):
    return _is_ascii_digit(ch) or _is_ascii_alpha(ch)


def _rpmvercmp(a, b):
    if a == b:
        return 0
    i1 = p1 = 0
    i2 = p2 = 0
    n1, n2 = len(a), len(b)
    while i1 < n1 and i2 < n2:
        while i1 < n1 and not _is_ascii_alnum(a[i1]):
            i1 += 1
        while i2 < n2 and not _is_ascii_alnum(b[i2]):
            i2 += 1
        if i1 >= n1 or i2 >= n2:
            break
        if (i1 - p1) != (i2 - p2):
            return -1 if (i1 - p1) < (i2 - p2) else 1
        p1, p2 = i1, i2
        if _is_ascii_digit(a[p1]):
            while p1 < n1 and _is_ascii_digit(a[p1]):
                p1 += 1
            while p2 < n2 and _is_ascii_digit(b[p2]):
                p2 += 1
            isnum = True
        else:
            while p1 < n1 and _is_ascii_alpha(a[p1]):
                p1 += 1
            while p2 < n2 and _is_ascii_alpha(b[p2]):
                p2 += 1
            isnum = False
        if i1 == p1:
            return -1
        if i2 == p2:
            return 1 if isnum else -1
        s1, s2 = a[i1:p1], b[i2:p2]
        if isnum:
            s1 = s1.lstrip("0")
            s2 = s2.lstrip("0")
            if len(s1) != len(s2):
                return 1 if len(s1) > len(s2) else -1
        if s1 != s2:
            return -1 if s1 < s2 else 1
        i1, i2 = p1, p2
    if i1 >= n1 and i2 >= n2:
        return 0
    rem1_alpha = i1 < n1 and _is_ascii_alpha(a[i1])
    rem2_alpha = i2 < n2 and _is_ascii_alpha(b[i2])
    if (i1 >= n1 and not rem2_alpha) or rem1_alpha:
        return -1
    return 1


def vercmp(a, b):
    """Exact libalpm alpm_pkg_vercmp semantics (epoch:pkgver-pkgrel)."""
    if a == b:
        return 0
    e1, v1, r1 = _parse_evr(a)
    e2, v2, r2 = _parse_evr(b)
    rc = _rpmvercmp(e1, e2)
    if rc != 0:
        return rc
    rc = _rpmvercmp(v1, v2)
    if rc != 0:
        return rc
    if r1 is not None and r2 is not None:
        return _rpmvercmp(r1, r2)
    return 0


def parse_state(text, now):
    """Parse signed state.txt. Returns {'generated': int, 'outdated': {base: (ver, since)}, 'timeouts': {base: until}} or None."""
    generated = None
    outdated = {}
    timeouts = {}
    seen_timeout = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line == "# generated" or line.startswith("# generated "):
            parts = line.split()
            if generated is not None or len(parts) != 3 or not (parts[2].isascii() and parts[2].isdigit()):
                return None
            generated = int(parts[2])
            continue
        if line == "# timeout" or line.startswith("# timeout "):
            m = TIMEOUT_RE.fullmatch(line)
            if not m:
                return None
            tbase = m.group(1)
            if tbase in seen_timeout:
                return None
            seen_timeout.add(tbase)
            until = int(m.group(4))
            if until > 0:
                timeouts[tbase] = until
            continue
        if line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 3 or parts[2] not in ("ok", "failed"):
            return None
        base, ver, status = parts[0], parts[1], parts[2]
        if status == "ok":
            if len(parts) == 4:
                if parts[3] == "checked":
                    pass
                elif parts[3].isascii() and parts[3].isdigit():
                    outdated[base] = (ver, int(parts[3]))
                else:
                    return None
            elif len(parts) == 5:
                if not (parts[3].isascii() and parts[3].isdigit()) or parts[4] != "checked":
                    return None
                outdated[base] = (ver, int(parts[3]))
            elif len(parts) != 3:
                return None
        elif len(parts) == 4:
            if not DATE_RE.fullmatch(parts[3]):
                return None
        elif len(parts) != 3:
            return None
    if generated is None:
        return None
    if now - generated > MAX_LAG or generated - now > MAX_FUTURE_SKEW:
        return None
    return {"generated": generated, "outdated": outdated, "timeouts": timeouts}


def upstream(kind):
    """Verified arch-v3 db (kind 'db' or 'files') from GitHub."""
    data = fetch(GH + f"{REPO}.{kind}")
    if not verify(data, fetch(GH + f"{REPO}.{kind}.sig")):
        raise ValueError(f"{REPO}.{kind}: signature invalid or not by {FPR}")
    return read_db(data)


def upstream_state(now):
    """Verified, fresh state.txt from GitHub, or None (fall back to strict exact-match mode)."""
    try:
        data = fetch(GH + "state.txt")
        sig = fetch(GH + "state.txt.sig")
        if not verify(data, sig):
            log(f"state.txt: signature invalid or not by {FPR} - strict mode")
            return None
        st = parse_state(data.decode("utf-8"), now)
        if st is None:
            log("state.txt: missing/stale/invalid timestamp or format - strict mode")
        return st
    except Exception as ex:
        log(f"state.txt: ERROR {type(ex).__name__}: {ex} - strict mode")
        return None


def keep_set(v3db, now=None):
    """dirnames of entries allowed by Rules 1-3 (pkgbase-atomic, fail-safe)."""
    if now is None:
        now = time.time()
    arch_ver = {}
    arch_base = {}
    arch_base_names = {}
    for r in ("core", "extra"):
        raw = fetch(ARCH.format(r), cache=f"arch-{r}.db")
        cpath = _cache_dir() / f"arch-{r}.db"
        entries = db_entries(cpath) if cpath.is_file() else _entries_from_bytes(raw)
        if not entries:
            raise ValueError(f"empty Arch {r}.db")
        for name, (ver, base) in entries.items():
            if name not in arch_ver:
                arch_ver[name] = ver
                arch_base[name] = base
                arch_base_names.setdefault(base, set()).add(name)

    local = {**local_db("core"), **local_db("extra")}   # what pacman synced last time

    # Rule 1: require all 4 CachyOS sync dbs (plus any extra cachyos*.db); missing/corrupt fails safe.
    cachy = set()
    seen_cachy = set()
    for r in CACHYOS_REPOS:
        p = SYNC / f"{r}.db"
        if not p.is_file():
            raise FileNotFoundError(f"missing CachyOS sync db: {p}")
        entries = db_entries(p)
        if not entries:
            raise ValueError(f"empty CachyOS sync db: {p}")
        cachy |= entries.keys()
        seen_cachy.add(p.resolve())
    for p in SYNC.glob("cachyos*.db"):
        if p.resolve() not in seen_cachy:
            cachy |= db_entries(p).keys()

    by_base = {}
    for d, e in v3db.items():
        name = field(e, "NAME")
        base = field(e, "BASE") or name or d
        by_base.setdefault(base, []).append((d, e))

    state_loaded = False
    state = None
    keep = set()
    for base, items in by_base.items():
        names = [field(e, "NAME") for _, e in items]
        vers = [field(e, "VERSION") for _, e in items]
        if any(not n for n in names) or any(not v for v in vers):
            continue
        # Rule 1: CachyOS always wins; any subpackage in any CachyOS repo drops the whole pkgbase.
        if (set(names) | arch_base_names.get(base, set())) & cachy:
            continue
        # Pkgbase-atomic: arch-v3 must provide the exact subpackage set Arch ships for this base.
        if base not in arch_base_names or len(names) != len(set(names)) or set(names) != arch_base_names[base]:
            continue
        if not state_loaded:
            state = upstream_state(now)
            state_loaded = True
        if state is not None and state["timeouts"].get(base, 0) > now:
            continue

        all_exact = True
        all_lagged_or_exact = True
        for name, ver in zip(names, vers):
            av = arch_ver.get(name)
            if not av or arch_base.get(name) != base:
                all_exact = all_lagged_or_exact = False
                break
            lv = local.get(name)
            eff_av = lv if (lv and lv != av and vercmp(lv, av) > 0) else av
            if ver in valid_v3_versions(eff_av):
                continue
            all_exact = False
            if vercmp(ver, eff_av) >= 0:
                all_lagged_or_exact = False
                break

        if all_exact:
            keep.update(d for d, _ in items)
            continue

        if not all_lagged_or_exact:
            continue
        if state is None:
            continue

        info = state["outdated"].get(base)
        if info is None:
            continue
        ok_ver, outdated_since = info
        exp_ok_v3s = valid_v3_versions(ok_ver)
        if not exp_ok_v3s:
            continue
        if base in names:
            if vers[names.index(base)] not in exp_ok_v3s:
                continue
        elif not any(v in exp_ok_v3s for v in vers):
            continue
        if outdated_since - now > MAX_FUTURE_SKEW:
            continue
        if now - outdated_since <= MAX_LAG:
            keep.update(d for d, _ in items)

    return keep


def build(kind, record_served=True, now=None):
    """Filtered db as .tar.gz bytes; empty db on any error (pacman then falls back to Arch)."""
    buf = io.BytesIO()
    try:
        v3db = upstream("db")
        keep = keep_set(v3db, now=now)
        src = v3db if kind == "db" else upstream("files")
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            for d in sorted(keep & src.keys()):
                for m, content in src[d]["members"]:
                    t.addfile(m, io.BytesIO(content) if content is not None else None)
        if kind == "db" and record_served:
            write_served(sorted(field(v3db[d], "FILENAME") for d in keep if field(v3db[d], "FILENAME")), now=now)
        log(f"{REPO}.{kind}: serving {len(keep & src.keys())} of {len(src)} packages")
    except Exception as ex:     # fail safe: never a stale db; do not wipe served allow-list
        log(f"{REPO}.{kind}: ERROR {type(ex).__name__}: {ex} - serving an empty db")
        buf = io.BytesIO()
        tarfile.open(fileobj=buf, mode="w:gz").close()
    return buf.getvalue()


def _served_file():
    return _cache_dir() / "served.json"


def _load_served_map(now):
    try:
        raw = json.loads(_served_file().read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as ex:
        log(f"served.json: ERROR {type(ex).__name__}: {ex}")
        return {}
    if isinstance(raw, dict):
        return {k: float(v) for k, v in raw.items()
                if isinstance(k, str) and isinstance(v, (int, float)) and v >= now}
    if isinstance(raw, list):
        return {k: now + SERVED_TTL for k in raw if isinstance(k, str)}
    return {}


def write_served(names, now=None):
    """Merge served package filenames into a TTL-aged allow-list (never wipes active downloads)."""
    if now is None:
        now = time.time()
    sf = _served_file()
    lock_path = sf.with_name(f".{sf.name}.lock")
    with lock_path.open("a+b") as lock_f:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        try:
            cur = _load_served_map(now)
            exp = now + SERVED_TTL
            for n in names:
                cur[n] = exp
            fd, tmp_name = tempfile.mkstemp(prefix=f".{sf.name}.", dir=str(sf.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as tf:
                    json.dump(cur, tf, sort_keys=True)
                os.replace(tmp_name, sf)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        finally:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)


def served(now=None):
    if now is None:
        now = time.time()
    return set(_load_served_map(now).keys())


class Handler(http.server.BaseHTTPRequestHandler):
    server_version, sys_version = "arch-v3-local", ""
    timeout = TIMEOUT

    def do_HEAD(self):
        self.do_GET(head=True)

    def do_GET(self, head=False):
        path = urllib.parse.urlsplit(self.path).path
        if path in (f"/{REPO}.db", f"/{REPO}.files"):
            kind = path.rsplit(".", 1)[1]
            body = build(kind, record_served=not head)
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
