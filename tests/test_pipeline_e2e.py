"""End-to-end offline pipeline tests: plan.sh -> build.sh -> publish.sh.

Exercises multi-cycle state.txt transitions across ok, failed, failure timeout,
stale (>7d), new, split, epoch, point-pkgrel, nocheck, and removed/CachyOS-adopted
packages using stubbed makepkg/git/sudo/pacman/gh/gpg/repo-add/repo-remove.
"""
import datetime
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    from tests import test_arch_v3 as _base
except ImportError:
    import test_arch_v3 as _base  # type: ignore[no-redef]


def _utc_day(ts: int) -> str:
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d")


E2E_GIT_SHIM_CODE = r'''
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
if not args or args[0] != "clone":
    sys.exit(2)
dest = Path(args[-1])
dest.mkdir(parents=True, exist_ok=True)
specs = json.loads(Path(os.environ["MOCK_BUILD_SPECS"]).read_text(encoding="utf-8"))
base = os.environ["MOCK_PKGBASE"]
spec = specs[base]
subnames = [sp["name"] for sp in spec["subpkgs"]]
lines = [
    f"pkgbase={base}",
    "pkgname=(" + " ".join(subnames) + ")",
]
if spec.get("epoch") is not None:
    lines.append(f"epoch={spec['epoch']}")
lines.append(f"pkgver={spec['ver']}")
lines.append(f"pkgrel={spec['rel']}")
(dest / "PKGBUILD").write_text("\n".join(lines) + "\n", encoding="utf-8")
'''

