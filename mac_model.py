"""Platform-neutral model for the macOS status item and companion panel."""
from __future__ import annotations

import datetime as dt
import json
import math
import os
from dataclasses import asdict, dataclass, replace
from pathlib import Path
import queue
import tempfile
import threading
import time

from quota_attribution import account_key
from quota_badge import (QUOTA_CACHE_MAX_AGE, REFRESH_SECONDS, fetch_quota,
                         quota_selection)
from sidebar_data import (ROOT, compact_tokens, fetch_usage, item_usage,
                          sync_provider_items)

SETTINGS = ROOT / "mac-settings.json"
POSITIONS = {"top-right": "右上", "top-center": "顶部居中", "top-left": "左上",
             "bottom-right": "右下", "bottom-left": "左下", "menu": "仅菜单栏"}
ACCOUNTS = {"auto": "自动跟随", "main": "OpenCodex 登录账号",
            "secondary": "OpenCodex 当前号池成员", "codex": "Codex CLI 登录账号"}


@dataclass(frozen=True)
class Preferences:
    position: str = "top-right"
    dx: int = 0
    dy: int = 0
    account: str = "auto"
    compact: bool = False

    def __post_init__(self):
        if self.position not in POSITIONS or self.account not in ACCOUNTS:
            raise ValueError("未知位置或账号选项")
        if type(self.compact) is not bool or any(
                type(v) is not int or abs(v) > 2000 for v in (self.dx, self.dy)):
            raise ValueError("偏移须在 ±2000 点之间，compact 须为布尔值")

    @classmethod
    def load(cls, config, path=SETTINGS):
        try:
            values = json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            values = {}
        if not isinstance(values, dict):
            raise ValueError("Mac 位置配置无效")
        values.setdefault("account", config.get("quotaAccount", "auto"))
        return cls(**values)

    def save(self, path=SETTINGS):
        temp = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False,
                                             encoding="utf-8", prefix=".mac-prefs-") as out:
                temp = Path(out.name)
                json.dump(asdict(self), out, indent=2)
                out.write("\n")
            temp.replace(path)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def move(self, x, y):
        def shift(n):
            return max(-2000, min(2000, n))
        return replace(self, dx=shift(self.dx+x), dy=shift(self.dy+y))


@dataclass(frozen=True)
class Rect:
    """Logical points, using the AppKit bottom-left coordinate system."""
    x: float
    y: float
    w: float
    h: float

    def intersect(self, other):
        x, y = max(self.x, other.x), max(self.y, other.y)
        w = min(self.x+self.w, other.x+other.w)-x
        h = min(self.y+self.h, other.y+other.h)-y
        return Rect(x, y, max(w, 0), max(h, 0))


def front_window(windows, pid, primary_top, floating=None):
    """Quartz lists windows front-to-back relative to the primary screen's top."""
    for row in windows:
        if row.get("kCGWindowOwnerPID") != pid:
            continue
        try:
            bounds = row["kCGWindowBounds"]
            x, y, w, h = (float(bounds[k]) for k in ("X", "Y", "Width", "Height"))
            if not all(map(math.isfinite, (x, y, w, h))) or w <= 0 or h <= 0:
                continue
            if float(row.get("kCGWindowAlpha", 1)) > 0:
                frame = Rect(x, primary_top-y-h, w, h)
                layer = row.get("kCGWindowLayer")
                if layer != 0:
                    if floating is not None and layer is not None and layer > 0:
                        floating.append(frame)
                    continue
                # Never place a floating strip over a frontmost compact dialog.
                if w < 260 or h < 170:
                    return None
                return frame
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return None


def panel_frame(host, screens, prefs, width, height=26):
    """Stay inside both host and largest visible screen intersection, even off-axis."""
    if host is None or prefs.position == "menu" or not screens:
        return None
    area = max((host.intersect(s) for s in screens), key=lambda r: r.w*r.h)
    top = prefs.position.startswith("top")
    # Respect the title controls even when a saved offset points into them.
    left = max(area.x+8, host.x+86) if top else area.x+8
    right = min(area.x+area.w-8, host.x+host.w-86) if top else area.x+area.w-8
    if right-left < width or area.h < height+16:
        return None
    if prefs.position.endswith("left"):
        x = area.x+86  # Leave room for the traffic lights.
    elif prefs.position.endswith("center"):
        x = area.x+(area.w-width)/2
    else:
        x = area.x+area.w-width-86
    y = area.y+area.h-height-9 if prefs.position.startswith("top") else area.y+12
    x = min(max(x+prefs.dx, left), right-width)
    y = min(max(y-prefs.dy, area.y+8), area.y+area.h-height-8)
    return Rect(round(x), round(y), width, height)


