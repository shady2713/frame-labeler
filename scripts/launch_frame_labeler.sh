#!/usr/bin/env bash
set -euo pipefail
if [[ -n "${LC_ALL:-}" ]]; then
    export LANG="${LANG:-$LC_ALL}"
    export LC_CTYPE="${LC_CTYPE:-$LC_ALL}"
    export LC_MESSAGES="${LC_MESSAGES:-$LC_ALL}"
    unset LC_ALL
fi
export LC_NUMERIC=C

project_dir=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
env_file="${LAUNCHER_ENV_FILE:-$HOME/.config/frame-labeler/launcher.env}"

fail() {
    exec 9>&-
    local message="$1"$'\n'"配置：$env_file"$'\n'"日志：$LOG_FILE"
    printf '%s\n' "$message" >&2
    if [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]] && command -v zenity >/dev/null; then
        zenity --error --no-markup --title="frame-labeler" --text="$message" || true
    elif [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]] && command -v notify-send >/dev/null; then
        notify-send --urgency=critical "frame-labeler" "$message" || true
    fi
    exit 1
}

LOG_FILE="${DATA_DIR:-$HOME/frame-labeler-data}/logs/server.log"
if [[ -e "$env_file" ]]; then
    source "$env_file" || fail "无法读取启动配置。"
fi
HOST=${HOST:-127.0.0.1}
PORT=${PORT:-8765}
DATA_DIR=${DATA_DIR:-$HOME/frame-labeler-data}
if [[ "$DATA_DIR" == "~" ]]; then
    DATA_DIR="$HOME"
elif [[ "$DATA_DIR" == "~/"* ]]; then
    DATA_DIR="$HOME/${DATA_DIR#\~/}"
