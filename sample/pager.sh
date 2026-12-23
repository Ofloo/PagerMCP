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
#
# Options:
#   --pid <PID>            existing PID to watch
#   --run <command>        shell command to run (foreground) and report on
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

json_escape() {
    # JSON allows no raw control characters: tab becomes a space, CR and other
    # control bytes are stripped, newlines become spaces (as before).
    printf '%s' "$1" | tr -d '\000-\010\013\014\015\016-\037' | tr '\011' ' ' | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | tr '\n' ' '
}

build_payload() {
    status="$1"; msg="$2"; logs="$3"; exit_code="$4"
    project_field=""
    [ -n "$PROJECT" ] && project_field="\"PROJECT\":$(printf '"%s"' "$(json_escape "$PROJECT")"),"
    cat <<JSON
{${project_field}"JOB_ID":"$(json_escape "$JOB_ID")","status":"$(json_escape "$status")","message":"$(json_escape "$msg")","exit_code":$exit_code,"logs":"$(json_escape "$logs")"}
JSON
}

# Low-level send. Returns curl's status; used by send_page and emergency_page.
post_page() {
    payload=$(build_payload "$@")
    if [ "$VERBOSE" -eq 1 ]; then
        echo "$payload"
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

# Immediate notify mode: no command watching, just send one notification.
if [ "$NOTIFY" -eq 1 ]; then
    if [ -z "$MESSAGE" ] && [ ! -t 0 ]; then
        MESSAGE=$(cat)
    fi
    [ -z "$MESSAGE" ] && MESSAGE="process done"
    [ -z "$JOB_ID" ] && JOB_ID="notify"

    if [ "$DRY_RUN_SET" -eq 1 ]; then
        echo "$(build_payload "$SUCCESS_STATUS" "$MESSAGE" "" "$DRY_RUN")"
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
[ -z "$MESSAGE" ] && MESSAGE="process done"

collect_logs() {
    if [ -n "$SUCCESS_CMD" ]; then
        # NOTE: --success-cmd is intentionally evaluated by the shell. Only pass
        # a command you wrote yourself (operator-chosen), never external data.
        eval "$SUCCESS_CMD" 2>&1 | tr "\n" " "
    elif [ "$TAIL" -gt 0 ] && [ -n "$LOG" ] && [ "$LOG" != "/dev/null" ] && [ -f "$LOG" ]; then
        tail -n "$TAIL" "$LOG" 2>/dev/null | tr "\n" " "
    fi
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
        echo "$(build_payload "$sim_status" "$MESSAGE" "" "$DRY_RUN")"
        exit "$DRY_RUN"
    fi

    sh -c "$RUN" >"$LOG" 2>&1
    EXIT_CODE=$?
    if [ "$EXIT_CODE" -eq 0 ]; then
        STATUS="$SUCCESS_STATUS"
    else
        STATUS="$FAIL_STATUS"
    fi
    send_page "$STATUS" "$MESSAGE" "$(collect_logs)" "$EXIT_CODE"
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
exit 0
