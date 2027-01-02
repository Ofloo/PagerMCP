#!/bin/sh
# Generic pager wrapper: run a command, watch a PID, or notify directly,
# then send one PagerMCP notification with the result and exit with the
# command's exit code. The script never keeps running after the work is done.
#
# On failure it also tries to send a failure notification when the script
# itself is stopped (SIGTERM/SIGINT), aborts on bad input, or hits a script
# error, so a broken invocation does not disappear silently. SIGKILL of this
# script cannot be caught and produces no notification by definition; a
# command killed with SIGKILL is reported normally with exit code 137.
#
# Modes:
#   1) Watch an existing PID:
#        pager.sh --pid 1234 --message "done"
#   2) Run a command (foreground), then notify:
#        pager.sh --run "curl --upload-file f.iso https://share.example.com/f.iso" \
#                 --message "upload done" --job-id iso-upload
#   3) Pipe a command in on stdin:
#        echo "long-running-command" | pager.sh --message "done" --job-id job1
#   4) Send an immediate notification (no command):
#        echo "i'm done" | pager.sh --notify --job-id myjob
#        pager.sh --notify --message "i'm done"
#   5) Run a command on a remote host over ssh and encrypt the result:
#        pager.sh --fork --ssh-host hostname --ssh-user root \
#                 --run "df -h /" --gpg recipient.asc --job-id disk --message "disk"
#   6) Publish or fetch a mailbox's public key (short-lived per-mailbox cache):
#        pager.sh --gpg-publish ~/my-key.asc           # publish your key for your UUID
#        pager.sh --gpg-fetch <uuid> --gpg-out k.asc   # fetch the key for a mailbox
#        pager.sh --gpg <uuid> --run "uptime"          # fetch, encrypt, send
#
# Full documentation and examples: /sample/pager.md on the server.
#
# Options:
#   --pid <PID>            existing PID to watch
#   --run <command>        shell command to run (foreground) and report on
#   --ssh-host <host>      run --run over ssh on this host (name, IP or ssh
#                          config alias); the command is passed as one argument
#                          so no nested quoting is needed
#   --ssh-user <user>      ssh login user (-l)
#   --ssh-key <file>       ssh identity file (-i)
#   --ssh-port <n>         ssh port (-p)
#   --ssh-opt <opt>        extra ssh -o option (repeatable; BatchMode=yes default)
#   --env <KEY[=VALUE]>    set an environment variable for the command, local
#                          or remote (repeatable): KEY=VALUE sets it literally,
#                          KEY alone copies the value from pager.sh's own
#                          environment (error when unset). Later entries
#                          override earlier ones; the command inherits the rest
#                          of the environment. Requires --run (or a command on
#                          stdin), not --pid/--notify/--gpg-publish/--gpg-fetch.
#   --env-file <file>      read KEY=VALUE lines from a file for the command's
#                          environment (repeatable; blank lines and #-comments
#                          are skipped, an optional leading "export " is
#                          accepted, values are literal). Combine freely with
#                          --env; later entries win.
#   --gpg <key>            encrypt the page body (message + output) to a public
#                          key and send it as "enc" (PagerAPP chat convention):
#                          inline armored key, a key-file path, a key-id in the
#                          local keyring, or a mailbox UUID (the key cached for
#                          that UUID is fetched fresh first, see --gpg-fetch).
#                          Without --gpg the page stays plaintext. Needs only the
#                          gpg binary and the public key; no key material is
#                          needed on a remote host.
#   --gpg-publish <key>    publish a PGP public key for your mailbox UUID
#                          (--session/.pager_session). <key> is inline armored,
#                          a key-file path or a keyring key-id; only the public
#                          part is sent (a private key file is exported to its
#                          public key, never uploaded). The server caches it
#                          for KEY_TTL_DAYS (default 3 days, never longer than
#                          the message TTL) and removes it after one fetch;
#                          re-publish to renew.
#   --gpg-fetch <uuid>     fetch the public key cached for <uuid>. The server
#                          hands the key out once (GET consumes the entry); the
#                          key is cached locally per mailbox in
#                          ~/.config/pager/keys/<uuid>.asc (TOFU fingerprint)
#                          and reused while its TTL is valid. Prints the armored
#                          key on stdout, fingerprint/expiry on stderr.
#   --gpg-out <file>       with --gpg-fetch: write the fetched key to <file>
#                          instead of stdout.
#   --gpg-ttl <days>       with --gpg-publish: requested lifetime in days
#                          (the server clamps it to KEY_TTL_DAYS/MESSAGE_TTL_DAYS).
#   --force                accept a key whose fingerprint differs from the
#                          locally cached one (otherwise the key change is
#                          refused).
#   --fork                 run in the background and return immediately;
#                          the notification is sent when the job finishes
#   --notify               send one notification immediately (message from stdin/--message)
#   --timer <sec>          wait this many seconds before sending (your own alarm
#                          clock; combine with --notify, and with --fork to detach)
#   --session <uuid|file>  mailbox UUID (36 chars: 8-4-4-4-12 hex) or path to a
#                          session file (default: ./.pager_session); a malformed
#                          UUID is rejected with its length
#   --message <msg>        message to send (default: "process done")
#   --job-id <id>          JOB_ID (default: the pid or "notify")
#   --project <name>       PROJECT field (optional; omit when not set)
#   --success-status <s>   status on success (default: success)
#   --fail-status <s>      status on failure (default: failed)
#   --log <file>           redirect the command's output (default: /dev/null)
#   --tail <n>             include last N lines of output as "logs" (default: 10)
#   --success-cmd <cmd>    command whose stdout becomes "logs" (runs on success)
#   --interval <sec>       poll interval for --pid (default: 10)
#   --dry-run[=<code>]    simulate: print the notification instead of sending it;
#                          exit with <code> (default 0)
#   --verbose              echo the JSON payloads to stdout
#
# Environment:
#   PAGER_URL              server URL (default: https://pager.ofloo.io)
#   PAGER_KEY_CACHE        local per-mailbox key cache directory
#                          (default: ${XDG_CONFIG_HOME:-~/.config}/pager/keys)
#
# Exit codes:
#   --run/--pid: the exit code of the watched command (pid: 0 when it stops)
#   --notify:    0 on success, 1 if the notification could not be sent
#   --dry-run:   the configured code (default 0)
#   stopped:     143 on SIGTERM, 130 on SIGINT (after a failure notification)