E2E_MAKEPKG_SHIM_CODE = r'''
import io, json, os, subprocess, sys, tarfile
from pathlib import Path

args = sys.argv[1:]
specs = json.loads(Path(os.environ["MOCK_BUILD_SPECS"]).read_text(encoding="utf-8"))
base = os.environ["MOCK_PKGBASE"]
spec = specs[base]

pkgrel = spec["rel"]
pkgbuild = Path("PKGBUILD")
if pkgbuild.is_file():
    for ln in pkgbuild.read_text(encoding="utf-8").splitlines():
        if ln.startswith("pkgrel="):
            pkgrel = ln.split("=", 1)[1].strip()
            break

if "--printsrcinfo" in args:
    out = [
        f"pkgbase = {base}",
        f"\tpkgver = {spec['ver']}",
        f"\tpkgrel = {pkgrel}",
        "\tdepends = glibc",
        "",
    ]
    for sp in spec["subpkgs"]:
        out.append(f"pkgname = {sp['name']}")
    print("\n".join(out))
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

if spec.get("fail_build"):
    sys.stderr.write("==> ERROR: A failure occurred in build().\n")
    sys.exit(1)

if run_check and spec.get("fail_check"):
    sys.stderr.write("==> ERROR: A failure occurred in check().\n")
    sys.exit(1)

for sp in spec["subpkgs"]:
    pn = sp["name"]
    sp_epoch = sp.get("epoch", spec.get("epoch"))
    sp_ver = sp.get("ver", spec["ver"])
    sp_arch = sp.get("arch", "x86_64")
    fullver = f"{sp_epoch}:{sp_ver}-{pkgrel}" if sp_epoch is not None else f"{sp_ver}-{pkgrel}"
    # Intentionally emit raw ':' in filename when epoch is set to exercise build.sh's ':' -> '.' normalization.
    pkg_name = f"{pn}-{fullver}-{sp_arch}.pkg.tar.zst"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        pkginfo = f"pkgname = {pn}\npkgbase = {base}\npkgver = {fullver}\n".encode("utf-8")
        ti = tarfile.TarInfo(".PKGINFO")
        ti.size = len(pkginfo)
        ti.mode = 0o644
        t.addfile(ti, io.BytesIO(pkginfo))

        bi_lines = [
            "format = 2",
            f"pkgname = {pn}",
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


class _PipelineHarness:
    """Offline orchestrator mirroring .github/workflows/build.yml: plan -> prune -> build -> publish."""

    def __init__(self, root: Path, create_release_dir: bool = True):
        self.root = root
        self.arch_dir = root / "arch"
        self.cachy_dir = root / "cachy"
        self.bin_dir = root / "bin"
        self.rel_dir = root / "release_assets"
        self.work_dir = root / "publish_work"
        self.gh_log = root / "gh.jsonl"
        self.buildopts_file = root / "buildopts.conf"
        self.packages_file = root / "packages.txt"
        self.specs_file = root / "build_specs.json"
        self.build_idx = 0

        for d in (self.arch_dir, self.cachy_dir, self.bin_dir, self.work_dir):
            d.mkdir(parents=True, exist_ok=True)
        if create_release_dir:
            self.rel_dir.mkdir(parents=True, exist_ok=True)

        self.buildopts_file.write_text("", encoding="utf-8")
        self.gh_log.write_text("", encoding="utf-8")

        _base.write_py_shim(self.bin_dir, "sudo", _base.SUDO_SHIM_CODE)
        _base.write_py_shim(self.bin_dir, "git", E2E_GIT_SHIM_CODE)
        _base.write_py_shim(self.bin_dir, "pacman", _base.PACMAN_SHIM_CODE)
        _base.write_py_shim(self.bin_dir, "makepkg", E2E_MAKEPKG_SHIM_CODE)
        _base.write_py_shim(self.bin_dir, "gh", _base.GH_SHIM_CODE)
        _base.write_py_shim(self.bin_dir, "gpg", _base.GPG_SHIM_CODE)
        _base.write_py_shim(self.bin_dir, "repo-add", _base.REPO_ADD_SHIM_CODE)
        _base.write_py_shim(self.bin_dir, "repo-remove", _base.REPO_REMOVE_SHIM_CODE)
        if shutil.which("jq") is None:
            _base.write_py_shim(self.bin_dir, "jq", _base.JQ_SHIM_CODE)

        self.set_cachy_dbs()

    def _base_path(self) -> str:
        return f"{self.bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"

    def set_arch_dbs(self, core_entries, extra_entries):
        (self.arch_dir / "core.db").write_bytes(_base.make_db_tar(core_entries))
        (self.arch_dir / "extra.db").write_bytes(_base.make_db_tar(extra_entries))

    def set_cachy_dbs(self, overrides=None):
        repos = {
            "cachyos-v3": [{"name": "cv3-placeholder", "ver": "1.0-1"}],
            "cachyos-core-v3": [{"name": "ccore-placeholder", "ver": "1.0-1"}],
            "cachyos-extra-v3": [{"name": "cextra-placeholder", "ver": "1.0-1"}],
            "cachyos": [{"name": "cbase-placeholder", "ver": "1.0-1"}],
        }
        if overrides:
            repos.update(overrides)
        for repo, entries in repos.items():
            (self.cachy_dir / f"{repo}.db").write_bytes(_base.make_db_tar(entries))

    def set_packages(self, packages):
        text = ("\n".join(packages) + "\n") if packages else ""
        self.packages_file.write_text(text, encoding="utf-8")

    def set_buildopts(self, text: str):
        self.buildopts_file.write_text(text, encoding="utf-8")

    def run_plan(self, now: int, today: str, retry: str = "", max_lag: int = _base.SEVEN_DAYS):
        out_file = self.root / "github_output.txt"
        if out_file.exists():
            out_file.unlink()
        env = {
            "PATH": self._base_path(),
            "SKIP_PACMAN_INSTALL": "1",
            "ARCH_SYNC_DIR": str(self.arch_dir),
            "CACHY_DB_DIR": str(self.cachy_dir),
            "STATE_FILE": str(self.rel_dir / "state.txt"),
            "PACKAGES_FILE": str(self.packages_file),
            "GITHUB_OUTPUT": str(out_file),
            "NOW": str(now),
            "TODAY": today,
            "RETRY": retry,
            "MAX_LAG_SECONDS": str(max_lag),
        }
        res = subprocess.run(
            ["bash", str(_base.PLAN_SH)],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        outputs = {}
        if out_file.is_file():
            for ln in out_file.read_text(encoding="utf-8").splitlines():
                if "=" in ln:
                    k, v = ln.split("=", 1)
                    outputs[k] = v
        return res, outputs

    def run_build(self, base: str, tag: str, specs: dict):
        self.build_idx += 1
        self.specs_file.write_text(json.dumps(specs), encoding="utf-8")
        run_dir = self.root / f"build-run-{self.build_idx}-{base}"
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
            'OPTIONS=(strip docs !libtool !staticlibs emptydirs zipman purge debug lto)\n'
            'DLAGENTS=()\n',
            encoding="utf-8",
        )
        env = {
            "PATH": self._base_path(),
            "SKIP_CONTAINER_SETUP": "1",
            "OUT_DIR": str(out_dir),
            "BUILDOPTS_FILE": str(self.buildopts_file),
            "MAKEPKG_CONF": str(makepkg_conf),
            "MAKEPKG_CONF_D": str(conf_d),
            "BUILDER_HOME": str(builder_home),
            "WRAPPER_DIR": str(wrapper_dir),
            "BUILD_TMP_DIR": str(tmp_dir),
            "MOCK_BUILD_SPECS": str(self.specs_file),
            "MOCK_PKGBASE": base,
        }
        res = subprocess.run(
            ["bash", str(_base.BUILD_SH), base, tag],
            cwd=run_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return res, out_dir

    def run_publish(self, extra_env: dict):
        repo_sub = self.work_dir / "repo"
        if repo_sub.exists():
            shutil.rmtree(repo_sub)
        env = {
            "PATH": self._base_path(),
            "SKIP_PACMAN_INSTALL": "1",
            "GITHUB_REPOSITORY": "owner/arch-v3-repo",
            "GPG_PRIVATE_KEY": "MOCK-PRIVATE-KEY",
            "MOCK_RELEASE_DIR": str(self.rel_dir),
            "MOCK_GH_LOG": str(self.gh_log),
            "BUILDOPTS_FILE": str(self.buildopts_file),
        }
        env.update(extra_env)
        return subprocess.run(
            ["bash", str(_base.PUBLISH_SH)],
            cwd=self.work_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def run_cycle(self, now: int, today: str, specs: dict, retry: str = "", grace_seconds: int = 86400):
        """Run one full workflow cycle: plan -> optional prune -> build matrix -> optional publish."""
        self.gh_log.write_text("", encoding="utf-8")
        plan_res, plan_out = self.run_plan(now=now, today=today, retry=retry)
        result = {
            "plan_res": plan_res,
            "plan_out": plan_out,
            "prune_res": None,
            "build_results": {},
            "publish_res": None,
        }
        if plan_res.returncode != 0:
            return result

        if plan_out["sync_state"] == "true":
            result["prune_res"] = self.run_publish({
                "PRUNE": "1",
                "STALE": plan_out["stale"],
                "DROP": plan_out["drop"],
                "OUTDATED": plan_out["outdated"],
                "NOW": str(now),
                "TODAY": today,
                "GRACE_SECONDS": str(grace_seconds),
            })
            if result["prune_res"].returncode != 0:
                return result

        need = json.loads(plan_out["need"])
        if need:
            pkgs_root = self.work_dir / "pkgs"
            if pkgs_root.exists():
                shutil.rmtree(pkgs_root)
            pkgs_root.mkdir(parents=True)
            for item in need:
                b, tag = item["base"], item["tag"]
                b_res, out_dir = self.run_build(b, tag, specs)
                result["build_results"][b] = b_res
                if b_res.returncode == 0:
                    dst = pkgs_root / f"pkg-{b}"
                    dst.mkdir(parents=True, exist_ok=True)
                    for pkg_file in sorted(out_dir.glob("*.pkg.tar.zst")):
                        shutil.copyfile(pkg_file, dst / pkg_file.name)

            result["publish_res"] = self.run_publish({
                "NEED": plan_out["need"],
                "NEED_PKGS": plan_out["need_pkgs"],
                "OUTDATED": plan_out["outdated"],
                "NOW": str(now),
                "TODAY": today,
                "GRACE_SECONDS": str(grace_seconds),
            })
        return result

    def gh_events(self):
        return [
            json.loads(ln)
            for ln in self.gh_log.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]

    def state_text(self) -> str:
        return (self.rel_dir / "state.txt").read_text(encoding="utf-8")

    def failures_text(self) -> str:
        p = self.work_dir / "failures.txt"
        return p.read_text(encoding="utf-8") if p.is_file() else ""

    def db_names(self, kind: str = "db"):
        return _base.db_pkg_names((self.rel_dir / f"arch-v3.{kind}").read_bytes())


class TestPipelineEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_e2e_bootstrap_new_single_split_and_epoch_to_ok(self):
        h = _PipelineHarness(self.root, create_release_dir=False)
        h.set_arch_dbs(
            core_entries=[
                {"name": "alpha", "ver": "1.0-1"},
                {"name": "eppkg", "ver": "1:2.0-1"},
            ],
            extra_entries=[
                {"name": "split-bin", "base": "splitbase", "ver": "3.0-1"},
                {"name": "split-lib", "base": "splitbase", "ver": "3.0-1"},
            ],
        )
        h.set_packages(["alpha", "eppkg", "splitbase"])
        specs = {
            "alpha": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "alpha"}]},
            "eppkg": {"epoch": "1", "ver": "2.0", "rel": "1", "subpkgs": [{"name": "eppkg"}]},
            "splitbase": {
                "ver": "3.0",
                "rel": "1",
                "subpkgs": [{"name": "split-bin"}, {"name": "split-lib"}],
            },
        }
        t0 = 1_700_000_000
        c1 = h.run_cycle(now=t0, today="2026-12-13", specs=specs)
        self.assertEqual(c1["plan_res"].returncode, 0, c1["plan_res"].stderr)
        self.assertEqual(c1["plan_out"]["sync_state"], "false")
        self.assertIsNone(c1["prune_res"])
        self.assertEqual(sorted(c1["build_results"].keys()), ["alpha", "eppkg", "splitbase"])
        for b, br in c1["build_results"].items():
            self.assertEqual(br.returncode, 0, f"{b}: {br.stderr}")
        self.assertEqual(c1["publish_res"].returncode, 0, c1["publish_res"].stderr)

        # Verify release creation + strict upload order: packages -> files -> db -> state.
        evs = h.gh_events()
        self.assertEqual(evs[0], {"op": "create"})
        self.assertEqual(evs[1]["op"], "upload")
        self.assertIn("eppkg-1.2.0-1.0-x86_64.pkg.tar.zst", evs[1]["files"])
        self.assertIn("eppkg-1.2.0-1.0-x86_64.pkg.tar.zst.sig", evs[1]["files"])
        self.assertEqual(evs[2], {"op": "upload", "files": ["arch-v3.files", "arch-v3.files.sig"]})
        self.assertEqual(evs[3], {"op": "upload", "files": ["arch-v3.db", "arch-v3.db.sig"]})
        self.assertEqual(evs[4], {"op": "upload", "files": ["state.txt", "state.txt.sig"]})

        self.assertEqual(h.db_names("db"), ["alpha", "eppkg", "split-bin", "split-lib"])
        self.assertEqual(h.db_names("files"), ["alpha", "eppkg", "split-bin", "split-lib"])
        state = h.state_text()
        self.assertIn(f"# generated {t0}\n", state)
        self.assertIn("alpha 1.0-1 ok checked\n", state)
        self.assertIn("eppkg 1:2.0-1 ok checked\n", state)
        self.assertIn("splitbase 3.0-1 ok checked\n", state)
        self.assertEqual(h.failures_text(), "")
        self.assertEqual((h.rel_dir / "state.txt.sig").read_bytes(), _base.mock_sig(state.encode("utf-8")))

        # Second cycle 1 hour later: complete no-op.
        c2 = h.run_cycle(now=t0 + 3600, today="2026-12-13", specs=specs)
        self.assertEqual(c2["plan_res"].returncode, 0, c2["plan_res"].stderr)
        self.assertEqual(json.loads(c2["plan_out"]["need"]), [])
        self.assertEqual(c2["plan_out"]["sync_state"], "false")
        self.assertIsNone(c2["prune_res"])
        self.assertIsNone(c2["publish_res"])
        self.assertEqual(h.gh_events(), [])

    def test_e2e_ok_to_failed_outdated_retry_and_recovery(self):
        h = _PipelineHarness(self.root)
        h.set_arch_dbs(
            core_entries=[{"name": "alpha", "ver": "1.0-1"}],
            extra_entries=[{"name": "beta", "ver": "1.0-1"}],
        )
        h.set_packages(["alpha", "beta"])
        specs = {
            "alpha": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "alpha"}]},
            "beta": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "beta"}]},
        }
        t0 = 1_700_000_000
        c0 = h.run_cycle(now=t0 - 3600, today="2026-12-13", specs=specs)
        self.assertEqual(c0["publish_res"].returncode, 0, c0["publish_res"].stderr)

        # Cycle 1 (Day 0): Arch bumps alpha to 2.0-1, alpha check() fails.
        h.set_arch_dbs(
            core_entries=[{"name": "alpha", "ver": "2.0-1"}],
            extra_entries=[{"name": "beta", "ver": "1.0-1"}],
        )
        specs["alpha"] = {"ver": "2.0", "rel": "1", "subpkgs": [{"name": "alpha"}], "fail_check": True}
        c1 = h.run_cycle(now=t0, today="2026-12-13", specs=specs)
        self.assertEqual(c1["plan_out"]["sync_state"], "true")
        self.assertEqual(json.loads(c1["plan_out"]["outdated"]), {"alpha": t0})
        self.assertEqual(c1["prune_res"].returncode, 0, c1["prune_res"].stderr)
        self.assertNotEqual(c1["build_results"]["alpha"].returncode, 0)
        self.assertEqual(c1["publish_res"].returncode, 0, c1["publish_res"].stderr)
        # Old ok build kept in db; state records both ok+outdated_since and failed.
        self.assertEqual(h.db_names("db"), ["alpha", "beta"])
        state1 = h.state_text()
        self.assertIn(f"alpha 1.0-1 ok {t0} checked\n", state1)
        self.assertIn("alpha 2.0-1 failed 2026-12-13\n", state1)
        self.assertIn("beta 1.0-1 ok checked\n", state1)
        self.assertEqual(h.failures_text(), "alpha 2.0-1 new\n")

        # Cycle 2 (Day 0 + 1h, scheduled): same-day failure skipped, no build, no state change.
        c2 = h.run_cycle(now=t0 + 3600, today="2026-12-13", specs=specs, retry="")
        self.assertEqual(json.loads(c2["plan_out"]["need"]), [])
        self.assertEqual(c2["plan_out"]["sync_state"], "false")
        self.assertIsNone(c2["publish_res"])

        # Cycle 3 (Day 1, scheduled): daily retry fails again -> marked 'known', outdated_since stays t0.
        t1 = t0 + 86400
        c3 = h.run_cycle(now=t1, today="2026-12-14", specs=specs, retry="")
        self.assertEqual([x["base"] for x in json.loads(c3["plan_out"]["need"])], ["alpha"])
        self.assertNotEqual(c3["build_results"]["alpha"].returncode, 0)
        self.assertEqual(c3["publish_res"].returncode, 0, c3["publish_res"].stderr)
        state3 = h.state_text()
        self.assertIn(f"alpha 1.0-1 ok {t0} checked\n", state3)
        self.assertIn("alpha 2.0-1 failed 2026-12-14\n", state3)
        self.assertEqual(h.failures_text(), "alpha 2.0-1 known\n")
        self.assertEqual(h.db_names("db"), ["alpha", "beta"])

        # Cycle 4 (Day 2): build fix succeeds -> transitions to clean ok, old asset placed in grace.
        t2 = t0 + 2 * 86400
        specs["alpha"] = {"ver": "2.0", "rel": "1", "subpkgs": [{"name": "alpha"}]}
        c4 = h.run_cycle(now=t2, today="2026-12-15", specs=specs)
        self.assertEqual(c4["build_results"]["alpha"].returncode, 0, c4["build_results"]["alpha"].stderr)
        self.assertEqual(c4["publish_res"].returncode, 0, c4["publish_res"].stderr)
        state4 = h.state_text()
        self.assertIn("alpha 2.0-1 ok checked\n", state4)
        self.assertNotIn("alpha 1.0-1", state4)
        self.assertNotIn("alpha 2.0-1 failed", state4)
        self.assertIn(f"# grace alpha-1.0-1.0-x86_64.pkg.tar.zst {t2 + 86400}\n", state4)
        self.assertTrue((h.rel_dir / "alpha-1.0-1.0-x86_64.pkg.tar.zst").is_file())
        self.assertTrue((h.rel_dir / "alpha-2.0-1.0-x86_64.pkg.tar.zst").is_file())
        self.assertEqual(h.failures_text(), "")

    def test_e2e_retry_env_overrides_same_day_failure(self):
        h = _PipelineHarness(self.root)
        h.set_arch_dbs(
            core_entries=[{"name": "alpha", "ver": "1.0-1"}],
            extra_entries=[{"name": "placeholder", "ver": "1.0-1"}],
        )
        h.set_packages(["alpha"])
        t0 = 1_700_000_000
        # Initial build fails.
        c1 = h.run_cycle(
            now=t0,
            today="2026-12-13",
            specs={"alpha": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "alpha"}], "fail_build": True}},
        )
        self.assertEqual(c1["publish_res"].returncode, 0, c1["publish_res"].stderr)
        self.assertIn("alpha 1.0-1 failed 2026-12-13\n", h.state_text())
        self.assertEqual(h.failures_text(), "alpha 1.0-1 new\n")

        # Same day with RETRY=1 (push/workflow_dispatch): rebuilds and transitions failed -> ok.
        c2 = h.run_cycle(
            now=t0 + 600,
            today="2026-12-13",
            retry="1",
            specs={"alpha": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "alpha"}]}},
        )
        self.assertEqual(c2["build_results"]["alpha"].returncode, 0, c2["build_results"]["alpha"].stderr)
        self.assertEqual(c2["publish_res"].returncode, 0, c2["publish_res"].stderr)
        state2 = h.state_text()
        non_comment = [ln for ln in state2.splitlines() if ln and not ln.startswith("#")]
        self.assertEqual(non_comment, ["alpha 1.0-1 ok checked"])
        self.assertNotIn("alpha 1.0-1 failed", state2)
        self.assertNotIn("# timeout alpha", state2)
        self.assertEqual(h.db_names("db"), ["alpha"])
        self.assertEqual(h.failures_text(), "")

    def test_e2e_stale_over_7d_pruned_and_grace_expired_deleted(self):
        h = _PipelineHarness(self.root)
        h.set_arch_dbs(
            core_entries=[{"name": "alpha", "ver": "1.0-1"}],
            extra_entries=[{"name": "beta", "ver": "1.0-1"}],
        )
        h.set_packages(["alpha", "beta"])
        t0 = 1_700_000_000
        init_specs = {
            "alpha": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "alpha"}]},
            "beta": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "beta"}]},
        }
        self.assertEqual(h.run_cycle(now=t0 - 100, today="2026-12-13", specs=init_specs)["publish_res"].returncode, 0)

        # Day 0: alpha diverges (2.0-1) and fails.
        h.set_arch_dbs(
            core_entries=[{"name": "alpha", "ver": "2.0-1"}],
            extra_entries=[{"name": "beta", "ver": "1.0-1"}],
        )
        fail_specs = {"alpha": {"ver": "2.0", "rel": "1", "subpkgs": [{"name": "alpha"}], "fail_check": True}}
        self.assertEqual(h.run_cycle(now=t0, today="2026-12-13", specs=fail_specs)["publish_res"].returncode, 0)
        self.assertIn(f"alpha 1.0-1 ok {t0} checked\n", h.state_text())

        # Day 5: Arch bumps alpha again to 2.1-1; outdated_since stays t0.
        h.set_arch_dbs(
            core_entries=[{"name": "alpha", "ver": "2.1-1"}],
            extra_entries=[{"name": "beta", "ver": "1.0-1"}],
        )
        fail_specs_21 = {"alpha": {"ver": "2.1", "rel": "1", "subpkgs": [{"name": "alpha"}], "fail_check": True}}
        c5 = h.run_cycle(now=t0 + 5 * 86400, today="2026-12-18", specs=fail_specs_21)
        self.assertEqual(json.loads(c5["plan_out"]["stale"]), [])
        self.assertEqual(json.loads(c5["plan_out"]["outdated"]), {"alpha": t0})
        self.assertIn(f"alpha 1.0-1 ok {t0} checked\n", h.state_text())

        # Exact 7 days (t0 + 604800): still kept in db.
        c7 = h.run_cycle(now=t0 + _base.SEVEN_DAYS, today="2026-12-20", specs=fail_specs_21)
        self.assertEqual(json.loads(c7["plan_out"]["stale"]), [])
        self.assertEqual(h.db_names("db"), ["alpha", "beta"])

        # 7 days + 1s: pruned from db & ok state, kept as failed, old asset enters grace (3600s).
        t_over = t0 + _base.SEVEN_DAYS + 1
        c_over = h.run_cycle(now=t_over, today="2026-12-21", specs=fail_specs_21, grace_seconds=3600)
        self.assertEqual(json.loads(c_over["plan_out"]["stale"]), ["alpha"])
        self.assertEqual(json.loads(c_over["plan_out"]["drop"]), [])
        self.assertEqual(c_over["prune_res"].returncode, 0, c_over["prune_res"].stderr)
        self.assertEqual(c_over["publish_res"].returncode, 0, c_over["publish_res"].stderr)
        self.assertEqual(h.db_names("db"), ["beta"])
        self.assertEqual(h.db_names("files"), ["beta"])
        state_over = h.state_text()
        self.assertNotIn("alpha 1.0-1 ok", state_over)
        self.assertIn("alpha 2.1-1 failed 2026-12-21\n", state_over)
        self.assertIn(f"# grace alpha-1.0-1.0-x86_64.pkg.tar.zst {t_over + 3600}\n", state_over)
        self.assertTrue((h.rel_dir / "alpha-1.0-1.0-x86_64.pkg.tar.zst").is_file())
        self.assertEqual(h.failures_text(), "alpha 2.1-1 known\n")

        # At grace expiry (same day so need=[] and heartbeat_due=0): grace_expired alone triggers prune cleanup.
        c_exp = h.run_cycle(now=t_over + 3600, today="2026-12-21", specs=fail_specs_21, grace_seconds=3600)
        self.assertEqual(json.loads(c_exp["plan_out"]["need"]), [])
        self.assertEqual(c_exp["plan_out"]["sync_state"], "true")
        self.assertEqual(c_exp["prune_res"].returncode, 0, c_exp["prune_res"].stderr)
        self.assertIsNone(c_exp["publish_res"])
        self.assertFalse((h.rel_dir / "alpha-1.0-1.0-x86_64.pkg.tar.zst").exists())
        self.assertFalse((h.rel_dir / "alpha-1.0-1.0-x86_64.pkg.tar.zst.sig").exists())
        self.assertNotIn("# grace alpha", h.state_text())
        self.assertTrue((h.rel_dir / "beta-1.0-1.0-x86_64.pkg.tar.zst").is_file())

    def test_e2e_removed_packages_dropped_arch_gone_and_cachy_adopted(self):
        h = _PipelineHarness(self.root)
        h.set_arch_dbs(
            core_entries=[
                {"name": "keeppkg", "ver": "1.0-1"},
                {"name": "uninstalled", "ver": "1.0-1"},
            ],
            extra_entries=[
                {"name": "gonearch", "ver": "1.0-1"},
                {"name": "cachyadopted", "ver": "1.0-1"},
                {"name": "droppedfail", "ver": "1.0-1"},
            ],
        )
        h.set_packages(["keeppkg", "uninstalled", "gonearch", "cachyadopted", "droppedfail"])
        t0 = 1_700_000_000
        init_specs = {
            "keeppkg": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "keeppkg"}]},
            "uninstalled": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "uninstalled"}]},
            "gonearch": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "gonearch"}]},
            "cachyadopted": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "cachyadopted"}]},
            "droppedfail": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "droppedfail"}], "fail_build": True},
        }
        c1 = h.run_cycle(now=t0, today="2026-12-13", specs=init_specs)
        self.assertEqual(c1["publish_res"].returncode, 0, c1["publish_res"].stderr)
        self.assertEqual(h.db_names("db"), ["cachyadopted", "gonearch", "keeppkg", "uninstalled"])

        # Remove uninstalled & droppedfail from packages.txt, drop gonearch from Arch, add cachyadopted to CachyOS.
        h.set_packages(["keeppkg", "gonearch", "cachyadopted"])
        h.set_arch_dbs(
            core_entries=[{"name": "keeppkg", "ver": "1.0-1"}],
            extra_entries=[{"name": "cachyadopted", "ver": "1.0-1"}],
        )
        h.set_cachy_dbs({"cachyos-v3": [{"name": "cachyadopted", "ver": "1.0-1"}]})

        c2 = h.run_cycle(now=t0 + 3600, today="2026-12-13", specs=init_specs, grace_seconds=0)
        self.assertEqual(c2["plan_res"].returncode, 0, c2["plan_res"].stderr)
        self.assertEqual(json.loads(c2["plan_out"]["need"]), [])
        self.assertEqual(json.loads(c2["plan_out"]["stale"]), ["cachyadopted", "gonearch", "uninstalled"])
        self.assertEqual(
            json.loads(c2["plan_out"]["drop"]),
            ["cachyadopted", "droppedfail", "gonearch", "uninstalled"],
        )
        self.assertEqual(c2["plan_out"]["sync_state"], "true")
        self.assertEqual(c2["prune_res"].returncode, 0, c2["prune_res"].stderr)
        self.assertIsNone(c2["publish_res"])

        self.assertEqual(h.db_names("db"), ["keeppkg"])
        self.assertEqual(h.db_names("files"), ["keeppkg"])
        state2 = h.state_text()
        self.assertIn("keeppkg 1.0-1 ok checked\n", state2)
        for gone in ("cachyadopted", "droppedfail", "gonearch", "uninstalled"):
            self.assertNotIn(f"{gone} ", state2)
            self.assertFalse((h.rel_dir / f"{gone}-1.0-1.0-x86_64.pkg.tar.zst").exists())
        self.assertTrue((h.rel_dir / "keeppkg-1.0-1.0-x86_64.pkg.tar.zst").is_file())

        # Subsequent cycle is a clean no-op.
        c3 = h.run_cycle(now=t0 + 7200, today="2026-12-13", specs=init_specs)
        self.assertEqual(c3["plan_out"]["sync_state"], "false")
        self.assertEqual(json.loads(c3["plan_out"]["need"]), [])

    def test_e2e_point_pkgrel_upgrade_and_nocheck_opt_out(self):
        h = _PipelineHarness(self.root)
        h.set_arch_dbs(
            core_entries=[{"name": "ptpkg", "ver": "1.0-1.1"}],
            extra_entries=[{"name": "nocheckpkg", "ver": "2.0-1"}],
        )
        h.set_packages(["ptpkg", "nocheckpkg"])
        h.set_buildopts("nocheckpkg\tnocheck\tupstream test suite requires hardware GPU\n")
        specs = {
            "ptpkg": {"ver": "1.0", "rel": "1.1", "subpkgs": [{"name": "ptpkg"}]},
            "nocheckpkg": {"ver": "2.0", "rel": "1", "subpkgs": [{"name": "nocheckpkg"}], "fail_check": True},
        }
        t0 = 1_700_000_000
        c1 = h.run_cycle(now=t0, today="2026-12-13", specs=specs)
        self.assertEqual(c1["build_results"]["ptpkg"].returncode, 0, c1["build_results"]["ptpkg"].stderr)
        self.assertEqual(c1["build_results"]["nocheckpkg"].returncode, 0, c1["build_results"]["nocheckpkg"].stderr)
        self.assertEqual(c1["publish_res"].returncode, 0, c1["publish_res"].stderr)

        # ptpkg 1.0-1.1 -> 1.0-1.2; nocheckpkg succeeds despite fail_check=True and passes publish.sh audit.
        self.assertTrue((h.rel_dir / "ptpkg-1.0-1.2-x86_64.pkg.tar.zst").is_file())
        self.assertTrue((h.rel_dir / "nocheckpkg-2.0-1.0-x86_64.pkg.tar.zst").is_file())
        self.assertEqual(h.db_names("db"), ["nocheckpkg", "ptpkg"])
        state = h.state_text()
        self.assertIn("ptpkg 1.0-1.1 ok checked\n", state)
        self.assertIn("nocheckpkg 2.0-1 ok checked\n", state)
        self.assertEqual(h.failures_text(), "")

    def test_e2e_timeout_three_failing_days_removes_from_repo(self):
        h = _PipelineHarness(self.root)
        h.set_arch_dbs(
            core_entries=[{"name": "beta", "ver": "1.0-1"}],
            extra_entries=[
                {"name": "alpha-bin", "base": "alpha", "ver": "1.0-1"},
                {"name": "alpha-lib", "base": "alpha", "ver": "1.0-1"},
            ],
        )
        h.set_packages(["alpha", "beta"])
        ok_specs = {
            "alpha": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "alpha-bin"}, {"name": "alpha-lib"}]},
            "beta": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "beta"}]},
        }
        t_init = _base.utc_epoch(2026, 12, 1, 0)
        c0 = h.run_cycle(now=t_init, today=_utc_day(t_init), specs=ok_specs)
        self.assertEqual(c0["publish_res"].returncode, 0, c0["publish_res"].stderr)
        self.assertEqual(h.db_names("db"), ["alpha-bin", "alpha-lib", "beta"])

        # Arch bumps alpha to 2.0-1 and builds fail check().
        h.set_arch_dbs(
            core_entries=[{"name": "beta", "ver": "1.0-1"}],
            extra_entries=[
                {"name": "alpha-bin", "base": "alpha", "ver": "2.0-1"},
                {"name": "alpha-lib", "base": "alpha", "ver": "2.0-1"},
            ],
        )
        fail_specs = {
            "alpha": {
                "ver": "2.0",
                "rel": "1",
                "subpkgs": [{"name": "alpha-bin"}, {"name": "alpha-lib"}],
                "fail_check": True,
            },
            "beta": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "beta"}]},
        }

        # Day 1 failure: streak=1, old ok build kept in db/files.
        t_d1 = _base.utc_epoch(2026, 12, 1, 2)
        c1 = h.run_cycle(now=t_d1, today=_utc_day(t_d1), specs=fail_specs)
        self.assertEqual(c1["publish_res"].returncode, 0, c1["publish_res"].stderr)
        self.assertNotEqual(c1["build_results"]["alpha"].returncode, 0)
        self.assertEqual(h.db_names("db"), ["alpha-bin", "alpha-lib", "beta"])
        st1 = h.state_text()
        self.assertIn("# timeout alpha 1 0 0\n", st1)
        self.assertIn(f"alpha 1.0-1 ok {t_d1} checked\n", st1)
        self.assertIn("alpha 2.0-1 failed 2026-12-01\n", st1)
        self.assertEqual(h.failures_text(), "alpha 2.0-1 new\n")

        # Same-day forced retry fails: streak stays 1 (not double-counted).
        t_d1_retry = _base.utc_epoch(2026, 12, 1, 6)
        c1r = h.run_cycle(now=t_d1_retry, today=_utc_day(t_d1_retry), specs=fail_specs, retry="1")
        self.assertEqual(c1r["publish_res"].returncode, 0, c1r["publish_res"].stderr)
        self.assertIn("# timeout alpha 1 0 0\n", h.state_text())
        self.assertEqual(h.db_names("db"), ["alpha-bin", "alpha-lib", "beta"])

        # Day 2 failure: streak=2, old ok build still kept.
        t_d2 = _base.utc_epoch(2026, 12, 2, 2)
        c2 = h.run_cycle(now=t_d2, today=_utc_day(t_d2), specs=fail_specs)
        self.assertEqual(c2["publish_res"].returncode, 0, c2["publish_res"].stderr)
        self.assertNotEqual(c2["build_results"]["alpha"].returncode, 0)
        self.assertEqual(h.db_names("db"), ["alpha-bin", "alpha-lib", "beta"])
        st2 = h.state_text()
        self.assertIn("# timeout alpha 2 0 0\n", st2)
        self.assertIn(f"alpha 1.0-1 ok {t_d1} checked\n", st2)
        self.assertIn("alpha 2.0-1 failed 2026-12-02\n", st2)
        self.assertEqual(h.failures_text(), "alpha 2.0-1 known\n")

        # Day 3 failure: 3 consecutive UTC days -> 1-week timeout, removed from db + files atomically.
        t_d3 = _base.utc_epoch(2026, 12, 3, 2)
        until_1w = t_d3 + _base.SEVEN_DAYS
        c3 = h.run_cycle(now=t_d3, today=_utc_day(t_d3), specs=fail_specs)
        self.assertEqual(c3["publish_res"].returncode, 0, c3["publish_res"].stderr)
        self.assertNotEqual(c3["build_results"]["alpha"].returncode, 0)
        self.assertEqual(h.db_names("db"), ["beta"])
        self.assertEqual(h.db_names("files"), ["beta"])
        st3 = h.state_text()
        self.assertIn(f"# timeout alpha 0 1 {until_1w}\n", st3)
        self.assertIn("alpha 2.0-1 failed 2026-12-03\n", st3)
        self.assertNotIn("alpha 1.0-1 ok", st3)
        self.assertIn(f"# grace alpha-bin-1.0-1.0-x86_64.pkg.tar.zst {t_d3 + 86400}\n", st3)
        self.assertIn(f"# grace alpha-lib-1.0-1.0-x86_64.pkg.tar.zst {t_d3 + 86400}\n", st3)
        self.assertTrue((h.rel_dir / "alpha-bin-1.0-1.0-x86_64.pkg.tar.zst").is_file())
        self.assertTrue((h.rel_dir / "alpha-lib-1.0-1.0-x86_64.pkg.tar.zst").is_file())
        self.assertEqual(h.failures_text(), "alpha 2.0-1 known\n")

        # During active timeout (1s before expiry): skipped even with RETRY=1 and Arch bump; expired grace deleted.
        h.set_arch_dbs(
            core_entries=[{"name": "beta", "ver": "1.0-1"}],
            extra_entries=[
                {"name": "alpha-bin", "base": "alpha", "ver": "2.1-1"},
                {"name": "alpha-lib", "base": "alpha", "ver": "2.1-1"},
            ],
        )
        fixed_specs = {
            "alpha": {"ver": "2.1", "rel": "1", "subpkgs": [{"name": "alpha-bin"}, {"name": "alpha-lib"}]},
            "beta": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "beta"}]},
        }
        c_mid = h.run_cycle(now=until_1w - 1, today=_utc_day(until_1w - 1), specs=fixed_specs, retry="1")
        self.assertEqual(c_mid["plan_res"].returncode, 0, c_mid["plan_res"].stderr)
        self.assertEqual(json.loads(c_mid["plan_out"]["need"]), [])
        self.assertEqual(c_mid["build_results"], {})
        self.assertIsNone(c_mid["publish_res"])
        self.assertEqual(c_mid["prune_res"].returncode, 0, c_mid["prune_res"].stderr)
        self.assertEqual(h.db_names("db"), ["beta"])
        self.assertEqual(h.db_names("files"), ["beta"])
        self.assertFalse((h.rel_dir / "alpha-bin-1.0-1.0-x86_64.pkg.tar.zst").exists())
        self.assertFalse((h.rel_dir / "alpha-lib-1.0-1.0-x86_64.pkg.tar.zst").exists())
        self.assertIn(f"# timeout alpha 0 1 {until_1w}\n", h.state_text())

    def test_e2e_timeout_rebuilt_after_one_week(self):
        h = _PipelineHarness(self.root)
        h.set_arch_dbs(
            core_entries=[{"name": "beta", "ver": "1.0-1"}],
            extra_entries=[{"name": "alpha", "ver": "1.0-1"}],
        )
        h.set_packages(["alpha", "beta"])
        t_init = _base.utc_epoch(2026, 12, 1, 0)
        init_specs = {
            "alpha": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "alpha"}]},
            "beta": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "beta"}]},
        }
        self.assertEqual(h.run_cycle(now=t_init, today=_utc_day(t_init), specs=init_specs)["publish_res"].returncode, 0)

        # Bump alpha to 2.0-1 and fail 3 consecutive UTC days -> 1-week timeout & removal.
        h.set_arch_dbs(
            core_entries=[{"name": "beta", "ver": "1.0-1"}],
            extra_entries=[{"name": "alpha", "ver": "2.0-1"}],
        )
        fail_specs = {
            "alpha": {"ver": "2.0", "rel": "1", "subpkgs": [{"name": "alpha"}], "fail_build": True},
            "beta": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "beta"}]},
        }
        fail_days = [
            _base.utc_epoch(2026, 12, 1, 3),
            _base.utc_epoch(2026, 12, 2, 3),
            _base.utc_epoch(2026, 12, 3, 3),
        ]
        for ts in fail_days:
            c = h.run_cycle(now=ts, today=_utc_day(ts), specs=fail_specs)
            self.assertEqual(c["publish_res"].returncode, 0, c["publish_res"].stderr)
        until_1w = fail_days[2] + _base.SEVEN_DAYS
        self.assertEqual(h.db_names("db"), ["beta"])
        self.assertIn(f"# timeout alpha 0 1 {until_1w}\n", h.state_text())

        # Fix the build; 1s before expiry is still skipped.
        fixed_specs = {
            "alpha": {"ver": "2.0", "rel": "1", "subpkgs": [{"name": "alpha"}]},
            "beta": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "beta"}]},
        }
        c_before = h.run_cycle(now=until_1w - 1, today=_utc_day(until_1w - 1), specs=fixed_specs, retry="1")
        self.assertEqual(c_before["plan_res"].returncode, 0, c_before["plan_res"].stderr)
        self.assertEqual(json.loads(c_before["plan_out"]["need"]), [])
        self.assertIsNone(c_before["publish_res"])
        self.assertEqual(h.db_names("db"), ["beta"])

        # At exact 1-week expiry (scheduled, retry=""): rebuilt and republished back into db + files.
        c_after = h.run_cycle(now=until_1w, today=_utc_day(until_1w), specs=fixed_specs, retry="")
        self.assertEqual(c_after["plan_res"].returncode, 0, c_after["plan_res"].stderr)
        self.assertEqual([x["base"] for x in json.loads(c_after["plan_out"]["need"])], ["alpha"])
        self.assertEqual(c_after["build_results"]["alpha"].returncode, 0, c_after["build_results"]["alpha"].stderr)
        self.assertEqual(c_after["publish_res"].returncode, 0, c_after["publish_res"].stderr)
        self.assertEqual(h.db_names("db"), ["alpha", "beta"])
        self.assertEqual(h.db_names("files"), ["alpha", "beta"])
        self.assertTrue((h.rel_dir / "alpha-2.0-1.0-x86_64.pkg.tar.zst").is_file())
        self.assertTrue((h.rel_dir / "alpha-2.0-1.0-x86_64.pkg.tar.zst.sig").is_file())
        st_ok = h.state_text()
        self.assertIn("alpha 2.0-1 ok checked\n", st_ok)
        self.assertIn("beta 1.0-1 ok checked\n", st_ok)
        self.assertNotIn("alpha 2.0-1 failed", st_ok)
        self.assertNotIn("# timeout alpha", st_ok)
        self.assertEqual(h.failures_text(), "")

        # Subsequent cycle 1h later is a complete no-op.
        c_noop = h.run_cycle(now=until_1w + 3600, today=_utc_day(until_1w + 3600), specs=fixed_specs)
        self.assertEqual(c_noop["plan_res"].returncode, 0, c_noop["plan_res"].stderr)
        self.assertEqual(json.loads(c_noop["plan_out"]["need"]), [])
        self.assertEqual(c_noop["plan_out"]["sync_state"], "false")
        self.assertIsNone(c_noop["prune_res"])
        self.assertIsNone(c_noop["publish_res"])

    def test_e2e_timeout_success_resets_rounds_and_streak(self):
        h = _PipelineHarness(self.root)
        h.set_arch_dbs(
            core_entries=[{"name": "beta", "ver": "1.0-1"}],
            extra_entries=[{"name": "alpha", "ver": "2.0-1"}],
        )
        h.set_packages(["alpha", "beta"])
        fail_specs_20 = {
            "alpha": {"ver": "2.0", "rel": "1", "subpkgs": [{"name": "alpha"}], "fail_build": True},
            "beta": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "beta"}]},
        }

        # Round 1: 3 consecutive failing days -> 1-week timeout (rounds=1).
        r1_days = [
            _base.utc_epoch(2026, 12, 1, 4),
            _base.utc_epoch(2026, 12, 2, 4),
            _base.utc_epoch(2026, 12, 3, 4),
        ]
        for ts in r1_days:
            c = h.run_cycle(now=ts, today=_utc_day(ts), specs=fail_specs_20)
            self.assertEqual(c["publish_res"].returncode, 0, c["publish_res"].stderr)
        until_1w = r1_days[2] + _base.SEVEN_DAYS
        self.assertIn(f"# timeout alpha 0 1 {until_1w}\n", h.state_text())

        # Round 2: after 1-week expiry, 3 more consecutive failing days -> 3-week timeout (rounds=2).
        r2_days = [until_1w, until_1w + 86400, until_1w + 2 * 86400]
        for ts in r2_days:
            c = h.run_cycle(now=ts, today=_utc_day(ts), specs=fail_specs_20)
            self.assertEqual(c["publish_res"].returncode, 0, c["publish_res"].stderr)
        until_3w = r2_days[2] + _base.THREE_WEEKS
        self.assertIn(f"# timeout alpha 0 2 {until_3w}\n", h.state_text())

        # At 3-week expiry, build succeeds -> transitions to clean ok and resets rounds/streak.
        ok_specs_20 = {
            "alpha": {"ver": "2.0", "rel": "1", "subpkgs": [{"name": "alpha"}]},
            "beta": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "beta"}]},
        }
        c_ok = h.run_cycle(now=until_3w, today=_utc_day(until_3w), specs=ok_specs_20)
        self.assertEqual(c_ok["build_results"]["alpha"].returncode, 0, c_ok["build_results"]["alpha"].stderr)
        self.assertEqual(c_ok["publish_res"].returncode, 0, c_ok["publish_res"].stderr)
        self.assertEqual(h.db_names("db"), ["alpha", "beta"])
        self.assertEqual(h.db_names("files"), ["alpha", "beta"])
        st_ok = h.state_text()
        self.assertIn("alpha 2.0-1 ok checked\n", st_ok)
        self.assertNotIn("# timeout alpha", st_ok)
        self.assertNotIn("alpha 2.0-1 failed", st_ok)
        self.assertEqual(h.failures_text(), "")

        # Later Arch bumps alpha to 3.0-1 and fails 3 consecutive days: timeout must reset to 1 week (rounds=1).
        h.set_arch_dbs(
            core_entries=[{"name": "beta", "ver": "1.0-1"}],
            extra_entries=[{"name": "alpha", "ver": "3.0-1"}],
        )
        fail_specs_30 = {
            "alpha": {"ver": "3.0", "rel": "1", "subpkgs": [{"name": "alpha"}], "fail_check": True},
            "beta": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "beta"}]},
        }
        post_days = [until_3w + 86400, until_3w + 2 * 86400, until_3w + 3 * 86400]
        c_p1 = h.run_cycle(now=post_days[0], today=_utc_day(post_days[0]), specs=fail_specs_30)
        self.assertEqual(c_p1["publish_res"].returncode, 0, c_p1["publish_res"].stderr)
        self.assertIn("# timeout alpha 1 0 0\n", h.state_text())
        self.assertEqual(h.failures_text(), "alpha 3.0-1 new\n")
        self.assertEqual(h.db_names("db"), ["alpha", "beta"])

        c_p2 = h.run_cycle(now=post_days[1], today=_utc_day(post_days[1]), specs=fail_specs_30)
        self.assertEqual(c_p2["publish_res"].returncode, 0, c_p2["publish_res"].stderr)
        self.assertIn("# timeout alpha 2 0 0\n", h.state_text())
        self.assertEqual(h.db_names("db"), ["alpha", "beta"])

        c_p3 = h.run_cycle(now=post_days[2], today=_utc_day(post_days[2]), specs=fail_specs_30)
        self.assertEqual(c_p3["publish_res"].returncode, 0, c_p3["publish_res"].stderr)
        st_post = h.state_text()
        self.assertIn(f"# timeout alpha 0 1 {post_days[2] + _base.SEVEN_DAYS}\n", st_post)
        self.assertNotIn("alpha 2.0-1 ok", st_post)
        self.assertEqual(h.db_names("db"), ["beta"])
        self.assertEqual(h.db_names("files"), ["beta"])

    def _seed_signed_release(self, h: _PipelineHarness, assets: dict):
        for name, data in assets.items():
            (h.rel_dir / name).write_bytes(data)
            (h.rel_dir / f"{name}.sig").write_bytes(_base.mock_sig(data))

    def test_e2e_unmarked_ok_rebuilt_once_then_marked_checked(self):
        h = _PipelineHarness(self.root)
        h.set_arch_dbs(
            core_entries=[{"name": "alpha", "ver": "1.0-1"}],
            extra_entries=[{"name": "beta", "ver": "1.0-1"}],
        )
        h.set_packages(["alpha", "beta"])
        t0 = _base.utc_epoch(2026, 12, 13, 12)
        old_alpha = _base.make_pkg_tar(
            "alpha", "alpha", "1.0-1.0",
            buildenv=("!distcc", "color", "!ccache", "!check", "!sign"),
        )
        beta_pkg = _base.make_pkg_tar("beta", "beta", "1.0-1.0")
        entries = [
            {"name": "alpha", "base": "alpha", "ver": "1.0-1.0", "filename": "alpha-1.0-1.0-x86_64.pkg.tar.zst"},
            {"name": "beta", "base": "beta", "ver": "1.0-1.0", "filename": "beta-1.0-1.0-x86_64.pkg.tar.zst"},
        ]
        self._seed_signed_release(h, {
            "arch-v3.db": _base.make_db_tar(entries),
            "arch-v3.files": _base.make_db_tar(entries, include_files=True),
            "alpha-1.0-1.0-x86_64.pkg.tar.zst": old_alpha,
            "beta-1.0-1.0-x86_64.pkg.tar.zst": beta_pkg,
            "state.txt": f"# generated {t0}\nalpha 1.0-1 ok\nbeta 1.0-1 ok checked\n".encode("utf-8"),
        })

        specs = {
            "alpha": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "alpha"}]},
            "beta": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "beta"}]},
        }
        # Cycle 1: unmarked alpha is planned once (checked beta is skipped), rebuilt with check(), and marked checked.
        c1 = h.run_cycle(now=t0 + 60, today=_utc_day(t0 + 60), specs=specs)
        self.assertEqual(c1["plan_res"].returncode, 0, c1["plan_res"].stderr)
        self.assertEqual(json.loads(c1["plan_out"]["need"]), [{"base": "alpha", "ver": "1.0-1", "tag": "1.0-1"}])
        self.assertEqual(json.loads(c1["plan_out"]["stale"]), [])
        self.assertEqual(c1["build_results"]["alpha"].returncode, 0, c1["build_results"]["alpha"].stderr)
        self.assertEqual(c1["publish_res"].returncode, 0, c1["publish_res"].stderr)

        new_alpha_path = h.rel_dir / "alpha-1.0-1.0-x86_64.pkg.tar.zst"
        self.assertNotEqual(new_alpha_path.read_bytes(), old_alpha)
        with tarfile.open(new_alpha_path, "r:*") as tf:
            bi_member = tf.extractfile(".BUILDINFO")
            self.assertIsNotNone(bi_member)
            assert bi_member is not None
            bi_text = bi_member.read().decode("utf-8")
        self.assertIn("buildenv = check\n", bi_text)
        self.assertNotIn("buildenv = !check\n", bi_text)
        self.assertEqual(h.db_names("db"), ["alpha", "beta"])
        self.assertEqual(h.db_names("files"), ["alpha", "beta"])
        st1 = h.state_text()
        self.assertIn("alpha 1.0-1 ok checked\n", st1)
        self.assertIn("beta 1.0-1 ok checked\n", st1)
        self.assertNotIn("# grace alpha", st1)
        self.assertEqual(h.failures_text(), "")

        # Cycle 2: alpha now carries the checked marker and is no longer planned.
        c2 = h.run_cycle(now=t0 + 3600, today=_utc_day(t0 + 3600), specs=specs)
        self.assertEqual(c2["plan_res"].returncode, 0, c2["plan_res"].stderr)
        self.assertEqual(json.loads(c2["plan_out"]["need"]), [])
        self.assertEqual(c2["plan_out"]["sync_state"], "false")
        self.assertEqual(c2["build_results"], {})
        self.assertIsNone(c2["prune_res"])
        self.assertIsNone(c2["publish_res"])
        self.assertEqual(h.gh_events(), [])

    def test_e2e_unmarked_ok_rebuild_check_failure_keeps_old_build_served(self):
        h = _PipelineHarness(self.root)
        h.set_arch_dbs(
            core_entries=[{"name": "alpha", "ver": "1.0-1"}],
            extra_entries=[{"name": "beta", "ver": "1.0-1"}],
        )
        h.set_packages(["alpha", "beta"])
        t0 = _base.utc_epoch(2026, 12, 13, 12)
        old_alpha = _base.make_pkg_tar(
            "alpha", "alpha", "1.0-1.0",
            buildenv=("!distcc", "color", "!ccache", "!check", "!sign"),
        )
        beta_pkg = _base.make_pkg_tar("beta", "beta", "1.0-1.0")
        entries = [
            {"name": "alpha", "base": "alpha", "ver": "1.0-1.0", "filename": "alpha-1.0-1.0-x86_64.pkg.tar.zst"},
            {"name": "beta", "base": "beta", "ver": "1.0-1.0", "filename": "beta-1.0-1.0-x86_64.pkg.tar.zst"},
        ]
        self._seed_signed_release(h, {
            "arch-v3.db": _base.make_db_tar(entries),
            "arch-v3.files": _base.make_db_tar(entries, include_files=True),
            "alpha-1.0-1.0-x86_64.pkg.tar.zst": old_alpha,
            "beta-1.0-1.0-x86_64.pkg.tar.zst": beta_pkg,
            "state.txt": f"# generated {t0}\nalpha 1.0-1 ok\nbeta 1.0-1 ok checked\n".encode("utf-8"),
        })

        fail_specs = {
            "alpha": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "alpha"}], "fail_check": True},
            "beta": {"ver": "1.0", "rel": "1", "subpkgs": [{"name": "beta"}]},
        }
        # Cycle 1: check() fails on the rebuild -> old alpha package stays published and untouched.
        c1 = h.run_cycle(now=t0 + 60, today=_utc_day(t0 + 60), specs=fail_specs)
        self.assertEqual(c1["plan_res"].returncode, 0, c1["plan_res"].stderr)
        self.assertEqual([x["base"] for x in json.loads(c1["plan_out"]["need"])], ["alpha"])
        self.assertEqual(json.loads(c1["plan_out"]["stale"]), [])
        self.assertEqual(json.loads(c1["plan_out"]["drop"]), [])
        self.assertNotEqual(c1["build_results"]["alpha"].returncode, 0)
        self.assertEqual(c1["publish_res"].returncode, 0, c1["publish_res"].stderr)

        self.assertEqual(h.db_names("db"), ["alpha", "beta"])
        self.assertEqual(h.db_names("files"), ["alpha", "beta"])
        self.assertEqual((h.rel_dir / "alpha-1.0-1.0-x86_64.pkg.tar.zst").read_bytes(), old_alpha)
        self.assertEqual((h.rel_dir / "alpha-1.0-1.0-x86_64.pkg.tar.zst.sig").read_bytes(), _base.mock_sig(old_alpha))
        st1 = h.state_text()
        self.assertIn("alpha 1.0-1 ok\n", st1)
        self.assertNotIn("alpha 1.0-1 ok checked", st1)
        self.assertIn("alpha 1.0-1 failed 2026-12-13\n", st1)
        self.assertIn("# timeout alpha 1 0 0\n", st1)
        self.assertIn("beta 1.0-1 ok checked\n", st1)
        self.assertEqual(h.failures_text(), "alpha 1.0-1 new\n")

        # Client-side local filter continues serving the old alpha build after the failed check() rebuild.
        mod = _base.load_local_module()
        local_cache = self.root / "local_cache"
        local_sync = self.root / "local_sync"
        local_cache.mkdir()
        local_sync.mkdir()
        mod.CACHE = local_cache
        mod.SYNC = local_sync
        for repo in mod.CACHYOS_REPOS:
            (local_sync / f"{repo}.db").write_bytes(_base.make_db_tar([{"name": f"only-{repo}", "ver": "1.0-1"}]))
        remote = {
            mod.ARCH.format("core"): (h.arch_dir / "core.db").read_bytes(),
            mod.ARCH.format("extra"): (h.arch_dir / "extra.db").read_bytes(),
            mod.GH + "arch-v3.db": (h.rel_dir / "arch-v3.db").read_bytes(),
            mod.GH + "arch-v3.db.sig": (h.rel_dir / "arch-v3.db.sig").read_bytes(),
            mod.GH + "state.txt": (h.rel_dir / "state.txt").read_bytes(),
            mod.GH + "state.txt.sig": (h.rel_dir / "state.txt.sig").read_bytes(),
        }

        def fake_fetch(url, cache=None):
            val = remote[url]
            if cache:
                (local_cache / cache).write_bytes(val)
            return val

        with mock.patch.object(mod, "fetch", side_effect=fake_fetch), \
             mock.patch.object(mod, "verify", side_effect=lambda d, s: s == _base.mock_sig(d)), \
             mock.patch.object(mod, "log", lambda _msg: None):
            self.assertEqual(_base.db_pkg_names(mod.build("db", now=t0 + 60)), ["alpha", "beta"])

        # Same-day scheduled cycle skips alpha without dropping the old build.
        c2 = h.run_cycle(now=t0 + 3600, today=_utc_day(t0 + 3600), specs=fail_specs, retry="")
        self.assertEqual(c2["plan_res"].returncode, 0, c2["plan_res"].stderr)
        self.assertEqual(json.loads(c2["plan_out"]["need"]), [])
        self.assertEqual(json.loads(c2["plan_out"]["stale"]), [])
        self.assertEqual(c2["plan_out"]["sync_state"], "false")
        self.assertEqual(h.db_names("db"), ["alpha", "beta"])

    def test_e2e_nocheck_opt_out_gets_checked_marker_and_does_not_loop(self):
        h = _PipelineHarness(self.root)
        h.set_arch_dbs(
            core_entries=[{"name": "nocheckpkg", "ver": "2.0-1"}],
            extra_entries=[{"name": "placeholder", "ver": "1.0-1"}],
        )
        h.set_packages(["nocheckpkg"])
        h.set_buildopts("nocheckpkg\tnocheck\tupstream test suite requires hardware GPU\n")
        specs = {
            "nocheckpkg": {"ver": "2.0", "rel": "1", "subpkgs": [{"name": "nocheckpkg"}], "fail_check": True},
        }
        t0 = _base.utc_epoch(2026, 12, 13, 12)

        # Cycle 1: built with --nocheck, audited against buildopts.conf, published with checked marker.
        c1 = h.run_cycle(now=t0, today=_utc_day(t0), specs=specs)
        self.assertEqual(c1["plan_res"].returncode, 0, c1["plan_res"].stderr)
        self.assertEqual([x["base"] for x in json.loads(c1["plan_out"]["need"])], ["nocheckpkg"])
        self.assertEqual(c1["build_results"]["nocheckpkg"].returncode, 0, c1["build_results"]["nocheckpkg"].stderr)
        self.assertEqual(c1["publish_res"].returncode, 0, c1["publish_res"].stderr)
        self.assertEqual(h.db_names("db"), ["nocheckpkg"])
        self.assertIn("nocheckpkg 2.0-1 ok checked\n", h.state_text())
        self.assertEqual(h.failures_text(), "")

        # Cycle 2 (1h later): no-op, not scheduled again.
        c2 = h.run_cycle(now=t0 + 3600, today=_utc_day(t0 + 3600), specs=specs)
        self.assertEqual(c2["plan_res"].returncode, 0, c2["plan_res"].stderr)
        self.assertEqual(json.loads(c2["plan_out"]["need"]), [])
        self.assertEqual(c2["plan_out"]["sync_state"], "false")
        self.assertEqual(c2["build_results"], {})
        self.assertIsNone(c2["publish_res"])
        self.assertEqual(h.gh_events(), [])

        # Cycle 3 (next day + RETRY=1): heartbeat refreshes state.txt, preserves checked marker, still no rebuild.
        t1 = t0 + 86400
        c3 = h.run_cycle(now=t1, today=_utc_day(t1), specs=specs, retry="1")
        self.assertEqual(c3["plan_res"].returncode, 0, c3["plan_res"].stderr)
        self.assertEqual(json.loads(c3["plan_out"]["need"]), [])
        self.assertEqual(c3["plan_out"]["sync_state"], "true")
        self.assertEqual(c3["prune_res"].returncode, 0, c3["prune_res"].stderr)
        self.assertEqual(c3["build_results"], {})
        self.assertIsNone(c3["publish_res"])
        self.assertIn("nocheckpkg 2.0-1 ok checked\n", h.state_text())

        # Cycle 4 (1h after heartbeat): complete no-op.
        c4 = h.run_cycle(now=t1 + 3600, today=_utc_day(t1 + 3600), specs=specs)
        self.assertEqual(c4["plan_res"].returncode, 0, c4["plan_res"].stderr)
        self.assertEqual(json.loads(c4["plan_out"]["need"]), [])
        self.assertEqual(c4["plan_out"]["sync_state"], "false")
        self.assertEqual(h.gh_events(), [])


if __name__ == "__main__":
    unittest.main()
