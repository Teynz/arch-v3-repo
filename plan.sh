#!/bin/bash
# CI: plan builds, prunes, and signed state updates.
# - Queries Arch core/extra sync dbs and all 4 CachyOS repo dbs
#   (cachyos-v3, cachyos-core-v3, cachyos-extra-v3, cachyos).
# - Fails closed (non-zero exit) if any Arch or CachyOS db cannot be fetched/parsed
#   or yields 0 packages, or if state.txt fetch returns an unexpected HTTP error.
# - Rule 1: never builds a pkgbase if any CachyOS repo ships any of its pkgnames;
#   prunes and drops any such pkgbase if previously published or failed.
# - Rule 3: keeps an outdated ok build published while now - outdated_since <= 7d
#   (recording outdated_since on first divergence, never resetting on later Arch bumps);
#   prunes once > 7d, dropped from packages.txt, gone from Arch, or shipped by CachyOS.
# - Failure timeout: skips pkgbases in active timeout (NOW < timeout_until) and prunes
#   any lingering ok entry until the timeout expires.
# - Checked marker: ok entries without the trailing 'checked' marker are scheduled for
#   a one-time rebuild (keeping the old build served until replaced).
set -euo pipefail

ARCH_SYNC_DIR=${ARCH_SYNC_DIR:-/var/lib/pacman/sync}
PACKAGES_FILE=${PACKAGES_FILE:-packages.txt}
RETRY=${RETRY:-}
NOW=${NOW:-$(date -u +%s)}
TODAY=${TODAY:-$(date -u -d "@$NOW" +%F)}
MAX_LAG_SECONDS=${MAX_LAG_SECONDS:-604800}      # 7 days
HEARTBEAT_SECONDS=${HEARTBEAT_SECONDS:-86400}   # refresh signed state.txt daily
GITHUB_OUTPUT=${GITHUB_OUTPUT:-/dev/stdout}

