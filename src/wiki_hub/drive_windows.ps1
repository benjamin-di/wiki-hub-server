# Wiki Hub network drive for Windows. Run in PowerShell (no administrator rights needed):
#   irm __WIKI_SERVER__/drive/windows | iex
# It signs in through your browser, saves this computer's own drive login in
# Credential Manager without displaying it, and maps the drive in Explorer.
# No program is installed. A non-secret device record is saved locally.
# Windows PowerShell 5.1 and PowerShell 7 are supported.

$WikiDriveServer = '__WIKI_SERVER__'

function Assert-WikiDriveWindows {
    if ($PSVersionTable.PSEdition -eq 'Core' -and -not $IsWindows) {
        throw 'This command connects a Windows computer. Other systems can use wiki drive connect.'
    }
    if ($PSVersionTable.PSEdition -ne 'Core') {
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor
            [Net.SecurityProtocolType]::Tls12
    }
}

function Get-WikiDriveErrorBody($ErrorRecord) {
    $text = $null
    if ($ErrorRecord -and $ErrorRecord.ErrorDetails -and $ErrorRecord.ErrorDetails.Message) {
        $text = $ErrorRecord.ErrorDetails.Message
    } elseif ($ErrorRecord -and $ErrorRecord.Exception -and $ErrorRecord.Exception.Response) {
        $stream = $null
        $reader = $null
        try {
            $stream = $ErrorRecord.Exception.Response.GetResponseStream()
            if ($stream) {
                if ($stream.CanSeek) { $stream.Position = 0 }
                $reader = New-Object System.IO.StreamReader($stream)
                $text = $reader.ReadToEnd()
            }
        } catch {
            return $null
        } finally {
            if ($reader) { $reader.Dispose() }
            if ($stream) { $stream.Dispose() }
        }
    }
    if (-not $text) { return $null }
    try { return $text | ConvertFrom-Json } catch { return $null }
}

function Invoke-WikiDriveApi([string]$Method, [string]$Path, [string]$Token, $Body) {
    $request = @{ Method = $Method; Uri = $WikiDriveServer + $Path; UseBasicParsing = $true
                  Headers = @{ Authorization = "Bearer $Token" } }
    if ($null -ne $Body) {
        $request.Body = [Text.Encoding]::UTF8.GetBytes(($Body | ConvertTo-Json -Compress))
        $request.ContentType = 'application/json'
    }
    try {
        return Invoke-RestMethod @request
    } catch {
        $detail = Get-WikiDriveErrorBody $_
        if ($detail -and $detail.error) { throw [string]$detail.error }
        throw "Wiki Hub could not be reached ($($_.Exception.Message))."
    }
}

function Open-WikiDriveBrowser([string]$Address) {
    try { Start-Process $Address } catch { }
}

function Get-WikiDriveToken {
    $config = Invoke-RestMethod -Uri "$WikiDriveServer/api/config" -UseBasicParsing
    $endpoints = Invoke-RestMethod -Uri ($config.issuer.TrimEnd('/') + '/.well-known/openid-configuration') `
        -UseBasicParsing
    $device = Invoke-RestMethod -Method Post -Uri $endpoints.device_authorization_endpoint -UseBasicParsing `
        -Body @{ client_id = $config.client_id; scope = $config.scope; resource = $config.resource }
    $address = $device.verification_uri_complete
    if (-not $address) { $address = $device.verification_uri }
    Write-Host "Approve this computer in your browser. If it did not open, go to $($device.verification_uri)"
    Write-Host "and enter the code $($device.user_code)."
    Open-WikiDriveBrowser $address
    $interval = 5
    if ($device.interval) { $interval = [Math]::Max(1, [int]$device.interval) }
    $lifetime = 600
    if ($device.expires_in) { $lifetime = [Math]::Min(600, [int]$device.expires_in) }
    $deadline = (Get-Date).AddSeconds($lifetime)
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Seconds $interval
        try {
            $token = Invoke-RestMethod -Method Post -Uri $endpoints.token_endpoint -UseBasicParsing -Body @{
                grant_type = 'urn:ietf:params:oauth:grant-type:device_code'
                device_code = $device.device_code; client_id = $config.client_id; resource = $config.resource }
            if ($token.access_token) { return [string]$token.access_token }
        } catch {
            $detail = Get-WikiDriveErrorBody $_
            if (-not $detail) { throw "The sign-in service could not be reached ($($_.Exception.Message))." }
            if ($detail.error -eq 'authorization_pending') { continue }
            if ($detail.error -eq 'slow_down') { $interval += 5; continue }
            if ($detail.error -in @('access_denied', 'expired_token')) { throw 'Sign-in was declined or expired.' }
            throw 'The sign-in service could not complete sign-in.'
        }
    }
    throw 'Sign-in timed out.'
}