fi
if [[ "$DATA_DIR" != /* ]]; then
    fail "DATA_DIR 必须为绝对路径，当前为：$DATA_DIR"
fi
resolved_data_dir=$(realpath -m "$DATA_DIR" 2>/dev/null || printf '%s' "$DATA_DIR")
resolved_home=$(realpath -m "$HOME" 2>/dev/null || printf '%s' "$HOME")
if [[ -z "$resolved_data_dir" || "$resolved_data_dir" == "/" || "$resolved_data_dir" == "$resolved_home" ]]; then
    fail "DATA_DIR 不能指向根目录或用户家目录（避免启动清理误删个人文件）：$resolved_data_dir"
fi
DATA_DIR="$resolved_data_dir"
export HOST PORT DATA_DIR
if [[ -n "${ALLOWED_HOSTS+x}" ]]; then
    export ALLOWED_HOSTS
fi
LOG_FILE="$DATA_DIR/logs/server.log"

if [[ ! "$PORT" =~ ^[0-9]{1,5}$ ]] || ((10#$PORT < 1 || 10#$PORT > 65535)); then
    fail "PORT 必须是 1–65535 之间的端口号。"
fi
PORT=$((10#$PORT))
if ! command -v curl >/dev/null || ! command -v flock >/dev/null ||
    ! command -v python3 >/dev/null; then
    fail "缺少 curl、flock 或 python3，请先运行安装脚本。"
fi
expected_data_dir_id=$(python3 -c '
import hashlib, pathlib, sys
print(hashlib.sha256(str(pathlib.Path(sys.argv[1]).expanduser().resolve()).encode("utf-8")).hexdigest()[:16])
' "$DATA_DIR")

case "$HOST" in
    0.0.0.0|::) PROBE_HOST=127.0.0.1 ;;
    *) PROBE_HOST="$HOST" ;;
esac
url_host="$PROBE_HOST"
if [[ "$url_host" == *:* ]]; then
    url_host="[$url_host]"
fi
service_url="http://$url_host:$PORT"

probe_service() {
    local response http_code body
    response=$(curl --noproxy '*' --silent --max-time "$1" \
        --write-out $'\n%{http_code}' "$service_url/api/health") || return 1
    http_code="${response##*$'\n'}"
    body="${response%$'\n'*}"
    if [[ "$http_code" != 200 && "$http_code" != 503 ]]; then
        return 2
    fi
    python3 -c '
import json
import sys

http_code = sys.argv[1]
expected_id = sys.argv[2]
try:
    body = json.load(sys.stdin)
except ValueError:
    raise SystemExit(2)
if not isinstance(body, dict) or body.get("service") != "frame-labeler":
    raise SystemExit(2)
if body.get("data_dir_id") != expected_id:
    raise SystemExit(4)
if http_code == "503":
    if body.get("status") != "shutting_down":
        raise SystemExit(2)
    raise SystemExit(5 if body.get("shutdown_retryable") is True else 3)
if body.get("status") == "shutting_down":
    raise SystemExit(5 if body.get("shutdown_retryable") is True else 3)
raise SystemExit(0)
' "$http_code" "$expected_data_dir_id" <<< "$body"
}

open_browser() {
    if [[ "${FRAME_LABELER_NO_BROWSER:-0}" != 1 ]]; then
        xdg-open "$service_url" </dev/null >/dev/null 2>&1 9>&- &
    fi
}

wait_for_service() {
    local child_pid="${1:-}" initial_time="${2:-${EPOCHREALTIME//[^0-9]/}}" current_time remaining
    local probe_time result
    while true; do
        current_time="${EPOCHREALTIME//[^0-9]/}"
        remaining=$((10#$initial_time + 20000000 - 10#$current_time))
        if ((remaining <= 0)); then
            fail "等待服务就绪超时（20 秒）。"
        fi
        if ((remaining >= 1000000)); then
            probe_time=1
        else
            printf -v probe_time '0.%06d' "$remaining"
        fi
        result=0
        probe_service "$probe_time" || result=$?
        case "$result" in
            0) exec 9>&-; open_browser; return 0 ;;
            2) fail "端口 $PORT 已被其他服务占用。" ;;
            4) fail "端口 $PORT 已被另一个数据目录（DATA_DIR）的 frame-labeler 实例占用，请更换端口或先关闭该实例。" ;;
            5) fail "当前数据目录的服务停服尚未完成（可重试停服），请检查磁盘空间后重试停服或查看日志。" ;;
        esac

        if [[ -n "$child_pid" ]]; then
            if ! kill -0 "$child_pid" 2>/dev/null; then
                local recent_log current_size effective_offset
                current_size=$(stat -c %s -- "$LOG_FILE" 2>/dev/null || echo 0)
                effective_offset=$log_offset
                if ((current_size < effective_offset)); then
                    effective_offset=0
                fi
                recent_log=$(tail -c "+$((effective_offset + 1))" -- "$LOG_FILE" 2>/dev/null | tail -n 12 || true)
                if [[ "${recent_log,,}" == *"address already in use"* ]]; then
                    fail "端口 $PORT 已被其他服务占用。"$'\n'"$recent_log"
                fi
                fail "服务启动失败。${recent_log:+$'\n'$recent_log}"
            fi
        elif flock -n 9; then
            return 10
        fi

        current_time="${EPOCHREALTIME//[^0-9]/}"
        remaining=$((10#$initial_time + 20000000 - 10#$current_time))
        if ((remaining > 250000)); then
            sleep 0.25
        elif ((remaining > 0)); then
            printf -v probe_time '0.%06d' "$remaining"
            sleep "$probe_time"
        fi
    done
}

if [[ -L "$DATA_DIR/logs" || -L "$LOG_FILE" ]]; then
    fail "日志路径不能为符号链接。"
fi
mkdir -p -- "$DATA_DIR/logs" || fail "无法创建数据目录。"
if [[ -L "$DATA_DIR/logs" || -L "$LOG_FILE" ]]; then
    fail "日志路径不能为符号链接。"
fi
if [[ -L "$DATA_DIR/frame-labeler.lock" ]]; then
    fail "单实例锁文件不能为符号链接。"
fi
old_umask=$(umask)
umask 077
exec 9>>"$DATA_DIR/frame-labeler.lock" || {
    umask "$old_umask"
    fail "无法打开单实例锁文件。"
}
umask "$old_umask"

launch_start="${EPOCHREALTIME//[^0-9]/}"
if ! flock -n 9; then
    wait_result=0
    wait_for_service "" "$launch_start" || wait_result=$?
    if ((wait_result == 0)); then
        exit 0
    fi
fi

while true; do
    result=0
    probe_service 1 || result=$?
    case "$result" in
        0) exec 9>&-; open_browser; exit 0 ;;
        1) break ;;
        2) fail "端口 $PORT 已被其他服务占用。" ;;
        4) fail "端口 $PORT 已被另一个数据目录（DATA_DIR）的 frame-labeler 实例占用，请更换端口或先关闭该实例。" ;;
        5) fail "当前数据目录的服务停服尚未完成（可重试停服），请检查磁盘空间后重试停服或查看日志。" ;;
        3)
            current_time="${EPOCHREALTIME//[^0-9]/}"
            remaining=$((10#$launch_start + 20000000 - 10#$current_time))
            if ((remaining <= 0)); then
                fail "等待服务就绪超时（20 秒）。"
            fi
            if ((remaining > 250000)); then
                sleep 0.25
            else
                printf -v probe_time '0.%06d' "$remaining"
                sleep "$probe_time"
            fi
            ;;
    esac
done

python="$project_dir/.venv/bin/python"
[[ -x "$python" ]] || fail "未找到项目虚拟环境，请先运行安装脚本。"
touch -- "$LOG_FILE" || fail "无法写入服务日志。"
log_offset=$(stat -c %s -- "$LOG_FILE")
FRAME_LABELER_LOCK_FD=9 nohup "$python" -m frame_labeler </dev/null >>"$LOG_FILE" 2>&1 &
server_pid=$!
exec 9>&-
wait_for_service "$server_pid" "$launch_start"
