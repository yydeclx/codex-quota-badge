"""Offline synthetic Codex fixtures only. Never start an installed client."""

import io
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

with patch("shutil.which", side_effect=AssertionError("unexpected lookup")), \
        patch("subprocess.Popen", side_effect=AssertionError("unexpected launch")), \
        patch.dict(sys.modules, {"tkinter": None, "quota_badge": None}):
    import mac_codex as mac


NOW = 1_800_000_000
WEEK = {"windowDurationMins": 10080, "usedPercent": 35, "resetsAt": NOW + 86400}
FIVE = {"windowDurationMins": 300, "usedPercent": 92, "resetsAt": NOW + 3600}
PRIVATE = "private-fixture@example.invalid"
CHATGPT = {"type": "chatgpt", "planType": "plus", "email": PRIVATE}
CLI = Path("synthetic-codex")
COMMAND = [str(CLI), "app-server"]


class DiscoveryTests(unittest.TestCase):
    def locate(self, files, command=None):
        class MacPath(PurePosixPath):
            @classmethod
            def home(cls):
                return cls("/Users/fixture")

            def is_file(self):
                if files.get(str(self)) == "denied":
                    raise PermissionError
                return str(self) in files

        def access(path, mode):
            self.assertEqual(mode, os.X_OK)
            return files[str(path)]

        with patch.object(mac, "Path", MacPath), patch("os.access", side_effect=access), \
                patch("shutil.which", return_value=command) as which, \
                patch("subprocess.Popen", side_effect=AssertionError("discovery ran a CLI")):
            result = mac.find_codex()
            which.assert_called_once_with("codex")
            return str(result)

    def test_path_is_preferred_but_relative_missing_or_non_executable_is_skipped(self):
        brew = "/opt/homebrew/bin/codex"
        cli = "/custom/bin/codex"
        self.assertEqual(self.locate({cli: True, brew: True}, cli), cli)
        self.assertEqual(self.locate({cli: "denied", brew: True}, cli), brew)
        for command in (cli, "./codex", "/missing/codex"):
            self.assertEqual(self.locate({cli: False, "codex": True, brew: True}, command), brew)
        with self.assertRaises(FileNotFoundError):
            self.locate({cli: False, "/Applications/Codex.app/Contents/MacOS/Codex": True}, cli)

    def test_cli_and_both_app_bundle_layouts(self):
        paths = ["/usr/local/bin/codex", "/opt/homebrew/bin/codex",
                 "/Users/fixture/.local/bin/codex", "/Users/fixture/.codex/bin/codex",
                 "/Users/fixture/.npm-global/bin/codex", "/Users/fixture/bin/codex"]
        for root in ("/Applications", "/Users/fixture/Applications"):
            for app in ("Codex.app", "ChatGPT.app"):
                for suffix in ("codex", "codex-cli/bin/codex", "codex-cli/CodexCLI.app/Contents/MacOS/codex"):
                    paths.append(f"{root}/{app}/Contents/Resources/{suffix}")
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(self.locate({path: True}), path)


