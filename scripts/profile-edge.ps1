# Open only the hub's persistent Edge profile on the current Windows user's desktop.
[CmdletBinding()]param(
    [ValidateSet('Background','Window','Use','StopHidden','Close')][string]$Mode,
    [ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$')][string]$Profile,
    [uri]$StartUrl
)
if (!$Profile -or !$StartUrl -or $StartUrl.Scheme -ne 'https') { throw 'Invalid browser profile.' }
$ErrorActionPreference = 'Stop'
$root = Join-Path $env:LOCALAPPDATA 'SocialMcpHub'
$dir = Join-Path $root $Profile
$bin = Join-Path $root 'tools\agent-browser.exe'
if (!(Test-Path -LiteralPath $bin -PathType Leaf)) { throw 'Install agent-browser for this profile first.' }
if (!(Test-Path -LiteralPath $dir -PathType Container)) {
    if ($Mode -in 'StopHidden','Close') { return }
    if ($Mode -ne 'Window') { throw 'Missing linked browser profile.' }
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
}
function Find-ProfileProcess {
    $escaped = [regex]::Escape($dir)
    Get-CimInstance Win32_Process -Filter "Name='msedge.exe'" | Where-Object {
        $_.SessionId -gt 0 -and $_.CommandLine -match ('(?:^|\s)--user-data-dir=(?:"'+$escaped+'"|'+$escaped+')(?=\s|$)') -and
        $_.CommandLine -notmatch '(?:^|\s)--type='
    }
}
function Get-Endpoint($browser) {
    if ($browser.Count -ne 1 -or $browser[0].CommandLine -notmatch '(?:^|\s)--remote-debugging-port=0(?:\s|$)') {
        throw 'Close the dedicated SocialMcpHub Edge window and retry.'
    }
    # Verify both the process and its loopback listener before handing the browser to the CLI.
    for ($i=0; $i -lt 12; $i++) {
        $lines = @(Get-Content -LiteralPath (Join-Path $dir 'DevToolsActivePort') -ErrorAction SilentlyContinue)
        if ($lines.Count -eq 2 -and $lines[0] -match '^\d{1,5}$' -and $lines[1] -match '^/devtools/browser/[a-fA-F0-9-]+$') {
            $listener = @(Get-NetTCPConnection -LocalPort ([int]$lines[0]) -State Listen -ErrorAction SilentlyContinue)
            if ($listener.Count -eq 1 -and $listener[0].LocalAddress -eq '127.0.0.1' -and $listener[0].OwningProcess -eq $browser[0].ProcessId) {
                return ('ws://127.0.0.1:' + $lines[0] + $lines[1])
            }
        }
        Start-Sleep -Milliseconds 250
    }
    throw 'Dedicated browser endpoint unavailable.'
}
$browser = @(Find-ProfileProcess)
$headlessFlag = '(?:^|\s)--headless(?:=new)?(?:\s|$)'
if ($browser.Count) {
    $endpoint = Get-Endpoint $browser
    $hidden = $browser[0].CommandLine -match $headlessFlag
    if ($Mode -eq 'Close' -or ($hidden -and $Mode -in 'Window','StopHidden') -or (!$hidden -and $Mode -eq 'Background')) {
        $socket = New-Object System.Net.WebSockets.ClientWebSocket
        $cancel = [System.Threading.CancellationTokenSource]::new(5000)
        try {
            $socket.ConnectAsync([uri]$endpoint,$cancel.Token).GetAwaiter().GetResult() | Out-Null
            $bytes = [Text.Encoding]::UTF8.GetBytes('{"id":1,"method":"Browser.close"}')
            $socket.SendAsync([ArraySegment[byte]]::new($bytes),'Text',$true,$cancel.Token).GetAwaiter().GetResult() | Out-Null
            Wait-Process -Id $browser[0].ProcessId -Timeout 10 -ErrorAction SilentlyContinue
        } finally { $socket.Dispose(); $cancel.Dispose() }
        $browser = @(Find-ProfileProcess)
        if ($browser.Count) { throw 'Dedicated profile is still busy.' }
    }
}
if ($Mode -in 'StopHidden','Close') {
    @{ window=($browser.Count -gt 0) } | ConvertTo-Json -Compress
    return
}
if ($browser.Count -eq 0) {
    $user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    if ($user -ne (Get-CimInstance Win32_ComputerSystem).UserName) { throw 'Windows desktop unavailable.' }
    $edge = Join-Path ${env:ProgramFiles(x86)} 'Microsoft\Edge\Application\msedge.exe'
    $flags = if ($Mode -eq 'Window') { '--new-window' } else { '--headless=new' }
    $action = New-ScheduledTaskAction -Execute $edge -Argument ('--user-data-dir="' + $dir + '" --remote-debugging-address=127.0.0.1 --remote-debugging-port=0 --no-first-run --disable-sync --no-default-browser-check ' + $flags + ' "' + $StartUrl.AbsoluteUri + '"')
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    $task = 'SocialMcpHub-Edge-Once-' + [guid]::NewGuid().ToString()
    Register-ScheduledTask -TaskName $task -Action $action -Principal $principal | Out-Null
    try {
        Start-ScheduledTask -TaskName $task
        for ($i=0; $i -lt 25 -and !$browser.Count; $i++) {
            Start-Sleep -Milliseconds 250
            $browser = @(Find-ProfileProcess)
        }
    } finally { Unregister-ScheduledTask -TaskName $task -Confirm:$false }
    $endpoint = Get-Endpoint $browser
}
@{ cli=$bin; endpoint=$endpoint; window=($browser[0].CommandLine -notmatch $headlessFlag) } | ConvertTo-Json -Compress
