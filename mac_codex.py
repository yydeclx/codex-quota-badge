"""Opt-in macOS quota reader. Only the caller selects a source and schedules reads.

Use the installed Codex app-server's own login and default stdio transport.
No project, provider, credential, gateway or UI integration belongs here.
Protocol: https://developers.openai.com/codex/app-server/
"""

import io
import json
import os
from pathlib import Path
import queue
import shutil
import signal
import subprocess
import threading
import time


_TIMEOUT = 12.0
_CLEANUP_RESERVE = 1.0
_MAX_OUTPUT = 1024 * 1024
_MAX_LINE = 256 * 1024
# Only export protocol plan names, never an arbitrary string from the account.
_PLANS = frozenset("""
    free go plus pro prolite promax team self_serve_business_prolite
    self_serve_business_usage_based business ent26 hc_consumption law finserv
    enterprise_cbp_automation enterprise_cbp_usage_based enterprise edu edu_plus
    edu_pro sci sci_plus unknown
""".split())


def _candidates():
    command = shutil.which("codex")
    if command and Path(command).is_absolute():
        yield Path(command)
    home = Path.home()
    yield home / ".local/bin/codex"
    yield home / ".codex/bin/codex"
    yield home / ".npm-global/bin/codex"
    yield home / "bin/codex"
    yield Path("/opt/homebrew/bin/codex")
    yield Path("/usr/local/bin/codex")
    for apps in (Path("/Applications"), home / "Applications"):
        for app in ("Codex.app", "ChatGPT.app"):
            resources = apps / app / "Contents/Resources"
            yield resources / "codex-cli/CodexCLI.app/Contents/MacOS/codex"
            yield resources / "codex-cli/bin/codex"
            yield resources / "codex"


def find_codex() -> Path:
    """Find an executable CLI without launching it or probing the user's login."""
    for candidate in _candidates():
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate
        except OSError:
            continue  # An inaccessible installation must not hide another CLI.
    raise FileNotFoundError("Codex CLI unavailable")


def _plan(value):
    return value if isinstance(value, str) and value in _PLANS else None


def _window(bucket, minutes, now):
    matches = []
    for key in ("primary", "secondary"):
        window = bucket.get(key)
        if isinstance(window, dict):
            duration = window.get("windowDurationMins")
            if type(duration) is int and duration == minutes:
                matches.append(window)
    if len(matches) != 1:
        return None
    used = matches[0].get("usedPercent")
    reset = matches[0].get("resetsAt")
    # The wire types are integer percent and Unix seconds, never milliseconds.
    if type(used) is not int or not 0 <= used <= 100:
        return None
    if type(reset) is not int or not now < reset <= now + minutes * 60:
        return None
    return {"remaining": 100 - used, "resetsAt": reset}


def _quota(result, account_plan, now):
    # A modern server can mirror the FIRST unrelated bucket in rateLimits.
    # Never fall back to that mirror when the map is present.
    buckets = result.get("rateLimitsByLimitId")
    if buckets is None:
        bucket = result.get("rateLimits")
    elif isinstance(buckets, dict):
        bucket = buckets.get("codex")
    else:
        raise ValueError("Invalid Codex quota buckets")
    if not isinstance(bucket, dict) or bucket.get("limitId") not in (None, "codex"):
        raise ValueError("Codex quota unavailable")
    if bucket.get("limitId") is None and (
        bucket.get("limitName") not in (None, "codex", "Codex")
        or bucket.get("normalModelSlug") is not None
    ):
        raise ValueError("Ambiguous Codex quota")
    weekly = _window(bucket, 10080, now)
    if weekly is None:
        raise ValueError("Codex weekly quota unavailable or expired")
    return {
        **weekly,
        "fiveHour": _window(bucket, 300, now),
        "updatedAt": now,
        "planType": _plan(bucket.get("planType")) or account_plan,
        "quotaSource": "codex-app-server",
        "quotaAccount": "codex",
    }


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate response field")
    return fields


def _messages(stream):
    left = _MAX_OUTPUT
    while True:
        line = stream.readline(min(left, _MAX_LINE) + 1)
        if not line:
            raise RuntimeError("Codex quota service closed")
        if len(line) > min(left, _MAX_LINE):
            raise RuntimeError("Codex quota output exceeds limit")
        left -= len(line)
        try:
            message = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError):
            raise RuntimeError("Invalid Codex quota response") from None
        if not isinstance(message, dict):
            raise RuntimeError("Invalid Codex quota response")
        yield message