class WindowTests(unittest.TestCase):
    def parse(self, primary, secondary=None):
        return mac._quota({"rateLimits": {"primary": primary, "secondary": secondary}}, None, NOW)

    def test_only_codex_bucket_even_if_other_appears_first_or_legacy_disagrees(self):
        other = {"primary": {**WEEK, "usedPercent": 98}, "secondary": FIVE, "planType": "team"}
        result = mac._quota({
            "rateLimits": other,
            "rateLimitsByLimitId": {"codex_other": other, "codex": {
                "limitId": "codex", "primary": WEEK, "secondary": None, "planType": "prolite",
            }},
        }, "plus", NOW)
        self.assertEqual(result["remaining"], 65)
        self.assertEqual(result["planType"], "prolite")
        self.assertIsNone(result["fiveHour"])

    def test_missing_or_conflicting_codex_id_never_borrows_legacy_or_model_limits(self):
        valid = {"primary": WEEK}
        for buckets in ([], {}, {"codex_other": valid}, {"codex": None},
                        {"codex": {**valid, "limitId": "codex_other"}}, {"codex": {"primary": FIVE}}):
            with self.subTest(buckets=buckets), self.assertRaises(ValueError):
                mac._quota({"rateLimitsByLimitId": buckets, "rateLimits": valid}, None, NOW)
        for fields in ({"limitId": "codex_other"}, {"limitName": "review"},
                       {"limitId": ""}, {"normalModelSlug": "other"}):
            with self.assertRaises(ValueError):
                mac._quota({"rateLimits": {**valid, **fields}}, None, NOW)

    def test_legacy_and_reversed_windows_and_percent_boundaries(self):
        weekly = {**WEEK, "usedPercent": 100, "resetsAt": NOW + 604800}
        short = {**FIVE, "usedPercent": 0, "resetsAt": NOW + 18000}
        for first, second in ((weekly, short), (short, weekly)):
            value = self.parse(first, second)
            self.assertEqual((value["remaining"], value["resetsAt"]), (0, NOW + 604800))
            self.assertEqual(value["fiveHour"], {"remaining": 100, "resetsAt": NOW + 18000})
        self.assertIsNone(self.parse(WEEK)["fiveHour"])
        self.assertIsNone(self.parse(WEEK, {**FIVE, "windowDurationMins": 60})["fiveHour"])

    def test_invalid_week_fails_and_invalid_optional_window_is_omitted(self):
        for original in (WEEK, FIVE):
            minutes = original["windowDurationMins"]
            invalid = {
                "usedPercent": (None, "1", True, -1, 101, 1.2, float("nan"), float("inf")),
                "resetsAt": (None, "1", True, 0, NOW - 1, NOW, NOW + 0.5, NOW + minutes * 60 + 1,
                             (NOW + 1) * 1000, float("nan"), float("inf")),
                "windowDurationMins": (None, True, str(minutes), float(minutes), minutes - 1),
            }
            for field, values in invalid.items():
                for value in values:
                    with self.subTest(minutes=minutes, field=field, value=value):
                        bad = {**original, field: value}
                        if original is WEEK:
                            with self.assertRaises(ValueError):
                                self.parse(bad, FIVE)
                        else:
                            self.assertIsNone(self.parse(WEEK, bad)["fiveHour"])

    def test_no_week_duplicate_week_and_spend_only_are_rejected(self):
        for pair in ((None, FIVE), (WEEK, WEEK), ([], "bad"), ({"remainingPercent": 81}, None)):
            with self.assertRaises(ValueError):
                self.parse(*pair)
        with self.assertRaises(ValueError):
            mac._quota({"rateLimits": {"limitId": "codex", "individualLimit": WEEK}}, None, NOW)


def reply(request_id, result):
    return (json.dumps({"id": request_id, "result": result}) + "\n").encode()


INIT = reply(1, {})
ACCOUNT = reply(2, {"account": CHATGPT, "userId": PRIVATE})
LIMITS = {"accountId": PRIVATE, "rateLimits": {"limitId": "codex", "primary": FIVE, "secondary": WEEK}}


