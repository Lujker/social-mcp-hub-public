$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# Install into the current user's profile; existing client configs are never overwritten.
$nodeVersion = '24.23.0'
$nodeDir = Join-Path $env:LOCALAPPDATA "Programs\social-node\node-v$nodeVersion-win-x64"
$hubDir = Join-Path $env:USERPROFILE '.config\social-mcp-hub'
$codexConfig = Join-Path $env:USERPROFILE '.codex\config.toml'
$dshConfig = Join-Path $env:USERPROFILE '.dsh\cordis.patch.yml'
if (-not (Test-Path (Join-Path $nodeDir 'node.exe'))) {
    $zip = Join-Path $env:TEMP "node-v$nodeVersion-win-x64.zip"
    try {
        Invoke-WebRequest -UseBasicParsing "https://nodejs.org/dist/v$nodeVersion/node-v$nodeVersion-win-x64.zip" -OutFile $zip
        New-Item -ItemType Directory -Force (Split-Path $nodeDir) | Out-Null
        Expand-Archive -Path $zip -DestinationPath (Split-Path $nodeDir) -Force
    } finally {
        Remove-Item $zip -ErrorAction SilentlyContinue
    }
}
$env:PATH = "$nodeDir;$env:PATH"
$packages = @{'@openai/codex' = '0.174.0'; '@deepseek-ai/dsh' = '0.2.2-rc.5'}
$install = foreach ($package in $packages.GetEnumerator()) {
    $meta = Join-Path $nodeDir ("node_modules/" + $package.Key + "/package.json")
    if (!(Test-Path $meta) -or ((Get-Content $meta -Raw | ConvertFrom-Json).version -ne $package.Value)) {
        "$($package.Key)@$($package.Value)"
    }
}
if ($install) {
    & (Join-Path $nodeDir 'npm.cmd') install --global --prefix $nodeDir @install
    if ($LASTEXITCODE -ne 0) { throw 'npm install failed.' }
}
$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if (($userPath -split ';') -notcontains $nodeDir) {
    [Environment]::SetEnvironmentVariable('Path', "$userPath;$nodeDir", 'User')
}
New-Item -ItemType Directory -Force $hubDir, (Split-Path $codexConfig), (Split-Path $dshConfig) | Out-Null
Copy-Item (Join-Path $PSScriptRoot 'social-mcp-hub-bridge.mjs') (Join-Path $hubDir 'social-mcp-hub-bridge.mjs')
$node = $nodeDir.Replace('\', '/') + '/node.exe'
$bridge = $hubDir.Replace('\', '/') + '/social-mcp-hub-bridge.mjs'
$token = $hubDir.Replace('\', '/') + '/hub-token'
$codex = @"
[mcp_servers.social-hub]
command = '$node'
args = ['$bridge']
[mcp_servers.social-hub.env]
SOCIAL_MCP_TOKEN_FILE = '$token'
"@
$dsh = @"
- insert:
    - id: mcp-social-hub
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: social-hub
        transport: stdio
        command: '$node'
        args:
          - '$bridge'
        env:
          SOCIAL_MCP_TOKEN_FILE: '$token'
"@
if (-not (Test-Path $codexConfig)) {
    [IO.File]::WriteAllText($codexConfig, $codex)
} else {
    $result = & (Join-Path $nodeDir 'codex.cmd') mcp get social-hub --json
    if ($LASTEXITCODE -ne 0) { throw "Cannot read social-hub from $codexConfig; existing config was preserved." }
    $server = ($result | ConvertFrom-Json).transport
    if ($server.type -ne 'stdio' -or $server.command -ne $node -or
        @($server.args).Count -ne 1 -or $server.args[0] -ne $bridge -or
        $server.env.SOCIAL_MCP_TOKEN_FILE -ne $token) {
        throw "social-hub differs in $codexConfig; existing config was preserved."
    }
}
if (-not (Test-Path $dshConfig)) {
    [IO.File]::WriteAllText($dshConfig, $dsh)
} else {
    $check = @'
const fs = require('fs');
const yaml = require(process.argv[1]);
const entries = yaml.load(fs.readFileSync(process.argv[2], 'utf8'));
const matches = (Array.isArray(entries) ? entries : []).flatMap(e => e.insert || []).filter(e => e.id === 'mcp-social-hub');
const entry = matches[0], config = entry?.config;
if (matches.length !== 1 || entry.name !== '@deepseek-ai/dsh-mcp-client' || config?.serverName !== 'social-hub' || config.transport !== 'stdio' || config.command !== process.argv[3] || !Array.isArray(config.args) || config.args.length !== 1 || config.args[0] !== process.argv[4] || config.env?.SOCIAL_MCP_TOKEN_FILE !== process.argv[5]) process.exit(1);
'@
    $yaml = Join-Path $nodeDir 'node_modules\@deepseek-ai\dsh\node_modules\js-yaml'
    & (Join-Path $nodeDir 'node.exe') -e $check $yaml $dshConfig $node $bridge $token
    if ($LASTEXITCODE -ne 0) { throw "social-hub differs or cannot be parsed in $dshConfig; existing config was preserved." }
}
Write-Host 'Run codex or dsh in a terminal. Model sign-in is separate.'
