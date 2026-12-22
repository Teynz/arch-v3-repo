"""Offline unittest suite for arch-v3-local, plan.sh, build.sh, and publish.sh.

Runnable offline with no external dependencies, network, systemd, or /etc access:
    python3 -I -m unittest
"""
import datetime
import email.utils
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
LOCAL_PY = REPO_ROOT / "local" / "arch-v3-local.py"
PLAN_SH = REPO_ROOT / "plan.sh"
BUILD_SH = REPO_ROOT / "build.sh"
PUBLISH_SH = REPO_ROOT / "publish.sh"
UPDATE_LIST_SH = REPO_ROOT / "update-list.sh"
BUILDOPTS_CONF = REPO_ROOT / "buildopts.conf"
SEVEN_DAYS = 7 * 86400
THREE_WEEKS = 21 * 86400
MOCK_FPR = "961B79D8618A4C989D5296C9991A2D2746959E13"


def utc_epoch(year, month, day, hour=0, minute=0, second=0):
    return int(datetime.datetime(year, month, day, hour, minute, second, tzinfo=datetime.timezone.utc).timestamp())


def load_local_module():
    spec = importlib.util.spec_from_file_location("arch_v3_local", LOCAL_PY)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def zstd_wrap_raw(raw_bytes):
    """Wrap raw bytes in a minimal RFC 8878 zstd frame using Raw_Block(s)."""
    out = bytearray(b"\x28\xb5\x2f\xfd\x00\x40")
    if not raw_bytes:
        out.extend((1).to_bytes(3, "little"))
        return bytes(out)
    step = 65536
    for off in range(0, len(raw_bytes), step):
        chunk = raw_bytes[off:off + step]
        last = 1 if off + step >= len(raw_bytes) else 0
        out.extend(((len(chunk) << 3) | last).to_bytes(3, "little"))
        out.extend(chunk)
    return bytes(out)


def make_db_tar(entries, include_files=False, compress="gz"):
    """Build a .tar.gz or .tar.zst pacman db/files tarball in memory."""
    buf = io.BytesIO()
    if compress == "gz":
        mode = "w:gz"
    elif compress == "zst":
        mode = "w:"
    else:
        raise ValueError(f"unsupported compress={compress!r}")
    with tarfile.open(fileobj=buf, mode=mode) as t:
        for ent in entries:
            name = ent["name"]
            ver = ent["ver"]
            base = ent.get("base", name)
            filename = ent.get("filename", f"{name}-{ver.replace(':', '.')}-x86_64.pkg.tar.zst")
            dname = f"{name}-{ver}"
            di = tarfile.TarInfo(dname)
            di.type = tarfile.DIRTYPE
            di.mode = 0o755
            t.addfile(di)

            lines = []
            if filename is not None:
                lines.extend(["%FILENAME%", filename, ""])
            lines.extend(["%NAME%", name, ""])
            if base is not None:
                lines.extend(["%BASE%", base, ""])
            lines.extend(["%VERSION%", ver, ""])
            desc_bytes = ("\n".join(lines) + "\n").encode("utf-8")
            fi = tarfile.TarInfo(f"{dname}/desc")
            fi.size = len(desc_bytes)
            fi.mode = 0o644
            t.addfile(fi, io.BytesIO(desc_bytes))

            if include_files:
                flines = ["%FILES%"] + list(ent.get("files", [f"usr/bin/{name}"])) + [""]
                files_bytes = ("\n".join(flines) + "\n").encode("utf-8")
                ffi = tarfile.TarInfo(f"{dname}/files")
                ffi.size = len(files_bytes)
                ffi.mode = 0o644
                t.addfile(ffi, io.BytesIO(files_bytes))
    raw = buf.getvalue()
    return zstd_wrap_raw(raw) if compress == "zst" else raw


def make_pkg_tar(pkgname, pkgbase, pkgver, buildenv=("!distcc", "color", "!ccache", "check", "!sign")):
    """Build a minimal .tar.gz package containing .PKGINFO and .BUILDINFO."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        body = f"pkgname = {pkgname}\npkgbase = {pkgbase}\npkgver = {pkgver}\n".encode("utf-8")
        ti = tarfile.TarInfo(".PKGINFO")
        ti.size = len(body)
        ti.mode = 0o644
        t.addfile(ti, io.BytesIO(body))
        if buildenv is not None:
            bi_lines = [
                "format = 2",
                f"pkgname = {pkgname}",
                f"pkgbase = {pkgbase}",
                f"pkgver = {pkgver}",
            ] + [f"buildenv = {e}" for e in buildenv]
            bi_body = ("\n".join(bi_lines) + "\n").encode("utf-8")
            bi = tarfile.TarInfo(".BUILDINFO")
            bi.size = len(bi_body)
            bi.mode = 0o644
            t.addfile(bi, io.BytesIO(bi_body))
    return buf.getvalue()


def make_raw_pkg_tar(members):
    """Build a .tar.gz package archive with explicit (name, bytes) members (allows duplicates)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for member_name, body in members:
            ti = tarfile.TarInfo(member_name)
            ti.size = len(body)
            ti.mode = 0o644
            t.addfile(ti, io.BytesIO(body))
    return buf.getvalue()


def db_pkg_names(db_bytes):
    """Extract sorted %NAME% list from a pacman db tarball."""
    names = []
    with tarfile.open(fileobj=io.BytesIO(db_bytes), mode="r:*") as t:
        for m in t:
            if m.isfile() and m.name.endswith("/desc"):
                f = t.extractfile(m)
                assert f is not None
                lines = f.read().decode("utf-8").splitlines()
                for i, ln in enumerate(lines):
                    if ln == "%NAME%" and i + 1 < len(lines):
                        names.append(lines[i + 1])
                        break
    return sorted(names)


def mock_sig(data):
    return f"MOCKSIG:{hashlib.sha256(data).hexdigest()}\n".encode("utf-8")


def send_http_request(mod, method, path):
    """Invoke arch-v3-local Handler over an in-memory AF_UNIX socketpair (no network/systemd)."""
    client_sock, server_sock = socket.socketpair()
    exc_holder = []

    def run_handler():
        try:
            mod.Handler(server_sock, ("127.0.0.1", 12345), None)
        except Exception as ex:
            exc_holder.append(ex)
        finally:
            server_sock.close()

    thread = threading.Thread(target=run_handler, daemon=True)
    thread.start()
    try:
        req = f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode("ascii")
        client_sock.sendall(req)
        client_sock.shutdown(socket.SHUT_WR)
        chunks = []
        while True:
            chunk = client_sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        client_sock.close()
        thread.join(timeout=5)
    if exc_holder:
        raise exc_holder[0]
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("iso-8859-1").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    headers = {}
    for ln in lines[1:]:
        k, _, v = ln.partition(":")
        headers[k.strip().lower()] = v.strip()
    return status, headers, body


def write_py_shim(bin_dir, name, code):
    py_path = bin_dir / f"_{name}.py"
    py_path.write_text(code, encoding="utf-8")
    sh_path = bin_dir / name
    sh_path.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -I {shlex.quote(str(py_path))} \"$@\"\n",
        encoding="utf-8",
    )
    os.chmod(sh_path, 0o755)


JQ_SHIM_CODE = r'''
import json, sys

args = sys.argv[1:]
kv = {}
raw_in = False
slurp = False
compact = False
raw_out = False
expr = None
i = 0
while i < len(args):
    a = args[i]
    if a == "--arg":
        kv[args[i + 1]] = args[i + 2]
        i += 3
        continue
    if a.startswith("-") and len(a) > 1:
        for ch in a[1:]:
            if ch == "R":
                raw_in = True
            elif ch == "s":
                slurp = True
            elif ch == "c":
                compact = True
            elif ch == "r":
                raw_out = True
            elif ch == "n":
                pass
        i += 1
        continue
    expr = a
    i += 1

def dump_json(obj):
    if compact:
        print(json.dumps(obj, separators=(",", ":")))
    else:
        print(json.dumps(obj))

if expr == '{base:$b, ver:$v, tag:($v | gsub(":"; "-"))}':
    dump_json({"base": kv["b"], "ver": kv["v"], "tag": kv["v"].replace(":", "-")})
elif expr == "." and slurp:
    items = [json.loads(line) for line in sys.stdin if line.strip()]
    dump_json(items)
elif expr == 'split("\\n") | map(select(length > 0)) | unique':
    items = sorted({line for line in sys.stdin.read().split("\n") if line})
    dump_json(items)
elif expr == 'split("\\n") | map(select(length > 0) | split("\\t") | {key: .[0], value: (.[1] | tonumber)}) | from_entries':
    out = {}
    for line in sys.stdin.read().split("\n"):
        if line:
            k, v = line.split("\t", 1)
            out[k] = int(v)
    dump_json(out)
elif expr == 'reduce (split("\\n")[] | select(length > 0) | split("\\t")) as $r ({}; .[$r[0]][$r[1]] = $r[2])':
    out = {}
    for line in sys.stdin.read().split("\n"):
        if line:
            b, pn, pv = line.split("\t", 2)
            out.setdefault(b, {})[pn] = pv
    dump_json(out)
elif expr == ".[]" and raw_out:
    for item in json.loads(sys.stdin.read()):
        print(item)
elif expr == 'to_entries[] | "\\(.key)\\t\\(.value)"' and raw_out:
    for k, v in json.loads(sys.stdin.read()).items():
        print(f"{k}\t{v}")
elif expr == 'to_entries[] | .key as $b | .value | to_entries[] | "\\($b)\\t\\(.key)\\t\\(.value)"' and raw_out:
    for b, pkgs in json.loads(sys.stdin.read()).items():
        if not isinstance(pkgs, dict):
            sys.exit(5)
        for pn, pv in pkgs.items():
            print(f"{b}\t{pn}\t{pv}")
elif expr == '.[] | "\\(.base)\\t\\(.ver)"' and raw_out:
    for item in json.loads(sys.stdin.read()):
        print(f"{item['base']}\t{item['ver']}")
else:
    sys.stderr.write(f"unsupported mock jq expr: {expr!r}\n")
    sys.exit(2)
'''

GH_SHIM_CODE = r'''
import json, os, shutil, sys
from pathlib import Path

rel_dir = Path(os.environ["MOCK_RELEASE_DIR"])
log_path = Path(os.environ["MOCK_GH_LOG"])

def log_ev(obj):
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(obj) + "\n")

raw = sys.argv[1:]
args = []
i = 0
while i < len(raw):
    if raw[i] == "-R":
        i += 2
        continue
    args.append(raw[i])
    i += 1

if len(args) < 2 or args[0] != "release":
    sys.exit(2)
sub = args[1]
if sub == "view":
    if not rel_dir.is_dir():
        sys.exit(1)
    if "--json" in args:
        for p in sorted(rel_dir.iterdir()):
            if p.is_file():
                print(p.name)
    sys.exit(0)
if sub == "create":
    rel_dir.mkdir(parents=True, exist_ok=True)
    log_ev({"op": "create"})
    sys.exit(0)
if sub == "download":
    idx = args.index("-p")
    name = args[idx + 1]
    src = rel_dir / name
    if not src.is_file():
        sys.exit(1)
    shutil.copyfile(src, Path(name))
    sys.exit(0)
if sub == "upload":
    files = [a for a in args[3:] if a != "--clobber"]
    rel_dir.mkdir(parents=True, exist_ok=True)
    uploaded = []
    for f in files:
        p = Path(f)
        shutil.copyfile(p, rel_dir / p.name)
        uploaded.append(p.name)
    log_ev({"op": "upload", "files": uploaded})
    sys.exit(0)
if sub == "delete-asset":
    name = args[3]
    target = rel_dir / name
    if not target.is_file():
        sys.exit(1)
    target.unlink()
    log_ev({"op": "delete", "asset": name})
    sys.exit(0)
sys.exit(2)
'''

GPG_SHIM_CODE = r'''
import hashlib, sys
from pathlib import Path

args = sys.argv[1:]
if "--import" in args:
    data = sys.stdin.read()
    sys.exit(0 if data.strip() else 1)
if "--list-secret-keys" in args:
    print("fpr:::::::::961B79D8618A4C989D5296C9991A2D2746959E13:")
    sys.exit(0)
if "--detach-sign" in args:
    target = Path(args[-1])
    h = hashlib.sha256(target.read_bytes()).hexdigest()
    Path(str(target) + ".sig").write_text(f"MOCKSIG:{h}\n", encoding="utf-8")
    sys.exit(0)
if "--verify" in args:
    sig_p, data_p = Path(args[-2]), Path(args[-1])
    h = hashlib.sha256(data_p.read_bytes()).hexdigest()
    sys.exit(0 if sig_p.read_text(encoding="utf-8").strip() == f"MOCKSIG:{h}" else 1)
sys.exit(2)
'''

REPO_REMOVE_SHIM_CODE = r'''
import io, sys, tarfile
from pathlib import Path

args = sys.argv[1:]
if not args or args[0].startswith("-") or not args[0].endswith(".db.tar.zst"):
    sys.stderr.write(f"ERROR: invalid db path {args[0] if args else ''!r}\n")
    sys.exit(1)
db_path = Path(args[0])
drop = set(args[1:])
files_path = db_path.with_name(db_path.name.replace(".db.", ".files.", 1))

def prune_archive(path):
    if not path.is_file():
        return
    groups = {}
    order = []
    with tarfile.open(path, "r:*") as t:
        for m in t:
            top = m.name.split("/", 1)[0]
            if top not in groups:
                groups[top] = {"name": None, "members": []}
                order.append(top)
            f = t.extractfile(m) if m.isfile() else None
            content = f.read() if f else None
            groups[top]["members"].append((m, content))
            if m.isfile() and m.name.endswith("/desc") and content is not None:
                lines = content.decode("utf-8").splitlines()
                for i, ln in enumerate(lines):
                    if ln == "%NAME%" and i + 1 < len(lines):
                        groups[top]["name"] = lines[i + 1]
                        break
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as out:
        for top in order:
            if groups[top]["name"] in drop:
                continue
            for m, content in groups[top]["members"]:
                out.addfile(m, io.BytesIO(content) if content is not None else None)
    path.write_bytes(buf.getvalue())

prune_archive(db_path)
prune_archive(files_path)
'''

REPO_ADD_SHIM_CODE = r'''
import io, sys, tarfile
from pathlib import Path

args = sys.argv[1:]
if not args or args[0].startswith("-") or not args[0].endswith(".db.tar.zst"):
    sys.stderr.write(f"ERROR: invalid db path {args[0] if args else ''!r}\n")
    sys.exit(1)
db_path = Path(args[0])
pkg_files = [Path(x) for x in args[1:]]
files_path = db_path.with_name(db_path.name.replace(".db.", ".files.", 1))

def load_existing(path):
    by_name = {}
    if not path.is_file():
        return by_name
    groups = {}
    with tarfile.open(path, "r:*") as t:
        for m in t:
            top = m.name.split("/", 1)[0]
            groups.setdefault(top, {"name": None, "members": []})
            f = t.extractfile(m) if m.isfile() else None
            content = f.read() if f else None
            groups[top]["members"].append((m, content))
            if m.isfile() and m.name.endswith("/desc") and content is not None:
                lines = content.decode("utf-8").splitlines()
                for i, ln in enumerate(lines):
                    if ln == "%NAME%" and i + 1 < len(lines):
                        groups[top]["name"] = lines[i + 1]
                        break
    for top, g in groups.items():
        if g["name"]:
            by_name[g["name"]] = (top, g["members"])
    return by_name

db_entries = load_existing(db_path)
files_entries = load_existing(files_path)

for pf in pkg_files:
    with tarfile.open(pf, "r:*") as t:
        f = t.extractfile(".PKGINFO")
        assert f is not None
        info = {}
        for ln in f.read().decode("utf-8").splitlines():
            if " = " in ln:
                k, v = ln.split(" = ", 1)
                info[k] = v
    name, base, ver = info["pkgname"], info["pkgbase"], info["pkgver"]
    dname = f"{name}-{ver}"
    di = tarfile.TarInfo(dname)
    di.type = tarfile.DIRTYPE
    di.mode = 0o755
    desc_bytes = f"%FILENAME%\n{pf.name}\n\n%NAME%\n{name}\n\n%BASE%\n{base}\n\n%VERSION%\n{ver}\n\n".encode("utf-8")
    fi = tarfile.TarInfo(f"{dname}/desc")
    fi.size = len(desc_bytes)
    fi.mode = 0o644
    files_bytes = f"%FILES%\nusr/bin/{name}\n\n".encode("utf-8")
    ffi = tarfile.TarInfo(f"{dname}/files")
    ffi.size = len(files_bytes)
    ffi.mode = 0o644
    db_entries[name] = (dname, [(di, None), (fi, desc_bytes)])
    files_entries[name] = (dname, [(di, None), (fi, desc_bytes), (ffi, files_bytes)])

def save_entries(path, entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as out:
        for name in sorted(entries):
            _, members = entries[name]
            for m, content in members:
                out.addfile(m, io.BytesIO(content) if content is not None else None)
    path.write_bytes(buf.getvalue())

save_entries(db_path, db_entries)
save_entries(files_path, files_entries)
'''

SUDO_SHIM_CODE = r'''
import os, sys

args = sys.argv[1:]
if len(args) >= 2 and args[0] == "-u":
    args = args[2:]
if not args:
    sys.exit(2)
os.execvp(args[0], args)
'''

GIT_SHIM_CODE = r'''
import os, sys
from pathlib import Path

args = sys.argv[1:]
if not args or args[0] != "clone":
    sys.exit(2)
dest = Path(args[-1])
dest.mkdir(parents=True, exist_ok=True)
base = os.environ["MOCK_PKGBASE"]
ver = os.environ.get("MOCK_PKGVER", "1.0")
rel = os.environ.get("MOCK_PKGREL", "1")
(dest / "PKGBUILD").write_text(
    f"pkgname={base}\npkgbase={base}\npkgver={ver}\npkgrel={rel}\n",
    encoding="utf-8",
)
'''

PACMAN_SHIM_CODE = r'''
import json, os, sys
from pathlib import Path

log_path = os.environ.get("MOCK_PACMAN_LOG")
if log_path:
    with Path(log_path).open("a", encoding="utf-8") as f:
        f.write(json.dumps(sys.argv[1:]) + "\n")
'''

MAKEPKG_SHIM_CODE = r'''
import io, json, os, subprocess, sys, tarfile
from pathlib import Path

args = sys.argv[1:]
log_path = os.environ.get("MOCK_MAKEPKG_LOG")
if log_path:
    with Path(log_path).open("a", encoding="utf-8") as f:
        f.write(json.dumps(args) + "\n")

base = os.environ["MOCK_PKGBASE"]
ver = os.environ.get("MOCK_PKGVER", "1.0")
pkgrel = "1.0"
pkgbuild = Path("PKGBUILD")
if pkgbuild.is_file():
    for ln in pkgbuild.read_text(encoding="utf-8").splitlines():
        if ln.startswith("pkgrel="):
            pkgrel = ln.split("=", 1)[1].strip()
            break

if "--printsrcinfo" in args:
    print(f"pkgbase = {base}\n\tpkgver = {ver}\n\tpkgrel = {pkgrel}\n\tdepends = glibc\n\npkgname = {base}")
    sys.exit(0)

if "--verifysource" in args:
    sys.exit(0)

mc = os.environ["MAKEPKG_CONF"]
mcd = os.environ["MAKEPKG_CONF_D"]
res = subprocess.run(
    [
        "bash", "-c",
        'source "$1"; shopt -s nullglob; for f in "$2"/*.conf; do source "$f"; done; printf "%s\\n" "${BUILDENV[@]}"',
        "_", mc, mcd,
    ],
    capture_output=True, text=True, check=True,
)
buildenv = [ln for ln in res.stdout.splitlines() if ln]

if os.environ.get("MOCK_TOUCH_BUILDOPTS_USED") == "1":
    Path(os.environ["BUILD_TMP_DIR"], "buildopts-used").write_text("", encoding="utf-8")

if "--nocheck" in args:
    run_check = False
elif "--check" in args:
    run_check = True
else:
    eff = None
    for e in buildenv:
        if e in ("check", "!check"):
            eff = e
    run_check = (eff == "check")

if run_check and os.environ.get("MOCK_CHECK_FAIL") == "1":
    sys.stderr.write("==> ERROR: A failure occurred in check().\n")
    sys.exit(1)

fullver = f"{ver}-{pkgrel}"
pkg_name = f"{base}-{fullver.replace(':', '.')}-x86_64.pkg.tar.zst"
buf = io.BytesIO()
with tarfile.open(fileobj=buf, mode="w:gz") as t:
    pkginfo = f"pkgname = {base}\npkgbase = {base}\npkgver = {fullver}\n".encode("utf-8")
    ti = tarfile.TarInfo(".PKGINFO")
    ti.size = len(pkginfo)
    ti.mode = 0o644
    t.addfile(ti, io.BytesIO(pkginfo))

    bi_lines = [
        "format = 2",
        f"pkgname = {base}",
        f"pkgbase = {base}",
        f"pkgver = {fullver}",
    ] + [f"buildenv = {e}" for e in buildenv]
    bi = ("\n".join(bi_lines) + "\n").encode("utf-8")
    bti = tarfile.TarInfo(".BUILDINFO")
    bti.size = len(bi)
    bti.mode = 0o644
    t.addfile(bti, io.BytesIO(bi))
Path(pkg_name).write_bytes(buf.getvalue())
'''


UPDATE_PACMAN_SHIM_CODE = r'''
import json, os, sys
from pathlib import Path

cfg = json.loads(Path(os.environ["MOCK_PACMAN_CFG"]).read_text(encoding="utf-8"))
args = sys.argv[1:]
if len(args) >= 2 and args[0] == "--dbpath":
    args = args[2:]

fail_on = cfg.get("fail_on")
if args[:1] == ["-Sl"]:
    repos = args[1:]
    for r in repos:
        for pn, pv in cfg["repos"].get(r, []):
            print(f"{r} {pn} {pv}")
    if fail_on == "Sl_cachy" and any(r.startswith("cachyos") for r in repos):
        sys.exit(1)
    if fail_on == "Sl_arch" and any(r in ("core", "extra") for r in repos):
        sys.exit(1)
    sys.exit(0)
if args == ["-Q"]:
    for pn, pv in cfg["installed"].items():
        print(f"{pn} {pv}")
    sys.exit(1 if fail_on == "Q" else 0)
if len(args) == 2 and args[0] == "-Q":
    pn = args[1]
    if pn not in cfg["installed"]:
        sys.exit(1)
    print(f"{pn} {cfg['installed'][pn]}")
    sys.exit(0)
if args == ["-Qq"]:
    for pn in cfg["installed"]:
        print(pn)
    sys.exit(1 if fail_on == "Qq" else 0)
if args[:1] == ["-Ql"]:
    if fail_on == "Ql_badline":
        print("malformed-line-no-space")
        sys.exit(0)
    for pn in args[1:]:
        for fp in cfg["files"].get(pn, []):
            print(f"{pn} {fp}")
    sys.exit(1 if fail_on == "Ql" else 0)
sys.stderr.write(f"unexpected pacman args: {args!r}\n")
sys.exit(2)
'''

