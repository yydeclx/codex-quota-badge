"""Entry-only checks: never execute the installer or access the real registry."""
import json
from pathlib import Path
import re
import subprocess
import sys
import types
import unittest
from unittest.mock import patch


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
ENTRY = HERE / "install-codex-entry.ps1"
SOURCE = ENTRY.read_text(encoding="utf-8")
PWSH = Path("C:/Program Files/PowerShell/7/pwsh.exe")
CHECK = re.search(r"\$checkStartup = @'\n(.*?)\n'@", SOURCE, re.S).group(1)


class MemoryRegistry(types.ModuleType):
    HKEY_CURRENT_USER = 1
    REG_SZ = 1

    def __init__(self, values=None, missing_key=False, denied=False):
        super().__init__("winreg")
        self.values = dict(values or {})
        self.missing_key = missing_key
        self.denied = denied
        self.writes = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def OpenKey(self, hive, key):
        if self.denied:
            raise PermissionError("denied by test")
        if self.missing_key:
            raise FileNotFoundError(key)
        return self

    def CreateKey(self, hive, key):
        if self.denied:
            raise PermissionError("denied by test")
        self.missing_key = False
        return self

    def QueryValueEx(self, key, name):
        if name not in self.values:
            raise FileNotFoundError(name)
        return self.values[name]

    def SetValueEx(self, key, name, reserved, kind, value):
        self.writes.append((name, value, kind))
        self.values[name] = (value, kind)

    def DeleteValue(self, *args):
        raise AssertionError("Sidebar startup must never be disabled here")


class StartupTests(unittest.TestCase):
    def prepare(self, registry):
        # Load the real helper against a fake module, before it can import winreg.
        startup = types.ModuleType("sidebar_startup")
        startup.__file__ = str(ROOT / "sidebar_startup.py")
        with patch.dict(sys.modules, {"winreg": registry}):
            exec(compile((ROOT / "sidebar_startup.py").read_text(encoding="utf-8"),
                         startup.__file__, "exec"), startup.__dict__)
        return startup

    def check(self, registry, startup=None, pythonw_exists=True):
        startup = startup or self.prepare(registry)
        with patch.dict(sys.modules, {"winreg": registry, "sidebar_startup": startup}), \
             patch.object(sys, "argv", ["entry-test", str(ROOT)]), \
             patch.object(sys, "path", list(sys.path)), \
             patch.object(Path, "is_file", return_value=pythonw_exists):
            exec(compile(CHECK, str(ENTRY) + ":checkStartup", "exec"), {})
        return startup

    def test_disabled_sidebar_startup_stays_disabled(self):
        registry = MemoryRegistry({"Unrelated": ("keep me", 1)})
        self.check(registry)
        self.assertEqual(registry.values, {"Unrelated": ("keep me", 1)})
        self.assertEqual(registry.writes, [])

    def test_missing_run_key_stays_absent(self):
        registry = MemoryRegistry(missing_key=True)
        self.check(registry)
        self.assertTrue(registry.missing_key)
        self.assertEqual(registry.writes, [])

    def test_enabled_sidebar_startup_is_preserved(self):
        registry = MemoryRegistry()
        startup = self.prepare(registry)
        registry.values[startup.NAME] = (startup.command(), 1)
        self.check(registry, startup)
        self.check(registry, startup)
        self.assertEqual(registry.values[startup.NAME], (startup.command(), 1))
        self.assertEqual(registry.writes, [])

    def test_foreign_custom_empty_and_wrong_type_values_are_preserved(self):
        registry = MemoryRegistry()
        startup = self.prepare(registry)
        for existing in [
            ('"C:\\other\\pythonw.exe" "D:\\other\\sidebar_supervisor.py"', 1),
            (startup.command() + " --custom", 1),
            ("", 1),
            (startup.command(), 2),
        ]:
            with self.subTest(existing=existing):
                registry.values = {startup.NAME: existing, "Unrelated": ("keep", 1)}
                before = dict(registry.values)
                with self.assertRaisesRegex(SystemExit, "left unchanged"):
                    self.check(registry, startup)
                self.assertEqual(registry.values, before)
                self.assertEqual(registry.writes, [])

    def test_missing_pythonw_and_permission_error_do_not_write(self):
        registry = MemoryRegistry()
        with self.assertRaisesRegex(SystemExit, "pythonw.exe not found"):
            self.check(registry, pythonw_exists=False)
        self.assertEqual(registry.writes, [])
        registry.denied = True
        with self.assertRaises(PermissionError):
            self.check(registry)
        self.assertEqual(registry.writes, [])

