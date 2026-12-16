# Run from a native Windows checkout with Windows PowerShell 5.1.
param([switch]$WithClients)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
Set-Location -LiteralPath $root

if (-not (Get-Command git.exe -ErrorAction SilentlyContinue) -or
    -not (Get-Command uv.exe -ErrorAction SilentlyContinue)) {
    throw 'git and uv must be available in PATH.'
}
& uv.exe python find 3.14.7 *> $null
if ($LASTEXITCODE -ne 0) {
    & uv.exe python install 3.14.7
    if ($LASTEXITCODE -ne 0) { throw 'Python installation failed.' }
}
& uv.exe sync --frozen --python 3.14.7
if ($LASTEXITCODE -ne 0) { throw 'uv sync --frozen failed.' }
& (Join-Path $PSScriptRoot 'install-windows-connectors.ps1') -TelegramOnly
$python = Join-Path $root '.venv\Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $python)) { throw "Missing $python" }

$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
$system = New-Object System.Security.Principal.SecurityIdentifier('S-1-5-18')
$admins = New-Object System.Security.Principal.SecurityIdentifier('S-1-5-32-544')

function Protect-Item([string]$Path) {
    $item = Get-Item -LiteralPath $Path -Force
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "Refusing to change ACL on a reparse point: $Path"
    }
    if ($item.PSIsContainer) {
        $acl = New-Object System.Security.AccessControl.DirectorySecurity
        $inherit = [System.Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit'
    } else {
        $acl = New-Object System.Security.AccessControl.FileSecurity
        $inherit = [System.Security.AccessControl.InheritanceFlags]::None
    }
    $acl.SetOwner($user)
    $acl.SetAccessRuleProtection($true, $false)
    foreach ($identity in @($user, $system, $admins)) {
        $rule = New-Object System.Security.AccessControl.FileSystemAccessRule(
            $identity, 'FullControl', $inherit, 'None', 'Allow')
        $acl.AddAccessRule($rule)
    }
    Set-Acl -LiteralPath $Path -AclObject $acl
    if ($item.PSIsContainer) {
        Get-ChildItem -LiteralPath $Path -Force | ForEach-Object { Protect-Item $_.FullName }
    }
}

$config = Join-Path $HOME '.config\social-mcp-hub'
$directories = @($config, (Join-Path $HOME '.local\state\social-mcp-hub'),
    (Join-Path $HOME '.local\state\social-mcp-hub-panel'))
foreach ($directory in $directories) {
    if (-not (Test-Path -LiteralPath $directory)) {
        New-Item -ItemType Directory -Path $directory -Force | Out-Null
    }
    Protect-Item $directory
}

function Write-NewFile([string]$Path, [string]$Value) {
    try {
        $stream = [IO.File]::Open($Path, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
    } catch [IO.IOException] {
        if (Test-Path -LiteralPath $Path -PathType Leaf) { return }
        throw
    }
    try {
        $bytes = (New-Object System.Text.UTF8Encoding($false)).GetBytes($Value + "`n")
        $stream.Write($bytes, 0, $bytes.Length)
    } finally { $stream.Dispose() }
}

$rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
try {
    foreach ($name in @('hub-token', 'hub-admin-password')) {
        $bytes = New-Object byte[] 32
        $rng.GetBytes($bytes)
        $secret = -join ($bytes | ForEach-Object { $_.ToString('x2') })
        Write-NewFile (Join-Path $config $name) $secret
    }
} finally { $rng.Dispose() }
Write-NewFile (Join-Path $config 'gateway.json') '{"port":18880,"servers":{}}'

$principal = New-ScheduledTaskPrincipal -UserId $user.Value -LogonType S4U -RunLevel Limited
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
foreach ($service in @(@('Social MCP Hub Gateway', 'gateway.py'), @('Social MCP Hub Panel', 'panel.py'))) {
    $action = New-ScheduledTaskAction -Execute $python -Argument ('"' + (Join-Path $root $service[1]) + '"') -WorkingDirectory $root
    Register-ScheduledTask -TaskName $service[0] -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
    Start-ScheduledTask -TaskName $service[0]
}
$url = 'http://127.0.0.1:18881'
$login = @{password = [IO.File]::ReadAllText((Join-Path $config 'hub-admin-password')).Trim()} | ConvertTo-Json
$deadline = (Get-Date).AddSeconds(30)
do {
    try {
        Invoke-RestMethod "$url/api/unlock" -Method Post -Headers @{Origin=$url} -ContentType 'application/json' -Body $login -SessionVariable panelSession -TimeoutSec 3 | Out-Null
        $status = Invoke-RestMethod "$url/api/connections" -WebSession $panelSession -TimeoutSec 3
        if ($status.online) { break }
    } catch { }
    Start-Sleep -Seconds 1
} while ((Get-Date) -lt $deadline)
if (!$status.online) { throw 'Panel or gateway did not become ready. Check the two Social MCP Hub scheduled tasks.' }
Write-Host "Panel and gateway are ready. Open $url. Panel password file:"
Write-Host (Join-Path $config 'hub-admin-password')

if ($WithClients) {
    & (Join-Path $PSScriptRoot 'connect-windows-clients.ps1')
    & (Join-Path $PSScriptRoot 'install-windows-tui.ps1')
}
