#!/bin/bash
# CI: build one official Arch pkgbase at a given git tag with x86-64-v3 flags.
# Usage: build.sh <pkgbase> <tag>   Output: ./out/*.pkg.tar.zst
set -euo pipefail
base=$1 tag=$2
[[ $base =~ ^[A-Za-z0-9@_][A-Za-z0-9@._+-]*$ ]] || { echo "ERROR: unsafe pkgbase '$base'" >&2; exit 1; }
[[ $tag =~ ^[A-Za-z0-9@._+~][A-Za-z0-9@._+~-]*$ ]] || { echo "ERROR: unsafe git tag '$tag'" >&2; exit 1; }
out=${OUT_DIR:-$PWD/out}
conf=${BUILDOPTS_FILE:-$PWD/buildopts.conf}
makepkg_conf=${MAKEPKG_CONF:-/etc/makepkg.conf}
makepkg_conf_d=${MAKEPKG_CONF_D:-/etc/makepkg.conf.d}
builder_home=${BUILDER_HOME:-/home/builder}
wrapper_dir=${WRAPPER_DIR:-/usr/local/bin}
tmp_dir=${BUILD_TMP_DIR:-/tmp}
[[ $out == /* ]] || out=$PWD/$out
[[ $conf == /* ]] || conf=$PWD/$conf
[[ $makepkg_conf == /* ]] || makepkg_conf=$PWD/$makepkg_conf
[[ $makepkg_conf_d == /* ]] || makepkg_conf_d=$PWD/$makepkg_conf_d
[[ $builder_home == /* ]] || builder_home=$PWD/$builder_home
[[ $wrapper_dir == /* ]] || wrapper_dir=$PWD/$wrapper_dir
[[ $tmp_dir == /* ]] || tmp_dir=$PWD/$tmp_dir
mkdir -p "$out" "$makepkg_conf_d" "$tmp_dir"

if [ -z "${SKIP_CONTAINER_SETUP:-}" ]; then
  pacman -Syu --noconfirm --needed git
  useradd -m builder
  echo 'builder ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/builder
  # sudo resets PATH; add the perl script dirs a login shell gets from perlbin.sh (pod2man etc.)
  echo 'Defaults secure_path="/usr/local/sbin:/usr/local/bin:/usr/bin:/usr/bin/site_perl:/usr/bin/vendor_perl:/usr/bin/core_perl"' \
    >> /etc/sudoers.d/builder
fi

cat > "$makepkg_conf_d/zz-v3.conf" <<'EOF'
CFLAGS="${CFLAGS/-march=x86-64 /-march=x86-64-v3 }"
CXXFLAGS="${CXXFLAGS/-march=x86-64 /-march=x86-64-v3 }"
# later flags win over Arch's -mtune=generic / -fno-omit-*frame-pointer; Arch's -O2 stays (-O3 breaks e.g. stoken).
# x86-64-v3 has FMA: -ffp-contract=off keeps GCC from fusing a*b+c, which changes results (e.g. gd image tests)
CFLAGS+=" -ffp-contract=off -mtune=znver3 -fomit-frame-pointer -momit-leaf-frame-pointer"
CXXFLAGS+=" -ffp-contract=off -mtune=znver3 -fomit-frame-pointer -momit-leaf-frame-pointer"
RUSTFLAGS+=" -C target-cpu=x86-64-v3"
MAKEFLAGS="-j$(nproc)"
OPTIONS=("${OPTIONS[@]/#debug/!debug}")
export GOAMD64=v3
COMPRESSZST=(zstd -c -T0 --ultra -20 -)   # as Arch (devtools)
BUILDDIR=/home/builder/build   # outside the packaging git clone, else `git apply` in prepare() skips files
EOF
# fail loudly if the flag substitution stopped matching Arch's makepkg.conf
bash -c '
  source "$1" || exit 1
  shopt -s nullglob
  for f in "$2"/*.conf; do source "$f" || exit 1; done
  echo "CFLAGS=$CFLAGS"
  for f in "$CFLAGS" "$CXXFLAGS"; do
    for want in -march=x86-64-v3 -O2 -ffp-contract=off -mtune=znver3; do
      [[ " $f " == *" $want "* ]] || { echo "ERROR: $want missing in: $f" >&2; exit 1; }
    done
    [[ $f != *-O3* ]] || { echo "ERROR: unexpected -O3 in: $f" >&2; exit 1; }
  done
' _ "$makepkg_conf" "$makepkg_conf_d"

# GitLab project name: subset of devtools' mapping ('+' -> 'plus', reserved 'tree' -> 'unix-tree');
# names like 'a+b' map differently in devtools (none in packages.txt)
project=${base//+/plus}; [ "$project" = tree ] && project=unix-tree
cd "$builder_home"
sudo -u builder git clone -q --depth 1 --branch "$tag" -- \
  "https://gitlab.archlinux.org/archlinux/packaging/packages/$project.git" src
cd src
# buildopts.conf (PKGBUILD untouched): meson/cmake args via wrappers in front of /usr/bin,
# extra packages (deps), extra makepkg.conf lines (makepkg), check() opt-out (nocheck <reason>)
[ -f "$conf" ] || { echo "ERROR: missing buildopts file '$conf'" >&2; exit 1; }
extra=()
nocheck_reason=""
while IFS= read -r line || [ -n "$line" ]; do
  [[ $line =~ ^[[:space:]]*$ || $line =~ ^[[:space:]]*# ]] && continue
  [[ $line == *$'\t'* ]] || { echo "ERROR: malformed line in buildopts.conf: $line" >&2; exit 1; }
  b=${line%%$'\t'*}
  rest=${line#*$'\t'}
  [[ $b =~ ^[A-Za-z0-9@_][A-Za-z0-9@._+-]*$ ]] || { echo "ERROR: unsafe pkgbase '$b' in buildopts.conf" >&2; exit 1; }
  if [[ $rest == *$'\t'* ]]; then
    tool=${rest%%$'\t'*}
    args=${rest#*$'\t'}
  else
    tool=$rest
    args=""
  fi
  case $tool in
    meson|cmake|deps|makepkg)
      [[ $args =~ [^[:space:]] ]] || { echo "ERROR: missing args for '$b' ($tool) in buildopts.conf" >&2; exit 1; }
      ;;
    nocheck)
      [[ $args =~ [^[:space:]] ]] || { echo "ERROR: nocheck for '$b' requires a reason in buildopts.conf" >&2; exit 1; }
      ;;
    *)
      echo "ERROR: unknown tool '$tool' in buildopts.conf" >&2; exit 1
      ;;
  esac
  [ "$b" = "$base" ] || continue
  case $tool in
    meson) cond='[ "$1" = setup ]' ;;
    cmake) cond='case " $* " in *" -S"*|*" -B"*) true ;; *) false ;; esac' ;;
    deps) read -ra a <<<"$args"; extra+=("${a[@]}"); echo "buildopts: deps += $args"; continue ;;
    makepkg) echo "$args" >> "$makepkg_conf_d/zz-v3.conf"; echo "buildopts: makepkg.conf += $args"; continue ;;
    nocheck) nocheck_reason=$args; echo "buildopts: nocheck ($args)"; continue ;;
  esac
  mkdir -p "$wrapper_dir"
  printf '#!/bin/bash\nif %s; then touch %q; exec /usr/bin/%s "$@" %s; fi\nexec /usr/bin/%s "$@"\n' \
    "$cond" "$tmp_dir/buildopts-used" "$tool" "$args" "$tool" > "$wrapper_dir/$tool"
  chmod 755 "$wrapper_dir/$tool"; echo "buildopts: $tool += $args"; want_opts=1
done < "$conf"

if [ -n "$nocheck_reason" ]; then
  printf '%s\n' '_be=(); for _e in "${BUILDENV[@]}"; do [ "$_e" = check ] || [ "$_e" = "!check" ] || _be+=("$_e"); done; BUILDENV=("${_be[@]}" "!check"); unset _be _e' >> "$makepkg_conf_d/zz-v3.conf"
  makepkg_check_flag=--nocheck
  expect_buildenv_check='!check'
else
  makepkg_check_flag=--check
  expect_buildenv_check=check
fi
bash -c '
  source "$1" || exit 1
  shopt -s nullglob
  for f in "$2"/*.conf; do source "$f" || exit 1; done
  seen_check=0 seen_nocheck=0
  for e in "${BUILDENV[@]}"; do
    if [ "$e" = check ]; then seen_check=1
    elif [ "$e" = "!check" ]; then seen_nocheck=1
    fi
  done
  if [ "$3" = check ]; then
    (( seen_check == 1 && seen_nocheck == 0 )) || { echo "ERROR: BUILDENV must enable check (not !check) unless nocheck is set in buildopts.conf" >&2; exit 1; }
  else
    (( seen_check == 0 && seen_nocheck == 1 )) || { echo "ERROR: BUILDENV must disable check (!check) when nocheck is set in buildopts.conf" >&2; exit 1; }
  fi
' _ "$makepkg_conf" "$makepkg_conf_d" "$expect_buildenv_check"

# pkgrel N -> N.0: sorts above Arch's N and strictly below Arch's N.1 point rebuilds.
# Point releases (N.M) are never rebuilt (plan.sh skips them).
rel=$(awk '
  /^[A-Za-z_][A-Za-z0-9_]*[[:space:]]*\(\)/ { exit }
  /^pkgrel=/ {
    v = substr($0, 8)
    sub(/[[:space:]]*(#.*)?$/, "", v)
    if (v ~ /^"[^"]*"$/ || v ~ /^\047[^\047]*\047$/) v = substr(v, 2, length(v) - 2)
    if (v ~ /^[0-9]+$/) { print v; exit }
    exit 1
  }
' PKGBUILD) || rel=""
[ -n "$rel" ] || { echo "unsupported pkgrel line" >&2; exit 1; }
new=$rel.0
awk -v new="$new" '!done && /^pkgrel=/ { print "pkgrel=" new; done=1; next } { print }' PKGBUILD > PKGBUILD.tmp
mv PKGBUILD.tmp PKGBUILD
echo "pkgrel $rel -> $new"

# sources are verified by the checksums in Arch's PKGBUILD; upstream PGP
# signatures are skipped (no keyring in CI); check() runs unless opted out via nocheck in buildopts.conf
# install (make)depends before fetching, as devtools does: VCS sources need their tool (e.g. hg)
# shellcheck disable=SC2024  # root writes the file on purpose
sudo -u builder makepkg --printsrcinfo > "$tmp_dir/srcinfo"   # own step: a failure aborts here
mapfile -t deps < <(awk -F' = ' '/^pkgname = /{exit} /^\t(make)?depends(_x86_64)? = /{print $2}' "$tmp_dir/srcinfo" | sort -u)  # pkgbase block only, as makepkg -s
deps+=("${extra[@]}")
(( ${#deps[@]} == 0 )) || pacman -S --noconfirm --needed --asdeps "${deps[@]}"
# fetch sources with retries (upstream servers fail transiently), then build
for i in 1 2 3; do
  sudo -u builder makepkg --verifysource --skippgpcheck --noconfirm && break
  (( i < 3 )) || exit 1; echo "source fetch failed, retry $i/2 in 60 s"; sleep 60
done
sudo -u builder makepkg -s --noconfirm "$makepkg_check_flag" --skippgpcheck
if [ -n "${want_opts:-}" ] && [ ! -e "$tmp_dir/buildopts-used" ]; then
  echo "buildopts.conf entry for $base was never applied" >&2; exit 1
fi
# ':' (epoch) is invalid in artifact and release asset names; pacman uses %FILENAME% from the db
shopt -s nullglob
pkgs=(./*.pkg.tar.zst)
(( ${#pkgs[@]} > 0 )) || { echo "no .pkg.tar.zst produced" >&2; exit 1; }
for f in "${pkgs[@]}"; do mv -- "$f" "$out/$(basename -- "${f//:/.}")"; done
ls -l "$out"