UPDATE_GIT_SHIM_CODE = r'''
import sys

args = sys.argv[1:]
if args[:2] == ["diff", "--quiet"]:
    sys.exit(1)
if args[:2] == ["rev-parse", "--abbrev-ref"]:
    print("test-branch")
    sys.exit(0)
sys.exit(0)
'''

VERCMP_SHIM_CODE = r'''
import sys

a, b = sys.argv[1], sys.argv[2]
print(0 if a == b else (-1 if a < b else 1))
'''


class TestVersionComparison(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_local_module()

    def test_v3_version_mapping(self):
        self.assertEqual(self.mod.v3_version("1.0-1"), "1.0-1.0")
        self.assertEqual(self.mod.v3_version("1:2.3-4"), "1:2.3-4.0")
        for unsupported in ("1.0", "1.0-1.1", "1.0-1.0", "1.0-1.2.3"):
            self.assertIsNone(self.mod.v3_version(unsupported), unsupported)

    def test_base_version_selection_matches_plan(self):
        bv = self.mod.base_version
        self.assertEqual(bv("a", {"a": "1-1", "b": "2-1", "c": "2-1"}), "1-1")
        self.assertEqual(bv("base", {"x": "1:2.0-1", "y": "6.12-1", "z": "6.12-1"}), "6.12-1")
        self.assertEqual(bv("base", {"x": "2-1", "y": "1-1"}), "1-1")

    def test_vercmp_pkgrel_ordering(self):
        vc = self.mod.vercmp
        # N < N.0 < N.1 < N.2 < N+1 < 10
        self.assertEqual(vc("1.0-1.0", "1.0-1"), 1)
        self.assertEqual(vc("1.0-1", "1.0-1.0"), -1)
        self.assertEqual(vc("1.0-1.0", "1.0-1.1"), -1)
        self.assertEqual(vc("1.0-1.1", "1.0-1.0"), 1)
        self.assertEqual(vc("1.0-1.1", "1.0-1.2"), -1)
        self.assertEqual(vc("1.0-1.2", "1.0-2"), -1)
        self.assertEqual(vc("1.0-2", "1.0-10"), -1)
        # Leading zeros stripped in numeric segments
        self.assertEqual(vc("1.0-01", "1.0-1"), 0)
        self.assertEqual(vc("1.0-1.01", "1.0-1.1"), 0)
        self.assertEqual(vc("1.0-1.0", "1.0-1.0"), 0)

    def test_vercmp_epoch_ordering(self):
        vc = self.mod.vercmp
        self.assertEqual(vc("1:1.0-1", "2.0-1"), 1)
        self.assertEqual(vc("2.0-1", "1:1.0-1"), -1)
        self.assertEqual(vc("0:1.0-1", "1.0-1"), 0)
        self.assertEqual(vc("2:0.1-1", "1:99.0-9"), 1)
        self.assertEqual(vc("1:1.0-1.0", "1:1.0-1"), 1)
        self.assertEqual(vc("1:1.0-1.0", "1:1.0-1.1"), -1)

    def test_vercmp_prerelease_and_separators(self):
        vc = self.mod.vercmp
        self.assertEqual(vc("1.0a-1", "1.0-1"), -1)
        self.assertEqual(vc("1.0-1", "1.0a-1"), 1)
        self.assertEqual(vc("1.0.1-1", "1.0a-1"), 1)
        self.assertEqual(vc("1.0..1-1", "1.0.1-1"), 1)
        self.assertEqual(vc("1.0-1", "1.0"), 0)

    def test_validsig_primary_and_subkey(self):
        m = self.mod._validsig_matches
        fpr = self.mod.FPR
        sub = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        other = "BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"
        self.assertTrue(m(f"[GNUPG:] VALIDSIG {fpr} 2026-12-13 1765650000 0 4 0 1 10 00 {fpr}\n", fpr))
        self.assertTrue(m(f"[GNUPG:] VALIDSIG {sub} 2026-12-13 1765650000 0 4 0 1 10 00 {fpr}\n", fpr))
        self.assertFalse(m(f"[GNUPG:] VALIDSIG {other} 2026-12-13 1765650000 0 4 0 1 10 00 {other}\n", fpr))


class _LocalFilterBase(unittest.TestCase):
    def setUp(self):
        self.mod = load_local_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.cache_dir = root / "cache"
        self.sync_dir = root / "sync"
        self.cache_dir.mkdir()
        self.sync_dir.mkdir()

        self.mod.CACHE = self.cache_dir
        self.mod.SYNC = self.sync_dir
        self.remote = {}
        self.bad_sigs = set()

        def fake_fetch(url, cache=None):
            if url not in self.remote:
                raise OSError(f"mock fetch missing {url}")
            val = self.remote[url]
            if isinstance(val, Exception):
                raise val
            if cache:
                (self.cache_dir / cache).write_bytes(val)
            return val

        def fake_verify(data, sig):
            if sig in self.bad_sigs:
                return False
            return sig == mock_sig(data)

        p1 = mock.patch.object(self.mod, "fetch", side_effect=fake_fetch)
        p2 = mock.patch.object(self.mod, "verify", side_effect=fake_verify)
        p3 = mock.patch.object(self.mod, "log", lambda _msg: None)
        for p in (p1, p2, p3):
            p.start()
            self.addCleanup(p.stop)

    def set_remote_signed(self, name, data, valid_sig=True):
        url = self.mod.GH + name
        self.remote[url] = data
        self.remote[url + ".sig"] = mock_sig(data) if valid_sig else b"BADSIG"

    def set_arch_dbs(self, core_entries, extra_entries, local_core=None, local_extra=None):
        self.remote[self.mod.ARCH.format("core")] = make_db_tar(core_entries)
        self.remote[self.mod.ARCH.format("extra")] = make_db_tar(extra_entries)
        if local_core is not None:
            (self.sync_dir / "core.db").write_bytes(make_db_tar(local_core))
        if local_extra is not None:
            (self.sync_dir / "extra.db").write_bytes(make_db_tar(local_extra))

    def set_state(self, now, *lines, valid_sig=True):
        text = "".join(f"{line}\n" for line in (f"# generated {now}", *lines))
        self.set_remote_signed("state.txt", text.encode(), valid_sig=valid_sig)

    def set_cachy_dbs(self, mapping=None):
        defaults = {
            "cachyos-v3": [{"name": "cachy-v3-only", "ver": "1.0-1"}],
            "cachyos-core-v3": [{"name": "cachy-core-only", "ver": "1.0-1"}],
            "cachyos-extra-v3": [{"name": "cachy-extra-only", "ver": "1.0-1"}],
            "cachyos": [{"name": "cachy-base-only", "ver": "1.0-1"}],
        }
        if mapping:
            defaults.update(mapping)
        for repo, entries in defaults.items():
            if entries is None:
                p = self.sync_dir / f"{repo}.db"
                if p.exists():
                    p.unlink()
            elif isinstance(entries, bytes):
                (self.sync_dir / f"{repo}.db").write_bytes(entries)
            else:
                (self.sync_dir / f"{repo}.db").write_bytes(make_db_tar(entries))


class TestLocalRoutingAndBoundaries(_LocalFilterBase):
    def test_cachyos_wins_across_all_four_repos_and_fallback_to_arch_v3(self):
        self.set_cachy_dbs({
            "cachyos-v3": [{"name": "in-v3", "ver": "1.0-1"}],
            "cachyos-core-v3": [{"name": "in-core-v3", "ver": "1.0-1"}],
            "cachyos-extra-v3": [{"name": "in-extra-v3", "ver": "1.0-1"}],
            "cachyos": [{"name": "in-base", "ver": "1.0-1"}],
        })
        self.set_arch_dbs(
            core_entries=[{"name": "in-core-v3", "ver": "1.0-1"}, {"name": "mine-core", "ver": "2.0-1"}],
            extra_entries=[
                {"name": "in-v3", "ver": "1.0-1"},
                {"name": "in-extra-v3", "ver": "1.0-1"},
                {"name": "in-base", "ver": "1.0-1"},
                {"name": "mine-extra", "ver": "3.0-2"},
            ],
        )
        v3_entries = [
            {"name": "in-v3", "ver": "1.0-1.0"},
            {"name": "in-core-v3", "ver": "1.0-1.0"},
            {"name": "in-extra-v3", "ver": "1.0-1.0"},
            {"name": "in-base", "ver": "1.0-1.0"},
            {"name": "mine-core", "ver": "2.0-1.0"},
            {"name": "mine-extra", "ver": "3.0-2.0"},
        ]
        self.set_remote_signed("arch-v3.db", make_db_tar(v3_entries))
        self.set_state(1_700_000_000, *(f"{n} {v} ok checked2" for n, v in (
            ("in-v3", "1.0-1"), ("in-core-v3", "1.0-1"), ("in-extra-v3", "1.0-1"), ("in-base", "1.0-1"),
            ("mine-core", "2.0-1"), ("mine-extra", "3.0-2"))))
        out = self.mod.build("db", now=1_700_000_000)
        self.assertEqual(db_pkg_names(out), ["mine-core", "mine-extra"])

    def test_cachyos_wins_split_pkgbase_atomically(self):
        self.set_cachy_dbs({
            "cachyos-extra-v3": [
                {"name": "split-libs", "ver": "1.0-1"},
                {"name": "arch-only-sub", "ver": "1.0-1"},
            ],
        })
        self.set_arch_dbs(
            core_entries=[{"name": "clean", "ver": "1.0-1"}],
            extra_entries=[
                {"name": "split-app", "base": "splitpkg", "ver": "1.0-1"},
                {"name": "split-libs", "base": "splitpkg", "ver": "1.0-1"},
                {"name": "other-app", "base": "otherpkg", "ver": "1.0-1"},
                {"name": "arch-only-sub", "base": "otherpkg", "ver": "1.0-1"},
            ],
        )
        v3_entries = [
            {"name": "clean", "ver": "1.0-1.0"},
            {"name": "split-app", "base": "splitpkg", "ver": "1.0-1.0"},
            {"name": "split-libs", "base": "splitpkg", "ver": "1.0-1.0"},
            {"name": "other-app", "base": "otherpkg", "ver": "1.0-1.0"},
        ]
        self.set_remote_signed("arch-v3.db", make_db_tar(v3_entries))
        self.set_state(1_700_000_000, "clean 1.0-1 ok checked2", "splitpkg 1.0-1 ok checked2",
                       "otherpkg 1.0-1 ok checked2")
        out = self.mod.build("db", now=1_700_000_000)
        self.assertEqual(db_pkg_names(out), ["clean"])

    def test_old_markers_refused_and_only_checked2_served(self):
        t0 = 1_700_000_000
        markers = {"new": "ok checked2", "plain": "ok", "checked": "ok checked", "epoch": f"ok {t0}",
                   "epoch-checked": f"ok {t0} checked", "failed": "failed 2026-12-13"}
        self.set_cachy_dbs()
        self.set_arch_dbs(core_entries=[{"name": n, "ver": "1.0-1"} for n in markers],
                          extra_entries=[{"name": "placeholder", "ver": "1.0-1"}])
        self.set_remote_signed("arch-v3.db", make_db_tar([{"name": n, "ver": "1.0-1.0"} for n in markers]))
        self.set_state(t0, *(f"{n} 1.0-1 {m}" for n, m in markers.items()))
        self.assertEqual(db_pkg_names(self.mod.build("db", now=t0)), ["new"])

    def test_n1_point_release_and_version_bump_refused_at_once(self):
        t0 = 1_700_000_000
        self.set_cachy_dbs()
        self.set_arch_dbs(
            core_entries=[{"name": "exact", "ver": "1:3.7.0-1"}, {"name": "n1", "ver": "1.0-1"},
                          {"name": "point", "ver": "1.0-1.1"}, {"name": "bumped", "ver": "2.0-1"},
                          {"name": "local-ahead", "ver": "1.0-1"}, {"name": "local-new", "ver": "1.0-1"},
                          {"name": "state-old", "ver": "2.0-1"}],
            extra_entries=[{"name": "placeholder", "ver": "1.0-1"}],
            local_core=[{"name": "local-ahead", "ver": "2.0-1"}, {"name": "local-new", "ver": "2.0-1"}],
        )
        self.set_remote_signed("arch-v3.db", make_db_tar([
            {"name": "exact", "ver": "1:3.7.0-1.0"}, {"name": "n1", "ver": "1.0-1.1"},
            {"name": "point", "ver": "1.0-1.2"}, {"name": "bumped", "ver": "1.0-1.0"},
            {"name": "local-ahead", "ver": "1.0-1.0"}, {"name": "local-new", "ver": "2.0-1.0"},
            {"name": "state-old", "ver": "2.0-1.0"},
        ]))
        self.set_state(t0, "exact 1:3.7.0-1 ok checked2", "n1 1.0-1 ok checked2", "point 1.0-1.1 ok checked2",
                       "bumped 1.0-1 ok checked2", "local-ahead 1.0-1 ok checked2",
                       "local-new 2.0-1 ok checked2", "state-old 1.0-1 ok checked2")
        self.assertEqual(db_pkg_names(self.mod.build("db", now=t0)), ["exact", "local-new"])

    def test_state_age_boundary(self):
        t0 = 1_700_000_000
        self.set_cachy_dbs()
        self.set_arch_dbs(core_entries=[{"name": "exact", "ver": "1.0-1"}],
                          extra_entries=[{"name": "placeholder", "ver": "1.0-1"}])
        self.set_remote_signed("arch-v3.db", make_db_tar([{"name": "exact", "ver": "1.0-1.0"}]))
        self.set_state(t0, "exact 1.0-1 ok checked2")
        self.assertEqual(db_pkg_names(self.mod.build("db", now=t0 + SEVEN_DAYS)), ["exact"])
        self.assertEqual(db_pkg_names(self.mod.build("db", now=t0 + SEVEN_DAYS + 1)), [])

    def test_split_pkgbase_with_differing_subpackage_versions(self):
        t0 = 1_700_000_000
        self.set_cachy_dbs()
        subs = {"perf": "6.12-1", "cpupower": "6.12-1", "usbip": "1:2.0-1"}
        self.set_arch_dbs(core_entries=[{"name": n, "base": "linux-tools", "ver": v} for n, v in subs.items()],
                          extra_entries=[{"name": "placeholder", "ver": "1.0-1"}])
        self.set_remote_signed("arch-v3.db", make_db_tar(
            [{"name": n, "base": "linux-tools", "ver": f"{v}.0"} for n, v in subs.items()]))
        self.set_state(t0, "linux-tools 6.12-1 ok checked2")
        self.assertEqual(db_pkg_names(self.mod.build("db", now=t0)), ["cpupower", "perf", "usbip"])
        self.set_state(t0, "linux-tools 1:2.0-1 ok checked2")
        self.assertEqual(db_pkg_names(self.mod.build("db", now=t0)), [])

    def test_mismatched_pkgbase_rejected_by_local_filter(self):
        self.set_cachy_dbs()
        self.set_arch_dbs(
            core_entries=[{"name": "systemd", "base": "systemd", "ver": "257-1"}],
            extra_entries=[{"name": "foo", "base": "foo", "ver": "1.0-1"}],
        )
        self.set_remote_signed("arch-v3.db", make_db_tar([
            {"name": "foo", "base": "foo", "ver": "1.0-1.0"},
            {"name": "systemd", "base": "foo", "ver": "257-1.0"},
        ]))
        self.set_state(1_700_000_000, "foo 1.0-1 ok checked2")
        # Whole pkgbase 'foo' rejected because systemd's Arch %BASE% != 'foo'
        self.assertEqual(db_pkg_names(self.mod.build("db", now=1_700_000_000)), [])

    def test_incomplete_or_duplicate_split_pkgbase_rejected(self):
        t0 = 1_700_000_000
        self.set_cachy_dbs()
        self.set_arch_dbs(
            core_entries=[
                {"name": "ok-split", "base": "ok-split", "ver": "1.0-1"},
                {"name": "ok-split-libs", "base": "ok-split", "ver": "1.0-1"},
            ],
            extra_entries=[
                {"name": "partial-exact", "base": "partial-exact", "ver": "1.0-1"},
                {"name": "partial-exact-libs", "base": "partial-exact", "ver": "1.0-1"},
                {"name": "dup-pkg", "base": "dup-pkg", "ver": "1.0-1"},
            ],
        )
        self.set_remote_signed("arch-v3.db", make_db_tar([
            {"name": "ok-split", "base": "ok-split", "ver": "1.0-1.0"},
            {"name": "ok-split-libs", "base": "ok-split", "ver": "1.0-1.0"},
            {"name": "partial-exact", "base": "partial-exact", "ver": "1.0-1.0"},
            {"name": "dup-pkg", "base": "dup-pkg", "ver": "1.0-1.0"},
            {"name": "dup-pkg", "base": "dup-pkg", "ver": "1.0-1.1"},
        ]))
        self.set_state(t0, "ok-split 1.0-1 ok checked2", "partial-exact 1.0-1 ok checked2",
                       "dup-pkg 1.0-1 ok checked2")
        # Only complete split pkgbase kept; missing subpackage and duplicate %NAME% dropped.
        self.assertEqual(db_pkg_names(self.mod.build("db", now=t0)), ["ok-split", "ok-split-libs"])

    def test_http_handler_routing_redirect_head_and_error_preserves_served(self):
        t0 = 1_700_000_000
        self.set_cachy_dbs({"cachyos-v3": [{"name": "cachy-pkg", "ver": "1.0-1"}]})
        self.set_arch_dbs(
            core_entries=[{"name": "good", "ver": "1.0-1"}],
            extra_entries=[{"name": "cachy-pkg", "ver": "1.0-1"}, {"name": "old", "ver": "2.0-1"}],
        )
        v3 = [
            {"name": "good", "ver": "1.0-1.0", "filename": "good-1.0-1.0-x86_64.pkg.tar.zst"},
            {"name": "cachy-pkg", "ver": "1.0-1.0", "filename": "cachy-pkg-1.0-1.0-x86_64.pkg.tar.zst"},
            {"name": "old", "ver": "1.0-1.0", "filename": "old-1.0-1.0-x86_64.pkg.tar.zst"},
        ]
        self.set_remote_signed("arch-v3.db", make_db_tar(v3))
        self.set_remote_signed("arch-v3.files", make_db_tar(v3, include_files=True))
        self.set_state(t0, "good 1.0-1 ok checked2", "cachy-pkg 1.0-1 ok checked2", "old 1.0-1 ok checked2")

        with mock.patch.object(self.mod.time, "time", return_value=t0):
            status, _, body = send_http_request(self.mod, "GET", "/arch-v3.db")
            self.assertEqual(status, 200)
            self.assertEqual(db_pkg_names(body), ["good"])

            status, _, fbody = send_http_request(self.mod, "GET", "/arch-v3.files")
            self.assertEqual(status, 200)
            self.assertEqual(db_pkg_names(fbody), ["good"])

            # Allowed package and .sig => 302 to GH
            for fname in ("good-1.0-1.0-x86_64.pkg.tar.zst", "good-1.0-1.0-x86_64.pkg.tar.zst.sig"):
                st, hdrs, rbody = send_http_request(self.mod, "GET", f"/{fname}")
                self.assertEqual(st, 302)
                self.assertEqual(hdrs["location"], self.mod.GH + fname)
                self.assertEqual(rbody, b"")

            # Dropped packages and unknown paths => 404
            for bad in ("/cachy-pkg-1.0-1.0-x86_64.pkg.tar.zst", "/old-1.0-1.0-x86_64.pkg.tar.zst", "/nope"):
                st, _, _ = send_http_request(self.mod, "GET", bad)
                self.assertEqual(st, 404)

            # HEAD does not wipe served.json
            st, hdrs, hbody = send_http_request(self.mod, "HEAD", "/arch-v3.db")
            self.assertEqual(st, 200)
            self.assertEqual(hbody, b"")
            self.assertGreater(int(hdrs["content-length"]), 0)

            # Upstream failure returns valid empty db and preserves served allow-list for active downloads
            self.remote[self.mod.GH + "arch-v3.db"] = OSError("network down")
            st, _, ebody = send_http_request(self.mod, "GET", "/arch-v3.db")
            self.assertEqual(st, 200)
            self.assertEqual(db_pkg_names(ebody), [])

            st, hdrs, _ = send_http_request(self.mod, "GET", "/good-1.0-1.0-x86_64.pkg.tar.zst")
            self.assertEqual(st, 302)
            self.assertEqual(hdrs["location"], self.mod.GH + "good-1.0-1.0-x86_64.pkg.tar.zst")

    def test_tilde_version_db_member_and_file_redirect(self):
        t0 = 1_700_000_000
        fname = "tilde-1.0~rc1-1.0-x86_64.pkg.tar.zst"
        self.set_cachy_dbs()
        self.set_arch_dbs(
            core_entries=[{"name": "tilde", "ver": "1.0~rc1-1"}],
            extra_entries=[{"name": "placeholder", "ver": "1.0-1"}],
        )
        v3 = [{"name": "tilde", "ver": "1.0~rc1-1.0", "filename": fname}]
        self.set_remote_signed("arch-v3.db", make_db_tar(v3))
        self.set_remote_signed("arch-v3.files", make_db_tar(v3, include_files=True))
        self.set_state(t0, "tilde 1.0~rc1-1 ok checked2")

        with mock.patch.object(self.mod.time, "time", return_value=t0):
            st, _, body = send_http_request(self.mod, "GET", "/arch-v3.db")
            self.assertEqual(st, 200)
            self.assertEqual(db_pkg_names(body), ["tilde"])

            st, _, fbody = send_http_request(self.mod, "GET", "/arch-v3.files")
            self.assertEqual(st, 200)
            self.assertEqual(db_pkg_names(fbody), ["tilde"])

            for req_name in (fname, f"{fname}.sig"):
                st, hdrs, rbody = send_http_request(self.mod, "GET", f"/{req_name}")
                self.assertEqual(st, 302)
                self.assertEqual(hdrs["location"], self.mod.GH + req_name)
                self.assertEqual(rbody, b"")

            self.assertIsNone(self.mod.MEMBER_RE.fullmatch("~bad-1.0-1/desc"))
            self.assertIsNone(self.mod.FILE_RE.fullmatch("/~bad-1.0-1.0-x86_64.pkg.tar.zst"))


class TestLocalFailSafeCorruptMissing(_LocalFilterBase):
    def _setup_valid_base(self):
        self.set_cachy_dbs()
        self.set_arch_dbs(
            core_entries=[{"name": "exact", "ver": "1.0-1"}],
            extra_entries=[{"name": "other", "ver": "2.0-1"}],
        )
        self.set_remote_signed("arch-v3.db", make_db_tar([
            {"name": "exact", "ver": "1.0-1.0"},
            {"name": "other", "ver": "2.0-1.0"},
        ]))
        self.set_state(1_700_000_000, "exact 1.0-1 ok checked2", "other 2.0-1 ok checked2")
        self.assertEqual(db_pkg_names(self.mod.build("db", now=1_700_000_000)), ["exact", "other"])

    def test_upstream_db_error_serves_empty_db(self):
        self._setup_valid_base()
        self.remote[self.mod.GH + "arch-v3.db"] = OSError("timeout")
        self.assertEqual(db_pkg_names(self.mod.build("db", now=1_700_000_000)), [])

    def test_invalid_db_signature_serves_empty_db(self):
        self._setup_valid_base()
        self.set_remote_signed("arch-v3.db", make_db_tar([{"name": "exact", "ver": "1.0-1.0"}]), valid_sig=False)
        self.assertEqual(db_pkg_names(self.mod.build("db", now=1_700_000_000)), [])

    def test_corrupt_upstream_db_serves_empty_db(self):
        self._setup_valid_base()
        self.set_remote_signed("arch-v3.db", b"not-a-valid-tarball")
        self.assertEqual(db_pkg_names(self.mod.build("db", now=1_700_000_000)), [])

    def test_path_traversal_member_rejected_serves_empty_db(self):
        self._setup_valid_base()
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            ti = tarfile.TarInfo("../desc")
            data = b"%NAME%\nevil\n%VERSION%\n1.0-1.0\n"
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
        self.set_remote_signed("arch-v3.db", buf.getvalue())
        self.assertEqual(db_pkg_names(self.mod.build("db", now=1_700_000_000)), [])

    def test_corrupt_arch_db_serves_empty_db(self):
        self._setup_valid_base()
        self.remote[self.mod.ARCH.format("core")] = b"corrupt-arch-db"
        self.assertEqual(db_pkg_names(self.mod.build("db", now=1_700_000_000)), [])

    def test_missing_or_corrupt_cachyos_db_serves_empty_db(self):
        self._setup_valid_base()
        for repo in self.mod.CACHYOS_REPOS:
            self.set_cachy_dbs({repo: None})
            self.assertEqual(db_pkg_names(self.mod.build("db", now=1_700_000_000)), [], f"missing {repo}")
            self.set_cachy_dbs({repo: b"corrupt-cachy-db"})
            self.assertEqual(db_pkg_names(self.mod.build("db", now=1_700_000_000)), [], f"corrupt {repo}")

    def test_missing_invalid_corrupt_future_or_stale_state_gives_empty_db(self):
        t0 = 1_700_000_000
        self._setup_valid_base()
        line = "exact 1.0-1 ok checked2"
        bad = {
            "bad signature": (f"# generated {t0}\n{line}\n", False),
            "no generated": (f"{line}\n", True),
            "future": (f"# generated {t0 + 1000}\n{line}\n", True),
            "stale": (f"# generated {t0 - SEVEN_DAYS - 1}\n{line}\n", True),
            "duplicate generated": (f"# generated {t0}\n# generated {t0}\n{line}\n", True),
            "duplicate ok": (f"# generated {t0}\n{line}\nexact 1.0-1 ok\n", True),
            "trailing field": (f"# generated {t0}\n{line} extra\n", True),
            "epoch checked2": (f"# generated {t0}\nexact 1.0-1 ok {t0} checked2\n", True),
        }
        for label, (text, valid) in bad.items():
            self.set_remote_signed("state.txt", text.encode(), valid_sig=valid)
            self.assertEqual(db_pkg_names(self.mod.build("db", now=t0)), [], label)
        del self.remote[self.mod.GH + "state.txt"]
        self.assertEqual(db_pkg_names(self.mod.build("db", now=t0)), [], "missing")


class TestLocalRevert(unittest.TestCase):
    def setUp(self):
        loader = importlib.machinery.SourceFileLoader("arch_v3_revert", str(REPO_ROOT / "local" / "arch-v3-revert"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        self.rv = importlib.util.module_from_spec(spec)
        loader.exec_module(self.rv)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.rv.SYNC, self.rv.LOCALDB = Path(tmp.name, "sync"), Path(tmp.name, "local")
        self.rv.SYNC.mkdir()
        ours, cachy = "Unknown Packager", "CachyOS <admin@cachyos.org>"
        for name, ver, packager in (
            ("gone", "1.0-1.0", ours), ("kept", "1.0-1.0", ours), ("in-cachy", "1.0-1.0", ours),
            ("cachy-own", "1.0-1.0", cachy), ("aur-pkg", "1.0-1.0", ours), ("official", "1.0-1", ours),
            ("point", "1.0-1.1", ours), ("newer", "1.0-1.0", ours),
        ):
            d = self.rv.LOCALDB / f"{name}-{ver}"
            d.mkdir(parents=True)
            (d / "desc").write_text(f"%NAME%\n{name}\n\n%VERSION%\n{ver}\n\n%PACKAGER%\n{packager}\n")
        self._db("core", {"gone": "1.0-1", "kept": "1.0-1", "official": "1.0-1", "point": "1.0-1",
                          "newer": "2.0-1"})
        self._db("extra", {"in-cachy": "1.0-1", "cachy-own": "1.0-1"})
        self._db("cachyos-extra-v3", {"in-cachy": "1.0-1"})
        self._db("arch-v3", {"kept": "1.0-1.0"})

    def _db(self, repo, pkgs):
        (self.rv.SYNC / f"{repo}.db").write_bytes(make_db_tar([{"name": n, "ver": v} for n, v in pkgs.items()]))

    def _main(self, argv):
        out = io.StringIO()
        with mock.patch.object(self.rv.sys, "stdout", out), mock.patch.object(self.rv.os, "execvp") as ex:
            self.rv.main(argv)
        return out.getvalue(), ex

    def test_listing_excludes_foreign_offered_and_upgradable(self):
        out, ex = self._main([])
        self.assertEqual([x[:3] for x in self.rv.withdrawn()[1]],
                         [("gone", "1.0-1.0", "core"), ("in-cachy", "1.0-1.0", "cachyos-extra-v3")])
        self.assertIn("pacman -S core/gone cachyos-extra-v3/in-cachy", out)
        self.assertNotIn("WARNING", out)
        ex.assert_not_called()

    def test_missing_or_empty_db_withdraws_all_and_warns(self):
        self._db("arch-v3", {})
        for _ in range(2):
            out, _ex = self._main([])
            self.assertIn("temporary network failure", out)
            self.assertIn("core/kept", out)
            (self.rv.SYNC / "arch-v3.db").unlink(missing_ok=True)

    def test_apply_needs_root_and_runs_plain_pacman_S(self):
        with mock.patch.object(self.rv.os, "geteuid", return_value=1000), self.assertRaises(SystemExit):
            self._main(["--apply"])
        with mock.patch.object(self.rv.os, "geteuid", return_value=0):
            _, ex = self._main(["--apply"])
        ex.assert_called_once_with("pacman", ["pacman", "-S", "core/gone", "cachyos-extra-v3/in-cachy"])


class TestPlanCachyAndLag(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.arch_dir = self.root / "arch"
        self.cachy_dir = self.root / "cachy"
        self.bin_dir = self.root / "bin"
        for d in (self.arch_dir, self.cachy_dir, self.bin_dir):
            d.mkdir()
        if shutil.which("jq") is None:
            write_py_shim(self.bin_dir, "jq", JQ_SHIM_CODE)

    def _write_default_cachy(self, overrides=None):
        repos = {
            "cachyos-v3": [{"name": "cv3-pkg", "ver": "1.0-1"}],
            "cachyos-core-v3": [{"name": "ccore-pkg", "ver": "1.0-1"}],
            "cachyos-extra-v3": [{"name": "cextra-pkg", "ver": "1.0-1"}],
            "cachyos": [{"name": "cbase-pkg", "ver": "1.0-1"}],
        }
        if overrides:
            repos.update(overrides)
        for repo, entries in repos.items():
            p = self.cachy_dir / f"{repo}.db"
            if entries is None:
                if p.exists():
                    p.unlink()
            elif isinstance(entries, bytes):
                p.write_bytes(entries)
            else:
                p.write_bytes(make_db_tar(entries))

    def _run_plan(self, packages, state_text, now, today="2026-12-13", retry=""):
        pkg_file = self.root / "packages.txt"
        pkg_file.write_text("\n".join(packages) + "\n", encoding="utf-8")
        state_file = self.root / "state.txt"
        if state_text is not None:
            state_file.write_text(state_text, encoding="utf-8")
        elif state_file.exists():
            state_file.unlink()
        out_file = self.root / "github_output.txt"
        if out_file.exists():
            out_file.unlink()
        env = {
            "PATH": f"{self.bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "SKIP_PACMAN_INSTALL": "1",
            "ARCH_SYNC_DIR": str(self.arch_dir),
            "CACHY_DB_DIR": str(self.cachy_dir),
            "STATE_FILE": str(state_file),
            "PACKAGES_FILE": str(pkg_file),
            "GITHUB_OUTPUT": str(out_file),
            "NOW": str(now),
            "TODAY": today,
            "RETRY": retry,
        }
        res = subprocess.run(["bash", str(PLAN_SH)], cwd=self.root, env=env, capture_output=True, text=True, timeout=30)
        outputs = {}
        if out_file.is_file():
            for ln in out_file.read_text(encoding="utf-8").splitlines():
                if "=" in ln:
                    k, v = ln.split("=", 1)
                    outputs[k] = v
        return res, outputs

    def test_cachyos_excludes_pkgbase_by_subpkg_and_prunes_existing(self):
        (self.arch_dir / "core.db").write_bytes(make_db_tar([
            {"name": "keepme", "ver": "1.0-1"},
        ]))
        (self.arch_dir / "extra.db").write_bytes(make_db_tar([
            {"name": "spl-main", "base": "spl", "ver": "2.0-1"},
            {"name": "spl-sub", "base": "spl", "ver": "2.0-1"},
        ]))
        self._write_default_cachy({"cachyos-extra-v3": [{"name": "spl-sub", "ver": "2.0-1"}]})
        now = 1_700_000_000
        state = f"# generated {now}\nspl 1.0-1 ok\n"
        res, out = self._run_plan(["keepme", "spl"], state, now=now)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual([x["base"] for x in json.loads(out["need"])], ["keepme"])
        self.assertEqual(json.loads(out["stale"]), ["spl"])
        self.assertEqual(json.loads(out["drop"]), ["spl"])
        self.assertEqual(out["sync_state"], "true")

    def test_cachyos_missing_corrupt_or_empty_fails_closed(self):
        (self.arch_dir / "core.db").write_bytes(make_db_tar([{"name": "keepme", "ver": "1.0-1"}]))
        (self.arch_dir / "extra.db").write_bytes(make_db_tar([{"name": "other", "ver": "1.0-1"}]))
        now = 1_700_000_000
        for label, override in [
            ("missing", {"cachyos": None}),
            ("corrupt", {"cachyos-v3": b"garbage-not-tar"}),
            ("empty", {"cachyos-core-v3": []}),
        ]:
            self._write_default_cachy(override)
            res, out = self._run_plan(["keepme"], f"# generated {now}\n", now=now)
            self.assertNotEqual(res.returncode, 0, f"expected fail-closed on {label}")
            self.assertEqual(out, {}, f"must not emit outputs on {label}")

    def test_exact_7_day_boundary_and_clock_never_resets(self):
        t0 = 1_700_000_000
        (self.arch_dir / "core.db").write_bytes(make_db_tar([{"name": "foo", "ver": "2.0-1"}]))
        (self.arch_dir / "extra.db").write_bytes(make_db_tar([{"name": "bar", "ver": "1.0-1"}]))
        self._write_default_cachy()

        # Day 0: first divergence records outdated_since=t0, keeps published (not pruned)
        res, out = self._run_plan(["foo", "bar"], f"# generated {t0}\nfoo 1.0-1 ok checked\nbar 1.0-1 ok checked\n", now=t0)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(out["stale"]), [])
        self.assertEqual(json.loads(out["outdated"]), {"foo": t0})
        self.assertEqual([x["base"] for x in json.loads(out["need"])], ["foo"])
        self.assertEqual(out["sync_state"], "true")

        # Day 5: Arch bumps foo again to 2.1-1 => outdated_since stays t0 (never resets)
        (self.arch_dir / "core.db").write_bytes(make_db_tar([{"name": "foo", "ver": "2.1-1"}]))
        t5 = t0 + 5 * 86400
        state5 = f"# generated {t5}\nfoo 1.0-1 ok {t0} checked\nfoo 2.0-1 failed 2026-12-13\nbar 1.0-1 ok checked\n"
        res, out = self._run_plan(["foo", "bar"], state5, now=t5)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(out["stale"]), [])
        self.assertEqual(json.loads(out["outdated"]), {"foo": t0})
        self.assertEqual(json.loads(out["need"]), [{"base": "foo", "ver": "2.1-1", "tag": "2.1-1"}])

        # Exact 7 days (t0 + 604800): still NOT pruned
        t7 = t0 + SEVEN_DAYS
        state7 = f"# generated {t7}\nfoo 1.0-1 ok {t0} checked\nfoo 2.1-1 failed 2026-12-13\nbar 1.0-1 ok checked\n"
        res, out = self._run_plan(["foo", "bar"], state7, now=t7)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(out["stale"]), [])
        self.assertEqual(json.loads(out["outdated"]), {"foo": t0})

        # 7 days + 1 second (t0 + 604801): PRUNED!
        res, out = self._run_plan(["foo", "bar"], state7, now=t7 + 1)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(out["stale"]), ["foo"])
        self.assertEqual(json.loads(out["outdated"]), {})
        self.assertEqual(out["sync_state"], "true")

    def test_split_pkgbase_version_selection_and_orphan_cleanup(self):
        t0 = 1_700_000_000
        (self.arch_dir / "core.db").write_bytes(make_db_tar([
            {"name": "perf", "base": "linux-tools", "ver": "6.12-1"},
            {"name": "cpupower", "base": "linux-tools", "ver": "6.12-1"},
            {"name": "turbostat", "base": "linux-tools", "ver": "6.12-1"},
            {"name": "usbip", "base": "linux-tools", "ver": "1:2.0-1"},
        ]))
        (self.arch_dir / "extra.db").write_bytes(make_db_tar([{"name": "okpkg", "ver": "1.0-1"}]))
        self._write_default_cachy()
        state = (
            f"# generated {t0}\n"
            f"gone-from-arch 1.0-1 ok\n"
            f"leaked-failed 1.0-1 failed 2026-12-10\n"
        )
        res, out = self._run_plan(["linux-tools", "gone-from-arch"], state, now=t0)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(out["need"]), [{"base": "linux-tools", "ver": "6.12-1", "tag": "6.12-1"}])
        self.assertEqual(
            json.loads(out["need_pkgs"]),
            {"linux-tools": {"cpupower": "6.12-1", "perf": "6.12-1", "turbostat": "6.12-1", "usbip": "1:2.0-1"}},
        )
        self.assertEqual(json.loads(out["stale"]), ["gone-from-arch"])
        self.assertEqual(json.loads(out["drop"]), ["gone-from-arch", "leaked-failed"])

    def test_legacy_state_bootstrap_and_unsafe_inputs_rejected(self):
        t0 = 1_700_000_000
        (self.arch_dir / "core.db").write_bytes(make_db_tar([{"name": "okpkg", "ver": "1.0-1"}]))
        (self.arch_dir / "extra.db").write_bytes(make_db_tar([{"name": "other", "ver": "1.0-1"}]))
        self._write_default_cachy()
        # Pre-merge legacy state.txt (no # generated, no checked marker): triggers sync_state heartbeat
        # and schedules a one-time checked rebuild without pruning the existing build.
        legacy_state = "# pkgbase arch-version-built-from ok|failed\nokpkg 1.0-1 ok\n"
        res, out = self._run_plan(["okpkg"], legacy_state, now=t0)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(out["need"]), [{"base": "okpkg", "ver": "1.0-1", "tag": "1.0-1"}])
        self.assertEqual(json.loads(out["need_pkgs"]), {"okpkg": {"okpkg": "1.0-1"}})
        self.assertEqual(json.loads(out["stale"]), [])
        self.assertEqual(out["sync_state"], "true")

        # Missing # generated with checked marker: triggers sync_state heartbeat without rebuilding okpkg
        checked_no_gen = "# pkgbase arch-version ok [outdated_since] [checked] | failed YYYY-MM-DD\nokpkg 1.0-1 ok checked\n"
        res, out = self._run_plan(["okpkg"], checked_no_gen, now=t0)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(out["need"]), [])
        self.assertEqual(json.loads(out["need_pkgs"]), {})
        self.assertEqual(out["sync_state"], "true")

        # Unsafe pkgbase injection in packages.txt fails closed
        res, out = self._run_plan(["okpkg]$(id)"], legacy_state, now=t0)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(out, {})

        # Unsafe %VERSION% in unsigned Arch db fails closed
        (self.arch_dir / "core.db").write_bytes(make_db_tar([{"name": "okpkg", "ver": "1.0-1 $(id)"}]))
        res, out = self._run_plan(["okpkg"], legacy_state, now=t0)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(out, {})


