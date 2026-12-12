#!/bin/sh
# Adapted from stevenjoezhang/xiaoai-agent start-agent.sh
# (https://github.com/stevenjoezhang/xiaoai-agent, GNU LGPL v3.0)
# See devices/oh2p/LICENSE-LGPL-3.0 and THIRD_PARTY.md for full attribution.
#
# Modifications for HomeCortex:
# - Preserves /etc/crontabs/root bind-mount blocking automatic Xiaomi silent OTA
# - Enables native /data/mipns/no_wakeup_tone switch for zero-pop silent wakeup
# - Reads server URL from /data/homecortex/server.txt and optional DEVICE_ID from env/file
set -u

AGENT_HOME=/data/homecortex
AGENT_BIN=$AGENT_HOME/homecortex-oh2p
SERVER_FILE=$AGENT_HOME/server.txt
AGENT_LOG=/tmp/homecortex.log
LAUNCHER_LOG=/tmp/homecortex-launcher.log
CRON_FILE=$AGENT_HOME/crontab.root

RUNTIME_DIR=/tmp/homecortex
PID_FILE=$RUNTIME_DIR/homecortex-oh2p.pid
WATCHDOG_PID_FILE=$RUNTIME_DIR/watchdog.pid
LOCK_DIR=$RUNTIME_DIR/launcher.lock
PATCHED_PNS=$RUNTIME_DIR/pns

PNS_INIT=/etc/init.d/pns
MICO_INIT=/etc/init.d/mico_aivs_lab
PROC_MOUNTS=/proc/mounts
SPEECH_DIR=/tmp/mico_aivs_lab/usock
SPEECH_SOCKET=$SPEECH_DIR/speech.usock
COMMON_SOCKET=$SPEECH_DIR/common.usock
FULL_DUPLEX=/data/mipns/dialog_continuous
DISABLED_FULL_DUPLEX=/data/mipns/dialog_continuous.homecortex-disabled
START_TIMEOUT=30
WATCHDOG_INTERVAL=5
PNS_PROCESS_NAMES="mipns-xiaomi mipns-sai mipns-gmems mipns-siot mipns-aispeech mipns-horizon mipns-nuance"
LAUNCHER=$AGENT_HOME/start-agent.sh

log() {
    printf '%s %s\n' "$(date '+%H:%M:%S')" "homecortex-oh2p launcher: $*"
}

fail() {
    log "error: $*" >&2
    return 1
}

ensure_ssh_key() {
    if [ -f /data/etc/dropbear/authorized_keys ] && [ -f /etc/dropbear/authorized_keys ]; then
        chmod 600 /data/etc/dropbear/authorized_keys 2>/dev/null || true
        if ! path_is_mounted /etc/dropbear/authorized_keys; then
            mount -o bind /data/etc/dropbear/authorized_keys /etc/dropbear/authorized_keys 2>/dev/null || true
        fi
    fi
}

ensure_ota_cron() {
    cat > "$CRON_FILE" << 'CRONEOF'
*/5 * * * * /usr/sbin/easy_logcut size
* * * * * /usr/sbin/network_probe.sh
32 4 * * * /usr/sbin/pns refresh
*/10 * * * * /usr/bin/check_mediaplayer_status
* 8 * * * /bin/check_linein.sh
* * * * * /data/homecortex/start-agent.sh ensure >/dev/null 2>&1
CRONEOF
    if awk '$2 == "/etc/crontabs/root" { found = 1 } END { exit !found }' "$PROC_MOUNTS"; then
        cat "$CRON_FILE" > /etc/crontabs/root 2>/dev/null || true
    else
        mount -o bind "$CRON_FILE" /etc/crontabs/root 2>/dev/null || true
    fi
    /etc/init.d/cron restart >/dev/null 2>&1 || true
}

stop_legacy_open_xiaoai() {
    if [ -x /data/open-xiaoai/open-xiaoai-ctl.sh ]; then
        /data/open-xiaoai/open-xiaoai-ctl.sh stop >/dev/null 2>&1 || true
    fi
    for p in $(ps | grep "/data/open-xiaoai/client" | grep -v grep | awk '{print $1}'); do
        kill -9 "$p" 2>/dev/null || true
    done
}

