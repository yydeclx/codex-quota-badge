"""CLI for the macOS companion. Importing this module needs neither Cocoa nor Tk."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import subprocess
import sys

if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from mac_model import Preferences, selection
from mac_setup import MAC_TESTS, check_platform, exclusive
from sidebar_data import CONFIG, ROOT, find_usage_executable, validate_config
from version import PLUGIN_VERSION


def configuration(path=CONFIG):
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(config, dict) and config.get("version") == 1 and config.get("items") == []:
        # Older Mac refresh removed the last quota item. Never rewrite the user's copy.
        config["items"] = [{"id": "weekly_quota", "type": "weekly_quota", "label": "周额度"}]
    return validate_config(config)


def _available(find):
    try:
        find()
    except OSError:
        return False
    return True


def diagnose(prefs):
    """Offline. No account queries, raw paths or environment contents in output."""
    from importlib.metadata import version
    import AppKit
    import Foundation
    import Quartz
    import objc
    from mac_codex import find_codex
    from mac_app import Companion

    if not all((AppKit.NSPanel, Foundation.NSTimer, Quartz.CGWindowListCopyWindowInfo,
                objc.IBAction, Companion)):
        raise RuntimeError("缺少 macOS 原生组件")
    print(json.dumps({
        "version": PLUGIN_VERSION, "machine": platform.machine(),
        "python": platform.python_version(), "pyobjc": version("pyobjc-core"),
        "position": prefs.position, "source": selection(prefs.account)[0],
        "codexAvailable": _available(find_codex),
        "openCodexAvailable": _available(find_usage_executable),
    }, ensure_ascii=False))


def probe(prefs):
    """Explicit live diagnostic. Print only availability, not balances or IDs."""
    from mac_model import read_quota
    from sidebar_data import fetch_usage
    source = selection(prefs.account)
    report = {"source": source[0]}
    try:
        result = read_quota(source[0])
        if source != selection(prefs.account):
            raise ValueError("账号已变化")
        report.update(weekly=True, fiveHour=bool(result.get("fiveHour")),
                      resolved=result["quotaAccount"])
    except Exception as error:
        report.update(weekly=False, quotaError=type(error).__name__)
    try:
        result = fetch_usage()
        report.update(usage=True, partial=result["partial"])
    except Exception as error:
        report.update(usage=False, usageError=type(error).__name__)
    print(json.dumps(report))
    if not report["weekly"]:
        raise SystemExit(1)


def background(demo):
    """Return success only after the child actually enters the AppKit event loop."""
    import select
    reader, writer = os.pipe()
    try:
        args = [sys.executable, "-I", "-B", str(ROOT/"mac_sidebar.py"), "--foreground",
                "--ready-fd", str(writer)]
        if demo:
            args.append("--demo")
        try:
            child = subprocess.Popen(args, cwd=ROOT, start_new_session=True, pass_fds=(writer,),
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
        finally:
            os.close(writer)
        if select.select([reader], [], [], 20)[0] and os.read(reader, 1) == b"1":
            print("额度显示已启动。请在菜单栏调整浮条位置或退出")
            return
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=5)
        raise RuntimeError("未能启动。若插件已运行，请勿重复启动。可用 sh start-mac.sh --foreground 查看原因")
    finally:
        os.close(reader)


def main():
    parser = argparse.ArgumentParser(description="macOS 额度显示")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="仅检查环境，不请求额度")
    modes.add_argument("--smoke-test", action="store_true", help="用示例数据检查 AppKit 后退出")
    modes.add_argument("--self-test", action="store_true", help="运行 Mac 专用包或源码中的离线测试")
    modes.add_argument("--probe", action="store_true", help="实际读取所选来源，只报告可用性")
    modes.add_argument("--foreground", action="store_true", help="在前台运行，便于诊断")
    parser.add_argument("--demo", action="store_true", help="只显示示例数据，不读账号或写配置")
    parser.add_argument("--ready-fd", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    check_platform()
    config = configuration()
    prefs = Preferences.load(config)
    if args.demo and (args.check or args.probe or args.self_test):
        parser.error("--demo 仅用于示例界面")
    if args.check:
        diagnose(prefs)
    elif args.self_test:
        import unittest
        if not all((ROOT/name).is_file() for name in MAC_TESTS):
            raise RuntimeError("离线测试须使用 Mac 专用下载包或源码")
        suite = unittest.defaultTestLoader.loadTestsFromNames([Path(n).stem for n in MAC_TESTS])
        if not unittest.TextTestRunner().run(suite).wasSuccessful():
            raise SystemExit(1)
    elif args.probe:
        with exclusive(ROOT):
            probe(prefs)
    elif args.foreground or args.smoke_test:
        from mac_app import launch
        with exclusive(ROOT):
            launch(config, prefs, demo=args.demo, smoke=args.smoke_test, ready_fd=args.ready_fd)
    else:
        background(args.demo)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, TypeError, RuntimeError, ImportError, subprocess.SubprocessError) as exc:
        sys.exit(f"Mac 额度显示未启动，请检查安装环境和配置。{exc}")
