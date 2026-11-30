# Run from an interactive PowerShell terminal. Never pass the token as an argument.
[CmdletBinding()]
param(
    [switch]$Check,
    [switch]$Provisioning
)

$ErrorActionPreference = 'Stop'
$credentialTarget = 'receipt-scraper/bws/windows-runtime'
$credentialAccount = 'runtime'
if ($Provisioning) {
    $credentialTarget = 'receipt-scraper/bws/local/provisioning'
    $credentialAccount = 'provisioning'
}

if (-not ('ReceiptScraper.CredentialStore' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Security;

namespace ReceiptScraper {
    public static class CredentialStore {
        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        private struct Credential {
            public uint Flags;
            public uint Type;
            public string TargetName;
            public string Comment;
            public System.Runtime.InteropServices.ComTypes.FILETIME LastWritten;
            public uint CredentialBlobSize;
            public IntPtr CredentialBlob;
            public uint Persist;
            public uint AttributeCount;
            public IntPtr Attributes;
            public string TargetAlias;
            public string UserName;
        }

        [DllImport("advapi32.dll", EntryPoint = "CredWriteW", CharSet = CharSet.Unicode, SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool CredWrite(ref Credential credential, uint flags);

        [DllImport("advapi32.dll", EntryPoint = "CredReadW", CharSet = CharSet.Unicode, SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool CredRead(string target, uint type, uint flags, out IntPtr credential);

        [DllImport("advapi32.dll")]
        private static extern void CredFree(IntPtr credential);

        public static bool Exists(string target) {
            IntPtr result;
            if (!CredRead(target, 1, 0, out result)) {
                int code = Marshal.GetLastWin32Error();
                if (code == 1168) return false;
                throw new Win32Exception(code);
            }
            try {
                Credential stored = (Credential)Marshal.PtrToStructure(result, typeof(Credential));
                return stored.CredentialBlobSize > 0;
            } finally {
                CredFree(result);
            }
        }

        public static void Save(string target, string account, SecureString secret) {
            if (secret == null || secret.Length == 0 || secret.Length * 2 > 2560)
                throw new ArgumentException("Token must contain 1 to 1280 characters.");
            IntPtr buffer = Marshal.SecureStringToGlobalAllocUnicode(secret);
            try {
                Credential credential = new Credential();
                credential.Type = 1; // Generic credential.
                credential.TargetName = target;
                credential.UserName = account;
                credential.Comment = "Receipt scraper local Bitwarden Secrets Manager runtime token";
                credential.CredentialBlobSize = (uint)(secret.Length * 2);
                credential.CredentialBlob = buffer;
                credential.Persist = 2; // This user on this computer, across logons.
                if (!CredWrite(ref credential, 0))
                    throw new Win32Exception(Marshal.GetLastWin32Error());
            } finally {
                Marshal.ZeroFreeGlobalAllocUnicode(buffer);
            }
        }
    }
}
'@
}

if ($Check) {
    if ([ReceiptScraper.CredentialStore]::Exists($credentialTarget)) {
        Write-Output "BWS credential is present in Windows Credential Manager. BWS connectivity has not been checked."
    } else {
        throw 'BWS credential is not configured. Run this script without -Check to save it.'
    }
    return
}

Write-Host "Saving the BWS token for the current Windows user. Existing entry will be replaced."
$bwsSecret = Read-Host 'Paste BWS access token (input hidden)' -AsSecureString
try {
    [ReceiptScraper.CredentialStore]::Save($credentialTarget, $credentialAccount, $bwsSecret)
} finally {
    if ($null -ne $bwsSecret) { $bwsSecret.Dispose() }
}

if (-not [ReceiptScraper.CredentialStore]::Exists($credentialTarget)) {
    throw 'The credential could not be verified after saving.'
}
Write-Output "Saved in Windows Credential Manager: $credentialTarget (user: $credentialAccount)."
Write-Output 'BWS connectivity has not been checked. Clear the token from your clipboard after pasting.'
