# On a clean Windows machine: install, run, update, start normally, remove. Any wrong step fails the job.
param([string]$Machine)
trap { Write-Host "::error title=the check stopped ($Machine)::line $($_.InvocationInfo.ScriptLineNumber): $($_.Exception.Message -replace '\s+', ' ')"; exit 1 }
$app = "$env:LOCALAPPDATA\MUSAI"; $data = "$env:LOCALAPPDATA\MUSAI-data"; $out = "$env:RUNNER_TEMP\o"; mkdir $out | Out-Null
$run = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'; $failed = @()
function Say($title, $text) { Write-Host "::notice title=$title ($Machine)::$text" }
function Check($what, $ok) { if (-not $ok) { $script:failed += $what; Write-Host "::error title=$what ($Machine)::failed" } }
function Result($file, $seconds) {
  for ($i = 0; $i -lt $seconds * 2 -and -not (Test-Path $file); $i++) { Start-Sleep -Milliseconds 500 }
  Start-Sleep 1; if (Test-Path $file) { Get-Content $file -Raw -Encoding utf8 | ConvertFrom-Json }
}
$this = Get-Content releases/this/line.txt; $next = Get-Content releases/next/line.txt

$t = Get-Date; $setup = Start-Process (Get-ChildItem releases/this/*Setup.exe) '--silent' -PassThru -Wait
Say 'install' "exit $($setup.ExitCode), $([math]::Round(((Get-Date) - $t).TotalSeconds, 1)) s"
Say 'installed files' ((Get-ChildItem $app | ForEach-Object Name) -join ', ')
Check 'program in place' (Test-Path "$app\current\MUSAI.exe")
Check 'start menu' (Test-Path "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\MUS+AI.lnk")

# The next version, served like GitHub does: one folder for each version.
$site = "$out\site"; mkdir "$site" | Out-Null; Copy-Item releases/next "$site\v$($next.Split(' ')[0])" -Recurse
$web = Start-Process python "-m http.server 8123 --bind 127.0.0.1 --directory $site" -PassThru -WindowStyle Hidden
Start-Process "$app\MUS+AI.exe" "--selftest $out\first.json --update-from http://127.0.0.1:8123 --release `"$next`""
$first = Result "$out\first.json" 240; Say 'first run' ($first | ConvertTo-Json -Compress -Depth 5)
Check 'runs' ($first.ok -and $first.version -eq $this.Split(' ')[0])
Check 'update downloaded' ($first.update -eq 'ready')
$second = Result "$out\updated.json" 180; Say 'updated' ($second | ConvertTo-Json -Compress -Depth 5)
Check 'runs after the update' ($second.ok -and $second.version -eq $next.Split(' ')[0])
Stop-Process $web -ErrorAction SilentlyContinue

# As a professor opens it, with its own data folder.
Start-Sleep 3; Start-Process "$app\MUS+AI.exe"
for ($i = 0; $i -lt 120 -and -not (Select-String 'startup complete' "$data\logs\musai.log" -Quiet -ErrorAction SilentlyContinue); $i++) { Start-Sleep -Milliseconds 500 }
Check 'opens normally' (Select-String 'startup complete' "$data\logs\musai.log" -Quiet -ErrorAction SilentlyContinue)
Start-Sleep 3; Get-Process MUSAI -ErrorAction SilentlyContinue | Stop-Process -Force; Start-Sleep 2

if (-not (Test-Path $run)) { New-Item $run -Force | Out-Null }
Set-ItemProperty $run 'MUS+AI' "`"$app\MUS+AI.exe`" --background"
$remove = Start-Process "$app\Update.exe" '--uninstall --silent' -PassThru -Wait; Start-Sleep 4
$left = (Get-ItemProperty $run).'MUS+AI'
Say 'remove' "exit $($remove.ExitCode), program gone: $(-not (Test-Path "$app\current")), data kept: $(Test-Path "$data\musai.db"), opens with Windows: $([bool]$left)"
Check 'program removed' (-not (Test-Path "$app\current"))
Check 'data kept' (Test-Path "$data\musai.db")
Check 'no longer opens with Windows' (-not $left)
if ($failed) { throw "Failed: $($failed -join ', ')" }
