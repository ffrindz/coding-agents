# Install the agents and the story-ctl controller for VS Code and the Copilot CLI (Windows).
# usage: powershell -ExecutionPolicy Bypass -File tools\install.ps1     (from the root of this repository)
$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '..')
$ag = Join-Path $env:USERPROFILE '.copilot\agents'
$sc = Join-Path $env:USERPROFILE '.story-ctl'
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
$hasPy = [bool](Get-Command py -ErrorAction SilentlyContinue)
if (-not $hasPy) { Write-Warning "The Python launcher 'py' was not found; the story agent runs 'py'. Install Python from python.org (it includes py)." }
if (-not (Get-Command copilot -ErrorAction SilentlyContinue)) { Write-Warning "The Copilot CLI (copilot) is not on PATH; the story agent runs the agents through it." }
if (-not (Get-Command code -ErrorAction SilentlyContinue)) { Write-Host "NOTE: 'code' is not on PATH, so stops will not open in an editor tab by themselves; use the link in the chat instead." }
if ($hasPy) {
    & py (Join-Path $sc 'story-ctl.py') --help | Out-Null
    Write-Host "OK. In VS Code, open a new chat, choose the story agent and paste a story."
} else {
    Write-Host "Files copied. Install Python, then open a new chat in VS Code, choose the story agent and paste a story."
}
