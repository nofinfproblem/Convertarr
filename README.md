# Convertarr

Convertarr watches your media library and converts every new video file
to one standard format — MP4 with H.264 video and English AAC stereo
audio (plus an English surround track when the source has one) — then
hands the result back to Sonarr/Radarr cleanly.

The point is a library where every file plays everywhere, with no
surprises: one container, one codec, known audio. Convertarr encodes
each new file itself rather than trusting whatever arrived, verifies
the result before touching the original, and only deletes an original
after the replacement is proven good and nothing is watching it.

## How it works

Convertarr has two parts:

- **The encoder** (`Encode-Automation.ps1`, PowerShell) does the work:
  it scans your watch folders, probes new files with ffprobe, encodes
  with HandBrakeCLI, verifies every output independently (codec,
  audio layout, duration, decode check), places it next to the
  original, and — when the quality gate is met — deletes the original
  and turns the Sonarr/Radarr monitor flag off so the episode or
  movie is not downloaded again.
- **The web app** (`v10/convertarr_app`, Python) is the control panel:
  a live Dashboard (what is encoding now, what is next, what needs
  your attention), a Queue/History view, logs, a compliance suite
  that audits the whole library, and Config — every setting in plain
  language.

Files that need a human decision — untagged audio whose language
cannot be verified, a download below your quality cutoff, a flagged
file — wait in **Needs Attention** with per-file buttons. Nothing
blocks the queue while it waits, and untagged audio is never assumed
to be English: you make the call.

## Requirements

- Windows 10/11 (the encoder runs in your user session so mapped
  drives work; it does not run as a service)
- Sonarr and/or Radarr (for monitor-flag handling and quality gates)

HandBrakeCLI, ffmpeg and ffprobe ship inside the Setup exe
(pinned versions, checksum-verified at build time) and install
into the `tools` folder — there is nothing else to download.
If you already have your own copies, point Convertarr at them
in Config → Tool paths; Convertarr never overwrites tools it
did not install.
- Optional: Emby (in-use checks before deletes), SABnzbd (download
  activity checks), Ombi (request badges), an SMTP server (email
  alerts and digests)

## Install

Download `Convertarr-Setup-<version>.exe` from the latest release
and double-click it. One exe delivers all: it installs the app,
the encoder, and the bundled tools, registers Convertarr in
Programs and Features, and starts it. Then open
`http://localhost:6969` — the First-Run Setup walks you through
watch folders, connections, and your quality gate. Your settings
land in `config.json` in the install folder; API keys and the
SMTP password are stored as Windows DPAPI ciphertext, never in
plain text. Point Sonarr/Radarr at the same library folders
Convertarr watches, and let it run.

The same Setup exe updates an existing install (it locates the
install through the registry, so it can run from anywhere). A
PowerShell fallback updater is included in the repo. Every
update keeps exactly one rollback backup and cleans up after
itself.

Building from source instead: copy `Encode-Automation.ps1` and
the `v10` folder into your install folder, run
`powershell -ExecutionPolicy Bypass -File C:\EncodeAutomation\v10\Build-ConvertarrExe.ps1`
(needs Python 3.12+; PyInstaller is installed for you), then
`Set-ConvertarrAutoStart.ps1` so Convertarr starts at logon. The
Setup exe itself builds with `v10\Build-SetupExe.ps1`, which
fetches the pinned bundled tools via `v10\Get-BundledTools.ps1`.

## Modes

- **Replace** — full automation: verified outputs replace originals
  when the quality gate and language rules are met.
- **Place** — converted files are placed next to originals; cleanup
  is manual, per file.
- **Converted** — outputs go to a flat output folder for manual
  import.

## Safety rules Convertarr lives by

- An original is deleted only after its replacement verifies
  independently, the original's current path resolves through the
  Sonarr/Radarr API, and the file is not locked, streaming, or
  downloading. Locked files retry for three hours, then flag for you
  with the original kept.
- Below-gate downloads keep both files and stay monitored until you
  accept the best available copy.
- Foreign files are encoded even when they already look compliant —
  Convertarr trusts only files it made itself. Files that were
  skipped as compliant before that rule existed stay skipped in
  normal operation and surface under a compliance check instead.
- Compliance checks never delete anything on their own: findings
  become per-file decisions in Needs Attention.

## Development

- Python tests: `cd v10 && python -m unittest discover -s tests`
- Encoder harness (PowerShell 7):
  `pwsh -File tests/powershell/test-v10121.ps1`
- Encoder patch payloads are generated with
  `v10/updater_app/make_patches.py` from two encoder masters; the
  generator verifies the patches reproduce the new master exactly
  before writing anything.

## License

Convertarr is free software, licensed under the GNU General Public
License v3.0. See `LICENSE` for the full text.

The Setup exe bundles HandBrakeCLI (GPL-2.0) and ffmpeg/ffprobe
(GPL-3.0 build) as separate programs Convertarr invokes; their
license texts ship in the install's `tools\licenses` folder.
Pinned versions and checksums: `v10/updater_app/tools-pinned.json`.

## Code signing

Release binaries are code-signed. See `CODE_SIGNING_POLICY.md` for
the policy, the signing process, and how to verify a download.