class TestPublishPruneAndSafety(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin_dir = self.root / "bin"
        self.rel_dir = self.root / "release_assets"
        self.work_dir = self.root / "work"
        self.gh_log = self.root / "gh.jsonl"
        for d in (self.bin_dir, self.rel_dir, self.work_dir):
            d.mkdir()
        self.buildopts_file = self.work_dir / "buildopts.conf"
        self.buildopts_file.write_text("", encoding="utf-8")
        write_py_shim(self.bin_dir, "gh", GH_SHIM_CODE)
        write_py_shim(self.bin_dir, "gpg", GPG_SHIM_CODE)
        write_py_shim(self.bin_dir, "repo-remove", REPO_REMOVE_SHIM_CODE)
        write_py_shim(self.bin_dir, "repo-add", REPO_ADD_SHIM_CODE)
        if shutil.which("jq") is None:
            write_py_shim(self.bin_dir, "jq", JQ_SHIM_CODE)

    def _put_signed_asset(self, name, data):
        (self.rel_dir / name).write_bytes(data)
        (self.rel_dir / f"{name}.sig").write_bytes(mock_sig(data))

    def _run_publish(self, extra_env):
        # Fresh repo/ working subdir per invocation, mimicking a fresh CI job checkout
        repo_sub = self.work_dir / "repo"
        if repo_sub.exists():
            shutil.rmtree(repo_sub)
        env = {
            "PATH": f"{self.bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "SKIP_PACMAN_INSTALL": "1",
            "GITHUB_REPOSITORY": "owner/arch-v3-repo",
            "GPG_PRIVATE_KEY": "MOCK-PRIVATE-KEY",
            "MOCK_RELEASE_DIR": str(self.rel_dir),
            "MOCK_GH_LOG": str(self.gh_log),
        }
        env.update(extra_env)
        return subprocess.run(
            ["bash", str(PUBLISH_SH)],
            cwd=self.work_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_prune_drops_old_packages_cleanly_with_24h_grace(self):
        entries = [
            {"name": "keeppkg", "base": "keeppkg", "ver": "1.0-1.0", "filename": "keeppkg-1.0-1.0-x86_64.pkg.tar.zst"},
            {"name": "oldpkg", "base": "oldpkg", "ver": "1.0-1.0", "filename": "oldpkg-1.0-1.0-x86_64.pkg.tar.zst"},
            {"name": "oldpkg-libs", "base": "oldpkg", "ver": "1.0-1.0", "filename": "oldpkg-libs-1.0-1.0-x86_64.pkg.tar.zst"},
        ]
        self._put_signed_asset("arch-v3.db", make_db_tar(entries))
        self._put_signed_asset("arch-v3.files", make_db_tar(entries, include_files=True))
        for e in entries:
            self._put_signed_asset(e["filename"], make_pkg_tar(e["name"], e["base"], e["ver"]))
        state0 = (
            "# generated 1000\n"
            "activefail 3.0-1 failed 2026-12-12\n"
            "failonly 1.0-1 failed 2026-12-10\n"
            "keeppkg 1.0-1 ok\n"
            "oldpkg 1.0-1 ok 1000\n"
        ).encode("utf-8")
        self._put_signed_asset("state.txt", state0)

        # Prune oldpkg (stale+drop) and failonly (drop), mark keeppkg outdated since 2000
        self.gh_log.write_text("", encoding="utf-8")
        res = self._run_publish({
            "PRUNE": "1",
            "STALE": '["oldpkg"]',
            "DROP": '["oldpkg","failonly"]',
            "OUTDATED": '{"keeppkg":2000}',
            "NOW": "2000",
            "TODAY": "2026-12-13",
            "GRACE_SECONDS": "86400",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        evs = [json.loads(ln) for ln in self.gh_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(
            evs,
            [
                {"op": "upload", "files": ["arch-v3.files", "arch-v3.files.sig"]},
                {"op": "upload", "files": ["arch-v3.db", "arch-v3.db.sig"]},
                {"op": "upload", "files": ["state.txt", "state.txt.sig"]},
            ],
        )
        self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.db").read_bytes()), ["keeppkg"])
        self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.files").read_bytes()), ["keeppkg"])

        state1 = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
        self.assertEqual((self.rel_dir / "state.txt.sig").read_bytes(), mock_sig(state1.encode("utf-8")))
        self.assertIn("# generated 2000\n", state1)
        self.assertIn("keeppkg 1.0-1 ok 2000\n", state1)
        self.assertIn("activefail 3.0-1 failed 2026-12-12\n", state1)
        self.assertNotIn("oldpkg 1.0-1", state1)
        self.assertNotIn("failonly ", state1)
        # Old package assets retained for 24 h grace period
        for fn in ("oldpkg-1.0-1.0-x86_64.pkg.tar.zst", "oldpkg-libs-1.0-1.0-x86_64.pkg.tar.zst"):
            self.assertTrue((self.rel_dir / fn).is_file())
            self.assertIn(f"# grace {fn} 88400\n", state1)

        # 1 second before deadline: still retained
        res = self._run_publish({
            "PRUNE": "1",
            "STALE": "[]",
            "DROP": "[]",
            "OUTDATED": '{"keeppkg":2000}',
            "NOW": "88399",
            "TODAY": "2026-12-14",
            "GRACE_SECONDS": "86400",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue((self.rel_dir / "oldpkg-1.0-1.0-x86_64.pkg.tar.zst").is_file())

        # At exact 24 h deadline (88400): expired orphans deleted cleanly, keeppkg untouched
        res = self._run_publish({
            "PRUNE": "1",
            "STALE": "[]",
            "DROP": "[]",
            "OUTDATED": '{"keeppkg":2000}',
            "NOW": "88400",
            "TODAY": "2026-12-14",
            "GRACE_SECONDS": "86400",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        for fn in (
            "oldpkg-1.0-1.0-x86_64.pkg.tar.zst",
            "oldpkg-1.0-1.0-x86_64.pkg.tar.zst.sig",
            "oldpkg-libs-1.0-1.0-x86_64.pkg.tar.zst",
            "oldpkg-libs-1.0-1.0-x86_64.pkg.tar.zst.sig",
        ):
            self.assertFalse((self.rel_dir / fn).exists(), f"{fn} should be deleted after grace")
        self.assertTrue((self.rel_dir / "keeppkg-1.0-1.0-x86_64.pkg.tar.zst").is_file())
        self.assertNotIn("# grace oldpkg", (self.rel_dir / "state.txt").read_text(encoding="utf-8"))

        # Pruning the last remaining package leaves a valid empty db cleanly
        res = self._run_publish({
            "PRUNE": "1",
            "STALE": '["keeppkg"]',
            "DROP": '["keeppkg"]',
            "OUTDATED": "{}",
            "NOW": "90000",
            "TODAY": "2026-12-14",
            "GRACE_SECONDS": "0",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.db").read_bytes()), [])
        self.assertFalse((self.rel_dir / "keeppkg-1.0-1.0-x86_64.pkg.tar.zst").exists())

    def test_publish_failed_preserves_lagged_ok_and_success_drops_removed_subpkg(self):
        entries = [
            {"name": "keeppkg", "base": "keeppkg", "ver": "1.0-1.0", "filename": "keeppkg-1.0-1.0-x86_64.pkg.tar.zst"},
            {"name": "spl", "base": "spl", "ver": "1.0-1.0", "filename": "spl-1.0-1.0-x86_64.pkg.tar.zst"},
            {"name": "spl-old", "base": "spl", "ver": "1.0-1.0", "filename": "spl-old-1.0-1.0-x86_64.pkg.tar.zst"},
        ]
        self._put_signed_asset("arch-v3.db", make_db_tar(entries))
        self._put_signed_asset("arch-v3.files", make_db_tar(entries, include_files=True))
        for e in entries:
            self._put_signed_asset(e["filename"], make_pkg_tar(e["name"], e["base"], e["ver"]))
        self._put_signed_asset(
            "state.txt",
            b"# generated 1000\nkeeppkg 1.0-1 ok 1000\nspl 1.0-1 ok 1000\n",
        )

        # spl succeeds (only 'spl', dropping 'spl-old'); keeppkg fails (no artifact dir)
        spl_dir = self.work_dir / "pkgs" / "pkg-spl"
        spl_dir.mkdir(parents=True)
        (spl_dir / "spl-2.0-1.0-x86_64.pkg.tar.zst").write_bytes(make_pkg_tar("spl", "spl", "2.0-1.0"))

        self.gh_log.write_text("", encoding="utf-8")
        res = self._run_publish({
            "NEED": '[{"base":"keeppkg","ver":"2.0-1","tag":"2.0-1"},{"base":"spl","ver":"2.0-1","tag":"2.0-1"}]',
            "NEED_PKGS": '{"keeppkg":{"keeppkg":"2.0-1"},"spl":{"spl":"2.0-1"}}',
            "OUTDATED": '{"keeppkg":1000,"spl":1000}',
            "NOW": "2000",
            "TODAY": "2026-12-13",
            "GRACE_SECONDS": "86400",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        evs = [json.loads(ln) for ln in self.gh_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(
            evs,
            [
                {"op": "upload", "files": ["spl-2.0-1.0-x86_64.pkg.tar.zst", "spl-2.0-1.0-x86_64.pkg.tar.zst.sig"]},
                {"op": "upload", "files": ["arch-v3.files", "arch-v3.files.sig"]},
                {"op": "upload", "files": ["arch-v3.db", "arch-v3.db.sig"]},
                {"op": "upload", "files": ["state.txt", "state.txt.sig"]},
            ],
        )
        # spl-old dropped, spl updated, lagged keeppkg still served!
        self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.db").read_bytes()), ["keeppkg", "spl"])
        state = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
        self.assertIn("keeppkg 1.0-1 ok 1000\n", state)
        self.assertIn("keeppkg 2.0-1 failed 2026-12-13\n", state)
        self.assertIn("spl 2.0-1 ok checked\n", state)
        self.assertEqual((self.work_dir / "failures.txt").read_text(encoding="utf-8"), "keeppkg 2.0-1 new\n")

    def test_repo_wipe_guard_aborts_on_inconsistent_assets(self):
        # Only arch-v3.db present, arch-v3.files missing => must abort, never wipe
        self._put_signed_asset("arch-v3.db", make_db_tar([{"name": "keeppkg", "ver": "1.0-1.0"}]))
        self._put_signed_asset("keeppkg-1.0-1.0-x86_64.pkg.tar.zst", make_pkg_tar("keeppkg", "keeppkg", "1.0-1.0"))
        self._put_signed_asset("state.txt", b"# generated 1000\nkeeppkg 1.0-1 ok\n")
        res = self._run_publish({"PRUNE": "1", "STALE": "[]", "DROP": "[]", "NOW": "2000", "TODAY": "2026-12-13"})
        self.assertNotEqual(res.returncode, 0)
        self.assertTrue((self.rel_dir / "keeppkg-1.0-1.0-x86_64.pkg.tar.zst").is_file())

        # Both db and files missing while state.txt lists ok build => must abort
        (self.rel_dir / "arch-v3.db").unlink()
        (self.rel_dir / "arch-v3.db.sig").unlink()
        res = self._run_publish({"PRUNE": "1", "STALE": "[]", "DROP": "[]", "NOW": "2000", "TODAY": "2026-12-13"})
        self.assertNotEqual(res.returncode, 0)
        self.assertTrue((self.rel_dir / "keeppkg-1.0-1.0-x86_64.pkg.tar.zst").is_file())

    def test_artifact_spoofing_rejected(self):
        self._put_signed_asset("state.txt", b"# generated 1000\n")
        spoof_dir = self.work_dir / "pkgs" / "pkg-foo"
        spoof_dir.mkdir(parents=True)
        # 1. Mismatched pkgbase
        (spoof_dir / "systemd-1.0-1.0-x86_64.pkg.tar.zst").write_bytes(make_pkg_tar("systemd", "systemd", "1.0-1.0"))
        res = self._run_publish({
            "NEED": '[{"base":"foo","ver":"1.0-1","tag":"1.0-1"}]',
            "NEED_PKGS": '{"foo":{"foo":"1.0-1"}}',
            "NOW": "2000",
            "TODAY": "2026-12-13",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("ERROR:", res.stderr)
        self.assertFalse((self.rel_dir / "systemd-1.0-1.0-x86_64.pkg.tar.zst").exists())
        self.assertFalse((self.rel_dir / "systemd-1.0-1.0-x86_64.pkg.tar.zst.sig").exists())
        self.assertFalse((self.rel_dir / "arch-v3.db").exists())
        self.assertEqual((self.work_dir / "failures.txt").read_text(encoding="utf-8"), "foo 1.0-1 new\n")
        self.assertIn("foo 1.0-1 failed 2026-12-13\n", (self.rel_dir / "state.txt").read_text(encoding="utf-8"))

        # 2. Forged pkgbase=foo with spoofed pkgname=systemd alongside valid foo
        (spoof_dir / "foo-1.0-1.0-x86_64.pkg.tar.zst").write_bytes(make_pkg_tar("foo", "foo", "1.0-1.0"))
        (spoof_dir / "systemd-1.0-1.0-x86_64.pkg.tar.zst").write_bytes(make_pkg_tar("systemd", "foo", "1.0-1.0"))
        res = self._run_publish({
            "NEED": '[{"base":"foo","ver":"1.0-1","tag":"1.0-1"}]',
            "NEED_PKGS": '{"foo":{"foo":"1.0-1"}}',
            "NOW": "2000",
            "TODAY": "2026-12-13",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("ERROR:", res.stderr)
        self.assertFalse((self.rel_dir / "systemd-1.0-1.0-x86_64.pkg.tar.zst").exists())
        self.assertFalse((self.rel_dir / "foo-1.0-1.0-x86_64.pkg.tar.zst").exists())
        self.assertFalse((self.rel_dir / "foo-1.0-1.0-x86_64.pkg.tar.zst.sig").exists())
        self.assertFalse((self.rel_dir / "arch-v3.db").exists())
        self.assertEqual((self.work_dir / "failures.txt").read_text(encoding="utf-8"), "foo 1.0-1 new\n")

        # 3. Missing subpackage in split build rejected
        (spoof_dir / "systemd-1.0-1.0-x86_64.pkg.tar.zst").unlink()
        res = self._run_publish({
            "NEED": '[{"base":"foo","ver":"1.0-1","tag":"1.0-1"}]',
            "NEED_PKGS": '{"foo":{"foo":"1.0-1","foo-libs":"1.0-1"}}',
            "NOW": "2000",
            "TODAY": "2026-12-13",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("ERROR:", res.stderr)
        self.assertFalse((self.rel_dir / "foo-1.0-1.0-x86_64.pkg.tar.zst").exists())
        self.assertFalse((self.rel_dir / "arch-v3.db").exists())
        self.assertEqual((self.work_dir / "failures.txt").read_text(encoding="utf-8"), "foo 1.0-1 new\n")

        # 4. Missing NEED_PKGS fails closed
        res = self._run_publish({
            "NEED": '[{"base":"foo","ver":"1.0-1","tag":"1.0-1"}]',
            "NOW": "2000",
            "TODAY": "2026-12-13",
        })
        self.assertNotEqual(res.returncode, 0)

    def test_split_pkgbase_with_overridden_subpkg_version_succeeds(self):
        self._put_signed_asset("state.txt", b"# generated 1000\n")
        lt_dir = self.work_dir / "pkgs" / "pkg-linux-tools"
        lt_dir.mkdir(parents=True)
        (lt_dir / "perf-6.12-1.0-x86_64.pkg.tar.zst").write_bytes(make_pkg_tar("perf", "linux-tools", "6.12-1.0"))
        (lt_dir / "usbip-1.2.0-1.0-x86_64.pkg.tar.zst").write_bytes(make_pkg_tar("usbip", "linux-tools", "1:2.0-1.0"))
        res = self._run_publish({
            "NEED": '[{"base":"linux-tools","ver":"6.12-1","tag":"6.12-1"}]',
            "NEED_PKGS": '{"linux-tools":{"perf":"6.12-1","usbip":"1:2.0-1"}}',
            "NOW": "2000",
            "TODAY": "2026-12-13",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.db").read_bytes()), ["perf", "usbip"])

    def test_legacy_state_bootstrap_and_unsigned_new_state_rejected(self):
        entries = [{"name": "keeppkg", "base": "keeppkg", "ver": "1.0-1.1", "filename": "keeppkg-1.0-1.1-x86_64.pkg.tar.zst"}]
        self._put_signed_asset("arch-v3.db", make_db_tar(entries))
        self._put_signed_asset("arch-v3.files", make_db_tar(entries, include_files=True))
        self._put_signed_asset("keeppkg-1.0-1.1-x86_64.pkg.tar.zst", make_pkg_tar("keeppkg", "keeppkg", "1.0-1.1"))
        # Pre-merge legacy state.txt WITHOUT state.txt.sig
        (self.rel_dir / "state.txt").write_bytes(b"# pkgbase arch-version-built-from ok|failed\nkeeppkg 1.0-1 ok\n")
        res = self._run_publish({
            "PRUNE": "1",
            "STALE": "[]",
            "DROP": "[]",
            "OUTDATED": "{}",
            "NOW": "2000",
            "TODAY": "2026-12-13",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue((self.rel_dir / "state.txt.sig").is_file())
        self.assertIn("# generated 2000\n", (self.rel_dir / "state.txt").read_text(encoding="utf-8"))

        # Once upgraded to new format, missing state.txt.sig MUST fail closed
        (self.rel_dir / "state.txt.sig").unlink()
        res = self._run_publish({
            "PRUNE": "1",
            "STALE": "[]",
            "DROP": "[]",
            "OUTDATED": "{}",
            "NOW": "3000",
            "TODAY": "2026-12-13",
        })
        self.assertNotEqual(res.returncode, 0)

    def test_pkginfo_antispoofing_rejected(self):
        self._put_signed_asset("state.txt", b"# generated 1000\n")
        spoof_dir = self.work_dir / "pkgs" / "pkg-foo"
        spoof_dir.mkdir(parents=True)
        pkg_path = spoof_dir / "foo-1.0-1.0-x86_64.pkg.tar.zst"
        env = {
            "NEED": '[{"base":"foo","ver":"1.0-1","tag":"1.0-1"}]',
            "NEED_PKGS": '{"foo":{"foo":"1.0-1"}}',
            "NOW": "2000",
            "TODAY": "2026-12-13",
        }
        bad_cases = [
            ("dup_pkginfo_member", make_raw_pkg_tar([
                (".PKGINFO", b"pkgname = foo\npkgbase = foo\npkgver = 1.0-1.0\n"),
                (".PKGINFO", b"pkgname = glibc\npkgbase = glibc\npkgver = 2.40-1.0\n"),
            ])),
            ("dot_slash_pkginfo_member", make_raw_pkg_tar([
                (".PKGINFO", b"pkgname = foo\npkgbase = foo\npkgver = 1.0-1.0\n"),
                ("./.PKGINFO", b"pkgname = glibc\npkgbase = foo\npkgver = 1.0-1.0\n"),
            ])),
            ("missing_pkginfo", make_raw_pkg_tar([("usr/bin/foo", b"ELF")])),
            ("dup_pkgname_exact", make_raw_pkg_tar([
                (".PKGINFO", b"pkgname = foo\npkgbase = foo\npkgver = 1.0-1.0\npkgname = glibc\n"),
            ])),
            ("dup_pkgname_nospace", make_raw_pkg_tar([
                (".PKGINFO", b"pkgname = foo\npkgbase = foo\npkgver = 1.0-1.0\npkgname=glibc\n"),
            ])),
            ("dup_pkgbase", make_raw_pkg_tar([
                (".PKGINFO", b"pkgname = foo\npkgbase = foo\npkgver = 1.0-1.0\npkgbase = systemd\n"),
            ])),
            ("dup_pkgver", make_raw_pkg_tar([
                (".PKGINFO", b"pkgname = foo\npkgbase = foo\npkgver = 1.0-1.0\npkgver = 9.9-1.0\n"),
            ])),
            ("malformed_no_spaces", make_raw_pkg_tar([
                (".PKGINFO", b"pkgname=foo\npkgbase = foo\npkgver = 1.0-1.0\n"),
            ])),
            ("malformed_leading_space", make_raw_pkg_tar([
                (".PKGINFO", b" pkgname = foo\npkgbase = foo\npkgver = 1.0-1.0\n"),
            ])),
            ("malformed_trailing_equals", make_raw_pkg_tar([
                (".PKGINFO", b"pkgname = foo = bar\npkgbase = foo\npkgver = 1.0-1.0\n"),
            ])),
            ("nul_byte_spoof", make_raw_pkg_tar([
                (".PKGINFO", b"pkgname = foo\npkgbase = foo\npkgver = 1.0-1.0\n\x00pkgname = glibc\n"),
            ])),
        ]
        for label, payload in bad_cases:
            pkg_path.write_bytes(payload)
            res = self._run_publish(env)
            self.assertEqual(res.returncode, 0, f"{label}: {res.stderr}")
            self.assertIn("ERROR:", res.stderr, label)
            self.assertFalse((self.rel_dir / "foo-1.0-1.0-x86_64.pkg.tar.zst").exists(), label)
            self.assertFalse((self.rel_dir / "foo-1.0-1.0-x86_64.pkg.tar.zst.sig").exists(), label)
            self.assertFalse((self.rel_dir / "arch-v3.db").exists(), label)
            self.assertEqual((self.work_dir / "failures.txt").read_text(encoding="utf-8"), "foo 1.0-1 new\n", label)
            state = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
            self.assertIn("foo 1.0-1 failed 2026-12-13\n", state, label)
            self.assertNotIn("foo 1.0-1 ok", state, label)

        # Positive control: valid single .PKGINFO with comments and '=' inside other fields succeeds
        pkg_path.write_bytes(make_raw_pkg_tar([
            (
                ".PKGINFO",
                b"# Generated by makepkg 7.0.0\npkgname = foo\npkgbase = foo\npkgver = 1.0-1.0\n"
                b"xdata = pkgtype=pkg\nurl = https://example.org/?a=1\n",
            ),
            (
                ".BUILDINFO",
                b"format = 2\npkgname = foo\npkgbase = foo\npkgver = 1.0-1.0\nbuildenv = check\n",
            ),
        ]))
        res = self._run_publish(env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.db").read_bytes()), ["foo"])
        self.assertEqual((self.work_dir / "failures.txt").read_text(encoding="utf-8"), "")

    def test_cross_package_filename_clobber_rejected_and_epoch_any_allowed(self):
        entries = [
            {"name": "systemd", "base": "systemd", "ver": "257-1.0", "filename": "systemd-257-1.0-x86_64.pkg.tar.zst"},
        ]
        self._put_signed_asset("arch-v3.db", make_db_tar(entries))
        self._put_signed_asset("arch-v3.files", make_db_tar(entries, include_files=True))
        orig_systemd = make_pkg_tar("systemd", "systemd", "257-1.0")
        self._put_signed_asset("systemd-257-1.0-x86_64.pkg.tar.zst", orig_systemd)
        orig_systemd_sig = (self.rel_dir / "systemd-257-1.0-x86_64.pkg.tar.zst.sig").read_bytes()
        self._put_signed_asset("state.txt", b"# generated 1000\nsystemd 257-1 ok\n")

        foo_dir = self.work_dir / "pkgs" / "pkg-foo"
        foo_dir.mkdir(parents=True)
        # 1. Valid foo .PKGINFO disguised under another published package's filename must not clobber it
        (foo_dir / "systemd-257-1.0-x86_64.pkg.tar.zst").write_bytes(make_pkg_tar("foo", "foo", "1.0-1.0"))
        res = self._run_publish({
            "NEED": '[{"base":"foo","ver":"1.0-1","tag":"1.0-1"}]',
            "NEED_PKGS": '{"foo":{"foo":"1.0-1"}}',
            "NOW": "2000",
            "TODAY": "2026-12-13",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("ERROR:", res.stderr)
        self.assertEqual((self.rel_dir / "systemd-257-1.0-x86_64.pkg.tar.zst").read_bytes(), orig_systemd)
        self.assertEqual((self.rel_dir / "systemd-257-1.0-x86_64.pkg.tar.zst.sig").read_bytes(), orig_systemd_sig)
        self.assertEqual((self.work_dir / "failures.txt").read_text(encoding="utf-8"), "foo 1.0-1 new\n")

        # 2. Disallowed arch suffix rejected
        (foo_dir / "systemd-257-1.0-x86_64.pkg.tar.zst").unlink()
        (foo_dir / "foo-1.0-1.0-i686.pkg.tar.zst").write_bytes(make_pkg_tar("foo", "foo", "1.0-1.0"))
        res = self._run_publish({
            "NEED": '[{"base":"foo","ver":"1.0-1","tag":"1.0-1"}]',
            "NEED_PKGS": '{"foo":{"foo":"1.0-1"}}',
            "NOW": "2000",
            "TODAY": "2026-12-13",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("ERROR:", res.stderr)
        self.assertFalse((self.rel_dir / "foo-1.0-1.0-i686.pkg.tar.zst").exists())
        self.assertEqual((self.work_dir / "failures.txt").read_text(encoding="utf-8"), "foo 1.0-1 new\n")

        # 3. Literal prefix check (regex metacharacters such as '+' in pkgname are matched literally)
        shutil.rmtree(self.work_dir / "pkgs")
        plus_dir = self.work_dir / "pkgs" / "pkg-foo+1"
        plus_dir.mkdir(parents=True)
        (plus_dir / "fooo1-1.0-1.0-x86_64.pkg.tar.zst").write_bytes(make_pkg_tar("foo+1", "foo+1", "1.0-1.0"))
        res = self._run_publish({
            "NEED": '[{"base":"foo+1","ver":"1.0-1","tag":"1.0-1"}]',
            "NEED_PKGS": '{"foo+1":{"foo+1":"1.0-1"}}',
            "NOW": "2000",
            "TODAY": "2026-12-13",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("ERROR:", res.stderr)
        self.assertFalse((self.rel_dir / "fooo1-1.0-1.0-x86_64.pkg.tar.zst").exists())
        self.assertEqual((self.work_dir / "failures.txt").read_text(encoding="utf-8"), "foo+1 1.0-1 new\n")

        # 4. Legit split package with epoch ':' (both normalized '.' and raw ':') and 'any' arch succeeds
        shutil.rmtree(self.work_dir / "pkgs")
        ep_dir = self.work_dir / "pkgs" / "pkg-ep"
        ep_dir.mkdir(parents=True)
        (ep_dir / "ep-docs-1.2.0-1.0-any.pkg.tar.zst").write_bytes(make_pkg_tar("ep-docs", "ep", "1:2.0-1.0"))
        (ep_dir / "ep-bin-1:2.0-1.0-x86_64.pkg.tar.zst").write_bytes(make_pkg_tar("ep-bin", "ep", "1:2.0-1.0"))
        res = self._run_publish({
            "NEED": '[{"base":"ep","ver":"1:2.0-1","tag":"1-2.0-1"}]',
            "NEED_PKGS": '{"ep":{"ep-bin":"1:2.0-1","ep-docs":"1:2.0-1"}}',
            "NOW": "2000",
            "TODAY": "2026-12-13",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue((self.rel_dir / "ep-docs-1.2.0-1.0-any.pkg.tar.zst").is_file())
        self.assertTrue((self.rel_dir / "ep-bin-1.2.0-1.0-x86_64.pkg.tar.zst").is_file())
        self.assertEqual((self.rel_dir / "systemd-257-1.0-x86_64.pkg.tar.zst").read_bytes(), orig_systemd)
        self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.db").read_bytes()), ["ep-bin", "ep-docs", "systemd"])

    def test_tilde_version_publish_and_grace_lifecycle(self):
        self._put_signed_asset("state.txt", b"# generated 1000\n")
        pkg_dir = self.work_dir / "pkgs" / "pkg-tilde"
        pkg_dir.mkdir(parents=True)
        fname = "tilde-1.0~rc1-1.0-x86_64.pkg.tar.zst"
        (pkg_dir / fname).write_bytes(make_pkg_tar("tilde", "tilde", "1.0~rc1-1.0"))

        res = self._run_publish({
            "NEED": '[{"base":"tilde","ver":"1.0~rc1-1","tag":"1.0~rc1-1"}]',
            "NEED_PKGS": '{"tilde":{"tilde":"1.0~rc1-1"}}',
            "NOW": "2000",
            "TODAY": "2026-12-13",
            "GRACE_SECONDS": "86400",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue((self.rel_dir / fname).is_file())
        self.assertTrue((self.rel_dir / f"{fname}.sig").is_file())
        self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.db").read_bytes()), ["tilde"])
        self.assertIn("tilde 1.0~rc1-1 ok checked\n", (self.rel_dir / "state.txt").read_text(encoding="utf-8"))

        res = self._run_publish({
            "PRUNE": "1",
            "STALE": '["tilde"]',
            "DROP": '["tilde"]',
            "OUTDATED": "{}",
            "NOW": "3000",
            "TODAY": "2026-12-13",
            "GRACE_SECONDS": "86400",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        state1 = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
        self.assertIn(f"# grace {fname} 89400\n", state1)
        self.assertIn(f"# grace {fname}.sig 89400\n", state1)
        self.assertTrue((self.rel_dir / fname).is_file())

        res = self._run_publish({
            "PRUNE": "1",
            "STALE": "[]",
            "DROP": "[]",
            "OUTDATED": "{}",
            "NOW": "89400",
            "TODAY": "2026-12-14",
            "GRACE_SECONDS": "86400",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse((self.rel_dir / fname).exists())
        self.assertFalse((self.rel_dir / f"{fname}.sig").exists())
        self.assertNotIn("# grace tilde", (self.rel_dir / "state.txt").read_text(encoding="utf-8"))

    def test_rejected_artifact_marks_failed_and_continues_clean_builds(self):
        orig_bad = make_pkg_tar("badpkg", "badpkg", "1.0-1.0")
        entries = [
            {"name": "badpkg", "base": "badpkg", "ver": "1.0-1.0", "filename": "badpkg-1.0-1.0-x86_64.pkg.tar.zst"},
        ]
        self._put_signed_asset("arch-v3.db", make_db_tar(entries))
        self._put_signed_asset("arch-v3.files", make_db_tar(entries, include_files=True))
        self._put_signed_asset("badpkg-1.0-1.0-x86_64.pkg.tar.zst", orig_bad)
        self._put_signed_asset(
            "state.txt",
            b"# generated 1000\nbadpkg 1.0-1 ok 1000\nbadpkg 2.0-1 failed 2026-12-12\n",
        )

        # pkg-badpkg has a valid first file followed by an unexpected second file: whole pkgbase rejected
        bad_dir = self.work_dir / "pkgs" / "pkg-badpkg"
        bad_dir.mkdir(parents=True)
        (bad_dir / "badpkg-2.0-1.0-x86_64.pkg.tar.zst").write_bytes(make_pkg_tar("badpkg", "badpkg", "2.0-1.0"))
        (bad_dir / "evil-2.0-1.0-x86_64.pkg.tar.zst").write_bytes(make_pkg_tar("evil", "badpkg", "2.0-1.0"))

        # pkg-goodpkg is clean and must still publish in the same run
        good_dir = self.work_dir / "pkgs" / "pkg-goodpkg"
        good_dir.mkdir(parents=True)
        (good_dir / "goodpkg-1.0-1.0-x86_64.pkg.tar.zst").write_bytes(make_pkg_tar("goodpkg", "goodpkg", "1.0-1.0"))

        self.gh_log.write_text("", encoding="utf-8")
        res = self._run_publish({
            "NEED": '[{"base":"badpkg","ver":"2.0-1","tag":"2.0-1"},{"base":"goodpkg","ver":"1.0-1","tag":"1.0-1"}]',
            "NEED_PKGS": '{"badpkg":{"badpkg":"2.0-1"},"goodpkg":{"goodpkg":"1.0-1"}}',
            "OUTDATED": '{"badpkg":1000}',
            "NOW": "2000",
            "TODAY": "2026-12-13",
            "GRACE_SECONDS": "86400",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("ERROR:", res.stderr)
        evs = [json.loads(ln) for ln in self.gh_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(
            evs,
            [
                {"op": "upload", "files": ["goodpkg-1.0-1.0-x86_64.pkg.tar.zst", "goodpkg-1.0-1.0-x86_64.pkg.tar.zst.sig"]},
                {"op": "upload", "files": ["arch-v3.files", "arch-v3.files.sig"]},
                {"op": "upload", "files": ["arch-v3.db", "arch-v3.db.sig"]},
                {"op": "upload", "files": ["state.txt", "state.txt.sig"]},
            ],
        )
        for rejected in (
            "badpkg-2.0-1.0-x86_64.pkg.tar.zst",
            "badpkg-2.0-1.0-x86_64.pkg.tar.zst.sig",
            "evil-2.0-1.0-x86_64.pkg.tar.zst",
            "evil-2.0-1.0-x86_64.pkg.tar.zst.sig",
        ):
            self.assertFalse((self.rel_dir / rejected).exists(), rejected)
        self.assertEqual((self.rel_dir / "badpkg-1.0-1.0-x86_64.pkg.tar.zst").read_bytes(), orig_bad)
        self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.db").read_bytes()), ["badpkg", "goodpkg"])
        self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.files").read_bytes()), ["badpkg", "goodpkg"])
        state = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
        self.assertIn("badpkg 1.0-1 ok 1000\n", state)
        self.assertIn("badpkg 2.0-1 failed 2026-12-13\n", state)
        self.assertIn("goodpkg 1.0-1 ok checked\n", state)
        self.assertEqual((self.work_dir / "failures.txt").read_text(encoding="utf-8"), "badpkg 2.0-1 new\n")

    def test_publish_rejects_nocheck_build_without_buildopts_entry_and_allows_opted_out(self):
        orig_foo = make_pkg_tar("foo", "foo", "1.0-1.0")
        entries = [
            {"name": "foo", "base": "foo", "ver": "1.0-1.0", "filename": "foo-1.0-1.0-x86_64.pkg.tar.zst"},
        ]
        self._put_signed_asset("arch-v3.db", make_db_tar(entries))
        self._put_signed_asset("arch-v3.files", make_db_tar(entries, include_files=True))
        self._put_signed_asset("foo-1.0-1.0-x86_64.pkg.tar.zst", orig_foo)
        self._put_signed_asset("state.txt", b"# generated 1000\nfoo 1.0-1 ok 1000\n")

        foo_dir = self.work_dir / "pkgs" / "pkg-foo"
        foo_dir.mkdir(parents=True)
        (foo_dir / "foo-2.0-1.0-x86_64.pkg.tar.zst").write_bytes(
            make_pkg_tar("foo", "foo", "2.0-1.0", buildenv=("!distcc", "color", "!ccache", "!sign", "!check"))
        )
        good_dir = self.work_dir / "pkgs" / "pkg-good"
        good_dir.mkdir(parents=True)
        (good_dir / "good-1.0-1.0-x86_64.pkg.tar.zst").write_bytes(make_pkg_tar("good", "good", "1.0-1.0"))

        res = self._run_publish({
            "NEED": '[{"base":"foo","ver":"2.0-1","tag":"2.0-1"},{"base":"good","ver":"1.0-1","tag":"1.0-1"}]',
            "NEED_PKGS": '{"foo":{"foo":"2.0-1"},"good":{"good":"1.0-1"}}',
            "OUTDATED": '{"foo":1000}',
            "NOW": "2000",
            "TODAY": "2026-12-13",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("skipped check()", res.stderr)
        self.assertFalse((self.rel_dir / "foo-2.0-1.0-x86_64.pkg.tar.zst").exists())
        self.assertFalse((self.rel_dir / "foo-2.0-1.0-x86_64.pkg.tar.zst.sig").exists())
        self.assertEqual((self.rel_dir / "foo-1.0-1.0-x86_64.pkg.tar.zst").read_bytes(), orig_foo)
        self.assertTrue((self.rel_dir / "good-1.0-1.0-x86_64.pkg.tar.zst").is_file())
        self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.db").read_bytes()), ["foo", "good"])
        state = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
        self.assertIn("foo 1.0-1 ok 1000\n", state)
        self.assertIn("foo 2.0-1 failed 2026-12-13\n", state)
        self.assertIn("good 1.0-1 ok checked\n", state)
        self.assertEqual((self.work_dir / "failures.txt").read_text(encoding="utf-8"), "foo 2.0-1 new\n")

        # With an explicit nocheck <reason> entry in buildopts.conf, foo 2.0-1 is allowed to publish
        self.buildopts_file.write_text("foo\tnocheck\tupstream tests require GPU\n", encoding="utf-8")
        res = self._run_publish({
            "NEED": '[{"base":"foo","ver":"2.0-1","tag":"2.0-1"}]',
            "NEED_PKGS": '{"foo":{"foo":"2.0-1"}}',
            "OUTDATED": '{"foo":1000}',
            "NOW": "3000",
            "TODAY": "2026-12-13",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue((self.rel_dir / "foo-2.0-1.0-x86_64.pkg.tar.zst").is_file())
        self.assertTrue((self.rel_dir / "foo-2.0-1.0-x86_64.pkg.tar.zst.sig").is_file())
        state2 = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
        self.assertIn("foo 2.0-1 ok checked\n", state2)
        self.assertNotIn("foo 2.0-1 failed", state2)
        self.assertEqual((self.work_dir / "failures.txt").read_text(encoding="utf-8"), "")

    def test_publish_buildinfo_antispoofing_and_malformed_buildopts_rejected(self):
        self._put_signed_asset("state.txt", b"# generated 1000\n")
        pkg_dir = self.work_dir / "pkgs" / "pkg-foo"
        pkg_dir.mkdir(parents=True)
        pkg_path = pkg_dir / "foo-1.0-1.0-x86_64.pkg.tar.zst"
        env = {
            "NEED": '[{"base":"foo","ver":"1.0-1","tag":"1.0-1"}]',
            "NEED_PKGS": '{"foo":{"foo":"1.0-1"}}',
            "NOW": "2000",
            "TODAY": "2026-12-13",
        }
        valid_pkginfo = b"pkgname = foo\npkgbase = foo\npkgver = 1.0-1.0\n"
        bad_cases = [
            ("missing_buildinfo", [(".PKGINFO", valid_pkginfo)]),
            ("dup_buildinfo", [
                (".PKGINFO", valid_pkginfo),
                (".BUILDINFO", b"buildenv = check\n"),
                (".BUILDINFO", b"buildenv = !check\n"),
            ]),
            ("dot_slash_buildinfo", [
                (".PKGINFO", valid_pkginfo),
                (".BUILDINFO", b"buildenv = check\n"),
                ("./.BUILDINFO", b"buildenv = !check\n"),
            ]),
            ("nul_byte_buildinfo", [
                (".PKGINFO", valid_pkginfo),
                (".BUILDINFO", b"buildenv = check\n\x00buildenv = !check\n"),
            ]),
            ("missing_check_in_buildenv", [
                (".PKGINFO", valid_pkginfo),
                (".BUILDINFO", b"format = 2\nbuildenv = color\n"),
            ]),
            ("conflicting_check_and_nocheck", [
                (".PKGINFO", valid_pkginfo),
                (".BUILDINFO", b"buildenv = check\nbuildenv = !check\n"),
            ]),
            ("malformed_buildenv_nospace", [
                (".PKGINFO", valid_pkginfo),
                (".BUILDINFO", b"buildenv=check\n"),
            ]),
            ("malformed_buildenv_cr", [
                (".PKGINFO", valid_pkginfo),
                (".BUILDINFO", b"buildenv = check\r\n"),
            ]),
        ]
        for label, members in bad_cases:
            pkg_path.write_bytes(make_raw_pkg_tar(members))
            res = self._run_publish(env)
            self.assertEqual(res.returncode, 0, f"{label}: {res.stderr}")
            self.assertIn("ERROR:", res.stderr, label)
            self.assertFalse((self.rel_dir / "foo-1.0-1.0-x86_64.pkg.tar.zst").exists(), label)
            self.assertFalse((self.rel_dir / "foo-1.0-1.0-x86_64.pkg.tar.zst.sig").exists(), label)
            self.assertFalse((self.rel_dir / "arch-v3.db").exists(), label)
            self.assertEqual((self.work_dir / "failures.txt").read_text(encoding="utf-8"), "foo 1.0-1 new\n", label)
            state = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
            self.assertIn("foo 1.0-1 failed 2026-12-13\n", state, label)
            self.assertNotIn("foo 1.0-1 ok", state, label)

        # Malformed or missing buildopts.conf fails closed (aborts publish)
        pkg_path.write_bytes(make_pkg_tar("foo", "foo", "1.0-1.0"))
        bad_conf = self.work_dir / "bad-buildopts.conf"
        for label, content in [
            ("missing_file", None),
            ("nocheck_no_tab", "foo\tnocheck\n"),
            ("nocheck_empty_reason", "foo\tnocheck\t\n"),
            ("nocheck_spaces_reason", "foo\tnocheck\t   \t \n"),
            ("unknown_tool", "foo\tbadtool\targ\n"),
            ("space_separated", "foo nocheck reason\n"),
        ]:
            call_env = dict(env)
            if content is None:
                call_env["BUILDOPTS_FILE"] = str(self.work_dir / "does-not-exist.conf")
            else:
                bad_conf.write_text(content, encoding="utf-8")
                call_env["BUILDOPTS_FILE"] = str(bad_conf)
            res = self._run_publish(call_env)
            self.assertNotEqual(res.returncode, 0, f"expected fail-closed for {label}")
            self.assertIn("ERROR:", res.stderr, label)
            self.assertFalse((self.rel_dir / "foo-1.0-1.0-x86_64.pkg.tar.zst").exists(), label)
            self.assertFalse((self.rel_dir / "arch-v3.db").exists(), label)


class TestBuildCheckAndBuildopts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        write_py_shim(self.bin_dir, "sudo", SUDO_SHIM_CODE)
        write_py_shim(self.bin_dir, "git", GIT_SHIM_CODE)
        write_py_shim(self.bin_dir, "pacman", PACMAN_SHIM_CODE)
        write_py_shim(self.bin_dir, "makepkg", MAKEPKG_SHIM_CODE)
        self.run_idx = 0

    def _run_build(self, base, tag, buildopts_text="", buildopts_path=None, extra_env=None):
        self.run_idx += 1
        run_dir = self.root / f"run-{self.run_idx}"
        etc_dir = run_dir / "etc"
        conf_d = etc_dir / "makepkg.conf.d"
        builder_home = run_dir / "builder"
        wrapper_dir = run_dir / "local-bin"
        tmp_dir = run_dir / "tmp"
        out_dir = run_dir / "out"
        for d in (conf_d, builder_home, wrapper_dir, tmp_dir, out_dir):
            d.mkdir(parents=True)
        makepkg_conf = etc_dir / "makepkg.conf"
        makepkg_conf.write_text(
            'CFLAGS="-march=x86-64 -mtune=generic -O2 -pipe"\n'
            'CXXFLAGS="$CFLAGS"\n'
            'BUILDENV=(!distcc color !ccache check !sign)\n'
            'OPTIONS=(strip docs !libtool !staticlibs emptydirs zipman purge debug lto)\n',
            encoding="utf-8",
        )
        if buildopts_path is None:
            buildopts_path = run_dir / "buildopts.conf"
            buildopts_path.write_text(buildopts_text, encoding="utf-8")
        makepkg_log = run_dir / "makepkg.jsonl"
        pacman_log = run_dir / "pacman.jsonl"
        ver, _, rel = tag.rpartition("-")
        env = {
            "PATH": f"{self.bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "SKIP_CONTAINER_SETUP": "1",
            "OUT_DIR": str(out_dir),
            "BUILDOPTS_FILE": str(buildopts_path),
            "MAKEPKG_CONF": str(makepkg_conf),
            "MAKEPKG_CONF_D": str(conf_d),
            "BUILDER_HOME": str(builder_home),
            "WRAPPER_DIR": str(wrapper_dir),
            "BUILD_TMP_DIR": str(tmp_dir),
            "MOCK_PKGBASE": base,
            "MOCK_PKGVER": ver or "1.0",
            "MOCK_PKGREL": rel or "1",
            "MOCK_MAKEPKG_LOG": str(makepkg_log),
            "MOCK_PACMAN_LOG": str(pacman_log),
        }
        if extra_env:
            env.update(extra_env)
        res = subprocess.run(
            ["bash", str(BUILD_SH), base, tag],
            cwd=run_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        mk_calls = (
            [json.loads(ln) for ln in makepkg_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if makepkg_log.is_file()
            else []
        )
        pm_calls = (
            [json.loads(ln) for ln in pacman_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if pacman_log.is_file()
            else []
        )
        return res, out_dir, mk_calls, pm_calls

    def _read_buildinfo(self, pkg_path):
        with tarfile.open(pkg_path, "r:*") as t:
            f = t.extractfile(".BUILDINFO")
            self.assertIsNotNone(f)
            assert f is not None
            return f.read().decode("utf-8")

    def test_build_runs_check_by_default_and_failing_check_aborts_without_artifacts(self):
        res, out_dir, mk_calls, _ = self._run_build("foo", "1.0-1")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("--check", mk_calls[-1])
        self.assertNotIn("--nocheck", mk_calls[-1])
        pkgs = sorted(out_dir.glob("*.pkg.tar.zst"))
        self.assertEqual([p.name for p in pkgs], ["foo-1.0-1.0-x86_64.pkg.tar.zst"])
        bi = self._read_buildinfo(pkgs[0])
        self.assertIn("buildenv = check\n", bi)
        self.assertNotIn("buildenv = !check\n", bi)

        # Failing check() aborts the build and produces zero artifacts
        res, out_dir, mk_calls, _ = self._run_build("foo", "1.0-1", extra_env={"MOCK_CHECK_FAIL": "1"})
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("failure occurred in check()", res.stderr)
        self.assertIn("--check", mk_calls[-1])
        self.assertEqual(list(out_dir.glob("*.pkg.tar.zst")), [])

    def test_build_nocheck_opt_out_parsing_and_missing_reason_rejected(self):
        conf = (
            "# valid opt-out alongside deps and makepkg\n"
            "foo\tdeps\textra-dep\n"
            'foo\tmakepkg\tCFLAGS+=" -O2"\n'
            "foo\tnocheck\tupstream suite needs GPU\n"
        )
        res, out_dir, mk_calls, pm_calls = self._run_build(
            "foo", "1.0-1", buildopts_text=conf, extra_env={"MOCK_CHECK_FAIL": "1"},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("--nocheck", mk_calls[-1])
        self.assertNotIn("--check", mk_calls[-1])
        self.assertTrue(any("extra-dep" in call for call in pm_calls))
        pkgs = sorted(out_dir.glob("*.pkg.tar.zst"))
        self.assertEqual([p.name for p in pkgs], ["foo-1.0-1.0-x86_64.pkg.tar.zst"])
        bi = self._read_buildinfo(pkgs[0])
        self.assertIn("buildenv = !check\n", bi)
        self.assertNotIn("buildenv = check\n", bi)

        bad_configs = [
            ("nocheck_no_tab", "foo\tnocheck\n"),
            ("nocheck_empty_reason", "foo\tnocheck\t\n"),
            ("nocheck_whitespace_reason", "foo\tnocheck\t   \t \n"),
            ("nocheck_other_pkg_missing_reason", "other\tnocheck\n"),
            ("unknown_tool", "foo\tunknown\targ\n"),
            ("space_separated", "foo nocheck needs GPU\n"),
            ("makepkg_bypass_buildenv", "foo\tmakepkg\tBUILDENV+=(!check)\n"),
        ]
        for label, text in bad_configs:
            res, out_dir, _, _ = self._run_build("foo", "1.0-1", buildopts_text=text)
            self.assertNotEqual(res.returncode, 0, f"expected fail-closed for {label}")
            self.assertIn("ERROR:", res.stderr, label)
            self.assertEqual(list(out_dir.glob("*.pkg.tar.zst")), [], label)

        res, out_dir, _, _ = self._run_build("foo", "1.0-1", buildopts_path=self.root / "missing-buildopts.conf")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ERROR:", res.stderr)
        self.assertEqual(list(out_dir.glob("*.pkg.tar.zst")), [])

    def test_repo_buildopts_default_nocheck_list_is_empty_and_valid(self):
        nocheck_entries = []
        for raw in BUILDOPTS_CONF.read_text(encoding="utf-8").splitlines():
            if not raw.strip() or raw.lstrip().startswith("#"):
                continue
            parts = raw.split("\t", 2)
            self.assertEqual(len(parts), 3, f"expected 3 tab-separated columns: {raw!r}")
            pkgbase, tool, args = parts
            self.assertTrue(pkgbase.strip(), raw)
            self.assertIn(tool, {"meson", "cmake", "deps", "makepkg", "nocheck"}, raw)
            self.assertTrue(args.strip(), raw)
            if tool == "nocheck":
                nocheck_entries.append((pkgbase, args))
        self.assertEqual(nocheck_entries, [])

        for base, tag in (("foo", "1.0-1"), ("systemd", "257-1")):
            res, out_dir, mk_calls, _ = self._run_build(base, tag, buildopts_path=BUILDOPTS_CONF)
            self.assertEqual(res.returncode, 0, f"{base}: {res.stderr}")
            self.assertIn("--check", mk_calls[-1], base)
            self.assertNotIn("--nocheck", mk_calls[-1], base)
            pkgs = sorted(out_dir.glob("*.pkg.tar.zst"))
            self.assertEqual(len(pkgs), 1, base)
            bi = self._read_buildinfo(pkgs[0])
            self.assertIn("buildenv = check\n", bi, base)
            self.assertNotIn("buildenv = !check\n", bi, base)

    def test_build_to_publish_end_to_end_check_consistency(self):
        pub_bin = self.root / "pub_bin"
        rel_dir = self.root / "rel"
        pub_work = self.root / "pub_work"
        gh_log = self.root / "pub_gh.jsonl"
        for d in (pub_bin, rel_dir, pub_work):
            d.mkdir()
        write_py_shim(pub_bin, "gh", GH_SHIM_CODE)
        write_py_shim(pub_bin, "gpg", GPG_SHIM_CODE)
        write_py_shim(pub_bin, "repo-remove", REPO_REMOVE_SHIM_CODE)
        write_py_shim(pub_bin, "repo-add", REPO_ADD_SHIM_CODE)
        if shutil.which("jq") is None:
            write_py_shim(pub_bin, "jq", JQ_SHIM_CODE)

        def put_signed(name, data):
            (rel_dir / name).write_bytes(data)
            (rel_dir / f"{name}.sig").write_bytes(mock_sig(data))

        def run_pub(extra_env):
            repo_sub = pub_work / "repo"
            if repo_sub.exists():
                shutil.rmtree(repo_sub)
            env = {
                "PATH": f"{pub_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "SKIP_PACMAN_INSTALL": "1",
                "GITHUB_REPOSITORY": "owner/arch-v3-repo",
                "GPG_PRIVATE_KEY": "MOCK-PRIVATE-KEY",
                "MOCK_RELEASE_DIR": str(rel_dir),
                "MOCK_GH_LOG": str(gh_log),
            }
            env.update(extra_env)
            return subprocess.run(
                ["bash", str(PUBLISH_SH)],
                cwd=pub_work,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )

        orig_baz = make_pkg_tar("baz", "baz", "1.0-1.0")
        entries = [{"name": "baz", "base": "baz", "ver": "1.0-1.0", "filename": "baz-1.0-1.0-x86_64.pkg.tar.zst"}]
        put_signed("arch-v3.db", make_db_tar(entries))
        put_signed("arch-v3.files", make_db_tar(entries, include_files=True))
        put_signed("baz-1.0-1.0-x86_64.pkg.tar.zst", orig_baz)
        put_signed("state.txt", b"# generated 1000\nbaz 1.0-1 ok 1000\n")

        # 1. foo built with nocheck, bar built with check, baz fails check()
        res_foo, out_foo, _, _ = self._run_build("foo", "1.0-1", buildopts_text="foo\tnocheck\trequires GPU\n")
        self.assertEqual(res_foo.returncode, 0, res_foo.stderr)
        res_bar, out_bar, _, _ = self._run_build("bar", "1.0-1")
        self.assertEqual(res_bar.returncode, 0, res_bar.stderr)
        res_baz, out_baz, _, _ = self._run_build("baz", "2.0-1", extra_env={"MOCK_CHECK_FAIL": "1"})
        self.assertNotEqual(res_baz.returncode, 0)
        self.assertEqual(list(out_baz.glob("*.pkg.tar.zst")), [])

        for base, src_out in (("foo", out_foo), ("bar", out_bar)):
            dst = pub_work / "pkgs" / f"pkg-{base}"
            dst.mkdir(parents=True)
            for p in src_out.glob("*.pkg.tar.zst"):
                shutil.copyfile(p, dst / p.name)

        # Publish with empty buildopts.conf: bar publishes, foo rejected (no nocheck), baz stays at 1.0-1
        pub_conf = pub_work / "buildopts.conf"
        pub_conf.write_text("", encoding="utf-8")
        res = run_pub({
            "NEED": '[{"base":"foo","ver":"1.0-1","tag":"1.0-1"},{"base":"bar","ver":"1.0-1","tag":"1.0-1"},{"base":"baz","ver":"2.0-1","tag":"2.0-1"}]',
            "NEED_PKGS": '{"foo":{"foo":"1.0-1"},"bar":{"bar":"1.0-1"},"baz":{"baz":"2.0-1"}}',
            "OUTDATED": '{"baz":1000}',
            "NOW": "2000",
            "TODAY": "2026-12-13",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("skipped check()", res.stderr)
        self.assertTrue((rel_dir / "bar-1.0-1.0-x86_64.pkg.tar.zst").is_file())
        self.assertFalse((rel_dir / "foo-1.0-1.0-x86_64.pkg.tar.zst").exists())
        self.assertFalse((rel_dir / "baz-2.0-1.0-x86_64.pkg.tar.zst").exists())
        self.assertEqual((rel_dir / "baz-1.0-1.0-x86_64.pkg.tar.zst").read_bytes(), orig_baz)
        self.assertEqual(db_pkg_names((rel_dir / "arch-v3.db").read_bytes()), ["bar", "baz"])
        state = (rel_dir / "state.txt").read_text(encoding="utf-8")
        self.assertIn("bar 1.0-1 ok checked\n", state)
        self.assertIn("foo 1.0-1 failed 2026-12-13\n", state)
        self.assertIn("baz 1.0-1 ok 1000\n", state)
        self.assertIn("baz 2.0-1 failed 2026-12-13\n", state)
        self.assertEqual((pub_work / "failures.txt").read_text(encoding="utf-8"), "foo 1.0-1 new\nbaz 2.0-1 new\n")

        # Once publish.sh sees foo's nocheck <reason> entry, foo publishes cleanly
        pub_conf.write_text("foo\tnocheck\trequires GPU\n", encoding="utf-8")
        res = run_pub({
            "NEED": '[{"base":"foo","ver":"1.0-1","tag":"1.0-1"}]',
            "NEED_PKGS": '{"foo":{"foo":"1.0-1"}}',
            "OUTDATED": '{"baz":1000}',
            "NOW": "3000",
            "TODAY": "2026-12-13",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue((rel_dir / "foo-1.0-1.0-x86_64.pkg.tar.zst").is_file())
        self.assertEqual(db_pkg_names((rel_dir / "arch-v3.db").read_bytes()), ["bar", "baz", "foo"])
        self.assertIn("foo 1.0-1 ok checked\n", (rel_dir / "state.txt").read_text(encoding="utf-8"))
        self.assertEqual((pub_work / "failures.txt").read_text(encoding="utf-8"), "")


class TestLocalConcurrencyAndUnitConfig(unittest.TestCase):
    def test_systemd_units_use_static_user_for_accept_yes_template(self):
        service = (REPO_ROOT / "local" / "arch-v3-local@.service").read_text(encoding="utf-8")
        sock = (REPO_ROOT / "local" / "arch-v3-local.socket").read_text(encoding="utf-8")
        sysusers = (REPO_ROOT / "local" / "arch-v3-local.sysusers").read_text(encoding="utf-8")
        readme = (REPO_ROOT / "local" / "README.md").read_text(encoding="utf-8")

        self.assertIn("Accept=yes", sock)
        self.assertNotIn("DynamicUser=yes", service)
        self.assertIn("User=arch-v3-local", service)
        self.assertIn("Group=arch-v3-local", service)
        self.assertIn("NoNewPrivileges=yes", service)
        self.assertIn("CacheDirectory=arch-v3-local", service)
        self.assertIn("CacheDirectoryMode=0700", service)
        self.assertIn("UMask=0077", service)
        self.assertIn("u arch-v3-local -", sysusers)
        self.assertIn("local/arch-v3-local.sysusers", readme)
        self.assertIn("systemd-sysusers", readme)

    def test_concurrent_served_writes_and_reads_preserve_all_entries(self):
        mod = load_local_module()
        with tempfile.TemporaryDirectory() as tmp:
            mod.CACHE = Path(tmp)
            now = 1_700_000_000
            num_writers = 8
            num_readers = 8
            barrier = threading.Barrier(num_writers + num_readers)
            errors = []

            def writer(idx):
                try:
                    barrier.wait(timeout=5)
                    for j in range(5):
                        mod.write_served([f"pkg-{idx}-{j}-1.0-1.0-x86_64.pkg.tar.zst"], now=now)
                except Exception as ex:
                    errors.append(ex)

            def reader():
                try:
                    barrier.wait(timeout=5)
                    for _ in range(10):
                        s = mod.served(now=now)
                        self.assertIsInstance(s, set)
                except Exception as ex:
                    errors.append(ex)

            threads = [threading.Thread(target=writer, args=(i,)) for i in range(num_writers)]
            threads += [threading.Thread(target=reader) for _ in range(num_readers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
                self.assertFalse(t.is_alive())
            self.assertEqual(errors, [])
            expected = {
                f"pkg-{i}-{j}-1.0-1.0-x86_64.pkg.tar.zst"
                for i in range(num_writers)
                for j in range(5)
            }
            self.assertEqual(mod.served(now=now), expected)

    def test_load_served_map_logs_permission_and_corrupt_errors_not_missing(self):
        mod = load_local_module()
        with tempfile.TemporaryDirectory() as tmp:
            mod.CACHE = Path(tmp)
            logged = []
            with mock.patch.object(mod, "log", side_effect=logged.append):
                # Missing served.json on first run is silent
                self.assertEqual(mod._load_served_map(1_700_000_000), {})
                self.assertEqual(logged, [])

                # Corrupt JSON logs error and fails safe to {}
                (Path(tmp) / "served.json").write_text("{corrupt", encoding="utf-8")
                self.assertEqual(mod._load_served_map(1_700_000_000), {})
                self.assertEqual(len(logged), 1)
                self.assertIn("served.json: ERROR", logged[0])

                # PermissionError logs error instead of silently returning {}
                logged.clear()
                with mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")):
                    self.assertEqual(mod._load_served_map(1_700_000_000), {})
                self.assertEqual(len(logged), 1)
                self.assertIn("PermissionError", logged[0])


class TestLocalFetchCacheAndZstd(unittest.TestCase):
    def setUp(self):
        self.mod = load_local_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.cache_dir = root / "cache"
        self.sync_dir = root / "sync"
        self.cache_dir.mkdir()
        self.sync_dir.mkdir()
        self.mod.CACHE = self.cache_dir
        self.mod.SYNC = self.sync_dir

    @staticmethod
    def _fake_resp(body, headers=None):
        class FakeResp:
            def __init__(self, data, hdrs):
                self._bio = io.BytesIO(data)
                self.headers = dict(hdrs or {})

            def read(self, n=-1):
                return self._bio.read(n)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        return FakeResp(body, headers)

    def test_fetch_skips_cache_write_without_valid_last_modified(self):
        url = "https://example.invalid/core.db"
        cpath = self.cache_dir / "arch-core.db"
        lm_str = "Sun, 06 Nov 1994 08:49:37 GMT"
        lm_ts = email.utils.parsedate_to_datetime(lm_str).timestamp()

        # 1. Missing, malformed, or timezone-less Last-Modified must not write cache
        for hdrs in ({}, {"Last-Modified": "not-a-date"}, {"Last-Modified": "Sun Nov  6 08:49:37 1994"}):
            with mock.patch.object(self.mod._opener, "open", return_value=self._fake_resp(b"payload-nocache", hdrs)):
                got = self.mod.fetch(url, cache="arch-core.db")
            self.assertEqual(got, b"payload-nocache")
            self.assertFalse(cpath.exists(), f"cache should not be written for headers={hdrs!r}")
            self.assertEqual(list(self.cache_dir.iterdir()), [])

        # 2. Valid Last-Modified writes cache with exact Last-Modified mtime
        with mock.patch.object(
            self.mod._opener, "open", return_value=self._fake_resp(b"payload-cached", {"Last-Modified": lm_str}),
        ):
            got = self.mod.fetch(url, cache="arch-core.db")
        self.assertEqual(got, b"payload-cached")
        self.assertTrue(cpath.is_file())
        self.assertEqual(cpath.read_bytes(), b"payload-cached")
        self.assertEqual(int(cpath.stat().st_mtime), int(lm_ts))

        # 3. Subsequent request sends If-Modified-Since and returns cached bytes on 304
        seen_ims = []

        def open_304(req, timeout=None):
            seen_ims.append({k.lower(): v for k, v in req.header_items()}.get("if-modified-since"))
            raise urllib.error.HTTPError(url, 304, "Not Modified", {}, None)

        with mock.patch.object(self.mod._opener, "open", side_effect=open_304):
            self.assertEqual(self.mod.fetch(url, cache="arch-core.db"), b"payload-cached")
        self.assertEqual(seen_ims, [lm_str])

        # 4. Subsequent 200 without Last-Modified removes stale cache and returns fresh data
        with mock.patch.object(self.mod._opener, "open", return_value=self._fake_resp(b"payload-fresh", {})):
            self.assertEqual(self.mod.fetch(url, cache="arch-core.db"), b"payload-fresh")
        self.assertFalse(cpath.exists())

        # 5. keep_set() works cleanly when Arch CDN omits Last-Modified (never reads stale cache)
        for repo in self.mod.CACHYOS_REPOS:
            (self.sync_dir / f"{repo}.db").write_bytes(make_db_tar([{"name": f"only-{repo}", "ver": "1.0-1"}]))
        v3db = self.mod.read_db(make_db_tar([{"name": "demo", "ver": "1.0-1.0"}]))
        arch_core_v1 = make_db_tar([{"name": "demo", "ver": "1.0-1"}])
        arch_core_v2 = make_db_tar([{"name": "demo", "ver": "2.0-1"}])
        arch_extra = make_db_tar([{"name": "other", "ver": "1.0-1"}])
        cur_core = [arch_core_v1]

        def open_arch(req, timeout=None):
            if req.full_url == self.mod.ARCH.format("core"):
                return self._fake_resp(cur_core[0], {})
            if req.full_url == self.mod.ARCH.format("extra"):
                return self._fake_resp(arch_extra, {})
            raise urllib.error.URLError("offline")

        with mock.patch.object(self.mod._opener, "open", side_effect=open_arch), \
             mock.patch.object(self.mod, "upstream_state",
                               return_value={"published": {"demo": "1.0-1"}, "timeouts": {}}), \
             mock.patch.object(self.mod, "log", lambda _msg: None):
            self.assertEqual(self.mod.keep_set(v3db, now=1_700_000_000), {"demo-1.0-1.0"})
            self.assertFalse((self.cache_dir / "arch-core.db").exists())
            self.assertFalse((self.cache_dir / "arch-extra.db").exists())
            cur_core[0] = arch_core_v2
            self.assertEqual(self.mod.keep_set(v3db, now=1_700_000_000), set())

    def test_zstd_db_fixture_read_and_build(self):
        if self.mod._stdlib_zstd is None and shutil.which("zstd", path="/usr/bin:/bin") is None:
            self.skipTest("neither Python 3.14 compression.zstd nor /usr/bin/zstd available")

        cachy_map = {
            "cachyos-v3": [{"name": "cachy-pkg", "ver": "1.0-1"}],
            "cachyos-core-v3": [{"name": "cachy-core-only", "ver": "1.0-1"}],
            "cachyos-extra-v3": [{"name": "cachy-extra-only", "ver": "1.0-1"}],
            "cachyos": [{"name": "cachy-base-only", "ver": "1.0-1"}],
        }
        for repo, entries in cachy_map.items():
            (self.sync_dir / f"{repo}.db").write_bytes(make_db_tar(entries, compress="zst"))

        v3_entries = [
            {"name": "mine", "ver": "1.0-1.0"},
            {"name": "cachy-pkg", "ver": "1.0-1.0"},
        ]
        v3_db_zst = make_db_tar(v3_entries, compress="zst")
        v3_files_zst = make_db_tar(v3_entries, include_files=True, compress="zst")
        self.assertTrue(v3_db_zst.startswith(self.mod.ZSTD_MAGIC))

        if self.mod._stdlib_zstd is not None:
            tar_buf = io.BytesIO()
            with tarfile.open(fileobj=tar_buf, mode="w:") as t:
                di = tarfile.TarInfo("mine-1.0-1.0")
                di.type = tarfile.DIRTYPE
                t.addfile(di)
                desc = b"%NAME%\nmine\n\n%VERSION%\n1.0-1.0\n\n"
                fi = tarfile.TarInfo("mine-1.0-1.0/desc")
                fi.size = len(desc)
                t.addfile(fi, io.BytesIO(desc))
            parsed_comp = self.mod.read_db(self.mod._stdlib_zstd.compress(tar_buf.getvalue()))
            self.assertEqual(sorted(parsed_comp.keys()), ["mine-1.0-1.0"])

        remote = {
            self.mod.ARCH.format("core"): make_db_tar([{"name": "mine", "ver": "1.0-1"}]),
            self.mod.ARCH.format("extra"): make_db_tar([{"name": "cachy-pkg", "ver": "1.0-1"}]),
            self.mod.GH + "arch-v3.db": v3_db_zst,
            self.mod.GH + "arch-v3.db.sig": mock_sig(v3_db_zst),
            self.mod.GH + "arch-v3.files": v3_files_zst,
            self.mod.GH + "arch-v3.files.sig": mock_sig(v3_files_zst),
        }
        state = b"# generated 1700000000\nmine 1.0-1 ok checked2\ncachy-pkg 1.0-1 ok checked2\n"
        remote[self.mod.GH + "state.txt"] = state
        remote[self.mod.GH + "state.txt.sig"] = mock_sig(state)

        def fake_fetch(url, cache=None):
            val = remote[url]
            if cache:
                (self.cache_dir / cache).write_bytes(val)
            return val

        with mock.patch.object(self.mod, "fetch", side_effect=fake_fetch), \
             mock.patch.object(self.mod, "verify", side_effect=lambda d, s: s == mock_sig(d)), \
             mock.patch.object(self.mod, "log", lambda _msg: None):
            self.assertEqual(db_pkg_names(self.mod.build("db", now=1_700_000_000)), ["mine"])
            self.assertEqual(db_pkg_names(self.mod.build("files", now=1_700_000_000)), ["mine"])

            bad_zst = self.mod.ZSTD_MAGIC + b"\xff\xff\xffcorrupt"
            with self.assertRaises(tarfile.ReadError):
                self.mod.read_db(bad_zst)
            remote[self.mod.GH + "arch-v3.db"] = bad_zst
            remote[self.mod.GH + "arch-v3.db.sig"] = mock_sig(bad_zst)
            self.assertEqual(db_pkg_names(self.mod.build("db", now=1_700_000_000)), [])

    def test_zstd_fallback_path_and_bomb_limit(self):
        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w:") as t:
            di = tarfile.TarInfo("foo-1.0-1.0")
            di.type = tarfile.DIRTYPE
            t.addfile(di)
            desc = b"%NAME%\nfoo\n\n%VERSION%\n1.0-1.0\n\n"
            fi = tarfile.TarInfo("foo-1.0-1.0/desc")
            fi.size = len(desc)
            t.addfile(fi, io.BytesIO(desc))
        raw_tar = tar_buf.getvalue()
        zst_bytes = zstd_wrap_raw(raw_tar)
        real_tar_open = tarfile.open

        def no_zst_open(*args, **kwargs):
            if kwargs.get("mode") == "r:*":
                raise tarfile.ReadError("simulated pre-3.14 tarfile")
            return real_tar_open(*args, **kwargs)

        class FakeProc:
            def __init__(self, out_bytes, err_bytes=b"", rc=0):
                self.stdout = io.BytesIO(out_bytes)
                self.stderr = io.BytesIO(err_bytes)
                self._rc = rc
                self.killed = False
                self.waited = False

            def wait(self, timeout=None):
                self.waited = True
                return self._rc

            def kill(self):
                self.killed = True

        with mock.patch.object(self.mod, "_stdlib_zstd", None), \
             mock.patch.object(self.mod.tarfile, "open", side_effect=no_zst_open):
            if shutil.which("zstd", path="/usr/bin:/bin"):
                parsed = self.mod.read_db(zst_bytes)
                self.assertEqual(sorted(parsed.keys()), ["foo-1.0-1.0"])
                self.assertEqual(self.mod.field(parsed["foo-1.0-1.0"], "NAME"), "foo")

            ok_proc = FakeProc(raw_tar, b"", 0)
            with mock.patch.object(self.mod.subprocess, "Popen", return_value=ok_proc):
                parsed = self.mod.read_db(zst_bytes)
            self.assertEqual(sorted(parsed.keys()), ["foo-1.0-1.0"])
            self.assertTrue(ok_proc.stdout.closed and ok_proc.stderr.closed)

            err_proc = FakeProc(b"", b"corrupt frame", 1)
            with mock.patch.object(self.mod.subprocess, "Popen", return_value=err_proc):
                with self.assertRaises(tarfile.ReadError):
                    self.mod.read_db(zst_bytes)
            self.assertTrue(err_proc.stdout.closed and err_proc.stderr.closed)

            bomb_proc = FakeProc(b"A" * 2048, b"", 0)
            with mock.patch.object(self.mod, "MAX_TAR_BYTES", 1024), \
                 mock.patch.object(self.mod.subprocess, "Popen", return_value=bomb_proc):
                with self.assertRaises(ValueError):
                    self.mod.read_db(zst_bytes)
            self.assertTrue(bomb_proc.killed)
            self.assertTrue(bomb_proc.waited)
            self.assertTrue(bomb_proc.stdout.closed and bomb_proc.stderr.closed)


class TestUpdateListFailureHandling(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.work_dir = self.root / "repo"
        self.bin_dir = self.root / "bin"
        self.db_dir = self.root / "db"
        self.sync_dir = self.db_dir / "sync"
        self.local_dir = self.root / "local"
        for d in (self.work_dir, self.bin_dir, self.sync_dir, self.local_dir):
            d.mkdir(parents=True)
        self.script = self.work_dir / "update-list.sh"
        shutil.copyfile(UPDATE_LIST_SH, self.script)
        write_py_shim(self.bin_dir, "pacman", UPDATE_PACMAN_SHIM_CODE)
        write_py_shim(self.bin_dir, "git", UPDATE_GIT_SHIM_CODE)
        write_py_shim(self.bin_dir, "vercmp", VERCMP_SHIM_CODE)
        self.elf_file = self.root / "native.bin"
        self.elf_file.write_bytes(b"\x7fELF" + b"\x00" * 2048)
        self.script_file = self.root / "helper.sh"
        self.script_file.write_bytes(b"#!/bin/sh\necho ok\n")
        self.cfg_path = self.root / "pacman_cfg.json"

    def _write_local_desc(self, pn, ver, base):
        d = self.local_dir / f"{pn}-{ver}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "desc").write_text(f"%NAME%\n{pn}\n\n%VERSION%\n{ver}\n\n%BASE%\n{base}\n", encoding="utf-8")

    def _base_cfg(self):
        return {
            "repos": {
                "cachyos-v3": [["cachy-v3-pkg", "1.0-1"]],
                "cachyos-core-v3": [["cachy-core-pkg", "1.0-1"]],
                "cachyos-extra-v3": [["cachy-split-lib", "1.0-1"]],
                "cachyos": [["cachy-base-pkg", "1.0-1"]],
                "core": [
                    ["keep-app", "1.0-1"],
                    ["script-only", "1.0-1"],
                    ["excluded-pkg", "1.0-1"],
                ],
                "extra": [
                    ["cachy-split-app", "1.0-1"],
                    ["cachy-split-lib", "1.0-1"],
                ],
            },
            "installed": {
                "keep-app": "1.0-1",
                "script-only": "1.0-1",
                "excluded-pkg": "1.0-1",
                "cachy-split-app": "1.0-1",
            },
            "files": {
                "keep-app": [str(self.elf_file)],
                "script-only": [str(self.script_file)],
                "excluded-pkg": [str(self.elf_file)],
                "cachy-split-app": [str(self.elf_file)],
            },
        }

    def _write_sync_dbs(self, extra_bytes=None):
        (self.sync_dir / "core.db").write_bytes(make_db_tar([
            {"name": "keep-app", "ver": "1.0-1"},
            {"name": "script-only", "ver": "1.0-1"},
            {"name": "excluded-pkg", "ver": "1.0-1"},
        ]))
        if extra_bytes is None:
            extra_bytes = make_db_tar([
                {"name": "cachy-split-app", "base": "cachy-split", "ver": "1.0-1"},
                {"name": "cachy-split-lib", "base": "cachy-split", "ver": "1.0-1"},
            ])
        (self.sync_dir / "extra.db").write_bytes(extra_bytes)

    def _run_update(self, cfg):
        self.cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        env = {
            "PATH": f"{self.bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "DBPATH": str(self.db_dir),
            "LOCAL_DB_DIR": str(self.local_dir),
            "MOCK_PACMAN_CFG": str(self.cfg_path),
        }
        return subprocess.run(
            ["bash", str(self.script)],
            cwd=self.work_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_update_list_writes_packages_and_aborts_on_subprocess_failures(self):
        self._write_sync_dbs()
        self._write_local_desc("keep-app", "1.0-1", "keep-app")
        self._write_local_desc("script-only", "1.0-1", "script-only")
        self._write_local_desc("excluded-pkg", "1.0-1", "excluded-pkg")
        self._write_local_desc("cachy-split-app", "1.0-1", "cachy-split")
        (self.work_dir / "exclude.txt").write_text("# comment\nexcluded-pkg\n", encoding="utf-8")

        res = self._run_update(self._base_cfg())
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual((self.work_dir / "packages.txt").read_text(encoding="utf-8"), "keep-app\n")
        self.assertFalse((self.work_dir / "packages.txt.tmp").exists())

        # Every subprocess failure that previously hid inside <(...) must now abort cleanly
        for fail_mode in ("Sl_cachy", "Sl_arch", "Q", "Qq", "Ql", "Ql_badline"):
            (self.work_dir / "packages.txt").write_text("sentinel\n", encoding="utf-8")
            cfg = self._base_cfg()
            cfg["fail_on"] = fail_mode
            res = self._run_update(cfg)
            self.assertNotEqual(res.returncode, 0, f"expected abort on {fail_mode}")
            self.assertEqual((self.work_dir / "packages.txt").read_text(encoding="utf-8"), "sentinel\n", fail_mode)
            self.assertFalse((self.work_dir / "packages.txt.tmp").exists(), fail_mode)

        # Corrupt Arch sync db must abort instead of leaving cachy_bases incomplete
        (self.work_dir / "packages.txt").write_text("sentinel\n", encoding="utf-8")
        self._write_sync_dbs(extra_bytes=b"garbage-not-tar")
        res = self._run_update(self._base_cfg())
        self.assertNotEqual(res.returncode, 0, "expected abort on corrupt extra.db")
        self.assertEqual((self.work_dir / "packages.txt").read_text(encoding="utf-8"), "sentinel\n")
        self.assertFalse((self.work_dir / "packages.txt.tmp").exists())

        # Invalid extended regex in exclude.txt must abort
        self._write_sync_dbs()
        (self.work_dir / "exclude.txt").write_text("[unclosed\n", encoding="utf-8")
        res = self._run_update(self._base_cfg())
        self.assertNotEqual(res.returncode, 0, "expected abort on invalid exclude.txt regex")
        self.assertEqual((self.work_dir / "packages.txt").read_text(encoding="utf-8"), "sentinel\n")
        self.assertFalse((self.work_dir / "packages.txt.tmp").exists())


class TestFailureTimeoutPolicy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.arch_dir = self.root / "arch"
        self.cachy_dir = self.root / "cachy"
        self.bin_dir = self.root / "bin"
        self.rel_dir = self.root / "release_assets"
        self.work_dir = self.root / "work"
        self.gh_log = self.root / "gh.jsonl"
        for d in (self.arch_dir, self.cachy_dir, self.bin_dir, self.rel_dir, self.work_dir):
            d.mkdir()
        (self.work_dir / "buildopts.conf").write_text("", encoding="utf-8")
        write_py_shim(self.bin_dir, "gh", GH_SHIM_CODE)
        write_py_shim(self.bin_dir, "gpg", GPG_SHIM_CODE)
        write_py_shim(self.bin_dir, "repo-remove", REPO_REMOVE_SHIM_CODE)
        write_py_shim(self.bin_dir, "repo-add", REPO_ADD_SHIM_CODE)
        if shutil.which("jq") is None:
            write_py_shim(self.bin_dir, "jq", JQ_SHIM_CODE)
        self._write_default_cachy()

    def _write_default_cachy(self, overrides=None):
        repos = {
            "cachyos-v3": [{"name": "cv3-pkg", "ver": "1.0-1"}],
            "cachyos-core-v3": [{"name": "ccore-pkg", "ver": "1.0-1"}],
            "cachyos-extra-v3": [{"name": "cextra-pkg", "ver": "1.0-1"}],
            "cachyos": [{"name": "cbase-pkg", "ver": "1.0-1"}],
        }
        if overrides:
            repos.update(overrides)
        for repo, entries in repos.items():
            (self.cachy_dir / f"{repo}.db").write_bytes(make_db_tar(entries))

    def _put_signed_asset(self, name, data):
        (self.rel_dir / name).write_bytes(data)
        (self.rel_dir / f"{name}.sig").write_bytes(mock_sig(data))

    def _run_plan(self, packages, now, state_text=None, retry="", today=None):
        pkg_file = self.root / "packages.txt"
        pkg_file.write_text("\n".join(packages) + "\n", encoding="utf-8")
        state_file = self.root / "plan_state.txt"
        if state_text is None:
            rel_state = self.rel_dir / "state.txt"
            if rel_state.is_file():
                state_file.write_bytes(rel_state.read_bytes())
            elif state_file.exists():
                state_file.unlink()
        else:
            state_file.write_text(state_text, encoding="utf-8")
        out_file = self.root / "github_output.txt"
        if out_file.exists():
            out_file.unlink()
        env = {
            "PATH": f"{self.bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "SKIP_PACMAN_INSTALL": "1",
            "ARCH_SYNC_DIR": str(self.arch_dir),
            "CACHY_DB_DIR": str(self.cachy_dir),
            "STATE_FILE": str(state_file),
            "PACKAGES_FILE": str(pkg_file),
            "GITHUB_OUTPUT": str(out_file),
            "NOW": str(now),
            "RETRY": retry,
        }
        if today is not None:
            env["TODAY"] = today
        res = subprocess.run(["bash", str(PLAN_SH)], cwd=self.root, env=env, capture_output=True, text=True, timeout=30)
        outputs = {}
        if out_file.is_file():
            for ln in out_file.read_text(encoding="utf-8").splitlines():
                if "=" in ln:
                    k, v = ln.split("=", 1)
                    outputs[k] = v
        return res, outputs

    def _run_publish(self, extra_env):
        repo_sub = self.work_dir / "repo"
        if repo_sub.exists():
            shutil.rmtree(repo_sub)
        env = {
            "PATH": f"{self.bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "SKIP_PACMAN_INSTALL": "1",
            "GITHUB_REPOSITORY": "owner/arch-v3-repo",
            "GPG_PRIVATE_KEY": "MOCK-PRIVATE-KEY",
            "MOCK_RELEASE_DIR": str(self.rel_dir),
            "MOCK_GH_LOG": str(self.gh_log),
        }
        env.update(extra_env)
        return subprocess.run(
            ["bash", str(PUBLISH_SH)],
            cwd=self.work_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def _clear_pkgs_dir(self):
        pkgs_dir = self.work_dir / "pkgs"
        if pkgs_dir.exists():
            shutil.rmtree(pkgs_dir)

    def test_consecutive_days_trigger_1w_then_3w_and_repeat_3w_timeout(self):
        t_day1 = utc_epoch(2026, 12, 1, 2)
        t_day2 = utc_epoch(2026, 12, 2, 2)
        t_day3 = utc_epoch(2026, 12, 3, 2)
        until_1w = t_day3 + SEVEN_DAYS

        (self.arch_dir / "core.db").write_bytes(make_db_tar([{"name": "keeppkg", "ver": "1.0-1"}]))
        (self.arch_dir / "extra.db").write_bytes(make_db_tar([
            {"name": "lilv", "base": "lilv", "ver": "2.0-1"},
            {"name": "lilv-docs", "base": "lilv", "ver": "2.0-1"},
        ]))
        entries = [
            {"name": "keeppkg", "base": "keeppkg", "ver": "1.0-1.0", "filename": "keeppkg-1.0-1.0-x86_64.pkg.tar.zst"},
            {"name": "lilv", "base": "lilv", "ver": "1.0-1.0", "filename": "lilv-1.0-1.0-x86_64.pkg.tar.zst"},
            {"name": "lilv-docs", "base": "lilv", "ver": "1.0-1.0", "filename": "lilv-docs-1.0-1.0-x86_64.pkg.tar.zst"},
        ]
        self._put_signed_asset("arch-v3.db", make_db_tar(entries))
        self._put_signed_asset("arch-v3.files", make_db_tar(entries, include_files=True))
        for e in entries:
            self._put_signed_asset(e["filename"], make_pkg_tar(e["name"], e["base"], e["ver"]))
        self._put_signed_asset(
            "state.txt",
            f"# generated {t_day1}\nkeeppkg 1.0-1 ok checked\nlilv 1.0-1 ok {t_day1} checked\n".encode("utf-8"),
        )

        # Day 1 failure: streak=1, lilv still kept in db/files (<=7d lag)
        res, out = self._run_plan(["keeppkg", "lilv"], now=t_day1)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual([x["base"] for x in json.loads(out["need"])], ["lilv"])
        res = self._run_publish({
            "NEED": out["need"],
            "NEED_PKGS": out["need_pkgs"],
            "OUTDATED": out["outdated"],
            "NOW": str(t_day1),
            "GRACE_SECONDS": "86400",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.db").read_bytes()), ["keeppkg", "lilv", "lilv-docs"])
        st1 = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
        self.assertIn("# timeout lilv 1 0 0\n", st1)
        self.assertIn("lilv 1.0-1 ok ", st1)
        self.assertIn("lilv 2.0-1 failed 2026-12-01\n", st1)

        # Day 2 failure: streak=2, lilv still kept in db/files
        res, out = self._run_plan(["keeppkg", "lilv"], now=t_day2)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual([x["base"] for x in json.loads(out["need"])], ["lilv"])
        res = self._run_publish({
            "NEED": out["need"],
            "NEED_PKGS": out["need_pkgs"],
            "OUTDATED": out["outdated"],
            "NOW": str(t_day2),
            "GRACE_SECONDS": "86400",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.db").read_bytes()), ["keeppkg", "lilv", "lilv-docs"])
        st2 = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
        self.assertIn("# timeout lilv 2 0 0\n", st2)
        self.assertIn("lilv 2.0-1 failed 2026-12-02\n", st2)

        # Day 3 failure: 3 consecutive days -> 1-week timeout, removed from db + files atomically
        res, out = self._run_plan(["keeppkg", "lilv"], now=t_day3)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual([x["base"] for x in json.loads(out["need"])], ["lilv"])
        res = self._run_publish({
            "NEED": out["need"],
            "NEED_PKGS": out["need_pkgs"],
            "OUTDATED": out["outdated"],
            "NOW": str(t_day3),
            "GRACE_SECONDS": "86400",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.db").read_bytes()), ["keeppkg"])
        self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.files").read_bytes()), ["keeppkg"])
        st3 = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
        self.assertIn(f"# timeout lilv 0 1 {until_1w}\n", st3)
        self.assertIn("lilv 2.0-1 failed 2026-12-03\n", st3)
        self.assertNotIn("lilv 1.0-1 ok", st3)
        self.assertIn(f"# grace lilv-1.0-1.0-x86_64.pkg.tar.zst {t_day3 + 86400}\n", st3)
        self.assertIn(f"# grace lilv-docs-1.0-1.0-x86_64.pkg.tar.zst {t_day3 + 86400}\n", st3)
        self.assertEqual((self.rel_dir / "state.txt.sig").read_bytes(), mock_sig(st3.encode("utf-8")))

        # 1 second before 1-week timeout expires: skipped even with RETRY=1 and Arch bump
        (self.arch_dir / "extra.db").write_bytes(make_db_tar([
            {"name": "lilv", "base": "lilv", "ver": "2.1-1"},
            {"name": "lilv-docs", "base": "lilv", "ver": "2.1-1"},
        ]))
        res, out = self._run_plan(["keeppkg", "lilv"], now=until_1w - 1, retry="1")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(out["need"]), [])

        # At exact 1-week expiry (2026-12-10): bot retries; 3 consecutive failures -> 3-week timeout
        t_r2 = [until_1w, until_1w + 86400, until_1w + 2 * 86400]
        for idx, ts in enumerate(t_r2, start=1):
            res, out = self._run_plan(["keeppkg", "lilv"], now=ts)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual([x["base"] for x in json.loads(out["need"])], ["lilv"], f"round 2 day {idx}")
            res = self._run_publish({
                "NEED": out["need"],
                "NEED_PKGS": out["need_pkgs"],
                "OUTDATED": out["outdated"],
                "NOW": str(ts),
                "GRACE_SECONDS": "86400",
            })
            self.assertEqual(res.returncode, 0, res.stderr)
        until_3w_1 = t_r2[2] + THREE_WEEKS
        st_r2 = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
        self.assertIn(f"# timeout lilv 0 2 {until_3w_1}\n", st_r2)

        # 1 second before 3-week timeout expires: still skipped even with RETRY=1
        res, out = self._run_plan(["keeppkg", "lilv"], now=until_3w_1 - 1, retry="1")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(out["need"]), [])

        # Round 3: at exact 3-week expiry, 3 consecutive failures -> another 3-week timeout
        t_r3 = [until_3w_1, until_3w_1 + 86400, until_3w_1 + 2 * 86400]
        for idx, ts in enumerate(t_r3, start=1):
            res, out = self._run_plan(["keeppkg", "lilv"], now=ts)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual([x["base"] for x in json.loads(out["need"])], ["lilv"], f"round 3 day {idx}")
            res = self._run_publish({
                "NEED": out["need"],
                "NEED_PKGS": out["need_pkgs"],
                "OUTDATED": out["outdated"],
                "NOW": str(ts),
                "GRACE_SECONDS": "86400",
            })
            self.assertEqual(res.returncode, 0, res.stderr)
        until_3w_2 = t_r3[2] + THREE_WEEKS
        st_r3 = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
        self.assertIn(f"# timeout lilv 0 3 {until_3w_2}\n", st_r3)
        res, out = self._run_plan(["keeppkg", "lilv"], now=until_3w_2 - 1, retry="1")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(out["need"]), [])

    def test_same_day_retries_not_double_counted_and_gap_resets_streak(self):
        t_d1_a = utc_epoch(2026, 12, 1, 1)
        t_d1_b = utc_epoch(2026, 12, 1, 5)
        t_d1_c = utc_epoch(2026, 12, 1, 19)
        t_d2_a = utc_epoch(2026, 12, 2, 1)
        t_d2_b = utc_epoch(2026, 12, 2, 12)
        t_d4 = utc_epoch(2026, 12, 4, 1)  # skipped 2026-12-03

        (self.arch_dir / "core.db").write_bytes(make_db_tar([{"name": "foo", "ver": "2.0-1"}]))
        (self.arch_dir / "extra.db").write_bytes(make_db_tar([{"name": "other", "ver": "1.0-1"}]))
        entries = [{"name": "foo", "base": "foo", "ver": "1.0-1.0", "filename": "foo-1.0-1.0-x86_64.pkg.tar.zst"}]
        self._put_signed_asset("arch-v3.db", make_db_tar(entries))
        self._put_signed_asset("arch-v3.files", make_db_tar(entries, include_files=True))
        self._put_signed_asset("foo-1.0-1.0-x86_64.pkg.tar.zst", make_pkg_tar("foo", "foo", "1.0-1.0"))
        self._put_signed_asset("state.txt", f"# generated {t_d1_a}\nfoo 1.0-1 ok {t_d1_a}\n".encode("utf-8"))

        # Multiple failures on Day 1: streak stays 1, per-day skip without RETRY preserved
        for idx, ts in enumerate((t_d1_a, t_d1_b, t_d1_c)):
            if idx > 0:
                res_skip, out_skip = self._run_plan(["foo"], now=ts, retry="")
                self.assertEqual(res_skip.returncode, 0, res_skip.stderr)
                self.assertEqual(json.loads(out_skip["need"]), [])
            res, out = self._run_plan(["foo"], now=ts, retry="1" if idx > 0 else "")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual([x["base"] for x in json.loads(out["need"])], ["foo"])
            res = self._run_publish({
                "NEED": out["need"],
                "NEED_PKGS": out["need_pkgs"],
                "OUTDATED": out["outdated"],
                "NOW": str(ts),
            })
            self.assertEqual(res.returncode, 0, res.stderr)
            st = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
            self.assertIn("# timeout foo 1 0 0\n", st)
            self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.db").read_bytes()), ["foo"])

        # Two failures on Day 2: streak becomes 2 and stays 2 (not 3)
        for idx, ts in enumerate((t_d2_a, t_d2_b)):
            res, out = self._run_plan(["foo"], now=ts, retry="1" if idx > 0 else "")
            self.assertEqual(res.returncode, 0, res.stderr)
            res = self._run_publish({
                "NEED": out["need"],
                "NEED_PKGS": out["need_pkgs"],
                "OUTDATED": out["outdated"],
                "NOW": str(ts),
            })
            self.assertEqual(res.returncode, 0, res.stderr)
            st = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
            self.assertIn("# timeout foo 2 0 0\n", st)
            self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.db").read_bytes()), ["foo"])

        # Gap day (2026-12-03 skipped), failure on Day 4 (2026-12-04) resets consecutive streak to 1
        res, out = self._run_plan(["foo"], now=t_d4)
        self.assertEqual(res.returncode, 0, res.stderr)
        res = self._run_publish({
            "NEED": out["need"],
            "NEED_PKGS": out["need_pkgs"],
            "OUTDATED": out["outdated"],
            "NOW": str(t_d4),
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        st = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
        self.assertIn("# timeout foo 1 0 0\n", st)
        self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.db").read_bytes()), ["foo"])

    def test_success_resets_timeout_counter_and_rounds(self):
        t0 = utc_epoch(2026, 12, 1, 3)
        (self.arch_dir / "core.db").write_bytes(make_db_tar([{"name": "foo", "ver": "2.0-1"}]))
        (self.arch_dir / "extra.db").write_bytes(make_db_tar([{"name": "other", "ver": "1.0-1"}]))
        # Start in 3-week timeout (round 2) whose deadline has just expired
        self._put_signed_asset(
            "state.txt",
            f"# generated {t0}\n# timeout foo 0 2 {t0}\nfoo 2.0-1 failed 2026-11-10\n".encode("utf-8"),
        )

        # Build succeeds after 3-week timeout
        res, out = self._run_plan(["foo"], now=t0)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual([x["base"] for x in json.loads(out["need"])], ["foo"])
        pkg_dir = self.work_dir / "pkgs" / "pkg-foo"
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "foo-2.0-1.0-x86_64.pkg.tar.zst").write_bytes(make_pkg_tar("foo", "foo", "2.0-1.0"))
        res = self._run_publish({
            "NEED": out["need"],
            "NEED_PKGS": out["need_pkgs"],
            "OUTDATED": out["outdated"],
            "NOW": str(t0),
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.db").read_bytes()), ["foo"])
        st_ok = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
        self.assertIn("foo 2.0-1 ok checked\n", st_ok)
        self.assertNotIn("# timeout foo", st_ok)
        self.assertNotIn("foo 2.0-1 failed", st_ok)

        # Later Arch bumps to 3.0-1 and fails 3 consecutive days: timeout must be 1 week (rounds reset to 1)
        self._clear_pkgs_dir()
        (self.arch_dir / "core.db").write_bytes(make_db_tar([{"name": "foo", "ver": "3.0-1"}]))
        days = [utc_epoch(2026, 12, 2, 3), utc_epoch(2026, 12, 3, 3), utc_epoch(2026, 12, 4, 3)]
        for ts in days:
            res, out = self._run_plan(["foo"], now=ts)
            self.assertEqual(res.returncode, 0, res.stderr)
            res = self._run_publish({
                "NEED": out["need"],
                "NEED_PKGS": out["need_pkgs"],
                "OUTDATED": out["outdated"],
                "NOW": str(ts),
            })
            self.assertEqual(res.returncode, 0, res.stderr)
        st_new = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
        self.assertIn(f"# timeout foo 0 1 {days[2] + SEVEN_DAYS}\n", st_new)
        self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.db").read_bytes()), [])

    def test_old_state_compatibility_and_malformed_timeout_lines_fail_closed(self):
        t_day2 = utc_epoch(2026, 12, 2, 4)
        t_day3 = utc_epoch(2026, 12, 3, 4)
        (self.arch_dir / "core.db").write_bytes(make_db_tar([
            {"name": "foo", "ver": "2.0-1"},
            {"name": "legacy3", "ver": "1.0-1"},
        ]))
        (self.arch_dir / "extra.db").write_bytes(make_db_tar([{"name": "other", "ver": "1.0-1"}]))

        # Old state.txt (no # timeout lines; includes 4-col failed and legacy 3-col failed without date)
        old_state = (
            f"# generated {t_day2}\n"
            f"foo 2.0-1 failed 2026-12-01\n"
            f"legacy3 1.0-1 failed\n"
        )
        self._put_signed_asset("state.txt", old_state.encode("utf-8"))

        # Day 2: foo increments legacy streak 1 -> 2; legacy3 starts streak 1
        res, out = self._run_plan(["foo", "legacy3"], now=t_day2)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(sorted(x["base"] for x in json.loads(out["need"])), ["foo", "legacy3"])
        res = self._run_publish({
            "NEED": out["need"],
            "NEED_PKGS": out["need_pkgs"],
            "OUTDATED": out["outdated"],
            "NOW": str(t_day2),
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        st2 = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
        self.assertIn("# timeout foo 2 0 0\n", st2)
        self.assertIn("# timeout legacy3 1 0 0\n", st2)

        # Day 3: foo reaches 3 consecutive days -> 1-week timeout; legacy3 reaches streak 2
        res, out = self._run_plan(["foo", "legacy3"], now=t_day3)
        self.assertEqual(res.returncode, 0, res.stderr)
        res = self._run_publish({
            "NEED": out["need"],
            "NEED_PKGS": out["need_pkgs"],
            "OUTDATED": out["outdated"],
            "NOW": str(t_day3),
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        st3 = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
        self.assertIn(f"# timeout foo 0 1 {t_day3 + SEVEN_DAYS}\n", st3)
        self.assertIn("# timeout legacy3 2 0 0\n", st3)

        # Malformed timeout / failed lines fail closed in plan.sh, publish.sh, and local parse_state
        mod = load_local_module()
        self.assertEqual(mod.parse_state(old_state, t_day2), {"generated": t_day2, "outdated": {}, "timeouts": {}})
        malformed_states = [
            ("bare_timeout", f"# generated {t_day3}\n# timeout\n"),
            ("missing_field", f"# generated {t_day3}\n# timeout foo 1 0\n"),
            ("extra_field", f"# generated {t_day3}\n# timeout foo 1 0 0 99\n"),
            ("negative_val", f"# generated {t_day3}\n# timeout foo -1 0 0\n"),
            ("non_numeric", f"# generated {t_day3}\n# timeout foo x 0 0\n"),
            ("unsafe_base", f"# generated {t_day3}\n# timeout bad;pkg 1 0 0\n"),
            ("dup_timeout", f"# generated {t_day3}\n# timeout foo 1 0 0\n# timeout foo 2 0 0\n"),
            ("bad_failed_date", f"# generated {t_day3}\nfoo 2.0-1 failed not-a-date\n"),
        ]
        for label, bad_text in malformed_states:
            res_p, out_p = self._run_plan(["foo"], now=t_day3, state_text=bad_text)
            self.assertNotEqual(res_p.returncode, 0, f"plan.sh must fail closed on {label}")
            self.assertEqual(out_p, {}, label)

            self._put_signed_asset("state.txt", bad_text.encode("utf-8"))
            res_pub = self._run_publish({"PRUNE": "1", "STALE": "[]", "DROP": "[]", "NOW": str(t_day3)})
            self.assertNotEqual(res_pub.returncode, 0, f"publish.sh must fail closed on {label}")

            self.assertIsNone(mod.parse_state(bad_text, t_day3), f"parse_state must fail safe on {label}")

        # Unsigned state.txt with # timeout line must fail closed in publish.sh
        (self.rel_dir / "state.txt").write_text(f"# timeout foo 0 1 {t_day3 + SEVEN_DAYS}\nfoo 2.0-1 failed 2026-12-03\n", encoding="utf-8")
        if (self.rel_dir / "state.txt.sig").exists():
            (self.rel_dir / "state.txt.sig").unlink()
        res_unsigned = self._run_publish({"PRUNE": "1", "STALE": "[]", "DROP": "[]", "NOW": str(t_day3)})
        self.assertNotEqual(res_unsigned.returncode, 0, "unsigned state.txt with # timeout must fail closed")

    def test_checked_marker_state_parser_accepts_old_and_new_and_rejects_bad_tokens(self):
        t0 = utc_epoch(2026, 12, 14, 12)
        (self.arch_dir / "core.db").write_bytes(make_db_tar([
            {"name": "unmarked-cur", "ver": "1.0-1"},
            {"name": "unmarked-lag", "ver": "2.0-1"},
            {"name": "checked-cur", "ver": "1.0-1"},
            {"name": "checked-lag", "ver": "2.0-1"},
        ]))
        (self.arch_dir / "extra.db").write_bytes(make_db_tar([{"name": "other", "ver": "1.0-1"}]))

        entries = [
            {"name": "unmarked-cur", "base": "unmarked-cur", "ver": "1.0-1.0", "filename": "unmarked-cur-1.0-1.0-x86_64.pkg.tar.zst"},
            {"name": "unmarked-lag", "base": "unmarked-lag", "ver": "1.0-1.0", "filename": "unmarked-lag-1.0-1.0-x86_64.pkg.tar.zst"},
            {"name": "checked-cur", "base": "checked-cur", "ver": "1.0-1.0", "filename": "checked-cur-1.0-1.0-x86_64.pkg.tar.zst"},
            {"name": "checked-lag", "base": "checked-lag", "ver": "1.0-1.0", "filename": "checked-lag-1.0-1.0-x86_64.pkg.tar.zst"},
        ]
        self._put_signed_asset("arch-v3.db", make_db_tar(entries))
        self._put_signed_asset("arch-v3.files", make_db_tar(entries, include_files=True))
        for e in entries:
            self._put_signed_asset(e["filename"], make_pkg_tar(e["name"], e["base"], e["ver"]))

        mixed_state = (
            f"# generated {t0}\n"
            f"unmarked-cur 1.0-1 ok\n"
            f"unmarked-lag 1.0-1 ok {t0 - 100}\n"
            f"checked-cur 1.0-1 ok checked\n"
            f"checked-lag 1.0-1 ok {t0 - 200} checked\n"
        )
        self._put_signed_asset("state.txt", mixed_state.encode("utf-8"))

        # All 3 parsers accept old (without marker) and new (with checked marker) formats.
        mod = load_local_module()
        self.assertEqual(
            mod.parse_state(mixed_state, t0),
            {
                "generated": t0,
                "outdated": {
                    "unmarked-lag": ("1.0-1", t0 - 100),
                    "checked-lag": ("1.0-1", t0 - 200),
                },
                "timeouts": {},
            },
        )

        res_p, out_p = self._run_plan(["unmarked-cur", "unmarked-lag", "checked-cur", "checked-lag"], now=t0)
        self.assertEqual(res_p.returncode, 0, res_p.stderr)
        self.assertEqual(
            [x["base"] for x in json.loads(out_p["need"])],
            ["checked-lag", "unmarked-cur", "unmarked-lag"],
        )
        self.assertEqual(json.loads(out_p["stale"]), [])
        self.assertEqual(
            json.loads(out_p["outdated"]),
            {"checked-lag": t0 - 200, "unmarked-lag": t0 - 100},
        )

        res_pub = self._run_publish({
            "PRUNE": "1",
            "STALE": "[]",
            "DROP": "[]",
            "OUTDATED": out_p["outdated"],
            "NOW": str(t0),
        })
        self.assertEqual(res_pub.returncode, 0, res_pub.stderr)
        st_after = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
        self.assertIn("unmarked-cur 1.0-1 ok\n", st_after)
        self.assertIn(f"unmarked-lag 1.0-1 ok {t0 - 100}\n", st_after)
        self.assertIn("checked-cur 1.0-1 ok checked\n", st_after)
        self.assertIn(f"checked-lag 1.0-1 ok {t0 - 200} checked\n", st_after)

        # Unknown 5th token and other malformed ok/failed marker combinations fail closed everywhere.
        bad_states = [
            ("unknown_5th_token", f"# generated {t0}\nunmarked-lag 1.0-1 ok {t0 - 100} bogus\n"),
            ("unknown_4th_token", f"# generated {t0}\nunmarked-cur 1.0-1 ok bogus\n"),
            ("reversed_checked_ts", f"# generated {t0}\nunmarked-lag 1.0-1 ok checked {t0 - 100}\n"),
            ("duplicate_checked", f"# generated {t0}\nchecked-cur 1.0-1 ok checked checked\n"),
            ("extra_6th_token", f"# generated {t0}\nchecked-lag 1.0-1 ok {t0 - 200} checked extra\n"),
            ("checked_on_failed", f"# generated {t0}\nunmarked-cur 1.0-1 failed 2026-12-14 checked\n"),
        ]
        for label, bad_text in bad_states:
            res_bp, out_bp = self._run_plan(["unmarked-cur"], now=t0, state_text=bad_text)
            self.assertNotEqual(res_bp.returncode, 0, f"plan.sh must reject {label}")
            self.assertEqual(out_bp, {}, label)

            self._put_signed_asset("state.txt", bad_text.encode("utf-8"))
            res_bpub = self._run_publish({"PRUNE": "1", "STALE": "[]", "DROP": "[]", "NOW": str(t0)})
            self.assertNotEqual(res_bpub.returncode, 0, f"publish.sh must reject {label}")

            self.assertIsNone(mod.parse_state(bad_text, t0), f"parse_state must reject {label}")

        # Unsigned state.txt carrying the checked marker must fail closed in publish.sh.
        (self.rel_dir / "state.txt").write_text("checked-cur 1.0-1 ok checked\n", encoding="utf-8")
        if (self.rel_dir / "state.txt.sig").exists():
            (self.rel_dir / "state.txt.sig").unlink()
        res_unsigned = self._run_publish({"PRUNE": "1", "STALE": "[]", "DROP": "[]", "NOW": str(t0)})
        self.assertNotEqual(res_unsigned.returncode, 0, "unsigned state.txt with checked marker must fail closed")
        self.assertIn("state.txt.sig", res_unsigned.stderr)

        # Whitespace variants (tabs, double spaces) of signed-format lines must not bypass the sig requirement.
        for ws_text in ("checked-cur\t1.0-1\tok\tchecked\n", "checked-cur 1.0-1 ok  checked\n",
                        f"#\tgenerated {t0}\nchecked-cur 1.0-1 ok\n", f"checked-cur 1.0-1 ok\t{t0}\n"):
            (self.rel_dir / "state.txt").write_text(ws_text, encoding="utf-8")
            res_ws = self._run_publish({"PRUNE": "1", "STALE": "[]", "DROP": "[]", "NOW": str(t0)})
            self.assertNotEqual(res_ws.returncode, 0, f"unsigned whitespace variant must fail closed: {ws_text!r}")
            self.assertIn("state.txt.sig", res_ws.stderr)

    def test_publish_never_uploads_package_in_timeout_and_cleans_lingering_ok_or_drop(self):
        t0 = utc_epoch(2026, 12, 3, 5)
        until = t0 + SEVEN_DAYS
        entries = [
            {"name": "badpkg", "base": "badpkg", "ver": "1.0-1.0", "filename": "badpkg-1.0-1.0-x86_64.pkg.tar.zst"},
        ]
        self._put_signed_asset("arch-v3.db", make_db_tar(entries))
        self._put_signed_asset("arch-v3.files", make_db_tar(entries, include_files=True))
        self._put_signed_asset("badpkg-1.0-1.0-x86_64.pkg.tar.zst", make_pkg_tar("badpkg", "badpkg", "1.0-1.0"))
        # Defensive case: badpkg is in active timeout AND still has a lingering ok entry
        self._put_signed_asset(
            "state.txt",
            f"# generated {t0}\n# timeout badpkg 0 1 {until}\nbadpkg 1.0-1 ok\nbadpkg 2.0-1 failed 2026-12-03\n".encode("utf-8"),
        )

        # plan.sh must NOT build badpkg and MUST mark lingering ok stale
        (self.arch_dir / "core.db").write_bytes(make_db_tar([
            {"name": "badpkg", "ver": "1.0-1"},
            {"name": "goodpkg", "ver": "1.0-1"},
        ]))
        (self.arch_dir / "extra.db").write_bytes(make_db_tar([{"name": "other", "ver": "1.0-1"}]))
        res_p, out_p = self._run_plan(["badpkg", "goodpkg"], now=t0, retry="1")
        self.assertEqual(res_p.returncode, 0, res_p.stderr)
        self.assertEqual([x["base"] for x in json.loads(out_p["need"])], ["goodpkg"])
        self.assertEqual(json.loads(out_p["stale"]), ["badpkg"])

        # Even if publish.sh is invoked directly with valid artifacts for timed-out badpkg + goodpkg,
        # badpkg must NEVER be uploaded and its lingering ok/db entry must be removed.
        bad_dir = self.work_dir / "pkgs" / "pkg-badpkg"
        bad_dir.mkdir(parents=True)
        (bad_dir / "badpkg-2.0-1.0-x86_64.pkg.tar.zst").write_bytes(make_pkg_tar("badpkg", "badpkg", "2.0-1.0"))
        good_dir = self.work_dir / "pkgs" / "pkg-goodpkg"
        good_dir.mkdir(parents=True)
        (good_dir / "goodpkg-1.0-1.0-x86_64.pkg.tar.zst").write_bytes(make_pkg_tar("goodpkg", "goodpkg", "1.0-1.0"))

        self.gh_log.write_text("", encoding="utf-8")
        res = self._run_publish({
            "NEED": '[{"base":"badpkg","ver":"2.0-1","tag":"2.0-1"},{"base":"goodpkg","ver":"1.0-1","tag":"1.0-1"}]',
            "NEED_PKGS": '{"badpkg":{"badpkg":"2.0-1"},"goodpkg":{"goodpkg":"1.0-1"}}',
            "NOW": str(t0 + 10),
            "GRACE_SECONDS": "0",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("ERROR:", res.stderr)
        self.assertFalse((self.rel_dir / "badpkg-2.0-1.0-x86_64.pkg.tar.zst").exists())
        self.assertFalse((self.rel_dir / "badpkg-2.0-1.0-x86_64.pkg.tar.zst.sig").exists())
        self.assertFalse((self.rel_dir / "badpkg-1.0-1.0-x86_64.pkg.tar.zst").exists())
        self.assertTrue((self.rel_dir / "goodpkg-1.0-1.0-x86_64.pkg.tar.zst").is_file())
        self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.db").read_bytes()), ["goodpkg"])
        self.assertEqual(db_pkg_names((self.rel_dir / "arch-v3.files").read_bytes()), ["goodpkg"])
        st = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
        self.assertIn(f"# timeout badpkg 0 1 {until}\n", st)
        self.assertNotIn("badpkg 1.0-1 ok", st)
        self.assertNotIn("badpkg 2.0-1 ok", st)
        self.assertIn("goodpkg 1.0-1 ok checked\n", st)

        # Dropping timed-out pkgbase from packages.txt cleans its # timeout and failed entries
        res_p2, out_p2 = self._run_plan(["goodpkg"], now=t0 + 20)
        self.assertEqual(res_p2.returncode, 0, res_p2.stderr)
        self.assertEqual(json.loads(out_p2["drop"]), ["badpkg"])
        res_drop = self._run_publish({
            "PRUNE": "1",
            "STALE": out_p2["stale"],
            "DROP": out_p2["drop"],
            "OUTDATED": out_p2["outdated"],
            "NOW": str(t0 + 20),
        })
        self.assertEqual(res_drop.returncode, 0, res_drop.stderr)
        st_after_drop = (self.rel_dir / "state.txt").read_text(encoding="utf-8")
        self.assertNotIn("badpkg", st_after_drop)

    def test_local_redirect_during_timeout_absent_from_db_and_state_guard(self):
        mod = load_local_module()
        cache_dir = self.root / "local_cache"
        sync_dir = self.root / "local_sync"
        cache_dir.mkdir()
        sync_dir.mkdir()
        mod.CACHE = cache_dir
        mod.SYNC = sync_dir

        for repo in mod.CACHYOS_REPOS:
            (sync_dir / f"{repo}.db").write_bytes(make_db_tar([{"name": f"only-{repo}", "ver": "1.0-1"}]))

        t0 = utc_epoch(2026, 12, 3, 6)
        until = t0 + SEVEN_DAYS
        remote = {
            mod.ARCH.format("core"): make_db_tar([{"name": "good", "ver": "1.0-1"}]),
            mod.ARCH.format("extra"): make_db_tar([
                {"name": "lilv", "base": "lilv", "ver": "2.0-1"},
                {"name": "exact-to", "base": "exact-to", "ver": "1.0-1"},
            ]),
        }

        def set_signed(name, data):
            remote[mod.GH + name] = data
            remote[mod.GH + name + ".sig"] = mock_sig(data)

        def fake_fetch(url, cache=None):
            val = remote[url]
            if cache:
                (cache_dir / cache).write_bytes(val)
            return val

        # 1. Normal timeout: lilv is absent from arch-v3.db and arch-v3.files; good is present
        v3_without_lilv = [{"name": "good", "ver": "1.0-1.0", "filename": "good-1.0-1.0-x86_64.pkg.tar.zst"}]
        set_signed("arch-v3.db", make_db_tar(v3_without_lilv))
        set_signed("arch-v3.files", make_db_tar(v3_without_lilv, include_files=True))
        set_signed(
            "state.txt",
            f"# generated {t0}\n# timeout lilv 0 1 {until}\ngood 1.0-1 ok\nlilv 2.0-1 failed 2026-12-03\n".encode("utf-8"),
        )

        with mock.patch.object(mod, "fetch", side_effect=fake_fetch), \
             mock.patch.object(mod, "verify", side_effect=lambda d, s: s == mock_sig(d)), \
             mock.patch.object(mod, "log", lambda _msg: None), \
             mock.patch.object(mod.time, "time", return_value=t0):
            st, _, body = send_http_request(mod, "GET", "/arch-v3.db")
            self.assertEqual(st, 200)
            self.assertEqual(db_pkg_names(body), ["good"])

            st, _, fbody = send_http_request(mod, "GET", "/arch-v3.files")
            self.assertEqual(st, 200)
            self.assertEqual(db_pkg_names(fbody), ["good"])

            st, _, _ = send_http_request(mod, "GET", "/lilv-1.0-1.0-x86_64.pkg.tar.zst")
            self.assertEqual(st, 404)
            st, _, _ = send_http_request(mod, "GET", "/lilv-1.0-1.0-x86_64.pkg.tar.zst.sig")
            self.assertEqual(st, 404)
            st, hdrs, _ = send_http_request(mod, "GET", "/good-1.0-1.0-x86_64.pkg.tar.zst")
            self.assertEqual(st, 302)
            self.assertEqual(hdrs["location"], mod.GH + "good-1.0-1.0-x86_64.pkg.tar.zst")

            # 2. Empty upstream db (e.g. sole package entered timeout) handled cleanly
            set_signed("arch-v3.db", make_db_tar([]))
            set_signed("arch-v3.files", make_db_tar([], include_files=True))
            st, _, ebody = send_http_request(mod, "GET", "/arch-v3.db")
            self.assertEqual(st, 200)
            self.assertEqual(db_pkg_names(ebody), [])
            st, _, efbody = send_http_request(mod, "GET", "/arch-v3.files")
            self.assertEqual(st, 200)
            self.assertEqual(db_pkg_names(efbody), [])

            # 3. Defense-in-depth: even if a timed-out pkgbase still appears in arch-v3.db,
            # signed state.txt omits it until timeout expires (then allows exact rebuild again)
            v3_with_timed_out = [
                {"name": "good", "ver": "1.0-1.0", "filename": "good-1.0-1.0-x86_64.pkg.tar.zst"},
                {"name": "lilv", "ver": "1.0-1.0", "filename": "lilv-1.0-1.0-x86_64.pkg.tar.zst"},
                {"name": "exact-to", "ver": "1.0-1.0", "filename": "exact-to-1.0-1.0-x86_64.pkg.tar.zst"},
            ]
            set_signed("arch-v3.db", make_db_tar(v3_with_timed_out))
            set_signed(
                "state.txt",
                (
                    f"# generated {until - 1}\n"
                    f"# timeout lilv 0 1 {until}\n"
                    f"# timeout exact-to 0 1 {until}\n"
                    f"good 1.0-1 ok\n"
                    f"lilv 1.0-1 ok {t0}\n"
                    f"exact-to 1.0-1 ok\n"
                ).encode("utf-8"),
            )
            self.assertEqual(db_pkg_names(mod.build("db", now=until - 1)), ["good"])

            set_signed(
                "state.txt",
                (
                    f"# generated {until}\n"
                    f"# timeout exact-to 0 1 {until}\n"
                    f"good 1.0-1 ok\n"
                    f"exact-to 1.0-1 ok\n"
                ).encode("utf-8"),
            )
            self.assertEqual(db_pkg_names(mod.build("db", now=until)), ["exact-to", "good"])

    def test_readme_documents_failure_timeout_policy(self):
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("3 consecutive", readme)
        self.assertIn("1 week", readme)
        self.assertIn("3 weeks", readme)
        self.assertIn("reset", readme.lower())


if __name__ == "__main__":
    unittest.main()
