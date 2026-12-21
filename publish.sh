#!/bin/bash
# CI: update the pacman repo stored as assets of the GitHub release "repo".
# state.txt (signed with state.txt.sig):
#   # generated <utc-epoch>
#   # grace <asset> <delete-after-utc-epoch>
#   # timeout <pkgbase> <streak> <rounds> <until-utc-epoch>
#   <pkgbase> <arch-version> ok [<outdated-since-utc-epoch>] [checked]
#   <pkgbase> <arch-version> failed <YYYY-MM-DD>
# 1. PRUNE=1: removes pkgbases in $STALE from db + ok state, removes $DROP from all state,
#    persists $OUTDATED timestamps, refreshes signed state.txt, and deletes expired grace assets.
# 2. Publish (PRUNE empty): adds verified builds from ../pkgs/pkg-<base>/ (replacing old subpackages
#    of each succeeded pkgbase); failed builds keep any still-valid (<= 7d) ok build intact until
#    FAIL_TIMEOUT_DAYS (default 3) consecutive UTC failure days trigger a failure timeout (1 week
#    first round, 3 weeks every further round), removing the pkgbase from db/files immediately;
#    never uploads a pkgbase in active timeout; a successful build resets failure/timeout counters.
# Upload order: packages + signatures, then files + sig, then db + sig, then state + sig;
# replaced/removed package assets are retained for GRACE_SECONDS (default 24h) before deletion.
set -euo pipefail
R=arch-v3 T=repo
NOW=${NOW:-$(date -u +%s)}
TODAY=${TODAY:-$(date -u -d "@$NOW" +%F)}
GRACE_SECONDS=${GRACE_SECONDS:-86400}
FAIL_TIMEOUT_DAYS=${FAIL_TIMEOUT_DAYS:-3}
TIMEOUT_FIRST_SECONDS=${TIMEOUT_FIRST_SECONDS:-604800}      # 1 week
TIMEOUT_REPEAT_SECONDS=${TIMEOUT_REPEAT_SECONDS:-1814400}   # 3 weeks
STALE=${STALE:-[]}
DROP=${DROP:-[]}
NEED=${NEED:-[]}
[ -n "${NEED_PKGS:-}" ] || NEED_PKGS='{}'
BUILDOPTS_FILE=${BUILDOPTS_FILE:-$PWD/buildopts.conf}
[[ $BUILDOPTS_FILE == /* ]] || BUILDOPTS_FILE=$PWD/$BUILDOPTS_FILE

[[ $NOW =~ ^[0-9]+$ ]] || { echo "ERROR: invalid NOW '$NOW'" >&2; exit 1; }
[[ $TODAY =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || { echo "ERROR: invalid TODAY '$TODAY'" >&2; exit 1; }
today_epoch=$(date -u -d "$TODAY" +%s) || { echo "ERROR: invalid TODAY date '$TODAY'" >&2; exit 1; }
YESTERDAY=$(date -u -d "@$(( today_epoch - 86400 ))" +%F)
[[ $FAIL_TIMEOUT_DAYS =~ ^[1-9][0-9]*$ ]] || { echo "ERROR: invalid FAIL_TIMEOUT_DAYS '$FAIL_TIMEOUT_DAYS'" >&2; exit 1; }
[[ $TIMEOUT_FIRST_SECONDS =~ ^[1-9][0-9]*$ ]] || { echo "ERROR: invalid TIMEOUT_FIRST_SECONDS '$TIMEOUT_FIRST_SECONDS'" >&2; exit 1; }
[[ $TIMEOUT_REPEAT_SECONDS =~ ^[1-9][0-9]*$ ]] || { echo "ERROR: invalid TIMEOUT_REPEAT_SECONDS '$TIMEOUT_REPEAT_SECONDS'" >&2; exit 1; }

if [ -z "${SKIP_PACMAN_INSTALL:-}" ]; then
  pacman -Syu --noconfirm --needed github-cli jq
fi
gh() { command gh "$@" -R "$GITHUB_REPOSITORY"; }

printf '%s\n' "$GPG_PRIVATE_KEY" | gpg --batch --import
KEY=$(gpg --list-secret-keys --with-colons | awk -F: '/^fpr/{print $10; exit}')
[ -n "$KEY" ] || { echo "ERROR: no secret GPG key imported" >&2; exit 1; }
sign() { gpg --batch --yes -u "$KEY" --detach-sign -- "$1"; }
verify_sig() { gpg --batch --verify -- "$1" "$2"; }

v3_version() {
  local av=$1 prefix rel
  [[ $av == *-* ]] || return 1
  prefix=${av%-*}
  rel=${av##*-}
  if [[ $rel =~ ^([0-9]+)\.([0-9]+)$ ]]; then
    printf '%s-%s.%d\n' "$prefix" "${BASH_REMATCH[1]}" "$(( 10#${BASH_REMATCH[2]} + 1 ))"
  elif [[ $rel =~ ^[0-9]+$ ]]; then
    printf '%s-%s.0\n' "$prefix" "$rel"
  else
    return 1
  fi
}

db_descs() {
  local db=$1 entries
  if command -v bsdtar >/dev/null 2>&1; then
    entries=$(bsdtar -tf "$db") || return 1
    grep -q '/desc$' <<<"$entries" || return 0
    bsdtar -xOf "$db" '*/desc'
  else
    entries=$(tar -tf "$db") || return 1
    grep -q '/desc$' <<<"$entries" || return 0
    tar -xOf "$db" --wildcards '*/desc'
  fi
}

list_pkg_members() {
  if command -v bsdtar >/dev/null 2>&1; then
    bsdtar -tf "$1"
  else
    tar -tf "$1"
  fi
}

extract_pkginfo() {
  if command -v bsdtar >/dev/null 2>&1; then
    bsdtar -xOf "$1" .PKGINFO
  else
    tar -xOf "$1" .PKGINFO
  fi
}

extract_buildinfo() {
  if command -v bsdtar >/dev/null 2>&1; then
    bsdtar -xOf "$1" .BUILDINFO
  else
    tar -xOf "$1" .BUILDINFO
  fi
}

db_names_for_bases() {
  local db=$1 bases_file=$2
  [ -s "$bases_file" ] || return 0
  db_descs "$db" | awk '
    FILENAME == ARGV[1] { want[$1] = 1; next }
    function flush() {
      if (name != "") {
        if (base == "") base = name
        if (base in want) print name
      }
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
  ' "$bases_file" -
}

gh release view "$T" >/dev/null 2>&1 ||
  gh release create "$T" --title "pacman repo" --notes "Package assets; see README. Use as pacman Server URL."

mkdir -p repo && cd repo
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
assets=$(gh release view "$T" --json assets -q '.assets[].name')   # fails -> abort
fetch() {   # 0 = downloaded, 1 = asset absent, download error = abort
  grep -qxF -- "$1" <<<"$assets" || return 1
  gh release download "$T" -p "$1" || { echo "download of $1 failed" >&2; exit 1; }
}

if fetch state.txt; then
  if fetch state.txt.sig; then
    verify_sig state.txt.sig state.txt || { echo "ERROR: state.txt signature invalid" >&2; exit 1; }
  elif grep -Eq '^#[[:space:]]+(generated|grace|timeout)([[:space:]]|$)|[[:space:]]ok[[:space:]]+([0-9]+|checked)([[:space:]]|$)' state.txt; then
    echo "ERROR: missing state.txt.sig for signed-format state.txt" >&2; exit 1
  fi
else
  : > state.txt
fi

declare -A prev_ok=() prev_outdated=() prev_checked=() prev_fail=() prev_fdate=() had_fail=() grace=()
declare -A prev_streak=() prev_rounds=() prev_until=() seen_timeout=()
state_generated=""
while IFS= read -r line || [ -n "$line" ]; do
  [ -n "$line" ] || continue
  if [[ $line =~ ^#\ generated\ ([0-9]+)$ ]]; then
    if [ -n "$state_generated" ]; then
      echo "ERROR: duplicate generated line in state.txt" >&2; exit 1
    fi
    state_generated=${BASH_REMATCH[1]}
    continue
  fi
  if [[ $line == '# generated' || $line == '# generated '* ]]; then
    echo "ERROR: malformed generated line in state.txt: $line" >&2; exit 1
  fi
  if [[ $line =~ ^#\ grace\ ([A-Za-z0-9@_+][A-Za-z0-9@._+~:-]*)\ ([0-9]+)$ ]]; then
    grace[${BASH_REMATCH[1]}]=${BASH_REMATCH[2]}
    continue
  fi
  if [[ $line == '# grace' || $line == '# grace '* ]]; then
    echo "ERROR: malformed grace line in state.txt: $line" >&2; exit 1
  fi
  if [[ $line =~ ^#\ timeout\ ([A-Za-z0-9@_][A-Za-z0-9@._+-]*)\ ([0-9]+)\ ([0-9]+)\ ([0-9]+)$ ]]; then
    tb=${BASH_REMATCH[1]}
    if [ -n "${seen_timeout[$tb]:-}" ]; then
      echo "ERROR: duplicate timeout line for '$tb' in state.txt" >&2; exit 1
    fi
    seen_timeout[$tb]=1
    prev_streak[$tb]=$(( 10#${BASH_REMATCH[2]} ))
    prev_rounds[$tb]=$(( 10#${BASH_REMATCH[3]} ))
    prev_until[$tb]=$(( 10#${BASH_REMATCH[4]} ))
    continue
  fi
  if [[ $line == '# timeout' || $line == '# timeout '* ]]; then
    echo "ERROR: malformed timeout line in state.txt: $line" >&2; exit 1
  fi
  [[ $line == \#* ]] && continue
  read -r b v s d m extra <<<"$line"
  if [ -z "${b:-}" ] || [ -z "${v:-}" ] || [ -z "${s:-}" ] || [ -n "${extra:-}" ]; then
    echo "ERROR: malformed state.txt line: $line" >&2; exit 1
  fi
  [[ $b =~ ^[A-Za-z0-9@_][A-Za-z0-9@._+-]*$ ]] || { echo "ERROR: unsafe pkgbase '$b' in state.txt" >&2; exit 1; }
  [[ $v =~ ^[A-Za-z0-9._+~:@-]+$ ]] || { echo "ERROR: unsafe pkgver '$v' in state.txt" >&2; exit 1; }
  if [ "$s" = ok ]; then
    prev_ok[$b]=$v
    if [ -n "${m:-}" ]; then
      [[ $d =~ ^[0-9]+$ ]] || { echo "ERROR: invalid outdated timestamp '$d' in state.txt" >&2; exit 1; }
      [ "$m" = checked ] || { echo "ERROR: invalid ok marker '$m' in state.txt" >&2; exit 1; }
      prev_outdated[$b]=$d
      prev_checked[$b]=1
    elif [ -n "${d:-}" ]; then
      if [ "$d" = checked ]; then
        prev_checked[$b]=1
      elif [[ $d =~ ^[0-9]+$ ]]; then
        prev_outdated[$b]=$d
      else
        echo "ERROR: invalid outdated timestamp or marker '$d' in state.txt" >&2; exit 1
      fi
    fi
  elif [ "$s" = failed ]; then
    if [ -n "${m:-}" ]; then
      echo "ERROR: malformed state.txt line: $line" >&2; exit 1
    fi
    prev_fail[$b]=$v
    if [ -n "${d:-}" ]; then
      [[ $d =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || { echo "ERROR: invalid failed date '$d' in state.txt" >&2; exit 1; }
    fi
    prev_fdate[$b]=${d:-}
    had_fail[$b]=1
  else
    echo "ERROR: invalid status '$s' in state.txt" >&2; exit 1
  fi
done < state.txt

for b in "${!prev_fail[@]}"; do
  if [ -z "${seen_timeout[$b]:-}" ]; then
    prev_streak[$b]=1
    prev_rounds[$b]=0
    prev_until[$b]=0
  fi
done

# Repo-wipe guard: .db and .files must agree, and never start empty if state.txt lists ok builds.
have_db=0; have_files=0
if fetch "$R.db"; then have_db=1; fi
if fetch "$R.files"; then have_files=1; fi
if (( have_db != have_files )); then
  echo "ERROR: inconsistent release assets ($R.db=$have_db, $R.files=$have_files); refusing to wipe repo" >&2
  exit 1
fi
if (( have_db == 0 && ${#prev_ok[@]} > 0 )); then
  echo "ERROR: state.txt lists ${#prev_ok[@]} ok builds but $R.db is missing; refusing to wipe repo" >&2
  exit 1
fi
if (( have_db == 1 )); then
  fetch "$R.db.sig" || { echo "ERROR: missing $R.db.sig" >&2; exit 1; }
  fetch "$R.files.sig" || { echo "ERROR: missing $R.files.sig" >&2; exit 1; }
  verify_sig "$R.db.sig" "$R.db" || { echo "ERROR: invalid $R.db.sig" >&2; exit 1; }
  verify_sig "$R.files.sig" "$R.files" || { echo "ERROR: invalid $R.files.sig" >&2; exit 1; }
  mv -- "$R.db" "$R.db.tar.zst"
  mv -- "$R.files" "$R.files.tar.zst"
fi

: > ../failures.txt   # "<pkgbase> <version> new|known"; workflow turns red only for "new"
db_changed=0

jq -r '.[]' <<<"$STALE" > "$tmp/stale.txt"
jq -r '.[]' <<<"$DROP" > "$tmp/drop.txt"

while IFS= read -r b || [ -n "$b" ]; do
  [ -n "$b" ] || continue
  [[ $b =~ ^[A-Za-z0-9@_][A-Za-z0-9@._+-]*$ ]] || { echo "ERROR: unsafe STALE pkgbase '$b'" >&2; exit 1; }
  unset "prev_ok[$b]" "prev_outdated[$b]" "prev_checked[$b]"
done < "$tmp/stale.txt"

while IFS= read -r b || [ -n "$b" ]; do
  [ -n "$b" ] || continue
  [[ $b =~ ^[A-Za-z0-9@_][A-Za-z0-9@._+-]*$ ]] || { echo "ERROR: unsafe DROP pkgbase '$b'" >&2; exit 1; }
  unset "prev_ok[$b]" "prev_outdated[$b]" "prev_checked[$b]" "prev_fail[$b]" "prev_fdate[$b]" "prev_streak[$b]" "prev_rounds[$b]" "prev_until[$b]"
done < "$tmp/drop.txt"

for b in "${!prev_ok[@]}"; do
  t_until=${prev_until[$b]:-0}
  if (( t_until > NOW )); then
    unset "prev_ok[$b]" "prev_outdated[$b]" "prev_checked[$b]"
    printf '%s\n' "$b" >> "$tmp/stale.txt"
  fi
done

if (( have_db == 1 )) && [ -s "$tmp/stale.txt" ]; then
  db_names_for_bases "$R.db.tar.zst" "$tmp/stale.txt" > "$tmp/old_pkgs.txt"
  mapfile -t old_pkgs < "$tmp/old_pkgs.txt"
  if (( ${#old_pkgs[@]} )); then
    for pn in "${old_pkgs[@]}"; do
      [[ $pn =~ ^[A-Za-z0-9@_+][A-Za-z0-9@._+-]*$ ]] || { echo "ERROR: unsafe pkgname '$pn'" >&2; exit 1; }
    done
    repo-remove "$R.db.tar.zst" "${old_pkgs[@]}"
    db_changed=1
  fi
fi

if [ -n "${OUTDATED:-}" ]; then
  jq -r 'to_entries[] | "\(.key)\t\(.value)"' <<<"$OUTDATED" > "$tmp/outdated.tsv"
  declare -A outdated_map=()
  while IFS=$'\t' read -r b ts; do
    [ -n "$b" ] || continue
    [[ $b =~ ^[A-Za-z0-9@_][A-Za-z0-9@._+-]*$ ]] || { echo "ERROR: unsafe OUTDATED pkgbase '$b'" >&2; exit 1; }
    [[ $ts =~ ^[0-9]+$ ]] || { echo "ERROR: invalid OUTDATED timestamp '$ts' for '$b'" >&2; exit 1; }
    outdated_map[$b]=$ts
  done < "$tmp/outdated.tsv"
  for b in "${!prev_ok[@]}"; do
    if [ -n "${outdated_map[$b]:-}" ]; then
      prev_outdated[$b]=${outdated_map[$b]}
    else
      unset "prev_outdated[$b]"
    fi
  done
fi

new=()
verified_srcs=()
verified_dests=()
replaced_bases=()
declare -A seen_dest=()
if [ -z "${PRUNE:-}" ]; then
  [ -f "$BUILDOPTS_FILE" ] || { echo "ERROR: missing buildopts file '$BUILDOPTS_FILE'" >&2; exit 1; }
  declare -A nocheck_allowed=()
  while IFS= read -r bo_line || [ -n "$bo_line" ]; do
    [[ $bo_line =~ ^[[:space:]]*$ || $bo_line =~ ^[[:space:]]*# ]] && continue
    [[ $bo_line == *$'\t'* ]] || { echo "ERROR: malformed line in $BUILDOPTS_FILE: $bo_line" >&2; exit 1; }
    bo_b=${bo_line%%$'\t'*}
    bo_rest=${bo_line#*$'\t'}
    [[ $bo_b =~ ^[A-Za-z0-9@_][A-Za-z0-9@._+-]*$ ]] || { echo "ERROR: unsafe pkgbase '$bo_b' in $BUILDOPTS_FILE" >&2; exit 1; }
    if [[ $bo_rest == *$'\t'* ]]; then
      bo_tool=${bo_rest%%$'\t'*}
      bo_args=${bo_rest#*$'\t'}
    else
      bo_tool=$bo_rest
      bo_args=""
    fi
    case $bo_tool in
      meson|cmake|deps|makepkg)
        [[ $bo_args =~ [^[:space:]] ]] || { echo "ERROR: missing args for '$bo_b' ($bo_tool) in $BUILDOPTS_FILE" >&2; exit 1; }
        ;;
      nocheck)
        [[ $bo_args =~ [^[:space:]] ]] || { echo "ERROR: nocheck for '$bo_b' requires a reason in $BUILDOPTS_FILE" >&2; exit 1; }
        nocheck_allowed[$bo_b]=1
        ;;
      *)
        echo "ERROR: unknown tool '$bo_tool' in $BUILDOPTS_FILE" >&2; exit 1
        ;;
    esac
  done < "$BUILDOPTS_FILE"

  jq -r '.[] | "\(.base)\t\(.ver)"' <<<"$NEED" > "$tmp/need.tsv"
  jq -r 'to_entries[] | .key as $b | .value | to_entries[] | "\($b)\t\(.key)\t\(.value)"' <<<"$NEED_PKGS" > "$tmp/need_pkgs.tsv"
  declare -A exp_sub_ver=() exp_pkg_cnt=()
  while IFS=$'\t' read -r eb epn epv; do
    [ -n "$eb" ] || continue
    [[ $eb =~ ^[A-Za-z0-9@_][A-Za-z0-9@._+-]*$ ]] || { echo "ERROR: unsafe NEED_PKGS pkgbase '$eb'" >&2; exit 1; }
    [[ $epn =~ ^[A-Za-z0-9@_+][A-Za-z0-9@._+-]*$ ]] || { echo "ERROR: unsafe NEED_PKGS pkgname '$epn'" >&2; exit 1; }
    [[ $epv =~ ^([0-9]+:)?[A-Za-z0-9._+~]+-[0-9]+(\.[0-9]+)?$ ]] || { echo "ERROR: unsafe NEED_PKGS pkgver '$epv'" >&2; exit 1; }
    exp_sub_ver["$eb/$epn"]=$epv
    exp_pkg_cnt[$eb]=$(( ${exp_pkg_cnt[$eb]:-0} + 1 ))
  done < "$tmp/need_pkgs.tsv"

  declare -A succeeded_ver=()
  failed_lines=()
  while IFS=$'\t' read -r b v; do
    [ -n "$b" ] || continue
    [[ $b =~ ^[A-Za-z0-9@_][A-Za-z0-9@._+-]*$ ]] || { echo "ERROR: unsafe NEED pkgbase '$b'" >&2; exit 1; }
    [[ $v =~ ^([0-9]+:)?[A-Za-z0-9._+~]+-[0-9]+(\.[0-9]+)?$ ]] || { echo "ERROR: unsafe NEED pkgver '$v'" >&2; exit 1; }
    (( ${exp_pkg_cnt[$b]:-0} > 0 )) || { echo "ERROR: missing NEED_PKGS allow-list for $b" >&2; exit 1; }
    t_until=${prev_until[$b]:-0}
    if (( t_until > NOW )); then
      echo "ERROR: refusing to publish $b: in failure timeout until $t_until (now=$NOW)" >&2
      unset "prev_ok[$b]" "prev_outdated[$b]" "prev_checked[$b]"
      replaced_bases+=("$b")
      continue
    fi
    art_dir="../pkgs/pkg-$b"
    files=()
    if [ -d "$art_dir" ]; then
      while IFS= read -r -d '' f; do
        files+=("$f")
      done < <(find "$art_dir" -maxdepth 1 -type f -name '*.pkg.tar.zst' -print0 | sort -z)
    fi
    if (( ${#files[@]} )); then
      declare -A seen_pn=() base_seen_dest=()
      base_srcs=()
      base_dests=()
      base_ok=1
      for f in "${files[@]}"; do
        raw_n=$(basename -- "$f")
        if [[ ! $raw_n =~ ^[A-Za-z0-9@_+][A-Za-z0-9@._+~:-]*\.pkg\.tar\.zst$ ]]; then
          echo "ERROR: unsafe package filename '$raw_n' for $b" >&2
          base_ok=0; break
        fi
        if ! list_pkg_members "$f" > "$tmp/pkg_members"; then
          echo "ERROR: cannot list archive members of '$raw_n' for $b" >&2
          base_ok=0; break
        fi
        if ! LC_ALL=C awk '
          {
            if ($0 == ".PKGINFO") exact++
            p = $0
            while (sub(/^(\.\/|\/)/, "", p)) {}
            sub(/\/+$/, "", p)
            if (p == ".PKGINFO") norm++
          }
          END { exit !(exact == 1 && norm == 1) }
        ' "$tmp/pkg_members"; then
          echo "ERROR: artifact '$raw_n' in pkg-$b must contain exactly one .PKGINFO member" >&2
          base_ok=0; break
        fi
        if ! extract_pkginfo "$f" > "$tmp/pkginfo"; then
          echo "ERROR: cannot extract .PKGINFO from '$raw_n' for $b" >&2
          base_ok=0; break
        fi
        if ! orig_bytes=$(wc -c < "$tmp/pkginfo") \
          || ! nonul_bytes=$(LC_ALL=C tr -d '\0' < "$tmp/pkginfo" | wc -c) \
          || (( orig_bytes != nonul_bytes )); then
          echo "ERROR: NUL byte detected in .PKGINFO of '$raw_n' for $b" >&2
          base_ok=0; break
        fi
        if ! parsed_pkginfo=$(LC_ALL=C awk '
          /^[[:space:]]*(pkgbase|pkgname|pkgver)[[:space:]]*=/ {
            if ($0 ~ /\r/) { bad = 1; next }
            if ($0 ~ /^pkgbase = /) {
              c["pkgbase"]++
              v["pkgbase"] = substr($0, 11)
            } else if ($0 ~ /^pkgname = /) {
              c["pkgname"]++
              v["pkgname"] = substr($0, 11)
            } else if ($0 ~ /^pkgver = /) {
              c["pkgver"]++
              v["pkgver"] = substr($0, 10)
            } else {
              bad = 1
            }
          }
          END {
            if (bad || c["pkgbase"] != 1 || c["pkgname"] != 1 || c["pkgver"] != 1) exit 1
            if (v["pkgbase"] == "" || v["pkgname"] == "" || v["pkgver"] == "") exit 1
            if (v["pkgbase"] ~ /[[:space:]]/ || v["pkgname"] ~ /[[:space:]]/ || v["pkgver"] ~ /[[:space:]]/) exit 1
            printf "%s\t%s\t%s\n", v["pkgbase"], v["pkgname"], v["pkgver"]
          }
        ' "$tmp/pkginfo"); then
          echo "ERROR: invalid or spoofed .PKGINFO in '$raw_n' for $b" >&2
          base_ok=0; break
        fi
        if ! LC_ALL=C awk '
          {
            if ($0 == ".BUILDINFO") exact++
            p = $0
            while (sub(/^(\.\/|\/)/, "", p)) {}
            sub(/\/+$/, "", p)
            if (p == ".BUILDINFO") norm++
          }
          END { exit !(exact == 1 && norm == 1) }
        ' "$tmp/pkg_members"; then
          echo "ERROR: artifact '$raw_n' in pkg-$b must contain exactly one .BUILDINFO member" >&2
          base_ok=0; break
        fi
        if ! extract_buildinfo "$f" > "$tmp/buildinfo"; then
          echo "ERROR: cannot extract .BUILDINFO from '$raw_n' for $b" >&2
          base_ok=0; break
        fi
        if ! bi_orig_bytes=$(wc -c < "$tmp/buildinfo") \
          || ! bi_nonul_bytes=$(LC_ALL=C tr -d '\0' < "$tmp/buildinfo" | wc -c) \
          || (( bi_orig_bytes != bi_nonul_bytes )); then
          echo "ERROR: NUL byte detected in .BUILDINFO of '$raw_n' for $b" >&2
          base_ok=0; break
        fi
        if ! buildinfo_check=$(LC_ALL=C awk '
          BEGIN { seen_check = 0; seen_nocheck = 0 }
          /^[[:space:]]*buildenv[[:space:]]*=/ {
            if ($0 ~ /\r/) { bad = 1; next }
            if ($0 ~ /^buildenv = /) {
              val = substr($0, 12)
              if (val == "" || val ~ /[[:space:]]/) { bad = 1; next }
              if (val == "check") seen_check = 1
              else if (val == "!check") seen_nocheck = 1
            } else {
              bad = 1
            }
          }
          END {
            if (bad || (seen_check + seen_nocheck) != 1) exit 1
            print (seen_check ? "check" : "!check")
          }
        ' "$tmp/buildinfo"); then
          echo "ERROR: invalid or spoofed .BUILDINFO in '$raw_n' for $b" >&2
          base_ok=0; break
        fi
        if [ "$buildinfo_check" = "!check" ]; then
          if [ -z "${nocheck_allowed[$b]:-}" ]; then
            echo "ERROR: artifact '$raw_n' for $b skipped check() without nocheck entry in buildopts.conf" >&2
            base_ok=0; break
          fi
        elif [ "$buildinfo_check" != check ]; then
          echo "ERROR: unexpected .BUILDINFO check state '$buildinfo_check' in '$raw_n' for $b" >&2
          base_ok=0; break
        fi
        IFS=$'\t' read -r pb pn pv <<<"$parsed_pkginfo"
        if [ -z "$pb" ] || [ "$pb" != "$b" ]; then
          echo "ERROR: artifact '$raw_n' in pkg-$b has pkgbase='$pb' (expected '$b')" >&2
          base_ok=0; break
        fi
        if [[ ! $pn =~ ^[A-Za-z0-9@_+][A-Za-z0-9@._+-]*$ ]]; then
          echo "ERROR: unsafe pkgname '$pn' in '$raw_n'" >&2
          base_ok=0; break
        fi
        exp_arch_v=${exp_sub_ver["$b/$pn"]:-}
        if [ -z "$exp_arch_v" ]; then
          echo "ERROR: unexpected pkgname '$pn' in pkg-$b (not in Arch pkgbase '$b')" >&2
          base_ok=0; break
        fi
        if [ -n "${seen_pn[$pn]:-}" ]; then
          echo "ERROR: duplicate pkgname '$pn' in pkg-$b" >&2
          base_ok=0; break
        fi
        seen_pn[$pn]=1
        if ! exp_sub_v3=$(v3_version "$exp_arch_v"); then
          echo "ERROR: cannot compute v3_version for $pn $exp_arch_v" >&2
          base_ok=0; break
        fi
        if [ "$pv" != "$exp_sub_v3" ]; then
          echo "ERROR: artifact '$raw_n' ($pn) has pkgver='$pv' (expected '$exp_sub_v3')" >&2
          base_ok=0; break
        fi
        n=${raw_n//:/.}
        exp_prefix="${pn}-${pv//:/.}-"
        if [[ "$n" != "${exp_prefix}x86_64.pkg.tar.zst" && "$n" != "${exp_prefix}any.pkg.tar.zst" ]]; then
          echo "ERROR: artifact filename '$raw_n' does not match verified '${exp_prefix}(x86_64|any).pkg.tar.zst'" >&2
          base_ok=0; break
        fi
        if [ -n "${seen_dest[$n]:-}" ] || [ -n "${base_seen_dest[$n]:-}" ]; then
          echo "ERROR: duplicate destination filename '$n'" >&2
          base_ok=0; break
        fi
        base_seen_dest[$n]=1
        base_srcs+=("$f")
        base_dests+=("$n")
      done
      if (( base_ok == 1 )) && (( ${#seen_pn[@]} != ${exp_pkg_cnt[$b]} )); then
        echo "ERROR: pkg-$b produced ${#seen_pn[@]} subpackages, expected ${exp_pkg_cnt[$b]}" >&2
        base_ok=0
      fi
      unset seen_pn base_seen_dest
      if (( base_ok == 1 )); then
        for (( i=0; i < ${#base_srcs[@]}; i++ )); do
          seen_dest[${base_dests[$i]}]=1
          verified_srcs+=("${base_srcs[$i]}")
          verified_dests+=("${base_dests[$i]}")
        done
        replaced_bases+=("$b")
        succeeded_ver[$b]=$v
      else
        failed_lines+=("$b"$'\t'"$v"$'\t'"1")
      fi
    else
      failed_lines+=("$b"$'\t'"$v"$'\t'"0")
    fi
  done < "$tmp/need.tsv"

  # Only copy and sign verified artifacts from pkgbases that passed all checks.
  for (( i=0; i < ${#verified_srcs[@]}; i++ )); do
    cp -- "${verified_srcs[$i]}" "${verified_dests[$i]}"
    sign "${verified_dests[$i]}"
    new+=("${verified_dests[$i]}")
  done
  for b in "${!succeeded_ver[@]}"; do
    prev_ok[$b]=${succeeded_ver[$b]}
    prev_checked[$b]=1
    unset "prev_outdated[$b]" "prev_fail[$b]" "prev_fdate[$b]" "prev_streak[$b]" "prev_rounds[$b]" "prev_until[$b]"
  done
  if (( ${#failed_lines[@]} )); then
    for fl in "${failed_lines[@]}"; do
      IFS=$'\t' read -r b v force_new <<<"$fl"
      old_fdate=${prev_fdate[$b]:-}
      old_streak=${prev_streak[$b]:-0}
      old_rounds=${prev_rounds[$b]:-0}
      if (( old_streak > 0 )) && [ "$old_fdate" = "$TODAY" ]; then
        new_streak=$old_streak
      elif (( old_streak > 0 )) && [ "$old_fdate" = "$YESTERDAY" ]; then
        new_streak=$(( old_streak + 1 ))
      else
        new_streak=1
      fi
      prev_fail[$b]=$v
      prev_fdate[$b]=$TODAY
      if (( new_streak >= FAIL_TIMEOUT_DAYS )); then
        new_rounds=$(( old_rounds + 1 ))
        if (( new_rounds == 1 )); then
          dur=$TIMEOUT_FIRST_SECONDS
        else
          dur=$TIMEOUT_REPEAT_SECONDS
        fi
        prev_streak[$b]=0
        prev_rounds[$b]=$new_rounds
        prev_until[$b]=$(( NOW + dur ))
        unset "prev_ok[$b]" "prev_outdated[$b]" "prev_checked[$b]"
        replaced_bases+=("$b")
      else
        prev_streak[$b]=$new_streak
        prev_rounds[$b]=$old_rounds
        prev_until[$b]=0
      fi
      if [ "$force_new" != 1 ] && [ -n "${had_fail[$b]:-}" ]; then
        echo "$b $v known" >> ../failures.txt
      else
        echo "$b $v new" >> ../failures.txt
      fi
    done
  fi

  if (( ${#replaced_bases[@]} )) && (( have_db == 1 )); then
    printf '%s\n' "${replaced_bases[@]}" > "$tmp/replaced.txt"
    db_names_for_bases "$R.db.tar.zst" "$tmp/replaced.txt" > "$tmp/repl_pkgs.txt"
    mapfile -t repl_pkgs < "$tmp/repl_pkgs.txt"
    if (( ${#repl_pkgs[@]} )); then
      for pn in "${repl_pkgs[@]}"; do
        [[ $pn =~ ^[A-Za-z0-9@_+][A-Za-z0-9@._+-]*$ ]] || { echo "ERROR: unsafe pkgname '$pn'" >&2; exit 1; }
      done
      repo-remove "$R.db.tar.zst" "${repl_pkgs[@]}"
      db_changed=1
    fi
  fi
  if (( ${#new[@]} )); then
    repo-add "$R.db.tar.zst" "${new[@]}"
    db_changed=1
  fi
fi

# Compute referenced assets and apply GRACE_SECONDS retention to unreferenced assets.
declare -A ref=()
for meta in "$R.db" "$R.db.sig" "$R.files" "$R.files.sig" state.txt state.txt.sig; do
  ref[$meta]=1
done
if [ -f "$R.db.tar.zst" ]; then
  db_descs "$R.db.tar.zst" > "$tmp/current_descs.txt"
  while IFS= read -r fn; do
    [ -n "$fn" ] || continue
    ref[$fn]=1
    ref["$fn.sig"]=1
  done < <(awk '
    /^%FILENAME%$/ { key = 1; next }
    /^%.*%$/ || NF == 0 { key = 0; next }
    key { print $0; key = 0 }
  ' "$tmp/current_descs.txt")
fi

declare -A all_assets=()
while IFS= read -r a; do
  [ -n "$a" ] || continue
  all_assets[$a]=1
done <<<"$assets"
if (( ${#new[@]} )); then
  for n in "${new[@]}"; do
    all_assets[$n]=1
    all_assets["$n.sig"]=1
  done
fi

to_delete=()
grace_lines=()
for a in "${!all_assets[@]}"; do
  if [ -n "${ref[$a]:-}" ]; then
    continue
  fi
  deadline=${grace[$a]:-}
  if [ -z "$deadline" ]; then
    if (( GRACE_SECONDS == 0 )); then
      to_delete+=("$a")
    else
      grace_lines+=("# grace $a $(( NOW + GRACE_SECONDS ))")
    fi
  elif (( NOW >= deadline )); then
    to_delete+=("$a")
  else
    grace_lines+=("# grace $a $deadline")
  fi
done

timeout_lines=()
for b in "${!prev_streak[@]}"; do
  st=${prev_streak[$b]:-0}
  rd=${prev_rounds[$b]:-0}
  un=${prev_until[$b]:-0}
  if (( st > 0 || rd > 0 || un > 0 )); then
    timeout_lines+=("# timeout $b $st $rd $un")
  fi
done

{
  echo "# generated $NOW"
  echo "# pkgbase arch-version ok [outdated_since] [checked] | failed YYYY-MM-DD"
  if (( ${#grace_lines[@]} )); then
    printf '%s\n' "${grace_lines[@]}" | sort
  fi
  if (( ${#timeout_lines[@]} )); then
    printf '%s\n' "${timeout_lines[@]}" | sort
  fi
  {
    for b in "${!prev_ok[@]}"; do
      suffix=""
      if [ -n "${prev_outdated[$b]:-}" ]; then
        suffix+=" ${prev_outdated[$b]}"
      fi
      if [ -n "${prev_checked[$b]:-}" ]; then
        suffix+=" checked"
      fi
      printf '%s %s ok%s\n' "$b" "${prev_ok[$b]}" "$suffix"
    done
    for b in "${!prev_fail[@]}"; do
      if [ -n "${prev_fdate[$b]:-}" ]; then
        printf '%s %s failed %s\n' "$b" "${prev_fail[$b]}" "${prev_fdate[$b]}"
      else
        printf '%s %s failed\n' "$b" "${prev_fail[$b]}"
      fi
    done
  } | sort
} > state.txt
sign state.txt

sigs=()
if (( ${#new[@]} )); then
  for n in "${new[@]}"; do sigs+=("$n.sig"); done
  gh release upload "$T" --clobber "${new[@]}" "${sigs[@]}"
fi

if (( db_changed == 1 )) && [ -f "$R.db.tar.zst" ]; then
  rm -f "$R.db" "$R.db.sig" "$R.files" "$R.files.sig"
  cp -- "$R.db.tar.zst" "$R.db"
  cp -- "$R.files.tar.zst" "$R.files"
  sign "$R.db"
  sign "$R.files"
  gh release upload "$T" --clobber "$R.files" "$R.files.sig"
  gh release upload "$T" --clobber "$R.db" "$R.db.sig"
fi

gh release upload "$T" --clobber state.txt state.txt.sig   # state last: db failure never advances state

if (( ${#to_delete[@]} )); then
  printf '%s\n' "${to_delete[@]}" | sort | while IFS= read -r a; do
    gh release delete-asset "$T" "$a" -y
  done
fi
