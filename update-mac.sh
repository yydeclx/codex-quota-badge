#!/bin/sh
set -eu
[ "$#" -eq 1 ] && [ -n "$1" ] || { echo "用法  sh update-mac.sh /原安装目录" >&2; exit 2; }
root=$(CDPATH= cd -- "$(dirname "$0")" && pwd -P)
exec /bin/sh "$root/install-mac.sh" --update "$1"
