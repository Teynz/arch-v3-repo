"""Offline scenario tests for local/arch-v3-local.py (on-demand filter & 302 redirect).

Covers:
- CachyOS-first precedence (all 4 required repos + extra cachyos*.db + split pkgbase)
- Stale > 7 days lag -> official Arch fallback (including stale state.txt & future skew)
- Package absent from db / orphan / allow-list TTL expiry / invalid paths -> 404
- Upstream mirror unreachable (GitHub / Arch CDN / state.txt / non-HTTPS redirect) -> official fallback
"""
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

try:
    from tests import test_arch_v3 as _base
except ImportError:
    import test_arch_v3 as _base  # type: ignore[no-redef]


class TestRedirectScenarios(unittest.TestCase):
    def setUp(self):
        self.mod = _base.load_local_module()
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

        def fake_fetch(url, cache=None):
            if url not in self.remote:
                raise urllib.error.URLError(f"mock unreachable: {url}")
            val = self.remote[url]
            if isinstance(val, Exception):
                raise val
            if cache:
                (self.cache_dir / cache).write_bytes(val)
            return val

        def fake_verify(data, sig):
            return sig == _base.mock_sig(data)

        for p in (
            mock.patch.object(self.mod, "fetch", side_effect=fake_fetch),
            mock.patch.object(self.mod, "verify", side_effect=fake_verify),
            mock.patch.object(self.mod, "log", lambda _msg: None),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _set_signed(self, name: str, data: bytes, valid_sig: bool = True):
        url = self.mod.GH + name
        self.remote[url] = data
        self.remote[url + ".sig"] = _base.mock_sig(data) if valid_sig else b"BADSIG"

    def _set_arch(self, core_entries, extra_entries):
        self.remote[self.mod.ARCH.format("core")] = _base.make_db_tar(core_entries)
        self.remote[self.mod.ARCH.format("extra")] = _base.make_db_tar(extra_entries)

    def _set_cachy(self, overrides=None, extra_dbs=None):
        defaults = {
            "cachyos-v3": [{"name": "cachy-v3-only", "ver": "1.0-1"}],
            "cachyos-core-v3": [{"name": "cachy-core-only", "ver": "1.0-1"}],
            "cachyos-extra-v3": [{"name": "cachy-extra-only", "ver": "1.0-1"}],
            "cachyos": [{"name": "cachy-base-only", "ver": "1.0-1"}],
        }
        if overrides:
            defaults.update(overrides)
        for repo, entries in defaults.items():
            (self.sync_dir / f"{repo}.db").write_bytes(_base.make_db_tar(entries))
        if extra_dbs:
            for repo, entries in extra_dbs.items():
                (self.sync_dir / f"{repo}.db").write_bytes(_base.make_db_tar(entries))

    def test_cachyos_first_across_standard_extra_and_split_dbs(self):
        t0 = 1_700_000_000
        self._set_cachy(
            overrides={
                "cachyos-v3": [{"name": "in-v3", "ver": "1.0-1"}],
                "cachyos-core-v3": [{"name": "in-core-v3", "ver": "1.0-1"}],
                "cachyos-extra-v3": [{"name": "spl-sub", "ver": "1.0-1"}],
                "cachyos": [{"name": "in-base", "ver": "1.0-1"}],
            },
            extra_dbs={
                "cachyos-znver4": [{"name": "in-extra-glob", "ver": "1.0-1"}],
            },
        )
        self._set_arch(
            core_entries=[
                {"name": "in-core-v3", "ver": "1.0-1"},
                {"name": "arch-v3-only", "ver": "2.0-1"},
            ],
            extra_entries=[
                {"name": "in-v3", "ver": "1.0-1"},
                {"name": "in-base", "ver": "1.0-1"},
                {"name": "in-extra-glob", "ver": "1.0-1"},
                {"name": "spl-main", "base": "spl", "ver": "1.0-1"},
                {"name": "spl-sub", "base": "spl", "ver": "1.0-1"},
            ],
        )
        v3 = [
            {"name": "in-v3", "ver": "1.0-1.0"},
            {"name": "in-core-v3", "ver": "1.0-1.0"},
            {"name": "in-base", "ver": "1.0-1.0"},
            {"name": "in-extra-glob", "ver": "1.0-1.0"},
            {"name": "spl-main", "base": "spl", "ver": "1.0-1.0"},
            {"name": "spl-sub", "base": "spl", "ver": "1.0-1.0"},
            {"name": "arch-v3-only", "ver": "2.0-1.0"},
        ]
        self._set_signed("arch-v3.db", _base.make_db_tar(v3))
        self._set_signed("arch-v3.files", _base.make_db_tar(v3, include_files=True))

        with mock.patch.object(self.mod.time, "time", return_value=t0):
            st, _, body = _base.send_http_request(self.mod, "GET", "/arch-v3.db")
            self.assertEqual(st, 200)
            self.assertEqual(_base.db_pkg_names(body), ["arch-v3-only"])

            st, _, fbody = _base.send_http_request(self.mod, "GET", "/arch-v3.files")
            self.assertEqual(st, 200)
            self.assertEqual(_base.db_pkg_names(fbody), ["arch-v3-only"])

            # Non-CachyOS package redirects 302 to GitHub.
            fn_ok = "arch-v3-only-2.0-1.0-x86_64.pkg.tar.zst"
            st, hdrs, _ = _base.send_http_request(self.mod, "GET", f"/{fn_ok}")
            self.assertEqual(st, 302)
            self.assertEqual(hdrs["location"], self.mod.GH + fn_ok)

            # Every CachyOS-covered package (including extra glob and split sibling) returns 404.
            for blocked in (
                "in-v3-1.0-1.0-x86_64.pkg.tar.zst",
                "in-core-v3-1.0-1.0-x86_64.pkg.tar.zst",
                "in-base-1.0-1.0-x86_64.pkg.tar.zst",
                "in-extra-glob-1.0-1.0-x86_64.pkg.tar.zst",
                "spl-main-1.0-1.0-x86_64.pkg.tar.zst",
                "spl-sub-1.0-1.0-x86_64.pkg.tar.zst",
            ):
                st, _, _ = _base.send_http_request(self.mod, "GET", f"/{blocked}")
                self.assertEqual(st, 404, blocked)

    def test_stale_over_7_days_falls_back_to_arch(self):
        t0 = 1_700_000_000
        self._set_cachy()
        self._set_arch(
            core_entries=[{"name": "fresh", "ver": "1.0-1"}],
            extra_entries=[
                {"name": "lagged", "ver": "2.0-1"},
                {"name": "future-skew", "ver": "2.0-1"},
            ],
        )
        v3 = [
            {"name": "fresh", "ver": "1.0-1.0"},
            {"name": "lagged", "ver": "1.0-1.0"},
            {"name": "future-skew", "ver": "1.0-1.0"},
        ]
        self._set_signed("arch-v3.db", _base.make_db_tar(v3))

        # Day 6: lagged <= 7d is served and redirects; future-skew (> MAX_FUTURE_SKEW) falls back to Arch.
        t6 = t0 + 6 * 86400
        self._set_signed(
            "state.txt",
            (
                f"# generated {t6}\n"
                f"fresh 1.0-1 ok\n"
                f"lagged 1.0-1 ok {t0}\n"
                f"future-skew 1.0-1 ok {t6 + self.mod.MAX_FUTURE_SKEW + 1}\n"
            ).encode("utf-8"),
        )
        with mock.patch.object(self.mod.time, "time", return_value=t6):
            st, _, body = _base.send_http_request(self.mod, "GET", "/arch-v3.db")
            self.assertEqual(st, 200)
            self.assertEqual(_base.db_pkg_names(body), ["fresh", "lagged"])

            st, hdrs, _ = _base.send_http_request(self.mod, "GET", "/lagged-1.0-1.0-x86_64.pkg.tar.zst")
            self.assertEqual(st, 302)
            self.assertEqual(hdrs["location"], self.mod.GH + "lagged-1.0-1.0-x86_64.pkg.tar.zst")

            st, _, _ = _base.send_http_request(self.mod, "GET", "/future-skew-1.0-1.0-x86_64.pkg.tar.zst")
            self.assertEqual(st, 404)

        # Day 7 + 1s (lag 604801s > 604800s): lagged omitted from db (Arch fallback);
        # also served.json entry from Day 6 has expired (> 24h), so direct download is 404.
        t_over = t0 + _base.SEVEN_DAYS + 1
        self._set_signed(
            "state.txt",
            f"# generated {t_over}\nfresh 1.0-1 ok\nlagged 1.0-1 ok {t0}\n".encode("utf-8"),
        )
        with mock.patch.object(self.mod.time, "time", return_value=t_over):
            st, _, body = _base.send_http_request(self.mod, "GET", "/arch-v3.db")
            self.assertEqual(st, 200)
            self.assertEqual(_base.db_pkg_names(body), ["fresh"])

            st, _, _ = _base.send_http_request(self.mod, "GET", "/lagged-1.0-1.0-x86_64.pkg.tar.zst")
            self.assertEqual(st, 404)

            st, hdrs, _ = _base.send_http_request(self.mod, "GET", "/fresh-1.0-1.0-x86_64.pkg.tar.zst")
            self.assertEqual(st, 302)
            self.assertEqual(hdrs["location"], self.mod.GH + "fresh-1.0-1.0-x86_64.pkg.tar.zst")

        # Stale state.txt itself (generated > 7d ago): strict exact-match mode drops lagged, keeps fresh.
        t_stale_state = t0 + _base.SEVEN_DAYS + 10
        self._set_signed(
            "state.txt",
            f"# generated {t0}\nlagged 1.0-1 ok {t_stale_state - 60}\n".encode("utf-8"),
        )
        with mock.patch.object(self.mod.time, "time", return_value=t_stale_state):
            st, _, body = _base.send_http_request(self.mod, "GET", "/arch-v3.db")
            self.assertEqual(st, 200)
            self.assertEqual(_base.db_pkg_names(body), ["fresh"])

    def test_package_absent_from_db_orphan_and_allowlist_ttl_expiry(self):
        t0 = 1_700_000_000
        self._set_cachy()
        self._set_arch(
            core_entries=[{"name": "present", "ver": "1.0-1"}],
            extra_entries=[{"name": "arch-only", "ver": "1.0-1"}],
        )
        # 'orphan' exists in upstream arch-v3.db but is absent from official Arch core/extra.
        v3 = [
            {"name": "present", "ver": "1.0-1.0"},
            {"name": "orphan", "ver": "1.0-1.0"},
        ]
        self._set_signed("arch-v3.db", _base.make_db_tar(v3))

        with mock.patch.object(self.mod.time, "time", return_value=t0):
            st, _, body = _base.send_http_request(self.mod, "GET", "/arch-v3.db")
            self.assertEqual(st, 200)
            self.assertEqual(_base.db_pkg_names(body), ["present"])

            # Present package (with or without .sig or query string) -> 302.
            fn = "present-1.0-1.0-x86_64.pkg.tar.zst"
            for req_path, exp_name in (
                (f"/{fn}", fn),
                (f"/{fn}.sig", f"{fn}.sig"),
                (f"/{fn}?ignored=1", fn),
            ):
                st, hdrs, _ = _base.send_http_request(self.mod, "GET", req_path)
                self.assertEqual(st, 302, req_path)
                self.assertEqual(hdrs["location"], self.mod.GH + exp_name)

            # Absent, orphan, and malformed/traversal paths -> 404.
            for bad_path in (
                "/absent-1.0-1.0-x86_64.pkg.tar.zst",
                "/absent-1.0-1.0-x86_64.pkg.tar.zst.sig",
                "/arch-only-1.0-1.0-x86_64.pkg.tar.zst",
                "/orphan-1.0-1.0-x86_64.pkg.tar.zst",
                "/arch-v3.db.sig",
                "/../etc/passwd",
                "/sub/present-1.0-1.0-x86_64.pkg.tar.zst",
                "/present-1.0-1.0-x86_64.pkg.tar.bz2",
            ):
                st, _, _ = _base.send_http_request(self.mod, "GET", bad_path)
                self.assertEqual(st, 404, bad_path)

        # At exact SERVED_TTL (24h): still allowed; 1s later: expired -> 404.
        with mock.patch.object(self.mod.time, "time", return_value=t0 + self.mod.SERVED_TTL):
            st, _, _ = _base.send_http_request(self.mod, "GET", f"/{fn}")
            self.assertEqual(st, 302)
        with mock.patch.object(self.mod.time, "time", return_value=t0 + self.mod.SERVED_TTL + 1):
            for expired in (f"/{fn}", f"/{fn}.sig"):
                st, _, _ = _base.send_http_request(self.mod, "GET", expired)
                self.assertEqual(st, 404, expired)

    def test_mirror_unreachable_official_arch_fallback(self):
        t0 = 1_700_000_000
        self._set_cachy()
        self._set_arch(
            core_entries=[{"name": "exact", "ver": "1.0-1"}],
            extra_entries=[{"name": "lagged", "ver": "2.0-1"}],
        )
        v3 = [
            {"name": "exact", "ver": "1.0-1.0"},
            {"name": "lagged", "ver": "1.0-1.0"},
        ]
        self._set_signed("arch-v3.db", _base.make_db_tar(v3))
        self._set_signed("arch-v3.files", _base.make_db_tar(v3, include_files=True))
        self._set_signed("state.txt", f"# generated {t0}\nlagged 1.0-1 ok {t0 - 100}\n".encode("utf-8"))

        with mock.patch.object(self.mod.time, "time", return_value=t0):
            # Healthy baseline serves both exact and lagged, populating served.json.
            st, _, body = _base.send_http_request(self.mod, "GET", "/arch-v3.db")
            self.assertEqual(st, 200)
            self.assertEqual(_base.db_pkg_names(body), ["exact", "lagged"])

            # 1. GitHub release db unreachable -> HTTP 200 empty db (official Arch fallback);
            #    previously served allow-list stays intact for in-flight downloads.
            saved_db = self.remote[self.mod.GH + "arch-v3.db"]
            self.remote[self.mod.GH + "arch-v3.db"] = urllib.error.URLError("connection refused")
            st, _, body = _base.send_http_request(self.mod, "GET", "/arch-v3.db")
            self.assertEqual(st, 200)
            self.assertEqual(_base.db_pkg_names(body), [])
            st, hdrs, _ = _base.send_http_request(self.mod, "GET", "/exact-1.0-1.0-x86_64.pkg.tar.zst")
            self.assertEqual(st, 302)
            self.assertEqual(hdrs["location"], self.mod.GH + "exact-1.0-1.0-x86_64.pkg.tar.zst")
            self.remote[self.mod.GH + "arch-v3.db"] = saved_db

            # 2. GitHub release .sig returns HTTP 503 -> empty db.
            saved_sig = self.remote[self.mod.GH + "arch-v3.db.sig"]
            self.remote[self.mod.GH + "arch-v3.db.sig"] = urllib.error.HTTPError(
                self.mod.GH + "arch-v3.db.sig", 503, "Service Unavailable", {}, None
            )
            st, _, body = _base.send_http_request(self.mod, "GET", "/arch-v3.db")
            self.assertEqual(st, 200)
            self.assertEqual(_base.db_pkg_names(body), [])
            self.remote[self.mod.GH + "arch-v3.db.sig"] = saved_sig

            # 3. GitHub release .files times out -> empty files db.
            saved_files = self.remote[self.mod.GH + "arch-v3.files"]
            self.remote[self.mod.GH + "arch-v3.files"] = TimeoutError("read timed out")
            st, _, body = _base.send_http_request(self.mod, "GET", "/arch-v3.files")
            self.assertEqual(st, 200)
            self.assertEqual(_base.db_pkg_names(body), [])
            self.remote[self.mod.GH + "arch-v3.files"] = saved_files

            # 4. Arch CDN core.db or extra.db unreachable -> fail safe to empty db.
            for repo, err in (
                ("core", urllib.error.URLError("DNS lookup failed")),
                ("extra", urllib.error.HTTPError(self.mod.ARCH.format("extra"), 502, "Bad Gateway", {}, None)),
            ):
                key = self.mod.ARCH.format(repo)
                saved = self.remote[key]
                self.remote[key] = err
                st, _, body = _base.send_http_request(self.mod, "GET", "/arch-v3.db")
                self.assertEqual(st, 200, repo)
                self.assertEqual(_base.db_pkg_names(body), [], repo)
                self.remote[key] = saved

            # 5. state.txt unreachable -> degrades to strict mode (exact served, lagged -> Arch).
            self.remote[self.mod.GH + "state.txt"] = urllib.error.HTTPError(
                self.mod.GH + "state.txt", 503, "Service Unavailable", {}, None
            )
            st, _, body = _base.send_http_request(self.mod, "GET", "/arch-v3.db")
            self.assertEqual(st, 200)
            self.assertEqual(_base.db_pkg_names(body), ["exact"])

        # 6. Non-HTTPS redirect rejected by HttpsOnlyRedirects; HTTPS redirect permitted.
        redir = self.mod.HttpsOnlyRedirects()
        req = urllib.request.Request("https://example.invalid/arch-v3.db")
        with self.assertRaises(urllib.error.URLError):
            redir.redirect_request(req, None, 302, "Found", {}, "http://insecure.invalid/arch-v3.db")
        ok_req = redir.redirect_request(
            req, None, 302, "Found", {}, "https://objects.githubusercontent.com/arch-v3.db"
        )
        self.assertEqual(ok_req.full_url, "https://objects.githubusercontent.com/arch-v3.db")


if __name__ == "__main__":
    unittest.main()
