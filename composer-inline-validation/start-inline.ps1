param([int]$MainPid,[long]$MainWindow,[string]$GuardThread,[int]$TakeoverPid,[switch]$Disable,[switch]$WaitForExit,[switch]$AtSignIn,[switch]$RequireHost)
$ErrorActionPreference='Stop'
$runtime=Join-Path $env:LOCALAPPDATA 'CodexComposerInline'
function Get-OwnedPendingInlineWorker($Status, [string]$LauncherPath, [int]$HostPid, [double]$Now) {
    if ($null -eq $Status -or $Status.state -ne 'waiting-for-normal-exit' -or
        $Status.previousPid -ne $HostPid -or $Status.launcherPid -isnot [long] -and $Status.launcherPid -isnot [int] -or
        $Status.launcherPid -le 0 -or $null -eq $Status.updatedAt -or
        $Now - [double]$Status.updatedAt -lt 0 -or $Now - [double]$Status.updatedAt -gt 10) { return $null }
    $worker=Get-CimInstance Win32_Process -Filter "ProcessId=$($Status.launcherPid)"
    $scriptPattern='(?:^|\s)"'+[regex]::Escape($LauncherPath)+'"(?:\s|$)'
    if ($worker -and $worker.Name -in @('python.exe','pythonw.exe') -and
        $worker.CommandLine -match $scriptPattern -and
        $worker.CommandLine -match ('(?:^|\s)--wait-pid\s+'+$HostPid+'(?:\s|$)')) { return $worker }
    return $null
}
$null=New-Item -Path $runtime -ItemType Directory -Force
$stop=Join-Path $runtime 'stop'
if($Disable){ $null=New-Item -Path $stop -ItemType File -Force; return }
$config=(Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../sidebar-config.json')).Path
if($AtSignIn -or $TakeoverPid){
    if(Test-Path -LiteralPath $stop){return}
    $settings=Get-Content -LiteralPath $config -Raw | ConvertFrom-Json
    $showBottomBar=if($settings.composerDisplayEnabled -is [bool]){$settings.composerDisplayEnabled}else{
        [bool]($settings.items | Where-Object {$_.type -eq 'session_usage' -and ($null -eq $_.enabled -or $_.enabled -eq $true)})
    }
    if(-not $showBottomBar){return}
}
$package=Get-AppxPackage -Name OpenAI.Codex | Sort-Object Version -Descending | Select-Object -First 1
if(-not $package){throw 'Codex desktop is not installed'}
$exe=Join-Path $package.InstallLocation 'app/ChatGPT.exe'
$launcher=Join-Path $PSScriptRoot 'launch.py'
$python=Join-Path (Split-Path (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source) 'pythonw.exe'
$argsLine='"{0}" --managed --exe "{1}" --runtime "{2}" --legacy-config "{3}"' -f $launcher,$exe,$runtime,$config
$running=@(Get-CimInstance Win32_Process -Filter "Name='ChatGPT.exe'" | Where-Object {$_.ExecutablePath -ieq $exe -and $_.CommandLine -notmatch '--type=|--user-data-dir='})
if($RequireHost -and -not $running.Count){return}
if($AtSignIn -and $running.Count){
    # Windows can restore the normal client before the sign-in entry runs.
    # Keep the launch pending without closing or replacing its live window.
    if($running.Count -ne 1){return}
    if($running[0].CommandLine -match 'remote-debugging-pipe'){
        # Another healthy bridge already owns this host. An orphaned client
        # uses the same normal-exit recovery as a plain desktop window.
        $lease=try {Get-Content -LiteralPath (Join-Path $runtime 'lease.json') -Raw -ErrorAction Stop | ConvertFrom-Json} catch {$null}
        if($lease.pid -eq $running[0].ProcessId -and [double]$lease.expires -gt ([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000)){return}
    }
    $argsLine+=' --wait-pid {0}' -f $running[0].ProcessId
} elseif($TakeoverPid){
    $takeover=$running | Where-Object ProcessId -eq $TakeoverPid
    if(-not $takeover -or $takeover.CommandLine -match 'remote-debugging-pipe'){return}
    $argsLine+=' --wait-pid {0}' -f $TakeoverPid
} elseif($MainPid){
    $main=$running | Where-Object ProcessId -eq $MainPid
    if(-not $main -or $main.CommandLine -match 'remote-debugging-pipe' -or (Get-Process -Id $MainPid).MainWindowHandle.ToInt64() -ne $MainWindow -or $GuardThread -notmatch '^[0-9a-f-]{36}$'){throw 'Main window or active chat changed'}
    $argsLine+=' --wait-pid {0}' -f $MainPid
} elseif($WaitForExit -and $running.Count -gt 0){
    if($running.Count -ne 1){throw 'More than one Codex main process was found'}
    if($running[0].CommandLine -match 'remote-debugging-pipe'){
        $statusPath=Join-Path $runtime 'status.json'
        $status=try {Get-Content -LiteralPath $statusPath -Raw -ErrorAction Stop | ConvertFrom-Json} catch {$null}
        $lease=try {Get-Content -LiteralPath (Join-Path $runtime 'lease.json') -Raw -ErrorAction Stop | ConvertFrom-Json} catch {$null}
        $now=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000
        if($status.state -eq 'active' -and $status.pid -eq $running[0].ProcessId -and
                $lease.pid -eq $status.pid -and [double]$lease.expires -gt $now){'AlreadyInline';return}
        throw 'Close the existing Codex session normally and retry the inline launcher'
    }
    $argsLine+=' --wait-pid {0}' -f $running[0].ProcessId
} elseif($running){
    # If already open, activate it through normal Windows single-instance handling.
    Start-Process -FilePath $exe
    return
}
if(Test-Path -LiteralPath $stop){
    if($AtSignIn -or $TakeoverPid){return}
    Remove-Item -LiteralPath $stop
}
$before=Get-Date
# Reuse the guard's verified pending worker instead of spawning a second
# process that fails the launch mutex and reports a misleading startup error.
if ($running.Count -eq 1) {
    $pendingStatus=try {Get-Content -LiteralPath (Join-Path $runtime 'status.json') -Raw -ErrorAction Stop | ConvertFrom-Json} catch {$null}
    $pending=Get-OwnedPendingInlineWorker $pendingStatus $launcher $running[0].ProcessId ([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000)
    if ($pending) {
        if ($WaitForExit) { 'WaitingForExit'; return }
        return [pscustomobject]@{LauncherPid=$pending.ProcessId;StatusFile=(Join-Path $runtime 'status.json')}
    }
}
# Keep the user's document-access context. WMI reparenting can expose encrypted
# renderer assets as raw protected bytes even when the same user can read them.
$p=Start-Process -FilePath $python -ArgumentList $argsLine -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -PassThru
$launcherPid=$p.Id
if($WaitForExit){
    $statusPath=Join-Path $runtime 'status.json'
    # Check the result written by the background process, which can have a
    # different view of protected package files from this foreground shell.
    for($i=0;$i -lt 40;$i++){
        $stateFile=Get-Item -LiteralPath $statusPath -ErrorAction SilentlyContinue
        if($stateFile -and $stateFile.LastWriteTime -ge $before){
            try{$state=(Get-Content -LiteralPath $statusPath -Raw | ConvertFrom-Json).state}catch{$state=$null}
            if($state -eq 'waiting-for-normal-exit'){'WaitingForExit';return}
            if($state -in @('connecting','waiting-for-composer','active','disabled')){'StartingInline';return}
            if($state -in @('blocked','error','cancelled','closed','disconnected','not-mounted')){throw "Inline launcher: $state"}
        }
        if(-not (Get-Process -Id $launcherPid -ErrorAction SilentlyContinue)){throw 'Inline launcher exited before startup'}
        Start-Sleep -Milliseconds 100
    }
    if($running){throw 'Could not verify that the inline launcher is waiting for Codex'}
    'StartingInline';return
}
[pscustomobject]@{LauncherPid=$launcherPid;StatusFile=(Join-Path $runtime 'status.json')}
