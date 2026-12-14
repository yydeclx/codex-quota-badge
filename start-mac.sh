#!/bin/sh
set -eu
umask 077
root=$(CDPATH= cd -- "$(dirname "$0")" && pwd -P)
[ "$(uname -s)" = Darwin ] || { echo "仅支持 macOS" >&2; exit 1; }
cd "$root"
missing() { echo "请先在安装目录运行 sh install-mac.sh" >&2; exit 1; }
[ -f .mac-env/current ] || missing
IFS= read -r name < .mac-env/current || missing
case "$name" in ""|*[!A-Za-z0-9_-]*) missing ;; esac
python="$root/.mac-env/$name/bin/python"
[ -x "$python" ] || missing
exec "$python" -I -B "$root/mac_sidebar.py" "$@"
