"""Offline grammar and nocheck-reason parity tests for buildopts.conf.

Verifies that build.sh and publish.sh enforce the exact same tab-separated
buildopts.conf grammar, reject identical malformed entries and empty nocheck
reasons, isolate nocheck per pkgbase, and handle the checked-in buildopts.conf.
"""
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    from tests import test_arch_v3 as _base
except ImportError:
    import test_arch_v3 as _base  # type: ignore[no-redef]


PKGBASE_RE = re.compile(r"^[A-Za-z0-9@_][A-Za-z0-9@._+-]*$")
VALID_TOOLS = {"meson", "cmake", "deps", "makepkg", "nocheck"}


class TestBuildoptsSharedGrammar(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        _base.write_py_shim(self.bin_dir, "sudo", _base.SUDO_SHIM_CODE)
        _base.write_py_shim(self.bin_dir, "git", _base.GIT_SHIM_CODE)
        _base.write_py_shim(self.bin_dir, "pacman", _base.PACMAN_SHIM_CODE)
        _base.write_py_shim(self.bin_dir, "makepkg", _base.MAKEPKG_SHIM_CODE)
        _base.write_py_shim(self.bin_dir, "gh", _base.GH_SHIM_CODE)
        _base.write_py_shim(self.bin_dir, "gpg", _base.GPG_SHIM_CODE)
        _base.write_py_shim(self.bin_dir, "repo-add", _base.REPO_ADD_SHIM_CODE)
        _base.write_py_shim(self.bin_dir, "repo-remove", _base.REPO_REMOVE_SHIM_CODE)
        if shutil.which("jq") is None:
            _base.write_py_shim(self.bin_dir, "jq", _base.JQ_SHIM_CODE)
        self.idx = 0

    def _path_env(self) -> str:
        return f"{self.bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"

    def _run_build(self, base: str, tag: str, conf_text=None, conf_path=None, extra_env=None):
        self.idx += 1
        run_dir = self.root / f"build-{self.idx}"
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
        if conf_path is None:
            conf_path = run_dir / "buildopts.conf"
            conf_path.write_text(conf_text or "", encoding="utf-8")
        mk_log = run_dir / "makepkg.jsonl"
        pm_log = run_dir / "pacman.jsonl"
        ver, _, rel = tag.rpartition("-")
        env = {
            "PATH": self._path_env(),
            "SKIP_CONTAINER_SETUP": "1",
            "OUT_DIR": str(out_dir),
            "BUILDOPTS_FILE": str(conf_path),
            "MAKEPKG_CONF": str(makepkg_conf),
            "MAKEPKG_CONF_D": str(conf_d),
            "BUILDER_HOME": str(builder_home),
            "WRAPPER_DIR": str(wrapper_dir),
            "BUILD_TMP_DIR": str(tmp_dir),
            "MOCK_PKGBASE": base,
            "MOCK_PKGVER": ver or "1.0",
            "MOCK_PKGREL": rel or "1",
            "MOCK_MAKEPKG_LOG": str(mk_log),
            "MOCK_PACMAN_LOG": str(pm_log),
        }
        if extra_env:
            env.update(extra_env)
        res = subprocess.run(
            ["bash", str(_base.BUILD_SH), base, tag],
            cwd=run_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        mk_calls = (
            [json.loads(ln) for ln in mk_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if mk_log.is_file()
            else []
        )
        pm_calls = (
            [json.loads(ln) for ln in pm_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if pm_log.is_file()
            else []
        )
        return {
            "res": res,
            "out_dir": out_dir,
            "conf_d": conf_d,
            "makepkg_conf": makepkg_conf,
            "wrapper_dir": wrapper_dir,
            "mk_calls": mk_calls,
            "pm_calls": pm_calls,
        }

    def _run_publish(
        self,
        base: str,
        ver: str = "1.0-1",
        conf_text=None,
        conf_path=None,
        buildenv=("!distcc", "color", "!ccache", "check", "!sign"),
    ):
        self.idx += 1
        run_dir = self.root / f"pub-{self.idx}"
        rel_dir = run_dir / "release"
        work_dir = run_dir / "work"
        pkg_dir = work_dir / "pkgs" / f"pkg-{base}"
        for d in (rel_dir, work_dir, pkg_dir):
            d.mkdir(parents=True)
        gh_log = run_dir / "gh.jsonl"
        gh_log.write_text("", encoding="utf-8")

        state0 = b"# generated 1000\n"
        (rel_dir / "state.txt").write_bytes(state0)
        (rel_dir / "state.txt.sig").write_bytes(_base.mock_sig(state0))

        v3_ver = f"{ver}.0"
        pkg_fname = f"{base}-{v3_ver}-x86_64.pkg.tar.zst"
        (pkg_dir / pkg_fname).write_bytes(_base.make_pkg_tar(base, base, v3_ver, buildenv=buildenv))

        if conf_path is None:
            conf_path = run_dir / "buildopts.conf"
            conf_path.write_text(conf_text or "", encoding="utf-8")

        env = {
            "PATH": self._path_env(),
            "SKIP_PACMAN_INSTALL": "1",
            "GITHUB_REPOSITORY": "owner/arch-v3-repo",
            "GPG_PRIVATE_KEY": "MOCK-PRIVATE-KEY",
            "MOCK_RELEASE_DIR": str(rel_dir),
            "MOCK_GH_LOG": str(gh_log),
            "BUILDOPTS_FILE": str(conf_path),
            "NEED": json.dumps([{"base": base, "ver": ver, "tag": ver.replace(":", "-")}]),
            "NEED_PKGS": json.dumps({base: {base: ver}}),
            "NOW": "2000",
            "TODAY": "2026-12-13",
        }
        res = subprocess.run(
            ["bash", str(_base.PUBLISH_SH)],
            cwd=work_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return {
            "res": res,
            "rel_dir": rel_dir,
            "work_dir": work_dir,
            "pkg_fname": pkg_fname,
        }

    def test_shared_valid_grammar_accepted_by_both_build_and_publish(self):
        # Exercises comments, blank/whitespace lines, all 5 tools, special pkgbase chars,
        # embedded tabs in reason, and EOF without trailing newline.
        conf = (
            "# leading comment\n"
            "   # indented comment\n"
            "\n"
            "   \t  \n"
            "a@b_1.2+3-4\tmeson\t-Dexamples=disabled\n"
            "other-cmake\tcmake\t-DBUILD_EXAMPLES=OFF\n"
            "foo\tdeps\tdep-one dep-two\n"
            'foo\tmakepkg\tCFLAGS+=" -fPIC"; CXXFLAGS+=" -fPIC"\n'
            "foo\tnocheck\treason\twith\ttabs and 'quotes' (no trailing newline)"
        )
        b = self._run_build("foo", "1.0-1", conf_text=conf, extra_env={"MOCK_CHECK_FAIL": "1"})
        self.assertEqual(b["res"].returncode, 0, b["res"].stderr)
        self.assertIn("--nocheck", b["mk_calls"][-1])
        self.assertTrue(any("dep-one" in call and "dep-two" in call for call in b["pm_calls"]))
        self.assertEqual(len(list(b["out_dir"].glob("*.pkg.tar.zst"))), 1)

        # Per-pkgbase makepkg flags come last; Arch's -O2 stays, no -O3, no FMA contraction.
        flags = subprocess.run(
            [
                "bash", "-c",
                'source "$1"; source "$2"; printf "%s\\n%s\\n" "$CFLAGS" "$CXXFLAGS"',
                "_", str(b["makepkg_conf"]), str(b["conf_d"] / "zz-v3.conf"),
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        self.assertEqual(len(flags), 2)
        for fl in flags:
            self.assertIn("-march=x86-64-v3", fl)
            self.assertIn(" -O2 ", fl)
            self.assertIn(" -ffp-contract=off ", fl)
            self.assertNotIn("-O3", fl)
            self.assertTrue(fl.endswith(" -fPIC"), fl)

        p = self._run_publish(
            "foo",
            conf_text=conf,
            buildenv=("!distcc", "color", "!ccache", "!check", "!sign"),
        )
        self.assertEqual(p["res"].returncode, 0, p["res"].stderr)
        self.assertTrue((p["rel_dir"] / p["pkg_fname"]).is_file())
        self.assertEqual(_base.db_pkg_names((p["rel_dir"] / "arch-v3.db").read_bytes()), ["foo"])

    def test_shared_invalid_grammar_rejected_by_both_build_and_publish(self):
        invalid_cases = [
            ("no_tab_spaces", "foo deps extra\n"),
            ("missing_args_meson", "foo\tmeson\n"),
            ("missing_args_cmake", "foo\tcmake\n"),
            ("missing_args_deps", "foo\tdeps\n"),
            ("missing_args_makepkg", "foo\tmakepkg\n"),
            ("empty_args_meson", "foo\tmeson\t\n"),
            ("whitespace_args_deps", "foo\tdeps\t   \t \n"),
            ("whitespace_args_makepkg", "foo\tmakepkg\t  \n"),
            ("unknown_tool", "foo\tautotools\t--disable-docs\n"),
            ("uppercase_tool", "foo\tNOCHECK\treason\n"),
            ("leading_space_tool", "foo\t nocheck\treason\n"),
            ("trailing_space_tool", "foo\tnocheck \treason\n"),
            ("empty_pkgbase", "\tdeps\textra\n"),
            ("leading_dash_pkgbase", "-foo\tdeps\textra\n"),
            ("leading_dot_pkgbase", ".foo\tdeps\textra\n"),
            ("leading_plus_pkgbase", "+foo\tdeps\textra\n"),
            ("space_in_pkgbase", "foo bar\tdeps\textra\n"),
            ("shell_meta_pkgbase", "foo;id\tdeps\textra\n"),
            ("unrelated_pkg_malformed", "other\tbadtool\tx\n"),
        ]
        for label, content in invalid_cases:
            b = self._run_build("foo", "1.0-1", conf_text=content)
            self.assertNotEqual(b["res"].returncode, 0, f"build.sh should reject {label}")
            self.assertIn("ERROR:", b["res"].stderr, f"build.sh {label}")
            self.assertEqual(list(b["out_dir"].glob("*.pkg.tar.zst")), [], f"build.sh {label}")

            p = self._run_publish("foo", conf_text=content)
            self.assertNotEqual(p["res"].returncode, 0, f"publish.sh should reject {label}")
            self.assertIn("ERROR:", p["res"].stderr, f"publish.sh {label}")
            self.assertFalse((p["rel_dir"] / p["pkg_fname"]).exists(), f"publish.sh {label}")
            self.assertFalse((p["rel_dir"] / "arch-v3.db").exists(), f"publish.sh {label}")

        # Missing buildopts.conf file must fail closed in both scripts.
        missing = self.root / "nonexistent-buildopts.conf"
        b_miss = self._run_build("foo", "1.0-1", conf_path=missing)
        self.assertNotEqual(b_miss["res"].returncode, 0)
        self.assertIn("ERROR:", b_miss["res"].stderr)
        p_miss = self._run_publish("foo", conf_path=missing)
        self.assertNotEqual(p_miss["res"].returncode, 0)
        self.assertIn("ERROR:", p_miss["res"].stderr)

    def test_nocheck_reason_cases_and_cross_package_isolation(self):
        # 1. Missing/empty/whitespace/CR nocheck reasons rejected by BOTH build.sh and publish.sh.
        bad_nocheck = [
            ("no_tab", "foo\tnocheck\n"),
            ("empty_reason", "foo\tnocheck\t\n"),
            ("spaces_and_tabs", "foo\tnocheck\t   \t  \n"),
            ("cr_only_reason", "foo\tnocheck\t\r\n"),
            ("crlf_no_tab", "foo\tnocheck\r\n"),
            ("other_pkg_missing_reason", "other\tnocheck\n"),
        ]
        for label, content in bad_nocheck:
            b = self._run_build("foo", "1.0-1", conf_text=content)
            self.assertNotEqual(b["res"].returncode, 0, f"build.sh {label}")
            self.assertIn("ERROR:", b["res"].stderr, f"build.sh {label}")
            self.assertEqual(list(b["out_dir"].glob("*.pkg.tar.zst")), [], f"build.sh {label}")

            p = self._run_publish("foo", conf_text=content)
            self.assertNotEqual(p["res"].returncode, 0, f"publish.sh {label}")
            self.assertIn("ERROR:", p["res"].stderr, f"publish.sh {label}")
            self.assertFalse((p["rel_dir"] / p["pkg_fname"]).exists(), f"publish.sh {label}")

        # 2. Valid nocheck reasons accepted by BOTH build.sh and publish.sh.
        good_nocheck = [
            ("plain_reason", "foo\tnocheck\tupstream tests require KVM\n"),
            ("tabs_and_symbols", "foo\tnocheck\tflaky: needs GPU\t(see #42)\n"),
            ("eof_no_newline", "foo\tnocheck\tno trailing newline"),
        ]
        for label, content in good_nocheck:
            b = self._run_build("foo", "1.0-1", conf_text=content, extra_env={"MOCK_CHECK_FAIL": "1"})
            self.assertEqual(b["res"].returncode, 0, f"build.sh {label}: {b['res'].stderr}")
            self.assertIn("--nocheck", b["mk_calls"][-1], label)
            self.assertEqual(len(list(b["out_dir"].glob("*.pkg.tar.zst"))), 1, label)

            p = self._run_publish(
                "foo",
                conf_text=content,
                buildenv=("!distcc", "color", "!ccache", "!check", "!sign"),
            )
            self.assertEqual(p["res"].returncode, 0, f"publish.sh {label}: {p['res'].stderr}")
            self.assertTrue((p["rel_dir"] / p["pkg_fname"]).is_file(), label)
            self.assertEqual((p["work_dir"] / "failures.txt").read_text(encoding="utf-8"), "", label)

        # 3. Cross-package isolation: nocheck for 'other' never opts out 'foo'.
        other_only = "other\tnocheck\tonly other skips tests\n"
        b_iso = self._run_build("foo", "1.0-1", conf_text=other_only, extra_env={"MOCK_CHECK_FAIL": "1"})
        self.assertNotEqual(b_iso["res"].returncode, 0)
        self.assertIn("--check", b_iso["mk_calls"][-1])
        self.assertEqual(list(b_iso["out_dir"].glob("*.pkg.tar.zst")), [])

        p_iso = self._run_publish(
            "foo",
            conf_text=other_only,
            buildenv=("!distcc", "color", "!ccache", "!check", "!sign"),
        )
        self.assertEqual(p_iso["res"].returncode, 0, p_iso["res"].stderr)
        self.assertIn("skipped check()", p_iso["res"].stderr)
        self.assertFalse((p_iso["rel_dir"] / p_iso["pkg_fname"]).exists())
        self.assertEqual((p_iso["work_dir"] / "failures.txt").read_text(encoding="utf-8"), "foo 1.0-1 new\n")

        # 4. Attempting to bypass nocheck via makepkg BUILDENV+=(!check) is blocked by both stages.
        bypass = "foo\tmakepkg\tBUILDENV+=(!check)\n"
        b_byp = self._run_build("foo", "1.0-1", conf_text=bypass)
        self.assertNotEqual(b_byp["res"].returncode, 0)
        self.assertIn("ERROR:", b_byp["res"].stderr)
        p_byp = self._run_publish(
            "foo",
            conf_text=bypass,
            buildenv=("!distcc", "color", "!ccache", "!check", "!sign"),
        )
        self.assertEqual(p_byp["res"].returncode, 0, p_byp["res"].stderr)
        self.assertIn("skipped check()", p_byp["res"].stderr)
        self.assertFalse((p_byp["rel_dir"] / p_byp["pkg_fname"]).exists())

    def test_repo_buildopts_conf_unique_entries_wrappers_and_publish_parity(self):
        seen_pairs = set()
        nocheck_count = 0
        for lineno, raw in enumerate(_base.BUILDOPTS_CONF.read_text(encoding="utf-8").splitlines(), start=1):
            if not raw.strip() or raw.lstrip().startswith("#"):
                continue
            parts = raw.split("\t", 2)
            self.assertEqual(len(parts), 3, f"buildopts.conf:{lineno}: expected 3 tab-separated columns")
            pkgbase, tool, args = parts
            self.assertRegex(pkgbase, PKGBASE_RE, f"buildopts.conf:{lineno}")
            self.assertIn(tool, VALID_TOOLS, f"buildopts.conf:{lineno}")
            self.assertTrue(args.strip(), f"buildopts.conf:{lineno}: empty args")
            pair = (pkgbase, tool)
            self.assertNotIn(pair, seen_pairs, f"buildopts.conf:{lineno}: duplicate entry for {pair}")
            seen_pairs.add(pair)
            if tool == "nocheck":
                nocheck_count += 1
        self.assertEqual(nocheck_count, 0)

        # meson/cmake entries create executable wrappers and fail if never invoked.
        for base, tool, expected_arg in (
            ("pipewire", "meson", "-Dexamples=disabled"),
            ("qcoro", "cmake", "-DQCORO_BUILD_EXAMPLES=OFF"),
        ):
            b_unused = self._run_build(base, "1.0-1", conf_path=_base.BUILDOPTS_CONF)
            self.assertNotEqual(b_unused["res"].returncode, 0, f"{base} unused wrapper must fail")
            self.assertIn("was never applied", b_unused["res"].stderr)
            wrapper = b_unused["wrapper_dir"] / tool
            self.assertTrue(wrapper.is_file(), f"{base} missing {tool} wrapper")
            self.assertTrue(bool(wrapper.stat().st_mode & stat.S_IXUSR), f"{base} {tool} wrapper not executable")
            self.assertIn(expected_arg, wrapper.read_text(encoding="utf-8"))

            b_used = self._run_build(
                base, "1.0-1", conf_path=_base.BUILDOPTS_CONF, extra_env={"MOCK_TOUCH_BUILDOPTS_USED": "1"}
            )
            self.assertEqual(b_used["res"].returncode, 0, f"{base}: {b_used['res'].stderr}")

        # deps entry installs extra dependency.
        b_dep = self._run_build("debugedit", "1.0-1", conf_path=_base.BUILDOPTS_CONF)
        self.assertEqual(b_dep["res"].returncode, 0, b_dep["res"].stderr)
        self.assertTrue(any("help2man" in call for call in b_dep["pm_calls"]))

        # publish.sh accepts checked-in buildopts.conf for check builds and rejects !check builds.
        p_ok = self._run_publish("systemd", ver="257-1", conf_path=_base.BUILDOPTS_CONF)
        self.assertEqual(p_ok["res"].returncode, 0, p_ok["res"].stderr)
        self.assertTrue((p_ok["rel_dir"] / p_ok["pkg_fname"]).is_file())

        p_bad = self._run_publish(
            "systemd",
            ver="257-1",
            conf_path=_base.BUILDOPTS_CONF,
            buildenv=("!distcc", "color", "!ccache", "!check", "!sign"),
        )
        self.assertEqual(p_bad["res"].returncode, 0, p_bad["res"].stderr)
        self.assertIn("skipped check()", p_bad["res"].stderr)
        self.assertFalse((p_bad["rel_dir"] / p_bad["pkg_fname"]).exists())

    def test_build_rejects_point_release(self):
        b = self._run_build("foo", "1.0-1.1")
        self.assertNotEqual(b["res"].returncode, 0)
        self.assertIn("unsupported pkgrel", b["res"].stderr)
        self.assertEqual(list(b["out_dir"].glob("*.pkg.tar.zst")), [])


if __name__ == "__main__":
    unittest.main()
