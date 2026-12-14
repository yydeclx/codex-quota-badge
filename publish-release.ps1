[CmdletBinding()]
param(
 [Parameter(Mandatory=$true)][string]$Owner,
 [Parameter(Mandatory=$true)][string]$Repository,
 [Parameter(Mandatory=$true)][ValidatePattern('^\d+\.\d+\.\d+$')][string]$Version,
 [string]$Notes='', [string]$NotesFile='', [switch]$PrepareOnly, [string]$OutputDirectory=''
)
$ErrorActionPreference='Stop';Set-StrictMode -Version Latest
if($PSVersionTable.PSVersion.Major -lt 7){throw '发布要求 PowerShell 7'}
$root=[IO.Path]::GetFullPath($PSScriptRoot)
$out=if($OutputDirectory){[IO.Path]::GetFullPath($OutputDirectory)}else{$root}
$null=New-Item -ItemType Directory -Path $out -Force
$tempRoot=[IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd([IO.Path]::DirectorySeparatorChar)
$stage=Join-Path $tempRoot ('codex-quota-release-'+[guid]::NewGuid().ToString('N'))
$zip=Join-Path $out "codex-quota-badge-$Version.zip"
$files=@('version.py','quota_badge.py','quota_styles.py','quota_accounting.py','quota_attribution.py','quota_evidence.py','quota_native_evidence.py','native_badge.py','sidebar_plugin.py','sidebar_compat.py','window_mode.py','sidebar_activity.py','sidebar_context.py','font_fallback.py','sidebar_data.py','sidebar_details.py','runtime_health.py','sidebar_manager.py','sidebar_modules.py','sidebar_options.py','sidebar_startup.py','sidebar_styles.py','sidebar_telemetry.py','live_metrics.py','session_usage.py','session_usage_card.py','session_usage_view.py','composer_usage.py','composer_anchor.py','composer_font.py','sidebar_transparency.py','sidebar_maintenance.py','sidebar_supervisor.py','reset_signals.py','gateway_delta.py','gateway_patch.py','gateway-patches/ocx-2.100.10-reported-only.ocxpatch','update_client.py','update_prompt.py','mac_sidebar.py','mac_setup.py','mac_model.py','mac_app.py','mac_codex.py','requirements-mac.txt','MACOS.md','start-mac.sh','install-mac.sh','update-mac.sh','tooltip_card.py','hover_panel.py','interaction_runtime.py','ui_presence.py','ui_render.py','manager_icons.py','manager_widgets.py','manage.py','start.ps1','manage.ps1','start-polling-backup.ps1','install.ps1','update.ps1','PORTABLE-INSTALL.md','README.md','codex-monochrome.ico','codex-original.ico','composer-inline-validation/start-inline.ps1','composer-inline-validation/install-codex-entry.ps1','composer-inline-validation/inline-supervisor.ps1','composer-inline-validation/launch.py','composer-inline-validation/devtools_pipe.py','composer-inline-validation/usage_bridge.py','composer-inline-validation/legacy-widget.mjs','composer-inline-validation/codex-host.mjs')
$assets=[Collections.Generic.List[string]]::new()
if($NotesFile){$Notes=Get-Content -LiteralPath $NotesFile -Raw -Encoding utf8}
function Copy-Program([string]$name,[string]$destinationRoot){
 $source=Join-Path $root $name
 if(!(Test-Path -LiteralPath $source -PathType Leaf)){throw "缺少程序文件：$name"}
 $destination=Join-Path $destinationRoot $name
 New-Item -ItemType Directory -Path (Split-Path -Parent $destination) -Force | Out-Null
 Copy-Item -LiteralPath $source -Destination $destination
}
try {
 New-Item -ItemType Directory -Path $stage | Out-Null
 foreach($f in $files){Copy-Program $f $stage}
 Copy-Program '.codex-plugin/plugin.json' $stage
 Copy-Program 'skills/sidebar-management/SKILL.md' $stage
 $skill=Join-Path $stage 'skills/sidebar-management/SKILL.md'
 $portableSkill=(Get-Content -LiteralPath $skill -Raw -Encoding utf8).Replace('真实运行目录：`D:/AI/Codex/ai-software/codex-quota-badge`','运行目录：用户解压本安装包的目录（包含 manage.py）')
 Set-Content -LiteralPath $skill -Value $portableSkill -Encoding utf8NoBOM -NoNewline
 # Fresh-install defaults; never publish this machine's settings.
 $config=@{version=1;quotaAccount='auto';style='01';quotaStyle='02';topOffset=3;refreshSeconds=60;realtimeMetricsEnabled=$true;activityEnabled=$true;composerDisplayEnabled=$true;items=@(@{id='chatgpt_today';type='opencodex_today';provider='openai';label='ChatGPT';enabled=$true;gapAfter=-2},@{id='weekly_quota';type='weekly_quota';label='周额度';enabled=$true;gapAfter=0});services=@();shortcuts=@()}
 $config|ConvertTo-Json -Depth 10|Set-Content -LiteralPath (Join-Path $stage 'sidebar-config.json') -Encoding utf8NoBOM
 @{version=$Version;programFiles=$files;directories=@('.codex-plugin','skills');preservedFiles=@('sidebar-config.json','mac-settings.json','window-mode.json','update-config.json','gateway-patch-config.json','gateway-patch-status.json','quota-history.json','quota-alert-state.json','connection-history.json','session-usage-selection.json','reset-signals.json','status.json','sidebar-status.json','update-status.json')}|ConvertTo-Json -Depth 10|Set-Content -LiteralPath (Join-Path $stage 'package-manifest.json') -Encoding utf8NoBOM
 # Fail closed before packaging: validate the forward payload without applying it.
 & python -B (Join-Path $stage 'gateway_delta.py') inspect (Join-Path $stage 'gateway-patches/ocx-2.100.10-reported-only.ocxpatch') | Out-Null
 if($LASTEXITCODE -ne 0){throw '网关增量包校验失败'}
 foreach($module in @('test_mac_model','test_mac_setup','test_mac_app','test_mac_codex','test_provider_items',
                     'test_toolbar_rendering','test_dual_quota_styles','test_hover_interactions','test_manager_spacing','test_sidebar_transparency',
                     'test_gateway_patch','test_live_metrics','test_session_usage_card','test_companion_stacking','test_gateway_delta','test_gateway_package','test_context_lifetime','test_live_account_quota','test_quota_attribution','test_quota_evidence','test_quota_native_evidence','test_update_client','test_reset_signals','test_quota_windows','test_quota_account_selection','test_quota_account_settings','test_quota_account_history','test_quota_account_runtime','test_quota_accounting','test_two_source_ledger','test_two_source_review','test_two_source_ui','test_sidebar_activity','test_modules','test_provider_indicators','test_sidebar_data','test_power_mode','test_stability','test_maintenance','test_supervisor','test_popup_compat','test_topic_panel','test_quota_recovery','test_window_mode','test_windows_update','test_popup_native','test_diagnostics','test_sidebar_settings')){
  & python -m unittest $module -q
  if($LASTEXITCODE -ne 0){throw "专项测试失败：$module"}
 }
 & python -m unittest discover -s composer-inline-validation -p 'test_*.py' -q
 if($LASTEXITCODE -ne 0){throw '内嵌底栏测试失败'}
 Push-Location $stage
 try {
  & python -B -I -c 'from pathlib import Path; import sys,json; sys.path.insert(0,str(Path.cwd())); [compile(p.read_text(encoding="utf-8-sig"),str(p),"exec") for p in Path.cwd().rglob("*.py")]; import sidebar_plugin,sidebar_compat,window_mode,sidebar_details,sidebar_manager,mac_sidebar,quota_accounting; assert window_mode.load_mode()=="child"; assert window_mode.child_entry().name=="sidebar_plugin.py"; from sidebar_data import load_config; assert load_config()["realtimeMetricsEnabled"] is True; from sidebar_data import composer_enabled; assert composer_enabled(load_config()); from version import PLUGIN_VERSION; assert PLUGIN_VERSION==json.loads(Path("package-manifest.json").read_text(encoding="utf-8-sig"))["version"]==json.loads(Path(".codex-plugin/plugin.json").read_text(encoding="utf-8-sig"))["version"]'
  if($LASTEXITCODE -ne 0){throw '干净安装包依赖或版本检查失败'}
  & python -B (Join-Path $stage 'composer-inline-validation/launch.py') --help | Out-Null
  if($LASTEXITCODE -ne 0){throw '安装包内嵌底栏启动器依赖检查失败'}
 } finally {Pop-Location}
 if(Test-Path -LiteralPath $zip){throw "发布包已存在，请先核对：$zip"}
 # ZipFile retains dot directories that Compress-Archive silently omits.
 [IO.Compression.ZipFile]::CreateFromDirectory($stage,$zip,[IO.Compression.CompressionLevel]::Optimal,$false)
 $assets.Add($zip)
 $macZip=Join-Path $out "codex-quota-badge-$Version-macos.zip"
 & python -I -B (Join-Path $root 'package_mac.py') $stage $macZip
 if($LASTEXITCODE -ne 0){throw 'macOS 安装包检查失败'}
 $assets.Add($macZip)
 $records=@($assets|ForEach-Object {@{asset=(Split-Path $_ -Leaf);sha256=(Get-FileHash -LiteralPath $_ -Algorithm SHA256).Hash.ToLower();size=(Get-Item -LiteralPath $_).Length}})
 $hashFile=Join-Path $out "SHA256SUMS-$Version.txt"
 @($records|ForEach-Object {$_.sha256+'  '+$_.asset})|Set-Content -LiteralPath $hashFile -Encoding utf8NoBOM
 @{version=$Version;tag="v$Version";asset=(Split-Path $zip -Leaf);sha256=$records[0].sha256;owner=$Owner;repository=$Repository;preparedAt=(Get-Date).ToUniversalTime().ToString('o');notes=$Notes;assets=$records}|ConvertTo-Json -Depth 10|Set-Content -LiteralPath (Join-Path $out 'release-manifest.json') -Encoding utf8NoBOM
 if(!$PrepareOnly){
  if(!(Get-Command gh -ErrorAction SilentlyContinue)){throw '未找到 gh，安装包已准备但未发布'}
  $notePath=Join-Path $stage 'release-notes.md';Set-Content -LiteralPath $notePath -Value $Notes -Encoding utf8NoBOM
  & gh release create "v$Version" @assets $hashFile --repo "$Owner/$Repository" --title "Codex Quota Badge v$Version" --notes-file $notePath --latest
  if($LASTEXITCODE -ne 0){throw 'GitHub 发布失败，请先核对远端实际状态再重试'}
 }
 $records|ConvertTo-Json
} finally {
 $resolved=[IO.Path]::GetFullPath($stage)
 if(!$resolved.StartsWith($tempRoot+[IO.Path]::DirectorySeparatorChar,[StringComparison]::OrdinalIgnoreCase) -or !(Split-Path $resolved -Leaf).StartsWith('codex-quota-release-')){throw '临时目录范围校验失败，未清理'}
 if(Test-Path -LiteralPath $resolved){Remove-Item -LiteralPath $resolved -Recurse -Force}
}
