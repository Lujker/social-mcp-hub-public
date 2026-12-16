$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$nodeDir = Join-Path $env:LOCALAPPDATA 'Programs\social-node\node-v24.23.0-win-x64'
$bin = Join-Path $env:LOCALAPPDATA 'Programs\SocialHubTools\tui-bin'
$apps = Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps'
$profile = Join-Path $env:USERPROFILE '.dsh\profiles\tui'
foreach ($file in @('node.exe', 'dsh.cmd', 'codex.cmd', 'corepack.cmd')) {
    if (-not (Test-Path (Join-Path $nodeDir $file))) { throw "Missing $file. Run connect-windows-clients.ps1 first." }
}
$env:PATH = "$nodeDir;$env:PATH"
$manifest = Join-Path $profile 'package.json'
if (Test-Path $manifest) {
    $package = Get-Content $manifest -Raw | ConvertFrom-Json
    if ($package.dependencies.'@deepseek-harness-tui/dsh-tui' -ne '0.20.2' -or
        '@deepseek-harness-tui/dsh-tui' -notin $package.dsh.profile.bundles -or
        -not (Test-Path (Join-Path $profile 'node_modules\@deepseek-harness-tui\dsh-tui\package.json'))) {
        throw "Existing TUI profile differs or is incomplete: $profile. It was preserved."
    }
} else {
    if (Test-Path $profile) { throw "Existing TUI profile has no manifest: $profile. It was preserved." }
    if (-not (Get-Command pnpm.cmd -ErrorAction SilentlyContinue)) {
        & (Join-Path $nodeDir 'corepack.cmd') enable pnpm
        if ($LASTEXITCODE -ne 0) { throw 'Could not enable pnpm.' }
    }
    & (Join-Path $nodeDir 'dsh.cmd') plugin --profile tui add '@deepseek-harness-tui/dsh-tui@0.20.2'
    if ($LASTEXITCODE -ne 0) { throw 'Could not install DSH TUI profile.' }
}
New-Item -ItemType Directory -Force $bin, $apps | Out-Null
function Write-OwnedFile([string]$path, [string]$content) {
    if (Test-Path -LiteralPath $path) {
        $existing = [IO.File]::ReadAllText($path).Trim([char]0xfeff).Replace("`r`n", "`n").Trim()
        if ($existing -ne $content.Replace("`r`n", "`n").Trim()) { throw "Existing file differs and was preserved: $path" }
    } else { [IO.File]::WriteAllText($path, $content, [Text.Encoding]::ASCII) }
}
$dsh = "@echo off`r`nif `"%~1`"==`"`" (call `"$nodeDir\dsh.cmd`" tui) else (call `"$nodeDir\dsh.cmd`" %*)`r`n"
$codex = "@echo off`r`n`"$nodeDir\node.exe`" `"%~dp0codex-wrapper.js`" %*`r`n"
$codexJs = @"
const { spawnSync } = require('node:child_process');
const args = process.argv.slice(2);
if (args[0] === 'tui') args.shift();
const result = spawnSync(process.execPath, ['$($nodeDir.Replace('\','/'))/node_modules/@openai/codex/bin/codex.js', ...args], { stdio: 'inherit' });
if (result.error) { console.error(result.error.message); process.exit(1); }
process.exit(result.status ?? 1);
"@
Write-OwnedFile (Join-Path $bin 'dsh.cmd') $dsh
Write-OwnedFile (Join-Path $bin 'codex.cmd') $codex
Write-OwnedFile (Join-Path $bin 'codex-wrapper.js') $codexJs
foreach ($name in @('dsh', 'codex')) {
    Write-OwnedFile (Join-Path $apps "$name.cmd") "@echo off`r`ncall `"$bin\$name.cmd`" %*`r`n"
}
$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if (($userPath -split ';') -notcontains $bin) { [Environment]::SetEnvironmentVariable('Path', "$bin;$userPath", 'User') }
Write-Host 'Run dsh or codex in PowerShell. Existing sessions need WindowsApps in PATH.'