# Windows operations. Output from Windows tools is never displayed.

function Invoke-WikiDriveNet([string[]]$Arguments) {
    $ErrorActionPreference = 'Continue'
    $output = & net.exe @Arguments 2>&1 | Out-String
    return @{ Output = $output; ExitCode = $LASTEXITCODE }
}

function Get-WikiDriveMappings {
    $result = Invoke-WikiDriveNet @('use')
    if ($result.ExitCode -ne 0) {
        throw "Windows could not list network mappings (net use exit $($result.ExitCode))."
    }
    $found = @{}
    foreach ($line in ($result.Output -split "`r?`n")) {
        $letter = [regex]::Match($line, '(?<![\\\w])([A-Za-z]:)(?=\s)')
        $remote = [regex]::Match($line, '(\\\\\S+)')
        if ($letter.Success -and $remote.Success) { $found[$letter.Groups[1].Value.ToUpper()] = $remote.Groups[1].Value }
    }
    return $found
}

function Test-WikiDriveLetterInUse([string]$Letter) {
    return Test-Path -LiteralPath "$Letter\"
}

function Get-WikiDriveFreeLetter([string]$Preferred) {
    $used = Get-WikiDriveMappings
    foreach ($letter in @($Preferred) + @('WZYXVUTSRQPONMLKJIHGFED'.ToCharArray() | ForEach-Object { "${_}:" })) {
        if (-not $used.ContainsKey($letter) -and -not (Test-WikiDriveLetterInUse $letter)) { return $letter }
    }
    throw 'No free drive letter is available.'
}

function Mount-WikiDriveShare([string]$Letter, [string]$Unc) {
    $options = @('/persistent:yes')
    if ((Invoke-WikiDriveNet @('use', '/?')).Output -match 'REQUIREPRIVACY') {
        $options += @('/requireprivacy', '/requireintegrity')
    }
    $result = Invoke-WikiDriveNet (@('use', $Letter, $Unc) + $options)
    if ($result.ExitCode -ne 0) {
        throw "Windows could not map $Letter (net use exit $($result.ExitCode)). Check that this computer is on the home network or private route."
    }
}

function Dismount-WikiDriveShares([string[]]$Uncs) {
    $wanted = @($Uncs | Where-Object { $_ } | ForEach-Object { $_.ToLower() })
    $mappings = Get-WikiDriveMappings
    $failure = $null
    foreach ($letter in @($mappings.Keys)) {
        if ($wanted -contains $mappings[$letter].ToLower()) {
            try {
                $result = Invoke-WikiDriveNet @('use', $letter, '/delete', '/y')
                if ($result.ExitCode -ne 0) {
                    throw "Windows could not remove $letter (net use exit $($result.ExitCode))."
                }
            } catch { if (-not $failure) { $failure = $_ } }
        }
    }
    if ($failure) { throw $failure }
}

function Set-WikiDriveLabel([string]$Unc, [string]$Text) {
    $key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\MountPoints2\' + $Unc.Replace('\', '#')
    if (-not (Test-Path -LiteralPath $key)) { New-Item -Path $key -Force | Out-Null }
    Set-ItemProperty -LiteralPath $key -Name '_LabelFromReg' -Value $Text
}

