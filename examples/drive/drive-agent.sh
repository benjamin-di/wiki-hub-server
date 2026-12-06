#!/bin/sh
# Wiki Hub drive account agent for Samba (POSIX sh; BusyBox compatible).
#
# Applies the application's desired accounts from accounts.tsv in the shared
# control directory: person groups with their device users, and hosted
# workspace runtime groups with their session users. It imports one-time
# passwords, disables or removes accounts and reports accounts and live
# sessions by numeric identity. Wiki content and its permissions are owned by
# the application; this agent never reads or changes them.
set -u
CONTRACT=drive-agent/3
CONTROL=${WIKI_DRIVE_CONTROL:-/drive-control}
# Write reports only where the application cannot create links: a root-owned directory.
OBSERVED=${WIKI_DRIVE_OBSERVED_DIR:-$CONTROL}
SMB_CONF=${WIKI_DRIVE_SMB_CONF:-/etc/samba/smb.conf}
INTERVAL=${WIKI_DRIVE_INTERVAL:-2}
PASSWD_FILE=${WIKI_DRIVE_PASSWD_FILE:-/etc/passwd}
GROUP_FILE=${WIKI_DRIVE_GROUP_FILE:-/etc/group}
DRIVE_GROUP=wikidrive
DRIVE_GID=699999
SESSION_GROUP=wikisessions
SESSION_GID=799999
# pdbedit's raw output contains hashes; keep every intermediate private.
umask 077
log() { printf 'drive-agent: %s\n' "$*" >&2; }
AGENT_SHA=$(sha256sum < "$0" 2>/dev/null)
AGENT_SHA=${AGENT_SHA%% *}
printf '%s' "$AGENT_SHA" | grep -Eq '^[0-9a-f]{64}$' || { log "cannot hash this agent script"; exit 1; }
WORK=$(mktemp -d "${TMPDIR:-/tmp}/drive-agent.XXXXXX") || exit 1
trap 'rm -rf "$WORK"' EXIT
APPLIED=-1

group_gid() { awk -F: -v n="$1" '$1 == n { print $3 }' "$GROUP_FILE"; }
group_name() { awk -F: -v g="$1" '$3 == g { print $1; exit }' "$GROUP_FILE"; }
user_ids() { awk -F: -v n="$1" '$1 == n { print $3 ":" $4 }' "$PASSWD_FILE"; }
in_group() {
    awk -F: -v g="$2" -v u="$1" '$1 == g { n = split($4, m, ","); for (i = 1; i <= n; i++) if (m[i] == u) found = 1 }
        END { exit !found }' "$GROUP_FILE"
}

ensure_group() {
    existing=$(group_gid "$1")
    if [ -z "$existing" ]; then
        addgroup -g "$2" "$1" >/dev/null
    elif [ "$existing" != "$2" ]; then
        log "group $1 has an unexpected GID; refusing to reuse it"
        return 1
    fi
}

ensure_user() (
    account_name=$1
    account_uid=$2
    account_gid=$3
    allowed_group=$4
    refused_group=$5
    existing=$(user_ids "$account_name")
    if [ -z "$existing" ]; then
        primary=$(group_name "$account_gid")
        [ -n "$primary" ] || { log "missing primary group for $account_name"; return 1; }
        adduser -D -H -u "$account_uid" -G "$primary" -s /sbin/nologin "$account_name" >/dev/null || return 1
    elif [ "$existing" != "$account_uid:$account_gid" ]; then
        log "account $account_name has unexpected IDs; refusing to reuse it"
        return 1
    fi
    if in_group "$account_name" "$refused_group"; then
        log "account $account_name belongs to $refused_group; refusing to use it"
        return 1
    fi
    in_group "$account_name" "$allowed_group" || addgroup "$account_name" "$allowed_group" >/dev/null
)

passdb() {
    # POSIX sh has no pipefail. Parse only a successfully completed listing.
    pdbedit -s "$SMB_CONF" -L -w > "$WORK/passdb.raw" 2>/dev/null || {
        status=$?
        rm -f "$WORK/passdb.raw"
        log "could not list accounts"
        return "$status"
    }
    awk -F: '$1 ~ /^w[ds][0-9]+$/ { print $1 " " $5 }' "$WORK/passdb.raw" > "$WORK/passdb"
    status=$?
    rm -f "$WORK/passdb.raw"
    return "$status"
}
flags() { awk -v a="$1" '$1 == a { print $2 }' "$WORK/passdb"; }
sessions() {
    # Use numeric UIDs: deleting the Unix account must not hide its sessions.
    # Account numbers/UIDs are never reused, and occupy these reserved ranges.
    smbstatus -s "$SMB_CONF" -b -n > "$WORK/sessions.raw" 2>/dev/null || {
        status=$?
        log "could not list sessions"
        return "$status"
    }
    awk '$1 ~ /^[1-9][0-9]*$/ {
        account = $2
        if ($2 ~ /^[0-9]+$/ && $2 > 600000 && $2 < 699999) account = "wd" ($2 - 600000)
        if ($2 ~ /^[0-9]+$/ && $2 > 900000 && $2 < 999999) account = "ws" ($2 - 900000)
        print $1 " " account
    }' "$WORK/sessions.raw" > "$WORK/sessions"
}
kick() {
    # Samba exposes process-wide termination, not an atomic per-user session
    # close. Even a currently exclusive worker may gain another principal after
    # inspection. Never signal it; keep revocation pending until clients close
    # the target sessions. Disabling/removing the account blocks new logins.
    awk -v a="$1" '$2 == a { found = 1 } END { exit found ? 3 : 0 }' "$WORK/sessions"
    case $? in
        0) return 0 ;;
        3)
            log "could not disconnect $1 safely; shared SMB transport cannot be excluded; revocation pending"
            return 0
            ;;
    esac
    return 1
}

