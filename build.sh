#!/bin/bash
# CI: build one official Arch pkgbase at a given git tag with x86-64-v3 flags.
# Usage: build.sh <pkgbase> <tag>   Output: ./out/*.pkg.tar.zst
set -euo pipefail
base=$1 tag=$2
out=$PWD/out
conf=$PWD/buildopts.conf
mkdir -p "$out"

pacman -Syu --noconfirm --needed git
useradd -m builder
echo 'builder ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/builder

cat > /etc/makepkg.conf.d/zz-v3.conf <<'EOF'
CFLAGS="${CFLAGS/-march=x86-64 /-march=x86-64-v3 }"
CXXFLAGS="${CXXFLAGS/-march=x86-64 /-march=x86-64-v3 }"
RUSTFLAGS+=" -C target-cpu=x86-64-v3"
MAKEFLAGS="-j$(nproc)"
OPTIONS=("${OPTIONS[@]/#debug/!debug}")
export GOAMD64=v3
COMPRESSZST=(zstd -c -T0 --ultra -20 -)   # as Arch (devtools)
EOF
# fail loudly if the flag substitution stopped matching Arch's makepkg.conf
bash -c 'source /etc/makepkg.conf; for f in /etc/makepkg.conf.d/*.conf; do source "$f"; done
         echo "CFLAGS=$CFLAGS"; [[ $CFLAGS == *-march=x86-64-v3* && $CXXFLAGS == *-march=x86-64-v3* ]]'

cd /home/builder
sudo -u builder git clone -q --depth 1 --branch "$tag" \
  "https://gitlab.archlinux.org/archlinux/packaging/packages/$base.git" src
cd src
# extra args from buildopts.conf via wrappers in front of /usr/bin (PKGBUILD untouched)
while IFS=$'\t' read -r b tool args; do
  [ "$b" = "$base" ] || continue
  case $tool in
    meson) cond='[ "$1" = setup ]' ;;
    cmake) cond='case " $* " in *" -S"*|*" -B"*) true ;; *) false ;; esac' ;;
    *) echo "unknown tool '$tool' in buildopts.conf" >&2; exit 1 ;;
  esac
  printf '#!/bin/bash\nif %s; then touch /tmp/buildopts-used; exec /usr/bin/%s "$@" %s; fi\nexec /usr/bin/%s "$@"\n' \
    "$cond" "$tool" "$args" "$tool" > "/usr/local/bin/$tool"
  chmod 755 "/usr/local/bin/$tool"; echo "buildopts: $tool += $args"; want_opts=1
done < <(grep -v '^#' "$conf")

# pkgrel N -> N.1, N.M -> N.(M+1) (as ALHP: replace, never append): our build
# sorts just above Arch's identical version; staleness is tracked in state.txt
rel=$(sed -nE 's/^pkgrel=([0-9]+(\.[0-9]+)?)[[:space:]]*$/\1/p' PKGBUILD)
[ -n "$rel" ] || { echo "unsupported pkgrel line" >&2; exit 1; }
if [[ $rel == *.* ]]; then new="${rel%.*}.$(( ${rel#*.} + 1 ))"; else new="$rel.1"; fi
sed -i "s/^pkgrel=.*/pkgrel=$new/" PKGBUILD
echo "pkgrel $rel -> $new"

# sources are verified by the checksums in Arch's PKGBUILD; upstream PGP
# signatures are skipped (no keyring in CI); tests skipped (often fail in containers)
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
for f in ./*.pkg.tar.zst; do mv "$f" "$out/$(basename "${f//:/.}")"; done
ls -l "$out"
