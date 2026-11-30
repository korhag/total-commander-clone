# Sign Waypane for Windows Smart App Control

Build on Windows with a publicly trusted code-signing identity. Use a certificate from a provider in the Microsoft Trusted Root Program or a Microsoft Artifact Signing **Public Trust** profile. Microsoft lists eligibility by country and publisher type in its setup guide. [Microsoft signing guidance](https://learn.microsoft.com/en-us/windows/apps/develop/smart-app-control/code-signing-for-smart-app-control) · [Artifact Signing setup](https://learn.microsoft.com/en-us/azure/artifact-signing/quickstart)

## Configure this checkout

Install SignTool from the Windows SDK. If your certificate and private key are available in the current user's Personal certificate store, create `.waypane-signing.json` at the project root with your SignTool path and certificate thumbprint. The certificate can use a hardware-backed key supported by the provider.

```json
{
  "signTool": "C:/path/to/signtool.exe",
  "certificateThumbprint": "0123456789ABCDEF0123456789ABCDEF01234567"
}
```

For Microsoft Artifact Signing, use its client tools, authenticate the signing account, and use the SignTool, DLL, and metadata file from Microsoft's integration setup. The metadata must identify your Public Trust profile. [Artifact Signing integration](https://learn.microsoft.com/en-us/azure/artifact-signing/how-to-signing-integrations)

```json
{
  "signTool": "C:/path/to/signtool.exe",
  "artifactDlib": "C:/path/to/Azure.CodeSigning.Dlib.dll",
  "artifactMetadata": "C:/path/to/metadata.json"
}
```

You can omit `signTool` if `signtool.exe` is on `PATH`. An optional `timestampUrl` overrides the default RFC 3161 server. Use paths available to the Windows account that runs the build and updater. Git and the ZIP updater exclude `.waypane-signing.json`. Keep keys and service credentials in your provider's credential store.

## Build and verify

1. Run `scripts\build.bat` from the checkout, or run `scripts\install_windows.bat` to build and install the usual shortcut. If Windows blocks the unsigned PyQt imports PyInstaller needs, the build signs a temporary copy for plugin discovery. The signing step keeps valid embedded vendor signatures, signs and timestamps unsigned `.exe`, `.dll`, and `.pyd` files, and verifies all native files before installing. A failed verification leaves the installed folder in place.
2. With Smart App Control **On**, launch Waypane from the usual shortcut and open a 7-Zip archive to test the bundled helper. In Event Viewer, check **Applications and Services Logs → Microsoft → Windows → CodeIntegrity → Operational** for new Waypane events with ID 3077. Repeat after an update. [Microsoft’s testing guide](https://learn.microsoft.com/en-us/windows/apps/develop/smart-app-control/test-your-app-with-smart-app-control)

Keep `.waypane-signing.json` and access to the identity on this build machine so the in-app updater can sign the next build. To share a signed build, distribute the full `dist\Waypane` folder, including `_internal`. Recipients can replace that folder with a newer signed copy. A source-based update requires access to a signing identity on the machine that builds it.
