#!/bin/bash
# Runs on the laptop. Writes packages.txt: pkgbases of installed official Arch
# packages (core/extra) that CachyOS does not ship (neither generic nor v3) and
# that contain native (ELF) code (at least MIN_KIB, default 0 = any). Commits + pushes if changed.
# Metric: installed ELF bytes per pkgbase = amount of compiled code that a
# -march=x86-64-v3 rebuild can affect. Pure data/script/Electron-wrapper
# packages score 0 and are skipped automatically.
# DBPATH=... uses another pacman db path (e.g. with pre-downloaded sync dbs).
set -euo pipefail
cd "$(dirname "$0")"
MIN_KIB=${MIN_KIB:-0}   # 0 = every pkgbase with any native code
P=(pacman ${DBPATH:+--dbpath "$DBPATH"})

names() { "${P[@]}" -Sl "$@" 2>/dev/null | awk '{print $2}' | sort -u; }
v3=$(names cachyos-v3 cachyos-core-v3 cachyos-extra-v3)
[ -n "$v3" ] || { echo "CachyOS v3 sync dbs missing - run 'sudo pacman -Sy' first" >&2; exit 1; }
cachy=$(sort -u <(echo "$v3") <(names cachyos))
cands=$(comm -12 <(pacman -Qq | sort) <(names core extra) | comm -23 - <(echo "$cachy"))
[ -n "$cands" ] || { echo "no candidates found" >&2; exit 1; }

# pkgname -> native bytes
declare -A bytes
while read -r p b; do bytes[$p]=$b; done < <(pacman -Ql $cands | python3 -I -c '
import sys, os, collections
s = collections.Counter()
for line in sys.stdin:
    pkg, path = line.rstrip("\n").split(" ", 1)
    try:
        if os.path.isfile(path) and not os.path.islink(path):
            with open(path, "rb") as f:
                if f.read(4) == b"\x7fELF":
                    s[pkg] += os.path.getsize(path)
    except OSError:
        pass
for p, v in s.items():
    print(p, v)')

# sum per pkgbase
declare -A base_bytes
for p in "${!bytes[@]}"; do
  v=$(pacman -Q "$p" | cut -d' ' -f2)
  b=$(awk '/^%BASE%/{getline; print; exit}' "/var/lib/pacman/local/$p-$v/desc")
  base_bytes[$b]=$(( ${base_bytes[$b]:-0} + bytes[$p] ))
done

excl=$(grep -v '^#' exclude.txt | sort -u)
for b in "${!base_bytes[@]}"; do
  kib=$(( base_bytes[$b] / 1024 ))
  if (( kib >= MIN_KIB )) && ! grep -qxE -f <(echo "$excl") <<<"$b"; then printf '%s\t%s\n' "$kib" "$b"; fi
done | sort -rn | tee /dev/stderr | cut -f2 | sort > packages.txt

if ! git diff --quiet -- packages.txt || ! git ls-files --error-unmatch packages.txt >/dev/null 2>&1; then
  git add packages.txt && git commit -qm "Update package list" -- packages.txt   # only this file, never other staged changes
  if git remote get-url origin &>/dev/null; then git push -q; fi                  # push failure = non-zero exit (visible in systemd)
  echo "packages.txt updated (committed; pushed if remote set)"
else
  echo "packages.txt unchanged"
fi