def _stamp(path):
    try:
        stat = path.stat()
        return (stat.st_ino, stat.st_size, stat.st_mtime_ns)
    except FileNotFoundError:
        return None
    except OSError:
        return "unreadable"


def selection(mode):
    """Track replacement, including sign-in changes, without reading auth files."""
    root = Path(os.environ.get("OPENCODEX_HOME") or Path.home()/".opencodex")
    config = _stamp(root/"config.json")
    if mode == "codex" or (mode == "auto" and config is None
                           and not os.environ.get("OPENCODEX_HOME")
                           and _stamp(root/"codex-quota-cache.json") is None
                           and _stamp(root/"runtime-port.json") is None):
        native = Path(os.environ.get("CODEX_HOME") or Path.home()/".codex")
        return ("codex", _stamp(native/"auth.json"))
    return (mode, *quota_selection(root, mode))


def read_quota(source):
    if source == "codex":
        from mac_codex import read_codex_quota
        return read_codex_quota()
    root = Path(os.environ.get("OPENCODEX_HOME") or Path.home()/".opencodex")
    ident, owner = quota_selection(root, source)
    if not ident:
        raise ValueError("无法确认所选账号")
    role = "main" if ident == "__main__" else "secondary"
    refresh = {}
    data = fetch_quota(source, refresh_status=refresh)
    if (data.get("quotaAccount") != role or data.get("quotaAccountKey") != account_key(role, ident)
            or data.get("quotaIdentity") != owner or quota_selection(root, source) != (ident, owner)):
        raise ValueError("账号选择已变化")
    return dict(data, _refresh=refresh) if refresh else data


def _current(data, now):
    return (data and data["resetsAt"] > now
            and 0 <= now-data["updatedAt"] <= QUOTA_CACHE_MAX_AGE)


class Monitor:
    """Two independent, single-flight readers. Only the UI thread accepts results."""
    def __init__(self, config, mode):
        self.config = config
        self.mode = mode
        self.selected = None
        self.generation = 0
        self.quota = self.usage = None
        self.errors = {}
        self.pending = set()
        self.results = queue.SimpleQueue()
        self.due = {"quota": 0, "usage": 0}
        self.last_start = {"quota": -60, "usage": -60}
        # v2.1.x Mac deleted the whole item. Honor explicit disabled settings.
        self.show_quota = next((i.get("enabled", True) for i in config["items"]
                                if i["type"] == "weekly_quota"), True)

    def select(self, mode):
        selected = selection(mode)
        if self.mode != mode or selected != self.selected:
            self.mode, self.selected = mode, selected
            self.generation += 1
            self.quota = None
            self.errors.pop("quota", None)
            self.due["quota"] = 0

    def refresh(self):
        for kind in self.due:
            if kind not in self.pending:
                self.due[kind] = self.last_start[kind]+10

    def _start(self, kind, clock):
        generation, source = self.generation, self.selected[0]

        def worker():
            try:
                data = read_quota(source) if kind == "quota" else fetch_usage()
                error = None
            except FileNotFoundError:
                data, error = None, "未找到 Codex CLI" if kind == "quota" else "未找到 OpenCodex"
            except Exception:
                # Don't put CLI output, account IDs, exception text or credentials into UI.
                data, error = None, "暂时无法读取"
            self.results.put((kind, generation, data, error))

        self.pending.add(kind)
        self.last_start[kind] = clock
        try:
            threading.Thread(target=worker, name="badge-"+kind, daemon=True).start()
        except RuntimeError:
            self.results.put((kind, generation, None, "后台读取暂不可用"))

    def tick(self):
        self.select(self.mode)
        clock = time.monotonic()
        while True:
            try:
                kind, generation, data, error = self.results.get_nowait()
            except queue.Empty:
                break
            self.pending.discard(kind)
            if kind == "quota" and generation != self.generation:
                continue
            delay = REFRESH_SECONDS if kind == "quota" else self.config["refreshSeconds"]
            if error:
                self.errors[kind] = error
                delay = min(delay, 60)
            else:
                self.errors.pop(kind, None)
                if kind == "quota":
                    self.quota = data
                    refresh = data.get("_refresh", {})
                    if refresh.get("failed"):
                        self.errors[kind] = "暂时无法读取"
                    # A manual read during a throttled period must not move
                    # the gateway's next real refresh another five minutes.
                    if refresh.get("due") is not None:
                        delay = max(0, min(delay, refresh["due"]-clock))
                else:
                    self.usage = data
                    self.config = sync_provider_items(self.config, data)
            self.due[kind] = clock+delay
        if self.quota and not _current(self.quota, time.time()):
            self.quota = None
            self.due["quota"] = min(self.due["quota"], self.last_start["quota"]+30)
        for kind in self.due:
            if kind == "quota" and not self.show_quota:
                continue
            if kind not in self.pending and clock >= self.due[kind]:
                self._start(kind, clock)


