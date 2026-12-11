#!/bin/bash
# CI: update the pacman repo stored as assets of the GitHub release "repo".
# 1. Removes all packages of the pkgbases in $CHANGED (outdated or dropped), so
#    pacman falls back to Arch immediately (run with PRUNE=1 before building).
# 2. Adds freshly built packages from ./pkgs/pkg-<base>/ and records bases from
#    $NEED that failed to build in failed.txt (plan skips that version).
# Upload order: packages + signatures first, db last, orphan assets deleted after.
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
if gh release download "$T" -p "$R.db" -p "$R.files"; then
  mv "$R.db" "$R.db.tar.zst"; mv "$R.files" "$R.files.tar.zst"
  old=$(tar -xOf "$R.db.tar.zst" --wildcards '*/desc' | awk -v want="$(jq -r '.[]' <<<"$CHANGED")" '
    BEGIN { n = split(want, a, "\n"); for (i = 1; i <= n; i++) w[a[i]] = 1 }
    /^%NAME%/ { getline name } /^%BASE%/ { getline b; if (b in w) print name }')
  # shellcheck disable=SC2086  # intentional word splitting: one arg per package
  [ -z "$old" ] || repo-remove "$R.db.tar.zst" $old
fi

new=() built=()
if [ -z "${PRUNE:-}" ]; then
  shopt -s nullglob
  for d in ../pkgs/pkg-*/; do
    built+=("$(basename "$d" | sed 's/^pkg-//')")
    for f in "$d"*.pkg.tar.zst; do
      n=$(basename "$f"); n=${n//:/.}   # GitHub asset names cannot contain ':'
      cp "$f" "$n"; sign "$n"; new+=("$n")
    done
  done
  (( ${#new[@]} )) && repo-add "$R.db.tar.zst" "${new[@]}"

  # failed.txt: "<base> <tag>" of builds that failed; drop entries rebuilt now
  gh release download "$T" -p failed.txt 2>/dev/null || touch failed.txt
  jq -r '.[] | "\(.base) \(.tag)"' <<<"$NEED" | while read -r b t; do
    grep -qx "$b" <<<"$(printf '%s\n' "${built[@]}")" || echo "$b $t"
  done >> failed.txt
  printf '%s\n' "${built[@]}" > built.txt
  awk 'NR==FNR { if ($1 != "") ok[$1] = 1; next } !($1 in ok)' built.txt failed.txt | sort -u > failed.new
  mv failed.new failed.txt
fi

[ -f "$R.db.tar.zst" ] || { echo "no repo db yet and nothing built"; exit 0; }
rm -f "$R.db" "$R.files"
cp "$R.db.tar.zst" "$R.db"; cp "$R.files.tar.zst" "$R.files"
sign "$R.db"; sign "$R.files"

sigs=(); for n in "${new[@]}"; do sigs+=("$n.sig"); done
(( ${#new[@]} )) && gh release upload "$T" --clobber "${new[@]}" "${sigs[@]}"
[ -n "${PRUNE:-}" ] || gh release upload "$T" --clobber failed.txt
gh release upload "$T" --clobber "$R.db.sig" "$R.files.sig" "$R.db" "$R.files"

# delete assets no longer referenced by the db
keep=$( { printf '%s\n' "$R.db" "$R.db.sig" "$R.files" "$R.files.sig" failed.txt
          tar -xOf "$R.db" --wildcards '*/desc' | awk '/^%FILENAME%/{getline f; print f; print f ".sig"}'; } | sort -u)
gh release view "$T" --json assets -q '.assets[].name' | sort | comm -23 - <(echo "$keep") |
  while read -r a; do gh release delete-asset "$T" "$a" -y; done
