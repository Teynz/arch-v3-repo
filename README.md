# arch-v3-repo

> **AI-generated project.** Scripts and workflow were written by an AI assistant (Claude) and reviewed by the owner.

Personal pacman repository: official Arch Linux packages rebuilt with `-march=x86-64-v3` for packages that CachyOS does not ship as x86-64-v3 builds. Built by GitHub Actions and published as assets of the release [`repo`](../../releases/tag/repo).

## How it works

| Part | Where | What |
|---|---|---|
| `update-list.sh` | laptop | Installed core/extra packages that are not in any CachyOS repo, scored by installed native (ELF) code per pkgbase (any native code; `MIN_KIB` optional threshold), minus `exclude.txt` → `packages.txt`, commit + push |
| `plan` job | hourly (:53) | Compares Arch's current version (core/extra db, never testing) per pkgbase with `state.txt` (Arch version each build came from; equality check) |
| `prune` job | when outdated | **Removes outdated packages immediately** (within ~1 h; later if a build run is still active, runs are serialized) so pacman falls back to Arch, never stays on a stale build |
| `build` job | per pkgbase | Official PKGBUILD at the Arch release tag in a fresh `ghcr.io/archlinux/archlinux:base-devel` container (deps only from Arch; per-pkgbase build fixes and test/doc switches in `buildopts.conf`). Only `-march=x86-64-v3` (C/C++), `-C target-cpu=x86-64-v3` (Rust), `GOAMD64=v3` are changed; Arch's `-O2` etc. stay. pkgrel `N`→`N.1`, `N.M`→`N.(M+1)` (as ALHP). `--nocheck --skippgpcheck` (sources still verified by the PKGBUILD checksums). No secrets in this job |
| `publish` job | after builds | Signs packages, uploads packages first and db last, deletes orphan assets, records failed builds in `state.txt` (retried on the next Arch version, once per UTC day, and on push/manual runs) |
| `keepalive` job | every run | Empty commit after 40 days without activity (GitHub disables cron workflows after 60 days) |

Split packages (e.g. `systemd`, `systemd-libs`) are always built, published and removed together (per pkgbase).

## Use (pacman.conf, place after the CachyOS repos, before `[core]`)

Recommended instead of the plain `Server` below: [`local/`](local/README.md), an on-demand local filter that only offers v3 builds of the current Arch version (stale or failed builds fall back to Arch automatically) and keeps `packages.txt` in sync with your installed packages.

```
[arch-v3]
Server = https://github.com/Teynz/arch-v3-repo/releases/download/repo
```

Signing key (`arch-v3-repo.asc`), fingerprint `961B79D8618A4C989D5296C9991A2D2746959E13`:

```
sudo pacman-key --add arch-v3-repo.asc
sudo pacman-key --lsign-key 961B79D8618A4C989D5296C9991A2D2746959E13
```

Keep `SigLevel = Required` (pacman default): db and packages are signed.

## Emergency off

Comment out `[arch-v3]` in `/etc/pacman.conf`, then `sudo pacman -Syuu` (goes back to the Arch/CachyOS builds).

## Security notes

- Whoever controls this GitHub account or the signing key gets root on the client: 2FA on, only first-party actions pinned to SHAs, minimal per-job permissions, key only in `prune`/`publish`.
- Failed builds: a run turns red (GitHub mails the account) only for a **new** failure, i.e. a pkgbase that built before or is new; known failures are retried once per UTC day and listed in the run summary as warnings. Plan/prune/publish errors always turn the run red. Keep the notification on.

## Known limits

- The metric is a heuristic: native code size says which packages a rebuild *can* affect, not how much faster they get (realistically ≈ 0–1 % overall).
- Builds running longer than 5 h fail and are skipped for that version.
- During a publish, `pacman -Sy` can briefly see a db/signature mismatch; retry.
