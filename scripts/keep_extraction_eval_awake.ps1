param(
    [Parameter(Mandatory=$true)][int]$ControllerPid,
    [Parameter(Mandatory=$true)][long]$ControllerStartTicks,
    [Parameter(Mandatory=$true)][string]$StatusPath
)

$ErrorActionPreference = 'Stop'
Import-Module (Join-Path $PSHOME 'Modules\Microsoft.PowerShell.Utility\Microsoft.PowerShell.Utility.psd1')
$runRoot = [IO.Path]::GetFullPath((Join-Path (Split-Path -Parent $PSScriptRoot) 'runs'))
$status = [IO.Path]::GetFullPath($StatusPath)
if (-not $status.StartsWith($runRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
    throw 'The status file must be inside this workspace runs directory.'
}
[IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($status)) | Out-Null
Add-Type -TypeDefinition @'
using System.Runtime.InteropServices;
namespace ExtractionEval {
    [StructLayout(LayoutKind.Sequential)]
    public struct PowerStatus {
        public byte ACLineStatus, BatteryFlag, BatteryLifePercent, Reserved;
        public uint BatteryLifeTime, BatteryFullLifeTime;
    }
    public static class Power {
        [DllImport("kernel32.dll", SetLastError=true)]
        public static extern uint SetThreadExecutionState(uint flags);
        [DllImport("kernel32.dll", SetLastError=true)]
        public static extern bool GetSystemPowerStatus(out PowerStatus status);
    }
}
'@

function Write-Status([string]$State, [bool]$Holding) {
    $value = @{state=$State; holding_system_awake=$Holding; helper_pid=$PID;
        controller_pid=$ControllerPid; checked_utc=[DateTime]::UtcNow.ToString('o');
        scope='AC only; idle sleep only; does not block lid close, manual sleep or shutdown'}
    [IO.File]::WriteAllText($status, ($value | ConvertTo-Json -Compress))
}

try {
    while ($true) {
        try { $controller = [Diagnostics.Process]::GetProcessById($ControllerPid) }
        catch [ArgumentException] { break }
        try {
            if ($controller.StartTime.ToUniversalTime().Ticks -ne $ControllerStartTicks) { break }
        }
        finally { $controller.Dispose() }
        $power = New-Object ExtractionEval.PowerStatus
        $known = [ExtractionEval.Power]::GetSystemPowerStatus([ref]$power)
        $onAC = $known -and $power.ACLineStatus -eq 1
        $flags = [uint32]2147483648
        if ($onAC) { $flags = [uint32]2147483649 }
        if ([ExtractionEval.Power]::SetThreadExecutionState($flags) -eq 0) {
            throw 'Unable to set this helper thread execution state.'
        }
        Write-Status -State $(if ($onAC) {'holding_idle_sleep_on_ac'} else {'battery_or_unknown_not_held'}) -Holding $onAC
        Start-Sleep -Seconds 30
    }
}
finally {
    [ExtractionEval.Power]::SetThreadExecutionState([uint32]2147483648) | Out-Null
    Write-Status -State 'controller_ended_protection_released' -Holding $false
}