pid_is_running() {
    [ -f "$PID_FILE" ] || return 1
    pid=$(cat "$PID_FILE" 2>/dev/null) || return 1
    [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}

path_inode() {
    ls -id "$1" 2>/dev/null | awk '{ print $1 }'
}

socket_inode() {
    path_inode "$SPEECH_SOCKET"
}

path_is_mounted() {
    target=$1
    [ -r "$PROC_MOUNTS" ] || return 1
    awk -v target="$target" '$2 == target { found = 1 } END { exit !found }' "$PROC_MOUNTS"
}

pns_is_overlaid() {
    path_is_mounted "$PNS_INIT"
}

speech_is_protected() {
    path_is_mounted "$SPEECH_SOCKET"
}

pns_pids() {
    for name in $PNS_PROCESS_NAMES; do
        pidof "$name" 2>/dev/null || true
    done
}

stop_pns() {
    "$PNS_INIT" stop >/dev/null 2>&1 || true
    for name in $PNS_PROCESS_NAMES; do
        killall "$name" 2>/dev/null || true
    done
    i=0
    while [ "$i" -lt 5 ]; do
        [ -z "$(pns_pids)" ] && return 0
        sleep 1
        i=$((i + 1))
    done
    for name in $PNS_PROCESS_NAMES; do
        killall -9 "$name" 2>/dev/null || true
    done
    [ -z "$(pns_pids)" ]
}

mico_pids() {
    pidof mico_aivs_lab 2>/dev/null || true
}

stop_mico() {
    "$MICO_INIT" stop >/dev/null 2>&1 || true
    killall mico_aivs_lab 2>/dev/null || true
    i=0
    while [ "$i" -lt 10 ]; do
        [ -z "$(mico_pids)" ] && return 0
        sleep 1
        i=$((i + 1))
    done
    killall -9 mico_aivs_lab 2>/dev/null || true
    [ -z "$(mico_pids)" ]
}

wait_for_pcm_frontend() {
    i=0
    while [ "$i" -lt "$START_TIMEOUT" ]; do
        pids=$(pns_pids)
        if [ -n "$pids" ]; then
            for pid in $pids; do
                if tr '\000' ' ' <"/proc/$pid/cmdline" | grep -q 'opus32'; then
                    fail "pns started an Opus frontend instead of PCM"
                    return 1
                fi
            done
            return 0
        fi
        sleep 1
        i=$((i + 1))
    done
    fail "pns did not start a speech frontend after ${START_TIMEOUT}s"
}

start_native_mico() {
    "$MICO_INIT" start >/dev/null 2>&1 || return 1
    sleep 2
}

start_protected_mico() {
    expected_speech_inode=$1
    old_common_inode=$(path_inode "$COMMON_SOCKET" || true)
    "$MICO_INIT" start >/dev/null 2>&1 || return 1
    i=0
    while [ "$i" -lt "$START_TIMEOUT" ]; do
        common_inode=$(path_inode "$COMMON_SOCKET" || true)
        speech_inode=$(socket_inode || true)
        if [ -n "$(mico_pids)" ] && [ -S "$COMMON_SOCKET" ] &&
            [ -n "$common_inode" ] && [ "$common_inode" != "$old_common_inode" ] &&
            speech_is_protected && [ "$speech_inode" = "$expected_speech_inode" ]; then
            return 0
        fi
        sleep 1
        i=$((i + 1))
    done
    fail "mico common.usock did not start without replacing protected speech.usock"
}

wait_for_agent_socket() {
    pid=$1
    i=0
    while [ "$i" -lt "$START_TIMEOUT" ]; do
        kill -0 "$pid" 2>/dev/null || return 1
        [ -S "$SPEECH_SOCKET" ] && return 0
        sleep 1
        i=$((i + 1))
    done
    return 1
}

stop_agent_process() {
    pids=$(cat "$PID_FILE" 2>/dev/null || true)
    if [ -z "$pids" ]; then
        pids=$(pidof homecortex-oh2p 2>/dev/null || true)
    fi
    for pid in $pids; do
        kill -0 "$pid" 2>/dev/null || continue
        kill "$pid" 2>/dev/null || true
        i=0
        while kill -0 "$pid" 2>/dev/null && [ "$i" -lt 8 ]; do
            sleep 1
            i=$((i + 1))
        done
        kill -9 "$pid" 2>/dev/null || true
    done
    rm -f "$PID_FILE"
}

stop_watchdog() {
    watchdog_pid=$(cat "$WATCHDOG_PID_FILE" 2>/dev/null || true)
    if [ -n "$watchdog_pid" ] && [ "$watchdog_pid" != "$$" ]; then
        kill "$watchdog_pid" 2>/dev/null || true
    fi
    rm -f "$WATCHDOG_PID_FILE"
}

start_watchdog() {
    agent_pid=$1
    expected_inode=$(socket_inode) || return 1
    [ -n "$expected_inode" ] || return 1
    (
        trap '' HUP
        trap 'exit 0' INT TERM
        while sleep "$WATCHDOG_INTERVAL"; do
            reason=
            if ! kill -0 "$agent_pid" 2>/dev/null; then
                reason="agent process exited"
            elif ! speech_is_protected; then
                reason="speech.usock protection mount disappeared"
            else
                current_inode=$(socket_inode || true)
                if [ "$current_inode" != "$expected_inode" ]; then
                    reason="speech.usock was replaced"
                fi
            fi
            [ -n "$reason" ] || continue
            log "$reason; restarting runtime takeover"
            rm -f "$WATCHDOG_PID_FILE"
            "$LAUNCHER" restart >>"$LAUNCHER_LOG" 2>&1
            exit
        done
    ) </dev/null >>"$LAUNCHER_LOG" 2>&1 &
    printf '%s\n' "$!" >"$WATCHDOG_PID_FILE"
}

protect_speech_socket() {
    [ -S "$SPEECH_SOCKET" ] || return 1
    speech_is_protected && return 0
    mount -o bind "$SPEECH_SOCKET" "$SPEECH_SOCKET" || return 1
    speech_is_protected
}

unprotect_speech_socket() {
    i=0
    while speech_is_protected; do
        umount "$SPEECH_SOCKET" || return 1
        i=$((i + 1))
        [ "$i" -lt 8 ] || return 1
    done
    return 0
}

restore_native_files() {
    if pns_is_overlaid; then
        umount "$PNS_INIT" || return 1
    fi
    if [ -e "$DISABLED_FULL_DUPLEX" ] && [ ! -e "$FULL_DUPLEX" ]; then
        mv "$DISABLED_FULL_DUPLEX" "$FULL_DUPLEX" || return 1
    fi
    return 0
}

patch_pns_runtime() {
    sed 's/[[:space:]]-r[[:space:]]opus32//g' "$PNS_INIT" >"$PATCHED_PNS" || return 1
    if grep -q -e '-r[[:space:]]*opus32' "$PATCHED_PNS"; then
        fail "failed to remove -r opus32 from pns"
        return 1
    fi
    chmod +x "$PATCHED_PNS" || return 1
    mount -o bind "$PATCHED_PNS" "$PNS_INIT" || return 1
}

rollback_start() {
    log "startup failed; restoring native speech frontend"
    stop_pns || true
    stop_watchdog
    stop_mico || true
    stop_agent_process
    unprotect_speech_socket || true
    restore_native_files || true
    start_native_mico || true
    "$PNS_INIT" start >/dev/null 2>&1 || true
}

stop_takeover() {
    stop_pns || return 1
    stop_watchdog
    stop_mico || return 1
    stop_agent_process
    unprotect_speech_socket || return 1
    restore_native_files || return 1
    [ -z "$(pns_pids)" ] || return 1
    [ -z "$(mico_pids)" ] || return 1
    ! pid_is_running || return 1
    ! speech_is_protected
}

acquire_lock() {
    mkdir -p "$RUNTIME_DIR"
    if mkdir "$LOCK_DIR" 2>/dev/null; then
        trap 'rmdir "$LOCK_DIR" 2>/dev/null || true' EXIT INT TERM
        return 0
    fi
    fail "another launcher operation is in progress"
}

release_lock() {
    trap - EXIT INT TERM
    rmdir "$LOCK_DIR" 2>/dev/null || true
}

start_agent() {
    touch /data/mipns/no_wakeup_tone 2>/dev/null || true
    ensure_ssh_key
    ensure_ota_cron
    stop_legacy_open_xiaoai
    acquire_lock || return 1
    if pid_is_running && pns_is_overlaid && speech_is_protected; then
        log "already running with PID $(cat "$PID_FILE")"
        return 0
    fi
    rm -f "$PID_FILE"

    [ -x "$AGENT_BIN" ] || fail "agent binary missing: $AGENT_BIN" || return 1
    SERVER_URL=$(cat "$SERVER_FILE" 2>/dev/null | tr -d '\r\n')
    [ -n "$SERVER_URL" ] || fail "missing server URL in $SERVER_FILE" || return 1

    if ! stop_takeover; then
        fail "failed to clean up previous runtime takeover"
        return 1
    fi

    patch_pns_runtime || {
        rollback_start
        fail "failed to install runtime pns PCM override"
        return 1
    }
    rm -f "$SPEECH_SOCKET" || {
        rollback_start
        fail "failed to remove old speech.usock"
        return 1
    }

    if [ -f "$AGENT_LOG" ] && [ "$(wc -c < "$AGENT_LOG")" -gt 524288 ]; then
        tail -c 65536 "$AGENT_LOG" > "${AGENT_LOG}.tmp" && mv "${AGENT_LOG}.tmp" "$AGENT_LOG"
    fi

    log "starting $AGENT_BIN"
    (
        trap '' HUP
        REALTIME_WS_URL="$SERVER_URL" \
        DEVICE_ID="${DEVICE_ID:-$(cat /data/homecortex/device_id.txt 2>/dev/null || echo 02:00:00:00:00:01)}" \
        SCHEME_A_WINDOW_MS="${SCHEME_A_WINDOW_MS:-480}" \
        SPEECH_RMS_THRESHOLD="${SPEECH_RMS_THRESHOLD:-550}" \
        FOLLOWUP_IDLE_SECS="${FOLLOWUP_IDLE_SECS:-12}" \
        exec "$AGENT_BIN"
    ) </dev/null >>"$AGENT_LOG" 2>&1 &
    agent_pid=$!
    printf '%s\n' "$agent_pid" >"$PID_FILE"

    if ! wait_for_agent_socket "$agent_pid"; then
        rollback_start
        fail "agent did not bind speech.usock within ${START_TIMEOUT}s; see $AGENT_LOG"
        return 1
    fi
    expected_inode=$(socket_inode || true)
    if [ -z "$expected_inode" ] || ! protect_speech_socket; then
        rollback_start
        fail "failed to self-bind-mount protect speech.usock"
        return 1
    fi
    if [ "$(socket_inode || true)" != "$expected_inode" ]; then
        rollback_start
        fail "speech.usock inode changed during mount"
        return 1
    fi
    if ! start_protected_mico "$expected_inode"; then
        rollback_start
        return 1
    fi
    if ! "$PNS_INIT" start >/dev/null 2>&1; then
        rollback_start
        fail "failed to start pns with PCM runtime override"
        return 1
    fi
    if ! wait_for_pcm_frontend; then
        rollback_start
        return 1
    fi
    sleep 2
    if ! kill -0 "$agent_pid" 2>/dev/null; then
        rollback_start
        fail "agent exited after PCM frontend started; see $AGENT_LOG"
        return 1
    fi
    if ! start_watchdog "$agent_pid"; then
        rollback_start
        fail "failed to start watchdog"
        return 1
    fi

    log "started cleanly with PID $agent_pid (PCM frontend + speech.usock protected + OTA blocked)"
}

stop_agent() {
    acquire_lock || return 1
    stop_takeover || true
    start_native_mico || true
    "$PNS_INIT" start >/dev/null 2>&1 || true
    log "stopped and restored native speech frontend"
}

status_agent() {
    if pid_is_running && pns_is_overlaid && speech_is_protected; then
        log "running PID=$(cat "$PID_FILE") pns_pcm=yes speech_protected=yes"
        return 0
    fi
    log "not running or incomplete takeover"
    return 1
}

command=${1:-start}
case "$command" in
    start) start_agent ;;
    ensure)
        if ! (pid_is_running && pns_is_overlaid && speech_is_protected); then
            start_agent >>"$LAUNCHER_LOG" 2>&1
        fi
        ;;
    stop) stop_agent ;;
    restart)
        acquire_lock && stop_takeover && release_lock && start_agent
        ;;
    status) status_agent ;;
    *)
        echo "usage: $0 {start|stop|restart|status|ensure}" >&2
        exit 2
        ;;
esac
