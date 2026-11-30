"""Read-only, bounded runtime diagnostics. No workers, network calls or timers."""
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import time


MAX_STATE_BYTES = 65536
INLINE_HEARTBEAT_SECONDS = 10
GATEWAY_OBSERVATION_SECONDS = 120
CLOCK_SKEW_SECONDS = 5


@dataclass(frozen=True)
class StateFile:
    data: dict
    mtime: float = 0
    error: str = ''


def read_state(path):
    """Never retain exception text, arbitrary paths or an unbounded JSON payload."""
    if path is None:
        return StateFile({}, error='missing')
    try:
        with Path(path).open('rb') as stream:
            raw = stream.read(MAX_STATE_BYTES + 1)
            mtime = os.fstat(stream.fileno()).st_mtime
        if len(raw) > MAX_STATE_BYTES:
            return StateFile({}, error='oversized')
        data = json.loads(raw)
        if not isinstance(data, dict):
            return StateFile({}, error='invalid')
        pending = [(data, 0)]
        while pending:
            item, depth = pending.pop()
            if depth > 32:
                return StateFile({}, error='invalid')
            children = item.values() if isinstance(item, dict) else item
            pending.extend((child, depth + 1) for child in children if isinstance(child, (dict, list)))
        return StateFile(data, mtime)
    except FileNotFoundError:
        return StateFile({}, error='missing')
    except OSError:
        return StateFile({}, error='unreadable')
    except (ValueError, UnicodeError, RecursionError):
        return StateFile({}, error='invalid')


def valid_pid(pid):
    return type(pid) is int and 0 < pid <= 0xFFFFFFFF


def process_alive(pid):
    """True/False/unknown, using only a zero-time process wait on Windows."""
    if not valid_pid(pid):
        return None
    if os.name != 'nt':
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except (OSError, OverflowError):
            return None
    import ctypes
    from ctypes import wintypes
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    api.OpenProcess.restype = wintypes.HANDLE
    api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.CloseHandle.restype = wintypes.BOOL
    handle = api.OpenProcess(0x100000, False, pid)
    if not handle:
        return False if ctypes.get_last_error() == 87 else None
    try:
        result = api.WaitForSingleObject(handle, 0)
        return True if result == 258 else False if result == 0 else None
    finally:
        api.CloseHandle(handle)


def number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def fresh(stamp, now, ttl):
    return number(stamp) and stamp > 0 and -CLOCK_SKEW_SECONDS <= now - stamp <= ttl


def summary(state, label, detail):
    # Only literal, application-owned text leaves this module.
    return {'state': state, 'label': label, 'detail': detail}


def unavailable(record):
    reasons = {'missing': '尚无状态记录', 'oversized': '状态文件超过读取上限',
               'invalid': '状态文件格式异常', 'unreadable': '状态文件暂时无法读取'}
    return summary('unknown', '未知', reasons.get(record.error, '状态尚未识别'))


def state_name(data):
    value = data.get('state')
    return value if isinstance(value, str) else ''


def inline_health(record, lease, now, alive=process_alive, enabled=None):
    if enabled is False:
        return summary('disabled', '已禁用', '底栏显示设置已关闭')
    if record.error:
        return unavailable(record)
    data = record.data
    state = state_name(data)
    if state == 'blocked':
        reason = data.get('reason')
        detail = ('保护软件阻止读取底栏资源' if reason == 'protected-file-header' else
                  '底栏资源无法读取' if reason == 'unreadable' else
                  '底栏资源编码异常' if reason == 'invalid-utf8' else '底栏资源检查未通过')
        return summary('blocked', '被保护文件阻断' if reason == 'protected-file-header' else '资源加载受阻',
                       '最近记录：' + detail + '；尚未记录恢复')
    terminal = {
        'disconnected': ('失联', '底栏桥接连接已断开'),
        'closed': ('客户端已退出', '底栏随客户端正常退出'),
        'client-exited-before-mount': ('客户端已退出', '客户端在底栏挂载前退出'),
        'stopped': ('已停止', '底栏桥接已停止'),
        'cancelled': ('已取消', '底栏连接已取消'),
        'error': ('运行异常', '底栏桥接运行失败'),
        'not-mounted': ('未挂载', '底栏未能挂载到输入区'),
        'ready': ('检查就绪', '资源检查通过，尚未确认连接'),
    }
    if state in terminal:
        label, detail = terminal[state]
        return summary(state, label, '最近记录：' + detail)
    ongoing = {'active', 'connecting', 'waiting-for-composer', 'waiting-for-normal-exit', 'disabled'}
    if state not in ongoing:
        return unavailable(record)
    modern = 'updatedAt' in data or 'launcherPid' in data
    if modern:
        if not fresh(data.get('updatedAt'), now, INLINE_HEARTBEAT_SECONDS):
            return summary('disconnected', '失联', '底栏启动器心跳已过期或无效；当前连接未确认')
        launcher = alive(data.get('launcherPid')) if valid_pid(data.get('launcherPid')) else None
        if launcher is not True:
            return summary('disconnected' if launcher is False else 'unknown',
                           '失联' if launcher is False else '未知', '无法确认底栏启动器仍在运行')
    if state == 'active':
        pid = data.get('pid')
        expires = lease.data.get('expires')
        if (lease.error or not valid_pid(pid) or not valid_pid(lease.data.get('pid'))
                or lease.data.get('pid') != pid or not number(expires)
                or not now < expires <= now + 30):
            return summary('disconnected', '失联', '底栏租约缺失、过期或与客户端不匹配；当前连接未确认')
        running = alive(pid)
        if running is not True:
            return summary('disconnected' if running is False else 'unknown',
                           '失联' if running is False else '未知', '无法确认底栏所属客户端仍在运行')
        return summary('connected', '已连接', '底栏租约有效，客户端仍在运行' +
                       ('；启动器心跳正常' if modern else '；旧版状态无启动器心跳'))
    labels = {
        'connecting': ('连接中', '正在连接客户端'),
        'waiting-for-composer': ('等待输入区', '桥接已启动，等待底栏挂载'),
        'waiting-for-normal-exit': ('等待正常退出', '等待当前客户端正常退出后接入底栏'),
        'disabled': ('已禁用', '底栏桥接报告显示已关闭'),
    }
    label, detail = labels[state]
    return summary(state, label, detail if modern else '最近记录：' + detail + '；旧版状态，当前未确认')


