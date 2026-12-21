# arch-v3-repo

> **AI-generated project.** Scripts and workflow were written by an AI assistant (Claude) and reviewed by the owner.

Personal pacman repository: official Arch Linux packages rebuilt with `-march=x86-64-v3` for packages that CachyOS does not ship as x86-64-v3 builds. Built by GitHub Actions and published as assets of the release [`repo`](../../releases/tag/repo).

## How it works

| Part | Where | What |
|---|---|---|
| `update-list.sh` | laptop | Installed core/extra pkgbases where no CachyOS repo ships any subpackage, scored by installed native (ELF) code per pkgbase (any native code; `MIN_KIB` optional threshold), minus `exclude.txt` → `packages.txt`, commit + push on `main`; warns when an installed package now in CachyOS needs `pacman -Syuu` once |
| `plan` job (`plan.sh`) | hourly (:53) | Queries Arch `core`/`extra` and all 4 CachyOS dbs (`cachyos-v3`, `cachyos-core-v3`, `cachyos-extra-v3`, `cachyos`; fails closed on lookup error). Excludes any pkgbase with a pkgname in CachyOS, tracks `outdated_since` in `state.txt` (never reset on later bumps), keeps outdated builds published while lag ≤ 7 days, skips pkgbases in failure timeout until their timeout expires, and schedules pruning once > 7 days, dropped, gone from Arch, or shipped by CachyOS |
| `prune` job (`publish.sh`) | before builds | Removes > 7 d stale, dropped, removed-from-Arch, or CachyOS-shipped pkgbases from the db, persists signed `state.txt` (`state.txt.sig`) with `outdated_since` and daily `# generated` heartbeat, and deletes orphan assets after a 24 h grace window |
| `build` job (`build.sh`) | per pkgbase | Official PKGBUILD at the Arch release tag in a fresh `ghcr.io/archlinux/archlinux:base-devel` container (deps only from Arch; per-pkgbase build fixes, example/doc switches, `-O2` exclusions, and explicit `nocheck <reason>` opt-outs in `buildopts.conf`). C/C++ uses `-march=x86-64-v3 -O3 -mtune=znver3 -fomit-frame-pointer -momit-leaf-frame-pointer` (with `-O2` overrides in `buildopts.conf`), Rust uses `-C target-cpu=x86-64-v3`, Go uses `GOAMD64=v3`. pkgrel `N`→`N.0`, `N.M`→`N.(M+1)` (valid single-dot `makepkg` decimal; `N.0` sorts strictly below Arch's `N.1` rebuilds). Official `check()` test suites always run (`--check`; failing tests fail the build unless opted out via `nocheck <reason>` in `buildopts.conf`); `--skippgpcheck` (sources still verified by PKGBUILD checksums). No secrets in this job |
| `publish` job (`publish.sh`) | after builds | Verifies artifact origin (`pkg-<base>`), `.PKGINFO` `pkgbase`/expected subpackages/versions, `.BUILDINFO` `check` state against `buildopts.conf`, and prior db/state signatures; signs packages and `state.txt`; uploads packages first, then files/db, then signed `state.txt`; retains replaced/removed package assets for 24 h before deleting; records failed builds in `state.txt` without removing a still-valid (≤ 7 d) build until 3 consecutive UTC failure days trigger a failure timeout (removed from db/files for 1 week, then 3 weeks on every subsequent round; never uploads a package in timeout) |
| `keepalive` job | every run | Empty commit after 40 days without activity (GitHub disables cron workflows after 60 days) |

Split packages (e.g. `systemd`, `systemd-libs`) are always built, published and removed together (per pkgbase).
Published `ok` entries in `state.txt` (`<pkgbase> <arch-version> ok [outdated_since] checked`) carry a `checked` marker once built and verified under the `check()` gate. Older unmarked `ok` entries (pre-`check()` builds) are scheduled by `plan.sh` for a one-time rebuild while the old build stays served until replaced (if the rebuild's `check()` fails, the old build is kept under the existing failure/timeout policy). Packages with an explicit, documented `nocheck <reason>` opt-out in `buildopts.conf` also receive the `checked` marker once `publish.sh` verifies `.BUILDINFO` against `buildopts.conf`, so they are not rebuilt endlessly.

## Use (pacman.conf, place after the CachyOS repos, before `[core]`)

Recommended instead of the plain `Server` below: [`local/`](local/README.md), an on-demand local filter that enforces CachyOS precedence (pkgbase-atomic) and the 7-day lag limit client-side via signed `state.txt` (failing safe to official Arch if CI stalls or data is missing/corrupt) and keeps `packages.txt` in sync with your installed packages. Direct GitHub mode relies on CI pruning and cannot fail safe if CI stalls.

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
- Failure timeout: a pkgbase that fails on 3 consecutive UTC days (same-day retries are not double-counted) is removed from the mirror (`arch-v3.db` and `arch-v3.files`, so pacman falls back to official Arch) for 1 week. After the week it retries; failing 3 consecutive days again puts it in timeout for 3 weeks, and every further round for 3 weeks. A successful build resets the timeout counter.

## Known limits

- The metric is a heuristic: native code size says which packages a rebuild *can* affect, not how much faster they get (realistically ≈ 0–1 % overall).
- Builds running longer than 5 h fail and are skipped for that version.
- During a publish, `pacman -Sy` can briefly see a db/signature mismatch; retry.