def _exchange(proc, stream, deadline):
    messages = _messages(stream)

    def send(message):
        if time.monotonic() >= deadline:
            raise RuntimeError("Codex quota timed out")
        data = (json.dumps(message) + "\n").encode("utf-8")
        if proc.stdin.write(data) != len(data):
            raise RuntimeError("Codex quota request incomplete")

    def request(request_id, method, **params):
        payload = {"id": request_id, "method": method}
        if params:
            payload["params"] = params
        send(payload)
        for message in messages:
            if "method" in message:
                # Never answer server requests or treat notifications as replies.
                if "id" in message:
                    raise RuntimeError("Unexpected Codex server request")
                if method == "account/rateLimits/read" and message["method"] == "account/updated":
                    # A background workspace lookup can finish after account/read.
                    event = message.get("params")
                    if not (isinstance(event, dict) and event.get("authMode") == "chatgpt"
                            and event.get("reason") == "workspaceRoutingReady"):
                        raise RuntimeError("Codex account changed during read")
                continue
            if type(message.get("id")) is not int or message["id"] != request_id:
                raise RuntimeError("Unexpected Codex quota response")
            if "error" in message or not isinstance(message.get("result"), dict):
                raise RuntimeError("Codex quota request rejected")
            return message["result"]

    request(1, "initialize", clientInfo={"name": "codex_quota_badge", "version": "1.0.0"})
    send({"method": "initialized", "params": {}})
    login = request(2, "account/read", refreshToken=False)
    account = login.get("account")
    if (not isinstance(account, dict) or account.get("type") != "chatgpt"
            or login.get("requiresOpenaiAuth", True) is not True):
        raise ValueError("ChatGPT login required")
    plan = _plan(account.get("planType"))
    # No thread or provider override. Older servers require params to be absent.
    limits = request(3, "account/rateLimits/read")
    return _quota(limits, plan, int(time.time()))


def _reap(proc, worker, deadline):
    for action in ("wait", "terminate", "kill"):
        if action != "wait":
            try:
                if os.name == "posix":
                    sig = signal.SIGTERM if action == "terminate" else signal.SIGKILL
                    os.killpg(proc.pid, sig)
                elif action == "terminate":
                    proc.terminate()
                else:
                    proc.kill()
            except ProcessLookupError:
                pass
        budget = max(0, deadline - time.monotonic())
        try:
            proc.wait(timeout=budget if action == "kill" else min(0.2, budget))
        except subprocess.TimeoutExpired:
            continue
        # An npm launcher can exit while a group member still holds stdout.
        if os.name == "posix" and action != "kill" and worker.ident is not None:
            worker.join(timeout=min(0.05, max(0, deadline - time.monotonic())))
            if worker.is_alive():
                continue
        return
    raise RuntimeError("Codex quota process did not stop")


def _stop(proc, worker, deadline):
    """Send EOF first. Escalate only inside the private session we created."""
    try:
        proc.stdin.close()
    finally:
        try:
            _reap(proc, worker, deadline)
        finally:
            # Only the worker owns a buffered reader. Never block closing its lock.
            proc.stdout.close()
            if worker.ident is not None:
                worker.join(timeout=max(0, deadline - time.monotonic()))
                if worker.is_alive():
                    raise RuntimeError("Codex quota reader did not stop")


def read_codex_quota() -> dict:
    """Perform one bounded read. Do not retry or select a different source."""
    deadline = time.monotonic() + _TIMEOUT
    rpc_deadline = deadline - _CLEANUP_RESERVE
    command = [str(find_codex()), "app-server"]
    if time.monotonic() >= rpc_deadline:
        raise RuntimeError("Codex quota timed out")
    outcome = queue.Queue(maxsize=1)

    def run():
        try:
            with io.BufferedReader(proc.stdout) as stream:
                result = _exchange(proc, stream, rpc_deadline)
        except OSError:
            result = OSError("Codex quota I/O failed")
        except (ValueError, RuntimeError) as exc:
            # Do not forward worker frames or chained JSON errors holding raw data.
            result = type(exc)(str(exc))
        outcome.put_nowait(result)

    worker = threading.Thread(target=run, name="codex-quota-read", daemon=True)
    try:
        proc = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0, start_new_session=os.name == "posix",
        )
    except OSError:
        raise OSError("Unable to start Codex CLI") from None
    try:
        worker.start()
        try:
            result = outcome.get(timeout=max(0, rpc_deadline - time.monotonic()))
        except queue.Empty:
            raise RuntimeError("Codex quota timed out") from None
    finally:
        _stop(proc, worker, deadline)
    if isinstance(result, Exception):
        raise result
    # A reset can occur during EOF/termination. Preserve the observation time.
    now = time.time()
    if result["resetsAt"] <= now:
        raise ValueError("Codex weekly quota expired")
    if result["fiveHour"] and result["fiveHour"]["resetsAt"] <= now:
        result["fiveHour"] = None
    return result
