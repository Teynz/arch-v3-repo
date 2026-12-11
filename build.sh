#!/bin/bash
# CI: build one official Arch pkgbase at a given git tag with x86-64-v3 flags.
# Usage: build.sh <pkgbase> <tag>   Output: ./out/*.pkg.tar.zst
set -euo pipefail
base=$1 tag=$2
out=$PWD/out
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
EOF
# fail loudly if the flag substitution stopped matching Arch's makepkg.conf
bash -c 'source /etc/makepkg.conf; for f in /etc/makepkg.conf.d/*.conf; do source "$f"; done
         echo "CFLAGS=$CFLAGS"; [[ $CFLAGS == *-march=x86-64-v3* && $CXXFLAGS == *-march=x86-64-v3* ]]'

cd /home/builder
sudo -u builder git clone -q --depth 1 --branch "$tag" \
  "https://gitlab.archlinux.org/archlinux/packaging/packages/$base.git" src
cd src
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
mv ./*.pkg.tar.zst "$out/"
ls -l "$out"
