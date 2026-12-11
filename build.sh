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
# .1 pkgrel suffix: our build sorts newer than Arch's identical version
sed -E -i 's/^pkgrel=([0-9]+(\.[0-9]+)?)[[:space:]]*$/pkgrel=\1.1/' PKGBUILD
grep -Eq '^pkgrel=[0-9]+(\.[0-9]+)?\.1$' PKGBUILD || { echo "pkgrel rewrite failed" >&2; exit 1; }

# sources are verified by the checksums in Arch's PKGBUILD; upstream PGP
# signatures are skipped (no keyring in CI); tests skipped (often fail in containers)
sudo -u builder makepkg -s --noconfirm --nocheck --skippgpcheck
mv ./*.pkg.tar.zst "$out/"
ls -l "$out"