SERVER_URL="${PAGER_URL:-https://pager.ofloo.io}"
SESSION=""; UUID=""; NOTIFIED=0; EXIT_REASON=""; DRY_RUN_SET=0; HELP=0

PID=""; RUN=""; MESSAGE=""; JOB_ID=""; PROJECT=""
SUCCESS_STATUS="success"; FAIL_STATUS="failed"; SUCCESS_CMD=""
LOG=""; INTERVAL=10; TAIL=10; VERBOSE=0; NOTIFY=0; DRY_RUN=""
GPG_KEY=""; SSH_HOST=""; SSH_USER=""; SSH_KEY=""; SSH_PORT=""; SSH_OPTS=""
GPG_PUBLISH=""; GPG_FETCH=""; GPG_OUT=""; GPG_TTL=""; FORCE=0
ENV_ENTRIES=""
KEY_CACHE_DIR="${PAGER_KEY_CACHE:-${XDG_CONFIG_HOME:-${HOME:-/tmp}/.config}/pager/keys}"
KEY_FILE=""; KEY_FINGERPRINT=""; KEY_UID=""; KEY_EXPIRES_AT=""; KEY_SOURCE=""

# --- command environment (--env / --env-file) --------------------------------

valid_env_name() {
    printf '%s\n' "$1" | grep -Eq '^[A-Za-z_][A-Za-z0-9_]*$'
}

# Append one KEY=VALUE entry to ENV_ENTRIES (newline-separated; values may not
# contain newlines). $2 is an optional source label for error messages.
add_env_entry() {
    entry="$1"; src="${2:-}"
    case "$entry" in
        *=*) ;;
        *) echo "pager.sh: invalid environment entry '$entry'${src:+ ($src)}: expected KEY=VALUE" >&2; return 1 ;;
    esac
    name=${entry%%=*}
    value=${entry#*=}
    if ! valid_env_name "$name"; then
        echo "pager.sh: invalid environment variable name '$name'${src:+ ($src)} (use [A-Za-z_][A-Za-z0-9_]*)" >&2
        return 1
    fi
    case "$value" in
        *'
'*) echo "pager.sh: environment value for $name${src:+ ($src)} must not contain a newline" >&2; return 1 ;;
    esac
    if [ -n "$ENV_ENTRIES" ]; then
        ENV_ENTRIES="$ENV_ENTRIES
$entry"
    else
        ENV_ENTRIES="$entry"
    fi
    return 0
}

# Handle one --env argument: KEY=VALUE, or KEY alone (copy from our environment).
add_env_spec() {
    spec="$1"
    case "$spec" in
        *=*) add_env_entry "$spec" "" || return 1 ;;
        *)
            if ! valid_env_name "$spec"; then
                echo "pager.sh: invalid environment variable name '$spec' in --env (use KEY or KEY=VALUE)" >&2
                return 1
            fi
            if ! eval "[ -n \"\${$spec+x}\" ]"; then
                echo "pager.sh: --env $spec: variable is not set in the environment (use --env $spec=VALUE)" >&2
                return 1
            fi
            eval "val=\$$spec"
            add_env_entry "$spec=$val" "" || return 1
            ;;
    esac
    return 0
}

# Load KEY=VALUE lines from an env file into ENV_ENTRIES (literal values,
# optional leading "export ", # comments and blank lines skipped).
load_env_file() {
    env_file="$1"
    if [ ! -f "$env_file" ] || [ ! -r "$env_file" ]; then
        echo "pager.sh: --env-file: cannot read $env_file" >&2
        return 1
    fi
    env_lineno=0
    while IFS= read -r env_line || [ -n "$env_line" ]; do
        env_lineno=$((env_lineno + 1))
        env_line=$(printf '%s' "$env_line" | tr -d '\r' | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
        case "$env_line" in
            ''|'#'*) continue ;;
        esac
        case "$env_line" in
            export[[:space:]]*) env_line=${env_line#export}; env_line=$(printf '%s' "$env_line" | sed -e 's/^[[:space:]]*//') ;;
        esac
        if ! add_env_entry "$env_line" "$env_file:$env_lineno"; then
            return 1
        fi
    done < "$env_file"
    return 0
}

# POSIX shell single-quoting: wrap in '...' and turn every ' into '\''.
shell_quote() {
    _sq_quoted=$(printf '%s' "$1" | sed "s/'/'\\\\''/g")
    printf "'%s'" "$_sq_quoted"
}

json_escape() {
    # JSON allows no raw control characters: tab becomes a space, CR and other
    # control bytes are stripped, newlines become spaces (as before).
    printf '%s' "$1" | tr -d '\000-\010\013\014\015\016-\037' | tr '\011' ' ' | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | tr '\n' ' '
}

json_escape_nl() {
    # Like json_escape, but keeps newlines as \n escapes (armored PGP blocks).
    printf '%s' "$1" | tr -d '\000-\010\013\014\015\016-\037' | tr '\011' ' ' \
        | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' \
        | awk 'BEGIN { ORS="" } { if (NR > 1) printf "\\n"; printf "%s", $0 }'
}

