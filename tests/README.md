# Test Suite

Offline `unittest` suite requiring no network, systemd, `/etc` writes, or external Python packages.

## How to run

```sh
PYTHONPATH=. python3 -m unittest discover -s tests -t .
```

Or with isolated Python mode:

```sh
python3 -I -m unittest
```

Run a single module:

```sh
PYTHONPATH=. python3 -m unittest tests.test_pipeline_e2e
```

## What each file guards

| File | Guards |
|---|---|
| `test_arch_v3.py` | Core unit and security suite (50 tests): `vercmp`/`v3_version`, `arch-v3-local.py` filtering/cache/zstd/concurrency/systemd units, `plan.sh` CachyOS/7d rules, `publish.sh` anti-spoofing/repo-wipe guard/grace retention, `build.sh` `check()`/`buildopts.conf`, and `update-list.sh` failure handling. |
| `test_pipeline_e2e.py` | Full multi-cycle `plan.sh` -> `publish.sh` (`PRUNE=1`) -> `build.sh` (stubbed `makepkg`/`git`/`pacman`) -> `publish.sh` (stubbed `gh`/`gpg`/`repo-add`/`repo-remove`) fixtures covering bootstrap, `ok`/`failed`/`stale` (>7d)/`new`/removed/CachyOS-adopted packages, `RETRY=1`, grace expiry, split/epoch/point-pkgrel packages, and `state.txt` transitions. |
| `test_workflow_lint.py` | `.github/workflows/*.yml` security lint (uses PyYAML if present, otherwise a stdlib-only YAML parser): full 40-hex pinned first-party action SHAs, minimal top-level `{}` and per-job `permissions`, no secrets in `build`, and no `${{ }}` interpolation inside `run:`. |
| `test_shell_static.py` | Shellcheck-free static checks across every `*.sh` script: `bash -n` syntax validity, bash shebang, LF line endings, and `set -euo pipefail` as the first executable statement. |
| `test_redirect.py` | `local/arch-v3-local.py` HTTP filter & 302 redirect scenarios: CachyOS-first precedence (including extra `cachyos*.db` and split pkgbases), stale >7d and stale `state.txt` fallback to Arch, absent/orphan/TTL-expired/invalid paths returning 404, and unreachable mirrors (GitHub/Arch CDN/`state.txt`/non-HTTPS redirect) failing safe to official Arch. |
| `test_buildopts.py` | Shared `buildopts.conf` grammar and `nocheck <reason>` parity between `build.sh` and `publish.sh`: valid/invalid lines, empty/whitespace/CR reasons, per-pkgbase isolation, `BUILDENV+=(!check)` bypass blocking, wrapper enforcement, and checked-in `buildopts.conf` invariants. |
