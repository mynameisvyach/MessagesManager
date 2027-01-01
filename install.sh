#!/usr/bin/env bash
set -euo pipefail

bots_dir=/home/TelegramBots
app_dir=$bots_dir/MessagesManager
unit=messages-manager.service
repo_archive=https://github.com/mynameisvyach/MessagesManager/archive/refs/heads/main.tar.gz
supplied_config=
reuse_config=false

fail() {
    printf 'Ошибка: %s\n' "$*" >&2
    exit 1
}

install_music_runtime() {
    local name executable version arch checksum archive archive_name binary_name
    local service_path="$app_dir/.venv/bin:/usr/local/bin:/usr/bin:/bin"
    for name in deno node; do
        executable=$(PATH="$service_path" command -v "$name") || continue
        version=$(as_service_user "$executable" --version 2>/dev/null) || continue
        if [[ "$name" == deno && "$version" =~ ^deno[[:blank:]]+([0-9]+)\.([0-9]+)\. ]]; then
            if ((BASH_REMATCH[1] > 2 || (BASH_REMATCH[1] == 2 && BASH_REMATCH[2] >= 3))); then
                return
            fi
        elif [[ "$name" == node && "$version" =~ ^v([0-9]+)\. ]] && ((BASH_REMATCH[1] >= 22)); then
            return
        fi
    done

    case "$(uname -m)" in
        x86_64) arch=x64; checksum=d97f6cf3dcda8aac8401ffc168b0e6b6debb387a10816752e40e4bc88de33fa2 ;;
        aarch64|arm64) arch=arm64; checksum=2c80687029b236cb3db838be270e061391b6cee0bf32ac9aa303a3f15c405152 ;;
        armv7l) arch=armv7l; checksum=94948a384274ed827f2c4cdb0e1c0a903fea0dd115d3b26b7118d40df06c6eb7 ;;
        ppc64le) arch=ppc64le; checksum=3203ee4dab9ec56bdc61b322156af7b97e0c786eff2585485fdf6fb80d6f3d6c ;;
        s390x) arch=s390x; checksum=d0e001d6aed2ffddf3b148082732b30426d47e8f1f93bf39403e602545289245 ;;
        *)
            printf 'Для музыки на этой архитектуре установите Deno 2.3+ или Node.js 22+.\n' >&2
            return
            ;;
    esac

    binary_name="node-v22.24.0-linux-$arch"
    archive_name="$binary_name.tar.xz"
    archive="$stage/$archive_name"
    printf 'Устанавливаю Node.js 22 для музыки…\n'
    curl -fSsL --retry 2 -o "$archive" "https://nodejs.org/dist/v22.24.0/$archive_name"
    printf '%s  %s\n' "$checksum" "$archive" | sha256sum --status --check \
        || fail 'Контрольная сумма Node.js не совпала.'
    tar -xJOf "$archive" "$binary_name/bin/node" > "$stage/node"
    install -m 0755 -o "$user_name" -g "$group_name" "$stage/node" "$app_dir/.venv/bin/node"
    as_service_user "$app_dir/.venv/bin/node" -e 'if (21 * 2 !== 42) process.exit(1)' \
        || fail 'Node.js не запускается на этой системе.'
}