# Encrypt $1 (plaintext) to the public key in $2 (inline armored key, a key file,
# or a key-id in the local keyring). Prints the armored ciphertext to stdout and
# returns non-zero with a message on stderr on failure. No secret key is needed.
gpg_encrypt() {
    plaintext="$1"; key="$2"
    if ! command -v gpg >/dev/null 2>&1; then
        echo "pager.sh: --gpg requires the gpg binary" >&2
        return 1
    fi
    home=""
    recipient="$key"
    case "$key" in
        "-----BEGIN PGP PUBLIC KEY BLOCK-----"*)
            home=$(mktemp -d 2>/dev/null) || { echo "pager.sh: cannot create a temp GNUPGHOME" >&2; return 1; }
            chmod 700 "$home" 2>/dev/null || true
            if ! printf '%s\n' "$key" | gpg --homedir "$home" --batch --import >/dev/null 2>&1; then
                echo "pager.sh: invalid public key given to --gpg" >&2
                rm -rf "$home"
                return 1
            fi
            ;;
        *)
            if [ -f "$key" ]; then
                home=$(mktemp -d 2>/dev/null) || { echo "pager.sh: cannot create a temp GNUPGHOME" >&2; return 1; }
                chmod 700 "$home" 2>/dev/null || true
                if ! gpg --homedir "$home" --batch --import "$key" >/dev/null 2>&1; then
                    echo "pager.sh: cannot import public key from $key" >&2
                    rm -rf "$home"
                    return 1
                fi
            fi
            ;;
    esac
    if [ -n "$home" ]; then
        recipient=$(gpg --homedir "$home" --batch --with-colons --list-keys 2>/dev/null | awk -F: '$1 == "pub" { print $5; exit }')
        if [ -z "$recipient" ]; then
            echo "pager.sh: no usable public key in $key" >&2
            rm -rf "$home"
            return 1
        fi
        out=$(printf '%s' "$plaintext" | gpg --homedir "$home" --batch --yes --armor --encrypt --trust-model always --recipient "$recipient" 2>/dev/null)
        rc=$?
        if command -v gpgconf >/dev/null 2>&1; then
            gpgconf --homedir "$home" --kill gpg-agent >/dev/null 2>&1 || true
        fi
        rm -rf "$home"
    else
        out=$(printf '%s' "$plaintext" | gpg --batch --yes --armor --encrypt --trust-model always --recipient "$recipient" 2>/dev/null)
        rc=$?
    fi
    if [ "$rc" -ne 0 ] || [ -z "$out" ]; then
        echo "pager.sh: gpg encryption failed for key $key" >&2
        return 1
    fi
    printf '%s\n' "$out"
}

# --- per-mailbox public-key cache (pager.sh --gpg-publish / --gpg-fetch) ----

# Print the JSON string value of field $2 from the single-line JSON $1
# (unescaping \" \\ \n \t \r). Returns 1 when the field is absent.
json_str_field() {
    printf '%s' "$1" | awk -v field="$2" '
    {
        s = $0
        marker = "\"" field "\":"
        start = index(s, marker)
        if (start == 0) exit 1
        rest = substr(s, start + length(marker))
        sub(/^[ \t]*/, "", rest)
        if (substr(rest, 1, 1) != "\"") exit 1
        rest = substr(rest, 2)
        out = ""; esc = 0
        for (i = 1; i <= length(rest); i++) {
            c = substr(rest, i, 1)
            if (esc) {
                if (c == "n") out = out "\n"
                else if (c == "t") out = out "\t"
                else if (c == "r") out = out ""
                else out = out c
                esc = 0
            } else if (c == "\\") esc = 1
            else if (c == "\"") break
            else out = out c
        }
        printf "%s", out
        exit 0
    }'
}

# Print the JSON number value of field $2 from the single-line JSON $1.
json_num_field() {
    printf '%s' "$1" | awk -v field="$2" '
    {
        s = $0
        marker = "\"" field "\":"
        start = index(s, marker)
        if (start == 0) exit 1
        rest = substr(s, start + length(marker))
        sub(/^[ \t]*/, "", rest)
        if (!match(rest, /^-?[0-9]+(\.[0-9]+)?([eE][+-]?[0-9]+)?/)) exit 1
        print substr(rest, RSTART, RLENGTH)
        exit 0
    }'
}

# Canonicalize a key input into the public armor for $2: writes pub.asc,
# fingerprint and (optionally) uid. $1 is inline armored, a key-file path or a
# keyring selector. A private key file is exported to its public key only.
gpg_canonical_public() {
    key_input="$1"; outdir="$2"
    if ! command -v gpg >/dev/null 2>&1; then
        echo "pager.sh: key operations require the gpg binary" >&2
        return 1
    fi
    home=$(mktemp -d 2>/dev/null) || { echo "pager.sh: cannot create a temp GNUPGHOME" >&2; return 1; }
    chmod 700 "$home" 2>/dev/null || true
    case "$key_input" in
        "-----BEGIN PGP"*)
            printf '%s\n' "$key_input" > "$outdir/input.asc"
            ;;
        *)
            if [ -f "$key_input" ]; then
                cp "$key_input" "$outdir/input.asc" 2>/dev/null || { echo "pager.sh: cannot read key file $key_input" >&2; rm -rf "$home"; return 1; }
            else
                if ! gpg --batch --armor --export "$key_input" > "$outdir/input.asc" 2>/dev/null || [ ! -s "$outdir/input.asc" ]; then
                    echo "pager.sh: no public key for '$key_input' (expected an armored key, a key file or a keyring key-id)" >&2
                    rm -rf "$home"
                    return 1
                fi
            fi
            ;;
    esac
    if ! gpg --homedir "$home" --batch --import "$outdir/input.asc" >/dev/null 2>&1; then
        echo "pager.sh: cannot import public key" >&2
        rm -rf "$home"
        return 1
    fi
    cols=$(gpg --homedir "$home" --batch --with-colons --list-keys 2>/dev/null)
    npub=$(printf '%s\n' "$cols" | grep -c '^pub:')
    if [ "$npub" -ne 1 ]; then
        echo "pager.sh: expected exactly one public key, got $npub" >&2
        rm -rf "$home"
        return 1
    fi
    fpr=$(printf '%s\n' "$cols" | awk -F: '$1 == "fpr" { print $10; exit }')
    uid=$(printf '%s\n' "$cols" | awk -F: '$1 == "uid" { print $10; exit }')
    if [ -z "$fpr" ]; then
        echo "pager.sh: could not determine the key fingerprint" >&2
        rm -rf "$home"
        return 1
    fi
    if ! printf '%s\n' "$cols" | awk -F: '($1 == "pub" || $1 == "sub") && $12 ~ /[eE]/ { found=1 } END { exit !found }'; then
        echo "pager.sh: key $fpr has no encryption-capable key or subkey" >&2
        rm -rf "$home"
        return 1
    fi
    gpg --homedir "$home" --batch --armor --export "$fpr" > "$outdir/pub.asc" 2>/dev/null
    if [ ! -s "$outdir/pub.asc" ]; then
        echo "pager.sh: cannot export the public key" >&2
        rm -rf "$home"
        return 1
    fi
    [ -n "$uid" ] && printf '%s\n' "$uid" > "$outdir/uid"
    printf '%s\n' "$fpr" > "$outdir/fingerprint"
    if command -v gpgconf >/dev/null 2>&1; then
        gpgconf --homedir "$home" --kill gpg-agent >/dev/null 2>&1 || true
    fi
    rm -rf "$home"
    return 0
}

