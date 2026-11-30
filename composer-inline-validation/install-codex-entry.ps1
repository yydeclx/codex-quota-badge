param([switch]$Remove, [switch]$Reconcile)
$ErrorActionPreference = 'Stop'
if ($PSVersionTable.PSVersion.Major -lt 7) { throw 'PowerShell 7 required' }
if ($Remove -and $Reconcile) { throw '-Remove and -Reconcile are mutually exclusive' }
$pwsh = Join-Path $PSHOME 'pwsh.exe'
$root = Split-Path -Parent $PSScriptRoot
# Do not resolve files: removal must work even when those files are missing.
$launcher = Join-Path $PSScriptRoot 'start-inline.ps1'
$guard = Join-Path $PSScriptRoot 'inline-supervisor.ps1'
$runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$name = 'CodexComposerInline'

function Test-OwnedInlineArguments([string]$Arguments, [string]$ScriptPath) {
    # Match a complete -File invocation, never an incidental path in -Command.
    $pattern = '^\s*(?:-NoProfile\s+)?(?:-ExecutionPolicy\s+Bypass\s+)?(?:-WindowStyle\s+Hidden\s+)?-File\s+"' +
        [regex]::Escape($ScriptPath) + '"\s*$'
    return $Arguments -imatch $pattern
}

function Test-OwnedInlineGuard($ProcessInfo, [string]$PwshPath, [string]$GuardPath, [int]$CurrentPid = $PID) {
    if ($null -eq $ProcessInfo -or $ProcessInfo.ProcessId -le 0 -or
        $ProcessInfo.ProcessId -eq $CurrentPid -or
        $ProcessInfo.ExecutablePath -ine $PwshPath -or
        $null -eq $ProcessInfo.CreationDate) { return $false }
    $exe = [regex]::Escape($PwshPath)
    $script = [regex]::Escape($GuardPath)
    $fileArgument = '"' + $script + '"'
    if ($GuardPath -notmatch '\s') { $fileArgument += '|' + $script }
    # ExecutablePath is authoritative; the command token may be just pwsh.exe.
    # Only known pwsh/guard switches are allowed, with a full -File path.
    $pattern = '^\s*(?:"' + $exe + '"|' + $exe + '|pwsh(?:\.exe)?)\s+' +
        '(?:(?:-NoProfile|-NonInteractive|-ExecutionPolicy\s+Bypass|-WindowStyle\s+Hidden)\s+)*' +
        '-File\s+(?:' + $fileArgument + ')' +
        '(?:\s+(?:-Once|-RecoverPid\s+[1-9][0-9]*))*\s*$'
    return [string]$ProcessInfo.CommandLine -imatch $pattern
}

function Stop-OwnedInlineGuard([string]$PwshPath, [string]$GuardPath) {
    $candidates = @(Get-CimInstance Win32_Process -Filter "Name='pwsh.exe'")
    foreach ($candidate in $candidates) {
        if (-not (Test-OwnedInlineGuard $candidate $PwshPath $GuardPath)) { continue }
        $process = Get-Process -Id $candidate.ProcessId -ErrorAction SilentlyContinue
        if ($null -eq $process) { continue }
        try {
            # Hold a handle, then recheck identity to avoid stopping a reused PID.
            $null = $process.Handle
            $current = Get-CimInstance Win32_Process -Filter "ProcessId=$($candidate.ProcessId)"
            if ((Test-OwnedInlineGuard $current $PwshPath $GuardPath) -and
                $current.CreationDate -eq $candidate.CreationDate) {
                # Single process only: never terminate the Python bridge/tree.
                Stop-Process -InputObject $process -ErrorAction Stop
            }
        } catch {
            if (-not $process.HasExited) { throw }
        } finally {
            $process.Dispose()
        }
    }
}

