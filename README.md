# arch-v3-repo

> **AI-generated project.** Scripts and workflow were written by an AI assistant (Claude) and reviewed by the owner.

Personal pacman repository: official Arch Linux packages rebuilt with `-march=x86-64-v3` for packages that CachyOS does not ship as x86-64-v3 builds. Built by GitHub Actions and published as assets of the release [`repo`](../../releases/tag/repo).

## How it works

| Part | Where | What |
|---|---|---|
| `update-list.sh` | laptop | Installed core/extra pkgbases where no CachyOS repo ships any subpackage, scored by installed native (ELF) code per pkgbase (any native code; `MIN_KIB` optional threshold), minus `exclude.txt` → `packages.txt`, commit + push on `main`; warns when an installed package now in CachyOS needs `pacman -Syuu` once |
| `test` job | push/manual | Runs `tests/`; nothing is planned, pruned or published in that run unless it passes. The hourly run skips it, so revert or fix a commit with failing tests at once |
| `plan` job (`plan.sh`) | hourly (:53) | Compares Arch `core`/`extra`, all 4 CachyOS dbs (fails closed on lookup errors) and `state.txt`. Zero lag: withdraws every build that is not the exact rebuild of the current Arch version, has an old marker, was dropped from `packages.txt`, left Arch, is shipped by CachyOS, or is in failure timeout. Schedules the missing builds. Arch point releases (pkgrel `N.M`) are not rebuilt; official Arch is used |
| `prune` job (`publish.sh`) | before builds | Removes withdrawn packages from the db, signs and uploads `state.txt` (at least daily, `# generated` heartbeat), deletes orphan assets after a 24 h grace window |
| `build` job (`build.sh`) | per pkgbase | Official PKGBUILD at the Arch release tag in a fresh `ghcr.io/archlinux/archlinux:base-devel` container (deps only from Arch; per-pkgbase build fixes and `nocheck <reason>` opt-outs in `buildopts.conf`). C/C++: Arch's flags (`-O2`) with `-march=x86-64-v3 -ffp-contract=off -mtune=znver3 -fomit-frame-pointer -momit-leaf-frame-pointer`; Rust: `-C target-cpu=x86-64-v3`; Go: `GOAMD64=v3`. pkgrel `N`→`N.0` (sorts below Arch's `N.1` point releases). `check()` always runs unless opted out; a failing test fails the build. `--skippgpcheck` (sources are still verified by PKGBUILD checksums). No secrets in this job |
| `publish` job (`publish.sh`) | after builds | Verifies artifact origin, `.PKGINFO` pkgbase/subpackages/versions and `.BUILDINFO` `check` state; signs and uploads packages, then files/db, then `state.txt`. Good builds are published even if others fail; a failed build is recorded and never served. Replaced assets are deleted after 24 h |
| `keepalive` job | every run | Empty commit after 40 days without activity (GitHub disables cron workflows after 60 days) |

Split packages (e.g. `lilv`, `lilv-docs`) are always built, published and removed together (per pkgbase).
`<pkgbase> <arch-version> ok checked2` in `state.txt` marks a published build made with the current flags that went through the `check()` gate. Every other `ok` form is a legacy build: it is withdrawn and rebuilt.

**Tested means:** the package's own `check()` passed. Packages whose PKGBUILD has no `check()` are only build-tested: they compiled, nothing more.

## Use

Use the local filter in [`local/`](local/README.md) (setup there). It offers a package only if it is the exact, tested rebuild of the version in your Arch db and CachyOS does not ship it; if CI stalls or data is missing or invalid, pacman gets official Arch.

Do not mount the release URL directly as `Server`: without the filter nothing checks on your machine whether the packages are still current.

Signing key (`arch-v3-repo.asc`), fingerprint `961B79D8618A4C989D5296C9991A2D2746959E13`:

```
sudo pacman-key --add arch-v3-repo.asc
sudo pacman-key --lsign-key 961B79D8618A4C989D5296C9991A2D2746959E13
```

Use the `[arch-v3]` section from `local/README.md` unchanged: the filter verifies the db signature itself, pacman verifies every package.

After a change of the build flags, reinstall installed packages once with `sudo pacman -S <package>`: the rebuild has the same version, so `-Syu` does not replace them.

## Emergency off

Comment out `[arch-v3]` in `/etc/pacman.conf`, then `sudo pacman -Syuu` (goes back to the Arch/CachyOS builds).

## Security notes

- Whoever controls this GitHub account or the signing key gets root on the client: 2FA on, only first-party actions pinned to SHAs, minimal per-job permissions, key only in `prune`/`publish`.
- Failed builds: a run turns red (GitHub mails the account) only for a **new** failure, i.e. a pkgbase that built before or is new; known failures are retried once per UTC day and listed in the run summary as warnings. Plan/prune/publish errors always turn the run red. Keep the notification on.
- Failure timeout: a pkgbase that fails on 3 consecutive UTC days (same-day retries are not double-counted) is removed from the mirror (`arch-v3.db` and `arch-v3.files`, so pacman falls back to official Arch) for 1 week. After the week it retries; failing 3 consecutive days again puts it in timeout for 3 weeks, and every further round for 3 weeks. A successful build resets the timeout counter.

## Known limits

- The metric is a heuristic: native code size says which packages a rebuild *can* affect, not how much faster they get (realistically ≈ 0–1 % overall).
- Builds running longer than 5 h fail; like any failure they are retried once per day and then enter the failure timeout.
- If a publish run is cancelled between uploading a file and its signature, later runs abort and the client gets an empty db (official packages); delete the unsigned asset or re-sign it by hand.
- During a publish, `pacman -Sy` can briefly see a db/signature mismatch; retry.
