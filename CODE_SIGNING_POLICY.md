# Code signing policy

Convertarr release binaries (`Convertarr.exe` and
`Convertarr-Update-<version>.exe`) are code-signed so Windows can
verify they came from the Convertarr project and were not modified
after release.

## What gets signed

- `Convertarr.exe` — the application
- `Convertarr-Update-<version>.exe` — the per-release updater

Signing is performed by the SignPath Foundation free code-signing
service for open-source projects. Private keys never leave SignPath's
hardware security modules; the project team never handles raw key
material.

## How a release is signed

1. The release is built from a tagged commit in this repository by
   the GitHub Actions workflow in `.github/workflows/`.
2. The built artifacts are submitted to SignPath, which signs them
   after verifying the build origin (repository, workflow, commit).
3. The signed artifacts are published as a GitHub Release with
   SHA-256 checksums.

No binary is signed from a local or untagged build. If a download
did not come from this repository's Releases page, it is not an
official Convertarr build.

## Who can request signing

Only repository maintainers with two-factor authentication enabled
can trigger a release build. Signing requests are tied to the
repository's GitHub Actions identity, not to any individual's
machine.

## Verifying a download

On Windows: right-click the `.exe` → Properties → Digital
Signatures. The signature should name the SignPath Foundation
signing service and show a valid timestamp. You can also compare
the file's SHA-256 hash against the checksum published with the
release:

```powershell
Get-FileHash .\Convertarr-Update-<version>.exe -Algorithm SHA256
```

## If a signature looks wrong

Do not run the file. Open an issue in this repository with the file
name, where you downloaded it, and the hash you computed.

## Changes to this policy

Changes to this policy are made by pull request in this repository
and take effect for releases built after the change merges.