run_gpg_publish() {
    key_input="$1"
    work=$(mktemp -d 2>/dev/null) || { echo "pager.sh: cannot create a temp directory" >&2; return 1; }
    if ! gpg_canonical_public "$key_input" "$work"; then
        rm -rf "$work"
        return 1
    fi
    fpr=$(cat "$work/fingerprint")
    uid=$(cat "$work/uid" 2>/dev/null || true)
    armor=$(cat "$work/pub.asc")
    ttl_json=""
    if [ -n "$GPG_TTL" ]; then
        case "$GPG_TTL" in
            ''|*[!0-9]*) echo "pager.sh: --gpg-ttl expects whole days" >&2; rm -rf "$work"; return 1 ;;
        esac
        if [ "$GPG_TTL" -le 0 ]; then
            echo "pager.sh: --gpg-ttl must be at least 1 day" >&2
            rm -rf "$work"
            return 1
        fi
        ttl_json=",\"ttl_seconds\":$((GPG_TTL * 86400))"
    fi
    body="{\"key\":\"$(json_escape_nl "$armor")\"$ttl_json}"
    if [ "$DRY_RUN_SET" -eq 1 ]; then
        printf '%s\n' "$body"
        rc="$DRY_RUN"
        rm -rf "$work"
        return "$rc"
    fi
    code=$(curl -sS --max-time 15 -L --max-redirs 5 -X PUT \
        -H "Authorization: Bearer ${UUID}" -H "Content-Type: application/json" \
        --data "$body" -o "$work/resp" -w '%{http_code}' \
        "${SERVER_URL}/mailboxes/${UUID}/key" 2>"$work/curlerr")
    rc=$?
    if [ "$rc" -ne 0 ] || [ -z "$code" ]; then
        echo "pager.sh: cannot publish key to ${SERVER_URL} ($(cat "$work/curlerr" 2>/dev/null))" >&2
        rm -rf "$work"
        return 1
    fi
    if [ "$code" != "200" ]; then
        echo "pager.sh: publishing key failed (HTTP $code): $(cat "$work/resp" 2>/dev/null)" >&2
        rm -rf "$work"
        return 1
    fi
    resp=$(cat "$work/resp")
    granted_fpr=$(json_str_field "$resp" fingerprint 2>/dev/null || printf '%s' "$fpr")
    ttl=$(json_num_field "$resp" ttl_seconds 2>/dev/null || true)
    printf 'pager.sh: published key %s (%s) for %s (ttl %s s)\n' "$granted_fpr" "${uid:-no uid}" "$UUID" "${ttl:-?}"
    rm -rf "$work"
    return 0
}

