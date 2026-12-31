$ErrorActionPreference = 'Stop'
function Fail([string]$code, [int]$exitCode) {
    [Console]::Out.Write('{"ok":false,"error":"' + $code + '"}')
    exit $exitCode
}
try {
    [Console]::InputEncoding = New-Object System.Text.UTF8Encoding($false)
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
    Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class EchoAcToken {
    [DllImport("advapi32.dll", SetLastError = true)]
    static extern bool OpenProcessToken(IntPtr process, uint access, out IntPtr token);
    [DllImport("kernel32.dll")]
    static extern IntPtr GetCurrentProcess();
    [DllImport("advapi32.dll", SetLastError = true)]
    static extern bool GetTokenInformation(IntPtr token, int infoClass, out uint info, uint length, out uint returned);
    [DllImport("kernel32.dll")]
    static extern bool CloseHandle(IntPtr handle);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern IntPtr GetStdHandle(int kind);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetHandleInformation(IntPtr handle, uint mask, uint flags);
    public static bool RestrictBrokerPipes() {
        return SetHandleInformation(GetStdHandle(-10), 1, 0)
            && SetHandleInformation(GetStdHandle(-11), 1, 0)
            && SetHandleInformation(GetStdHandle(-12), 1, 0);
    }
    public static bool IsAppContainer() {
        IntPtr token;
        if (!OpenProcessToken(GetCurrentProcess(), 8, out token)) return false;
        try {
            uint value;
            uint returned;
            if (!GetTokenInformation(token, 29, out value, 4, out returned)) return false;
            return value != 0;
        } finally {
            CloseHandle(token);
        }
    }
}
"@
    if (-not [EchoAcToken]::IsAppContainer()) { Fail 'not_appcontainer' 3 }
    if (-not [EchoAcToken]::RestrictBrokerPipes()) { Fail 'invalid_worker_pipes' 16 }
    $raw = [Console]::In.ReadToEnd()
    $envelope = $raw | ConvertFrom-Json
    $payloadBytes = [Convert]::FromBase64String([string]$envelope.payload)
    $signatureBytes = [Convert]::FromBase64String([string]$envelope.signature)
    $rsa = [System.Security.Cryptography.RSA]::Create()
    $parameters = New-Object System.Security.Cryptography.RSAParameters
    $parameters.Modulus = [Convert]::FromBase64String('__MODULUS__')
    $parameters.Exponent = [Convert]::FromBase64String('__EXPONENT__')
    $rsa.ImportParameters($parameters)
    $verified = $rsa.VerifyData(
        $payloadBytes,
        $signatureBytes,
        [System.Security.Cryptography.HashAlgorithmName]::SHA256,
        [System.Security.Cryptography.RSASignaturePadding]::Pkcs1)
    if (-not $verified) { Fail 'invalid_signature' 4 }
    $payload = [Text.Encoding]::UTF8.GetString($payloadBytes) | ConvertFrom-Json
    if ($payload.dispatch -cne '__DISPATCH__') { Fail 'wrong_dispatch' 11 }
    if ([string]::IsNullOrWhiteSpace($payload.nonce) -or [string]::IsNullOrWhiteSpace($payload.user_id) -or
        $payload.parameters_digest -cnotmatch '^[a-f0-9]{64}$') { Fail 'invalid_grant' 12 }
    if ([double]$payload.expires_at -le ([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0)) { Fail 'grant_expired' 5 }
    if ($payload.operation -ceq 'run_command') {
        if ($payload.args.Count -ne 0) { Fail 'command_arguments_not_allowed' 13 }
        # Both program and arguments are fixed here. No input is evaluated as shell text.
        switch -CaseSensitive ($payload.program) {
            'whoami.exe' { $exe = [IO.Path]::Combine([Environment]::SystemDirectory, 'whoami.exe') }
            'hostname.exe' { $exe = [IO.Path]::Combine([Environment]::SystemDirectory, 'hostname.exe') }
            default { Fail 'command_not_allowed' 14 }
        }
        $process = New-Object Diagnostics.Process
        $process.StartInfo.FileName = $exe
        $process.StartInfo.UseShellExecute = $false
        $process.StartInfo.RedirectStandardInput = $true
        $process.StartInfo.RedirectStandardOutput = $true
        $process.StartInfo.RedirectStandardError = $true
        $process.StartInfo.CreateNoWindow = $true
        try {
            [void]$process.Start()
            $process.StandardInput.Close()
            $out = $process.StandardOutput.ReadToEndAsync()
            $err = $process.StandardError.ReadToEndAsync()
            $process.WaitForExit()
            $reply = @{ok=$true; appcontainer=$true; exit_code=$process.ExitCode; stdout=$out.Result; stderr=$err.Result}
            [Console]::Out.Write(($reply | ConvertTo-Json -Compress))
        } finally {
            $process.Dispose()
        }
        exit 0
    }
    if ($payload.operation -cne 'read_file' -or $payload.relative_path -cne 'input/target.bin' -or
        $payload.root -ine [Environment]::CurrentDirectory) { Fail 'invalid_scope' 15 }
    $relative = [string]$payload.relative_path
    if ([string]::IsNullOrWhiteSpace($relative) -or [IO.Path]::IsPathRooted($relative) -or $relative -match '(^|[\\/])\.\.([\\/]|$)') {
        Fail 'invalid_relative_path' 6
    }
    $rootFull = [IO.Path]::GetFullPath([string]$payload.root).TrimEnd('\')
    $full = [IO.Path]::GetFullPath((Join-Path $rootFull $relative))
    if (-not $full.StartsWith($rootFull + '\', [StringComparison]::OrdinalIgnoreCase)) { Fail 'path_outside_root' 7 }
    $current = $rootFull
    $parts = $relative.Split([char[]]@('\', '/'), [StringSplitOptions]::RemoveEmptyEntries)
    foreach ($part in $parts) {
        $current = [IO.Path]::Combine($current, $part)
        $attributes = [IO.File]::GetAttributes($current)
        if (($attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { Fail 'reparse_point_rejected' 8 }
    }
    $info = [IO.FileInfo]::new($full)
    if (-not $info.Exists) { Fail 'not_a_file' 9 }
    if ($info.Length -gt [int64]$payload.max_bytes) { Fail 'file_too_large' 10 }
    $content = [Convert]::ToBase64String([IO.File]::ReadAllBytes($full))
    [Console]::Out.Write('{"ok":true,"appcontainer":true,"content":"' + $content + '"}')
    exit 0
} catch {
    $errorCode = 'worker_error'
    if ($_.Exception.InnerException -is [System.UnauthorizedAccessException] -or $_.Exception -is [System.UnauthorizedAccessException]) {
        $errorCode = 'worker_access_denied'
    }
    [Console]::Out.Write('{"ok":false,"error":"' + $errorCode + '"}')
    exit 1
}
