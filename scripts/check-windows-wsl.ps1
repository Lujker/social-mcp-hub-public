# Run in Windows PowerShell with the hub and accounts already running in WSL2.
[CmdletBinding()]
param([string]$Distro = 'Ubuntu-22.04')
$ErrorActionPreference = 'Stop'
$panel = 'http://127.0.0.1:18881'
$mcp = 'http://127.0.0.1:18880/mcp'
function Read-HubSecret([string]$Name) {
    $value = & wsl.exe -d $Distro --cd '~' --exec cat ".config/social-mcp-hub/$Name"
    if ($LASTEXITCODE -ne 0 -or -not $value) { throw "Cannot read WSL credential: $Name" }
    return $value.Trim()
}
function Invoke-HubRpc([string]$Method, [hashtable]$Params) {
    $request = @{jsonrpc='2.0'; id=1; method=$Method; params=$Params} | ConvertTo-Json -Depth 6 -Compress
    $reply = Invoke-RestMethod $mcp -Method Post -Headers $headers -Body $request -ContentType 'application/json' -TimeoutSec 60
    if ($null -ne $reply.error -or $null -eq $reply.result -or $reply.result.isError) { throw "MCP call failed: $Method $($Params.name)" }
    return $reply.result
}

$headers = @{Authorization=('Bearer ' + (Read-HubSecret 'hub-token'))}
$panelSession = New-Object Microsoft.PowerShell.Commands.WebRequestSession
try {
    $page = Invoke-WebRequest $panel -UseBasicParsing -TimeoutSec 10
    if ($page.StatusCode -ne 200) { throw 'Panel unavailable' }
    $password = Read-HubSecret 'hub-admin-password'
    $null = Invoke-RestMethod "$panel/api/unlock" -Method Post -Headers @{Origin=$panel} -ContentType 'application/json' -Body (@{password=$password} | ConvertTo-Json -Compress) -WebSession $panelSession -TimeoutSec 10
    $operations = Invoke-RestMethod "$panel/api/operations" -WebSession $panelSession -TimeoutSec 10
    if ($null -eq $operations.operations) { throw 'Missing operations journal' }
    Write-Output 'Panel and authenticated operations journal: OK'
    $null = Invoke-HubRpc 'initialize' @{protocolVersion='2025-03-26'; capabilities=@{}; clientInfo=@{name='windows-smoke';version='1'}}
    $catalog = Invoke-HubRpc 'tools/list' @{}
    foreach ($tool in 'telegram-get_me', 'max-max_get_me') {
        if ($tool -notin $catalog.tools.name) { throw "Tool unavailable: $tool" }
        $result = Invoke-HubRpc 'tools/call' @{name=$tool; arguments=@{}}
        if (-not $result.content) { throw "Empty reply: $tool" }
        Write-Output "$tool : OK"
    }
} finally {
    if ($panelSession.Cookies.GetCookies([uri]$panel)['panel_session']) {
        $null = Invoke-RestMethod "$panel/api/logout" -Method Post -Headers @{Origin=$panel} -WebSession $panelSession -TimeoutSec 10
    }
}
