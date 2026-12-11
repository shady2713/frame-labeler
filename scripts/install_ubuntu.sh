#!/usr/bin/env bash
set -euo pipefail

project_dir=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
if [[ ! -r /etc/os-release ]]; then
    printf '%s\n' '需要 Ubuntu 22.04 或 24.04。' >&2
    exit 1
fi
source /etc/os-release
if [[ ${ID:-} != ubuntu || ( ${VERSION_ID:-} != 22.04 && ${VERSION_ID:-} != 24.04 ) ]]; then
    printf '%s\n' '仅支持 Ubuntu 22.04 或 24.04。' >&2
    exit 1
fi

missing=()
if ! command -v python3 >/dev/null ||
    ! python3 -c 'import sys; raise SystemExit(sys.version_info < (3, 10))'; then
    printf '%s\n' '需要 Python 3.10 或更高版本。' >&2
    missing+=(python3 python3-venv)
elif ! python3 -c 'import venv, ensurepip' 2>/dev/null; then
    missing+=(python3-venv)
fi
if ! command -v ffmpeg >/dev/null || ! command -v ffprobe >/dev/null; then
    missing+=(ffmpeg)
fi
if ! command -v curl >/dev/null; then
    missing+=(curl)
fi
if ! command -v flock >/dev/null; then
    missing+=(util-linux)
fi
if ! command -v xdg-open >/dev/null; then
    missing+=(xdg-utils)
fi
if ! command -v zenity >/dev/null && ! command -v notify-send >/dev/null; then
    missing+=(zenity)
fi
if (("${#missing[@]}")); then
    printf '%s\n' '缺少运行依赖，请执行以下命令后重新安装。' >&2
    printf 'sudo apt install' >&2
    printf ' %s' "${missing[@]}" >&2
    printf '\n' >&2
    exit 1
fi

venv="$project_dir/.venv"
if ! python3 -m venv "$venv"; then
    printf '%s\n' '创建虚拟环境失败，请查看上方错误。若缺少 ensurepip，请执行 sudo apt install python3-venv。' >&2
    exit 1
fi
"$venv/bin/python" -m pip install "$project_dir"

config_dir="$HOME/.config/frame-labeler"
applications_dir="$HOME/.local/share/applications"
desktop_dir=$(xdg-user-dir DESKTOP 2>/dev/null) || desktop_dir="$HOME/Desktop"
if [[ "$desktop_dir" != /* || "$desktop_dir" == "$HOME" ]]; then
    desktop_dir="$HOME/Desktop"
fi
mkdir -p -- "$config_dir" "$applications_dir" "$desktop_dir"
env_file="$config_dir/launcher.env"
if [[ ! -e "$env_file" && ! -L "$env_file" ]]; then
    (
        umask 077
        set -o noclobber
        cat > "$env_file" <<'ENV'
HOST=127.0.0.1
PORT=8765
DATA_DIR="$HOME/frame-labeler-data"

# For controlled LAN access, bind the server to its specific private NIC address.
# Example: HOST=192.168.1.10
# Restrict access to the allowed subnet and the configured port.
# Example: sudo ufw allow from 192.168.1.0/24 to 192.168.1.10 port 8765 proto tcp
ENV
    )
fi

chmod +x -- "$project_dir/scripts/launch_frame_labeler.sh"
launch_path="$project_dir/scripts/launch_frame_labeler.sh"
launch_path=${launch_path//%/%%}
launch_path=${launch_path//\\/\\\\}
launch_path=${launch_path//\"/\\\"}
launch_path=${launch_path//\$/\\\$}
backtick=$'\x60'
launch_path=${launch_path//"$backtick"/\\$backtick}
launch_path=${launch_path//\\/\\\\}
entry="$applications_dir/frame-labeler.desktop"
cat > "$entry" <<DESKTOP
[Desktop Entry]
Type=Application
Name=frame-labeler
Exec="$launch_path"
Icon=applications-graphics
Terminal=false
Categories=Graphics;
DESKTOP
install -m 755 -- "$entry" "$desktop_dir/frame-labeler.desktop"
printf '安装完成：%s\n若桌面提示禁用启动，请右键图标并选择“允许启动”。\n' "$desktop_dir/frame-labeler.desktop"