@unittest.skipUnless(PWSH.is_file(), "PowerShell 7 is required for AST checks")
class PowerShellTests(unittest.TestCase):
    def test_only_fresh_owned_pending_worker_is_reused(self):
        result = self.inspect(r'''
$function = $ast.Find({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Get-OwnedPendingInlineWorker'}, $true)
. ([scriptblock]::Create($function.Extent.Text))
$launcher='D:\安装 A\composer-inline-validation\launch.py'
function Get-CimInstance { param($ClassName,$Filter) return $script:worker }
$worker=[pscustomobject]@{Name='pythonw.exe';ProcessId=71;CommandLine=('"C:\Python\pythonw.exe" "'+$launcher+'" --managed --wait-pid 99')}
$status=[pscustomobject]@{state='waiting-for-normal-exit';previousPid=99;launcherPid=71;updatedAt=95}
$results=@([bool](Get-OwnedPendingInlineWorker $status $launcher 99 100))
$results+= [bool](Get-OwnedPendingInlineWorker $status $launcher 100 100)
$results+= [bool](Get-OwnedPendingInlineWorker $status $launcher 99 120)
$results+= [bool](Get-OwnedPendingInlineWorker $status $launcher 99 90)
$worker.CommandLine=$worker.CommandLine.Replace('安装 A','other')
$results+= [bool](Get-OwnedPendingInlineWorker $status $launcher 99 100)
$results | ConvertTo-Json -Compress
''', path=ROOT/'composer-inline-validation/start-inline.ps1')
        self.assertEqual(result, [True, False, False, False, False])

    def inspect(self, body, path=ENTRY):
        # Parse only. Never dot-source, invoke or create a scriptblock for ENTRY.
        prefix = r"""
$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    $env:NATIVE_ENTRY_TEST_PATH, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw ($errors | Out-String) }
"""
        import os
        result = subprocess.run(
            [str(PWSH), "-NoProfile", "-NonInteractive", "-Command", prefix + body],
            env={**os.environ, "NATIVE_ENTRY_TEST_PATH": str(path)},
            capture_output=True, text=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_parse_and_remove_branch_excludes_all_startup_actions(self):
        result = self.inspect(r"""
$branch = @($ast.EndBlock.Statements | Where-Object {
    $_ -is [System.Management.Automation.Language.IfStatementAst] -and
    $_.Clauses[0].Item1.Extent.Text -eq '-not $Remove'
})
if ($branch.Count -ne 1) { throw 'Expected one guarded install branch' }
$commands = @($ast.FindAll({
    param($node) $node -is [System.Management.Automation.Language.CommandAst]
}, $true))
$external = @($commands | Where-Object { $_.InvocationOperator -eq 'Ampersand' })
$guarded = @($external | Where-Object {
    $_.Extent.StartOffset -ge $branch[0].Extent.StartOffset -and
    $_.Extent.EndOffset -le $branch[0].Extent.EndOffset
})
@{
    external = @($external | ForEach-Object { $_.Extent.Text })
    guarded = $guarded.Count
    commands = @($commands | ForEach-Object { $_.GetCommandName() })
    install = $branch[0].Extent.Text
} | ConvertTo-Json -Depth 5 -Compress
""")
        self.assertEqual(len(result["external"]), 2)
        self.assertEqual(result["guarded"], 2)
        self.assertIn("$python -I -B -c $checkStartup $root", result["external"][0])
        self.assertIn("'start.ps1'", result["external"][1])
        self.assertIn("$LASTEXITCODE -ne 0", result["install"])
        for forbidden in [
            "Invoke-CimMethod", "Invoke-Expression", "taskkill",
            "Set-ItemProperty", "Set-Content", "Resolve-Path", "Out-File",
        ]:
            self.assertNotIn(forbidden, result["commands"])

    def test_guard_identity_requires_executable_full_script_and_not_self(self):
        results = self.inspect(r"""
foreach ($name in @('Test-OwnedInlineGuard')) {
    $function = $ast.Find({
        param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -eq $name
    }, $true)
    . ([scriptblock]::Create($function.Extent.Text))
}
$exe = 'C:\Program Files\PowerShell\7\pwsh.exe'
$guard = 'D:\安装 A [1]\composer-inline-validation\inline-supervisor.ps1'
$command = '"' + $exe + '" -NoProfile -WindowStyle Hidden -File "' + $guard + '"'
$cases = @(
    @{exe=$exe; command=$command; id=71; created='a'},
    @{exe=$exe; command=($command + ' -RecoverPid 19512 -Once'); id=71; created='a'},
    @{exe=$exe; command=('pwsh.exe -File "' + $guard + '"'); id=71; created='a'},
    @{exe=$exe; command=$command; id=99; created='a'},
    @{exe='C:\other\pwsh.exe'; command=$command; id=71; created='a'},
    @{exe='C:\Python\python.exe'; command=$command; id=71; created='a'},
    @{exe=$exe; command=$command.Replace('安装 A', 'other'); id=71; created='a'},
    @{exe=$exe; command=($command + '.backup'); id=71; created='a'},
    @{exe=$exe; command=('pwsh.exe -Command "echo ' + $guard + '"'); id=71; created='a'},
    @{exe=$exe; command=($command + ' -Command anything'); id=71; created='a'},
    @{exe=$exe; command=($command + ' -RecoverPid 12;anything'); id=71; created='a'},
    @{exe=$exe; command=$command; id=71; created=$null}
)
@($cases | ForEach-Object {
    $info = [pscustomobject]@{
        ExecutablePath=$_.exe; CommandLine=$_.command; ProcessId=$_.id; CreationDate=$_.created
    }
    Test-OwnedInlineGuard $info $exe $guard 99
}) | ConvertTo-Json -Compress
""")
        self.assertEqual(results, [True] * 3 + [False] * 9)

    def test_dom_registration_and_reconcile_use_only_mock_registry(self):
        result = self.inspect(r"""
foreach ($functionName in @('Test-OwnedInlineArguments', 'Register-InlineGuard')) {
    $function = $ast.Find({
        param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -eq $functionName
    }, $true)
    . ([scriptblock]::Create($function.Extent.Text))
}
$runKey = 'mock:Run'
$name = 'CodexComposerInline'
$pwsh = 'C:\Program Files\PowerShell\7\pwsh.exe'
$guard = 'D:\安装 A [1]\composer-inline-validation\inline-supervisor.ps1'
$expected = '"' + $pwsh + '" -NoProfile -WindowStyle Hidden -File "' + $guard + '"'
function Test-Path { param($LiteralPath) return $script:keyExists }
function Get-ItemProperty {
    param($LiteralPath)
    $value = [pscustomobject]@{Unrelated='keep'}
    if ($null -ne $script:entry) { $value | Add-Member NoteProperty $name $script:entry }
    return $value
}
function Get-Item {
    param($LiteralPath)
    $key = [pscustomobject]@{}
    $key | Add-Member ScriptMethod GetValueKind { param($n) return $script:kind }
    return $key
}
function New-Item {
    param($Path, [switch]$Force)
    if ($Path -ne $runKey) { throw 'Unexpected key' }
    $script:writes++
    $script:keyExists = $true
}
function New-ItemProperty {
    param($LiteralPath, $Name, $Value, $PropertyType, [switch]$Force)
    if ($Force -or $LiteralPath -ne $runKey -or $Name -ne 'CodexComposerInline' -or
        $PropertyType -ne 'String') { throw 'Unexpected registration' }
    if ($script:race) { throw 'Value already exists' }
    $script:writes++
    $script:entry = if ($script:badReadback) { 'unexpected' } else { $Value }
    $script:kind = 'String'
}
$results = foreach ($case in @(
    @{entry=$null; key=$false; reconcile=$false; kind='String'},
    @{entry=$null; key=$false; reconcile=$true; kind='String'},
    @{entry=$null; key=$true; reconcile=$true; kind='String'},
    @{entry=$expected; key=$true; reconcile=$false; kind='String'},
    @{entry=$expected; key=$true; reconcile=$true; kind='String'},
    @{entry=('"' + $pwsh + '" -ExecutionPolicy Bypass -File "' + $guard + '"'); key=$true; reconcile=$true; kind='String'},
    @{entry=$expected.Replace('安装 A', 'other'); key=$true; reconcile=$false; kind='String'},
    @{entry=$expected.Replace('安装 A', 'other'); key=$true; reconcile=$true; kind='String'},
    @{entry=$expected; key=$true; reconcile=$false; kind='ExpandString'},
    @{entry=($expected + ' -Command anything'); key=$true; reconcile=$false; kind='String'},
    @{entry=''; key=$true; reconcile=$false; kind='String'},
    @{entry=$null; key=$true; reconcile=$false; kind='String'; race=$true},
    @{entry=$null; key=$true; reconcile=$false; kind='String'; bad=$true}
)) {
    $script:entry = $case.entry
    $script:keyExists = $case.key
    $script:kind = $case.kind
    $script:writes = 0
    $script:race = $case.race
    $script:badReadback = $case.bad
    $failure = $null
    try { Register-InlineGuard -PreserveChoice:$case.reconcile } catch { $failure = $_.Exception.Message }
    [pscustomobject]@{entry=$script:entry; writes=$script:writes; failure=$failure; key=$script:keyExists}
}
@{expected=$expected; results=@($results)} | ConvertTo-Json -Depth 5 -Compress
""")
        rows = result["results"]
        self.assertEqual(rows[0]["entry"], result["expected"])
        self.assertEqual(rows[0]["writes"], 2)
        self.assertFalse(rows[1]["key"])
        for row in rows[1:6]:
            self.assertEqual(row["writes"], 0)
            self.assertIsNone(row["failure"])
        for row in rows[6:11]:
            self.assertEqual(row["writes"], 0)
            self.assertIn("left unchanged", row["failure"])
        self.assertIn("already exists", rows[11]["failure"])
        self.assertIn("verification failed", rows[12]["failure"])

    def test_update_only_reconciles_existing_choices(self):
        result = self.inspect(r"""
$calls = @($ast.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.CommandAst] -and
    $node.InvocationOperator -eq 'Ampersand' -and
    $node.Extent.Text -like '*install-codex-entry.ps1*'
}, $true))
@{calls=@($calls | ForEach-Object { $_.Extent.Text })} | ConvertTo-Json -Compress
""", path=ROOT / "update.ps1")
        self.assertEqual(len(result["calls"]), 1)
        self.assertTrue(result["calls"][0].endswith(" -Reconcile"))
        self.assertNotIn("-Remove", result["calls"][0])

    def test_guard_stop_uses_single_process_and_rechecks_identity(self):
        result = self.inspect(r"""
foreach ($name in @('Test-OwnedInlineGuard', 'Stop-OwnedInlineGuard')) {
    $function = $ast.Find({
        param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -eq $name
    }, $true)
    . ([scriptblock]::Create($function.Extent.Text))
}
$exe = 'C:\Program Files\PowerShell\7\pwsh.exe'
$guard = 'D:\own\composer-inline-validation\inline-supervisor.ps1'
$script:stopped = [Collections.Generic.List[int]]::new()
$script:disposed = [Collections.Generic.List[int]]::new()
$script:opened = [Collections.Generic.List[int]]::new()
$script:initial = @(701, 702, 703, 704, $PID | ForEach-Object {
    [pscustomobject]@{
        ProcessId=$_; ExecutablePath=$exe; CreationDate='original'
        CommandLine=('pwsh.exe -NoProfile -File "' + $guard + '"')
    }
})
function Get-CimInstance {
    param($ClassName, $Filter)
    if ($ClassName -ne 'Win32_Process') { throw 'Unexpected class' }
    if ($Filter -eq "Name='pwsh.exe'") { return $script:initial }
    if ($Filter -notmatch '^ProcessId=(\d+)$') { throw 'Unexpected filter' }
    $id = [int]$Matches[1]
    $item = ($script:initial | Where-Object ProcessId -eq $id).PSObject.Copy()
    if ($id -eq 702) { $item.CreationDate = 'reused PID' }
    if ($id -eq 703) { $item.CommandLine = 'pwsh.exe -File "D:\other.ps1"' }
    # Return a new CIM-like snapshot, not the original candidate object.
    return $item
}
function Get-Process {
    param($Id, $ErrorAction)
    $script:opened.Add([int]$Id)
    if ($Id -eq 704) { return $null }
    $process = [pscustomobject]@{Id=[int]$Id; Handle=123; HasExited=$false}
    $process | Add-Member ScriptMethod Dispose { $script:disposed.Add($this.Id) }
    return $process
}
function Stop-Process {
    param($InputObject, $ErrorAction)
    if ($null -eq $InputObject -or $ErrorAction -ne 'Stop') { throw 'Unexpected stop arguments' }
    $script:stopped.Add($InputObject.Id)
}
Stop-OwnedInlineGuard $exe $guard
@{stopped=@($script:stopped); disposed=@($script:disposed); opened=@($script:opened)} |
    ConvertTo-Json -Compress
""")
        self.assertEqual(result["stopped"], [701])
        self.assertEqual(result["disposed"], [701, 702, 703])
        self.assertEqual(result["opened"], [701, 702, 703, 704])

    def test_cleanup_only_runs_after_install_reconcile_return(self):
        result = self.inspect(r"""
$branch = @($ast.EndBlock.Statements | Where-Object {
    $_ -is [System.Management.Automation.Language.IfStatementAst] -and
    $_.Clauses[0].Item1.Extent.Text -eq '-not $Remove'
})[0]
$stops = @($ast.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.CommandAst] -and
    $node.GetCommandName() -eq 'Stop-Process'
}, $true))
$cleanup = @($ast.EndBlock.Statements | Where-Object {
    $_.Extent.Text -eq 'Stop-OwnedInlineGuard -PwshPath $pwsh -GuardPath $guard'
})
$launch = @($branch.Clauses[0].Item2.Statements | Where-Object {
    $_ -is [System.Management.Automation.Language.IfStatementAst] -and
    $_.Clauses[0].Item1.Extent.Text -eq '-not $Reconcile'
})
@{
    returns = $branch.Clauses[0].Item2.Statements[-1] -is [System.Management.Automation.Language.ReturnStatementAst]
    cleanupAfterReturn = $cleanup.Count -eq 1 -and $cleanup[0].Extent.StartOffset -gt $branch.Extent.EndOffset
    stops = @($stops | ForEach-Object { $_.Extent.Text })
    launch = $launch[0].Extent.Text
    install = $branch.Extent.Text
} | ConvertTo-Json -Compress
""")
        self.assertTrue(result["returns"])
        self.assertTrue(result["cleanupAfterReturn"])
        self.assertEqual(result["stops"], ["Stop-Process -InputObject $process -ErrorAction Stop"])
        self.assertIn("Start-Process -FilePath $pwsh -WindowStyle Hidden", result["launch"])
        self.assertIn("('\"' + $guard + '\"')", result["launch"])
        self.assertIn("Register-InlineGuard -PreserveChoice:$Reconcile", result["install"])
        self.assertNotIn("CodexComposerInline/stop", SOURCE)
        self.assertIn("if ($Remove -and $Reconcile) { throw", SOURCE)

    def test_legacy_matching_rejects_other_paths_and_incidental_arguments(self):
        results = self.inspect(r"""
$function = $ast.Find({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
    $node.Name -eq 'Test-OwnedInlineArguments'
}, $true)
# Execute this pure string-matching function alone, not the installation script.
. ([scriptblock]::Create($function.Extent.Text))
$target = 'D:\安装 A [1]\composer-inline-validation\inline-supervisor.ps1'
$own = '-NoProfile -WindowStyle Hidden -File "' + $target + '"'
$cases = @(
    $own,
    ('-File "' + $target + '"'),
    ('-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $target + '"'),
    $own.ToUpperInvariant(),
    $own.Replace('安装 A', 'other'),
    ($own + ' -Command "anything"'),
    ('-Command "echo ' + $target + '"'),
    $own.Replace('.ps1"', '.ps1.extra"'),
    ('-File "D:\other.ps1" "' + $target + '"')
)
@($cases | ForEach-Object {
    Test-OwnedInlineArguments $_ $target
}) | ConvertTo-Json -Compress
""")
        self.assertEqual(results, [True] * 4 + [False] * 5)

    def test_cleanup_is_scoped_to_original_legacy_entry_names(self):
        # Validate deletion sites structurally; do not call their registry/COM APIs.
        result = self.inspect(r"""
$deletions = @($ast.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.CommandAst] -and
    $node.GetCommandName() -in @('Remove-ItemProperty', 'Remove-Item')
}, $true))
@($deletions | ForEach-Object { $_.Extent.Text }) | ConvertTo-Json -Compress
""")
        self.assertEqual(result, [
            "Remove-ItemProperty -LiteralPath $runKey -Name $name",
            "Remove-Item -LiteralPath $path",
        ])
        self.assertIn("$name = 'CodexComposerInline'", SOURCE)
        self.assertIn("$link.TargetPath -ieq $pwsh", SOURCE)
        self.assertIn("Test-OwnedInlineArguments $link.Arguments $spec.Script", SOURCE)
        self.assertNotIn(".Save(", SOURCE)
        self.assertNotIn("set_enabled(False)", SOURCE)


if __name__ == "__main__":
    unittest.main()
