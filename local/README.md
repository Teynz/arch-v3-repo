# arch-v3-local: on-demand repo filter on the laptop (optional)

Makes `[arch-v3]` safe to put before `[core]`/`[extra]`: CachyOS always wins (pkgbase-atomic),
and `[arch-v3]` is only offered for exact v3 rebuilds of the current Arch version or builds that
lag **≤ 7 days** behind official Arch per the signed, fresh `state.txt`. Builds lagging > 7 days,
shipped by any CachyOS repo, or failing verification are omitted so pacman takes CachyOS or
official `[core]`/`[extra]`. Nothing runs permanently: systemd listens on `127.0.0.1:8871`, and
each pacman connection starts one sandboxed, short-lived process that answers one request and exits.

Repo order: CachyOS v3 repos → `[arch-v3]` → Arch `[core]`/`[extra]`.

## What a request does

| pacman requests | arch-v3-local |
|---|---|
| `arch-v3.db` / `arch-v3.files` | downloads `arch-v3.db` + `.sig` from the GitHub release, verifies it with `gpgv` against the pinned key (`arch-v3-repo.asc`, fingerprint pinned in code), downloads the current Arch `core`/`extra` dbs (https, Arch CDN), and checks all 4 local CachyOS dbs (`cachyos-v3`, `cachyos-core-v3`, `cachyos-extra-v3`, `cachyos`). Drops any pkgbase with a subpackage in CachyOS. Keeps a pkgbase only if every subpackage matches Arch's `%BASE%` and is an exact v3 rebuild (`N` → `N.0`, plus legacy `N.1` transition; `N.M` → `N.(M+1)`) of official Arch, or lags Arch (`ver < arch`) with `now - outdated_since ≤ 7 d` in a `gpgv`-verified, `≤ 7 d` fresh `state.txt`. If `state.txt` is missing/stale/invalid, falls back to strict exact match only. **Any db/signature/fetch error → an empty db** (fail safe to official Arch). |
| `<package>.pkg.tar.zst[.sig]` | 302 redirect to the GitHub release asset, only for files in the 24 h TTL-aged allow-list of recently served dbs (`HEAD` and db errors never wipe active downloads). pacman verifies each package signature against its keyring. |
| anything else | 404 |

Build demand: the user unit `arch-v3-request-builds.path` fires when pacman stores the new
`arch-v3.db` (each `pacman -Sy`). It then runs `update-list.sh` in your clone: installed core/extra
packages that CachyOS does not ship → `packages.txt` → commit + push → GitHub builds new ones.
Uninstalled packages leave `packages.txt` and are pruned from the repo. Until a build is
published, pacman uses Arch's package; the next `pacman -Syu` after a successful build switches to it.

## Security

- No secrets in this directory. The filter has no credentials; pushing uses your own git login in a
  user unit.
- The filter listens on loopback only, refuses non-loopback peers, and has no standalone server mode.
- It runs as a dedicated unprivileged system user (`arch-v3-local`, created via `sysusers.d`) with
  a read-only system, no home directories, a seccomp filter, no capabilities, and memory/task
  limits. It only writes to its own `0700` cache directory (`/var/cache/arch-v3-local`).
- Upstreams are constant https URLs (system CAs, hostname check, no proxy env, https-only
  redirects, size limits). Tarballs are parsed in memory (no extraction to disk); members are
  validated against a strict name pattern.
- Trust: the arch-v3 db must carry a valid signature by the pinned key. Packages must be signed
  by a key that pacman's keyring trusts. The Arch dbs are unsigned upstream, so they are only used
  for version comparison: a tampered Arch db can at most hide v3 packages (fallback to Arch), never
  inject one.

## Install (manual, as root; review first)

```sh
install -Dm644 local/arch-v3-local.py arch-v3-repo.asc -t /usr/local/lib/arch-v3-local/
install -Dm644 local/arch-v3-local.sysusers /etc/sysusers.d/arch-v3-local.conf
systemd-sysusers /etc/sysusers.d/arch-v3-local.conf
install -Dm644 local/arch-v3-local.socket local/arch-v3-local@.service -t /etc/systemd/system/
pacman-key --add arch-v3-repo.asc && pacman-key --lsign-key 961B79D8618A4C989D5296C9991A2D2746959E13
systemctl daemon-reload && systemctl enable --now arch-v3-local.socket
```

`/etc/pacman.conf`: put this after the last `[cachyos*]` section and before `[core]`:

```ini
[arch-v3]
SigLevel = PackageRequired DatabaseNever
Server = http://127.0.0.1:8871
```

User units (build demand). Set `REPO=` in the service if your clone is not at `~/arch-v3-repo`:

```sh
install -Dm644 local/arch-v3-request-builds.{path,service} -t ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now arch-v3-request-builds.path
```

Check: `curl -s http://127.0.0.1:8871/arch-v3.db | bsdtar -tf - | grep -c /desc`,
`journalctl -u 'arch-v3-local@*' -n 20`.
Emergency off: comment out `[arch-v3]`, then `pacman -Syuu`.