while (($#)); do
    case "$1" in
        --config)
            (($# >= 2)) || fail 'После --config нужен путь к файлу.'
            supplied_config=$2
            shift 2
            ;;
        -h|--help)
            printf 'bash install.sh [--config /путь/к/config.py]\n'
            exit 0
            ;;
        *)
            fail "Неизвестный параметр: $1"
            ;;
    esac
done

command -v systemctl >/dev/null || fail 'Для установки требуется systemd.'
if ((EUID != 0)); then
    command -v sudo >/dev/null || fail 'Для установки службы требуется sudo.'
fi

as_root() {
    if ((EUID == 0)); then
        "$@"
    else
        sudo "$@"
    fi
}

as_service_user() {
    if ((EUID == 0)) && [[ "$user_name" != root ]]; then
        runuser -u "$user_name" -- "$@"
    else
        "$@"
    fi
}

if [[ -n "$supplied_config" && ! -r "$supplied_config" ]]; then
    fail "Файл конфигурации не найден: $supplied_config"
fi

python_bin=$(command -v python3.12 || command -v python3 || true)
[[ -n "$python_bin" ]] && "$python_bin" -c 'import sys; sys.exit(sys.version_info < (3, 12))' \
    || fail 'Установи Python 3.12 или новее.'

packages=()
if ! "$python_bin" -c 'import ensurepip' >/dev/null 2>&1; then
    version=$("$python_bin" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
    packages+=("python$version-venv")
fi
if ! command -v ffmpeg >/dev/null || ! command -v ffprobe >/dev/null; then
    packages+=(ffmpeg)
fi
if ! command -v xz >/dev/null; then
    packages+=(xz-utils)
fi
if ! command -v curl >/dev/null; then
    packages+=(curl)
fi
if ((${#packages[@]})); then
    command -v apt-get >/dev/null || fail "Установи зависимости: ${packages[*]}."
    as_root apt-get update
    as_root apt-get install -y -- "${packages[@]}"
fi

umask 077
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT

printf 'Скачиваю Messages Manager…\n'
curl -fSsL --retry 2 -H 'Cache-Control: no-cache' -o "$stage/source.tar.gz" "$repo_archive"
mkdir "$stage/source"
tar -xzf "$stage/source.tar.gz" -C "$stage/source" --strip-components=1
for file in main.py config.example.py requirements.txt; do
    [[ -s "$stage/source/$file" ]] || fail "В архиве отсутствует $file."
done

if [[ -n "$supplied_config" ]]; then
    cp -- "$supplied_config" "$stage/config.py"
elif [[ -f "$app_dir/config.py" ]]; then
    cp -- "$app_dir/config.py" "$stage/config.py"
    reuse_config=true
elif [[ -f MessagesManager.config.py ]]; then
    cp -- MessagesManager.config.py "$stage/config.py"
else
    if ! { read -r -p 'Путь к готовому config.py (Enter — настроить с нуля): ' config_path </dev/tty; }; then
        fail 'Для запуска без терминала передай файл через --config.'
    fi
    if [[ -n "$config_path" ]]; then
        [[ -r "$config_path" ]] || fail "Файл конфигурации не найден: $config_path"
        cp -- "$config_path" "$stage/config.py"
    else
        read -r -s -p 'Токен Telegram-бота: ' bot_token </dev/tty
        printf '\n' >&2
        read -r -p 'Telegram ID админов (через пробел): ' admins </dev/tty
        read -r -p 'ID группы с темами (Enter — пропустить): ' forum </dev/tty
        music=
        ideas=
        if [[ -n "$forum" && "$forum" != 0 ]]; then
            read -r -p 'ID темы музыки: ' music </dev/tty
            read -r -p 'ID темы идей: ' ideas </dev/tty
        fi
        printf '%s\n' "$bot_token" "$admins" "$forum" "$music" "$ideas" |
            "$python_bin" -c '
from pathlib import Path
import sys

token, admins, forum, music, ideas = (sys.stdin.readline().strip() for _ in range(5))
try:
    settings = {
        "BOT_TOKEN": token,
        "ADMIN_ID": [int(item) for item in admins.replace(",", " ").split()],
        "FORUM_CHAT_ID": int(forum or 0),
        "MUSIC_TOPIC_ID": int(music or 0),
        "IDEAS_TOPIC_ID": int(ideas or 0),
    }
except ValueError:
    sys.exit("ID должны быть целыми числами.")
template = Path(sys.argv[1]).read_text()
lines = []
for line in template.splitlines():
    name = line.partition(" = ")[0]
    lines.append(f"{name} = {settings[name]!r}" if name in settings else line)
Path(sys.argv[2]).write_text("\n".join(lines) + "\n")
' "$stage/source/config.example.py" "$stage/config.py"
        unset bot_token
    fi
fi

user_name=$(id -un)
group_name=$(id -gn)
[[ ! -L "$app_dir" ]] || fail "$app_dir указывает на символическую ссылку."
if [[ -e "$app_dir" ]]; then
    if ((EUID == 0)); then
        user_name=$(stat -c '%U' -- "$app_dir")
        group_name=$(stat -c '%G' -- "$app_dir")
    elif [[ ! -O "$app_dir" ]]; then
        fail "Повторную установку запусти от владельца $app_dir или от root."
    fi
fi

as_service_user "$python_bin" -c '
import re
import sys

config = {"__file__": sys.argv[1], "__name__": "config"}
try:
    exec(compile(sys.stdin.read(), sys.argv[1], "exec"), config)
except Exception:
    sys.exit("Не удалось прочитать config.py.")
token = config.get("BOT_TOKEN", "")
admins = config.get("ADMIN_ID")
if not isinstance(token, str) or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
    sys.exit("Укажи действительный BOT_TOKEN в config.py.")
if not isinstance(admins, (list, tuple, set)) or not admins or not all(type(uid) is int and uid > 0 for uid in admins):
    sys.exit("Укажи положительные Telegram ID в ADMIN_ID.")
' "$app_dir/config.py" < "$stage/config.py"

as_root mkdir -p -m 0755 -- "$bots_dir"
as_root install -d -m 0750 -o "$user_name" -g "$group_name" "$app_dir"

printf 'Устанавливаю Python-зависимости…\n'
install -m 0644 -o "$user_name" -g "$group_name" "$stage/source/requirements.txt" "$app_dir/requirements.txt"
if [[ ! -x "$app_dir/.venv/bin/python" ]]; then
    as_service_user "$python_bin" -m venv "$app_dir/.venv"
fi
as_service_user "$app_dir/.venv/bin/python" -m pip install --disable-pip-version-check -r "$app_dir/requirements.txt"
install_music_runtime
install -m 0644 -o "$user_name" -g "$group_name" "$stage/source/main.py" "$app_dir/main.py"
if ! "$reuse_config"; then
    install -m 0600 -o "$user_name" -g "$group_name" "$stage/config.py" "$app_dir/config.py"
fi

# Only the exact shutdown command may run without a password.
if [[ "$user_name" != root ]]; then
    [[ -x /usr/bin/sudo && -x /usr/sbin/visudo ]] || fail 'Для /off установите пакет sudo.'
    printf '#%s ALL=(root) NOPASSWD: /usr/bin/systemctl poweroff\n' "$(id -u "$user_name")" > "$stage/poweroff"
    as_root /usr/sbin/visudo -cf "$stage/poweroff"
    as_root install -o root -g root -m 0440 "$stage/poweroff" /etc/sudoers.d/messages-manager-poweroff
fi

cat > "$stage/$unit" <<UNIT
[Unit]
Description=Message Manager Telegram bot
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=$user_name
WorkingDirectory=$app_dir
ExecStart=$app_dir/.venv/bin/python $app_dir/main.py
Restart=always
RestartSec=5
UMask=0077

[Install]
WantedBy=multi-user.target
UNIT

as_root install -m 0644 "$stage/$unit" "/etc/systemd/system/$unit"
as_root systemctl daemon-reload
as_root systemctl enable "$unit"
as_root systemctl restart "$unit"
sleep 2
if ! systemctl is-active --quiet "$unit"; then
    fail "Служба не запустилась. Посмотри журнал: journalctl -u $unit -n 50"
fi

if "$reuse_config"; then
    printf '\nMessages Manager обновлён. Настройки и базы сохранены.\n'
else
    printf '\nMessages Manager запущен. Автозапуск включён.\n'
fi
printf 'Статус: systemctl status %s\n' "$unit"
printf 'Логи:   journalctl -u %s -f\n' "$unit"
