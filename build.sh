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
sudo -u builder git clone -q --depth 1 --branch "$tag" \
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

# pkgrel N -> N.1, N.M -> N.(M+1) (as ALHP: replace, never append): our build
# sorts just above Arch's identical version; staleness is tracked in state.txt
rel=$(sed -nE 's/^pkgrel=([0-9]+(\.[0-9]+)?)[[:space:]]*$/\1/p' PKGBUILD)
[ -n "$rel" ] || { echo "unsupported pkgrel line" >&2; exit 1; }
if [[ $rel == *.* ]]; then new="${rel%.*}.$(( ${rel#*.} + 1 ))"; else new="$rel.1"; fi
sed -i "s/^pkgrel=.*/pkgrel=$new/" PKGBUILD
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
for f in ./*.pkg.tar.zst; do mv "$f" "$out/$(basename "${f//:/.}")"; done
ls -l "$out"
