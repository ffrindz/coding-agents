# Install the agents and the story-ctl controller for VS Code and the Copilot CLI (Windows), then check the install.
# usage: powershell -ExecutionPolicy Bypass -File tools\install.ps1     (from the root of this repository)
$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '..')
# where the Copilot CLI looks: COPILOT_HOME when set, else .copilot in your user profile
$ch = if ($env:COPILOT_HOME) { $env:COPILOT_HOME } else { Join-Path $env:USERPROFILE '.copilot' }
$ag = Join-Path $ch 'agents'
$sc = Join-Path $env:USERPROFILE '.story-ctl'
if ($env:COPILOT_HOME) { Write-Host "NOTE: COPILOT_HOME is set, so the agents go to $ag. VS Code may still read $env:USERPROFILE\.copilot\agents; if the story agent is missing from its agent picker, copy them there too." }
New-Item -ItemType Directory -Force -Path $ag, $sc | Out-Null
# a linked agents folder (symlink or junction to this repository) needs no copy; copying a file onto itself fails
$agTarget = (Get-Item $ag).Target
$agReal = if ($agTarget) { (Resolve-Path ($agTarget | Select-Object -First 1)).Path } else { (Resolve-Path $ag).Path }
if ($agReal.TrimEnd('\') -ne (Get-Location).Path.TrimEnd('\')) {
    Copy-Item -Path '*.agent.md' -Destination $ag -Force
    Write-Host "agents copied to $ag"
} else {
    Write-Host "agents: $ag already points at this repository"
}
Copy-Item -Path 'tools\story-ctl.py' -Destination (Join-Path $sc 'story-ctl.py') -Force
$pk = Join-Path $sc 'storyctl'
if (Test-Path $pk) { Remove-Item -Recurse -Force $pk }
New-Item -ItemType Directory -Force -Path $pk | Out-Null
Copy-Item -Path 'tools\storyctl\*.py' -Destination $pk -Force
Write-Host "controller copied to $sc (story-ctl.py and the storyctl package)"
$cc = Join-Path $env:USERPROFILE '.confluence-ctl'
New-Item -ItemType Directory -Force -Path $cc | Out-Null
Copy-Item -Path 'tools\confluence.py' -Destination (Join-Path $cc 'confluence.py') -Force
Write-Host "confluence script copied to $cc"
if (-not (Get-Command code -ErrorAction SilentlyContinue)) { Write-Host "NOTE: 'code' is not on PATH, so stops will not open in an editor tab by themselves; use the link in the chat instead." }

# ---- check the install ----
# PowerShell does not stop when a program fails, so every check reads the program's exit code or output itself
$ErrorActionPreference = 'Continue'
$failed = @()
if (-not (Get-Command py -ErrorAction SilentlyContinue)) {
    Write-Host "FAILED: the Python launcher 'py' was not found; the story agent runs 'py'. Install Python from python.org (it includes py), then run this script again."
    exit 1
}
Write-Host ("python: " + ((& py --version 2>&1) | Out-String).Trim())
$script = Join-Path $sc 'story-ctl.py'
# story-ctl starts copilot without a shell, which on Windows finds only copilot.exe, not an npm copilot.cmd or .ps1 wrapper
$cpExe = Get-Command copilot.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
$cpAny = Get-Command copilot -ErrorAction SilentlyContinue | Select-Object -First 1
if ($cpExe) {
    $cpVer = ((& $cpExe.Source --version 2>&1) | Out-String).Trim()
    if ($LASTEXITCODE -eq 0) { Write-Host "copilot: $cpVer ($($cpExe.Source))" }
    else { $failed += "the Copilot CLI at $($cpExe.Source) does not start ($cpVer)" }
} elseif ($cpAny) {
    $failed += "the Copilot CLI found is $($cpAny.Source), a wrapper script; story-ctl can only start copilot.exe. Install the standalone Copilot CLI (for example with winget) so that copilot.exe is on PATH"
} else {
    $failed += "the Copilot CLI (copilot.exe) is not on PATH; story-ctl runs every agent through it. Install it and sign in, then run this script again"
}
if (Get-Command git -ErrorAction SilentlyContinue) { Write-Host ("git: " + ((& git --version 2>&1) | Out-String).Trim()) }
else { $failed += "git is not on PATH; story-ctl needs it to track the working tree" }
foreach ($f in Get-ChildItem -Path '*.agent.md') {
    if (-not (Test-Path (Join-Path $ag $f.Name))) { $failed += "agent file $($f.Name) is missing from $ag" }
}
$want = ((Select-String -Path 'tools\storyctl\state.py' -Pattern "^VERSION = '(.*)'").Matches[0].Groups[1].Value)
$got = ((& py -c "import sys; sys.path.insert(0, sys.argv[1]); from storyctl.state import VERSION; print(VERSION)" $sc 2>&1) | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or $got -ne $want) { $failed += "installed controller is version '$got', this repository has $want" }
& py $script --help *> $null
if ($LASTEXITCODE -ne 0) { $failed += "the installed controller does not start: run py `"$script`" --help to see why" }
# the story agent's guard, fed the exact command story.agent.md runs, and one it must refuse
$okCmd = @{ toolName = 'powershell'; toolArgs = @{ command = 'py "$env:USERPROFILE\.story-ctl\story-ctl.py" --chat' } } | ConvertTo-Json -Compress
$badCmd = @{ toolName = 'powershell'; toolArgs = @{ command = 'Remove-Item -Recurse src' } } | ConvertTo-Json -Compress
$allow = (($okCmd | & py $script --hook-guard 2>&1) | Out-String).Trim()
$deny = (($badCmd | & py $script --hook-guard 2>&1) | Out-String).Trim()
if ($allow -ne '{}') { $failed += "the story agent's guard refuses its own command, so every story would be blocked ($allow)" }
if ($deny -notmatch '"deny"') { $failed += "the story agent's guard allows other commands ($deny)" }
# the confluence agent's script: its version, and its guard fed a command from confluence.agent.md and one it must refuse
$cscript = Join-Path $cc 'confluence.py'
$cwant = ((Select-String -Path 'tools\confluence.py' -Pattern "^VERSION = '(.*)'").Matches[0].Groups[1].Value)
$cgot = ((& py $cscript --version 2>&1) | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or $cgot -ne $cwant) { $failed += "installed confluence script is version '$cgot', this repository has $cwant" }
$cOk = @{ toolName = 'powershell'; toolArgs = @{ command = 'py "$env:USERPROFILE\.confluence-ctl\confluence.py" search "onboarding" --space PAY' } } | ConvertTo-Json -Compress
$cBad = @{ toolName = 'powershell'; toolArgs = @{ command = 'Invoke-WebRequest https://example.com' } } | ConvertTo-Json -Compress
$callow = (($cOk | & py $cscript --hook-guard 2>&1) | Out-String).Trim()
$cdeny = (($cBad | & py $cscript --hook-guard 2>&1) | Out-String).Trim()
if ($callow -ne '{}') { $failed += "the confluence agent's guard refuses its own command ($callow)" }
if ($cdeny -notmatch '"deny"') { $failed += "the confluence agent's guard allows other commands ($cdeny)" }

if ($failed.Count -gt 0) {
    foreach ($m in $failed) { Write-Host "FAILED: $m" }
    Write-Host "Install NOT verified: fix the items above and run this script again."
    exit 1
}
Write-Host "Install verified (story-ctl $want, confluence script $cwant). In VS Code, open a new chat, choose the story agent and paste a story."
if (-not (Test-Path (Join-Path $cc 'config.json'))) { Write-Host "For the confluence agent, once: py `"$cscript`" setup --url https://<your confluence>, then set-token, then check (see the README)." }