[[ $NOW =~ ^[0-9]+$ ]] || { echo "ERROR: invalid NOW '$NOW'" >&2; exit 1; }
[[ $TODAY =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || { echo "ERROR: invalid TODAY '$TODAY'" >&2; exit 1; }

if [ -z "${SKIP_PACMAN_INSTALL:-}" ]; then
  pacman -Syu --noconfirm --needed jq
fi

tmpdir=$(mktemp -d)
trap 'rm -rf "$tmpdir"' EXIT

extract_descs() {
  local db=$1
  [ -s "$db" ] || { echo "ERROR: missing or empty db: $db" >&2; return 1; }
  if command -v bsdtar >/dev/null 2>&1; then
    bsdtar -xOf "$db" '*/desc'
  else
    tar -xOf "$db" --wildcards '*/desc'
  fi
}

# 1. Arch core/extra sync dbs (never testing): canonical version + all pkgnames per pkgbase.
for r in core extra; do
  extract_descs "$ARCH_SYNC_DIR/$r.db" > "$tmpdir/arch-$r.desc"
  [ -s "$tmpdir/arch-$r.desc" ] || { echo "ERROR: Arch $r.db yielded no desc entries" >&2; exit 1; }
done

awk '
  function fail(msg) {
    print "ERROR: " msg > "/dev/stderr"
    err = 1
    exit 2
  }
  function record(n, b, v) {
    if (n == "" || v == "") return
    if (b == "") b = n
    if (n !~ /^[A-Za-z0-9@_+][A-Za-z0-9@._+-]*$/) fail("unsafe Arch pkgname: " n)
    if (b !~ /^[A-Za-z0-9@_+][A-Za-z0-9@._+-]*$/) fail("unsafe Arch pkgbase: " b)
    if (v !~ /^[A-Za-z0-9._+~:@-]+$/) fail("unsafe Arch pkgver: " v)
    bases[b] = 1
    if (!((b SUBSEP n) in seen_name)) {
      seen_name[b SUBSEP n] = 1
      nlist[b] = (nlist[b] == "" ? n : nlist[b] " " n)
      pvlist[b] = (pvlist[b] == "" ? n "=" v : pvlist[b] " " n "=" v)
    }
    if (!((b SUBSEP v) in seen_ver)) {
      seen_ver[b SUBSEP v] = 1
      vlist[b] = (vlist[b] == "" ? v : vlist[b] " " v)
    }
    vcount[b SUBSEP v]++
    if (n == b && !(b in exact)) exact[b] = v
  }
  function flush() {
    record(name, base, ver)
    name = ""; base = ""; ver = ""; key = ""
  }
  /^%FILENAME%$/ { flush(); key = ""; next }
  /^%NAME%$/ { if (name != "") flush(); key = "NAME"; next }
  /^%BASE%$/ { if (base != "") flush(); key = "BASE"; next }
  /^%VERSION%$/ { if (ver != "") flush(); key = "VERSION"; next }
  /^%.*%$/ || NF == 0 { key = ""; next }
  {
    if (key == "NAME" && name == "") name = $0
    else if (key == "BASE" && base == "") base = $0
    else if (key == "VERSION" && ver == "") ver = $0
    key = ""
  }
  END {
    if (err) exit 2
    flush()
    for (b in bases) {
      if (b in exact) {
        chosen = exact[b]
      } else {
        cnt = split(vlist[b], vs, " ")
        chosen = ""; best = -1
        for (i = 1; i <= cnt; i++) {
          v = vs[i]; c = vcount[b SUBSEP v]
          if (c > best || (c == best && (chosen == "" || v < chosen))) {
            best = c; chosen = v
          }
        }
      }
      print b "\t" chosen "\t" nlist[b] "\t" pvlist[b]
    }
  }
' "$tmpdir/arch-core.desc" "$tmpdir/arch-extra.desc" > "$tmpdir/arch.tsv"

declare -A arch=() arch_names=() arch_pkgvers=()
while IFS=$'\t' read -r b v ns pvs; do
  [ -n "$b" ] || continue
  arch[$b]=$v
  arch_names[$b]=$ns
  arch_pkgvers[$b]=$pvs
done < "$tmpdir/arch.tsv"
(( ${#arch[@]} > 0 )) || { echo "ERROR: Arch dbs yielded 0 packages" >&2; exit 1; }

# 2. All 4 CachyOS repo dbs: fail closed if any cannot be fetched, parsed, or is empty.
CACHY_REPOS=(
  "cachyos-v3:x86_64_v3"
  "cachyos-core-v3:x86_64_v3"
  "cachyos-extra-v3:x86_64_v3"
  "cachyos:x86_64"
)
CACHY_MIRRORS=(
  "https://cdn77.cachyos.org/repo"
  "https://mirror.cachyos.org/repo"
)

declare -A cachy=()
for spec in "${CACHY_REPOS[@]}"; do
  repo=${spec%%:*}
  archdir=${spec#*:}
  if [ -n "${CACHY_DB_DIR:-}" ]; then
    db="$CACHY_DB_DIR/$repo.db"
    extract_descs "$db" > "$tmpdir/cachy-$repo.desc"
  else
    db="$tmpdir/$repo.db"
    ok_dl=0
    for mirror in "${CACHY_MIRRORS[@]}"; do
      if curl -fsSL --max-time 60 --retry 2 --retry-delay 5 -o "$db" "$mirror/$archdir/$repo/$repo.db" \
         && extract_descs "$db" > "$tmpdir/cachy-$repo.desc"; then
        ok_dl=1
        break
      fi
    done
    (( ok_dl == 1 )) || { echo "ERROR: failed to download/parse CachyOS db $repo (failing closed)" >&2; exit 1; }
  fi
  cnt=0
  while IFS= read -r n; do
    [ -n "$n" ] || continue
    [[ $n =~ ^[A-Za-z0-9@_+][A-Za-z0-9@._+-]*$ ]] || { echo "ERROR: unsafe CachyOS pkgname '$n' in $repo" >&2; exit 1; }
    cachy[$n]=1
    cnt=$((cnt + 1))
  done < <(awk '
    /^%NAME%$/ { key = 1; next }
    /^%.*%$/ || NF == 0 { key = 0; next }
    key { print $0; key = 0 }
  ' "$tmpdir/cachy-$repo.desc")
  (( cnt > 0 )) || { echo "ERROR: CachyOS db $repo yielded 0 packages (failing closed)" >&2; exit 1; }
done

# 3. Current state.txt: 404 = no state yet; any other error aborts (never treat outage as empty).
state_file="$tmpdir/state.txt"
state_existed=0
if [ -n "${STATE_FILE:-}" ]; then
  if [ -f "$STATE_FILE" ]; then
    cp -- "$STATE_FILE" "$state_file"
    state_existed=1
  else
    : > "$state_file"
  fi
else
  code=$(curl -sSL --max-time 60 --retry 2 --retry-delay 5 -o "$state_file" -w '%{http_code}' "https://github.com/$GITHUB_REPOSITORY/releases/download/repo/state.txt")
  case $code in
    200) state_existed=1 ;;
    404) : > "$state_file" ;;
    *) echo "ERROR: state.txt download failed: HTTP $code" >&2; exit 1 ;;
  esac
fi

declare -A ok=() outdated=() checked=() failed=() fdate=() timeout_until=() seen_timeout=()
state_generated=""
grace_expired=0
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
    deadline=${BASH_REMATCH[2]}
    if (( NOW >= deadline )); then
      grace_expired=1
    fi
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
    timeout_until[$tb]=$(( 10#${BASH_REMATCH[4]} ))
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
    ok[$b]=$v
    if [ -n "${m:-}" ]; then
      [[ $d =~ ^[0-9]+$ ]] || { echo "ERROR: invalid outdated timestamp '$d' in state.txt" >&2; exit 1; }
      [ "$m" = checked ] || { echo "ERROR: invalid ok marker '$m' in state.txt" >&2; exit 1; }
      outdated[$b]=$d
      checked[$b]=1
    elif [ -n "${d:-}" ]; then
      if [ "$d" = checked ]; then
        checked[$b]=1
      elif [[ $d =~ ^[0-9]+$ ]]; then
        outdated[$b]=$d
      else
        echo "ERROR: invalid outdated timestamp or marker '$d' in state.txt" >&2; exit 1
      fi
    fi
  elif [ "$s" = failed ]; then
    if [ -n "${m:-}" ]; then
      echo "ERROR: malformed state.txt line: $line" >&2; exit 1
    fi
    failed[$b]=$v
    if [ -n "${d:-}" ]; then
      [[ $d =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || { echo "ERROR: invalid failed date '$d' in state.txt" >&2; exit 1; }
    fi
    fdate[$b]=${d:-}
  else
    echo "ERROR: invalid status '$s' in state.txt" >&2; exit 1
  fi
done < "$state_file"

# 4. Plan rebuilds, prunes, drops, and outdated_since updates.
[ -f "$PACKAGES_FILE" ] || { echo "ERROR: missing $PACKAGES_FILE" >&2; exit 1; }
declare -A want_map=()
want=()
while IFS= read -r b; do
  [ -n "$b" ] || continue
  [[ $b =~ ^[A-Za-z0-9@_][A-Za-z0-9@._+-]*$ ]] || { echo "ERROR: unsafe pkgbase '$b' in $PACKAGES_FILE" >&2; exit 1; }
  want_map[$b]=1
  want+=("$b")
done < <(grep -Ev '^[[:space:]]*(#|$)' "$PACKAGES_FILE" | sort -u || true)

in_cachy() {
  local b=$1 n
  local -a ns=()
  read -ra ns <<<"${arch_names[$b]:-}"
  for n in "${ns[@]}"; do
    if [ -n "${cachy[$n]:-}" ]; then
      return 0
    fi
  done
  return 1
}

need=()
need_pkg_lines=()
stale=()
drop=()
declare -A new_outdated=()
outdated_changed=0

if (( ${#want[@]} )); then
for b in "${want[@]}"; do
  v=${arch[$b]:-}
  if [ -z "$v" ]; then
    echo "::warning::$b not in Arch core/extra"
    if [ -n "${ok[$b]:-}" ]; then stale+=("$b"); fi
    if [ -n "${ok[$b]:-}" ] || [ -n "${failed[$b]:-}" ] || [ -n "${seen_timeout[$b]:-}" ]; then
      drop+=("$b")
    fi
    continue
  fi

  if in_cachy "$b"; then
    echo "skip $b (shipped by CachyOS)"
    if [ -n "${ok[$b]:-}" ]; then stale+=("$b"); fi
    if [ -n "${ok[$b]:-}" ] || [ -n "${failed[$b]:-}" ] || [ -n "${seen_timeout[$b]:-}" ]; then
      drop+=("$b")
    fi
    continue
  fi

  t_until=${timeout_until[$b]:-0}
  if (( t_until > NOW )); then
    echo "skip $b (in failure timeout until $t_until)"
    if [ -n "${ok[$b]:-}" ]; then stale+=("$b"); fi
    continue
  fi

  if [ "${ok[$b]:-}" = "$v" ]; then
    if [ -n "${outdated[$b]:-}" ]; then outdated_changed=1; fi
    if [ -n "${checked[$b]:-}" ]; then
      continue
    fi
  elif [ -n "${ok[$b]:-}" ]; then
    since=${outdated[$b]:-}
    if [ -z "$since" ] || (( since > NOW )); then
      since=$NOW
      outdated_changed=1
    fi
    age=$(( NOW - since ))
    if (( age > MAX_LAG_SECONDS )); then
      echo "prune $b (lag ${age}s > ${MAX_LAG_SECONDS}s)"
      stale+=("$b")
    else
      new_outdated[$b]=$since
    fi
  fi

  if [ "${failed[$b]:-}" = "$v" ] && [ -z "$RETRY" ] && [ "${fdate[$b]:-}" = "$TODAY" ] && (( t_until == 0 )); then
    echo "skip $b $v (failed today)"
    continue
  fi

  [[ $v =~ ^([0-9]+:)?[A-Za-z0-9._+~]+-[0-9]+(\.[0-9]+)?$ ]] || { echo "ERROR: unsupported Arch pkgver '$v' for $b" >&2; exit 1; }
  read -ra pvs <<<"${arch_pkgvers[$b]:-}"
  (( ${#pvs[@]} > 0 )) || { echo "ERROR: no Arch subpackages recorded for $b" >&2; exit 1; }
  for pv_pair in "${pvs[@]}"; do
    pn=${pv_pair%%=*}
    pv=${pv_pair#*=}
    [[ $pv =~ ^([0-9]+:)?[A-Za-z0-9._+~]+-[0-9]+(\.[0-9]+)?$ ]] || { echo "ERROR: unsupported Arch pkgver '$pv' for $b/$pn" >&2; exit 1; }
    need_pkg_lines+=("$b"$'\t'"$pn"$'\t'"$pv")
  done
  need+=("$(jq -nc --arg b "$b" --arg v "$v" '{base:$b, ver:$v, tag:($v | gsub(":"; "-"))}')")
done
fi

for b in "${!ok[@]}"; do
  if [ -z "${want_map[$b]:-}" ]; then
    stale+=("$b")
    drop+=("$b")
  fi
done
for b in "${!failed[@]}"; do
  if [ -z "${want_map[$b]:-}" ]; then
    drop+=("$b")
  fi
done
for b in "${!seen_timeout[@]}"; do
  if [ -z "${want_map[$b]:-}" ]; then
    drop+=("$b")
  fi
done

heartbeat_due=0
if (( state_existed == 1 )); then
  if [ -z "$state_generated" ] || (( NOW - state_generated >= HEARTBEAT_SECONDS )); then
    heartbeat_due=1
  fi
fi

sync_state=false
if (( ${#stale[@]} > 0 || ${#drop[@]} > 0 || outdated_changed == 1 || grace_expired == 1 || heartbeat_due == 1 )); then
  sync_state=true
fi

if (( ${#need[@]} )); then
  need_json=$(printf '%s\n' "${need[@]}" | jq -sc .)
else
  need_json='[]'
fi

if (( ${#need_pkg_lines[@]} )); then
  need_pkgs_json=$(printf '%s\n' "${need_pkg_lines[@]}" | sort | jq -Rsc 'reduce (split("\n")[] | select(length > 0) | split("\t")) as $r ({}; .[$r[0]][$r[1]] = $r[2])')
else
  need_pkgs_json='{}'
fi

if (( ${#stale[@]} )); then
  stale_json=$(printf '%s\n' "${stale[@]}" | jq -Rsc 'split("\n") | map(select(length > 0)) | unique')
else
  stale_json='[]'
fi

if (( ${#drop[@]} )); then
  drop_json=$(printf '%s\n' "${drop[@]}" | jq -Rsc 'split("\n") | map(select(length > 0)) | unique')
else
  drop_json='[]'
fi

if (( ${#new_outdated[@]} )); then
  outdated_json=$(
    for b in "${!new_outdated[@]}"; do
      printf '%s\t%s\n' "$b" "${new_outdated[$b]}"
    done | sort | jq -Rsc 'split("\n") | map(select(length > 0) | split("\t") | {key: .[0], value: (.[1] | tonumber)}) | from_entries'
  )
else
  outdated_json='{}'
fi

{
  echo "need=$need_json"
  echo "need_pkgs=$need_pkgs_json"
  echo "stale=$stale_json"
  echo "drop=$drop_json"
  echo "outdated=$outdated_json"
  echo "sync_state=$sync_state"
} >> "$GITHUB_OUTPUT"