@dataclass(frozen=True)
class Display:
    status: str
    quota: str
    tokens: tuple[str, ...]
    details: tuple[str, ...]
    low: bool


def _local(stamp, fmt):
    try:
        return dt.datetime.fromtimestamp(stamp).strftime(fmt)
    except (TypeError, OverflowError, OSError, ValueError):
        return "—"


def _percent(remaining):
    if 0 < remaining < 1:
        return "<1%"
    return f"{remaining:.0f}%"


def display(monitor, now=None):
    now = time.time() if now is None else now
    moment = dt.datetime.fromtimestamp(now).astimezone()
    q = monitor.quota if _current(monitor.quota, now) else None
    details, tokens = [], []
    status, quota, low = "用量", "", False
    if monitor.show_quota:
        active = q["quotaAccount"] if q else (monitor.selected or (monitor.mode,))[0]
        details.append(ACCOUNTS[active])
        balance = _percent(q["remaining"]) if q else "—"
        cached = bool(q and "quota" in monitor.errors)
        status = "周 "+balance+(" *" if cached else "")
        quota = "周剩 "+balance+(" *" if cached else "")
        if q:
            low = q["remaining"] <= monitor.config.get("quotaAlertThreshold", 20)
            details.append(f"本周剩余   {balance}     {_local(q['resetsAt'], '%m/%d %H:%M')} 重置")
            short = q.get("fiveHour")
            if short and short["resetsAt"] > now:
                details.append(f"5 小时剩余   {_percent(short['remaining'])}     "
                               f"{_local(short['resetsAt'], '%m/%d %H:%M')} 重置")
            observed = _local(q["updatedAt"], "%H:%M")
            details.append(("刷新失败，沿用 " if cached else "额度更新于 ")+observed)
        else:
            details.append("周额度 · "+monitor.errors.get("quota", "读取中…"))
    usage = monitor.usage
    age = 900 if "usage" in monitor.errors else max(180, 2*monitor.config["refreshSeconds"])
    has_cached_usage = False
    for item in monitor.config["items"]:
        if item["type"] != "opencodex_today" or not item.get("enabled", True):
            continue
        row = item_usage(usage, item["provider"], now=moment, max_age=age)
        if row is None and not usage:
            continue
        partial = bool(row and (usage.get("partial") or (row.get("reportedRequests") is not None
                                and row["reportedRequests"] < (row.get("requests") or 0))))
        stale = bool(row and "usage" in monitor.errors)
        has_cached_usage |= stale
        label = " ".join(item["label"].split())
        value = compact_tokens(row["totalTokens"] if row else None)
        tokens.append(f"{label} {value}"+(" *" if stale or partial else ""))
        detail = f"{label}   {row['totalTokens']:,}" if row else f"{label}   —"
        details.append(detail+("   · 部分上报" if partial else ""))
    if tokens:
        details.append("今日 Token · 本机 OpenCodex · "+_local(usage["updatedAt"], "%H:%M"))
    if "usage" in monitor.errors:
        details.append("Token · "+monitor.errors["usage"]+("，* 为上次读数" if has_cached_usage else ""))
    elif not usage:
        details.append("今日 Token · 读取中…")
    if not quota and tokens:
        status = tokens[0][:15]
    return Display(status, quota, tuple(tokens), tuple(details), low)
