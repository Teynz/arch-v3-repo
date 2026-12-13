#!/bin/bash
# CI: build one official Arch pkgbase at a given git tag with x86-64-v3 flags.
# Usage: build.sh <pkgbase> <tag>   Output: ./out/*.pkg.tar.zst
set -euo pipefail
base=$1 tag=$2
[[ $base =~ ^[A-Za-z0-9@_][A-Za-z0-9@._+-]*$ ]] || { echo "ERROR: unsafe pkgbase '$base'" >&2; exit 1; }
[[ $tag =~ ^[A-Za-z0-9@._+~][A-Za-z0-9@._+~-]*$ ]] || { echo "ERROR: unsafe git tag '$tag'" >&2; exit 1; }
out=$PWD/out
conf=$PWD/buildopts.conf
mkdir -p "$out"

pacman -Syu --noconfirm --needed git
useradd -m builder
echo 'builder ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/builder
# sudo resets PATH; add the perl script dirs a login shell gets from perlbin.sh (pod2man etc.)
echo 'Defaults secure_path="/usr/local/sbin:/usr/local/bin:/usr/bin:/usr/bin/site_perl:/usr/bin/vendor_perl:/usr/bin/core_perl"' \
  >> /etc/sudoers.d/builder

cat > /etc/makepkg.conf.d/zz-v3.conf <<'EOF'
CFLAGS="${CFLAGS/-march=x86-64 /-march=x86-64-v3 }"
CXXFLAGS="${CXXFLAGS/-march=x86-64 /-march=x86-64-v3 }"
# later flags win over Arch's -O2 / -mtune=generic / -fno-omit-*frame-pointer
CFLAGS+=" -O3 -mtune=znver3 -fomit-frame-pointer -momit-leaf-frame-pointer"
CXXFLAGS+=" -O3 -mtune=znver3 -fomit-frame-pointer -momit-leaf-frame-pointer"
RUSTFLAGS+=" -C target-cpu=x86-64-v3"
MAKEFLAGS="-j$(nproc)"
OPTIONS=("${OPTIONS[@]/#debug/!debug}")
export GOAMD64=v3
COMPRESSZST=(zstd -c -T0 --ultra -20 -)   # as Arch (devtools)
BUILDDIR=/home/builder/build   # outside the packaging git clone, else `git apply` in prepare() skips files
EOF
# fail loudly if the flag substitution stopped matching Arch's makepkg.conf
bash -c 'source /etc/makepkg.conf; for f in /etc/makepkg.conf.d/*.conf; do source "$f"; done
         echo "CFLAGS=$CFLAGS"; [[ $CFLAGS == *-march=x86-64-v3* && $CXXFLAGS == *-march=x86-64-v3* && $CFLAGS == *-O3\ * && $CXXFLAGS == *-mtune=znver3* ]]'

# GitLab project name: subset of devtools' mapping ('+' -> 'plus', reserved 'tree' -> 'unix-tree');
# names like 'a+b' map differently in devtools (none in packages.txt)
project=${base//+/plus}; [ "$project" = tree ] && project=unix-tree
cd /home/builder
sudo -u builder git clone -q --depth 1 --branch "$tag" -- \
  "https://gitlab.archlinux.org/archlinux/packaging/packages/$project.git" src
cd src
# buildopts.conf (PKGBUILD untouched): meson/cmake args via wrappers in front of /usr/bin,
# extra packages (deps), extra makepkg.conf lines (makepkg)
extra=()
while IFS=$'\t' read -r b tool args; do
  [ "$b" = "$base" ] || continue
  case $tool in
    meson) cond='[ "$1" = setup ]' ;;
    cmake) cond='case " $* " in *" -S"*|*" -B"*) true ;; *) false ;; esac' ;;
    deps) read -ra a <<<"$args"; extra+=("${a[@]}"); echo "buildopts: deps += $args"; continue ;;
    makepkg) echo "$args" >> /etc/makepkg.conf.d/zz-v3.conf; echo "buildopts: makepkg.conf += $args"; continue ;;
    *) echo "unknown tool '$tool' in buildopts.conf" >&2; exit 1 ;;
  esac
  printf '#!/bin/bash\nif %s; then touch /tmp/buildopts-used; exec /usr/bin/%s "$@" %s; fi\nexec /usr/bin/%s "$@"\n' \
    "$cond" "$tool" "$args" "$tool" > "/usr/local/bin/$tool"
  chmod 755 "/usr/local/bin/$tool"; echo "buildopts: $tool += $args"; want_opts=1
done < <(grep -v '^#' "$conf")

# pkgrel N -> N.0, N.M -> N.(M+1): makepkg requires a single decimal point;
# N.0 sorts above Arch's N and strictly below Arch's N.1 point rebuilds.
rel=$(awk '
  /^[A-Za-z_][A-Za-z0-9_]*[[:space:]]*\(\)/ { exit }
  /^pkgrel=/ {
    v = substr($0, 8)
    sub(/[[:space:]]*(#.*)?$/, "", v)
    if (v ~ /^"[^"]*"$/ || v ~ /^\047[^\047]*\047$/) v = substr(v, 2, length(v) - 2)
    if (v ~ /^[0-9]+(\.[0-9]+)?$/) { print v; exit }
    exit 1
  }
' PKGBUILD)
[ -n "$rel" ] || { echo "unsupported pkgrel line" >&2; exit 1; }
if [[ $rel == *.* ]]; then new="${rel%.*}.$(( 10#${rel#*.} + 1 ))"; else new="$rel.0"; fi
awk -v new="$new" '!done && /^pkgrel=/ { print "pkgrel=" new; done=1; next } { print }' PKGBUILD > PKGBUILD.tmp
mv PKGBUILD.tmp PKGBUILD
echo "pkgrel $rel -> $new"

# sources are verified by the checksums in Arch's PKGBUILD; upstream PGP
# signatures are skipped (no keyring in CI); tests skipped (often fail in containers)
# install (make)depends before fetching, as devtools does: VCS sources need their tool (e.g. hg)
# shellcheck disable=SC2024  # root writes the file on purpose
sudo -u builder makepkg --printsrcinfo > /tmp/srcinfo   # own step: a failure aborts here
mapfile -t deps < <(awk -F' = ' '/^pkgname = /{exit} /^\t(make)?depends(_x86_64)? = /{print $2}' /tmp/srcinfo | sort -u)  # pkgbase block only, as makepkg -s
deps+=("${extra[@]}")
(( ${#deps[@]} == 0 )) || pacman -S --noconfirm --needed --asdeps "${deps[@]}"
# fetch sources with retries (upstream servers fail transiently), then build
for i in 1 2 3; do
  sudo -u builder makepkg --verifysource --skippgpcheck --noconfirm && break
  (( i < 3 )) || exit 1; echo "source fetch failed, retry $i/2 in 60 s"; sleep 60
done
sudo -u builder makepkg -s --noconfirm --nocheck --skippgpcheck
if [ -n "${want_opts:-}" ] && [ ! -e /tmp/buildopts-used ]; then
  echo "buildopts.conf entry for $base was never applied" >&2; exit 1
fi
# ':' (epoch) is invalid in artifact and release asset names; pacman uses %FILENAME% from the db
shopt -s nullglob
pkgs=(./*.pkg.tar.zst)
(( ${#pkgs[@]} > 0 )) || { echo "no .pkg.tar.zst produced" >&2; exit 1; }
for f in "${pkgs[@]}"; do mv -- "$f" "$out/$(basename -- "${f//:/.}")"; done
ls -l "$out"