function Initialize-WikiDriveCredentialType {
    # CLR types persist in an open PowerShell session; never reuse the old unchecked wrapper.
    if ('WikiHubDriveCredentialV2' -as [type]) { return }
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using FILETIME = System.Runtime.InteropServices.ComTypes.FILETIME;

public static class WikiHubDriveCredentialV2 {
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct CREDENTIAL {
        public int Flags; public int Type; public string TargetName; public string Comment; public FILETIME LastWritten;
        public int CredentialBlobSize; public IntPtr CredentialBlob; public int Persist; public int AttributeCount;
        public IntPtr Attributes; public string TargetAlias; public string UserName;
    }

    [DllImport("advapi32.dll", EntryPoint = "CredWriteW", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool CredWrite(ref CREDENTIAL credential, int flags);

    [DllImport("advapi32.dll", EntryPoint = "CredDeleteW", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool CredDelete(string target, int type, int flags);

    // A domain password credential is what Windows uses for SMB; it persists on this computer only.
    public static void Save(string target, string user, string password) {
        byte[] blob = System.Text.Encoding.Unicode.GetBytes(password);
        IntPtr buffer = Marshal.AllocHGlobal(blob.Length);
        try {
            Marshal.Copy(blob, 0, buffer, blob.Length);
            CREDENTIAL credential = new CREDENTIAL();
            credential.Type = 2; credential.TargetName = target; credential.UserName = user; credential.Persist = 2;
            credential.CredentialBlobSize = blob.Length; credential.CredentialBlob = buffer;
            if (!CredWrite(ref credential, 0)) {
                throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
            }
        } finally {
            for (int i = 0; i < blob.Length; i++) { Marshal.WriteByte(buffer, i, 0); blob[i] = 0; }
            Marshal.FreeHGlobal(buffer);
        }
    }

    public static void Delete(string target) {
        if (!CredDelete(target, 2, 0)) {
            int error = Marshal.GetLastWin32Error();
            // ERROR_NOT_FOUND means an earlier attempt already removed it.
            if (error != 1168) { throw new System.ComponentModel.Win32Exception(error); }
        }
    }
}
'@
}

function Save-WikiDriveCredential([string]$Target, [string]$User, [string]$Password) {
    Initialize-WikiDriveCredentialType
    try { [WikiHubDriveCredentialV2]::Save($Target, $User, $Password) } catch {
        throw "Windows Credential Manager refused the drive login ($($_.Exception.InnerException.Message))."
    }
}

function Remove-WikiDriveCredential([string]$Target) {
    Initialize-WikiDriveCredentialType
    [WikiHubDriveCredentialV2]::Delete($Target)
}

function Open-WikiDriveFolder([string]$Letter) {
    try { Start-Process explorer.exe "$Letter\" } catch { }
}

# A computer name is a display label, never evidence of device ownership.
# Keep only non-secret device identifiers here; passwords remain in Credential Manager.
function Get-WikiDriveRecordPath {
    $root = $env:WIKI_CONFIG_DIR
    if (-not $root) {
        $root = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'wiki-hub'
    }
    $hash = [Security.Cryptography.SHA256]::Create()
    try { $key = ([BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes($WikiDriveServer)))).Replace('-', '') }
    finally { $hash.Dispose() }
    return Join-Path (Join-Path $root 'drive-windows') ($key + '.json')
}

function Get-WikiDriveRecord {
    $path = Get-WikiDriveRecordPath
    if (-not [IO.File]::Exists($path)) { return $null }
    try {
        $record = [IO.File]::ReadAllText($path) | ConvertFrom-Json
        if ($record.schema -ne 1 -or $record.server -cne $WikiDriveServer -or
            $record.unc -isnot [string] -or $record.unc -notlike '\\*' -or
            $record.target -isnot [string] -or -not $record.target -or -not $record.device -or
            $record.cleanup_only -isnot [bool]) { throw 'Invalid device record.' }
        foreach ($id in @($record.device) + @($record.pending_revocations)) {
            if ($id -isnot [string] -or $id -notmatch '^[A-Za-z0-9_-]{1,128}$') { throw 'Invalid device ID.' }
        }
        return $record
    } catch { throw 'The local Wiki device record cannot be read. Review this connection in Wiki Hub before replacing it.' }
}

function Set-WikiDriveRecord($Record) {
    $path = Get-WikiDriveRecordPath
    if ($null -eq $Record) {
        if ([IO.File]::Exists($path)) { [IO.File]::Delete($path) }
        return
    }
    [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($path)) | Out-Null
    # Serialize a fixed non-secret shape, never an API credential or token.
    $data = @{ schema = 1; server = $WikiDriveServer; device = $Record.device;
        unc = $Record.unc; inbox_unc = $Record.inbox_unc; target = $Record.target;
        pending_revocations = @($Record.pending_revocations); cleanup_only = [bool]$Record.cleanup_only }
    $temporary = $path + '.' + [Guid]::NewGuid().ToString('N') + '.tmp'
    try {
        [IO.File]::WriteAllText($temporary, ($data | ConvertTo-Json -Depth 4), (New-Object Text.UTF8Encoding($false)))
        if ([IO.File]::Exists($path)) { [IO.File]::Replace($temporary, $path, [NullString]::Value) }
        else { [IO.File]::Move($temporary, $path) }
    } finally { if ([IO.File]::Exists($temporary)) { [IO.File]::Delete($temporary) } }
}

function Assert-WikiDriveRecordOwner($Record, $Status) {
    if (-not $Record) { return }
    $known = @($Status.devices | ForEach-Object { $_.id })
    foreach ($id in @($Record.device) + @($Record.pending_revocations)) {
        if ($id -notin $known) { throw 'Sign in as the account that owns this recorded Wiki connection before changing it.' }
    }
}

function Invoke-WikiDriveRevocations([string]$Token, $Ids) {
    $pending = @()
    $failure = $null
    foreach ($id in @($Ids | Where-Object { $_ } | Select-Object -Unique)) {
        try {
            $result = Invoke-WikiDriveApi 'POST' "/api/drive/devices/$id/revoke" $Token $null
            if ($result.revoked -ne $true) { throw 'The server did not confirm device revocation.' }
            if ($result.pending -ne $false) { $pending += $id }
        } catch {
            $pending += $id
            if (-not $failure) { $failure = $_ }
        }
    }
    return @{ pending = @($pending); failure = $failure }
}

function Complete-WikiDrivePending([string]$Token, $Record) {
    if (-not $Record -or -not @($Record.pending_revocations).Count) { return }
    $result = Invoke-WikiDriveRevocations $Token $Record.pending_revocations
    $Record.pending_revocations = @($result.pending)
    try { Set-WikiDriveRecord $Record }
    catch { if (-not $result.failure) { throw } }
    if ($result.failure) { throw $result.failure }
    if ($result.pending.Count) { throw 'Device revocation is pending. Run disconnect again before replacing this connection.' }
}

function Connect-WikiDrive([string]$Token, $Status, [string]$Computer) {
    $record = Get-WikiDriveRecord
    Assert-WikiDriveRecordOwner $record $Status
    if ($record -and $record.cleanup_only) {
        Disconnect-WikiDrive $Token $Status $Computer
        $record = Get-WikiDriveRecord
        if ($record) { throw 'Finish pending disconnect before replacing this connection.' }
    }
    if ($record) {
        $revoked = @($Status.devices | Where-Object { $_.id -eq $record.device -and $_.revoked -and $_.pending })
        if ($revoked.Count -and $record.device -notin @($record.pending_revocations)) {
            $record.pending_revocations = @($record.pending_revocations) + @($record.device)
            Set-WikiDriveRecord $record
        }
    }
    Complete-WikiDrivePending $Token $record
    $previous = @($Status.devices | Where-Object { $record -and $_.id -eq $record.device -and -not $_.revoked })
    $mappings = Get-WikiDriveMappings
    $letter = $null
    foreach ($key in $mappings.Keys) { if ($mappings[$key] -eq $Status.unc) { $letter = $key } }
    if (-not $record -and @($mappings.Values | Where-Object { $_ -eq $Status.unc -or $_ -eq $Status.inbox_unc }).Count) {
        throw 'This existing connection has no local device record. Review and revoke its exact device in Wiki Hub before replacing it.'
    }
    if (-not $letter) { $letter = Get-WikiDriveFreeLetter 'W:' }
    $credential = Invoke-WikiDriveApi 'POST' '/api/drive/devices' $Token @{ name = $Computer }
    $saved = $false
    $inboxLetter = $null
    $attempt = @{ device = $credential.device.id; unc = $credential.unc; inbox_unc = $Status.inbox_unc;
        target = $credential.server; pending_revocations = @($previous | ForEach-Object { $_.id }); cleanup_only = $true }
    try {
        # Journal before replacing any login; an interrupted setup must remain retryable.
        Set-WikiDriveRecord $attempt
        Save-WikiDriveCredential $credential.server $credential.login $credential.password
        $saved = $true
        # Both shares may hold the previous device's SMB session.
        Dismount-WikiDriveShares @($credential.unc, $Status.inbox_unc)
        Mount-WikiDriveShare $letter $credential.unc
        Set-WikiDriveLabel $credential.unc 'Wiki'
        if ($Status.inbox_unc) {
            $inboxLetter = Get-WikiDriveFreeLetter 'I:'
            Mount-WikiDriveShare $inboxLetter $Status.inbox_unc
            Set-WikiDriveLabel $Status.inbox_unc 'Wiki Inbox'
        }
        $attempt.cleanup_only = $false
        Set-WikiDriveRecord $attempt
    } catch {
        $failure = $_
        # Each cleanup step runs even if an earlier one fails; the original error is reported.
        if ($saved) { try { Dismount-WikiDriveShares @($credential.unc, $Status.inbox_unc) } catch { } }
        $ids = @($credential.device.id)
        if ($saved) {
            try { Remove-WikiDriveCredential $credential.server } catch { }
            $ids += @($previous | ForEach-Object { $_.id })
        }
        $result = Invoke-WikiDriveRevocations $Token $ids
        $cleanup = $attempt
        $cleanup.cleanup_only = $true
        if (-not $saved -and $record) { $cleanup = $record }
        $cleanup.pending_revocations = @($result.pending)
        try {
            if (-not $saved -and -not $record -and -not $result.pending.Count) { Set-WikiDriveRecord $null }
            else { Set-WikiDriveRecord $cleanup }
        } catch {
            Write-Host 'Device cleanup state could not be saved. Review this connection in Wiki Hub before reconnecting.'
        }
        throw $failure
    } finally {
        $credential.password = $null
    }
    Complete-WikiDrivePending $Token $attempt
    $editable = @($Status.wikis | Where-Object { $_.access -eq 'write' }).Count
    Write-Host ''
    Write-Host "Connected. Your wikis are in Explorer as $letter (Wiki)." -ForegroundColor Green
    if ($editable) {
        Write-Host "You can edit pages in the wiki folder of $editable wiki(s); saved changes are published after about 20 seconds."
    } else {
        Write-Host 'The drive is read-only for you.'
    }
    if ($inboxLetter) { Write-Host "Files for intake go in $inboxLetter (Wiki Inbox)." }
    Open-WikiDriveFolder $letter
}

function Disconnect-WikiDrive([string]$Token, $Status, [string]$Computer) {
    $record = Get-WikiDriveRecord
    if (-not $record) {
        throw 'This connection has no local device record. Review and revoke its exact device in Wiki Hub; computer names are not unique.'
    }
    Assert-WikiDriveRecordOwner $record $Status
    # The existing record already retains every ID. A failed intent rewrite must
    # not prevent independent security cleanup using that durable information.
    $failure = $null
    $record.cleanup_only = $true
    try { Set-WikiDriveRecord $record }
    catch { $failure = $_ }
    try { Dismount-WikiDriveShares @($record.unc, $record.inbox_unc) }
    catch { if (-not $failure) { $failure = $_ } }
    try { Remove-WikiDriveCredential $record.target }
    catch { if (-not $failure) { $failure = $_ } }
    $ids = @(@($record.device) + @($record.pending_revocations) | Select-Object -Unique)
    $result = Invoke-WikiDriveRevocations $Token $ids
    if (-not $failure -and $result.failure) { $failure = $result.failure }
    $record.pending_revocations = @($result.pending)
    try {
        if (-not $failure -and -not $result.pending.Count) { Set-WikiDriveRecord $null }
        else { Set-WikiDriveRecord $record }
    } catch { if (-not $failure) { $failure = $_ } }
    if ($failure) { throw $failure }
    if ($result.pending.Count) {
        Write-Host 'Removed the drive locally; server revocation is pending. Run the same command again to finish.' `
            -ForegroundColor Yellow
        return
    }
    Write-Host "Disconnected the Wiki drive from this computer ($($ids.Count) login(s) revoked)." -ForegroundColor Green
}

function Invoke-WikiDrive([string]$Action) {
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'
    $lock = $null
    try {
        Assert-WikiDriveWindows
        $path = Get-WikiDriveRecordPath
        [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($path)) | Out-Null
        try { $lock = [IO.File]::Open($path + '.lock', 'OpenOrCreate', 'ReadWrite', 'None') }
        catch { throw 'Another Wiki Drive setup is using this computer. Close it before trying again.' }
        $token = Get-WikiDriveToken
        $status = Invoke-WikiDriveApi 'GET' '/api/drive' $token $null
        $computer = $env:COMPUTERNAME
        if ($Action -eq 'disconnect') { Disconnect-WikiDrive $token $status $computer }
        else { Connect-WikiDrive $token $status $computer }
    } catch {
        # Report plainly and never close the window: this runs inside the person's own PowerShell.
        $outcome = 'connected'
        if ($Action -eq 'disconnect') { $outcome = 'disconnected' }
        Write-Host "The Wiki drive was not $($outcome): $($_.Exception.Message)" -ForegroundColor Red
        Write-Host "Run the same command again, or ask the person who manages Wiki Hub."
    } finally { if ($lock) { $lock.Dispose() } }
}

Invoke-WikiDrive '__WIKI_ACTION__'
