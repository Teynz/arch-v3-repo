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
local_dir="${LOCAL_DB_DIR:-/var/lib/pacman/local}"

tmpdir=$(mktemp -d)
repo_dir=$PWD
trap 'rm -rf "$tmpdir" "$repo_dir/packages.txt.tmp"' EXIT

names() { "${P[@]}" -Sl "$@" 2>/dev/null | awk '{print $2}' | sort -u; }

# Require all 4 CachyOS sync dbs (fail closed if any is missing or empty) and track highest-priority version.
declare -A cachy_ver=() cachy_bases=()
for r in cachyos-v3 cachyos-core-v3 cachyos-extra-v3 cachyos; do
  "${P[@]}" -Sl "$r" > "$tmpdir/cachy-$r.list" 2>/dev/null || {
    echo "CachyOS sync db '$r' missing or unreadable - run 'sudo pacman -Sy' first" >&2
    exit 1
  }
  cnt=0
  while read -r _ pn pv _; do
    [ -n "$pn" ] || continue
    [ -n "${cachy_ver[$pn]:-}" ] || cachy_ver[$pn]=$pv
    cnt=$((cnt + 1))
  done < "$tmpdir/cachy-$r.list"
  (( cnt > 0 )) || { echo "CachyOS sync db '$r' missing or empty - run 'sudo pacman -Sy' first" >&2; exit 1; }
done
printf '%s\n' "${!cachy_ver[@]}" | sort -u > "$tmpdir/cachy.txt"

# Rule 1 (pkgbase-atomic): also exclude any Arch pkgbase that has an uninstalled subpackage in CachyOS.
sync_dir="${DBPATH:-/var/lib/pacman}/sync"
extract_descs() {
  local db=$1
  [ -s "$db" ] || { echo "Arch sync db missing or empty: $db" >&2; return 1; }
  if command -v bsdtar >/dev/null 2>&1; then
    bsdtar -xOf "$db" '*/desc'
  else
    tar -xOf "$db" --wildcards '*/desc'
  fi
}
for r in core extra; do
  [ -s "$sync_dir/$r.db" ] || { echo "Arch sync db missing or empty: $sync_dir/$r.db" >&2; exit 1; }
  extract_descs "$sync_dir/$r.db" > "$tmpdir/arch-$r.desc"
  [ -s "$tmpdir/arch-$r.desc" ] || { echo "Arch sync db yielded no desc entries: $sync_dir/$r.db" >&2; exit 1; }
  awk '
    function flush() {
      if (name != "") print name "\t" (base != "" ? base : name)
      name = ""; base = ""; key = ""
    }
    /^%FILENAME%$/ { flush(); key = ""; next }
    /^%NAME%$/ { if (name != "") flush(); key = "NAME"; next }
    /^%BASE%$/ { if (base != "") flush(); key = "BASE"; next }
    /^%.*%$/ || NF == 0 { key = ""; next }
    {
      if (key == "NAME" && name == "") name = $0
      else if (key == "BASE" && base == "") base = $0
      key = ""
    }
    END { flush() }
  ' "$tmpdir/arch-$r.desc" > "$tmpdir/arch-$r.tsv"
  while IFS=$'\t' read -r pn pb; do
    if [ -n "$pn" ] && [ -n "${cachy_ver[$pn]:-}" ]; then
      cachy_bases[$pb]=1
    fi
  done < "$tmpdir/arch-$r.tsv"
done

# Warn when an installed package (e.g. from [arch-v3]) is now shipped by CachyOS at a lower version
pacman -Q > "$tmpdir/local-q.txt"
while read -r pn lv; do
  [ -n "$pn" ] || continue
  cv=${cachy_ver[$pn]:-}
  [ -n "$cv" ] || continue
  b=$(awk '/^%BASE%/{getline; print; exit}' "$local_dir/$pn-$lv/desc" 2>/dev/null || true)
  cachy_bases[${b:-$pn}]=1
  if [ "$lv" != "$cv" ] && (( $(vercmp "$lv" "$cv") > 0 )); then
    echo "WARNING: installed $pn ($lv) is newer than CachyOS ($cv); run 'sudo pacman -Syuu' once to switch to CachyOS" >&2
  fi
