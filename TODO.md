# TODO

## Selective PGO for the most-used software (idea, not started)

Goal: profile-guided optimization (PGO) for the top ~10 % of the packages Paul actually uses and where it pays
off (CPU-bound: browsers, compilers, interpreters, codecs, compression), not for the whole repo.

Proposed approach (to be designed later):
- The mirror script (build bot) decides in the background which packages run an instrumented build
  (`-fprofile-generate`): roughly 2 % of the installed programs at any time, for about 1-3 weeks each.
- Accepted cost: up to ~5 % performance loss on average in the long run (instrumented binaries are slower),
  in exchange for PGO-optimized packages (`-fprofile-use`) after about half a year.
- Profile data (`.gcda`) is collected from real usage on Paul's machine and fed into the next CI build of
  that pkgbase.

Notes to remember for the design:
- Profiles are tied to compiler version and source version: a GCC or package update invalidates them
  (stale-profile handling needed, e.g. `-fprofile-partial-training` / `-Wno-coverage-mismatch`).
- Only a subset of pkgbases can be instrumented sensibly; selection list belongs next to `buildopts.conf`.
- Not part of the current work: implementation is deferred.

## Further compile-side optimizations (ideas, not started; gains are rough estimates, unmeasured)

- **`-fno-math-errno -fno-trapping-math`** (the safe subset of `-ffast-math`): about +0-3 % in math-heavy code.
  Results stay IEEE-exact, but `errno` is no longer set by libm functions and FP exceptions are not trapped, so
  code that checks `errno` after `sqrt`/`log` or uses `fenv` breaks. Decide: global append in `build.sh` or only
  per pkgbase via `buildopts.conf`.
- **Rust profile**: `codegen-units=1`, `lto=fat`, `panic=abort`, about +2-10 % for Rust packages. These belong in
  the Cargo release profile, not in `RUSTFLAGS` (probably via `CARGO_PROFILE_RELEASE_*` env vars per pkgbase,
  to be verified). `panic=abort` breaks packages that rely on unwinding (`catch_unwind`); builds get slower.
- **BOLT** (post-link layout optimization on top of PGO): about +5-15 % for large binaries (browser, compilers,
  Python). Zen 3 has no LBR, so only the slow instrumentation mode works. Only after PGO, only for a few packages.
- **Clang with ThinLTO** instead of GCC, per pkgbase: about +0-5 %, mainly useful together with PGO. Some packages
  do not build with Clang; the build container needs `clang`/`lld`.

## Rust: codegen-units=1 + fat LTO (2026-12-13)
Only for Rust pkgbases where it is measurable (benchmark with/without before adopting; build time grows). Candidates: check which of the 69 pkgbases are Rust (e.g. via `cargo` in makedepends). Per-package override in buildopts.conf, not global.

## Local AUR/self-built packages in the bot (2026-12-13)
ryzenadj, fatrace, fuse-archive, libtexprintf, sync-my-l2p (+ 7 AUR/Chaotic native pkgs). Needs a safe AUR source path in build.sh: pinned commit hash per package, review of PKGBUILD diff, no -git packages, no network after source fetch. Currently build.sh only clones gitlab.archlinux.org/archlinux/packaging/packages.

## Run the official test suites of every built package (2026-12-13, Paul)
Goal: no package built with the v3 flags may crash at runtime; test it BEFORE the mirror ever offers it (gate in front of publish).
- If a package ships official tests (PKGBUILD `check()`, upstream test target), run them after compilation, for every pkgbase where possible.
  Check first whether the build already runs `check()` (makepkg runs it unless `--nocheck`/`!check` is set) and enforce it; do not reimplement
  upstream test suites.
- Own test tasks only as minimal additions (e.g. a smoke run `<binary> --version`, `ldd`/`namcap`-style load check) for packages without usable tests.
- Failing tests: the package is NOT published (state = failed, old good build stays until the 7-day rule prunes it); flaky/unavailable tests go into a
  per-package allowlist in `buildopts.conf` with a reason (like `exclude.txt`).
- Watch: build time against the 6 h GitHub job limit, tests needing network/GPU/display, and tests that are known to fail upstream on Arch too
  (compare against a non-v3 baseline before blaming the flags).
- Step 1 (small): remove `--nocheck` from `build.sh` (`makepkg -s --noconfirm --nocheck …`) and add a per-package opt-out as a new `buildopts.conf` tool
  `nocheck <reason>` next to `deps`/`makepkg`. Step 2: revisit the existing `-Dtests=disabled/false/no` entries in `buildopts.conf`
  (pipewire, tinysparql, networkmanager, spice-gtk, colord): they switch the upstream tests off at build time, so `check()` has nothing to run there.
- Decision (Paul 2026-12-13): ALL official tests always run; only a tested package may be published. 12 pkgbases currently disable tests in `buildopts.conf`
  (pipewire, tinysparql, networkmanager, spice-gtk, colord, librist, pygobject, spice, mbedtls, nextcloud-client, qcoro, libjpeg-turbo);
  apply `enable-tests-buildopts.py` (strict regex, aborts if a flag is not found exactly once; keeps pipewire `-Dexamples`, qcoro `-DQCORO_BUILD_EXAMPLES`) together
  with the `--nocheck` removal in ONE change, then update the stale `--nocheck` comment in `buildopts.conf` (line ~36).
