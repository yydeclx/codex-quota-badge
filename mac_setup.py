"""Install the macOS bridge locally, and apply updates without touching user data."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import os
import platform
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
PROGRAM = (
    "version.py", "sidebar_data.py", "sidebar_supervisor.py", "quota_badge.py",
    "quota_accounting.py", "quota_attribution.py", "quota_native_evidence.py",
    "mac_model.py", "mac_codex.py", "mac_app.py", "mac_sidebar.py", "mac_setup.py",
    "requirements-mac.txt", "install-mac.sh", "start-mac.sh", "update-mac.sh", "MACOS.md",
)
# Tests ship in the Mac-specific download so a second machine can verify its copy.
MAC_TESTS = ("test_mac_model.py", "test_mac_codex.py", "test_mac_setup.py", "test_mac_app.py")


def check_platform():
    if sys.platform != "darwin":
        raise RuntimeError("此入口仅适用于 macOS")
    if platform.python_implementation() != "CPython" or not (3, 10) <= sys.version_info[:2] <= (3, 15):
        raise RuntimeError("请使用 CPython 3.10–3.15 的常规版本")
    arch = platform.machine()
    translated = subprocess.run(["/usr/sbin/sysctl", "-in", "sysctl.proc_translated"],
                                capture_output=True, text=True, timeout=3).stdout.strip()
    if arch not in ("arm64", "x86_64") or translated == "1":
        raise RuntimeError("Apple Silicon 请使用原生 arm64 Python 和终端，关闭 Rosetta")
    return arch


@contextmanager
def exclusive(root):
    """A crash releases the kernel lock. Never signal a PID or remove the lock file."""
    import fcntl
    fd = os.open(root/".mac-sidebar.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("本目录的插件已启动或正在安装。更新前请从菜单栏退出插件") from None
        yield
    finally:
        os.close(fd)


def _regular(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"拒绝替换链接或非普通文件 {path.name}")


def _folder(path):
    if path.is_symlink():
        raise ValueError(f"目录不能为符号链接 {path.name}")
    path.mkdir(exist_ok=True)
    return path


def _replace(src, dest):
    _regular(dest)
    fd, name = tempfile.mkstemp(dir=dest.parent, prefix=".mac-update-")
    os.close(fd)
    try:
        shutil.copy2(src, name)
        os.replace(name, dest)
    finally:
        Path(name).unlink(missing_ok=True)


def validate_files(root, names=PROGRAM):
    for name in names:
        path = root/name
        _regular(path)
        if not path.is_file():
            raise ValueError(f"缺少文件 {name}")
        if name.endswith(".py"):
            compile(path.read_bytes(), name, "exec")
        elif name.endswith(".sh"):
            if b"\r" in path.read_bytes():
                raise ValueError(f"请使用 LF 换行 {name}")


def _prepare_env(target, arch):
    """Select only after successful import checks. Never replace an active venv."""
    parent = _folder(target/".mac-env")
    requirements = ROOT/"requirements-mac.txt"
    digest = hashlib.sha256(requirements.read_bytes()).hexdigest()[:12]
    key = f"py{sys.version_info.major}{sys.version_info.minor}-{arch}-{digest}"
    env = parent/key
    if env.is_symlink():
        raise ValueError("Python 环境路径不能为链接")
    python = env/"bin/python"
    if not (env/".ready").is_file() or not python.is_file():
        if env.exists():
            # Preserve an old or interrupted installation for inspection.
            env = Path(tempfile.mkdtemp(prefix=key+"-", dir=parent))
            python = env/"bin/python"
        subprocess.run([sys.executable, "-I", "-m", "venv", str(env)], check=True)
        subprocess.run([str(python), "-I", "-m", "pip", "--disable-pip-version-check",
                        "install", "--only-binary=:all:", "--require-hashes",
                        "-r", str(requirements)], check=True)
    _check(python, ROOT)
    (env/".ready").touch()
    return python


def _check(python, root):
    subprocess.run([str(python), "-I", "-B", str(root/"mac_sidebar.py"), "--check"],
                   check=True, timeout=30, cwd=root)


def _activate(python):
    env = python.parent.parent
    dest = env.parent/"current"
    _regular(dest)
    with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=env.parent,
                                     delete=False) as out:
        out.write(env.name+"\n")
    try:
        os.replace(out.name, dest)
    finally:
        Path(out.name).unlink(missing_ok=True)


def validate_target(source, target):
    if not target.is_dir() or target == source or source in target.parents or target in source.parents:
        raise ValueError("请分别使用新版解压目录和已有 Mac 安装目录")
    for name in ("mac_sidebar.py", "start-mac.sh", "sidebar-config.json", "version.py"):
        _regular(target/name)
        if not (target/name).is_file():
            raise ValueError("目标不是已有的 Mac 额度插件目录")
    if (target/".git").exists():
        raise ValueError("目标为 Git 源码目录。请先保存本地修改，按 MACOS.md 的源码方法更新")


def deploy(source, target, python):
    """Replace exactly the Mac payload. The caller owns the target's exclusive lock."""
    validate_target(source, target)
    names = PROGRAM + tuple(n for n in MAC_TESTS if (source/n).is_file())
    validate_files(source, names)
    for name in names:
        _regular(target/name)
    parent = _folder(target/".update-backups")
    backup = Path(tempfile.mkdtemp(prefix="mac-", dir=parent))
    for name in names:
        if (target/name).is_file():
            shutil.copy2(target/name, backup/name)
    changed = []
    try:
        for name in names:
            _replace(source/name, target/name)
            changed.append(name)
        validate_files(target, names)
        _check(python, target)
        _activate(python)
    except BaseException:
        for name in reversed(changed):
            if (backup/name).is_file():
                _replace(backup/name, target/name)
            else:
                (target/name).unlink(missing_ok=True)
        raise
    return backup


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--update", type=Path)
    args = parser.parse_args()
    arch = check_platform()
    validate_files(ROOT)
    target = args.update.resolve() if args.update else ROOT
    if args.update:
        validate_target(ROOT, target)
    with exclusive(target):
        python = _prepare_env(target, arch)
        if args.update:
            print("原程序备份在", deploy(ROOT, target, python))
        else:
            _activate(python)
    print(f"安装检查通过 ({arch})。在安装目录运行 sh start-mac.sh")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, SyntaxError, subprocess.SubprocessError) as error:
        sys.exit(f"安装未完成，请检查安装环境。{error}")
