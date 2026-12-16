[CmdletBinding()]
param(
    [string]$PackagePath = '',
    [string]$InstallDir = '',
    [string]$DataDir = '',
    [string]$DesktopDir = '',
    [string]$StartMenuDir = '',
    [switch]$NoLaunch
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if ($env:OS -ne 'Windows_NT') { throw 'Install this client on Windows 10/11.' }
if (-not $env:LOCALAPPDATA) { throw 'LOCALAPPDATA is unavailable.' }
if (-not $PackagePath) {
    $PackagePath = Join-Path $PSScriptRoot 'MemoryHub'
    if (-not (Test-Path -LiteralPath $PackagePath)) {
        $PackagePath = Join-Path (Split-Path -Parent $PSScriptRoot) 'dist/MemoryHub'
    }
}
$PackagePath = [IO.Path]::GetFullPath($PackagePath)
if (-not (Test-Path -LiteralPath (Join-Path $PackagePath 'MemoryHub.exe'))) {
    throw 'MemoryHub.exe not found. Build first or extract the full release ZIP.'
}
if (-not (Test-Path -LiteralPath (Join-Path $PackagePath '_internal/memory_hub/web_dist/index.html'))) {
    throw 'Package is incomplete: keep MemoryHub.exe and the entire _internal directory together.'
}
if (-not $InstallDir) { $InstallDir = Join-Path $env:LOCALAPPDATA 'Programs/MemoryHub' }
$InstallDir = [IO.Path]::GetFullPath($InstallDir)
if (-not $DataDir) { $DataDir = $env:MEMORY_HUB_DATA_DIR }
if (-not $DataDir -and (Test-Path -LiteralPath 'D:/codex/memory-hub-data/config.json')) {
    $DataDir = 'D:/codex/memory-hub-data'
}
if (-not $DataDir) { $DataDir = Join-Path $env:LOCALAPPDATA 'MemoryHub/data' }
$DataDir = [IO.Path]::GetFullPath($DataDir)
if ($DataDir.Contains('"')) { throw 'Invalid data directory.' }
$Separator = [IO.Path]::DirectorySeparatorChar
$PackagePrefix = $PackagePath.TrimEnd($Separator) + $Separator
$InstallPrefix = $InstallDir.TrimEnd($Separator) + $Separator
$DataPrefix = $DataDir.TrimEnd($Separator) + $Separator
if ($InstallPrefix.StartsWith($PackagePrefix, [StringComparison]::OrdinalIgnoreCase) -or
    $PackagePrefix.StartsWith($InstallPrefix, [StringComparison]::OrdinalIgnoreCase)) {
    throw 'Package and installation directories must be separate.'
}
if ($InstallPrefix.StartsWith($DataPrefix, [StringComparison]::OrdinalIgnoreCase) -or
    $DataPrefix.StartsWith($InstallPrefix, [StringComparison]::OrdinalIgnoreCase)) {
    throw 'Keep application installation and memory data in separate directories.'
}
if (Test-Path -LiteralPath $InstallDir) {
    if (-not (Test-Path -LiteralPath $InstallDir -PathType Container)) {
        throw 'Installation target must be a directory.'
    }
    if ((Get-Item -LiteralPath $InstallDir -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw 'Installation target must not be a junction or symbolic link.'
    }
    if (@(Get-ChildItem -LiteralPath $InstallDir -Force).Count -gt 0) {
        $MarkerPath = Join-Path $InstallDir '.memory-hub-install.json'
        $Managed = $false
        try {
            $Marker = Get-Content -LiteralPath $MarkerPath -Raw -Encoding UTF8 | ConvertFrom-Json
            $Managed = $Marker.app -eq 'MemoryHub' -and $Marker.format -eq 1
        } catch { $Managed = $false }
        if (-not $Managed) {
            throw 'Existing target is not a Memory Hub installation. Choose an empty directory; existing files were preserved.'
        }
    }
}
if (-not $DesktopDir) { $DesktopDir = [Environment]::GetFolderPath('DesktopDirectory') }
if (-not $StartMenuDir) { $StartMenuDir = [Environment]::GetFolderPath('Programs') }
if (-not $DesktopDir -or -not $StartMenuDir) { throw 'Could not resolve desktop/start menu folders.' }
$DesktopDir = [IO.Path]::GetFullPath($DesktopDir)
$StartMenuDir = [IO.Path]::GetFullPath($StartMenuDir)

# Copy to a sibling stage, then swap. Running clients keep their files locked: fail
# without killing processes or touching their databases. Never register logon tasks.
$Stage = $InstallDir + '.stage-' + [Guid]::NewGuid().ToString('N')
$Previous = $InstallDir + '.previous-' + [Guid]::NewGuid().ToString('N')
$HadPrevious = $false
try {
    New-Item -ItemType Directory -Path $Stage -Force | Out-Null
    Get-ChildItem -LiteralPath $PackagePath -Force | Copy-Item -Destination $Stage -Recurse -Force
    [IO.File]::WriteAllText((Join-Path $Stage '.memory-hub-install.json'), '{"app":"MemoryHub","format":1}')
    if (Test-Path -LiteralPath $InstallDir) {
        Move-Item -LiteralPath $InstallDir -Destination $Previous
        $HadPrevious = $true
    }
    try {
        Move-Item -LiteralPath $Stage -Destination $InstallDir
    } catch {
        if ($HadPrevious) { Move-Item -LiteralPath $Previous -Destination $InstallDir }
        throw
    }
    if ($HadPrevious) { Remove-Item -LiteralPath $Previous -Recurse -Force }
} finally {
    if (Test-Path -LiteralPath $Stage) { Remove-Item -LiteralPath $Stage -Recurse -Force }
}

$Exe = Join-Path $InstallDir 'MemoryHub.exe'
# Native Windows command-line parsers treat backslashes before the closing quote
# as escapes. Double only a trailing run so C:\Memory Data\ stays one argument.
$QuotedData = $DataDir -replace '(\\+)$', '$1$1'
$Arguments = '--data-dir "{0}"' -f $QuotedData
# Use the Unicode shell link API even when the Windows ANSI code page
# cannot represent the installation directory.
if (-not ('MemoryHubShellLink' -as [type])) {
    Add-Type @'
using System;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;

public static class MemoryHubShellLink {
    [ComImport, Guid("00021401-0000-0000-C000-000000000046")]
    private class ShellLink {}
    [ComImport, Guid("000214F9-0000-0000-C000-000000000046"),
     InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IShellLinkW {
        void GetPath(IntPtr path, int capacity, IntPtr data, uint flags);
        void GetIDList(out IntPtr list);
        void SetIDList(IntPtr list);
        void GetDescription(IntPtr text, int capacity);
        void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string text);
        void GetWorkingDirectory(IntPtr path, int capacity);
        void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string path);
        void GetArguments(IntPtr text, int capacity);
        void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string text);
        void GetHotkey(out ushort key);
        void SetHotkey(ushort key);
        void GetShowCmd(out int cmd);
        void SetShowCmd(int cmd);
        void GetIconLocation(IntPtr path, int capacity, out int index);
        void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string path, int index);
        void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string path, uint reserved);
        void Resolve(IntPtr window, uint flags);
        void SetPath([MarshalAs(UnmanagedType.LPWStr)] string path);
    }
    public static void Save(string file, string target, string args, string directory) {
        var link = (IShellLinkW)new ShellLink();
        try {
            link.SetPath(target);
            var icon = System.IO.Path.Combine(directory, "_internal", "icons", "memory-hub.ico");
            if (System.IO.File.Exists(icon)) link.SetIconLocation(icon, 0);
            link.SetArguments(args);
            link.SetWorkingDirectory(directory);
            link.SetDescription("Memory Hub - local cross-tool memory");
            ((IPersistFile)link).Save(file, true);
        } finally { Marshal.FinalReleaseComObject(link); }
    }
}
'@
}
foreach ($Folder in @($DesktopDir, $StartMenuDir)) {
    New-Item -ItemType Directory -Path $Folder -Force | Out-Null
    [MemoryHubShellLink]::Save((Join-Path $Folder 'Memory Hub.lnk'), $Exe, $Arguments, $InstallDir)
}
Write-Host "Installed: $Exe"
Write-Host "Data directory: $DataDir"
Write-Host 'Desktop and Start menu shortcuts created. Starts only when opened; no logon startup is registered.'
if (-not $NoLaunch) { Start-Process -FilePath $Exe -ArgumentList $Arguments }
