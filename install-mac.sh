#!/bin/sh
set -eu
umask 077
root=$(CDPATH= cd -- "$(dirname "$0")" && pwd -P)
[ "$(uname -s)" = Darwin ] || { echo "仅支持 macOS" >&2; exit 1; }
arch=$(uname -m)
if [ "$(/usr/sbin/sysctl -in hw.optional.arm64 2>/dev/null || :)" = 1 ]; then
    arch=arm64
fi
# Check the actual Python process architecture, including universal2 / Rosetta.
usable() {
    [ -x "$1" ] && "$1" -I -c '
import platform, sys, sysconfig
ok = (sys.platform == "darwin" and platform.machine() == sys.argv[1]
      and sys.implementation.name == "cpython" and not sysconfig.get_config_var("Py_GIL_DISABLED")
      and (3, 10) <= sys.version_info[:2] <= (3, 15))
sys.exit(0 if ok else 1)' "$arch"
}
if [ -n "${QUOTA_PYTHON:-}" ]; then
    usable "$QUOTA_PYTHON" || { echo "QUOTA_PYTHON 不是可用的 $arch 版 Python 3.10–3.15" >&2; exit 1; }
    exec "$QUOTA_PYTHON" -I -B "$root/mac_setup.py" "$@"
fi
for py in /opt/homebrew/bin/python3 /Library/Frameworks/Python.framework/Versions/Current/bin/python3 \
          /usr/local/bin/python3 "$(command -v python3 || :)" /opt/homebrew/bin/python3.*; do
    case "$py" in ""|/usr/bin/python3|*-config) continue ;; esac
    if usable "$py"; then
        exec "$py" -I -B "$root/mac_setup.py" "$@"
    fi
done
echo "请先安装原生 $arch CPython 3.10–3.15，或设置 QUOTA_PYTHON 为解释器绝对路径。详见 MACOS.md" >&2
exit 1