# Fetch the cached public key for mailbox UUID $1: fresh from the server first
# (the GET consumes the server entry), then the local per-mailbox cache while
# its TTL is valid. Sets KEY_FILE/KEY_FINGERPRINT/KEY_UID/KEY_EXPIRES_AT/
# KEY_SOURCE. Refuses a changed fingerprint unless --force.
fetch_key() {
    key_uuid="$1"
    if ! is_uuid "$key_uuid"; then
        if looks_like_uuid "$key_uuid"; then
            uuid_shape_error "$key_uuid"
        else
            UUID_ERROR="invalid UUID: $key_uuid (expected 36 characters: 8-4-4-4-12 hex)"
        fi
        echo "pager.sh: $UUID_ERROR" >&2
        return 1
    fi
    if ! mkdir -p "$KEY_CACHE_DIR" 2>/dev/null || ! chmod 700 "$KEY_CACHE_DIR" 2>/dev/null; then
        echo "pager.sh: cannot create key cache directory $KEY_CACHE_DIR" >&2
        return 1
    fi
    asc="$KEY_CACHE_DIR/$key_uuid.asc"
    meta="$KEY_CACHE_DIR/$key_uuid.meta"
    pending_asc="$KEY_CACHE_DIR/$key_uuid.pending.asc"
    pending_meta="$KEY_CACHE_DIR/$key_uuid.pending.meta"
    work=$(mktemp -d 2>/dev/null) || { echo "pager.sh: cannot create a temp directory" >&2; return 1; }
    code=$(curl -sS --max-time 15 -L --max-redirs 5 -H "Accept: application/json" \
        -o "$work/resp" -w '%{http_code}' \
        "${SERVER_URL}/mailboxes/${key_uuid}/key" 2>"$work/curlerr")
    rc=$?
    if [ "$rc" -ne 0 ] || [ -z "$code" ]; then
        echo "pager.sh: cannot fetch key for $key_uuid from ${SERVER_URL} ($(cat "$work/curlerr" 2>/dev/null))" >&2
        rm -rf "$work"
        return 1
    fi
    if [ "$code" = "200" ]; then
        json=$(cat "$work/resp")
        armor=$(json_str_field "$json" key) || { echo "pager.sh: malformed key response for $key_uuid" >&2; rm -rf "$work"; return 1; }
        server_fpr=$(json_str_field "$json" fingerprint 2>/dev/null || true)
        expires_at=$(json_num_field "$json" expires_at 2>/dev/null || true)
        mkdir -p "$work/canon"
        if ! gpg_canonical_public "$armor" "$work/canon"; then
            rm -rf "$work"
            return 1
        fi
        fpr=$(cat "$work/canon/fingerprint")
        uid=$(cat "$work/canon/uid" 2>/dev/null || true)
        if [ -n "$server_fpr" ] && [ "$server_fpr" != "$fpr" ]; then
            echo "pager.sh: key fingerprint mismatch for $key_uuid: server says $server_fpr, key is $fpr" >&2
            rm -rf "$work"
            return 1
        fi
        expires_int=${expires_at%%.*}
        case "$expires_int" in ''|*[!0-9]*) expires_int="" ;; esac
        if [ -f "$meta" ]; then
            old_fpr=$(sed -n 's/^fingerprint=//p' "$meta" | head -n 1)
            if [ -n "$old_fpr" ] && [ "$old_fpr" != "$fpr" ] && [ "$FORCE" -ne 1 ]; then
                # The one-shot GET already consumed the new key on the server, so
                # stash it as pending: --force can still accept it without a
                # republish (the active cache stays on the old fingerprint).
                cp "$work/canon/pub.asc" "$pending_asc" && chmod 600 "$pending_asc" 2>/dev/null || true
                {
                    printf 'fingerprint=%s\n' "$fpr"
                    printf 'uid=%s\n' "$uid"
                    printf 'expires_at=%s\n' "$expires_int"
                    printf 'fetched_at=%s\n' "$(date +%s)"
                } > "$pending_meta"
                chmod 600 "$pending_meta" 2>/dev/null || true
                echo "pager.sh: key for $key_uuid changed (cached $old_fpr, server $fpr); use --force to accept" >&2
                rm -rf "$work"
                return 1
            fi
        fi
        cp "$work/canon/pub.asc" "$asc" && chmod 600 "$asc" 2>/dev/null || true
        {
            printf 'fingerprint=%s\n' "$fpr"
            printf 'uid=%s\n' "$uid"
            printf 'expires_at=%s\n' "$expires_int"
            printf 'fetched_at=%s\n' "$(date +%s)"
        } > "$meta"
        chmod 600 "$meta" 2>/dev/null || true
        rm -f "$pending_asc" "$pending_meta" 2>/dev/null || true
        KEY_SOURCE=server
        KEY_EXPIRES_AT="$expires_int"
    elif [ "$code" = "404" ]; then
        # --force after a refused change: accept the stashed pending key (the
        # one-shot GET consumed it on the server, so there is nothing to fetch).
        if [ "$FORCE" -eq 1 ] && [ -s "$pending_asc" ] && [ -f "$pending_meta" ]; then
            p_fpr=$(sed -n 's/^fingerprint=//p' "$pending_meta" | head -n 1)
            p_exp=$(sed -n 's/^expires_at=//p' "$pending_meta" | head -n 1)
            case "$p_exp" in ''|*[!0-9]*) p_exp="" ;; esac
            if [ -n "$p_fpr" ] && { [ -z "$p_exp" ] || [ "$(date +%s)" -lt "$p_exp" ]; }; then
                mv "$pending_asc" "$asc" && chmod 600 "$asc" 2>/dev/null || true
                mv "$pending_meta" "$meta"
                printf 'pager.sh: accepted changed key %s for %s (pending, --force)\n' "$p_fpr" "$key_uuid" >&2
            else
                rm -f "$pending_asc" "$pending_meta" 2>/dev/null || true
            fi
        fi
        if [ ! -s "$asc" ] || [ ! -f "$meta" ]; then
            echo "pager.sh: no key published for $key_uuid (ask the owner to publish it, e.g. pager.sh --gpg-publish)" >&2
            rm -rf "$work"
            return 1
        fi
        fpr=$(sed -n 's/^fingerprint=//p' "$meta" | head -n 1)
        uid=$(sed -n 's/^uid=//p' "$meta" | head -n 1)
        expires_int=$(sed -n 's/^expires_at=//p' "$meta" | head -n 1)
        case "$expires_int" in
            ''|*[!0-9]*) echo "pager.sh: cached key for $key_uuid has no expiry; ask the owner to publish it again" >&2; rm -rf "$work"; return 1 ;;
        esac
        if [ "$(date +%s)" -ge "$expires_int" ]; then
            echo "pager.sh: no key published for $key_uuid and the cached key expired; ask the owner to publish it again" >&2
            rm -rf "$work"
            return 1
        fi
        KEY_SOURCE=cache
        KEY_EXPIRES_AT="$expires_int"
    else
        echo "pager.sh: fetching key for $key_uuid failed (HTTP $code): $(cat "$work/resp" 2>/dev/null)" >&2
        rm -rf "$work"
        return 1
    fi
    rm -rf "$work"
    KEY_FILE="$asc"
    KEY_FINGERPRINT="$fpr"
    KEY_UID="$uid"
    return 0
}

key_info() {
    # Print the fetched-key status line on stderr (never on stdout).
    now=$(date +%s)
    left=0
    case "$KEY_EXPIRES_AT" in
        ''|*[!0-9]*) left=0 ;;
        *) if [ "$KEY_EXPIRES_AT" -gt "$now" ]; then left=$(( (KEY_EXPIRES_AT - now + 86399) / 86400 )); fi ;;
    esac
    printf 'pager.sh: key %s (%s) for %s: from %s, expires in %sd\n' \
        "$KEY_FINGERPRINT" "${KEY_UID:-no uid}" "$1" "$KEY_SOURCE" "$left" >&2
}

run_gpg_fetch() {
    if ! fetch_key "$GPG_FETCH"; then
        return 1
    fi
    key_info "$GPG_FETCH"
    if [ -n "$GPG_OUT" ]; then
        if ! cp "$KEY_FILE" "$GPG_OUT" 2>/dev/null; then
            echo "pager.sh: cannot write key to $GPG_OUT" >&2
            return 1
        fi
    else
        cat "$KEY_FILE"
    fi
    return 0
}

build_payload() {
    status="$1"; msg="$2"; logs="$3"; exit_code="$4"
    project_field=""
    [ -n "$PROJECT" ] && project_field="\"PROJECT\":$(printf '"%s"' "$(json_escape "$PROJECT")"),"
    if [ -n "$GPG_KEY" ]; then
        # PagerAPP chat convention: only the body (message + captured output) is
        # encrypted as "enc"; the JSON metadata (PROJECT, JOB_ID, status, exit
        # code) stays readable, exactly like status/from/mid in a chat message.
        body="$msg"
        if [ -n "$logs" ]; then
            if [ -n "$body" ]; then body="$body
$logs"; else body="$logs"; fi
        fi
        enc=$(gpg_encrypt "$body" "$GPG_KEY") || return 1
        cat <<JSON
{${project_field}"JOB_ID":"$(json_escape "$JOB_ID")","status":"$(json_escape "$status")","exit_code":$exit_code,"enc":"$(json_escape_nl "$enc")"}
JSON
    else
        cat <<JSON
{${project_field}"JOB_ID":"$(json_escape "$JOB_ID")","status":"$(json_escape "$status")","message":"$(json_escape "$msg")","exit_code":$exit_code,"logs":"$(json_escape "$logs")"}
JSON
    fi
}

