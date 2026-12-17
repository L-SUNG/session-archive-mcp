param(
    [ValidateSet("serve","collect","password","start","stop","restart","status","autostart","remove-autostart")]
    [string]$Command = "serve",
    [int]$Port = 4876
)
$ErrorActionPreference = "Stop"
$pythonPath = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
$serverPath = Join-Path $PSScriptRoot "server.py"
$taskName = "SessionArchiveServer"
$dataHome = if ($env:SESSION_ARCHIVE_HOME) { $env:SESSION_ARCHIVE_HOME } else { Join-Path $env:LOCALAPPDATA "SessionArchive" }

function Install-Runtime {
    if (!(Test-Path -LiteralPath $pythonPath)) {
        python -m venv (Join-Path $PSScriptRoot ".venv")
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        & $pythonPath -m pip install -r (Join-Path $PSScriptRoot "requirements.txt")
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
}

# The venv python.exe is a launcher that spawns the base interpreter, so match every process
# whose command line runs this project's server.py with "serve".
function Get-ServerProcess {
    $pattern = [regex]::Escape($serverPath) + '"?\s+serve\b'
    Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
        Where-Object { $_.CommandLine -and $_.CommandLine -match $pattern }
}

function Test-Listening {
    [bool](Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
}

function Stop-Server {
    $found = @(Get-ServerProcess)
    foreach ($p in $found) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
    for ($i = 0; $i -lt 50 -and (Test-Listening); $i++) { Start-Sleep -Milliseconds 200 }
    if ($found.Count) { "Stopped $($found.Count) server process(es)." } else { "Server was not running." }
}

function Start-Server {
    if (Get-ServerProcess) { "Server is already running: http://127.0.0.1:$Port"; return }
    Install-Runtime
    New-Item -ItemType Directory -Force $dataHome | Out-Null
    $out = Join-Path $dataHome "server.log"
    $err = Join-Path $dataHome "server.err.log"
    # Create the server through WMI so it inherits no handles from the calling shell; a caller that
    # pipes this script's output (Git Bash, agent tools) would otherwise wait for the server to exit.
    $line = "cmd.exe /d /c `"`"$pythonPath`" `"$serverPath`" serve --port $Port > `"$out`" 2> `"$err`"`""
    $startup = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ ShowWindow = [uint16]0 }
    $created = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
        CommandLine = $line; CurrentDirectory = $PSScriptRoot; ProcessStartupInformation = $startup }
    if ($created.ReturnValue -ne 0) { throw "Could not create the server process (code $($created.ReturnValue))." }
    for ($i = 0; $i -lt 75; $i++) {
        if (Test-Listening) { "Server started: http://127.0.0.1:$Port (logs: $dataHome)"; return }
        if (!(Get-ServerProcess)) { break }
        Start-Sleep -Milliseconds 200
    }
    Get-Content -LiteralPath $err -Tail 20 -ErrorAction SilentlyContinue
    throw "Server did not start listening on port $Port. See $err"
}

switch ($Command) {
    "start"   { Start-Server }
    "stop"    { Stop-Server }
    "restart" { Stop-Server; Start-Server }
    "status"  {
        $procs = @(Get-ServerProcess)
        $task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
        "Server: " + $(if (Test-Listening) { "listening on http://127.0.0.1:$Port" } else { "not listening" }) +
            " (processes: $(($procs.ProcessId) -join ', '))"
        "Autostart: " + $(if ($task) { "registered ($($task.State))" } else { "not registered" })
    }
    "autostart" {
        $ps = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
        $action = New-ScheduledTaskAction -Execute $ps -WorkingDirectory $PSScriptRoot `
            -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$PSCommandPath`" start -Port $Port"
        $user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
        $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
            -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -StartWhenAvailable
        $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
        Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings `
            -Principal $principal -Description "Start the Session Archive web server at logon." -Force | Out-Null
        "Autostart registered: task '$taskName' runs at logon of $user."
    }
    "remove-autostart" {
        Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
        "Autostart removed."
    }
    default {
        Install-Runtime
        & $pythonPath $serverPath $Command --port $Port
        exit $LASTEXITCODE
    }
}
