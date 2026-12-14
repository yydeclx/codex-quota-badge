"""Inert installation, update and rollback. No real venv or login is involved."""
import contextlib
import io
from pathlib import Path
import os
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import mac_setup as setup
import mac_sidebar as cli


class InstallationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.new = self.base/"新版 with spaces"
        self.old = self.base/"旧版 with spaces"
        self.new.mkdir()
        self.old.mkdir()
        for name in setup.PROGRAM:
            (self.new/name).write_text("# new\n", encoding="utf-8", newline="\n")
        for name in ("mac_sidebar.py", "start-mac.sh", "version.py", "sidebar-config.json",
                     "mac-settings.json", "quota-history.json", "custom.py", "update-config.json"):
            (self.old/name).write_bytes(b"# old\n")
        self.before = self.files()
        self.env = self.old/".mac-env/py312-arm64-fixture"
        self.env.mkdir(parents=True)
        self.python = self.env/"bin/python"
        self.current = self.env.parent/"current"
        self.current.write_bytes(b"previous\n")

    def files(self):
        return {file.name: file.read_bytes() for file in self.old.iterdir() if file.is_file()}

    def test_update_keeps_local_state_and_switches_only_after_check(self):
        (self.new/"quota-history.json").write_bytes(b"private fixture")
        (self.new/"other.py").write_bytes(b"not in payload")
        with patch.object(setup, "_check") as check:
            backup = setup.deploy(self.new, self.old, self.python)
        check.assert_called_once_with(self.python, self.old)
        self.assertEqual(self.current.read_bytes().strip(), self.env.name.encode())
        self.assertFalse((self.old/"other.py").exists())
        for name, data in self.before.items():
            if name in setup.PROGRAM:
                self.assertEqual((backup/name).read_bytes(), data)
                self.assertEqual((self.old/name).read_bytes(), b"# new\n")
            else:
                self.assertEqual((self.old/name).read_bytes(), data)
                self.assertFalse((backup/name).exists())

    def test_failed_import_or_activation_restores_old_and_removes_new_files(self):
        for name in ("_check", "_activate"):
            with self.subTest(step=name), patch.object(setup, name, side_effect=OSError), \
                    self.assertRaises(OSError):
                setup.deploy(self.new, self.old, self.python)
            self.assertEqual(self.files(), self.before)
            self.assertEqual(self.current.read_bytes(), b"previous\n")

    def test_mid_copy_failure_restores_every_replaced_file(self):
        real = setup._replace
        def copy(src, dest):
            if src == self.new/"mac_setup.py":
                raise PermissionError
            real(src, dest)
        with patch.object(setup, "_replace", side_effect=copy), self.assertRaises(PermissionError):
            setup.deploy(self.new, self.old, self.python)
        self.assertEqual(self.files(), self.before)

    def test_missing_broken_or_crlf_payload_aborts_before_backup(self):
        path = self.new/"mac_app.py"
        path.unlink()
        with self.assertRaises(ValueError):
            setup.deploy(self.new, self.old, self.python)
        path.write_bytes(b"def invalid(\n")
        with self.assertRaises(SyntaxError):
            setup.deploy(self.new, self.old, self.python)
        path.write_bytes(b"pass\n")
        (self.new/"start-mac.sh").write_bytes(b"#!/bin/sh\r\n")
        with self.assertRaises(ValueError):
            setup.deploy(self.new, self.old, self.python)
        self.assertEqual(self.files(), self.before)
        self.assertFalse((self.old/".update-backups").exists())

    def test_rejects_self_nested_other_apps_git_and_irregular_files(self):
        for root in (self.new, self.new/"nested", self.base, self.base/"no-app"):
            with self.assertRaises(ValueError):
                setup.validate_target(self.new, root)
        (self.old/".git").mkdir()
        with self.assertRaises(ValueError):
            setup.validate_target(self.new, self.old)
        (self.old/".git").rmdir()
        (self.old/"mac_model.py").mkdir()
        with self.assertRaises(ValueError):
            setup.deploy(self.new, self.old, self.python)
        self.assertEqual(self.files(), self.before)

    def test_lock_is_never_broken_by_another_launch(self):
        # On a real Mac this exercises the kernel. Windows has no fcntl module.
        if os.name == "posix":
            with setup.exclusive(self.old), self.assertRaises(RuntimeError):
                with setup.exclusive(self.old):
                    self.fail("duplicate owner")
            with setup.exclusive(self.old):
                pass
        else:
            lock = Mock(side_effect=BlockingIOError)
            module = SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=lock)
            with patch.dict(sys.modules, fcntl=module), patch.object(os, "O_NOFOLLOW", 0, create=True), \
                    self.assertRaises(RuntimeError):
                with setup.exclusive(self.old):
                    self.fail("duplicate owner")
            self.assertEqual(lock.call_args.args[1], 6)
            self.assertTrue((self.old/".mac-sidebar.lock").is_file())

    def test_platform_rejects_translation_and_wrong_os(self):
        with patch.object(sys, "platform", "darwin"), patch("platform.machine", return_value="arm64"), \
                patch.object(subprocess, "run", return_value=SimpleNamespace(stdout="0")) as run:
            self.assertEqual(setup.check_platform(), "arm64")
            run.return_value.stdout = "1"
            with self.assertRaises(RuntimeError):
                setup.check_platform()
        with patch.object(sys, "platform", "win32"), self.assertRaises(RuntimeError):
            setup.check_platform()

    def test_dependency_failure_cannot_change_current(self):
        with patch.object(setup, "ROOT", self.new), patch.object(subprocess, "run",
                side_effect=[None, subprocess.CalledProcessError(1, "pip")]) as run, \
                self.assertRaises(subprocess.CalledProcessError):
            setup._prepare_env(self.old, "arm64")
        self.assertIn("--only-binary=:all:", run.call_args.args[0])
        self.assertIn("--require-hashes", run.call_args.args[0])
        self.assertEqual(self.current.read_bytes(), b"previous\n")

    def test_package_program_inventory_is_complete_and_clean(self):
        setup.validate_files(setup.ROOT)
        self.assertEqual(len(setup.PROGRAM), len(set(setup.PROGRAM)))
        for name in setup.PROGRAM:
            self.assertEqual(Path(name).name, name)
            self.assertFalse(name.endswith((".json", ".log", ".exe", ".ps1", ".ico")))
        for name in setup.MAC_TESTS:
            self.assertTrue((setup.ROOT/name).is_file(), name)

    def test_explicit_probe_redacts_details_and_rejects_missing_quota(self):
        good = {"quotaAccount":"main", "remaining":86, "fiveHour":None,
                "id":"sensitive-account", "planType":"private-plan"}
        with patch.object(cli, "selection", return_value=("main", None)), \
                patch("mac_model.read_quota", return_value=good) as quota, \
                patch("sidebar_data.fetch_usage", side_effect=OSError("private-cli-output")), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            cli.probe(SimpleNamespace(account="main"))
            quota.side_effect=RuntimeError("private-login-error")
            with self.assertRaises(SystemExit):
                cli.probe(SimpleNamespace(account="main"))
        text=output.getvalue()
        self.assertNotIn("86", text)
        self.assertNotIn("sensitive", text)
        self.assertNotIn("private", text)
        self.assertIn('"weekly": true', text)
        self.assertIn('"weekly": false', text)

    def test_background_requires_ready_signal(self):
        for ack in (b"", b"1"):
            child = Mock()
            child.poll.return_value = None
            with patch("select.select", return_value=([1], [], [])), patch.object(os, "read", return_value=ack), \
                    patch.object(subprocess, "Popen", return_value=child) as start, \
                    contextlib.redirect_stdout(io.StringIO()):
                if not ack:
                    with self.assertRaises(RuntimeError):
                        cli.background(False)
                    child.terminate.assert_called_once()
                    child.wait.assert_called_once()
                else:
                    cli.background(True)
                    child.terminate.assert_not_called()
                    self.assertIn("--demo", start.call_args.args[0])
                self.assertTrue(start.call_args.kwargs["start_new_session"])


if __name__ == "__main__":
    unittest.main()