# Low-level send. Returns curl's status; used by send_page and emergency_page.
post_page() {
    payload=$(build_payload "$@") || return 1
    [ -n "$payload" ] || return 1
    if [ "$VERBOSE" -eq 1 ]; then
        printf '%s\n' "$payload"
    fi
    curl -fsS --max-time 10 -H "Authorization: Bearer ${UUID}" \
        -H "Content-Type: application/json" \
        -d "${payload}" "${SERVER_URL}/notify" >/dev/null 2>&1
}

# Normal send: mark that a notification was attempted so the EXIT trap does
# not send a second failure page for the same run.
send_page() {
    post_page "$@"
    rc=$?
    NOTIFIED=1
    return $rc
}

UUID_PATTERN="^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
UUID_ERROR=""

is_uuid() {
    printf '%s\n' "$1" | grep -Eq "$UUID_PATTERN"
}

# Only hex digits and dashes: someone typing a UUID (wrong length/grouping)
# rather than a path to a session file.
looks_like_uuid() {
    [ -n "$1" ] || return 1
    [ -z "$(printf '%s' "$1" | tr -d '0-9a-fA-F-')" ]
}

uuid_shape_error() {
    # $1 = value, $2 = optional source label
    if [ -n "${2:-}" ]; then
        UUID_ERROR="invalid UUID in $2: $1 (got ${#1} characters, expected 36: 8-4-4-4-12 hex)"
    else
        UUID_ERROR="invalid UUID: $1 (got ${#1} characters, expected 36: 8-4-4-4-12 hex)"
    fi
}

# Resolve UUID from --session or ./.pager_session. Returns 1 when unresolved.
resolve_uuid() {
    source=""
    if [ -n "$SESSION" ]; then
        if is_uuid "$SESSION"; then
            UUID="$SESSION"
        elif [ -f "$SESSION" ]; then
            source="$SESSION"
            UUID=$(tr -d '\n\r' < "$SESSION")
        else
            if looks_like_uuid "$SESSION"; then
                uuid_shape_error "$SESSION"
            else
                UUID_ERROR="session not found: $SESSION (expected a UUID or a file)"
            fi
            return 1
        fi
    elif [ -f ".pager_session" ]; then
        source=".pager_session"
        UUID=$(tr -d '\n\r' < ".pager_session")
    else
        UUID_ERROR="no --session given and ./.pager_session not found"
        return 1
    fi
    [ -n "$UUID" ] || { uuid_shape_error "" "$source"; return 1; }
    # Whatever the source (flag, --session file or .pager_session), the result
    # must actually be a UUID; a corrupt session file is an error, not a token.
    if ! is_uuid "$UUID"; then
        uuid_shape_error "$UUID" "$source"
        return 1
    fi
    return 0
}

# Last-resort failure page: only when no page was sent yet, not a dry run, and
# a mailbox address can be resolved. Never fails the script.
emergency_page() {
    code="$1"; reason="$2"
    [ "$NOTIFIED" -eq 1 ] && return 0
    [ "$DRY_RUN_SET" -eq 1 ] && return 0
    [ "$HELP" -eq 1 ] && return 0
    resolve_uuid || return 0
    [ -n "$JOB_ID" ] || JOB_ID="pager.sh"
    send_page "$FAIL_STATUS" "$reason" "" "$code" >/dev/null 2>&1
    return 0
}

on_exit() {
    code=$?
    [ -n "$EXIT_REASON" ] || EXIT_REASON="pager.sh aborted before notifying (exit $code)"
    emergency_page "$code" "$EXIT_REASON"
    return 0
}

on_term() {
    emergency_page 143 "pager.sh terminated by SIGTERM"
    trap - EXIT TERM INT
    exit 143
}

on_int() {
    emergency_page 130 "pager.sh interrupted by SIGINT"
    trap - EXIT TERM INT
    exit 130
}

trap 'on_exit' EXIT
trap 'on_term' TERM
trap 'on_int' INT

print_help() {
    awk 'NR > 1 { if ($0 !~ /^#/) exit; print }' "$0"
}

# --fork is detected before argument parsing: "$@" is still intact here.
# Re-exec with the same arguments as a marked child; the parent returns at once.
if [ "${_PAGER_FORKED:-0}" != "1" ]; then
    for _pager_arg in "$@"; do
        if [ "$_pager_arg" = "--fork" ]; then
            # Detach fully (new session, stdin/stdout/stderr from /dev/null):
            # the child is independent of the calling shell or terminal.
            if command -v setsid >/dev/null 2>&1; then
                _PAGER_FORKED=1 setsid "$0" "$@" >/dev/null 2>&1 < /dev/null &
            else
                _PAGER_FORKED=1 nohup "$0" "$@" >/dev/null 2>&1 < /dev/null &
            fi
            echo "pager.sh: forked into background (pid $!)"
            # The parent finished successfully by forking: disarm the exit/term
            # traps so it does not send a bogus "aborted before notifying" page.
            trap - EXIT TERM INT
            exit 0
        fi
    done
fi

while [ $# -gt 0 ]; do
    case "$1" in
        --pid)            PID="$2"; shift 2 ;;
        --run)            RUN="$2"; shift 2 ;;
        --ssh-host)       SSH_HOST="$2"; shift 2 ;;
        --ssh-user)       SSH_USER="$2"; shift 2 ;;
        --ssh-key)        SSH_KEY="$2"; shift 2 ;;
        --ssh-port)       SSH_PORT="$2"; shift 2 ;;
        --ssh-opt)        if [ -n "$SSH_OPTS" ]; then SSH_OPTS="$SSH_OPTS