observe() {
    report="$OBSERVED/open-files.json"
    passdb && sessions || {
        status=$?
        rm -f "$report"
        return "$status"
    }
    temporary=$(mktemp "$OBSERVED/.observed.XXXXXX") || return 1
    # A removed account can still have a live smbd process. Include that session
    # with password=0, enabled=0; absence from passdb alone proves no disconnect.
    awk -v generation="$APPLIED" -v contract="$CONTRACT" -v agent="$AGENT_SHA" '
        FILENAME == ARGV[1] { accounts[$1] = 1; present[$1] = 1; enabled[$1] = ($2 !~ /D/); next }
        $2 ~ /^w[ds][0-9]+$/ { accounts[$2] = 1; live[$2] = 1 }
        END {
            printf "generation\t%s\n", generation
            printf "agent\t%s\t%s\n", contract, agent
            for (account in accounts)
                printf "%s\t%s\t%d\t%d\t%d\n", (account ~ /^wd/ ? "device" : "session"), account,
                    present[account], enabled[account], live[account]
        }' "$WORK/passdb" "$WORK/sessions" > "$temporary" &&
        chmod 0644 "$temporary" && mv -f "$temporary" "$OBSERVED/observed.tsv" || {
            status=$?
            rm -f "$temporary"
            return "$status"
        }
    temporary=$(mktemp "$OBSERVED/.open-files.XXXXXX") || {
        rm -f "$report"
        return 1
    }
    if smbstatus --configfile="$SMB_CONF" --numeric --locks --json > "$WORK/locks.json" 2> "$WORK/locks.err" &&
        [ ! -s "$WORK/locks.err" ] && jq -ce '
          if (.open_files | type) != "object" then error("missing lock inventory") else
            {contract:"drive-agent/3", files:[.open_files[] |
              if (.service_path | type) != "string" then error("missing share path") else . end |
              select(.service_path | test("^/shares/(views/wp|sessions/wr)[0-9]+(/|$)")) |
              (.service_path | capture("^/shares/(?:views|sessions)/(?<view>w[pr][0-9]+)(?<tail>/.*)?$")) as $share |
              if (.filename | type) != "string" or (.fileid.inode | type) != "number"
              then error("invalid drive lock") else
                {view:$share.view, inode:.fileid.inode,
                 path:(([($share.tail // "" | split("/")[]), (.filename | sub("^\\./"; "") | split("/")[])]
                         | map(select(length > 0 and . != "."))) | join("/"))}
              end | select(.path != "." and .path != "") ]}
          end' "$WORK/locks.json" > "$temporary" 2>> "$WORK/locks.err"; then
        chmod 0644 "$temporary" && mv -f "$temporary" "$report" || {
            rm -f "$temporary" "$report"
            return 1
        }
    else
        rm -f "$temporary" "$report"
        log "could not read a complete SMB open-file inventory"
    fi
}

apply() {
    desired="$CONTROL/accounts.tsv"
    ensure_group "$DRIVE_GROUP" "$DRIVE_GID" || return 1
    ensure_group "$SESSION_GROUP" "$SESSION_GID" || return 1
    if [ ! -f "$desired" ] || [ -L "$desired" ]; then
        observe
        return $?
    fi
    generation=$(awk -F'\t' '$1 == "generation" && $2 ~ /^[0-9]+$/ { print $2; exit }' "$desired")
    if [ -z "$generation" ]; then
        log "desired state has no generation; leaving accounts unchanged"
        observe
        return 1
    fi
    contract=$(awk -F'\t' '$1 == "contract" { n++; value = (NF == 2 ? $2 : "invalid") }
        END { if (n > 1) value = "invalid"; if (n) print value }' "$desired")
    case "$contract" in
        "" | drive-agent/2 | "$CONTRACT") ;;
        *)
            log "desired state uses an unsupported contract; leaving accounts unchanged"
            observe
            return 1
            ;;
    esac
    failed=0
    awk -F'\t' 'NF == 3 && $1 == "person" && $2 ~ /^[0-9]+$/ && $2 > 700000 && $2 < 800000 && $3 ~ /^wp[0-9]+$/ {
        print $2 " " $3 }' "$desired" > "$WORK/people"
    awk -F'\t' 'NF == 3 && $1 == "runtime" && $2 ~ /^[0-9]+$/ && $2 > 800000 && $2 < 899999 &&
        $3 == "wr" ($2 - 800000) { print $2 " " $3 }' "$desired" > "$WORK/runtimes"
    awk -F'\t' -v drive="$DRIVE_GROUP" -v hosted="$SESSION_GROUP" '
        FILENAME == ARGV[1] { split($0, listed, " "); runtime[listed[1]] = 1; next }
        NF == 5 && $1 == "device" && $2 ~ /^[0-9]+$/ && $2 > 600000 && $2 < 699999 && $3 ~ /^wd[0-9]+$/ &&
            $4 ~ /^[0-9]+$/ && $4 > 700000 && $4 < 800000 && ($5 == "active" || $5 == "disabled") {
            print $2 " " $3 " " $4 " " $5 " " drive " " hosted }
        NF == 5 && $1 == "session" && $2 ~ /^[0-9]+$/ && $2 > 900000 && $2 < 999999 && $3 == "ws" ($2 - 900000) &&
            ($4 in runtime) && ($5 == "active" || $5 == "disabled") {
            print $2 " " $3 " " $4 " " $5 " " hosted " " drive }' "$WORK/runtimes" "$desired" > "$WORK/accounts"
    while read -r gid name; do
        ensure_group "$name" "$gid" || failed=1
    done < "$WORK/people"
    while read -r gid name; do
        ensure_group "$name" "$gid" || failed=1
    done < "$WORK/runtimes"
    passdb || return $?
    sessions || return $?
    wanted=" "
    active=" "
    while read -r uid account gid state member other; do
        wanted="$wanted$account "
        [ "$state" = active ] && active="$active$account "
        ensure_user "$account" "$uid" "$gid" "$member" "$other" || { failed=1; continue; }
        secret="$CONTROL/secrets/$account"
        if [ -f "$secret" ] && [ ! -L "$secret" ]; then
            password=$(head -n 1 "$secret")
            if printf '%s' "$password" | grep -Eq '^[A-Za-z0-9_-]{20,128}$'; then
                if printf '%s\n%s\n' "$password" "$password" | smbpasswd -c "$SMB_CONF" -s -a "$account" >/dev/null; then
                    rm -f "$secret"
                else
                    failed=1
                fi
            else
                log "discarding a malformed one-time password for $account"
                rm -f "$secret"
            fi
            password=
            passdb || return $?
        fi
        current=$(flags "$account")
        [ -n "$current" ] || continue
        if [ "$state" = active ]; then
            case "$current" in *D*) smbpasswd -c "$SMB_CONF" -e "$account" >/dev/null || failed=1 ;; esac
        else
            case "$current" in *D*) ;; *) smbpasswd -c "$SMB_CONF" -d "$account" >/dev/null || failed=1 ;; esac
            kick "$account" || failed=1
        fi
    done < "$WORK/accounts"
    # Remove every account the application no longer lists. Deleting before
    # disconnecting prevents a reconnect between the two steps.
    awk '{ print $1 }' "$WORK/passdb" > "$WORK/accounts.raw" || return $?
    awk -F: '$1 ~ /^w[ds][0-9]+$/ { print $1 }' "$PASSWD_FILE" >> "$WORK/accounts.raw" || return $?
    sort -u "$WORK/accounts.raw" > "$WORK/accounts" || return $?
    while read -r account; do
        case "$wanted" in *" $account "*) continue ;; esac
        if [ -n "$(flags "$account")" ]; then
            pdbedit -s "$SMB_CONF" -x -u "$account" >/dev/null 2>&1 || {
                log "could not remove $account"; failed=1; continue;
            }
        fi
        kick "$account" || failed=1
        [ -z "$(user_ids "$account")" ] || deluser "$account" >/dev/null 2>&1 || failed=1
    done < "$WORK/accounts"
    # An account may have connected after the first snapshot: end every session
    # that does not belong to an active, listed account.
    sessions || return $?
    awk '$2 ~ /^w[ds][0-9]+$/ { print $2 }' "$WORK/sessions" > "$WORK/accounts.raw" || return $?
    sort -u "$WORK/accounts.raw" > "$WORK/accounts" || return $?
    while read -r account; do
        case "$active" in *" $account "*) ;; *) kick "$account" || failed=1 ;; esac
    done < "$WORK/accounts"
    cat "$WORK/people" "$WORK/runtimes" > "$WORK/listed" || return $?
    awk -F: '$1 ~ /^w[pr][0-9]+$/ { print $1 }' "$GROUP_FILE" > "$WORK/groups" || return $?
    while read -r name; do
        awk -v n="$name" '$2 == n { found = 1 } END { exit !found }' "$WORK/listed" ||
            delgroup "$name" >/dev/null 2>&1 || failed=1
    done < "$WORK/groups"
    [ "$failed" = 0 ] && APPLIED=$generation
    observe || return $?
    return "$failed"
}

case "${1:-loop}" in
    once) apply ;;
    loop)
        while :; do
            apply || log "some accounts could not be applied; retrying"
            sleep "$INTERVAL"
        done
        ;;
    *) echo "usage: drive-agent.sh [once|loop]" >&2; exit 2 ;;
esac
