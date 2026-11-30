"""Package allowlists and real PowerShell staging/update in inert temp installs.

No release publication, real sidebar startup, gateway apply or user settings
changes. The production publish staging section is exercised up to its test
gate, then archived; full release smoke tests are outside this fixture's scope.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
import zipfile

import gateway_delta as g

ROOT = Path(__file__).resolve().parent
PWSH = Path(r"C:\Program Files\PowerShell\7\pwsh.exe")
PATCH = "gateway-patches/ocx-2.100.10-reported-only.ocxpatch"
GATEWAY_FILES = {"gateway_delta.py", "gateway_patch.py", PATCH}
PRESERVED = {"gateway-patch-config.json", "gateway-patch-status.json"}


def array(source, name):
    match = re.search(r"\$" + name + r"\s*=\s*@\((.*?)\)", source, re.S)
    if not match:
        raise AssertionError("Missing array " + name)
    return re.findall(r"'([^']+)'", match[1])


class PackageManifestTests(unittest.TestCase):
    def test_program_allowlists_match_and_exclude_local_opt_in(self):
        manifest = json.loads((ROOT / "package-manifest.json").read_text(encoding="utf-8-sig"))
        publisher = array((ROOT / "publish-release.ps1").read_text(encoding="utf-8-sig"), "files")
        updater = array((ROOT / "update.ps1").read_text(encoding="utf-8-sig"), "programFiles")
        for files in (manifest["programFiles"], publisher, updater):
            self.assertTrue(GATEWAY_FILES.issubset(files))
            self.assertFalse(PRESERVED.intersection(files))
            self.assertEqual(len(files), len(set(files)))
        self.assertEqual(set(manifest["programFiles"]), set(publisher))
        self.assertEqual(set(publisher) | {"package-manifest.json"}, set(updater))
        self.assertTrue(PRESERVED.issubset(manifest["preservedFiles"]))


@unittest.skipUnless(os.name == "nt" and PWSH.is_file(), "Requires Windows and PowerShell 7")
class PackageExecutionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="gateway-package-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "package 新版"
        self.target = self.root / "install 旧版"
        self.source.mkdir()
        self.target.mkdir()
        self.publish_text = (ROOT / "publish-release.ps1").read_text(encoding="utf-8-sig")
        update_text = (ROOT / "update.ps1").read_text(encoding="utf-8-sig")
        self.files = array(update_text, "programFiles")
        # Fixtures intentionally have inert entry points; actual updater,
        # delta consumer and migration helper run unchanged.
        for name in self.files:
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# inert fixture\n", encoding="utf-8")
        for name in ("update.ps1", "gateway_delta.py", "window_mode.py", "package-manifest.json"):
            shutil.copyfile(ROOT / name, self.source / name)
        for name in (".codex-plugin/plugin.json", "skills/sidebar-management/SKILL.md"):
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}\n", encoding="utf-8")
        (self.source / "start.ps1").write_text("'started' | Set-Content (Join-Path $PSScriptRoot 'fixture-started'); exit 0\n")
        (self.source / "composer-inline-validation/install-codex-entry.ps1").write_text("param([switch]$Remove)\nexit 0\n")
        for name in ("manage.py", "sidebar_plugin.py", "start.ps1"):
            (self.target / name).write_text("# old fixture\n")
        base = self.root / "fixture-base.exe"
        base.write_bytes(b"fixture original\0" * 32)
        g.build_patch(base, base, self.source / PATCH, "2.100.10")
        self.local_state = {
            "gateway-patch-config.json": b'{ "enabled": true, "local": "preserve" }\r\n',
            "gateway-patch-status.json": b'{ "state": "machine-specific" }\r\n',
        }
        for name, data in self.local_state.items():
            (self.target / name).write_bytes(data)
            (self.source / name).write_bytes(b'{"enabled": false, "doNotCopy": true}')

    def run_script(self, script, args):
        result = subprocess.run([str(PWSH), "-NoProfile", "-NonInteractive", "-File", str(script), *args],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                encoding="utf-8", errors="replace", timeout=45)
        return result

    def assert_preserved(self):
        for name, data in self.local_state.items():
            self.assertEqual((self.target / name).read_bytes(), data)
            for backup in self.target.glob(".update-backups/*"):
                self.assertFalse((backup / name).exists())

    def test_update_copies_nested_patch_and_preserves_machine_opt_in(self):
        result = self.run_script(self.source / "update.ps1", ["-TargetPath", str(self.target)])
        self.assertEqual(result.returncode, 0, result.stdout)
        for name in GATEWAY_FILES:
            self.assertEqual((self.source / name).read_bytes(), (self.target / name).read_bytes())
        self.assert_preserved()
        self.assertTrue((self.target / "fixture-started").exists())

    def test_update_does_not_create_opt_in_on_fresh_machine(self):
        for name in self.local_state:
            (self.target / name).unlink()
        result = self.run_script(self.source / "update.ps1", ["-TargetPath", str(self.target)])
        self.assertEqual(result.returncode, 0, result.stdout)
        for name in PRESERVED:
            self.assertFalse((self.target / name).exists())

    def test_update_missing_patch_rejects_before_touching_target(self):
        (self.source / PATCH).unlink()
        before = {p.name: p.read_bytes() for p in self.target.iterdir()}
        result = self.run_script(self.source / "update.ps1", ["-TargetPath", str(self.target)])
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(PATCH, result.stdout)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.target.iterdir()})

    def test_update_corrupt_patch_rejects_before_touching_target(self):
        (self.source / PATCH).write_bytes(b"corrupt patch")
        before = {p.name: p.read_bytes() for p in self.target.iterdir()}
        result = self.run_script(self.source / "update.ps1", ["-TargetPath", str(self.target)])
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("网关增量包校验失败", result.stdout)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.target.iterdir()})

    def stage_release(self):
        # Reuse production setup, exact Copy-Program loop, generated manifest,
        # consumer validation and bounded cleanup; omit tests/publish/startup.
        prefix = self.publish_text.split(" foreach($module in @(", 1)[0]
        cleanup = self.publish_text.rsplit("} finally {", 1)[1]
        script = self.source / "stage-only.ps1"
        script.write_text(prefix + " [IO.Compression.ZipFile]::CreateFromDirectory($stage,$zip)\n} finally {" + cleanup, encoding="utf-8")
        output = self.root / "artifacts"
        result = self.run_script(script, ["-Owner", "fixture", "-Repository", "fixture", "-Version", "2.0.0",
                                          "-PrepareOnly", "-OutputDirectory", str(output)])
        return result, output / "codex-quota-badge-2.0.0.zip"

    def test_release_stage_zip_contains_exact_patch_not_machine_settings(self):
        result, archive = self.stage_release()
        self.assertEqual(result.returncode, 0, result.stdout)
        with zipfile.ZipFile(archive) as z:
            names = set(z.namelist())
            self.assertTrue(GATEWAY_FILES.issubset(names))
            self.assertFalse(PRESERVED.intersection(names))
            for name in GATEWAY_FILES:
                self.assertEqual(z.read(name), (self.source / name).read_bytes())
            manifest = json.loads(z.read("package-manifest.json"))
            self.assertTrue(PRESERVED.issubset(manifest["preservedFiles"]))
            self.assertTrue(GATEWAY_FILES.issubset(manifest["programFiles"]))
        self.assert_preserved()

    def test_release_stage_corrupt_patch_cannot_produce_archive(self):
        (self.source / PATCH).write_bytes(b"bad patch")
        result, archive = self.stage_release()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertFalse(archive.exists())
        self.assert_preserved()


if __name__ == "__main__":
    unittest.main()
