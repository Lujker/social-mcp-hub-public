# Install the pinned Telegram connector and VK browser helper on native Windows.
param([switch]$TelegramOnly)
$ErrorActionPreference = 'Stop'
foreach ($name in @('git.exe', 'uv.exe')) {
    if (-not (Get-Command $name -ErrorAction SilentlyContinue)) { throw "$name is required in PATH." }
}
$revision = 'cd8b7ceae31668988f2d672e44d60fbda903b1e6'
$source = Join-Path $HOME '.local\share\telegram-mcp'
$existing = Test-Path -LiteralPath $source
if (-not $existing) {
    git.exe clone https://github.com/chigwell/telegram-mcp.git $source
    if ($LASTEXITCODE -ne 0) { throw 'Telegram clone failed.' }
}
$current = git.exe -C $source rev-parse HEAD
if ($LASTEXITCODE -ne 0) { throw 'Telegram source is not a Git checkout.' }
if ($current -ne $revision) {
    if ($existing -and $TelegramOnly) { throw "Existing Telegram checkout is not at $revision. Check $source before retrying." }
    if (git.exe -C $source status --porcelain) { throw 'Telegram checkout has local changes; leave it untouched.' }
    git.exe -C $source checkout --detach $revision
    if ($LASTEXITCODE -ne 0) { throw 'Telegram revision checkout failed.' }
}
Push-Location $source
try {
    uv.exe python find 3.13 *> $null
    if ($LASTEXITCODE -ne 0) {
        uv.exe python install 3.13
        if ($LASTEXITCODE -ne 0) { throw 'Telegram Python installation failed.' }
    }
    uv.exe sync --frozen --python 3.13
    if ($LASTEXITCODE -ne 0) { throw 'Telegram dependency installation failed.' }
} finally { Pop-Location }

if ($TelegramOnly) {
    Write-Host 'Telegram connector is installed.'
    return
}
foreach ($name in @('npm.cmd', 'tar.exe')) {
    if (-not (Get-Command $name -ErrorAction SilentlyContinue)) { throw "$name is required in PATH." }
}
$temp = Join-Path $env:TEMP ('social-browser-install-' + [guid]::NewGuid().ToString())
New-Item -ItemType Directory -Path $temp | Out-Null
try {
    npm.cmd pack '@agent-browser/cli-win32-x64-msvc@0.43.0' --pack-destination $temp | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'agent-browser package download failed.' }
    tar.exe -xf (Join-Path $temp 'agent-browser-cli-win32-x64-msvc-0.43.0.tgz') -C $temp 'package/bin/agent-browser.exe'
    if ($LASTEXITCODE -ne 0) { throw 'agent-browser extraction failed.' }
    $tools = Join-Path $env:LOCALAPPDATA 'SocialMcpHub\tools'
    New-Item -ItemType Directory -Force -Path $tools | Out-Null
    Copy-Item -LiteralPath (Join-Path $temp 'package\bin\agent-browser.exe') -Destination $tools -Force
    & (Join-Path $tools 'agent-browser.exe') --version
    if ($LASTEXITCODE -ne 0) { throw 'agent-browser verification failed.' }
} finally { Remove-Item -LiteralPath $temp -Recurse -Force -ErrorAction SilentlyContinue }
Write-Host 'Telegram and VK browser helpers are installed.'
