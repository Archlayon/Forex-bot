<#
.SYNOPSIS
  Read-only Windows environment and disposable-fixture evidence capture.
.DESCRIPTION
  Captures Windows/Python/SQLite/NTFS details and a metadata/ACL manifest for a
  disposable fixture directly under %TEMP%. It does not run tests, open SQLite,
  read database contents, contact a network, start MT5, or call a broker.
  It creates a new evidence directory directly under %TEMP% and writes JSON.
  This is not a race-proof path boundary: run only with a quiescent fixture and
  no local actor replacing paths. It proves neither containment nor readiness.
  Reparse points and multiply hard-linked files are not hashed; their ACL capture
  is skipped where following a link could expose an outside object. The bundle
  contains local account/SID and ACL/path details; keep it private and redact
  those values before sharing. -HashClosedFiles can update last-access metadata
  on some filesystems, so leave it off for strict metadata preservation.

  The fixture must contain a regular, non-reparse-point file named
  .offline-windows-sqlite-fixture whose exact trimmed contents are:
  DISPOSABLE-WINDOWS-SQLITE-FIXTURE

  Run only after the fixture's SQLite/test processes have stopped and handles
  are closed. File hashing is off by default; -HashClosedFiles opts into reading
  synthetic fixture files after that stop point.
.PARAMETER FixtureRoot
  Existing disposable test-fixture directory, required to be a direct child of
  %TEMP% and to contain the sentinel described above.
.PARAMETER OutputDirectory
  Optional new directory, required to be a direct child of %TEMP%. If omitted,
  a unique windows-sqlite-evidence-* directory is created there.
.PARAMETER PythonExe
  Python application to query for its version and in-memory SQLite build.
.PARAMETER RunId
  Optional test-run label (letters, digits, period, underscore, hyphen only).
.PARAMETER TestsStopped
  Required explicit attestation that no SQLite/test handles remain open for
  this fixture. The script cannot independently prove this condition.
.PARAMETER HashClosedFiles
  Hash regular, single-link fixture files after tests have stopped. Reparse points
  and files with multiple or unknown hard-link counts are skipped. Hashing is off
  by default; never use against production files.
.EXAMPLE
  .\capture_windows_sqlite_evidence.ps1 -FixtureRoot $fixture -TestsStopped
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateNotNullOrEmpty()]
    [string]$FixtureRoot,

    [Parameter(Mandatory = $false)]
    [ValidateNotNullOrEmpty()]
    [string]$OutputDirectory,

    [Parameter(Mandatory = $false)]
    [ValidateNotNullOrEmpty()]
    [string]$PythonExe = 'python',

    [Parameter(Mandatory = $false)]
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$')]
    [string]$RunId,

    [Parameter(Mandatory = $true)]
    [switch]$TestsStopped,

    [Parameter(Mandatory = $false)]
    [switch]$HashClosedFiles
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$script:CaptureErrors = [System.Collections.Generic.List[string]]::new()

function Get-NormalizedFullPath {
    param([Parameter(Mandatory = $true)][string]$Path)
    $full = [System.IO.Path]::GetFullPath($Path)
    $root = [System.IO.Path]::GetPathRoot($full)
    if ($full.Length -gt $root.Length) {
        $full = $full.TrimEnd([char[]]@(92, 47))
    }
    return $full
}

function Write-JsonFile {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][object]$Value
    )
    $json = $Value | ConvertTo-Json -Depth 12
    $encoding = [System.Text.UTF8Encoding]::new($false)
    $bytes = $encoding.GetBytes($json + [Environment]::NewLine)
    $stream = [System.IO.File]::Open($Path, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
    try {
        $stream.Write($bytes, 0, $bytes.Length)
        $stream.Flush()
    }
    finally {
        $stream.Dispose()
    }
}

