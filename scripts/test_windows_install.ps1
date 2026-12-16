# Real installer regression checks using isolated files. No Pester dependency.
[CmdletBinding()]
param([switch]$PreflightOnly)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$Installer = Join-Path $PSScriptRoot 'install_windows.ps1'
$Temp = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { [IO.Path]::GetTempPath() }
$Root = Join-Path $Temp ('mh-installer-' + [Guid]::NewGuid().ToString('N'))
$OriginalOS = $env:OS
$OriginalLocalAppData = $env:LOCALAPPDATA
if ($PreflightOnly) {
    $env:OS = 'Windows_NT' # Only filesystem rejection paths, never COM or an executable.
    $env:LOCALAPPDATA = Join-Path $Root 'local'
}

function Assert-True([bool]$Value, [string]$Message) {
    if (-not $Value) { throw $Message }
}
function Expect-Rejection([scriptblock]$Operation, [string]$Pattern) {
    $Caught = $null
    try { & $Operation | Out-Null } catch { $Caught = $_.Exception.Message }
    Assert-True ($null -ne $Caught -and $Caught -match $Pattern) "Expected '$Pattern'; got '$Caught'"
}
try {
    $Package = Join-Path $Root 'package'
    $AssetDir = Join-Path $Package '_internal/memory_hub/web_dist'
    New-Item -ItemType Directory -Path $AssetDir -Force | Out-Null
    [IO.File]::WriteAllText((Join-Path $AssetDir 'index.html'), '<html>fixture</html>')
    $FixtureExe = Join-Path $Package 'MemoryHub.exe'
    if ($PreflightOnly) {
        [IO.File]::WriteAllText($FixtureExe, 'filesystem-only fixture')
    } else {
        Copy-Item -LiteralPath (Join-Path $env:SystemRoot 'System32/cmd.exe') -Destination $FixtureExe
    }
    $Data = Join-Path $Root 'memory-data'
    New-Item -ItemType Directory -Path $Data | Out-Null
    [IO.File]::WriteAllText((Join-Path $Data 'config.json'), 'existing data must survive')
    $OriginalData = [IO.File]::ReadAllText((Join-Path $Data 'config.json'))
    $Desktop = Join-Path $Root 'desktop'
    $Menu = Join-Path $Root 'menu'

    # A mistaken -InstallDir must never delete an unrelated nonempty directory.
    $Unmanaged = Join-Path $Root 'my-documents'
    New-Item -ItemType Directory -Path $Unmanaged | Out-Null
    $Sentinel = Join-Path $Unmanaged 'keep.txt'
    [IO.File]::WriteAllText($Sentinel, 'keep this document')
    Expect-Rejection { & $Installer -PackagePath $Package -InstallDir $Unmanaged -DataDir $Data -DesktopDir $Desktop -StartMenuDir $Menu -NoLaunch } 'not a Memory Hub installation'
    Assert-True ([IO.File]::ReadAllText($Sentinel) -eq 'keep this document') 'Unmanaged content was changed'
    Expect-Rejection { & $Installer -PackagePath $Package -InstallDir $Data -DataDir $Data -NoLaunch } 'separate directories'
    Expect-Rejection { & $Installer -PackagePath $Package -InstallDir $Package -DataDir $Data -NoLaunch } 'must be separate'
    Assert-True ([IO.File]::ReadAllText((Join-Path $Data 'config.json')) -eq $OriginalData) 'Existing data was changed'
    if ($PreflightOnly) {
        Write-Host 'Installer preflight checks passed: unmanaged target, data separation, package separation.'
        return
    }
    if ($env:OS -ne 'Windows_NT') { throw 'Shortcut tests require Windows.' }

    # Native CommandLineToArgvW independently checks trailing-backslash escaping.
    Add-Type @'
using System;
using System.Runtime.InteropServices;
public static class MemoryHubInstallerArgs {
    [DllImport("shell32.dll", SetLastError=true, CharSet=CharSet.Unicode)]
    static extern IntPtr CommandLineToArgvW(string command, out int count);
    [DllImport("kernel32.dll")] static extern IntPtr LocalFree(IntPtr memory);
    public static string[] Parse(string command) {
        int count; IntPtr ptr = CommandLineToArgvW(command, out count);
        if (ptr == IntPtr.Zero) throw new Exception("CommandLineToArgvW failed");
        try {
            var result = new string[count];
            for (int i=0; i<count; i++) result[i] = Marshal.PtrToStringUni(Marshal.ReadIntPtr(ptr, i * IntPtr.Size));
            return result;
        } finally { LocalFree(ptr); }
    }
}
'@
    $Install = Join-Path $Root 'App with spaces/客户端'
    $TrailingData = $Data + '\'
    & $Installer -PackagePath $Package -InstallDir $Install -DataDir $TrailingData -DesktopDir $Desktop -StartMenuDir $Menu -NoLaunch
    $Shell = New-Object -ComObject WScript.Shell
    foreach ($Folder in @($Desktop, $Menu)) {
        $Shortcut = $Shell.CreateShortcut((Join-Path $Folder 'Memory Hub.lnk'))
        Assert-True ($Shortcut.TargetPath -eq (Join-Path $Install 'MemoryHub.exe')) 'Wrong shortcut target'
        $Parsed = [MemoryHubInstallerArgs]::Parse('ignored.exe ' + $Shortcut.Arguments)
        Assert-True ($Parsed.Count -eq 3 -and $Parsed[1] -eq '--data-dir' -and $Parsed[2] -eq ([IO.Path]::GetFullPath($TrailingData))) 'Shortcut corrupted trailing-backslash data path'
    }
    # Replace only an installation carrying our marker; preserve memory data.
    [IO.File]::WriteAllText((Join-Path $Install 'old-release.txt'), 'old')
    & $Installer -PackagePath $Package -InstallDir $Install -DataDir $Data -DesktopDir $Desktop -StartMenuDir $Menu -NoLaunch
    Assert-True (-not (Test-Path (Join-Path $Install 'old-release.txt'))) 'Upgrade retained stale package files'
    Assert-True ([IO.File]::ReadAllText((Join-Path $Data 'config.json')) -eq $OriginalData) 'Upgrade changed memory data'
    Write-Host 'Installer checks passed: target ownership, directory separation, Unicode/space paths, native argument parsing, shortcuts, upgrade/data preservation.'
} finally {
    $env:OS = $OriginalOS
    $env:LOCALAPPDATA = $OriginalLocalAppData
    if (Test-Path -LiteralPath $Root) { Remove-Item -LiteralPath $Root -Recurse -Force }
}