class ProtocolTests(unittest.TestCase):
    def read(self, data, finished_at=NOW):
        child = Mock(stdin=io.BytesIO(), stdout=io.BytesIO(data))
        child.stdin.write = Mock(wraps=child.stdin.write)
        try:
            with patch.object(mac, "find_codex", return_value=CLI), \
                    patch("subprocess.Popen", return_value=child) as launch, \
                    patch("time.time", side_effect=[NOW, finished_at]):
                return mac.read_codex_quota()
        finally:
            launch.assert_called_once_with(
                COMMAND, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=0, start_new_session=os.name == "posix",
            )
            self.sent = [json.loads(call.args[0]) for call in child.stdin.write.call_args_list]
            self.assertTrue(child.stdin.closed and child.stdout.closed)
            child.wait.assert_called_once()

    def test_only_handshake_and_two_reads_and_only_public_fields(self):
        notice = b'{"method":"account/rateLimits/updated","params":{"rateLimits":{}}}\n'
        ready = (b'{"method":"account/updated","params":{"authMode":"chatgpt",'
                 b'"reason":"workspaceRoutingReady"}}\n')
        value = self.read(INIT + notice + ACCOUNT + ready + notice + reply(3, LIMITS))
        self.assertEqual([m["method"] for m in self.sent], [
            "initialize", "initialized", "account/read", "account/rateLimits/read",
        ])
        self.assertEqual(self.sent[0]["id"], 1)
        self.assertNotIn("id", self.sent[1])
        self.assertEqual(self.sent[2], {"id": 2, "method": "account/read", "params": {"refreshToken": False}})
        self.assertEqual(self.sent[3], {"id": 3, "method": "account/rateLimits/read"})
        self.assertEqual(value, {
            "remaining": 65, "resetsAt": NOW + 86400, "fiveHour": {"remaining": 8, "resetsAt": NOW + 3600},
            "updatedAt": NOW, "planType": "plus", "quotaSource": "codex-app-server", "quotaAccount": "codex",
        })
        self.assertNotIn(PRIVATE, repr(self.sent))

    def test_no_quota_call_for_non_chatgpt_or_invalid_login(self):
        for account in (None, [], {}, {"type": "apiKey"}, {"type": "chatgptAuthTokens"},
                        {"type": "amazonBedrock"}, {"type": "ChatGPT"}):
            with self.subTest(account=account), self.assertRaises(ValueError):
                self.read(INIT + reply(2, {"account": account}) + reply(3, LIMITS))
            self.assertEqual([msg["method"] for msg in self.sent], ["initialize", "initialized", "account/read"])

    def test_conflicting_auth_state_and_duplicate_types_never_reach_limits(self):
        for login in (reply(2, {"requiresOpenaiAuth": False, "account": CHATGPT}),
                      b'{"id":2,"result":{"account":{"type":"apiKey","type":"chatgpt"}}}\n'):
            with self.assertRaises((ValueError, RuntimeError)):
                self.read(INIT + login + reply(3, LIMITS))
            self.assertEqual(self.sent[-1]["method"], "account/read")

    def test_unknown_plan_never_exports_private_values(self):
        login = reply(2, {"account": {**CHATGPT, "planType": PRIVATE}})
        limits = {"rateLimitsByLimitId": None, "rateLimits": {"primary": WEEK, "planType": [PRIVATE]}}
        result = self.read(INIT + login + reply(3, limits))
        self.assertIsNone(result["planType"])
        self.assertNotIn(PRIVATE, repr(result))

    def test_errors_bad_frames_wrong_ids_and_account_changes_fail_closed(self):
        error = (json.dumps({"id": 3, "error": {"message": PRIVATE}}) + "\n").encode()
        for data in (b"", b"\xff\n", b"[]\n", PRIVATE.encode(), b"[" * 2000 + b"]" * 2000 + b"\n",
                     reply(True, {}), reply(2, {}), INIT + reply(2, None),
                     INIT + ACCOUNT + error, INIT + ACCOUNT + b'{"method":"account/updated"}\n' + reply(3, LIMITS),
                     INIT + b'{"id":2,"method":"account/chatgptAuthTokens/refresh"}\n'):
            with self.subTest(length=len(data)), self.assertRaises(RuntimeError) as raised:
                self.read(data)
            self.assertNotIn(PRIVATE, str(raised.exception))
            self.assertIsNone(raised.exception.__context__)

    def test_total_bytes_include_notifications_across_requests(self):
        with patch.object(mac, "_MAX_OUTPUT", len(INIT + ACCOUNT + reply(3, LIMITS))):
            with self.assertRaisesRegex(RuntimeError, "exceeds limit"):
                self.read(INIT + b'{"method":"notice"}\n' + ACCOUNT + reply(3, LIMITS))

    def test_reset_during_cleanup_cannot_return_expired_data(self):
        for window in (FIVE, WEEK):
            expiring = {**window, "resetsAt": NOW + 1}
            limits = {"rateLimits": {"primary": expiring, "secondary": WEEK if window is FIVE else FIVE}}
            data = INIT + ACCOUNT + reply(3, limits)
            if window is WEEK:
                with self.assertRaises(ValueError):
                    self.read(data, NOW + 1)
            else:
                result = self.read(data, NOW + 1)
                self.assertIsNone(result["fiveHour"])
                self.assertEqual(result["updatedAt"], NOW)


# This is the only executable used by the tests. It receives no real CLI path,
# credentials or account data. No fixture files are written.
_SERVER = r"""
import json, sys, time
def receive(method):
    msg = json.loads(sys.stdin.buffer.readline())
    assert msg["method"] == method
    return msg.get("id")

def answer(method, result):
    print(json.dumps({"id": receive(method), "result": result}), flush=True)

answer("initialize", {})
receive("initialized")
answer("account/read", {"account": {"type": "chatgpt"}})
answer("account/rateLimits/read", {"rateLimits": {"primary": {
    "usedPercent": 25, "windowDurationMins": 10080, "resetsAt": int(time.time()) + 600,
}}})
assert sys.stdin.buffer.read() == b""
"""


