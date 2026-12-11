# arch-v3-repo

> **AI-generated project.** Scripts and workflow were written by an AI assistant (Claude) and reviewed by the owner.

Personal pacman repository: official Arch Linux packages rebuilt with `-march=x86-64-v3` for packages that CachyOS does not ship as x86-64-v3 builds. Built by GitHub Actions and published as assets of the release [`repo`](../../releases/tag/repo).

## How it works

| Part | Where | What |
|---|---|---|
| `update-list.sh` | laptop | Installed core/extra packages that are not in any CachyOS repo, scored by installed native (ELF) code per pkgbase (≥ 256 KiB), minus `exclude.txt` → `packages.txt`, commit + push |
| `plan` job | hourly | Compares Arch's current version per pkgbase with this repo |
| `prune` job | when outdated | **Removes outdated packages immediately** so pacman falls back to Arch, never stays on a stale build |
| `build` job | per pkgbase | Official PKGBUILD at the Arch release tag, `-march=x86-64-v3`, `pkgrel` + `.1`, `--nocheck --skippgpcheck` (sources still checked against the PKGBUILD checksums) |
| `publish` job | after builds | Signs packages, uploads packages first and db last, deletes orphan assets, records failed builds in `failed.txt` (retried only on the next Arch version) |

Split packages (e.g. `systemd`, `systemd-libs`) are always built, published and removed together (per pkgbase).

## Use (pacman.conf, place after the CachyOS repos, before `[core]`)

```
[arch-v3]
Server = https://github.com/Teynz/arch-v3-repo/releases/download/repo
```

Signing key (`arch-v3-repo.asc`), fingerprint `961B79D8618A4C989D5296C9991A2D2746959E13`:

```
sudo pacman-key --add arch-v3-repo.asc
sudo pacman-key --lsign-key 961B79D8618A4C989D5296C9991A2D2746959E13
```

## Known limits

- The metric is a heuristic: native code size says which packages a rebuild *can* affect, not how much faster they get (realistically ≈ 0–1 % overall).
- Builds running longer than 5 h fail and are skipped for that version.
- During a publish, `pacman -Sy` can briefly see a db/signature mismatch; retry.
