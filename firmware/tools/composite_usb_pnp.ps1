# Read-only inventory. Windows PowerShell 5.1, PnpDevice module.
param(
    [Parameter(Mandatory=$true)][ValidatePattern('^[0-9]+$')][string]$Serial,
    [switch]$Inventory
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$prefix = 'USB\VID_16C0&PID_04F2'
$parent = "$prefix\$Serial"
if ($Inventory) {
    # Includes disconnected devnodes. Failure to query must never mean an empty history.
    $ids = @(Get-PnpDevice | Where-Object { $_.InstanceId -like "$prefix\*" -or $_.InstanceId -like "$prefix&MI_*" } |
        ForEach-Object { $_.InstanceId })
    @{ known_ids = $ids } | ConvertTo-Json -Compress
    exit
}
$devices = @(Get-PnpDevice -PresentOnly | Where-Object {
    $_.InstanceId -eq $parent -or $_.InstanceId -like "$prefix&MI_*"
})
$rows = @(foreach ($d in $devices) {
    $props = @{}
    foreach ($p in (Get-PnpDeviceProperty -InstanceId $d.InstanceId)) {
        $props[$p.KeyName] = $p.Data
    }
    if ($d.InstanceId -ne $parent -and $props.DEVPKEY_Device_Parent -ne $parent) { continue }
    $registry = "HKLM:\SYSTEM\CurrentControlSet\Enum\$($d.InstanceId)\Device Parameters"
    $parameters = if (Test-Path -LiteralPath $registry) { Get-ItemProperty -LiteralPath $registry }
    $arrival = $props.DEVPKEY_Device_LastArrivalDate
    $install = $props.DEVPKEY_Device_FirstInstallDate
    $removal = $props.DEVPKEY_Device_LastRemovalDate
    @{
        instance_id = $d.InstanceId
        parent = $props.DEVPKEY_Device_Parent
        status = $d.Status
        service = $props.DEVPKEY_Device_Service
        inf = $props.DEVPKEY_Device_DriverInfPath
        matching_id = $props.DEVPKEY_Device_MatchingDeviceId
        hardware_ids = @($props.DEVPKEY_Device_HardwareIds)
        port = $parameters.PortName
        guids = @($parameters.DeviceInterfaceGUIDs)
        first_install_ms = if ($install) { ([DateTimeOffset]$install.ToUniversalTime()).ToUnixTimeMilliseconds() }
        last_removal_utc = if ($removal) { $removal.ToUniversalTime().ToString('o') }
        arrival_utc = if ($arrival) { $arrival.ToUniversalTime().ToString('o') }
    }
})
@{ devices = $rows } | ConvertTo-Json -Depth 5 -Compress
