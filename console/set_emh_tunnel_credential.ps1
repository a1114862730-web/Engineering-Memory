# Manual-only secret provisioning for the official tunnel-client runtime key.
# The value is prompted as SecureString and stored as a Generic Credential;
# it is never accepted as a command-line argument or printed.
param(
    [ValidatePattern('^EMH/[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')]
    [string]$TargetName = "EMH/OpenAITunnelRuntime"
)

$ErrorActionPreference = "Stop"
if ($env:OS -ne "Windows_NT") {
    throw "Windows Credential Manager is required"
}

if (-not ("EmhCredential.Native" -as [type])) {
    Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
namespace EmhCredential {
  [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
  public struct Credential {
    public UInt32 Flags; public UInt32 Type; public string TargetName;
    public string Comment; public System.Runtime.InteropServices.ComTypes.FILETIME LastWritten;
    public UInt32 CredentialBlobSize; public IntPtr CredentialBlob;
    public UInt32 Persist; public UInt32 AttributeCount; public IntPtr Attributes;
    public string TargetAlias; public string UserName;
  }
  public static class Native {
    [DllImport("Advapi32.dll", EntryPoint="CredWriteW", CharSet=CharSet.Unicode, SetLastError=true)]
    public static extern bool CredWrite(ref Credential credential, UInt32 flags);
  }
}
"@
}

$Secret = Read-Host "OpenAI tunnel runtime API key" -AsSecureString
$Pointer = [Runtime.InteropServices.Marshal]::SecureStringToGlobalAllocUnicode($Secret)
try {
    $Credential = New-Object EmhCredential.Credential
    $Credential.Type = 1
    $Credential.TargetName = $TargetName
    $Credential.Comment = "EMH Secure MCP Tunnel runtime credential"
    $Credential.CredentialBlob = $Pointer
    $Credential.CredentialBlobSize = $Secret.Length * 2
    $Credential.Persist = 2
    $Credential.UserName = "$env:USERDOMAIN\$env:USERNAME"
    if (-not [EmhCredential.Native]::CredWrite([ref]$Credential, 0)) {
        $Code = [Runtime.InteropServices.Marshal]::GetLastWin32Error()
        throw "Credential Manager write failed (Win32=$Code)"
    }
} finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeGlobalAllocUnicode($Pointer)
    $Secret.Dispose()
}
Write-Host "Tunnel runtime credential stored in Windows Credential Manager (target only): $TargetName"