$outputPath = $null
try {
    if (-not $TestsStopped.IsPresent) {
        throw 'Pass -TestsStopped only after all fixture SQLite/test processes and handles are closed.'
    }
    if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
        throw 'This capture must run natively on Windows; refusing a non-Windows host.'
    }
    if ([string]::IsNullOrWhiteSpace($env:TEMP) -or -not (Test-Path -LiteralPath $env:TEMP -PathType Container)) {
        throw 'A valid local %TEMP% directory is required.'
    }

    $tempRoot = Get-NormalizedFullPath -Path $env:TEMP
    $tempItem = Get-Item -LiteralPath $tempRoot -Force
    if (($tempItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw '%TEMP% is a reparse point; refusing to use it as the safety boundary.'
    }

    $fixturePath = Get-NormalizedFullPath -Path $FixtureRoot
    if (-not (Test-Path -LiteralPath $fixturePath -PathType Container)) {
        throw 'FixtureRoot must already exist as a directory.'
    }
    $fixtureParent = Get-NormalizedFullPath -Path ([System.IO.Directory]::GetParent($fixturePath).FullName)
    if (-not [string]::Equals($fixtureParent, $tempRoot, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'FixtureRoot must be a direct child of %TEMP%; no other path will be inspected.'
    }
    $fixtureItem = Get-Item -LiteralPath $fixturePath -Force
    if (($fixtureItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw 'FixtureRoot is a reparse point; refusing to follow it.'
    }

    $sentinelPath = Join-Path $fixturePath '.offline-windows-sqlite-fixture'
    if (-not (Test-Path -LiteralPath $sentinelPath -PathType Leaf)) {
        throw 'Disposable-fixture sentinel is missing; refusing to inspect this directory.'
    }
    $sentinelItem = Get-Item -LiteralPath $sentinelPath -Force
    if (($sentinelItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw 'Fixture sentinel is a reparse point; refusing to read it.'
    }
    if ($sentinelItem.Length -gt 128) {
        throw 'Fixture sentinel exceeds 128 bytes; refusing an unbounded read.'
    }
    $sentinelText = [System.IO.File]::ReadAllText($sentinelPath).Trim()
    if ($sentinelText -cne 'DISPOSABLE-WINDOWS-SQLITE-FIXTURE') {
        throw 'Fixture sentinel contents do not match; refusing to inspect this directory.'
    }

    if ([string]::IsNullOrWhiteSpace($OutputDirectory)) {
        $stamp = [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ')
        $OutputDirectory = Join-Path $tempRoot ("windows-sqlite-evidence-$stamp-$([Guid]::NewGuid().ToString('N'))")
    }
    $outputPath = Get-NormalizedFullPath -Path $OutputDirectory
    $outputParent = Get-NormalizedFullPath -Path ([System.IO.Directory]::GetParent($outputPath).FullName)
    if (-not [string]::Equals($outputParent, $tempRoot, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'OutputDirectory must be a direct child of %TEMP%; refusing writes elsewhere.'
    }
    if ([string]::Equals($outputPath, $fixturePath, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'OutputDirectory cannot be the fixture itself.'
    }
    if (Test-Path -LiteralPath $outputPath) {
        throw 'OutputDirectory already exists; refusing to overwrite evidence.'
    }

    $driveRoot = [System.IO.Path]::GetPathRoot($fixturePath)
    if ($driveRoot -notmatch '^[A-Za-z]:\\$') {
        throw 'FixtureRoot must be on a local drive-letter volume.'
    }
    $driveLetter = $driveRoot.Substring(0, 1)
    $logicalDisk = Get-CimInstance -ClassName Win32_LogicalDisk -Filter "DeviceID='$($driveLetter):'" -ErrorAction Stop
    if ($null -eq $logicalDisk -or [int]$logicalDisk.DriveType -ne 3 -or $logicalDisk.FileSystem -ne 'NTFS') {
        throw 'Fixture volume must be a fixed local NTFS volume.'
    }

    $os = Get-CimInstance -ClassName Win32_OperatingSystem -ErrorAction Stop
    $currentVersion = Get-ItemProperty -LiteralPath 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion' -ErrorAction Stop
    $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    $pythonInfo = $null
    $pythonCommand = Get-Command -Name $PythonExe -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    $windowsAppsRoot = $null
    if (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
        $windowsAppsRoot = Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps'
    }
    $pythonIsStoreAlias = $false
    if ($null -ne $pythonCommand -and $null -ne $windowsAppsRoot) {
        $storePrefix = (Get-NormalizedFullPath -Path $windowsAppsRoot) + [System.IO.Path]::DirectorySeparatorChar
        $pythonIsStoreAlias = $pythonCommand.Source.StartsWith($storePrefix, [StringComparison]::OrdinalIgnoreCase)
    }
    if ($null -eq $pythonCommand) {
        $script:CaptureErrors.Add("Python application not found: $PythonExe")
    }
    elseif ($pythonIsStoreAlias) {
        $script:CaptureErrors.Add('Python resolves to a WindowsApps execution alias; skipped to avoid launching a Store stub.')
    }
    else {
        $pythonProbe = @'
import json, platform, sqlite3, sys
connection = sqlite3.connect(':memory:')
source_id = connection.execute('select sqlite_source_id()').fetchone()[0]
compile_options = [row[0] for row in connection.execute('pragma compile_options')]
connection.close()
print(json.dumps({
    'executable': sys.executable,
    'version': sys.version,
    'version_info': list(sys.version_info[:3]),
    'platform': sys.platform,
    'architecture': platform.architecture()[0],
    'sqlite_version': sqlite3.sqlite_version,
    'sqlite_source_id': source_id,
    'sqlite_threadsafety': sqlite3.threadsafety,
    'sqlite_compile_options': compile_options
}))
'@
        try {
            $pythonOutput = & $pythonCommand.Source -I -S -c $pythonProbe 2>&1
            if ($LASTEXITCODE -ne 0) {
                $script:CaptureErrors.Add("Python probe exited $LASTEXITCODE: $($pythonOutput -join ' ')")
            }
            else {
                $pythonInfo = ($pythonOutput -join "`n") | ConvertFrom-Json -ErrorAction Stop
            }
        }
        catch {
            $script:CaptureErrors.Add("Python probe failed: $($_.Exception.Message)")
        }
    }

    $nativeTypeName = 'ToqiWindowsEvidence.FileIdentityV2'
    if (-not ($nativeTypeName -as [type])) {
        $nativeCode = @'
using System;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
namespace ToqiWindowsEvidence {
    public static class FileIdentityV2 {
        [StructLayout(LayoutKind.Sequential)]
        private struct FILE_ID_INFO {
            public ulong VolumeSerialNumber;
            public ulong FileIdLow;
            public ulong FileIdHigh;
        }
        [StructLayout(LayoutKind.Sequential)]
        private struct FILE_STANDARD_INFO {
            public long AllocationSize;
            public long EndOfFile;
            public uint NumberOfLinks;
            public byte DeletePending;
            public byte Directory;
        }
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern SafeFileHandle CreateFileW(
            string fileName, uint desiredAccess, uint shareMode,
            IntPtr securityAttributes, uint creationDisposition,
            uint flagsAndAttributes, IntPtr templateFile);
        [DllImport("kernel32.dll", EntryPoint = "GetFileInformationByHandleEx", SetLastError = true)]
        private static extern bool GetFileInformationByHandleExId(
            SafeFileHandle file, int infoClass, out FILE_ID_INFO info, uint size);
        [DllImport("kernel32.dll", EntryPoint = "GetFileInformationByHandleEx", SetLastError = true)]
        private static extern bool GetFileInformationByHandleExStandard(
            SafeFileHandle file, int infoClass, out FILE_STANDARD_INFO info, uint size);
        public static string QueryLinkCount(string path) {
            const uint FILE_READ_ATTRIBUTES = 0x80;
            const uint SHARE_ALL = 0x7;
            const uint OPEN_EXISTING = 3;
            const uint BACKUP_SEMANTICS = 0x02000000;
            const uint OPEN_REPARSE_POINT = 0x00200000;
            using (SafeFileHandle handle = CreateFileW(path, FILE_READ_ATTRIBUTES,
                    SHARE_ALL, IntPtr.Zero, OPEN_EXISTING,
                    BACKUP_SEMANTICS | OPEN_REPARSE_POINT, IntPtr.Zero)) {
                if (handle.IsInvalid) return "ERROR:" + Marshal.GetLastWin32Error();
                FILE_STANDARD_INFO info;
                const int FileStandardInfo = 1;
                uint size = (uint)Marshal.SizeOf(typeof(FILE_STANDARD_INFO));
                if (!GetFileInformationByHandleExStandard(handle, FileStandardInfo, out info, size))
                    return "ERROR:" + Marshal.GetLastWin32Error();
                return info.NumberOfLinks.ToString(System.Globalization.CultureInfo.InvariantCulture);
            }
        }
        public static string Query(string path) {
            const uint FILE_READ_ATTRIBUTES = 0x80;
            const uint SHARE_ALL = 0x7;
            const uint OPEN_EXISTING = 3;
            const uint BACKUP_SEMANTICS = 0x02000000;
            const uint OPEN_REPARSE_POINT = 0x00200000;
            using (SafeFileHandle handle = CreateFileW(path, FILE_READ_ATTRIBUTES,
                    SHARE_ALL, IntPtr.Zero, OPEN_EXISTING,
                    BACKUP_SEMANTICS | OPEN_REPARSE_POINT, IntPtr.Zero)) {
                if (handle.IsInvalid) return "ERROR:" + Marshal.GetLastWin32Error();
                FILE_ID_INFO info;
                const int FileIdInfo = 18;
                uint size = (uint)Marshal.SizeOf(typeof(FILE_ID_INFO));
                if (!GetFileInformationByHandleExId(handle, FileIdInfo, out info, size))
                    return "ERROR:" + Marshal.GetLastWin32Error();
                return info.VolumeSerialNumber.ToString("X16") + ":" +
                    info.FileIdHigh.ToString("X16") + info.FileIdLow.ToString("X16");
            }
        }
    }
}
'@
        Add-Type -TypeDefinition $nativeCode -Language CSharp -ErrorAction Stop
    }

    New-Item -ItemType Directory -Path $outputPath -ErrorAction Stop | Out-Null

    $entries = [System.Collections.Generic.List[object]]::new()
    $pendingDirectories = [System.Collections.Generic.Stack[string]]::new()
    $pendingDirectories.Push($fixturePath)
    $maxEntries = 1000
    while ($pendingDirectories.Count -gt 0) {
        $currentDirectory = $pendingDirectories.Pop()
        foreach ($entry in (Get-ChildItem -LiteralPath $currentDirectory -Force -ErrorAction Stop)) {
            if ($entries.Count -ge $maxEntries) {
                throw "Fixture has more than $maxEntries entries; refusing an unbounded inventory."
            }
            $isReparse = (($entry.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)
            $fileId = [ToqiWindowsEvidence.FileIdentityV2]::Query($entry.FullName)
            $linkCount = $null
            $linkCountResult = [ToqiWindowsEvidence.FileIdentityV2]::QueryLinkCount($entry.FullName)
            if ($linkCountResult -match '^\d+$') {
                $linkCount = [UInt32]::Parse($linkCountResult, [System.Globalization.CultureInfo]::InvariantCulture)
            }
            else {
                $script:CaptureErrors.Add("Link-count capture failed for $($entry.FullName): $linkCountResult")
            }
            $aclRecord = $null
            if ($isReparse) {
                $aclRecord = [ordered]@{ status = 'SKIPPED_REPARSE_POINT' }
            }
            elseif (-not $entry.PSIsContainer -and ($null -eq $linkCount -or $linkCount -ne 1)) {
                $aclSkipStatus = 'SKIPPED_MULTIPLE_HARD_LINKS'
                if ($null -eq $linkCount) { $aclSkipStatus = 'SKIPPED_LINK_COUNT_UNAVAILABLE' }
                elseif ($linkCount -ne 1) { $aclSkipStatus = 'SKIPPED_UNEXPECTED_LINK_COUNT' }
                $aclRecord = [ordered]@{ status = $aclSkipStatus }
            }
            else {
                try {
                    $acl = Get-Acl -LiteralPath $entry.FullName -ErrorAction Stop
                    $aclRecord = [ordered]@{
                        status = 'CAPTURED'
                        owner = $acl.Owner
                        sddl = $acl.Sddl
                    }
                }
                catch {
                    $script:CaptureErrors.Add("ACL capture failed for $($entry.FullName): $($_.Exception.Message)")
                }
            }
            $sha256 = $null
            $hashStatus = 'NOT_REQUESTED'
            if ($HashClosedFiles.IsPresent -and -not $entry.PSIsContainer -and $isReparse) {
                $hashStatus = 'SKIPPED_REPARSE_POINT'
            }
            elseif ($HashClosedFiles.IsPresent -and -not $entry.PSIsContainer) {
                if ($null -eq $linkCount) {
                    $hashStatus = 'SKIPPED_LINK_COUNT_UNAVAILABLE'
                }
                elseif ($linkCount -gt 1) {
                    $hashStatus = 'SKIPPED_MULTIPLE_HARD_LINKS'
                }
                elseif ($linkCount -ne 1) {
                    $hashStatus = 'SKIPPED_UNEXPECTED_LINK_COUNT'
                }
                else {
                    try {
                        $sha256 = (Get-FileHash -LiteralPath $entry.FullName -Algorithm SHA256 -ErrorAction Stop).Hash
                        $hashStatus = 'CAPTURED'
                    }
                    catch {
                        $hashStatus = 'FAILED'
                        $script:CaptureErrors.Add("SHA-256 failed for $($entry.FullName): $($_.Exception.Message)")
                    }
                }
            }
            if ($fileId.StartsWith('ERROR:', [StringComparison]::Ordinal)) {
                $script:CaptureErrors.Add("File ID capture failed for $($entry.FullName): Win32 $($fileId.Substring(6))")
            }
            $length = $null
            if (-not $entry.PSIsContainer) { $length = [Int64]$entry.Length }
            $itemType = 'file'
            if ($entry.PSIsContainer) { $itemType = 'directory' }
            $entries.Add([ordered]@{
                relative_path = $entry.FullName.Substring($fixturePath.Length).TrimStart([char[]]@(92, 47))
                item_type = $itemType
                length_bytes = $length
                last_write_utc = $entry.LastWriteTimeUtc.ToString('o')
                attributes = $entry.Attributes.ToString()
                is_reparse_point = $isReparse
                volume_file_id = $fileId
                hard_link_count = $linkCount
                acl = $aclRecord
                sha256 = $sha256
                hash_status = $hashStatus
            })
            if ($entry.PSIsContainer -and -not $isReparse) {
                $pendingDirectories.Push($entry.FullName)
            }
        }
    }

    $lastBootUtc = ([DateTime]$os.LastBootUpTime).ToUniversalTime().ToString('o')
    $runnerSid = $null
    if ($null -ne $identity.User) { $runnerSid = $identity.User.Value }
    $captureStatus = 'COMPLETE'
    if ($script:CaptureErrors.Count -gt 0) { $captureStatus = 'INCOMPLETE' }
    $capturedAt = [DateTimeOffset]::Now
    $capturedUtc = $capturedAt.ToUniversalTime().ToString('o')
    $localTimeZone = [TimeZoneInfo]::Local

    $environment = [ordered]@{
        capture_utc = $capturedUtc
        capture_local = $capturedAt.ToString('o')
        time_zone_id = $localTimeZone.Id
        utc_offset = $capturedAt.Offset.ToString()
        run_id = $RunId
        capture_script = 'capture_windows_sqlite_evidence.ps1'
        capture_only = $true
        tests_executed = $false
        sqlite_database_opened = $false
        network_used = $false
        mt5_or_broker_used = $false
        test_processes_stopped_operator_attestation = $true
        file_hashing_enabled = $HashClosedFiles.IsPresent
        powershell = [ordered]@{
            version = $PSVersionTable.PSVersion.ToString()
            edition = $PSVersionTable.PSEdition
            platform = [Environment]::OSVersion.Platform.ToString()
        }
        windows = [ordered]@{
            product_name = $currentVersion.ProductName
            display_version = $currentVersion.DisplayVersion
            edition_id = $currentVersion.EditionID
            current_build = $currentVersion.CurrentBuild
            ubr = $currentVersion.UBR
            version = $os.Version
            build_number = $os.BuildNumber
            os_architecture = $os.OSArchitecture
            last_boot_utc = $lastBootUtc
        }
        python = $pythonInfo
        runner_identity = [ordered]@{
            name = $identity.Name
            sid = $runnerSid
        }
        fixture_volume = [ordered]@{
            drive = $driveRoot
            volume_serial = $logicalDisk.VolumeSerialNumber
            drive_type = $logicalDisk.DriveType
            file_system = $logicalDisk.FileSystem
            volume_name = $logicalDisk.VolumeName
            size_bytes = $logicalDisk.Size
            free_bytes = $logicalDisk.FreeSpace
        }
        fixture_root = $fixturePath
        output_directory = $outputPath
        gate_value_recorded_by_operator = 'NOT CAPTURED: do not import runtime or open state to inspect it'
    }

    $manifest = [ordered]@{
        capture_utc = $capturedUtc
        fixture_root = $fixturePath
        run_id = $RunId
        sentinel_verified = $true
        entries = @($entries.ToArray())
    }
    $result = [ordered]@{
        status = $captureStatus
        run_id = $RunId
        error_count = $script:CaptureErrors.Count
        errors = @($script:CaptureErrors.ToArray())
        environment_file = 'environment.json'
        manifest_file = 'fixture-manifest.json'
        note = 'Capture only; no tests were run. INCOMPLETE is not a pass.'
    }

    Write-JsonFile -Path (Join-Path $outputPath 'environment.json') -Value $environment
    Write-JsonFile -Path (Join-Path $outputPath 'fixture-manifest.json') -Value $manifest
    Write-JsonFile -Path (Join-Path $outputPath 'capture-summary.json') -Value $result
    Write-Output "Evidence capture: $($result.status)"
    Write-Output "Evidence directory: $outputPath"
    if ($script:CaptureErrors.Count -gt 0) {
        [Console]::Error.WriteLine('Capture incomplete. Review capture-summary.json; do not treat this as a pass.')
        exit 2
    }
}
catch {
    $failureMessage = $_.Exception.Message
    if ($null -ne $outputPath -and (Test-Path -LiteralPath $outputPath -PathType Container)) {
        try {
            $failureSummary = [ordered]@{
                status = 'ABORTED'
                error = $failureMessage
                capture_utc = [DateTime]::UtcNow.ToString('o')
            }
            Write-JsonFile -Path (Join-Path $outputPath 'capture-summary.json') -Value $failureSummary
        }
        catch { }
    }
    [Console]::Error.WriteLine("Capture aborted safely: $failureMessage")
    exit 1
}