function Register-InlineGuard([switch]$PreserveChoice) {
    $property = $null
    if (Test-Path -LiteralPath $runKey) {
        $property = (Get-ItemProperty -LiteralPath $runKey).PSObject.Properties[$name]
    }
    if ($null -ne $property) {
        $prefix = '"' + $pwsh + '" '
        $existing = [string]$property.Value
        $kind = (Get-Item -LiteralPath $runKey).GetValueKind($name)
        if ($kind -ne [Microsoft.Win32.RegistryValueKind]::String -or
            -not $existing.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase) -or
            -not (Test-OwnedInlineArguments ($existing.Substring($prefix.Length)) $guard)) {
            throw 'CodexComposerInline already exists with a different command or type; left unchanged'
        }
        return
    }
    # An absent Run value may mean the user disabled it, or uses a Startup link.
    # Updates must preserve either choice, never create or migrate an entry.
    if ($PreserveChoice) { return }
    $command = '"' + $pwsh + '" -NoProfile -WindowStyle Hidden -File "' + $guard + '"'
    if (-not (Test-Path -LiteralPath $runKey)) {
        $null = New-Item -Path $runKey
    }
    # No -Force: a concurrently registered value must not be overwritten.
    $null = New-ItemProperty -LiteralPath $runKey -Name $name -Value $command -PropertyType String
    $actual = (Get-ItemProperty -LiteralPath $runKey).PSObject.Properties[$name]
    if ($null -eq $actual -or $actual.Value -cne $command -or
        (Get-Item -LiteralPath $runKey).GetValueKind($name) -ne [Microsoft.Win32.RegistryValueKind]::String) {
        throw 'DOM guard login entry verification failed'
    }
}

if (-not $Remove) {
    foreach ($required in @('sidebar_startup.py', 'sidebar_supervisor.py', 'sidebar_plugin.py', 'start.ps1',
            'composer-inline-validation/start-inline.ps1', 'composer-inline-validation/inline-supervisor.ps1')) {
        if (-not (Test-Path -LiteralPath (Join-Path $root $required) -PathType Leaf)) {
            throw "Missing sidebar file: $required"
        }
    }
    $python = (Get-Command python.exe -ErrorAction Stop).Source
    # Read only: absence is also a valid sidebar autostart choice.
    $checkStartup = @'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import sidebar_startup as startup
import winreg

if not Path(sys.executable).with_name('pythonw.exe').is_file():
    raise SystemExit('pythonw.exe not found')
expected = startup.command()
try:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, startup.KEY) as key:
        existing = winreg.QueryValueEx(key, startup.NAME)
except FileNotFoundError:
    existing = None
if existing is not None and existing != (expected, winreg.REG_SZ):
    raise SystemExit('CodexSidebarCompanion already exists with a different command; left unchanged')
'@
    & $python -I -B -c $checkStartup $root
    if ($LASTEXITCODE -ne 0) { throw 'Sidebar login verification failed; inline entries were left unchanged' }
    Register-InlineGuard -PreserveChoice:$Reconcile

    if (-not $Reconcile) {
        # Existing mutexes enforce single instances. Never stop a live guard/bridge.
        & $pwsh -NoProfile -WindowStyle Hidden -File (Join-Path $root 'start.ps1')
        if ($LASTEXITCODE -ne 0) { throw 'Sidebar startup failed' }
        Start-Process -FilePath $pwsh -WindowStyle Hidden -ArgumentList @(
            '-NoProfile', '-WindowStyle', 'Hidden', '-File', ('"' + $guard + '"'))
    }
    return
}

# -Remove deliberately retains independent sidebar autostart and Python workers.
# Only remove entries whose full command identifies this installation.
if (Test-Path -LiteralPath $runKey) {
    $properties = Get-ItemProperty -LiteralPath $runKey
    $property = $properties.PSObject.Properties[$name]
    if ($null -ne $property) {
        $prefix = '"' + $pwsh + '" '
        $old = [string]$property.Value
        if ($old.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase) -and
            (Test-OwnedInlineArguments ($old.Substring($prefix.Length)) $guard)) {
            Remove-ItemProperty -LiteralPath $runKey -Name $name
        } else {
            Write-Warning 'CodexComposerInline is not a recognized entry for this installation; left unchanged'
        }
    }
}
Stop-OwnedInlineGuard -PwshPath $pwsh -GuardPath $guard
$shell = $null
foreach ($spec in @(
    @{Folder='Programs'; Name='Codex.lnk'; Script=$launcher},
    @{Folder='Startup'; Name='Codex 内嵌底栏守护.lnk'; Script=$guard},
    @{Folder='Startup'; Name='Codex 输入框底栏.lnk'; Script=$launcher}
)) {
    $folder = [Environment]::GetFolderPath($spec.Folder)
    if (-not $folder) { continue }
    $path = Join-Path $folder $spec.Name
    if (Test-Path -LiteralPath $path -PathType Leaf) {
        if ($null -eq $shell) { $shell = New-Object -ComObject WScript.Shell }
        # CreateShortcut opens the existing link; never Save or create a new icon.
        $link = $shell.CreateShortcut($path)
        if ($link.TargetPath -ieq $pwsh -and
            (Test-OwnedInlineArguments $link.Arguments $spec.Script)) {
            Remove-Item -LiteralPath $path
        }
    }
}