def gateway_health(record, now, alive=process_alive, enabled=None):
    if enabled is False:
        return summary('disabled', '已禁用', '网关实时补丁维护已关闭')
    if record.error:
        return unavailable(record)
    data = record.data
    state = state_name(data)
    if state == 'active':
        # Older journals may not carry checkedAt; their write time is the only
        # available observation. A present but invalid timestamp must not fall back.
        stamp = data.get('checkedAt', record.mtime)
        if not fresh(stamp, now, GATEWAY_OBSERVATION_SECONDS):
            return summary('stale', '状态已过期', '曾记录 active，但运行确认已超过 2 分钟或时间无效；当前生效未确认')
        pid = data.get('pid')
        running = alive(pid) if valid_pid(pid) else None
        if running is not True:
            return summary('disconnected' if running is False else 'unknown',
                           '失联' if running is False else '未知', '曾记录 active，但无法确认对应网关进程仍在运行')
        return summary('active', '已生效（active）', '最近 2 分钟内确认实时补丁生效，对应网关进程仍在运行')
    labels = {
        'awaiting-compatible-patch': ('不兼容', '当前网关版本没有匹配的实时补丁，等待兼容补丁'),
        'awaiting-normal-restart': ('待正常重启', '补丁已就位，等待网关正常重启后确认生效'),
        'deferred-active-requests': ('等待空闲', '网关仍有请求，补丁安装已推迟'),
        'deferred-runtime-changed': ('等待重新检查', '网关运行状态发生变化，补丁安装已推迟'),
        'prepared': ('安装待确认', '补丁事务已准备，尚未确认完成'),
        'recovered-original': ('已恢复原版', '已恢复原网关程序，实时补丁尚未确认生效'),
        'permission-required': ('权限受阻', '补丁维护缺少文件权限，需要处理权限后重试'),
        'busy': ('等待维护', '其他补丁维护操作正在进行'),
        'error': ('维护异常', '实时补丁维护失败，等待后续检查'),
        'disabled': ('已禁用', '实时补丁维护已关闭'),
    }
    if state not in labels:
        return unavailable(record)
    label, detail = labels[state]
    return summary(state, label, '最近记录：' + detail)


def read_runtime_health(root, inline_root=None, *, now=None, alive=process_alive):
    """Called by the status center's existing refresh; results are safe to render."""
    root = Path(root)
    if inline_root is None:
        local = os.environ.get('LOCALAPPDATA')
        inline_root = Path(local) / 'CodexComposerInline' if local else None
    else:
        inline_root = Path(inline_root)
    now = time.time() if now is None else now
    config = read_state(root / 'sidebar-config.json').data
    enabled = config.get('composerDisplayEnabled')
    if type(enabled) is not bool:
        items = config.get('items')
        enabled = (any(isinstance(item, dict) and item.get('type') == 'session_usage'
                       and item.get('enabled', True) is True for item in items)
                   if isinstance(items, list) else None)
    patch_enabled = read_state(root / 'gateway-patch-config.json').data.get('enabled')
    return {
        'inline': inline_health(read_state(inline_root / 'status.json' if inline_root else None),
                                read_state(inline_root / 'lease.json' if inline_root else None),
                                now, alive, enabled),
        'gateway': gateway_health(read_state(root / 'gateway-patch-status.json'), now, alive, patch_enabled),
    }