done < "$tmpdir/local-q.txt"

pacman -Qq | sort > "$tmpdir/installed.txt"
names core extra > "$tmpdir/arch-names.txt"
[ -s "$tmpdir/arch-names.txt" ] || { echo "Arch sync dbs yielded no packages" >&2; exit 1; }
comm -12 "$tmpdir/installed.txt" "$tmpdir/arch-names.txt" > "$tmpdir/installed-arch.txt"
comm -23 "$tmpdir/installed-arch.txt" "$tmpdir/cachy.txt" > "$tmpdir/cands.txt"
mapfile -t cands < "$tmpdir/cands.txt"
(( ${#cands[@]} > 0 )) || { echo "no candidates found" >&2; exit 1; }

# pkgname -> native bytes
declare -A bytes=()
pacman -Ql "${cands[@]}" > "$tmpdir/cands-files.txt"
python3 -I -c '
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
    print(p, v)' < "$tmpdir/cands-files.txt" > "$tmpdir/bytes.txt"
while read -r p b; do
  [ -n "$p" ] || continue
  bytes[$p]=$b
done < "$tmpdir/bytes.txt"

# sum per pkgbase
declare -A base_bytes=()
for p in "${!bytes[@]}"; do
  v=$(pacman -Q "$p" | cut -d' ' -f2)
  b=$(awk '/^%BASE%/{getline; print; exit}' "$local_dir/$p-$v/desc")
  b=${b:-$p}
  [ -z "${cachy_bases[$b]:-}" ] || continue
  base_bytes[$b]=$(( ${base_bytes[$b]:-0} + bytes[$p] ))
done

[ -f exclude.txt ] || { echo "exclude.txt missing" >&2; exit 1; }
rc=0
grep -Ev '^[[:space:]]*(#|$)' exclude.txt > "$tmpdir/exclude.raw" || rc=$?
(( rc == 0 || rc == 1 )) || { echo "failed to read exclude.txt" >&2; exit 1; }
sort -u "$tmpdir/exclude.raw" > "$tmpdir/exclude.re"
for b in "${!base_bytes[@]}"; do
  kib=$(( base_bytes[$b] / 1024 ))
  if (( kib >= MIN_KIB )); then
    if [ -s "$tmpdir/exclude.re" ]; then
      rc=0
      grep -qxE -f "$tmpdir/exclude.re" <<<"$b" || rc=$?
      (( rc == 0 || rc == 1 )) || { echo "invalid pattern in exclude.txt" >&2; exit 1; }
      if (( rc == 0 )); then continue; fi
    fi
    printf '%s\t%s\n' "$kib" "$b"
  fi
done > "$tmpdir/scored.tsv"
sort -rn "$tmpdir/scored.tsv" | tee /dev/stderr | cut -f2 | sort > packages.txt.tmp
[ -s packages.txt.tmp ] || { echo "refusing to write empty packages.txt" >&2; rm -f packages.txt.tmp; exit 1; }
mv packages.txt.tmp packages.txt

if ! git diff --quiet -- packages.txt || ! git ls-files --error-unmatch packages.txt >/dev/null 2>&1; then
  branch=$(git rev-parse --abbrev-ref HEAD)
  if [ "$branch" != main ]; then
    echo "packages.txt updated on branch '$branch' (skipping auto-commit/push outside main)" >&2
    exit 0
  fi
  git add packages.txt && git commit -qm "Update package list" -- packages.txt   # only this file, never other staged changes
  if git remote get-url origin &>/dev/null; then git push -q origin main; fi       # push failure = non-zero exit (visible in systemd)
  echo "packages.txt updated (committed; pushed if remote set)"
else
  echo "packages.txt unchanged"
fi