class ProcessTests(unittest.TestCase):
    def run_server(self, code):
        popen = subprocess.Popen
        children = []
        before = set(threading.enumerate())

        def launch(command, **options):
            self.assertEqual(command, COMMAND)
            env = {"SystemRoot": os.environ["SystemRoot"]} if os.name == "nt" else {}
            proc = popen([sys.executable, "-I", "-B", "-S", "-c", code], env=env, **options)
            children.append(proc)
            return proc

        try:
            with patch.object(mac, "find_codex", return_value=CLI), patch("subprocess.Popen", side_effect=launch):
                return mac.read_codex_quota()
        finally:
            self.assertEqual(len(children), 1)
            proc = children[0]
            try:
                self.assertIsNotNone(proc.poll(), "fixture process leaked")
                self.assertTrue(proc.stdin.closed and proc.stdout.closed)
                self.exit_code = proc.returncode
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2)
            self.assertFalse(set(threading.enumerate()) - before, "quota reader leaked")

    def test_real_pipes_receive_eof_and_clean_exit(self):
        self.assertEqual(self.run_server(_SERVER)["remaining"], 75)
        self.assertEqual(self.exit_code, 0)

    def test_hanging_after_success_and_output_without_newline_are_reaped(self):
        self.assertEqual(self.run_server(_SERVER + "\ntime.sleep(30)")["remaining"], 75)
        with patch.object(mac, "_MAX_LINE", 4096), self.assertRaisesRegex(RuntimeError, "exceeds limit"):
            self.run_server("import sys,time;sys.stdout.write('x'*4097);sys.stdout.flush();time.sleep(30)")

    def test_one_deadline_across_all_requests(self):
        slow = _SERVER.replace("print(json.dumps", "time.sleep(.45)\n    print(json.dumps")
        start = time.monotonic()
        with patch.object(mac, "_TIMEOUT", 2.0), self.assertRaisesRegex(RuntimeError, "timed out"):
            self.run_server(slow)
        self.assertLess(time.monotonic() - start, 2.5)

    def test_reader_start_failure_still_closes_pipes_and_reaps(self):
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("cannot start")):
            with self.assertRaisesRegex(RuntimeError, "cannot start"):
                self.run_server("import time;time.sleep(30)")

    def test_no_launch_when_missing_and_no_fallback_after_launch_failure(self):
        with patch.object(mac, "find_codex", side_effect=FileNotFoundError), patch("subprocess.Popen") as launch:
            with self.assertRaises(FileNotFoundError):
                mac.read_codex_quota()
            launch.assert_not_called()
        with patch.object(mac, "find_codex", return_value=CLI), \
                patch("subprocess.Popen", side_effect=OSError(PRIVATE)) as launch:
            with self.assertRaises(OSError) as raised:
                mac.read_codex_quota()
            self.assertNotIn(PRIVATE, str(raised.exception))
            launch.assert_called_once()

    def test_posix_shutdown_escalates_only_in_owned_process_group(self):
        proc, worker = Mock(pid=1234), Mock(ident=None)
        expired = subprocess.TimeoutExpired(COMMAND, .2)
        proc.wait.side_effect = [expired, expired, -9]
        with patch.object(mac, "os") as fake_os, patch.object(mac, "signal") as signals:
            fake_os.name = "posix"
            mac._stop(proc, worker, time.monotonic() + 1)
            self.assertEqual([call.args for call in fake_os.killpg.call_args_list], [
                (proc.pid, signals.SIGTERM), (proc.pid, signals.SIGKILL),
            ])
        self.assertEqual(proc.wait.call_count, 3)
        self.assertTrue(all(0 <= call.kwargs["timeout"] <= 1 for call in proc.wait.call_args_list))
        proc.stdin.close.assert_called_once()
        proc.stdout.close.assert_called_once()

    def test_exited_posix_launcher_with_descendant_holding_pipe(self):
        proc, worker = Mock(pid=1234), Mock(ident=1)
        proc.wait.return_value = 0
        worker.is_alive.side_effect = [True, False, False]
        with patch.object(mac, "os") as fake_os:
            fake_os.name = "posix"
            mac._stop(proc, worker, time.monotonic() + 1)
            fake_os.killpg.assert_called_once_with(proc.pid, mac.signal.SIGTERM)
        self.assertEqual(proc.wait.call_count, 2)
        proc.stdout.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
