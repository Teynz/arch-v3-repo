#!/bin/bash
# CI: update the pacman repo stored as assets of the GitHub release "repo".
# state.txt (asset): "<pkgbase> <arch-version-built-from> ok|failed [<last attempt, UTC date>]" per line.
# 1. Removes all packages of the pkgbases in $CHANGED (outdated or dropped) from
#    db + state, so pacman falls back to Arch at once (PRUNE=1 runs before builds).
# 2. Adds builds from ./pkgs/pkg-<base>/; bases in $NEED without a build are
#    recorded as failed for that Arch version (retried once per UTC day, and on push/manual runs).
#    Only a failure of a pkgbase whose previous state was not "failed" turns the run red (failures.txt).
# Upload order: packages + signatures, then state, then db; orphans deleted last.
set -euo pipefail
R=arch-v3 T=repo
pacman -Syu --noconfirm --needed github-cli jq
gh() { command gh "$@" -R "$GITHUB_REPOSITORY"; }

gpg --batch --import <<<"$GPG_PRIVATE_KEY"
KEY=$(gpg --list-secret-keys --with-colons | awk -F: '/^fpr/{print $10; exit}')
sign() { gpg --batch --yes -u "$KEY" --detach-sign "$1"; }

gh release view "$T" >/dev/null 2>&1 ||
  gh release create "$T" --title "pacman repo" --notes "Package assets; see README. Use as pacman Server URL."

mkdir -p repo && cd repo
jq -r '.[]' <<<"$CHANGED" > changed.txt
# an asset that exists MUST download; only a missing asset means "start empty"
assets=$(gh release view "$T" --json assets -q '.assets[].name')   # fails -> abort
fetch() {   # 0 = downloaded, 1 = asset absent, download error = abort
  grep -qx "$1" <<<"$assets" || return 1
  gh release download "$T" -p "$1" || { echo "download of $1 failed" >&2; exit 1; }
}
fetch state.txt || touch state.txt
declare -A prev=(); while read -r b _ s _; do [[ $b == \#* ]] || prev[$b]=$s; done < state.txt
: > ../failures.txt   # "<pkgbase> <version> new|known"; the workflow turns red only for "new"
awk 'FILENAME == ARGV[1] { c[$1] = 1; next } !($1 in c)' changed.txt state.txt > state.new

if fetch "$R.db" && fetch "$R.files"; then
  mv "$R.db" "$R.db.tar.zst"; mv "$R.files" "$R.files.tar.zst"
  old=$(tar -xOf "$R.db.tar.zst" --wildcards '*/desc' | awk 'FILENAME == ARGV[1] { c[$1] = 1; next }
    /^%NAME%/ { getline name } /^%BASE%/ { getline b; if (b in c) print name }' changed.txt -)
  # shellcheck disable=SC2086  # intentional word splitting: one arg per package
  [ -z "$old" ] || repo-remove "$R.db.tar.zst" $old
fi

new=()
if [ -z "${PRUNE:-}" ]; then
  # map pkgbase -> files via .PKGINFO (download-artifact flattens the dir when only one artifact exists)
  declare -A byb=()
  while IFS= read -r -d '' f; do
    pb=$(bsdtar -xOf "$f" .PKGINFO | sed -n 's/^pkgbase = //p')
    byb[$pb]+="$f"$'\n'
  done < <(find ../pkgs -name '*.pkg.tar.zst' -print0 2>/dev/null)
  while read -r b v; do
    mapfile -t files < <(printf '%s' "${byb[$b]:-}")
    if (( ${#files[@]} )); then
      for f in "${files[@]}"; do
        n=$(basename "$f"); n=${n//:/.}   # GitHub asset names cannot contain ':'
        cp "$f" "$n"; sign "$n"; new+=("$n")
      done
      echo "$b $v ok" >> state.new
    else
      echo "$b $v failed $(date -u +%F)" >> state.new   # date: plan retries once per UTC day
      [ "${prev[$b]:-}" = failed ] && echo "$b $v known" >> ../failures.txt || echo "$b $v new" >> ../failures.txt
    fi
  done < <(jq -r '.[] | "\(.base) \(.ver)"' <<<"$NEED")
  (( ${#new[@]} )) && repo-add "$R.db.tar.zst" "${new[@]}"
fi
{ echo "# pkgbase arch-version-built-from ok|failed"; { grep -v "^#" state.new || true; } | sort -u; } > state.txt

sigs=(); for n in "${new[@]}"; do sigs+=("$n.sig"); done
(( ${#new[@]} )) && gh release upload "$T" --clobber "${new[@]}" "${sigs[@]}"
gh release upload "$T" --clobber state.txt
[ -f "$R.db.tar.zst" ] || { echo "no repo db yet"; exit 0; }
rm -f "$R.db" "$R.files"
cp "$R.db.tar.zst" "$R.db"; cp "$R.files.tar.zst" "$R.files"
sign "$R.db"; sign "$R.files"
gh release upload "$T" --clobber "$R.db.sig" "$R.files.sig" "$R.files"
gh release upload "$T" --clobber "$R.db"   # db last

# delete assets no longer referenced by the db
keep=$( { printf '%s\n' "$R.db" "$R.db.sig" "$R.files" "$R.files.sig" state.txt
          tar -xOf "$R.db" --wildcards '*/desc' | awk '/^%FILENAME%/{getline f; print f; print f ".sig"}'; } | sort -u)
gh release view "$T" --json assets -q '.assets[].name' | sort | comm -23 - <(echo "$keep") |
  while read -r a; do gh release delete-asset "$T" "$a" -y; done