$2"; else SSH_OPTS="$2"; fi; shift 2 ;;
        --env)            if ! add_env_spec "$2"; then exit 1; fi; shift 2 ;;
        --env-file)       if ! load_env_file "$2"; then exit 1; fi; shift 2 ;;
        --gpg)            GPG_KEY="$2"; shift 2 ;;
        --gpg-publish)    GPG_PUBLISH="$2"; shift 2 ;;
        --gpg-fetch)      GPG_FETCH="$2"; shift 2 ;;
        --gpg-out)        GPG_OUT="$2"; shift 2 ;;
        --gpg-ttl)        GPG_TTL="$2"; shift 2 ;;
        --force)          FORCE=1; shift ;;
        --fork)           FORK=1; shift ;;
        --timer|--delay|--alarmclock) TIMER="$2"; shift 2 ;;
        --notify)         NOTIFY=1; shift ;;
        --session)        SESSION="$2"; shift 2 ;;
        --message)        MESSAGE="$2"; shift 2 ;;
        --job-id)         JOB_ID="$2"; shift 2 ;;
        --project)        PROJECT="$2"; shift 2 ;;
        --success-status) SUCCESS_STATUS="$2"; shift 2 ;;
        --fail-status)    FAIL_STATUS="$2"; shift 2 ;;
        --log)            LOG="$2"; shift 2 ;;
        --tail)           TAIL="$2"; shift 2 ;;
        --success-cmd)    SUCCESS_CMD="$2"; shift 2 ;;
        --interval)       INTERVAL="$2"; shift 2 ;;
        --dry-run)        DRY_RUN_SET=1; DRY_RUN="0"; shift ;;
        --dry-run=*)      DRY_RUN_SET=1; DRY_RUN="${1#--dry-run=}"; shift ;;
        --verbose)        VERBOSE=1; shift ;;
        -h|--help)        HELP=1; print_help; exit 0 ;;
        *) EXIT_REASON="pager.sh: unknown argument: $1"; echo "$EXIT_REASON" >&2; exit 1 ;;
    esac
done

# SSH/GPG option validation.
if [ -z "$SSH_HOST" ]; then
    if [ -n "$SSH_USER$SSH_KEY$SSH_PORT$SSH_OPTS" ]; then
        echo "pager.sh: --ssh-user/--ssh-key/--ssh-port/--ssh-opt require --ssh-host" >&2
        exit 1
    fi
fi
if [ -n "$SSH_HOST" ] && [ -n "$PID" ]; then
    echo "pager.sh: --ssh-host cannot be combined with --pid" >&2
    exit 1
fi
if [ -n "$SSH_HOST" ] && [ "$NOTIFY" -eq 1 ]; then
    echo "pager.sh: --ssh-host requires --run (or a command on stdin), not --notify" >&2
    exit 1
fi
if [ -n "$SSH_PORT" ]; then
    case "$SSH_PORT" in
        ''|*[!0-9]*) echo "pager.sh: --ssh-port expects a number" >&2; exit 1 ;;
    esac
fi

if [ -n "$ENV_ENTRIES" ]; then
    if [ -n "$PID" ] || [ "$NOTIFY" -eq 1 ] || [ -n "$GPG_PUBLISH$GPG_FETCH" ]; then
        echo "pager.sh: --env/--env-file require --run (or a command on stdin)" >&2
        exit 1
    fi
fi

# --gpg-publish / --gpg-fetch: standalone key-cache modes (never send a page).
if [ -n "$GPG_PUBLISH" ] && [ -n "$GPG_FETCH" ]; then
    echo "pager.sh: --gpg-publish and --gpg-fetch cannot be combined" >&2
    exit 1
fi
if [ -n "$GPG_OUT" ] && [ -z "$GPG_FETCH" ]; then
    echo "pager.sh: --gpg-out requires --gpg-fetch" >&2
    exit 1
fi
if [ -n "$GPG_TTL" ] && [ -z "$GPG_PUBLISH" ]; then
    echo "pager.sh: --gpg-ttl requires --gpg-publish" >&2
    exit 1
fi
if [ -n "$GPG_PUBLISH$GPG_FETCH" ]; then
    if [ -n "$RUN$PID$SSH_HOST$TIMER" ] || [ "$NOTIFY" -eq 1 ]; then
        echo "pager.sh: --gpg-publish/--gpg-fetch cannot be combined with --run/--pid/--notify/--timer/--ssh-host" >&2
        exit 1
    fi
    NOTIFIED=1
    if [ -n "$GPG_FETCH" ]; then
        run_gpg_fetch || exit 1
        exit 0
    fi
    if ! resolve_uuid; then
        echo "${UUID_ERROR:-session not found: $SESSION (expected a UUID or a file)}" >&2
        exit 1
    fi
    run_gpg_publish "$GPG_PUBLISH" || exit 1
    exit 0
fi

if ! resolve_uuid; then
    echo "${UUID_ERROR:-session not found: $SESSION (expected a UUID or a file)}" >&2
    exit 1
fi

# --timer: wait before sending (an alarm clock for yourself).
if [ -n "$TIMER" ]; then
    case "$TIMER" in
        ''|*[!0-9]*) echo "pager.sh: --timer expects whole seconds" >&2; exit 1 ;;
    esac
fi

# --gpg <uuid>: fetch the recipient's cached public key (fresh; the server
# hands it out once) and encrypt to it. Must happen before the mode branches so
# --notify, --dry-run and --run all use the fetched key.
if [ -n "$GPG_KEY" ] && is_uuid "$GPG_KEY"; then
    if ! fetch_key "$GPG_KEY"; then
        exit 1
    fi
    key_info "$GPG_KEY"
    GPG_KEY="$KEY_FILE"
fi

# Immediate notify mode: no command watching, just send one notification.
if [ "$NOTIFY" -eq 1 ]; then
    if [ -z "$MESSAGE" ] && [ ! -t 0 ]; then
        MESSAGE=$(cat)
    fi
    [ -z "$MESSAGE" ] && MESSAGE="process done"
    [ -z "$JOB_ID" ] && JOB_ID="notify"

    if [ "$DRY_RUN_SET" -eq 1 ]; then
        payload=$(build_payload "$SUCCESS_STATUS" "$MESSAGE" "" "$DRY_RUN") || exit 1
        printf '%s\n' "$payload"
        exit "$DRY_RUN"
    fi
    # --timer: wait this long before sending (your own alarm clock).
    [ -n "$TIMER" ] && sleep "$TIMER"
    if send_page "$SUCCESS_STATUS" "$MESSAGE" "" 0; then
        exit 0
    else
        exit 1
    fi
fi

# Pipe mode: no --pid/--run but stdin is a pipe -> read it as the command.
if [ -z "$PID" ] && [ -z "$RUN" ] && [ ! -t 0 ]; then
    RUN=$(cat)
fi

