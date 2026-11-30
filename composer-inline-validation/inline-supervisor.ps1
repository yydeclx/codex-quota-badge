param([switch]$Once,[int]$RecoverPid)
$ErrorActionPreference='Stop'
$launcher=Join-Path $PSScriptRoot 'start-inline.ps1'
if($RecoverPid){
    # Validate the currently open host before waiting for a normal exit.
    $package=Get-AppxPackage -Name OpenAI.Codex | Sort-Object Version -Descending | Select-Object -First 1
    if(-not $package){throw 'Codex desktop is not installed'}
    $exe=Join-Path $package.InstallLocation 'app/ChatGPT.exe'
    $hostProcess=Get-CimInstance Win32_Process -Filter "ProcessId=$RecoverPid"
    if(-not $hostProcess -or $hostProcess.ExecutablePath -ine $exe -or $hostProcess.CommandLine -match '--type=|--user-data-dir='){
        throw 'Recovery requires the verified main Codex process'
    }
    $client=Get-Process -Id $RecoverPid -ErrorAction Stop
    $null=$client.Handle
    $workerInfo=Get-CimInstance Win32_Process -Filter "ProcessId=$($hostProcess.ParentProcessId)"
    $workerScript=[regex]::Escape((Join-Path $PSScriptRoot 'launch.py'))
    $worker=$null
    if($workerInfo.Name -in @('pythonw.exe','python.exe') -and $workerInfo.CommandLine -match ('(?:^|[\s"])'+$workerScript+'(?:[\s"]|$)') -and $workerInfo.CreationDate -le $hostProcess.CreationDate){
        $worker=Get-Process -Id $workerInfo.ProcessId -ErrorAction SilentlyContinue
        if($worker){$null=$worker.Handle}
    }
    $stop=Join-Path $env:LOCALAPPDATA 'CodexComposerInline/stop'
    # A chat can stay open for hours. Keep this request pending until the
    # verified process exits or the existing stop marker cancels recovery.
    Write-Output "Waiting for normal exit of Codex PID $RecoverPid"
    while(-not $client.WaitForExit(2000)){
        if(Test-Path -LiteralPath $stop){return}
    }
    if($worker -and -not $worker.WaitForExit(15000)){throw 'Previous inline bridge did not release the launcher lock'}
}
# Reconcile after a failed start and after a later launch from the original app
# icon. After a healthy client closes, stay idle until the user opens it again.
$runtime=Join-Path $env:LOCALAPPDATA 'CodexComposerInline'
$stop=Join-Path $runtime 'stop'
$mutex=[Threading.Mutex]::new($false,'Local\CodexComposerInlineSupervisor')
$owned=$false
try {
    try {$owned=$mutex.WaitOne(0)} catch [Threading.AbandonedMutexException] {$owned=$true}
    if(-not $owned){return}
    $loginStartPending=$true
    $delay=5
    do {
        if(Test-Path -LiteralPath $stop){return}
        if($loginStartPending -or (Get-Process -Name ChatGPT -ErrorAction SilentlyContinue)){
            try {
                $attemptStart=[DateTime]::UtcNow
                $started=& $launcher -AtSignIn -RequireHost:(-not $loginStartPending)
                if($Once){return $started}
                # No worker means disabled, already managed or a host race.
                # Do not reopen a client the user may have just closed.
                $loginStartPending=$false
                if($started.LauncherPid){
                    $worker=Get-Process -Id $started.LauncherPid -ErrorAction SilentlyContinue
                    if($worker){
                        try {$worker.WaitForExit()} finally {$worker.Dispose()}
                    }
                    # The worker may already have exited before Get-Process.
                    $statusFile=Get-Item -LiteralPath $started.StatusFile -ErrorAction SilentlyContinue
                    if($statusFile -and $statusFile.LastWriteTimeUtc -ge $attemptStart){
                        $status=Get-Content -LiteralPath $statusFile.FullName -Raw | ConvertFrom-Json
                        $loginStartPending=$status.launcherPid -eq $started.LauncherPid -and
                            $status.state -eq 'blocked' -and $status.stage -eq 'checking-assets'
                    }
                }
            } catch {
                if($Once){throw}
            }
            $maxDelay=if($loginStartPending){300}else{60}
            $delay=[Math]::Min($maxDelay,2*$delay)
        } else {
            $delay=5
        }
        Start-Sleep -Seconds $delay
    } while(-not $Once)
} finally {
    if($owned){$mutex.ReleaseMutex()}
    $mutex.Dispose()
}