[ -z "$PID" ] && [ -z "$RUN" ] && { EXIT_REASON="pager.sh: need --pid, --run, --notify, or piped stdin"; echo "$EXIT_REASON" >&2; exit 1; }
if [ -n "$SSH_HOST" ] && [ -z "$RUN" ]; then
    echo "pager.sh: --ssh-host requires --run or a command on stdin" >&2
    exit 1
fi
[ -z "$MESSAGE" ] && MESSAGE="process done"

# Fail before running the command when --gpg is unusable (missing gpg, bad key).
if [ -n "$GPG_KEY" ]; then
    gpg_encrypt "pager.sh gpg preflight" "$GPG_KEY" >/dev/null || exit 1
fi

collect_logs() {
    if [ -n "$SUCCESS_CMD" ]; then
        # NOTE: --success-cmd is intentionally evaluated by the shell. Only pass
        # a command you wrote yourself (operator-chosen), never external data.
        eval "$SUCCESS_CMD" 2>&1
    elif [ "$TAIL" -gt 0 ] && [ -n "$LOG" ] && [ "$LOG" != "/dev/null" ] && [ -f "$LOG" ]; then
        tail -n "$TAIL" "$LOG" 2>/dev/null
    fi
}

# Run $RUN locally or over ssh (--ssh-host); output goes to $LOG and the exit
# code is returned. "$RUN" is passed to ssh as one argument, so no nested
# quoting is needed inside the command.
execute_command() {
    if [ -n "$SSH_HOST" ]; then
        set -- ssh -o BatchMode=yes
        if [ -n "$SSH_USER" ]; then set -- "$@" -l "$SSH_USER"; fi
        if [ -n "$SSH_KEY" ]; then set -- "$@" -i "$SSH_KEY"; fi
        if [ -n "$SSH_PORT" ]; then set -- "$@" -p "$SSH_PORT"; fi
        if [ -n "$SSH_OPTS" ]; then
            _old_ifs=$IFS
            IFS='
'
            for _opt in $SSH_OPTS; do
                set -- "$@" -o "$_opt"
            done
            IFS=$_old_ifs
        fi
        if [ -n "$ENV_ENTRIES" ]; then
            # Remote command: env 'K=V' ... sh -c '<RUN>' (single-quoted for
            # the remote shell; the RUN string is passed as one argument).
            _remote_cmd="env"
            _old_ifs=$IFS
            IFS='
'
            case $- in *f*) _glob_was_set=1 ;; *) _glob_was_set=0 ;; esac
            set -f
            for _entry in $ENV_ENTRIES; do
                _remote_cmd="$_remote_cmd $(shell_quote "$_entry")"
            done
            [ "$_glob_was_set" -eq 0 ] && set +f
            IFS=$_old_ifs
            _remote_cmd="$_remote_cmd sh -c $(shell_quote "$RUN")"
            set -- "$@" "$SSH_HOST" "$_remote_cmd"
        else
            set -- "$@" "$SSH_HOST" "$RUN"
        fi
        "$@" >"$LOG" 2>&1
        return $?
    fi
    if [ -n "$ENV_ENTRIES" ]; then
        set -- env
        _old_ifs=$IFS
        IFS='
'
        case $- in *f*) _glob_was_set=1 ;; *) _glob_was_set=0 ;; esac
        set -f
        for _entry in $ENV_ENTRIES; do
            set -- "$@" "$_entry"
        done
        [ "$_glob_was_set" -eq 0 ] && set +f
        IFS=$_old_ifs
        set -- "$@" sh -c "$RUN"
        "$@" >"$LOG" 2>&1
        return $?
    fi
    sh -c "$RUN" >"$LOG" 2>&1
    return $?
}

# Run mode: execute the command in the foreground, wait, report, exit with its code.
if [ -n "$RUN" ]; then
    [ -z "$LOG" ] && LOG=/dev/null
    [ -z "$JOB_ID" ] && JOB_ID="run"

    # A log path that cannot be created must not abort the whole run with a bare
    # redirection failure (that produced exit 2, no log, and no command output).
    # If the requested log is unwritable, fall back to a fresh mktemp file so the
    # output is still captured, then to /dev/null only if even that fails.
    if [ "$LOG" != "/dev/null" ]; then
        if ! mkdir -p "$(dirname "$LOG")" 2>/dev/null || ! : >"$LOG" 2>/dev/null; then
            requested_log="$LOG"
            fallback_log=$(mktemp 2>/dev/null) || fallback_log=
            if [ -n "$fallback_log" ]; then
                LOG="$fallback_log"
                echo "pager.sh: cannot write log '$requested_log'; logging to '$LOG'" >&2
            else
                echo "pager.sh: cannot write log '$requested_log'; continuing without log capture" >&2
                LOG=/dev/null
            fi
        fi
    fi

    if [ "$DRY_RUN_SET" -eq 1 ]; then
        if [ "$DRY_RUN" -eq 0 ]; then sim_status="$SUCCESS_STATUS"; else sim_status="$FAIL_STATUS"; fi
        payload=$(build_payload "$sim_status" "$MESSAGE" "" "$DRY_RUN") || exit 1
        printf '%s\n' "$payload"
        exit "$DRY_RUN"
    fi

    execute_command
    EXIT_CODE=$?
    if [ "$EXIT_CODE" -eq 0 ]; then
        STATUS="$SUCCESS_STATUS"
    else
        STATUS="$FAIL_STATUS"
    fi
    if ! send_page "$STATUS" "$MESSAGE" "$(collect_logs)" "$EXIT_CODE"; then
        # Encryption failure with --gpg must not look like a clean run.
        if [ -n "$GPG_KEY" ]; then exit 1; fi
    fi
    exit "$EXIT_CODE"
fi

# PID mode: watch an existing PID, then report once and exit.
[ -z "$JOB_ID" ] && JOB_ID="$PID"
while kill -0 "$PID" 2>/dev/null; do sleep "$INTERVAL"; done

LOGS=""
if [ -n "$SUCCESS_CMD" ]; then
    LOGS=$(collect_logs)
fi
send_page "$SUCCESS_STATUS" "$MESSAGE" "$LOGS" 0
rc=$?
if [ -n "$GPG_KEY" ] && [ "$rc" -ne 0 ]; then exit 1; fi
exit 0
