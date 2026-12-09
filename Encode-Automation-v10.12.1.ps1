#Requires -Version 5.1
<#
.SYNOPSIS
    Convertarr encode automation - replaces a manual VidCoder queue.

.DESCRIPTION
    Runs around the clock on a Windows 11 PC. Every loop it finds
    eligible new files in the media libraries on the media server, encodes them
    with HandBrakeCLI (MP4, x264 RF25 fast; English audio to AAC
    mono/stereo plus a kept English surround track when the source has
    one; forced subtitles burned in, English subtitles kept), verifies
    the result, places the .mp4 next to the original, unmonitors the
    episode/movie in Sonarr/Radarr when the quality gate passes, and
    deletes the original only after the replace is proven (see the
    invariants at $ScriptVersion below).

    One scan collects every eligible file; the script works through the
    whole batch before scanning again. A named mutex prevents
    overlapping runs. Untagged audio is never assumed English: it goes
    on a pending list and Confirm-ReTag.ps1 (a second window) asks
    Y/A/N/Q while the encoder keeps converting. Episodes aired within
    $RecentEpisodePriorityDays days encode ahead of movies and backfill.

    Notifications: error, flag, and re-tag-decision emails go out as
    events happen; one Needs Attention digest lands daily at 06:15
    (with the arr audit inside). Nothing needs attention = no email.

    HOW IT RUNS: the "Encode Automation" logon task starts
    Start-EncodeAutomation.ps1, which waits for the mapped drives and
    starts this script. The script loops forever, sleeping
    $LoopIntervalSeconds between scans only when a scan did no work.
    Do NOT set the task to repeat - the loop is inside the script.

    Settings and secrets live in config.json next to this script
    (secrets DPAPI-encrypted). They are read once at startup: after
    editing config.json, restart the encoder.

.NOTES
    HandBrakeCLI and ffmpeg/ffprobe ship inside the Convertarr
    Setup exe and install into the tools folder beside this
    script (10.12.1); bare tool names in config resolve there
    first, then PATH. Windows PowerShell 5.1 compatible.
#>

# =====================================================================
# SETTINGS - DEFAULTS ONLY (v9.0.11). Live settings live in
# config.json (loaded below); this block only seeds config.json
# on first run and is ignored once config.json exists. To change
# a setting, edit config.json (v10 gets a Config page) and
# restart the scheduled task. Secrets below are placeholders;
# real secrets live DPAPI-encrypted in config.json.
# =====================================================================

# Script version - printed at startup so the log shows which version is
# actually running. Check it after installing an update.
#
# Behavior invariants (the rules this script must never break; each
# is also documented at its code site):
# - Settings and secrets live in config.json (ConfigVersion 1;
#   secrets DPAPI-encrypted per-user). The settings block below is
#   defaults only - it seeds config.json on first run and is ignored
#   once config.json exists, so code updates never touch config.
#   Secret values are never logged (names and counts only).
# - Untagged audio is NEVER assumed English. It goes to the pending
#   list; Confirm-ReTag.ps1 (second window) asks Y/A/N/Q. Y = tag
#   this file English + convert; A = Y for the rest of the batch;
#   N = ignore that exact file forever (the redownload signal);
#   Q = skip for now, re-asked. "und" counts as untagged. The
#   encoder never reads console keys and never waits for an answer.
# - A Y/A answer is recorded as a decision the encoder honors
#   directly (AVI cannot carry the tag, so the tag write alone
#   would loop forever). Decisions resolve untagged tracks only -
#   tagged-foreign audio still flags. A decided conversion's output
#   is re-tagged eng before placement; a tag failure logs WARN and
#   placement proceeds (the prompt catches it).
# - Flagged = no English audio; the reason carries subtitle status
#   (subbed foreign is a keep, unsubbed is a re-grab). Flags alert
#   by one batch-coalesced email and ride the daily digest. Stale
#   flags (file gone/replaced) prune each loop; an unreachable
#   folder never prunes.
# - Compliance: MP4 + H.264 + at least one English AAC 1-2ch +
#   optionally ONE English AC3/EAC3 surround + every subtitle
#   English. AAC-only files are grandfathered compliant; AC3-only
#   fails. Dual-track: AAC stereo first, surround second (AC3/EAC3
#   passthrough, other surround -> AC3 5.1 640k); surround
#   selection is English-only.
# - Placement: verified .mp4 next to the original; the original is
#   NOT deleted at placement. Unmonitor runs AFTER placement, never
#   before, and only when the SOURCE quality ranks >= the profile
#   cutoff (the gate reads source quality; group cutoffs rank with
#   their members; a disallowed source quality ranks below
#   everything). Below-gate pairs keep both files, stay monitored,
#   and ride the digest for the user's call. BelowGate is terminal in
#   v9.x - a later profile fix never re-tests placed pairs.
# - Replace (delete the original) only when ALL hold: gate passed;
#   the original's CURRENT path resolves via the *arr API by id
#   (never the placement-time path); the file at that path is still
#   the converted file (byte size + probe match; a re-grab is
#   Superseded, never deleted); the converted file verifies
#   independently with ffprobe; the original is not in use (lock
#   test + Emby sessions + SABnzbd job check when configured - a
#   check that cannot run blocks, never frees). No size guard:
#   output >= input still replaces. Ignore-convert and
#   no-*arr-record placements are never deleted. The delete targets
#   exactly one file; sidecars are never touched.
# - Identity accounting: converted English tracks may exceed the
#   original's by at most +1, only when the converted file carries
#   a kept surround AND the original has English surround >2ch;
#   converted non-English must be 0; at least one converted English
#   track must exist; decided files' untagged original tracks
#   count as English (surround allowance included).
# - Blocked deletes retry every 10 minutes for 3 hours, delete at
#   the first free moment, then give up: flag, keep the original,
#   expiry email (bypasses the 24h gate), no automatic re-entry.
# - Placement guards: a timestamp-only change with identical size
#   re-probes and places only on duration/codec/audio-count match
#   (a real proper/repack changes size and is discarded); the
#   stranger-.mp4 guard re-checks at place time (never overwrite
#   an .mp4 that is not ours); a placement-ledger hit (same path,
#   same size, output on disk) skips re-encoding. Re-tag/encode
#   temp artifacts are never processed as library files.
# - Now Encoding progress (10.3.0): each encode writes
#   encoding-progress.json beside state.json (atomic temp+move, on
#   the 5s HandBrake poll: path, percent, fps, ETA, started/updated
#   stamps); an Idle state is written at encode end and at startup.
#   Progress writes are best-effort - a failed write never fails an
#   encode.
# - Both-files re-grab (10.3.0): when the converted .mp4 stands AND
#   a source sits at the placement's original path, the source is
#   identity-checked against the placement (recorded size, then
#   probe duration / video codec / audio layout; size-only for
#   pre-10.3.0 placements, and a match means kept original). A
#   differing source is a re-grab beside the output: processed and
#   retry records invalidate, the placement stamps RegrabbedAt +
#   RequeuedAt and Superseded, and the file re-queues. Nothing is
#   deleted; a matching source (the below-gate kept original) is
#   untouched. A verified file version stamps RegrabCheckedKey so
#   the probe runs once per version, not per scan.
# - Pause (10.4.0): the app writes encoder-pause.json beside
#   state.json. The encoder suspends the HandBrake process tree in
#   place (NtSuspendProcess) - the encode freezes at its current
#   percent, paused time is excluded from the encode timeout, the
#   progress file reports State Paused, and pause/resume are
#   logged. Resume continues the SAME encode; a resume never
#   restarts the encoder. Between files and at loop top the
#   encoder holds while paused. A pause request never deletes,
#   moves, or re-queues anything.
# - Scan during processing (10.4.0): a join scan runs on the
#   HandBrake poll (every ~60s) and between files. The fast path
#   reads Sonarr/Radarr import history; a full eligibility walk is
#   the fallback (API unavailable, or every 15 minutes of batch
#   time). Joins pass the same eligibility gates as a normal scan
#   (stability, lock, processed/flagged/pending/retry), enter the
#   live queue under the priority rules, never preempt the current
#   encode, and update the queue snapshot at join time.
# - Compliance requeue funnel (10.4.0): requeue-requests.json
#   (app-written compliance fixes) merges at loop top and between
#   files: processed/retry records for the path invalidate, the
#   placement stamps RequeuedAt and Superseded, and the file
#   re-queues for conversion. A requeue deletes nothing.
# - Encode-always (10.5.0, scope fixed 10.5.1): no
#   NEW file is compliant until Convertarr made it. A foreign
#   file arriving from now on is never skipped for matching
#   the format profile - it encodes and is replaced by a
#   Convertarr-made file, because the original's source/
#   security cannot be verified (conversion is partly about
#   security; the replacement happens regardless of output
#   size). Scope is GOING FORWARD only (Dec 2026): files
#   skipped as compliant before 10.5.0 are grandfathered -
#   normal scans leave them skipped, and they surface only
#   under a compliance check, where the user chooses per-file
#   re-queues. A re-grab (new state key) is a new file and
#   encodes. Trust comes only from Convertarr's own
#   placement/state record. Below-gate flow is unchanged
#   (encode -> Needs Attention hold -> the user's click deletes
#   the original; a below-gate .mp4 original keeps its output
#   beside it as .convertarr.mp4 until that click). Language
#   rules are unchanged: untagged prompts, foreign-tagged
#   flags.
# - Progress phases (10.5.0): after HandBrake exits the
#   progress file reports Decoding (never Idle) until the
#   file's chain settles; join scans bracket progress writes
#   so the Now Encoding card cannot go stale mid-encode.
# - Queue: episodes aired within $RecentEpisodePriorityDays encode
#   first (future dates count; daily shows resolve by filename
#   date); movies always standard tier; any lookup failure leaves
#   the file standard tier with one WARN per batch; the current
#   encode is never preempted. The loop sleeps only when a scan
#   did no work.
# - Notifications: error emails immediate (24h re-send gate per
#   placement, the give-up expiry excepted); flag alerts immediate
#   per batch; re-tag alerts immediate (spawn + batch-end joiners,
#   24h gate per file; Q does not re-alert inside the gate); ONE
#   daily 06:15 Needs Attention digest (language pending,
#   below-gate, flagged, unresolved errors, arr audit) - nothing
#   to report = no email. Retired reports stay behind default-OFF
#   toggles.
# - Arr audit (in the digest): downloaded+monitored items classify
#   as ExpectedHold / Pending / RepairCandidate / Unexplained, with
#   a Live/Dormant split by series monitored flag. Repairs
#   (re-unmonitor) are the only writes. A clean audit never forces
#   a send; findings do. includeEpisodeFile=true is required or
#   quality reads null; a matched episode with no file closes its
#   placement instead of retrying forever.
# - PS 5.1 traps: bare property access on JSON/state objects throws
#   under StrictMode (use Get-JsonProperty / PSObject.Properties);
#   ConvertFrom-Json may return an array as one pipeline object
#   (flatten one level); HandBrakeCLI's exit code can be $null on
#   success (judge by the output file, never by $null -ne 0);
#   [string]$null is "" (Test-Path "" throws); ISO dates need
#   type-first handling or UTC offsets shift.
# - One encoder instance only (named mutex). State keys are
#   "FullPath|SizeBytes|LastWriteTimeUtcTicks". The encoder is the
#   only writer of state.json; the prompt helper owns the pending/
#   declined files; decisions transport via retag-decisions.json.
$ScriptVersion = "10.12.1"

# Folders to watch. Add/remove entries as needed.
# NOTE: mapped drives (M:) only exist for the logged-on user, by design.
# Sonarr/Radarr/Lidarr only start on login, so nothing new reaches the
# encoder unless someone is logged on - no UNC paths needed. See the README.
$WatchFolders = @(
    "M:\Movies",
    "M:\TV"
)

# Where verified outputs go while $Mode is "Converted".
# FLAT files, no subfolders - Sonarr/Radarr import from here, and
# their import expects the files directly in this folder.
# Same folder VidCoder writes to, same layout.
$OutputFolder = "M:\Converted"

# Local temp folder for encodes. HandBrake writes its output HERE (on the
# box's own SSD), then the finished file is moved to the output folder /
# the library. Local encode + network move is faster than encoding
# straight to the network drive and sidesteps any network hiccup
# mid-encode. Needs enough free space for one encode at a time (largest
# single output).
$LocalTempFolder = Join-Path $PSScriptRoot "temp"

# THE MODE - one word: "Replace", "Place", or "Converted".
# (Redefined Dec 2026. The legacy immediate-delete
# Replace is gone entirely: no mode deletes an original without
# the quality gate, independent verification, and in-use checks.)
#   Replace   = FULL AUTOMATION. Verified outputs are placed next
#               to the original; when the quality gate and language
#               tags are met, the original is deleted and the
#               monitor flag is turned off. The delete happens
#               only after the converted file verifies
#               independently, the original's current path resolves
#               through the *arr API, and the file is not in use
#               (see $EnableReplaceDeletes below). Below-gate
#               originals are kept and stay monitored. An .mp4
#               original is replaced in place (same filename). If
#               placement fails, the output falls back to
#               $OutputFolder for manual import.
#   Place     = the converted file is placed NEXT TO the original
#               and NOTHING else happens automatically: no
#               unmonitor, no delete. Cleanup is manual - each
#               placement is recorded (UnmonitorStatus
#               "ManualCleanup") and settled per file in the v10
#               GUI (Needs Attention). An .mp4 original is never
#               overwritten in this mode: the output lands beside
#               it as "<name>.convertarr.mp4".
#   Converted = outputs go flat to $OutputFolder for Sonarr/Radarr
#               import; originals untouched. Full manual mode.
$Mode = "Replace"

# Timing
$LoopIntervalSeconds   = 90   # wait between scans when idle (Task Scheduler does NOT repeat; the loop is here)
$StartupDriveWaitMinutes = 10 # at startup, poll watch folders until the mapped drives answer, up to this many minutes (a dead share never wedges startup)
$StabilityMinutes      = 1    # file must be untouched this long before we touch it; a future date counts as stable
$MaxRetries            = 3    # encode/verify failures before a file is flagged
$HandBrakeTimeoutHours = 8    # kill an encode that runs longer than this (hung encode safety)
$StallWatchdogMinutes  = 5    # kill HandBrake when it makes NO progress (percent + log frozen) this long; the file retries once, then flags suspect-corrupt (10.9.0)
$DigestHour            = 6    # daily compliant-skips report goes out at this time (06:30) - only when there is something to report
$DigestMinute          = 30   # (see Send-CompliantDigest)
$StatusHour            = 7    # daily status report goes out at this time (07:00) - every day, even when the queue is empty
$StatusMinute          = 0    # (see Send-DailyStatus)

# First-run baseline: on the very first run (no state file yet), files
# already in the library are marked as processed, so only NEW
# downloads get encoded. Without this the first run would re-encode
# the whole back catalog (oldest first), including files already
# done by hand. $BaselineAgeDays = 0 baselines ALL existing files.
# Set $BaselineLibraryOnFirstRun to $false if you DO want the back
# catalog processed.
$BaselineLibraryOnFirstRun = $true
$BaselineAgeDays           = 0

# Verification
$EnableDecodeCheck         = $false  # full ffmpeg re-read of every output; slower, catches corruption the quick checks miss
$DurationToleranceSeconds  = 5       # output duration must match source within this many seconds
$MinOutputSizeRatio        = 0.01    # output must be at least 1% of the source size
$MinOutputSizeMB           = 1       # ...and at least 1 MB

# Media extensions to consider (case-insensitive).
$MediaExtensions = @(".mkv", ".mp4", ".m4v", ".avi", ".divx", ".mov", ".wmv", ".mpg", ".mpeg", ".ts", ".m2ts", ".vob")

# Tool locations. Bare names resolve to the bundled tools folder
# beside this script first (10.12.1 - the Setup exe installs
# HandBrakeCLI/ffmpeg/ffprobe there), then PATH. Full paths in
# config are used as-is, e.g. "C:\Program Files\HandBrake\HandBrakeCLI.exe".
$HandBrakeCLI = "HandBrakeCLI"
$FFprobe      = "ffprobe"
$FFmpeg       = "ffmpeg"

# Working files. Defaults live next to this script; override if you like.
$LogFile         = Join-Path $PSScriptRoot "encode-automation.log"
$StateFile       = Join-Path $PSScriptRoot "state.json"
$HandBrakeLog    = Join-Path $PSScriptRoot "handbrake-last-run.log"
$LogMaxSizeMB    = 10   # log rotates (keeps one .old backup) past this size

# Untagged-audio decision files. The encoder writes the pending
# list; Confirm-ReTag.ps1 (the second prompt window) writes the
# pending and declined lists; the encoder alone writes state.json.
$PendingReTagFile  = Join-Path $PSScriptRoot "pending-retag.json"
$DeclinedReTagFile = Join-Path $PSScriptRoot "declined-retag.json"
$RetagDecisionsFile = Join-Path $PSScriptRoot "retag-decisions.json"   # prompt writes Y/A decisions here; the encoder merges them into state
$ReTagHelperLock   = Join-Path $PSScriptRoot "retag-helper.lock"
$ReTagHelperScript = Join-Path $PSScriptRoot "Confirm-ReTag.ps1"
$PromptWindowEnabled = $true   # $false = never open the console prompt window; language decisions happen in the v10 GUI (Needs Attention). Pending files still wait and alerts still fire.
$script:ReTagHelperSpawnedAt = $null   # spawn cooldown (see Start-ReTagHelperIfNeeded)
$script:PromptDisabledLogged = $false   # log the disabled-prompt line once per run

# Sonarr/Radarr API access for the post-placement unmonitor. Keys
# live DPAPI-encrypted in config.json (Sonarr/Radarr -> Settings ->
# General -> Security -> API Key); the values below are placeholders
# used only to seed config.json on first run. If a key is still
# FILL-IN, placement still works; the unmonitor is skipped with a
# warning (files stay monitored, so check the log after installing).
# While $EnableArrUnmonitor is $false, no API calls are made at all
# and placements wait as Pending; flip it to $true and the backlog
# unmonitors on the next scans.
$EnableArrUnmonitor  = $true
$SonarrUrl           = "http://localhost:8989"
    $SonarrApiKey        = "FILL-IN: Sonarr API key"
$RadarrUrl           = "http://localhost:7878"
    $RadarrApiKey        = "FILL-IN: Radarr API key"
$ArrApiTimeoutSeconds = 30

# Recently-aired episode queue priority: episodes aired within
# this many days encode ahead of movies and backfill episodes -
# new episodes get watched tonight, movies and old episodes get
# planned. Air date comes from Sonarr (future air dates count: a
# pre-air grab is still tonight's episode). Movies are always
# standard tier. 0 disables the priority tier and restores the
# plain queue order (folder order, oldest first). Any Sonarr
# lookup failure leaves files standard tier and never blocks
# encoding.
$RecentEpisodePriorityDays = 7

# Gate-gated replace (delete the original after the replace is
# proven). The replace pass runs every loop over placements whose
# unmonitor is Done. A delete happens only when ALL of these hold:
# the quality gate passed on the SOURCE quality; the original's
# current path resolves through the Sonarr/Radarr API by episode/
# movie id (never the placement-time path - Sonarr renames files);
# the file at that path is still the file that was converted (byte
# size + probe match); the converted file verifies independently
# with ffprobe; and the original is not in use. There is NO size
# guard: an output larger than its input still replaces (the
# re-encode is the clean copy; the download is not trusted - the user's
# rule). Below-gate placements are never deleted; they ride the
# daily Needs Attention digest for the user's per-show call.
# Set $false to keep originals (place + unmonitor only) without
# losing any placement bookkeeping.
$EnableReplaceDeletes = $true

# A delete blocked because the file is in use retries on this
# cadence for up to this long (the user's three-hour rule), and
# deletes at the first free moment. If the window expires with the
# file still in use, Convertarr gives up: the placement is flagged
# for manual handling, the original is kept, and it surfaces in
# the Needs Attention digest until resolved by hand - it never
# re-enters the retry window on its own. The encoder itself is
# never stopped by a blocked delete; only that one delete waits.
$DeleteRetryIntervalMinutes = 10
$DeleteRetryWindowHours     = 3

# Emby in-use check: before deleting, the script asks Emby for its
# active sessions and refuses to delete a file someone is watching
# (Emby does not lock files during playback, so the API check is
# the protection; the file-lock test runs too). Fill in an Emby API
# key (Emby dashboard -> Advanced -> API Keys). While the key is a
# FILL-IN placeholder the Emby check cannot run, and deletes wait -
# unless $AllowDeleteWithoutEmbyCheck is $true, in which case
# deletes rely on the file-lock test alone (a direct-play stream
# can slip between lock checks, so fill in the key).
$EmbyUrl        = "http://localhost:8096"
    $EmbyApiKey     = "FILL-IN: Emby API key"
$AllowDeleteWithoutEmbyCheck = $false

# SABnzbd active-job check: when configured, a delete waits while a
# matching download job is still active, so an original is never
# deleted for a download that has not finished (Direct Unpack can
# surface files early). Leave the key as FILL-IN to skip this check -
# Sonarr/Radarr import only after SABnzbd reports completion, and the
# file also passed stability, lock, encode, and verify checks before
# placement, so this is a belt-and-suspenders guard, not the only one.
$SabnzbdUrl     = "http://localhost:8080"
$SabnzbdApiKey  = "FILL-IN: SABnzbd API key"

# Ignore list. A JSON array of { "Path": "...", "Mode": "leave" }
# or { "Path": "...", "Mode": "convert" }. Path may be a file or a
# folder (a show folder covers every episode in it). "leave" = never
# touch matching files. "convert" = Convert Anyway & Ignore on Future
# Scans: files that would flag (foreign-tagged audio) or prompt
# (untagged audio) are converted keeping ALL audio, placed, and never
# flagged again. Example (One Piece, Japanese audio + English subs):
#   [ { "Path": "M:\\TV\\One Piece", "Mode": "convert" } ]
# A missing file means no ignore entries. the user edits the JSON; the
# v10 GUI gets buttons for this.
$IgnoreListFile = Join-Path $PSScriptRoot "ignore-list.json"

# v8 per-loop working state (reset every iteration in the main loop).
$script:BatchFlags       = @()    # flags collected this batch -> one flag alert email at batch end
$script:IgnoreEntries    = @()    # ignore-list.json, reloaded each loop
$script:SonarrSeriesCache = $null # GET /series result, one fetch per loop
$script:RadarrMovieCache  = $null # GET /movie result, one fetch per loop
$script:ProfileCache      = @{}   # "Sonarr:3" -> quality profile object
$script:EpisodeAirDateCache = @{} # episode id -> airDateUtc (per run; air dates never change)
$script:SonarrEpisodeListCache = @{} # series id -> episode list (per run; refreshed once on a match miss)

# Email notifications for flagged files. Leave $SmtpServer as the placeholder
# to disable email (flags still go in the log). Point these at your own SMTP server; confirm port/auth
# against your mail server's settings.
$SmtpServer  = "smtp.example.com"
$SmtpPort    = 587
$SmtpUseSsl  = $true
$SmtpUser    = "you@example.com"
    $SmtpPassword = "FILL-IN: SMTP password"
$EmailFrom   = "you@example.com"
$EmailTo     = "you@example.com"
# Idle email ("all jobs completed"): off by default - with the
# digest live it is noise. $false = never sent. The failure
# summary, flag alert, and daily digest are unaffected.
$NotifyOnIdle = $false
# Notification policy: (1) error emails as they happen (one summary
# per new failure, 24h re-send gate per placement - the unmonitor/
# replace failure summaries and placement-failure email, always
# on), (2) ONE daily Needs Attention digest at 06:15 listing
# everything that would appear in v10's Needs Attention panel:
# language decisions pending, below-gate placements, flagged
# files, unresolved errors, plus an arr audit section (see
# $ArrAuditInDigest) - one row per file, grouped by show/season;
# nothing needs attention = no email, (3) an immediate flag alert
# at batch end - one batch-coalesced email listing each newly
# flagged file and its reason, so a flag storm is still one email;
# flags also keep riding the daily digest until cleared, and
# (4) an immediate re-tag alert: when untagged-audio files newly
# need a Y/A/N/Q decision, one email goes out right away - at
# prompt spawn and at batch end for files that joined mid-batch -
# with a 24h re-send gate per file while it stays pending.
# Everything else retires behind the toggles below, defaulting
# OFF. (v10 production defaults for the immediate alerts will be
# OFF; the reference install keeps them ON.)
$NotifyNeedsAttentionDigest = $true
$AttentionHour   = 6     # daily Needs Attention digest time (06:15)
$AttentionMinute = 15
$NotifyFlagImmediate   = $true    # one email at batch end listing each newly flagged file + reason
$NotifyRetagImmediate  = $true    # immediate email when untagged-audio files need a Y/A/N/Q decision, 24h re-send gate per file (v10 production default OFF)
$NotifyDailyStatus     = $false   # the 07:00 converted/skipped/left counts email (retired; off by default)
$NotifyCompliantDigest = $false   # the 06:30 compliant-skips digest (retired; off by default)
$NotifyFlagDigest      = $false   # legacy alias - either toggle sends the batch flag email (see $NotifyFlagImmediate)
# Arr audit: inside the daily digest, Sonarr/Radarr are asked for
# downloaded-but-still-monitored movies/episodes and each is
# accounted for against Convertarr's state - below-gate holds and
# pending items are expected, gate-passed items the *arr shows
# monitored again are re-unmonitored on the spot (repair), and
# anything with no Convertarr record is listed for review.
# Compliant skips and pre-gate conversions (processed, but no
# placement ever recorded an unmonitor) are gate-checked from the
# *arr's own quality and repaired the same way. Sonarr items in
# unmonitored series are dormant (no re-download risk): reported
# on their own line, never unexplained, never forcing a send;
# gate-passed dormant episodes are still unmonitored (cleaned).
# A clean audit never forces the digest to send; findings do.
# $false = the digest without the audit section.
$ArrAuditInDigest = $true

# Recipe (rarely changed - matches the VidCoder "MP4" preset).
$VideoQuality    = 25      # RF25 constant quality
$VideoPreset     = "fast"  # x264 preset
$VideoProfile    = "main"  # x264 profile, matches the VidCoder preset
$AudioLanguage   = "eng"   # ISO 639-2 - keep ALL audio tracks in this language
$SubtitleLanguage = "eng"  # ISO 639-2 - keep ALL subtitle tracks in this language
# Dual-track surround: when the source has an English surround
# track (5.1+), keep it as a second audio track (AC3/EAC3
# passthrough, other surround encoded to AC3 5.1) behind the AAC
# stereo track, so a 5.1 room gets real surround instead of an AVR
# upmix of stereo. Going forward only - the existing AAC-only
# library stays compliant and is never re-encoded for this.
# $false = the AAC-only recipe (every English track to AAC
# mono/stereo). v10 turns this into a per-profile option; here it
# is one switch for the whole library.
$KeepSurroundTrack = $true

# =====================================================================
# END SETTINGS - nothing below here needs editing for normal use.
# =====================================================================

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# ---------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------
function Write-Log {
    param(
        [Parameter(Mandatory = $true)][string]$Message,
        [ValidateSet("INFO", "WARN", "ERROR")][string]$Level = "INFO"
    )
    $line = ("[{0:yyyy-MM-dd HH:mm:ss}] [{1}] {2}" -f (Get-Date), $Level, $Message)
    # Retry the append: a transient sharing violation (the GUI
    # tailing the log, an antivirus scan) must never swallow a
    # line - a missing PLACED line (Dec 7 live test) reads as a
    # missing placement. Three attempts, then give up quietly:
    # if the log itself is unwritable there is nowhere useful
    # left to report it.
    for ($attempt = 1; $attempt -le 3; $attempt++) {
        try {
            Add-Content -Path $LogFile -Value $line -Encoding UTF8 -ErrorAction Stop
            break
        } catch {
            if ($attempt -lt 3) { Start-Sleep -Milliseconds (50 * $attempt) }
        }
    }
    Write-Host $line
}

function Rotate-Log {
    try {
        if ((Test-Path $LogFile) -and ((Get-Item $LogFile).Length -gt ($LogMaxSizeMB * 1MB))) {
            $old = "$LogFile.old"
            if (Test-Path $old) { Remove-Item $old -Force }
            Rename-Item $LogFile $old -Force
        }
    } catch {
        # Non-fatal; keep going.
    }
}


# ---------------------------------------------------------------------
# Config - user settings and secrets live in config.json, not in
# this script. The settings block above is defaults only: it seeds
# config.json on first run and is ignored once config.json exists,
# so an update can replace this script without ever touching the user's
# settings. Secrets are DPAPI-encrypted (Windows per-user via
# ConvertTo/ConvertFrom-SecureString with no key): the ciphertext in
# config.json decrypts only for this Windows account on this machine.
# Secret VALUES are never logged - names and counts only.
# ---------------------------------------------------------------------
$ConfigFile = Join-Path $PSScriptRoot "config.json"
$script:ConfigSettingNames = @(
    "WatchFolders", "OutputFolder", "LocalTempFolder", "Mode",
    "LoopIntervalSeconds", "StartupDriveWaitMinutes", "StabilityMinutes",
    "MaxRetries", "HandBrakeTimeoutHours", "StallWatchdogMinutes", "DigestHour", "DigestMinute",
    "StatusHour", "StatusMinute", "BaselineLibraryOnFirstRun",
    "BaselineAgeDays", "EnableDecodeCheck", "DurationToleranceSeconds",
    "MinOutputSizeRatio", "MinOutputSizeMB", "MediaExtensions",
    "HandBrakeCLI", "FFprobe", "FFmpeg", "LogFile", "StateFile",
    "HandBrakeLog", "LogMaxSizeMB", "PendingReTagFile",
    "DeclinedReTagFile", "RetagDecisionsFile", "ReTagHelperLock",
    "ReTagHelperScript", "PromptWindowEnabled", "EnableArrUnmonitor", "SonarrUrl", "RadarrUrl",
    "ArrApiTimeoutSeconds", "RecentEpisodePriorityDays",
    "EnableReplaceDeletes", "DeleteRetryIntervalMinutes",
    "DeleteRetryWindowHours", "EmbyUrl", "AllowDeleteWithoutEmbyCheck",
    "SabnzbdUrl", "IgnoreListFile", "SmtpServer", "SmtpPort",
    "SmtpUseSsl", "SmtpUser", "EmailFrom", "EmailTo", "NotifyOnIdle",
    "NotifyNeedsAttentionDigest", "AttentionHour", "AttentionMinute",
    "NotifyFlagImmediate", "NotifyRetagImmediate", "NotifyDailyStatus",
    "NotifyCompliantDigest", "NotifyFlagDigest", "ArrAuditInDigest",
    "VideoQuality", "VideoPreset", "VideoProfile", "AudioLanguage",
    "SubtitleLanguage", "KeepSurroundTrack"
)
$script:ConfigSecretNames = @("SonarrApiKey", "RadarrApiKey", "EmbyApiKey", "SabnzbdApiKey", "SmtpPassword")
# Working-file settings are stored as leaf names (e.g. "state.json")
# and resolved against this script's folder, so the whole install
# folder can move without rewriting config. A rooted path in config
# is used as-is.
$script:ConfigLeafPathNames = @("LocalTempFolder", "LogFile", "StateFile", "HandBrakeLog", "PendingReTagFile", "DeclinedReTagFile", "RetagDecisionsFile", "ReTagHelperLock", "ReTagHelperScript", "IgnoreListFile")

function Protect-ConvertarrSecret {
    param([AllowEmptyString()][string]$Plain)
    if ([string]::IsNullOrEmpty($Plain)) { return "" }
    $secure = ConvertTo-SecureString $Plain -AsPlainText -Force
    return (ConvertFrom-SecureString $secure)
}

function Unprotect-ConvertarrSecret {
    param([AllowEmptyString()][string]$Cipher)
    if ([string]::IsNullOrEmpty($Cipher)) { return "" }
    $secure = ConvertTo-SecureString $Cipher
    return (New-Object System.Net.NetworkCredential("", $secure)).Password
}

function ConvertTo-ConfigLeafValue {
    param([string]$Value)
    if ([string]::IsNullOrEmpty($Value)) { return $Value }
    if ([System.IO.Path]::IsPathRooted($Value)) {
        $root = Split-Path $ConfigFile -Parent
        if ([string]::IsNullOrEmpty($root)) { $root = $PSScriptRoot }
        $dir = [System.IO.Path]::GetDirectoryName($Value)
        if ($dir -eq $root) { return [System.IO.Path]::GetFileName($Value) }
    }
    return $Value
}

function Resolve-ConfigLeafValue {
    param([string]$Value)
    if ([string]::IsNullOrEmpty($Value)) { return $Value }
    if ([System.IO.Path]::IsPathRooted($Value)) { return $Value }
    $root = Split-Path $ConfigFile -Parent
    if ([string]::IsNullOrEmpty($root)) { $root = $PSScriptRoot }
    return (Join-Path $root $Value)
}

function New-ConfigFromDefaults {
    $settings = [ordered]@{}
    foreach ($name in $script:ConfigSettingNames) {
        $v = Get-Variable -Name $name -Scope Script -ErrorAction SilentlyContinue
        if ($null -eq $v) { continue }
        $value = $v.Value
        if ($script:ConfigLeafPathNames -contains $name) {
            $value = ConvertTo-ConfigLeafValue -Value ([string]$value)
        }
        $settings[$name] = $value
    }
    $secrets = [ordered]@{}
    foreach ($name in $script:ConfigSecretNames) {
        $v = Get-Variable -Name $name -Scope Script -ErrorAction SilentlyContinue
        $plain = ""
        if ($null -ne $v) { $plain = [string]$v.Value }
        try {
            $secrets[$name] = Protect-ConvertarrSecret -Plain $plain
        } catch {
            Write-Log ("Could not encrypt secret {0} for config.json ({1}); storing empty - fill it in via the GUI/Config later." -f $name, $_.Exception.Message) "WARN"
            $secrets[$name] = ""
        }
    }
    return [pscustomobject][ordered]@{
        ConfigVersion = 1
        ModeMigration = "10.12.1"   # fresh configs are born with the current mode semantics
        Settings      = [pscustomobject]$settings
        Secrets       = [pscustomobject]$secrets
    }
}

function Save-ConvertarrConfig {
    param([Parameter(Mandatory = $true)]$Config)
    $tmp = "$ConfigFile.tmp.$PID.$([guid]::NewGuid().ToString('N'))"
    try {
        ($Config | ConvertTo-Json -Depth 6) | Set-Content -Path $tmp -Encoding UTF8 -ErrorAction Stop
        Move-Item -LiteralPath $tmp -Destination $ConfigFile -Force -ErrorAction Stop
    } finally {
        try { if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force } } catch { }
    }
}

# Schema migration hook. ConfigVersion 1 is the first schema; when a
# later release changes the shape, add its step here (copy values
# forward, bump the version) and Load-ConvertarrConfig backs the old
# file up before saving the migrated one.
function Migrate-Config {
    param([Parameter(Mandatory = $true)]$Config)
    $from = 1
    if ($null -ne $Config.PSObject.Properties['ConfigVersion']) {
        $from = [int]$Config.ConfigVersion
    }
    $script:ConfigMigratedFrom = $from
    $script:ConfigDirty = $false
    switch ($from) {
        1 { }
        default {
            Write-Log ("config.json ConfigVersion {0} is newer than this build understands (1); applying settings best-effort." -f $from) "WARN"
        }
    }
    # v9.0.13 mode redefinition (Dec 2026): Replace now
    # means full automation (the old Place chain), Place now means
    # manual cleanup, and the legacy immediate-delete Replace is
    # gone. Migrate the stored Mode ONCE, stamped at the config
    # top level so it can never re-run: old "Place" -> "Replace"
    # (behavior preserved exactly); old "Replace" -> "Replace"
    # (same word, new gated semantics - logged loudly); old
    # "Converted" stays. ConfigVersion stays 1.
    # Unified versioning: a config stamped by v9.0.13 or any
    # 10.x build is already migrated and must never re-run the
    # mode migration; new stamps carry the product version.
    $stamped = ($null -ne $Config.PSObject.Properties['ModeMigration']) -and
               ([string]$Config.ModeMigration -in @("v9.0.13", "10.1.0", "10.2.0", "10.3.0", "10.4.0", "10.5.0", "10.5.1", "10.6.0", "10.7.0", "10.8.0", "10.9.0", "10.10.0", "10.11.0", "10.12.0", "10.12.1"))
    if (-not $stamped -and $null -ne $Config.PSObject.Properties['Settings'] -and $null -ne $Config.Settings) {
        $modeProp = $Config.Settings.PSObject.Properties['Mode']
        $oldMode = if ($null -ne $modeProp) { [string]$modeProp.Value } else { "" }
        switch ($oldMode) {
            "Place" {
                $Config.Settings.Mode = "Replace"
                Write-Log "Mode migration (v9.0.13): config Mode 'Place' -> 'Replace'. Replace now means full automation (gate + language met = original deleted, monitor off) - exactly what Place did before. Place now means manual cleanup. Behavior is unchanged."
            }
            "Replace" {
                Write-Log "Mode migration (v9.0.13): config Mode was the LEGACY 'Replace' (immediate delete, no gate). That behavior is removed: 'Replace' now means full automation - originals are deleted only after the quality gate, verification, and in-use checks pass. No original will be deleted without the gate from now on." "WARN"
            }
            "Converted" {
                Write-Log "Mode migration (v9.0.13): config Mode 'Converted' is unchanged (full manual mode)."
            }
            default {
                Write-Log ("Mode migration (v9.0.13): config Mode '{0}' is not a known mode; leaving it for the startup mode check to reject." -f $oldMode) "WARN"
            }
        }
        if ($null -eq $Config.PSObject.Properties['ModeMigration']) {
            $Config | Add-Member -NotePropertyName ModeMigration -NotePropertyValue "10.12.1"
        } else {
            $Config.ModeMigration = "10.12.1"
        }
        $script:ConfigDirty = $true
    }
    return $Config
}

function Load-ConvertarrConfig {
    try {
        if (-not (Test-Path -LiteralPath $ConfigFile)) {
            $cfg = New-ConfigFromDefaults
            Save-ConvertarrConfig -Config $cfg
            Write-Log ("Created config.json from built-in defaults ({0} setting(s), {1} secret(s) encrypted). Settings now live in config.json; the script's settings block is defaults only." -f $script:ConfigSettingNames.Count, $script:ConfigSecretNames.Count)
            return
        }
        $raw = Get-Content -LiteralPath $ConfigFile -Raw -Encoding UTF8
        $cfg = $null
        try { $cfg = $raw | ConvertFrom-Json } catch { $cfg = $null }
        if ($null -eq $cfg) {
            $aside = "$ConfigFile.corrupt-" + (Get-Date -Format "yyyyMMdd-HHmmss")
            try { Move-Item -LiteralPath $ConfigFile -Destination $aside -Force } catch { }
            Write-Log ("config.json was unreadable; moved aside to {0} and recreated from defaults. Check your settings." -f $aside) "ERROR"
            $cfg = New-ConfigFromDefaults
            Save-ConvertarrConfig -Config $cfg
            return
        }
        $cfg = Migrate-Config -Config $cfg
        $versionChanged = ($null -ne $cfg.PSObject.Properties['ConfigVersion'] -and [int]$cfg.ConfigVersion -ne $script:ConfigMigratedFrom)
        if ($versionChanged -or $script:ConfigDirty) {
            $bak = "$ConfigFile.bak-v$script:ConfigMigratedFrom"
            try { Copy-Item -LiteralPath $ConfigFile -Destination $bak -Force } catch { }
            Save-ConvertarrConfig -Config $cfg
            if ($versionChanged) {
                Write-Log ("Migrated config.json from ConfigVersion {0} to {1} (backup: {2})." -f $script:ConfigMigratedFrom, [int]$cfg.ConfigVersion, $bak)
            } else {
                Write-Log ("Saved migrated config.json (backup: {0})." -f $bak)
            }
        }
        $appliedSettings = 0
        if ($null -ne $cfg.PSObject.Properties['Settings'] -and $null -ne $cfg.Settings) {
            foreach ($name in $script:ConfigSettingNames) {
                $prop = $cfg.Settings.PSObject.Properties[$name]
                if ($null -eq $prop) { continue }
                $value = $prop.Value
                if ($script:ConfigLeafPathNames -contains $name) {
                    $value = Resolve-ConfigLeafValue -Value ([string]$value)
                } elseif ($value -is [System.Array]) {
                    $value = @($value)
                }
                Set-Variable -Name $name -Value $value -Scope Script
                $appliedSettings++
            }
        }
        $appliedSecrets = @()
        if ($null -ne $cfg.PSObject.Properties['Secrets'] -and $null -ne $cfg.Secrets) {
            foreach ($name in $script:ConfigSecretNames) {
                $prop = $cfg.Secrets.PSObject.Properties[$name]
                if ($null -eq $prop) { continue }
                $cipher = [string]$prop.Value
                if ([string]::IsNullOrEmpty($cipher)) { continue }
                try {
                    $plain = Unprotect-ConvertarrSecret -Cipher $cipher
                    if (-not [string]::IsNullOrEmpty($plain)) {
                        Set-Variable -Name $name -Value $plain -Scope Script
                        $appliedSecrets += $name
                    }
                } catch {
                    Write-Log ("Secret {0} in config.json could not be decrypted for this account/machine; keeping the built-in placeholder. Re-enter it on this machine." -f $name) "WARN"
                }
            }
        }
        $version = 1
        if ($null -ne $cfg.PSObject.Properties['ConfigVersion']) { $version = [int]$cfg.ConfigVersion }
        Write-Log ("Loaded config.json (ConfigVersion {0}): {1} setting(s) applied; secret(s) applied: {2}." -f $version, $appliedSettings, $(if ($appliedSecrets.Count -gt 0) { $appliedSecrets -join ", " } else { "none" }))
    } catch {
        Write-Log ("config.json load failed ({0}); continuing with built-in defaults." -f $_.Exception.Message) "ERROR"
    }
}

Load-ConvertarrConfig

# Bundled tools (10.12.1): the Setup exe installs HandBrakeCLI,
# ffmpeg and ffprobe into the tools folder beside this script.
# A bare tool name in config ("HandBrakeCLI", "ffprobe",
# "ffmpeg") resolves to that folder first, so a fresh install
# encodes with no manual tool step; PATH stays the fallback,
# and a config value carrying a directory part is the user's
# explicit choice, used as-is.
function Resolve-ToolPath {
    param([string]$Value, [string]$Root = $PSScriptRoot)
    if ([string]::IsNullOrWhiteSpace($Value)) { return $Value }
    if ([System.IO.Path]::IsPathRooted($Value)) { return $Value }
    if ($Value.Contains("\") -or $Value.Contains("/")) { return $Value }
    $leaf = $Value
    if (-not $leaf.EndsWith(".exe", [System.StringComparison]::OrdinalIgnoreCase)) { $leaf = "$leaf.exe" }
    $bundled = Join-Path $Root (Join-Path "tools" $leaf)
    if (Test-Path -LiteralPath $bundled) { return $bundled }
    return $Value
}
$HandBrakeCLI = Resolve-ToolPath $HandBrakeCLI
$FFprobe      = Resolve-ToolPath $FFprobe
$FFmpeg       = Resolve-ToolPath $FFmpeg

# ---------------------------------------------------------------------
# State (processed / retries / flagged) - one JSON file.
# Keys are "FullPath|SizeBytes|LastWriteTimeUtcTicks" so a re-downloaded
# file with the same name still gets processed.
# ---------------------------------------------------------------------
function New-State {
    return @{
        Processed      = @()
        Retries        = @()
        Flagged        = @()
        CompliantSkips = @()
        Placements     = @()   # placed outputs + unmonitor bookkeeping
        RetagAlerts    = @()   # per-file re-tag alert stamps (Key + LastAlertAt) for the 24h re-send gate
        RetagDecisions = @()   # the user's Y/A re-tag decisions (Path + DecidedAt + Via) - untagged audio on a decided file converts as English
        RetagDecisionHistory = @()   # durable decision record (Path + SizeBytes + Via + DecidedAt) - survives placement pruning so a same-size re-grab honors the user's call without re-prompting (10.2.0)
        LastDigestDate = ""
        LastStatusSent = ""
        LastAttentionSent = ""   # last Needs Attention digest day
        AttentionResetPatch14 = ""   # 10.11.0 one-time Needs Attention reset stamp
    }
}

# Startup drive readiness: polls each watch folder until it
# answers, so the first scan never races a mapped drive that is
# still connecting after logon. Bounded: if a folder is still
# unreachable at the deadline, startup proceeds anyway and the main
# loop's hourly folder warnings take over - a dead share must never
# wedge the encoder. Returns $true when every folder answered.
function Wait-ForWatchFolders {
    param(
        [Parameter(Mandatory = $true)][string[]]$Folders,
        [int]$TimeoutMinutes = 10
    )
    $deadline = (Get-Date).AddMinutes($TimeoutMinutes)
    $pending = @($Folders)
    while ($pending.Count -gt 0) {
        $still = @()
        foreach ($f in $pending) {
            if (Test-Path -LiteralPath $f) {
                Write-Log "Watch folder ready: $f"
            } else {
                $still += $f
            }
        }
        $pending = $still
        if ($pending.Count -eq 0) { return $true }
        if ((Get-Date) -ge $deadline) {
            Write-Log ("Watch folder(s) still not reachable after $TimeoutMinutes minute(s): {0} - starting anyway; the loop keeps retrying." -f ($pending -join "; ")) "WARN"
            return $false
        }
        Write-Log ("Waiting for watch folder(s) to map: {0}" -f ($pending -join "; "))
        Start-Sleep -Seconds 5
    }
    return $true
}

function Load-State {
    if (-not (Test-Path $StateFile)) { return New-State }
    try {
        $json = Get-Content $StateFile -Raw -Encoding UTF8
        if ([string]::IsNullOrWhiteSpace($json)) { return New-State }
        $obj = $json | ConvertFrom-Json
        $state = New-State
        # Test for each field with PSObject.Properties[...] - a plain
        # $obj.Field access THROWS under Set-StrictMode when the field
        # is missing, so a state file from an older build would read as
        # corrupt and start fresh. Never use bare property access on a
        # loaded state object.
        if ($null -ne $obj.PSObject.Properties['Processed']) { $state.Processed = @($obj.Processed) }
        if ($null -ne $obj.PSObject.Properties['Retries'])   { $state.Retries   = @($obj.Retries) }
        if ($null -ne $obj.PSObject.Properties['Flagged'])   { $state.Flagged   = @($obj.Flagged) }
        if ($null -ne $obj.PSObject.Properties['CompliantSkips']) { $state.CompliantSkips = @($obj.CompliantSkips) }
        # Placements. An older state file has no Placements field -
        # the PSObject.Properties guard keeps the empty default.
        if ($null -ne $obj.PSObject.Properties['Placements']) { $state.Placements = @($obj.Placements) }
        # Re-tag alert stamps. An older state file has no RetagAlerts
        # field - the guard keeps the empty default, so pending files
        # alert once on the first scan.
        if ($null -ne $obj.PSObject.Properties['RetagAlerts']) { $state.RetagAlerts = @($obj.RetagAlerts) }
        # Re-tag decisions. An older state file has no RetagDecisions
        # field - the guard keeps the empty default.
        if ($null -ne $obj.PSObject.Properties['RetagDecisions']) { $state.RetagDecisions = @($obj.RetagDecisions) }
        # Re-tag decision history (10.2.0). Older state files lack
        # the field - the guard keeps the empty default.
        if ($null -ne $obj.PSObject.Properties['RetagDecisionHistory']) { $state.RetagDecisionHistory = @($obj.RetagDecisionHistory) }
        if ($null -ne $obj.PSObject.Properties['LastDigestDate']) { $state.LastDigestDate = [string]$obj.LastDigestDate }
        if ($null -ne $obj.PSObject.Properties['LastStatusSent']) { $state.LastStatusSent = [string]$obj.LastStatusSent }
        if ($null -ne $obj.PSObject.Properties['LastAttentionSent']) { $state.LastAttentionSent = [string]$obj.LastAttentionSent }
        if ($null -ne $obj.PSObject.Properties['AttentionResetPatch14']) { $state.AttentionResetPatch14 = [string]$obj.AttentionResetPatch14 }
        return $state
    } catch {
        Write-Log "State file is corrupt, starting fresh (old file kept as .bad): $_" "WARN"
        try { Copy-Item $StateFile "$StateFile.bad" -Force } catch { }
        return New-State
    }
}

function Invoke-AttentionResetPatch14 {
    # One-time Needs Attention reset (10.11.0):
    # clear the encoder-owned attention records - Flagged
    # entries, re-tag alert stamps, and the pending re-tag
    # list - so Needs Attention starts fresh. Nothing else
    # moves: Processed, Placements, Retries, decisions and
    # every media file stay exactly as they are, and the
    # next scan re-derives whatever still applies (flagged
    # files re-flag, untagged files re-ask). Returns the
    # number of records cleared; 0 when already stamped.
    param([Parameter(Mandatory = $true)]$State)
    if ([string]$State['AttentionResetPatch14'] -eq "10.11.0") { return 0 }
    $cleared = @($State.Flagged).Count + @($State.RetagAlerts).Count
    $State.Flagged = @()
    $State.RetagAlerts = @()
    try {
        if (Test-Path $PendingReTagFile) {
            $pendingText = Get-Content $PendingReTagFile -Raw -Encoding UTF8
            if (-not [string]::IsNullOrWhiteSpace($pendingText)) {
                try { $cleared += @($pendingText | ConvertFrom-Json).Count } catch { }
            }
            "[]" | Set-Content -Path $PendingReTagFile -Encoding UTF8
        }
    } catch {
        Write-Log "Patch 14 attention reset: could not clear the pending re-tag list ($PendingReTagFile): $_" "WARN"
    }
    $State['AttentionResetPatch14'] = "10.11.0"
    Write-Log ("Patch 14: Needs Attention reset - cleared {0} encoder attention record(s) (flagged entries, re-tag alerts, pending language questions). Files, placements and processed history untouched; the next scan re-derives whatever still applies." -f $cleared)
    return $cleared
}

function Save-State {
    param([Parameter(Mandatory = $true)]$State)
    # Atomic save that survives collisions (Dec 7 live test: "Cannot
    # create a file when that file already exists" when a fixed
    # "$StateFile.tmp" name raced a reader). Unique temp name per
    # save, then a retried move with backoff; the ERROR line is
    # written only after every retry is exhausted, so a transient
    # collision never reads as a lost save.
    $json = $State | ConvertTo-Json -Depth 6
    $tmp = "$StateFile.tmp.$PID.$([guid]::NewGuid().ToString('N'))"
    $lastError = $null
    for ($attempt = 1; $attempt -le 5; $attempt++) {
        try {
            $json | Set-Content -Path $tmp -Encoding UTF8 -ErrorAction Stop
            Move-Item -LiteralPath $tmp -Destination $StateFile -Force -ErrorAction Stop
            return
        } catch {
            $lastError = $_
            if ($attempt -lt 5) { Start-Sleep -Milliseconds (100 * $attempt) }
        }
    }
    try { if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force } } catch { }
    # State saving must never kill a run - log it and carry on.
    Write-Log "FAILED to save state file ($StateFile) after 5 attempts: $lastError" "ERROR"
}

# ---------------------------------------------------------------------
# Queue snapshot (10.1.0): queue.json beside state.json is the
# encoder's live queue, written at batch start and updated as each
# file completes (finished files are removed, the current file is
# marked Encoding). The v10 app's Up Next renders this snapshot
# minus the file encoding right now, so the GUI mirrors the real
# queue instead of re-deriving it from a folder walk (Dec 7 live
# defect: Up Next read empty while nine decided files queued).
# Snapshot writes are atomic (unique temp + move) and never break
# the batch: a failed write logs one WARN and encoding continues.
# ---------------------------------------------------------------------
$script:QueueSnapshotEntries = @()
$script:QueueSnapshotBatchStartedAt = ""

function Get-QueueFilePath {
    $dir = Split-Path -Parent $StateFile
    if ([string]::IsNullOrWhiteSpace($dir)) { $dir = $PSScriptRoot }
    return (Join-Path $dir "queue.json")
}

function Write-QueueSnapshot {
    param(
        [array]$Entries = @(),
        [string]$BatchStartedAt = ""
    )
    try {
        $entryList = @($Entries)
        $payload = [pscustomobject][ordered]@{
            UpdatedAt      = (Get-Date).ToUniversalTime().ToString("o")
            BatchStartedAt = $BatchStartedAt
            Count          = $entryList.Count
            DecidedCount   = @($entryList | Where-Object { (Get-JsonProperty $_ 'Decided') -eq $true }).Count
            Entries        = $entryList
        }
        $queueFile = Get-QueueFilePath
        $tmp = "$queueFile.tmp.$PID.$([guid]::NewGuid().ToString('N'))"
        try {
            ($payload | ConvertTo-Json -Depth 5) | Set-Content -Path $tmp -Encoding UTF8 -ErrorAction Stop
            Move-Item -LiteralPath $tmp -Destination $queueFile -Force -ErrorAction Stop
        } finally {
            try { if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force } } catch { }
        }
    } catch {
        Write-Log "Queue snapshot write failed: $_" "WARN"
    }
}

function New-QueueSnapshotEntries {
    param(
        [Parameter(Mandatory = $true)][AllowEmptyCollection()]$Batch,
        [Parameter(Mandatory = $true)]$State
    )
    $decided = @{}
    foreach ($d in @($State.RetagDecisions)) {
        $p = [string](Get-JsonProperty $d 'Path')
        if (-not [string]::IsNullOrWhiteSpace($p)) { $decided[$p.ToLowerInvariant()] = $true }
    }
    # Durable history (10.2.0): a re-queued file whose size still
    # matches the user's recorded decision converts as decided, so
    # the snapshot marks it decided too.
    $historySizes = @{}
    foreach ($h in @($State.RetagDecisionHistory)) {
        $hp = [string](Get-JsonProperty $h 'Path')
        $hs = Get-JsonProperty $h 'SizeBytes'
        if (-not [string]::IsNullOrWhiteSpace($hp) -and $null -ne $hs) { $historySizes[$hp.ToLowerInvariant()] = [int64]$hs }
    }
    $entries = @()
    foreach ($candidate in @($Batch)) {
        $path = [string]$candidate.File.FullName
        $priority = $false
        if ($candidate -is [System.Collections.IDictionary] -and $candidate.ContainsKey('QueuePriority')) {
            $priority = [bool]$candidate['QueuePriority']
        }
        $isDecided = $decided.ContainsKey($path.ToLowerInvariant()) -or
            ($historySizes.ContainsKey($path.ToLowerInvariant()) -and $historySizes[$path.ToLowerInvariant()] -eq [int64]$candidate.File.Length)
        $entries += [pscustomobject][ordered]@{
            Path      = $path
            Name      = [string]$candidate.File.Name
            SizeBytes = [int64]$candidate.File.Length
            Tier      = if ($priority) { "Priority" } else { "Standard" }
            Decided   = $isDecided
            Status    = "Queued"
        }
    }
    # Decision-recorded files the batch does not carry this scan
    # (10.3.0): a live re-tag decision means the file is queued
    # for conversion, but this scan may have excluded it (locked,
    # still settling, or a pending entry not yet merged away).
    # The snapshot - and its Count - must include it: the app's
    # Up Next mirrors this snapshot. Guards mirror the app's own
    # filters: the file must exist and carry no processed or
    # flagged record (a decided file already converted keeps its
    # decision until the original goes away, and must not
    # reappear as queued).
    $inBatch = @{}
    foreach ($e in @($entries)) { $inBatch[([string]$e.Path).ToLowerInvariant()] = $true }
    $processedPaths = @{}
    foreach ($pe in @($State.Processed)) {
        $pp = [string](Get-JsonProperty $pe 'Path')
        if (-not [string]::IsNullOrWhiteSpace($pp)) { $processedPaths[$pp.ToLowerInvariant()] = $true }
    }
    $flaggedPaths = @{}
    foreach ($fe in @($State.Flagged)) {
        $fp = [string](Get-JsonProperty $fe 'Path')
        if (-not [string]::IsNullOrWhiteSpace($fp)) { $flaggedPaths[$fp.ToLowerInvariant()] = $true }
    }
    foreach ($d in @($State.RetagDecisions)) {
        $dp = [string](Get-JsonProperty $d 'Path')
        if ([string]::IsNullOrWhiteSpace($dp)) { continue }
        $dk = $dp.ToLowerInvariant()
        if ($inBatch.ContainsKey($dk) -or $processedPaths.ContainsKey($dk) -or $flaggedPaths.ContainsKey($dk)) { continue }
        $df = $null
        try { $df = Get-Item -LiteralPath $dp -ErrorAction Stop } catch { continue }
        $entries += [pscustomobject][ordered]@{
            Path      = $dp
            Name      = [string]$df.Name
            SizeBytes = [int64]$df.Length
            Tier      = "Standard"
            Decided   = $true
            Status    = "Queued"
        }
        $inBatch[$dk] = $true
    }
    return $entries
}

function Set-QueueSnapshotStatus {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][ValidateSet("Queued", "Encoding", "Done")][string]$Status
    )
    if ($Status -eq "Done") {
        $script:QueueSnapshotEntries = @($script:QueueSnapshotEntries | Where-Object {
            -not [string]::Equals([string]$_.Path, $Path, [System.StringComparison]::OrdinalIgnoreCase)
        })
    } else {
        foreach ($entry in @($script:QueueSnapshotEntries)) {
            if ([string]::Equals([string]$entry.Path, $Path, [System.StringComparison]::OrdinalIgnoreCase)) {
                $entry.Status = $Status
            }
        }
    }
    Write-QueueSnapshot -Entries $script:QueueSnapshotEntries -BatchStartedAt $script:QueueSnapshotBatchStartedAt
}

# ---------------------------------------------------------------------
# Now-Encoding progress (10.3.0): encoding-progress.json beside
# state.json is the encoder's live encode state, written at encode
# start (0%), updated on the 5s HandBrake poll (percent, fps, ETA),
# and set Idle when the encode ends and at startup. The v10 app's
# Now Encoding card renders this file instead of scraping the log
# tail. Writes are atomic (unique temp + move, the queue-snapshot
# pattern) and best-effort: a failed write warns once per encode
# and never fails the encode.
# ---------------------------------------------------------------------
$script:EncodingProgressWarned = $false

function Get-EncodingProgressFilePath {
    $dir = Split-Path -Parent $StateFile
    if ([string]::IsNullOrWhiteSpace($dir)) { $dir = $PSScriptRoot }
    return (Join-Path $dir "encoding-progress.json")
}

function Write-EncodingProgress {
    param(
        [string]$Path = "",
        $Percent = $null,
        $Fps = $null,
        $EtaSeconds = $null,
        [string]$StartedAt = "",
        [string]$State = "Encoding",
        # 10.10.0: Heartbeat marks a write that carries no new
        # percent (reporting alive, percent unchanged);
        # LastProgressUtc is when the percent last advanced.
        # Together they let the card tell "encoding, percent
        # pending" from "reporting dead".
        [bool]$Heartbeat = $false,
        [string]$LastProgressUtc = "",
        [string]$Transport = "encoder"
    )
    try {
        # Local names must differ from the parameter names beyond
        # case - PowerShell variables are case-insensitive, so a
        # $fps local would null the $Fps parameter.
        $pctValue = $null
        if ($null -ne $Percent) { $pctValue = [Math]::Round([double]$Percent, 2) }
        $fpsValue = $null
        if ($null -ne $Fps) { $fpsValue = [Math]::Round([double]$Fps, 2) }
        $etaValue = $null
        if ($null -ne $EtaSeconds) { $etaValue = [int]$EtaSeconds }
        $updatedAtValue = (Get-Date).ToUniversalTime().ToString("o")
        $payload = [pscustomobject][ordered]@{
            State      = $State
            Path       = $Path
            Name       = if ([string]::IsNullOrWhiteSpace($Path)) { "" } else { [System.IO.Path]::GetFileName($Path) }
            Percent    = $pctValue
            Fps        = $fpsValue
            EtaSeconds = $etaValue
            StartedAt  = $StartedAt
            UpdatedAt  = $updatedAtValue
            Heartbeat  = [bool]$Heartbeat
            LastProgressUtc = if ([string]::IsNullOrWhiteSpace($LastProgressUtc)) { $updatedAtValue } else { $LastProgressUtc }
            Transport  = $Transport
        }
        $progressFile = Get-EncodingProgressFilePath
        $tmp = "$progressFile.tmp.$PID.$([guid]::NewGuid().ToString('N'))"
        try {
            ($payload | ConvertTo-Json -Depth 5) | Set-Content -Path $tmp -Encoding UTF8 -ErrorAction Stop
            Move-Item -LiteralPath $tmp -Destination $progressFile -Force -ErrorAction Stop
        } finally {
            try { if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force } } catch { }
        }
    } catch {
        if (-not $script:EncodingProgressWarned) {
            $script:EncodingProgressWarned = $true
            Write-Log "Encoding progress write failed (the encode continues): $_" "WARN"
        }
    }
}

function Clear-EncodingProgress {
    # Idle state, not a deleted file: the app can tell "encoder
    # idle" (fresh Idle stamp) from "encoder gone" (stale file).
    Write-EncodingProgress -State "Idle"
}

# The file whose chain is in its post-encode phases right now
# (10.5.0). Invoke-HandBrakeEncode stamps these; the decode
# check refreshes the Decoding heartbeat from them.
$script:CurrentEncodePath = ""
$script:CurrentEncodeStartedAt = ""

function Write-DecodingProgress {
    # Post-encode phases (decode check, placement) are live
    # work on the same file: the progress file says Decoding at
    # 100%, never Idle, until the batch loop clears it after
    # the file settles (Dec 8 defect: the card read Idle
    # through the decode check).
    if ([string]::IsNullOrWhiteSpace($script:CurrentEncodePath)) { return }
    Write-EncodingProgress -Path $script:CurrentEncodePath -Percent 100 -StartedAt $script:CurrentEncodeStartedAt -State "Decoding"
}

# ---------------------------------------------------------------------
# Pause control (10.4.0): encoder-pause.json beside state.json is
# the app's pause switch: {"Paused": true|false, "RequestedAt": iso}.
# The encoder is the only actor on it - it suspends the HandBrake
# process tree in place (NtSuspendProcess on Windows; SIGSTOP on
# Unix for the test harness), freezes the encode at its current
# percent, and resumes the same process on clear. The encoder
# never restarts for a resume (Dec 7 defect: Resume restarted the
# encoder and discarded an in-flight encode at ~48%).
# ---------------------------------------------------------------------
$script:SuspendTypeLoaded = $false
$script:PauseHoldLogged = $false

function Get-PauseControlFilePath {
    $dir = Split-Path -Parent $StateFile
    if ([string]::IsNullOrWhiteSpace($dir)) { $dir = $PSScriptRoot }
    return (Join-Path $dir "encoder-pause.json")
}

function Test-PauseRequested {
    try {
        $path = Get-PauseControlFilePath
        if (-not (Test-Path -LiteralPath $path)) { return $false }
        $raw = [System.IO.File]::ReadAllText($path)
        if ([string]::IsNullOrWhiteSpace($raw)) { return $false }
        $obj = $raw | ConvertFrom-Json
        return ((Get-JsonProperty $obj 'Paused') -eq $true)
    } catch {
        return $false
    }
}

function Initialize-SuspendType {
    if ($script:SuspendTypeLoaded) { return $true }
    if ($env:OS -ne "Windows_NT") { return $false }
    try {
        Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class ConvertarrSuspend {
    [DllImport("ntdll.dll")]
    public static extern int NtSuspendProcess(IntPtr processHandle);
    [DllImport("ntdll.dll")]
    public static extern int NtResumeProcess(IntPtr processHandle);
    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern IntPtr OpenProcess(uint access, bool inherit, int pid);
    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool CloseHandle(IntPtr handle);
}
"@ -ErrorAction Stop
        $script:SuspendTypeLoaded = $true
        return $true
    } catch {
        Write-Log "Pause: suspend API unavailable (pause will hold between files only): $_" "WARN"
        return $false
    }
}

function Get-ProcessTreeIds {
    param([Parameter(Mandatory = $true)][int]$RootPid)
    $ids = @($RootPid)
    try {
        if ($env:OS -eq "Windows_NT") {
            $children = @(Get-CimInstance Win32_Process -Filter "ParentProcessId = $RootPid" -ErrorAction Stop)
            foreach ($child in $children) {
                $ids += @(Get-ProcessTreeIds -RootPid ([int]$child.ProcessId))
            }
        } else {
            $kids = @(& /usr/bin/pgrep -P $RootPid 2>$null)
            foreach ($kid in $kids) {
                $kidPid = 0
                if ([int]::TryParse([string]$kid, [ref]$kidPid)) {
                    $ids += @(Get-ProcessTreeIds -RootPid $kidPid)
                }
            }
        }
    } catch { }
    return $ids
}

function Suspend-ProcessTree {
    param([Parameter(Mandatory = $true)][int]$RootPid)
    $ok = $true
    foreach ($pidToSuspend in @(Get-ProcessTreeIds -RootPid $RootPid)) {
        try {
            if ($env:OS -eq "Windows_NT") {
                if (-not (Initialize-SuspendType)) { return $false }
                # PROCESS_SUSPEND_RESUME (0x0800) | PROCESS_QUERY_INFORMATION (0x0400)
                $handle = [ConvertarrSuspend]::OpenProcess(0x0C00, $false, $pidToSuspend)
                if ($handle -eq [IntPtr]::Zero) { $ok = $false; continue }
                try {
                    $status = [ConvertarrSuspend]::NtSuspendProcess($handle)
                    if ($status -ne 0) { $ok = $false }
                } finally {
                    [void][ConvertarrSuspend]::CloseHandle($handle)
                }
            } else {
                & /bin/kill -STOP $pidToSuspend 2>$null
                if ($LASTEXITCODE -ne 0) { $ok = $false }
            }
        } catch { $ok = $false }
    }
    return $ok
}

function Resume-ProcessTree {
    param([Parameter(Mandatory = $true)][int]$RootPid)
    $ok = $true
    foreach ($pidToResume in @(Get-ProcessTreeIds -RootPid $RootPid)) {
        try {
            if ($env:OS -eq "Windows_NT") {
                if (-not (Initialize-SuspendType)) { return $false }
                $handle = [ConvertarrSuspend]::OpenProcess(0x0C00, $false, $pidToResume)
                if ($handle -eq [IntPtr]::Zero) { $ok = $false; continue }
                try {
                    $status = [ConvertarrSuspend]::NtResumeProcess($handle)
                    if ($status -ne 0) { $ok = $false }
                } finally {
                    [void][ConvertarrSuspend]::CloseHandle($handle)
                }
            } else {
                & /bin/kill -CONT $pidToResume 2>$null
                if ($LASTEXITCODE -ne 0) { $ok = $false }
            }
        } catch { $ok = $false }
    }
    return $ok
}

function Wait-WhilePaused {
    param([string]$Context = "work")
    if (-not (Test-PauseRequested)) {
        if ($script:PauseHoldLogged) {
            $script:PauseHoldLogged = $false
            Write-Log ("Resumed: continuing ({0})." -f $Context)
        }
        return
    }
    if (-not $script:PauseHoldLogged) {
        $script:PauseHoldLogged = $true
        Write-Log ("Paused: holding ({0}). Resume from Convertarr to continue; nothing is lost." -f $Context)
    }
    while (Test-PauseRequested) {
        Start-Sleep -Seconds 2
    }
    $script:PauseHoldLogged = $false
    Write-Log ("Resumed: continuing ({0})." -f $Context)
}

# ---------------------------------------------------------------------
# Scan during processing (10.4.0): the join scan. $script:JoinContext
# is set by the batch loop before each file (state + key sets + the
# paths already queued or encoding). Invoke-JoinScan discovers new
# arrivals, applies the same eligibility gates as Get-EligibleFiles,
# and appends survivors to $script:PendingJoins; the batch loop
# drains them into the live queue between files. The queue
# snapshot gains the join at discovery time so Up Next shows it
# within ~2 minutes of import, not at batch end (Wick Is Pain,
# Dec 7). Fast path: Sonarr/Radarr import history since the last
# join scan. Fallback: a full Get-EligibleFiles walk when the API
# path is unavailable or every 15 minutes of batch time.
# ---------------------------------------------------------------------
$script:PendingJoins = @()
$script:JoinContext = $null
$script:LastJoinScanUtc = [datetime]::MinValue
$script:LastFullJoinWalkUtc = [datetime]::MinValue

function Test-JoinCandidateEligible {
    param(
        [Parameter(Mandatory = $true)][System.IO.FileInfo]$File,
        [Parameter(Mandatory = $true)]$Context
    )
    if ($MediaExtensions -notcontains $File.Extension.ToLowerInvariant()) { return $null }
    if ($File.Name -like "*sample*") { return $null }
    $outputRoot = $null
    if (-not $OutputFolder.StartsWith("FILL-IN")) { $outputRoot = $OutputFolder.TrimEnd("\") }
    if ($null -ne $outputRoot -and $File.FullName.StartsWith($outputRoot, [System.StringComparison]::OrdinalIgnoreCase)) { return $null }
    $key = Get-FileKey -File $File
    if ($Context.ProcessedKeys.ContainsKey($key)) { return $null }
    if ($Context.FlaggedKeys.ContainsKey($key)) { return $null }
    if ($Context.PendingKeys.ContainsKey($key)) { return $null }
    if ($Context.RetryCounts.ContainsKey($key) -and $Context.RetryCounts[$key] -ge $MaxRetries) { return $null }
    if (Test-TrustedOutputExcluded -State $Context.State -File $File) { return $null }
    if (-not (Test-FileStable -File $File)) { return $null }
    if (Test-FileLocked -Path $File.FullName) { return $null }
    $watchFolder = ""
    foreach ($folder in $WatchFolders) {
        if ($folder.StartsWith("FILL-IN")) { continue }
        $root = $folder.TrimEnd("\")
        if ($File.FullName.StartsWith($root + "\", [System.StringComparison]::OrdinalIgnoreCase)) { $watchFolder = $root; break }
    }
    if ([string]::IsNullOrWhiteSpace($watchFolder)) { return $null }
    return @{ File = $File; WatchFolder = $watchFolder; Key = $key }
}

function Get-RecentArrImportPaths {
    param([Parameter(Mandatory = $true)][datetime]$SinceUtc)
    $paths = @()
    $anyOk = $false
    foreach ($kind in @("Sonarr", "Radarr")) {
        if (-not (Test-ArrConfigured -Kind $kind)) { continue }
        $r = Invoke-ArrApi -Kind $kind -Method Get -Path "/api/v3/history?page=1&pageSize=100&sortKey=date&sortDirection=descending&eventType=3"
        if (-not $r.Ok) { continue }
        $anyOk = $true
        $records = @(Get-JsonProperty $r.Data 'records')
        foreach ($rec in $records) {
            $data = Get-JsonProperty $rec 'data'
            $imported = [string](Get-JsonProperty $data 'importedPath')
            if ([string]::IsNullOrWhiteSpace($imported)) { continue }
            $dateInfo = ConvertTo-DateOrNull -Text ([string](Get-JsonProperty $rec 'date'))
            if ($null -ne $dateInfo) {
                $dateUtc = $dateInfo
                if ($dateInfo.Kind -eq [DateTimeKind]::Local) { $dateUtc = $dateInfo.ToUniversalTime() }
                if ($dateUtc -lt $SinceUtc.AddMinutes(-10)) { continue }
            }
            $paths += $imported
        }
    }
    return @{ Paths = @($paths | Select-Object -Unique); Ok = $anyOk }
}

function Add-JoinToSnapshot {
    param([Parameter(Mandatory = $true)]$Candidate)
    $path = [string]$Candidate.File.FullName
    foreach ($entry in @($script:QueueSnapshotEntries)) {
        if ([string]::Equals([string]$entry.Path, $path, [System.StringComparison]::OrdinalIgnoreCase)) { return }
    }
    $priority = $false
    if ($Candidate -is [System.Collections.IDictionary] -and $Candidate.ContainsKey('QueuePriority')) {
        $priority = [bool]$Candidate['QueuePriority']
    }
    $script:QueueSnapshotEntries += [pscustomobject][ordered]@{
        Path      = $path
        Name      = [string]$Candidate.File.Name
        SizeBytes = [int64]$Candidate.File.Length
        Tier      = if ($priority) { "Priority" } else { "Standard" }
        Decided   = $false
        Status    = "Queued"
    }
    # Tier order in the snapshot: Encoding first (it is not "next"
    # but anchors the list), then Priority queued, then Standard
    # queued; stable within a tier.
    $encoding = @($script:QueueSnapshotEntries | Where-Object { $_.Status -eq "Encoding" })
    $prio = @($script:QueueSnapshotEntries | Where-Object { $_.Status -ne "Encoding" -and $_.Tier -eq "Priority" })
    $std = @($script:QueueSnapshotEntries | Where-Object { $_.Status -ne "Encoding" -and $_.Tier -ne "Priority" })
    $script:QueueSnapshotEntries = @($encoding + $prio + $std)
    Write-QueueSnapshot -Entries $script:QueueSnapshotEntries -BatchStartedAt $script:QueueSnapshotBatchStartedAt
}

function Invoke-JoinScan {
    param([string]$Reason = "poll")
    $ctx = $script:JoinContext
    if ($null -eq $ctx) { return 0 }
    $nowUtc = (Get-Date).ToUniversalTime()
    $queuedPaths = @{}
    foreach ($p in @($ctx.QueuedPaths)) { $queuedPaths[([string]$p).ToLowerInvariant()] = $true }
    foreach ($j in @($script:PendingJoins)) { $queuedPaths[([string]$j.File.FullName).ToLowerInvariant()] = $true }
    $discovered = @()
    $fast = Get-RecentArrImportPaths -SinceUtc $script:LastJoinScanUtc
    if ($fast.Ok) {
        foreach ($path in @($fast.Paths)) {
            if ($queuedPaths.ContainsKey($path.ToLowerInvariant())) { continue }
            $file = $null
            try { $file = Get-Item -LiteralPath $path -ErrorAction Stop } catch { continue }
            if ($file -isnot [System.IO.FileInfo]) { continue }
            $candidate = Test-JoinCandidateEligible -File $file -Context $ctx
            if ($null -ne $candidate) { $discovered += $candidate }
        }
    }
    $fullWalkDue = (-not $fast.Ok) -or (($nowUtc - $script:LastFullJoinWalkUtc).TotalMinutes -ge 15)
    if ($fullWalkDue) {
        $script:LastFullJoinWalkUtc = $nowUtc
        try {
            $walked = @(Get-EligibleFiles -State $ctx.State -ProcessedKeys $ctx.ProcessedKeys -FlaggedKeys $ctx.FlaggedKeys -RetryCounts $ctx.RetryCounts -PendingKeys $ctx.PendingKeys -WalkDeadlineSeconds 120)
            foreach ($candidate in $walked) {
                if ($queuedPaths.ContainsKey(([string]$candidate.File.FullName).ToLowerInvariant())) { continue }
                $discovered += $candidate
            }
        } catch {
            Write-Log "Join scan full walk failed: $_" "WARN"
        }
    }
    $script:LastJoinScanUtc = $nowUtc
    if ($discovered.Count -eq 0) { return 0 }
    $discovered = @(Sort-QueueByRecentPriority -Candidates $discovered)
    $added = 0
    foreach ($candidate in $discovered) {
        $pathKey = ([string]$candidate.File.FullName).ToLowerInvariant()
        if ($queuedPaths.ContainsKey($pathKey)) { continue }
        $queuedPaths[$pathKey] = $true
        $script:PendingJoins += $candidate
        Add-JoinToSnapshot -Candidate $candidate
        Write-Log ("Joined queue (mid-batch scan): {0}" -f $candidate.File.Name)
        $added++
    }
    if ($added -gt 0) {
        Write-Log ("Join scan ({0}): {1} file(s) joined the queue." -f $Reason, $added)
    }
    return $added
}

# ---------------------------------------------------------------------
# Compliance requeue funnel (10.4.0): requeue-requests.json beside
# state.json carries app-written compliance fixes:
# [{"Path": "...", "RequestedAt": iso, "Reason": "..."}]. Merging
# invalidates the path's processed/retry records, stamps any
# placement for it RequeuedAt + Superseded (the output-missing
# pattern), clears the request file, and - when a batch is running
# - offers the file to the join queue immediately. A requeue
# deletes nothing; the re-conversion replaces through the normal
# verified chain.
# ---------------------------------------------------------------------
function Get-RequeueRequestsFilePath {
    $dir = Split-Path -Parent $StateFile
    if ([string]::IsNullOrWhiteSpace($dir)) { $dir = $PSScriptRoot }
    return (Join-Path $dir "requeue-requests.json")
}

function Merge-RequeueRequests {
    param([Parameter(Mandatory = $true)]$State)
    $path = Get-RequeueRequestsFilePath
    if (-not (Test-Path -LiteralPath $path)) { return 0 }
    $requests = @()
    try {
        $raw = [System.IO.File]::ReadAllText($path)
        if ([string]::IsNullOrWhiteSpace($raw)) { return 0 }
        $parsed = $raw | ConvertFrom-Json
        $requests = @($parsed)
    } catch {
        Write-Log "Requeue requests unreadable (left in place): $_" "WARN"
        return 0
    }
    if ($requests.Count -eq 0) { return 0 }
    $changed = 0
    foreach ($req in $requests) {
        $target = [string](Get-JsonProperty $req 'Path')
        if ([string]::IsNullOrWhiteSpace($target)) { continue }
        $reason = [string](Get-JsonProperty $req 'Reason')
        $State.Processed = @($State.Processed | Where-Object { -not [string]::Equals([string](Get-JsonProperty $_ 'Path'), $target, [System.StringComparison]::OrdinalIgnoreCase) })
        $State.Retries = @($State.Retries | Where-Object { -not [string]::Equals([string](Get-JsonProperty $_ 'Path'), $target, [System.StringComparison]::OrdinalIgnoreCase) })
        # 10.9.0: a requeue means "judge this file fresh", so a
        # flag on it clears too - the stall flag's Retry encode
        # action rides this funnel, and a flagged key would
        # otherwise exclude the file from every future batch.
        $State.Flagged = @($State.Flagged | Where-Object { -not [string]::Equals([string](Get-JsonProperty $_ 'Path'), $target, [System.StringComparison]::OrdinalIgnoreCase) })
        foreach ($p in @($State.Placements)) {
            $output = [string](Get-PlacementField -Placement $p -Name 'OutputPath' -Default '')
            $original = [string](Get-PlacementField -Placement $p -Name 'OriginalPath' -Default '')
            if ([string]::Equals($output, $target, [System.StringComparison]::OrdinalIgnoreCase) -or
                [string]::Equals($original, $target, [System.StringComparison]::OrdinalIgnoreCase)) {
                Set-PlacementField -Placement $p -Name 'RequeuedAt' -Value (Get-Date).ToString("o")
                $rs = [string](Get-PlacementField -Placement $p -Name 'ReplaceStatus' -Default 'Pending')
                if ($rs -notin @('Deleted', 'Done', 'ReplacedInPlace')) {
                    Set-PlacementField -Placement $p -Name 'ReplaceStatus' -Value 'Superseded'
                }
            }
        }
        Write-Log ("Re-queued (compliance fix): {0}{1}" -f $target, $(if ([string]::IsNullOrWhiteSpace($reason)) { "" } else { " - $reason" }))
        $changed++
        # Offer it to the live queue right away when a batch runs.
        $ctx = $script:JoinContext
        if ($null -ne $ctx) {
            try {
                $file = Get-Item -LiteralPath $target -ErrorAction Stop
                $freshCtx = @{
                    State = $State
                    ProcessedKeys = (Get-StateKeySet -Entries $State.Processed)
                    FlaggedKeys = (Get-StateKeySet -Entries $State.Flagged)
                    RetryCounts = (Get-RetryCounts -Entries $State.Retries)
                    PendingKeys = $ctx.PendingKeys
                    QueuedPaths = $ctx.QueuedPaths
                }
                $candidate = Test-JoinCandidateEligible -File $file -Context $freshCtx
                if ($null -ne $candidate) {
                    $already = $false
                    foreach ($j in @($script:PendingJoins)) {
                        if ([string]::Equals([string]$j.File.FullName, $target, [System.StringComparison]::OrdinalIgnoreCase)) { $already = $true }
                    }
                    if (-not $already) {
                        $script:PendingJoins += $candidate
                        Add-JoinToSnapshot -Candidate $candidate
                    }
                }
            } catch { }
        }
    }
    try {
        "[]" | Set-Content -Path $path -Encoding UTF8 -ErrorAction Stop
    } catch {
        Write-Log "Requeue requests merged but the request file could not be cleared: $_" "WARN"
    }
    return $changed
}

function Get-FileKey {
    param([Parameter(Mandatory = $true)][System.IO.FileInfo]$File)
    return ("{0}|{1}|{2}" -f $File.FullName, $File.Length, $File.LastWriteTimeUtc.Ticks)
}

# The placement race guard's decision. Returns
# @{ Current = $bool; EffectiveKey = <key to record the original
# under> }. Current when the file's key is unchanged, or when only
# the timestamp moved (same byte size) AND a fresh probe still
# matches the encode input's duration, video codec, and
# audio-track count - the re-tag/Sonarr re-stamp case. A real
# proper/repack changes size and is never current. Any doubt
# (probe failure, missing duration) is not current: discard and
# convert the new file next scan.
function Test-OriginalStillCurrent {
    param(
        [Parameter(Mandatory = $true)][string]$CandidateKey,
        [Parameter(Mandatory = $true)][System.IO.FileInfo]$FileAtScan,
        [Parameter(Mandatory = $true)]$SourceInfo
    )
    try {
        $nowFile = Get-Item -LiteralPath $FileAtScan.FullName -ErrorAction Stop
    } catch {
        return @{ Current = $false; EffectiveKey = $CandidateKey }
    }
    $nowKey = Get-FileKey -File $nowFile
    if ($nowKey -eq $CandidateKey) {
        return @{ Current = $true; EffectiveKey = $nowKey }
    }
    if ($nowFile.Length -ne $FileAtScan.Length) {
        return @{ Current = $false; EffectiveKey = $CandidateKey }
    }
    $nowInfo = Get-MediaInfo -Path $FileAtScan.FullName
    if (($null -ne $nowInfo) -and $nowInfo.HasVideo -and
        ($nowInfo.VideoCodec -eq $SourceInfo.VideoCodec) -and
        (@($nowInfo.AudioTracks).Count -eq @($SourceInfo.AudioTracks).Count) -and
        ($null -ne $nowInfo.DurationSeconds) -and ($null -ne $SourceInfo.DurationSeconds) -and
        ([Math]::Abs($nowInfo.DurationSeconds - $SourceInfo.DurationSeconds) -le $DurationToleranceSeconds)) {
        return @{ Current = $true; EffectiveKey = $nowKey }
    }
    return @{ Current = $false; EffectiveKey = $CandidateKey }
}

function Get-StateKeySet {
    param([Parameter(Mandatory = $true)]$Entries)
    $set = @{}
    foreach ($e in $Entries) { $set[$e.Key] = $true }
    return $set
}

function Get-RetryCounts {
    param([Parameter(Mandatory = $true)]$Entries)
    $counts = @{}
    foreach ($e in $Entries) { $counts[$e.Key] = [int]$e.Count }
    return $counts
}

function Add-Processed {
    param($State, [string]$Key, [string]$Path, [string]$OutputPath)
    $State.Processed += [pscustomobject]@{
        Key         = $Key
        Path        = $Path
        OutputPath  = $OutputPath
        ProcessedAt = (Get-Date).ToString("o")
    }
}

function Remove-Retry {
    param($State, [string]$Key)
    $State.Retries = @($State.Retries | Where-Object { $_.Key -ne $Key })
}

function Add-Retry {
    param($State, [string]$Key, [string]$Path)
    $existing = $State.Retries | Where-Object { $_.Key -eq $Key } | Select-Object -First 1
    if ($null -ne $existing) {
        $existing.Count = [int]$existing.Count + 1
        $existing.LastAttempt = (Get-Date).ToString("o")
    } else {
        $State.Retries += [pscustomobject]@{
            Key         = $Key
            Path        = $Path
            Count       = 1
            LastAttempt = (Get-Date).ToString("o")
        }
    }
}

function Add-Flagged {
    param($State, [string]$Key, [string]$Path, [string]$Reason, [string]$Quality = "")
    Remove-Retry -State $State -Key $Key
    $State.Flagged += [pscustomobject]@{
        Key       = $Key
        Path      = $Path
        Reason    = $Reason
        FlaggedAt = (Get-Date).ToString("o")
        Quality   = $Quality   # probed video quality label (10.12.0); "" = unknown, app shows nothing
    }
}

# Encode-always trust (10.5.0): a file is trusted ONLY when
# Convertarr's own placement record names it as a converted
# output whose recorded byte size still matches the file on
# disk. Format compliance alone never trusts a foreign file.
# A re-queued placement does not trust (the re-conversion owns
# the file). Returns $true for Convertarr-made outputs.
function Test-ConvertarrTrustedOutput {
    param(
        [Parameter(Mandatory = $true)]$State,
        [Parameter(Mandatory = $true)][System.IO.FileInfo]$File
    )
    $latest = $null
    foreach ($p in @($State.Placements)) {
        if ($null -eq $p -or $null -eq $p.PSObject.Properties['OutputPath']) { continue }
        if ([string]::Equals([string]$p.OutputPath, $File.FullName, [System.StringComparison]::OrdinalIgnoreCase)) {
            $latest = $p
        }
    }
    if ($null -eq $latest) { return $false }
    if (-not [string]::IsNullOrWhiteSpace([string](Get-PlacementField -Placement $latest -Name 'RequeuedAt' -Default ''))) { return $false }
    $parts = Get-OriginalKeyParts -Key ([string](Get-PlacementField -Placement $latest -Name 'OutputKey' -Default ''))
    if ($null -eq $parts) { return $false }
    return ($parts.Size -eq $File.Length)
}

# Join-time trust exclusion (10.12.0): a
# Convertarr output that lands mid-batch must never rejoin
# the queue. On Dec 8 placed outputs (movies AND One Piece
# episodes - timing, not file type) rejoined because the
# batch's processed-key snapshot predated their placements,
# and only skipped at Processing time. Eligibility now
# evaluates trust at join/scan time: trusted outputs are
# excluded from the join scan, the full walk, the main scan
# and the PendingJoins drain, so finished files never show
# as pending work. The Processing-time SKIPPED (trusted
# Convertarr output) check stays as the safety net for the
# placement race window. A re-queued placement does not
# trust (Test-ConvertarrTrustedOutput honors RequeuedAt),
# so compliance re-conversions still queue normally. The
# exclusion logs once per path per run - join scans poll
# every minute and must not spam the log.
$script:TrustedJoinSkipsLogged = @{}

function Test-TrustedOutputExcluded {
    param(
        [Parameter(Mandatory = $true)]$State,
        [Parameter(Mandatory = $true)][System.IO.FileInfo]$File
    )
    if (-not (Test-ConvertarrTrustedOutput -State $State -File $File)) { return $false }
    $pathKey = $File.FullName.ToLowerInvariant()
    if (-not $script:TrustedJoinSkipsLogged.ContainsKey($pathKey)) {
        $script:TrustedJoinSkipsLogged[$pathKey] = $true
        Write-Log ("Not queued (trusted Convertarr output, join-time trust check): {0}" -f $File.Name)
    }
    return $true
}

# Encode-always scope fix (10.5.1):
# encode-always applies GOING FORWARD only - "Everything else
# stays as it is." Files skipped as compliant before 10.5.0 are
# grandfathered: normal scans leave them skipped (their
# Processed records stand), and they surface only under a
# compliance check, where the user chooses per-file re-queues.
# The 10.5.0 one-time migration re-queued those past skips by
# deleting their Processed records. If that migration already
# ran (stamp 10.5.0), restore the records from the
# CompliantSkips trail it keyed on - skipping anything since
# processed again or converted (a placement output key, or a
# placement whose original is this path with its output still
# recorded processed). Idempotent: stamped 10.5.1 so it runs
# once; a state that never saw 10.5.0 simply stamps. Returns
# the restored count.
function Invoke-EncodeAlwaysScopeFix {
    param([Parameter(Mandatory = $true)]$State)
    $stamp = ""
    if ($null -ne $State.PSObject.Properties['EncodeAlwaysMigration']) {
        $stamp = [string]$State.EncodeAlwaysMigration
    }
    if ($stamp -eq "10.5.1") { return 0 }
    $restored = 0
    if ($stamp -eq "10.5.0") {
        $processedKeys = Get-StateKeySet -Entries $State.Processed
        $outputKeys = @{}
        foreach ($p in @($State.Placements)) {
            if ($null -ne $p -and $null -ne $p.PSObject.Properties['OutputKey']) {
                $outputKeys[[string]$p.OutputKey] = $true
            }
        }
        $seen = @{}
        foreach ($s in @($State.CompliantSkips)) {
            if ($null -eq $s -or $null -eq $s.PSObject.Properties['Key']) { continue }
            $key = [string]$s.Key
            if ($seen.ContainsKey($key)) { continue }
            $seen[$key] = $true
            if ($processedKeys.ContainsKey($key)) { continue }
            if ($outputKeys.ContainsKey($key)) { continue }
            $path = [string](Get-JsonProperty $s 'Path')
            if ([string]::IsNullOrWhiteSpace($path)) { continue }
            Add-Processed -State $State -Key $key -Path $path -OutputPath $path
            $processedKeys[$key] = $true
            $restored++
        }
        if ($restored -gt 0) {
            Write-Log ("Encode-always scope fix (10.5.1): {0} file(s) re-queued by the 10.5.0 migration restored to skipped (grandfathered - past compliant skips stay skipped in normal operation; find them under a compliance check)." -f $restored)
        } elseif (@($State.CompliantSkips).Count -eq 0) {
            Write-Log "Encode-always scope fix (10.5.1): the 10.5.0 migration ran but the compliant-skips trail is empty (a digest may have cleared it) - nothing could be restored; any past skips still unconverted will encode as new files." "WARN"
        }
    }
    if ($null -eq $State.PSObject.Properties['EncodeAlwaysMigration']) {
        $State | Add-Member -NotePropertyName EncodeAlwaysMigration -NotePropertyValue "10.5.1"
    } else {
        $State.EncodeAlwaysMigration = "10.5.1"
    }
    return $restored
}

# Record a placement (converted output placed next to its original).
# The entry carries the unmonitor bookkeeping: resolution results,
# gate outcome, retry attempts, and email timestamps. The replace
# pass reads these to know which originals to delete, and adds its
# own replace bookkeeping (ReplaceStatus and friends - placements
# recorded before those fields existed lack them, so every read
# goes through Get-PlacementField). Returns the entry so the caller
# can update it in place (state entries are reference objects).
function Add-Placement {
    param($State, [string]$OriginalPath, [string]$OutputPath, [string]$OriginalKey, [string]$OutputKey, [bool]$IgnoreConvert, $SourceDurationSeconds = $null, [string]$SourceVideoCodec = "", [string]$SourceAudioLayout = "", [string]$SourceResolution = "")
    $entry = [pscustomobject]@{
        OriginalPath     = $OriginalPath
        OutputPath       = $OutputPath
        OriginalKey      = $OriginalKey
        OutputKey        = $OutputKey
        PlacedAt         = (Get-Date).ToString("o")
        IgnoreConvert    = $IgnoreConvert
        ArrKind          = ""
        EpisodeIds       = @()
        MovieId          = $null
        SeriesId         = $null
        SourceQualityId  = $null
        SourceQualityName = ""
        ProfileId        = $null
        GatePassed       = $null
        UnmonitorStatus  = "Pending"   # Pending|Done|BelowGate|ManualCleanup|NotFound|Failed|SkippedIgnoreConvert|Disabled
        Attempts         = 0
        LastAttemptAt    = ""
        LastEmailAt      = ""
        LastError        = ""
        # Replace bookkeeping.
        SourceDurationSeconds = $SourceDurationSeconds
        # Probe identity of the converted source (10.3.0): the
        # both-files re-grab check compares a later source at
        # OriginalPath against these. Placements recorded before
        # 10.3.0 lack them and fall back to size + duration.
        SourceVideoCodec = $SourceVideoCodec
        SourceAudioLayout = $SourceAudioLayout
        SourceResolution = $SourceResolution   # probed quality label (10.12.0) for Needs Attention rows
        ReplaceStatus    = "Pending"   # Pending|Blocked|Deleted|Done|AlreadyGone|Superseded|Missing|Failed|Flagged|NotApplicable|ReplacedInPlace
        ReplaceAttempts  = 0
        ReplaceFirstBlockedAt = ""
        ReplaceLastAttemptAt  = ""
        ReplaceLastEmailAt    = ""
        ReplaceError     = ""
        DeletedAt        = ""
        ReclaimedBytes   = 0
        HardlinkCount    = $null
    }
    $State.Placements += $entry
    return $entry
}

# The placement recorded for an original path, or $null. Used to
# tell "our own earlier placement" (safe to overwrite on a
# re-convert) from a stranger's .mp4 with the same base name
# (never overwrite).
function Find-PlacementForOriginal {
    param($State, [string]$OriginalPath)
    foreach ($p in @($State.Placements)) {
        if ($null -ne $p -and $null -ne $p.PSObject.Properties['OriginalPath'] -and
            [string]::Equals([string]$p.OriginalPath, $OriginalPath, [System.StringComparison]::OrdinalIgnoreCase)) {
            return $p
        }
    }
    return $null
}

# The LATEST placement recorded for an original path, or $null.
# Placements append in order and a re-convert adds a new record,
# so the last match is the live one (the arr audit's later-wins
# rule). The placement-ledger skip reads this one: an older
# superseded record must not settle the file's fate.
function Find-LatestPlacementForOriginal {
    param($State, [string]$OriginalPath)
    $found = $null
    foreach ($p in @($State.Placements)) {
        if ($null -ne $p -and $null -ne $p.PSObject.Properties['OriginalPath'] -and
            [string]::Equals([string]$p.OriginalPath, $OriginalPath, [System.StringComparison]::OrdinalIgnoreCase)) {
            $found = $p
        }
    }
    return $found
}

function Test-PlacementOutputMissing {
    # True only when the placement's converted output is
    # CONFIRMED missing: output path recorded, different from
    # the original (an in-place output IS the original), output
    # absent, and its parent folder reachable (an unmapped drive
    # must never read as a missing file).
    param([Parameter(Mandatory = $true)]$Placement)
    $output = [string](Get-PlacementField -Placement $Placement -Name 'OutputPath' -Default '')
    $original = [string](Get-PlacementField -Placement $Placement -Name 'OriginalPath' -Default '')
    if ([string]::IsNullOrWhiteSpace($output)) { return $false }
    if (Test-SameMediaPath -A $output -B $original) { return $false }
    if (Test-Path -LiteralPath $output) { return $false }
    $parent = [System.IO.Path]::GetDirectoryName($output)
    if (-not [string]::IsNullOrWhiteSpace($parent) -and -not (Test-Path -LiteralPath $parent)) { return $false }
    return $true
}

# Re-grab detection (10.2.0). Sonarr re-grabbing the same release
# replaces the converted .mp4 with a fresh .mkv whose state key
# (path|size|air-date ticks) is identical to the processed entry -
# the file is invisible to the scan and the below-gate hold
# becomes a false positive (Dec 7 live test: five S1957 holds
# whose closes correctly skipped "converted .mp4 missing"). Each
# scan, validate placements: converted output missing while the
# original is present -> invalidate the processed entries for
# that original and re-queue it for conversion; the re-queued
# file flows through the normal pipeline (gate re-read from
# source quality, replace pass as usual). Safety: only when the
# original exists AND the output is confirmed missing; nothing
# is deleted here. A placement whose original AND output are
# both gone stays as history (no re-queue, no error). Returns
# the number of placements re-queued.
function Invoke-PlacementOutputValidation {
    param([Parameter(Mandatory = $true)]$State)
    $changed = 0
    foreach ($p in @($State.Placements)) {
        if ($null -eq $p -or $null -eq $p.PSObject.Properties['OriginalPath']) { continue }
        $original = [string]$p.OriginalPath
        $output = [string](Get-PlacementField -Placement $p -Name 'OutputPath' -Default '')
        if ([string]::IsNullOrWhiteSpace($original) -or [string]::IsNullOrWhiteSpace($output)) { continue }
        # Already re-queued: the re-placement supersedes this
        # record; never re-log or re-invalidate.
        if (-not [string]::IsNullOrWhiteSpace([string](Get-PlacementField -Placement $p -Name 'RequeuedAt' -Default ''))) { continue }
        if (-not (Test-Path -LiteralPath $original)) { continue }  # both gone (or handled by hand): history
        if (-not (Test-PlacementOutputMissing -Placement $p)) { continue }  # output stands: nothing to do
        # Invalidate the processed/retry entries for this original
        # so the scan sees it again, and stamp the placement
        # superseded (the unmonitor/replace passes skip it; the
        # app reads RequeuedAt for its labels).
        $State.Processed = @($State.Processed | Where-Object { -not [string]::Equals([string](Get-JsonProperty $_ 'Path'), $original, [System.StringComparison]::OrdinalIgnoreCase) })
        $State.Retries = @($State.Retries | Where-Object { -not [string]::Equals([string](Get-JsonProperty $_ 'Path'), $original, [System.StringComparison]::OrdinalIgnoreCase) })
        Set-PlacementField -Placement $p -Name 'OutputMissingAt' -Value (Get-Date).ToString("o")
        Set-PlacementField -Placement $p -Name 'RequeuedAt' -Value (Get-Date).ToString("o")
        $rs = [string](Get-PlacementField -Placement $p -Name 'ReplaceStatus' -Default 'Pending')
        if ($rs -notin @('Deleted', 'Done', 'ReplacedInPlace')) {
            Set-PlacementField -Placement $p -Name 'ReplaceStatus' -Value 'Superseded'
        }
        Write-Log ("Re-queued: {0} - converted output missing (re-grabbed?); re-queued for conversion. Original present, converted file gone ({1})." -f $original, $output)
        $changed++
    }
    return $changed
}

# Audio layout signature (10.3.0): "codec:channels" per track in
# source order, joined with "|". Language tags are deliberately
# excluded - a re-tag rewrites tags without changing the layout,
# and layout is the identity axis the re-grab check judges.
function Get-AudioLayoutSignature {
    param($MediaInfo)
    if ($null -eq $MediaInfo) { return "" }
    $tracks = $null
    if ($MediaInfo -is [System.Collections.IDictionary]) {
        if ($MediaInfo.Contains('AudioTracks')) { $tracks = $MediaInfo['AudioTracks'] }
    } else {
        $tracks = Get-JsonProperty $MediaInfo 'AudioTracks'
    }
    $parts = @()
    foreach ($t in @($tracks)) {
        $codec = ([string](Get-AudioTrackField -Track $t -Name 'Codec')).ToLowerInvariant()
        $ch = Get-AudioTrackField -Track $t -Name 'Channels'
        $chText = if ($null -eq $ch) { "?" } else { [string][int]$ch }
        $parts += ("{0}:{1}" -f $codec, $chText)
    }
    return ($parts -join "|")
}

# Is the file at a placement's original path still the file that
# was converted? Returns @{ Differ; Reason; VerifiedKey }.
# Differ $true only on positive evidence of a different file:
# size changed vs the placement's recorded size, or (same size)
# probe duration / video codec / audio layout differs from the
# identity recorded at placement. Every doubt - no recorded
# size, no recorded probe identity, ffprobe failure - reads as
# the kept original (the safe default: below-gate holds keep
# both files legitimately, and re-queuing one would re-encode a
# settled pair). VerifiedKey carries the current file key when
# this exact version was verified (or needs no probe), so the
# caller can stamp it and skip the probe on later scans.
# -ProbeInfo is a test seam; production probes live.
function Test-PlacedOriginalIdentity {
    param(
        [Parameter(Mandatory = $true)]$Placement,
        [Parameter(Mandatory = $true)][System.IO.FileInfo]$File,
        $ProbeInfo = $null
    )
    $currentKey = Get-FileKey -File $File
    $parts = Get-OriginalKeyParts -Key ([string](Get-PlacementField -Placement $Placement -Name 'OriginalKey' -Default ''))
    if ($null -eq $parts) {
        return @{ Differ = $false; Reason = "placement records no original size to compare"; VerifiedKey = "" }
    }
    if ($File.Length -ne $parts.Size) {
        return @{ Differ = $true; Reason = ("size changed ({0} bytes now, {1} at placement)" -f $File.Length, $parts.Size); VerifiedKey = "" }
    }
    $recordedDuration = Get-PlacementField -Placement $Placement -Name 'SourceDurationSeconds' -Default $null
    $recordedCodec = [string](Get-PlacementField -Placement $Placement -Name 'SourceVideoCodec' -Default '')
    $recordedLayout = [string](Get-PlacementField -Placement $Placement -Name 'SourceAudioLayout' -Default '')
    $hasProbeIdentity = ($null -ne $recordedDuration) -or
        (-not [string]::IsNullOrWhiteSpace($recordedCodec)) -or
        (-not [string]::IsNullOrWhiteSpace($recordedLayout))
    if (-not $hasProbeIdentity) {
        # Pre-10.3.0 placement without a recorded duration: size
        # is the whole comparison, and it matches.
        return @{ Differ = $false; Reason = "size matches and the placement records no probe identity (kept original)"; VerifiedKey = $currentKey }
    }
    $checkedKey = [string](Get-PlacementField -Placement $Placement -Name 'RegrabCheckedKey' -Default '')
    if ($checkedKey -eq $currentKey) {
        return @{ Differ = $false; Reason = "this file version already verified against the placement"; VerifiedKey = $currentKey }
    }
    $info = $ProbeInfo
    if ($null -eq $info) { $info = Get-MediaInfo -Path $File.FullName }
    if ($null -eq $info -or -not $info.HasVideo) {
        # A probe failure is not evidence of a re-grab (the
        # replace-verify rule). No VerifiedKey: the next scan
        # retries the probe.
        return @{ Differ = $false; Reason = "ffprobe could not read the source - identity undecided, treated as kept original"; VerifiedKey = "" }
    }
    if ($null -ne $recordedDuration -and $null -ne $info.DurationSeconds) {
        $diff = [Math]::Abs([double]$info.DurationSeconds - [double]$recordedDuration)
        if ($diff -gt $DurationToleranceSeconds) {
            return @{ Differ = $true; Reason = ("duration changed ({0:N1}s now, {1:N1}s at placement)" -f $info.DurationSeconds, $recordedDuration); VerifiedKey = "" }
        }
    }
    if (-not [string]::IsNullOrWhiteSpace($recordedCodec) -and -not [string]::IsNullOrWhiteSpace([string]$info.VideoCodec)) {
        if (-not [string]::Equals($recordedCodec, [string]$info.VideoCodec, [System.StringComparison]::OrdinalIgnoreCase)) {
            return @{ Differ = $true; Reason = ("video codec changed ({0} now, {1} at placement)" -f $info.VideoCodec, $recordedCodec); VerifiedKey = "" }
        }
    }
    if (-not [string]::IsNullOrWhiteSpace($recordedLayout)) {
        $layout = Get-AudioLayoutSignature -MediaInfo $info
        if (-not [string]::Equals($recordedLayout, $layout, [System.StringComparison]::OrdinalIgnoreCase)) {
            return @{ Differ = $true; Reason = ("audio layout changed ({0} now, {1} at placement)" -f $layout, $recordedLayout); VerifiedKey = "" }
        }
    }
    return @{ Differ = $false; Reason = "size and probe identity match the placement (kept original)"; VerifiedKey = $currentKey }
}

# Both-files re-grab detection (10.3.0, adjacent gap A). Patch 5
# re-queues when the converted output vanished. The mirror case:
# the converted .mp4 STANDS and a source sits at the placement's
# original path, but the source is not the kept original - a
# re-grab landed beside the old converted file. Its state key
# can match a processed entry (same release: same size, same
# air-date stamp), so the scan cannot see it and the
# placement-ledger skip would settle it as already converted.
# Each scan, identity-check the latest placement per original
# whose output stands: a differing source invalidates its
# processed/retry records and re-queues for conversion (the
# re-placement overwrites our own converted file; nothing is
# deleted here). A matching source is the below-gate kept
# original and is never touched - that regression is the one
# this check must not cause. Mirrors Invoke-PlacementOutputValidation:
# RequeuedAt stamps the record superseded for the unmonitor,
# replace, and digest passes; an already-stamped record never
# re-logs. Returns the number of state changes (re-queues plus
# RegrabCheckedKey stamps) so the caller saves state.
function Invoke-PlacementRegrabValidation {
    param([Parameter(Mandatory = $true)]$State)
    $changed = 0
    $latest = @{}
    foreach ($p in @($State.Placements)) {
        if ($null -eq $p -or $null -eq $p.PSObject.Properties['OriginalPath']) { continue }
        $latest[([string]$p.OriginalPath).ToLowerInvariant()] = $p
    }
    foreach ($p in @($latest.Values)) {
        $original = [string]$p.OriginalPath
        $output = [string](Get-PlacementField -Placement $p -Name 'OutputPath' -Default '')
        if ([string]::IsNullOrWhiteSpace($original) -or [string]::IsNullOrWhiteSpace($output)) { continue }
        if (-not [string]::IsNullOrWhiteSpace([string](Get-PlacementField -Placement $p -Name 'RequeuedAt' -Default ''))) { continue }
        if (Test-SameMediaPath -A $output -B $original) { continue }  # in-place: the output IS the original
        if (-not (Test-Path -LiteralPath $original)) { continue }
        if (-not (Test-Path -LiteralPath $output)) { continue }  # output missing: Invoke-PlacementOutputValidation owns it
        $file = $null
        try { $file = Get-Item -LiteralPath $original -ErrorAction Stop } catch { continue }
        if ($file.PSIsContainer) { continue }
        $identity = Test-PlacedOriginalIdentity -Placement $p -File $file
        if (-not $identity.Differ) {
            if (-not [string]::IsNullOrWhiteSpace([string]$identity.VerifiedKey)) {
                $prior = [string](Get-PlacementField -Placement $p -Name 'RegrabCheckedKey' -Default '')
                if ($prior -ne [string]$identity.VerifiedKey) {
                    Set-PlacementField -Placement $p -Name 'RegrabCheckedKey' -Value ([string]$identity.VerifiedKey)
                    $changed++
                }
            }
            continue
        }
        $State.Processed = @($State.Processed | Where-Object { -not [string]::Equals([string](Get-JsonProperty $_ 'Path'), $original, [System.StringComparison]::OrdinalIgnoreCase) })
        $State.Retries = @($State.Retries | Where-Object { -not [string]::Equals([string](Get-JsonProperty $_ 'Path'), $original, [System.StringComparison]::OrdinalIgnoreCase) })
        Set-PlacementField -Placement $p -Name 'RegrabbedAt' -Value (Get-Date).ToString("o")
        Set-PlacementField -Placement $p -Name 'RequeuedAt' -Value (Get-Date).ToString("o")
        $rs = [string](Get-PlacementField -Placement $p -Name 'ReplaceStatus' -Default 'Pending')
        if ($rs -notin @('Deleted', 'Done', 'ReplacedInPlace')) {
            Set-PlacementField -Placement $p -Name 'ReplaceStatus' -Value 'Superseded'
        }
        Write-Log ("Re-queued (re-grab beside output): {0} - source differs from placed original ({1}); re-queued for conversion. Converted file kept ({2})." -f $original, $identity.Reason, $output)
        $changed++
    }
    return $changed
}

# ---------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------
function Test-EmailConfigured {
    return (-not [string]::IsNullOrWhiteSpace($SmtpServer)) -and
           (-not $SmtpServer.StartsWith("FILL-IN")) -and
           (-not [string]::IsNullOrWhiteSpace($EmailTo)) -and
           (-not $EmailTo.StartsWith("FILL-IN"))
}

function Send-NotificationEmail {
    param(
        [Parameter(Mandatory = $true)][string]$Subject,
        [Parameter(Mandatory = $true)][string]$Body
    )
    if (-not (Test-EmailConfigured)) {
        Write-Log "Email not configured - not emailed (subject: $Subject)" "WARN"
        return
    }
    try {
        $message = New-Object System.Net.Mail.MailMessage($EmailFrom, $EmailTo, $Subject, $Body)
        $smtp = New-Object System.Net.Mail.SmtpClient($SmtpServer, $SmtpPort)
        $smtp.EnableSsl = $SmtpUseSsl
        if (-not [string]::IsNullOrWhiteSpace($SmtpUser) -and -not $SmtpUser.StartsWith("FILL-IN")) {
            $smtp.Credentials = New-Object System.Net.NetworkCredential($SmtpUser, $SmtpPassword)
        }
        # the mail server's cert is not trusted by this box (the
        # Synology cert chain is not in its store), so the TLS
        # handshake fails before auth. The mail server is the user's own
        # box on his own LAN, so accept its cert for this send only,
        # then restore the previous validation callback.
        $previousCallback = [System.Net.ServicePointManager]::ServerCertificateValidationCallback
        [System.Net.ServicePointManager]::ServerCertificateValidationCallback = { $true }
        try {
            $smtp.Send($message)
        } finally {
            [System.Net.ServicePointManager]::ServerCertificateValidationCallback = $previousCallback
        }
        Write-Log "Email sent: $Subject"
    } catch {
        Write-Log "FAILED to send email ($Subject): $_" "ERROR"
    }
}

# ---------------------------------------------------------------------
# Daily compliant-skips digest (06:30) - one email listing the
# compliant files skipped since the last digest. Returns $true when
# a digest was sent. Off by default ($NotifyCompliantDigest); the
# Needs Attention digest carries the live reporting.
# ---------------------------------------------------------------------
function Send-CompliantDigest {
    param([Parameter(Mandatory = $true)]$State)
    $count = @($State.CompliantSkips).Count
    if ($count -eq 0) { return $false }
    $lines = @()
    $lines += "These files were already in the target format (MP4, H.264 video, AAC mono/stereo English audio, plus an English AC3/EAC3 surround track when the source had one), so the encode automation skipped them without encoding."
    $lines += ""
    $lines += "Most of these are files Sonarr/Radarr imported back into the library after the script encoded them - look for anything you do not recognise."
    $lines += ""
    foreach ($s in $State.CompliantSkips) {
        $when = $s.SkippedAt
        try { $when = ([datetime]$s.SkippedAt).ToString("yyyy-MM-dd HH:mm") } catch { }
        $lines += ("- {0} ({1:N1} MB) - skipped {2}" -f $s.Path, $s.SizeMB, $when)
    }
    $lines += ""
    $lines += "Trusted-output skips are in the log as SKIPPED (trusted Convertarr output)."
    $subject = ("Encode automation: daily report - {0} compliant file(s) skipped" -f $count)
    Send-NotificationEmail -Subject $subject -Body ($lines -join "`n")
    return $true
}

# ---------------------------------------------------------------------
# Flag alert - ONE email per batch listing every file flagged in
# that batch, instead of one email per file. A rename burst can flag
# ~60 files at once; a batch-coalesced alert cannot flood the mail
# server (MailPlus rate-limiting). Flags are still recorded in
# state and the log immediately - only the email is batched, and it
# goes out at batch end, not the next morning. N-answer ignores
# never flag, so they never reach the alert: the user made those calls
# himself in the prompt window. Sends when $NotifyFlagImmediate is
# on (reference install ON; production default OFF); $NotifyFlagDigest
# stays as a legacy alias - either toggle sends the same email.
# Flags also keep riding the daily digest until cleared. Returns
# $true when an alert was sent. Send failures are logged by
# Send-NotificationEmail and never break the loop (the caller also
# wraps this in try/catch).
# ---------------------------------------------------------------------
function Send-FlagDigest {
    param([Parameter(Mandatory = $true)]$Flags)
    $count = @($Flags).Count
    if ($count -eq 0) { return $false }
    $sendAlert = $false
    if ($NotifyFlagImmediate) { $sendAlert = $true }
    if ($NotifyFlagDigest) { $sendAlert = $true }
    if (-not $sendAlert) { return $false }
    $lines = @()
    $lines += ("The encode automation flagged {0} file(s) in the last batch. Flagged files are skipped until their flags are cleared; the originals were left untouched." -f $count)
    $lines += ""
    foreach ($f in $Flags) {
        $lines += ("- {0}" -f $f.Path)
        $lines += ("  Reason: {0}" -f $f.Reason)
    }
    $lines += ""
    $lines += "If a source file itself is bad, re-search it in Sonarr/Radarr for a fresh copy. To convert a flagged file anyway (e.g. a show you keep in another language), add it to ignore-list.json with Mode convert. These flags also appear in the daily Needs Attention digest until they are cleared."
    $subject = ("Encode automation: {0} file(s) flagged" -f $count)
    Send-NotificationEmail -Subject $subject -Body ($lines -join "`n")
    return $true
}

# ---------------------------------------------------------------------
# Re-tag alert - the untagged-audio decision prompt gets the same
# immediate treatment as an error email. When files newly need a
# Y/A/N/Q decision, ONE email goes out right away - at prompt spawn
# and again at batch end for files that joined mid-batch - listing
# each file. Per file, a 24h re-send gate (the error-email pattern:
# LastEmailAt on placements) keeps a still-pending file from
# re-alerting sooner than a day later; Q (skip for now) keeps the
# file pending, so it does not re-alert until the 24h gate passes.
# Answered files (Y/A decide, N ignores) leave the pending list and
# their alert records are pruned, so a file that leaves and later
# re-enters pending alerts fresh. Files still ride the daily Needs
# Attention digest until decided. Returns $true when an alert was
# sent. Send failures are caught and logged WARN; encoding never
# waits on email. The gate logic lives in Invoke-RetagAlertCheck.
# ---------------------------------------------------------------------
function Send-RetagAlert {
    param([Parameter(Mandatory = $true)]$Entries)
    $count = @($Entries).Count
    if ($count -eq 0) { return $false }
    if (-not $NotifyRetagImmediate) { return $false }
    $lines = @()
    $lines += ("The encode automation found {0} file(s) whose audio has no language tag, so it cannot tell whether the audio is English. Untagged audio is never assumed English, so these files are waiting on your decision in the re-tag prompt window: Y re-tags the file as English and converts it, A says yes to all files in the batch, N ignores it (redownload needed), Q skips it for now and asks again later. The encoder keeps converting everything else while they wait." -f $count)
    $lines += ""
    foreach ($e in $Entries) {
        $lines += ("- {0}" -f $e.Path)
        $lines += "  Audio language untagged - needs your Y/N/Q decision"
    }
    $lines += ""
    $lines += "If the prompt window is not open, it reopens on the next scan while files are waiting. A file still waiting after 24 hours is emailed again. These files also appear in the daily Needs Attention digest until they are decided."
    $subject = ("Encode automation: {0} file(s) need a language decision" -f $count)
    try {
        Send-NotificationEmail -Subject $subject -Body ($lines -join "`n")
    } catch {
        Write-Log "Re-tag alert failed: $_" "WARN"
        return $false
    }
    return $true
}

# ---------------------------------------------------------------------
# Daily status (07:00) - one email: what converted, what was
# skipped, and what is still queued. Sent every day, even when the
# queue is empty (then it says All jobs completed). Converted vs
# skipped comes from the state file: a convert records OutputPath
# different from Path, a skip records them equal (see the
# Add-Processed call sites). The window is since the last status
# report (or the last 24 hours on the first run). Returns $true when
# a report was sent. Off by default ($NotifyDailyStatus) - the v9
# notification policy keeps counts quiet.
# ---------------------------------------------------------------------
function Send-DailyStatus {
    param([Parameter(Mandatory = $true)]$State)
    $now = Get-Date
    $since = $now.AddDays(-1)
    if (-not [string]::IsNullOrWhiteSpace($State.LastStatusSent)) {
        try { $since = [datetime]$State.LastStatusSent } catch { }
    }
    $converted = @()
    $skipped = @()
    # Placement outputs are pre-recorded with OutputPath == Path,
    # which the plain logic would count as skips. Exclude them here;
    # placements get their own section below.
    $placedOutputs = @{}
    foreach ($p in @($State.Placements)) {
        if ($null -ne $p -and $null -ne $p.PSObject.Properties['OutputPath']) { $placedOutputs[[string]$p.OutputPath] = $true }
    }
    foreach ($e in $State.Processed) {
        $when = $null
        try { $when = [datetime]$e.ProcessedAt } catch { continue }
        if ($when -le $since -or $when -gt $now) { continue }
        $name = [System.IO.Path]::GetFileName($e.Path)
        $stamp = $when.ToString("yyyy-MM-dd HH:mm")
        if ($e.OutputPath -eq $e.Path) {
            if ($placedOutputs.ContainsKey([string]$e.Path)) { continue }
            $skipped += ("- {0} - {1}" -f $name, $stamp)
        } elseif (-not [string]::IsNullOrWhiteSpace($e.OutputPath)) {
            $converted += ("- {0} - {1}" -f $name, $stamp)
        }
    }
    # Placements in the window, with unmonitor and replace outcomes:
    # originals deleted in the window, replaces still pending,
    # below-gate pairs awaiting the user's call.
    $placedLines = @()
    $replacedLines = @()
    $pendingUnmonitors = 0
    $pendingReplaces = 0
    $belowGateAwaiting = 0
    foreach ($p in @($State.Placements)) {
        if ($null -eq $p -or $null -eq $p.PSObject.Properties['UnmonitorStatus']) { continue }
        if ($p.UnmonitorStatus -in @("Pending", "Failed")) { $pendingUnmonitors++ }
        $rs = [string](Get-PlacementField -Placement $p -Name 'ReplaceStatus' -Default 'Pending')
        if ($p.UnmonitorStatus -eq "Done" -and $rs -in @("Pending", "Blocked", "Failed", "Deleted")) { $pendingReplaces++ }
        if ($p.UnmonitorStatus -in @("BelowGate", "ManualCleanup")) { $belowGateAwaiting++ }
        $deletedAt = ConvertTo-DateOrNull ([string](Get-PlacementField -Placement $p -Name 'DeletedAt' -Default ''))
        if ($null -ne $deletedAt -and $deletedAt -gt $since -and $deletedAt -le $now) {
            $reclaimedMB = ([double](Get-PlacementField -Placement $p -Name 'ReclaimedBytes' -Default 0)) / 1MB
            $replacedLines += ("- {0} - {1} ({2:N1} MB reclaimed)" -f ([System.IO.Path]::GetFileName($p.OriginalPath)), $deletedAt.ToString("yyyy-MM-dd HH:mm"), $reclaimedMB)
        }
        $when = $null
        try { $when = [datetime]$p.PlacedAt } catch { continue }
        if ($when -le $since -or $when -gt $now) { continue }
        $placedLines += ("- {0} - {1} (unmonitor: {2}, replace: {3})" -f ([System.IO.Path]::GetFileName($p.OriginalPath)), $when.ToString("yyyy-MM-dd HH:mm"), $p.UnmonitorStatus, $rs)
    }
    # What is still waiting: a fresh scan, same rules as the main loop.
    $pKeys = Get-StateKeySet -Entries $State.Processed
    $fKeys = Get-StateKeySet -Entries $State.Flagged
    $rCounts = Get-RetryCounts -Entries $State.Retries
    $left = @(Get-EligibleFiles -State $State -ProcessedKeys $pKeys -FlaggedKeys $fKeys -RetryCounts $rCounts)
    $lines = @()
    $lines += ("Encode automation - daily status - {0:yyyy-MM-dd}" -f $now)
    $lines += ""
    $lines += ("Converted ({0}):" -f $converted.Count)
    if ($converted.Count -eq 0) { $lines += "None" } else { $lines += $converted }
    $lines += ""
    $lines += ("Placed next to original ({0}):" -f $placedLines.Count)
    if ($placedLines.Count -eq 0) { $lines += "None" } else { $lines += $placedLines }
    $lines += ""
    $lines += ("Replaced - originals deleted ({0}):" -f $replacedLines.Count)
    if ($replacedLines.Count -eq 0) { $lines += "None" } else { $lines += $replacedLines }
    if ($pendingUnmonitors -gt 0) {
        $lines += ""
        $lines += ("Unmonitor still pending for {0} placement(s) - the script keeps retrying; see the log for errors." -f $pendingUnmonitors)
    }
    if ($pendingReplaces -gt 0) {
        $lines += ""
        $lines += ("Replace still pending for {0} placement(s) - originals are kept until the replace is proven; see the log." -f $pendingReplaces)
    }
    if ($belowGateAwaiting -gt 0) {
        $lines += ""
        $lines += ("Below quality gate: {0} placement(s) keep both files and stay monitored, awaiting your per-show call (see the Needs Attention digest)." -f $belowGateAwaiting)
    }
    $lines += ""
    $lines += ("Skipped ({0}):" -f $skipped.Count)
    if ($skipped.Count -eq 0) { $lines += "None" } else { $lines += $skipped }
    $lines += ""
    $lines += ("Still to do ({0}):" -f $left.Count)
    if ($left.Count -eq 0) {
        $lines += "All jobs completed."
    } else {
        foreach ($c in $left) {
            $lines += ("- {0} ({1:N1} MB)" -f $c.File.Name, ($c.File.Length / 1MB))
        }
    }
    $subject = ("Encode automation: daily status - {0:yyyy-MM-dd} ({1} converted, {2} placed, {3} replaced, {4} skipped, {5} left)" -f $now, $converted.Count, $placedLines.Count, $replacedLines.Count, $skipped.Count, $left.Count)
    Send-NotificationEmail -Subject $subject -Body ($lines -join "`n")
    return $true
}

# ---------------------------------------------------------------------
# Idle alert - one email when a batch finishes and the queue is
# empty. Sent once, on the transition from work to idle - not on
# every idle loop (the loop runs every $LoopIntervalSeconds seconds,
# so that would be an email every few minutes all night). Returns
# $true when an alert was sent.
# ---------------------------------------------------------------------
function Send-IdleNotification {
    param([Parameter(Mandatory = $true)]$State)
    # Off by default - see $NotifyOnIdle.
    if (-not $NotifyOnIdle) { return $false }
    $lines = @()
    $lines += "The encode automation has finished the current batch and the queue is empty."
    $lines += ""
    $lines += ("Total processed: {0}. Flagged: {1}." -f $State.Processed.Count, $State.Flagged.Count)
    $lines += ""
    $lines += "It will keep watching and pick up new files as Sonarr/Radarr import them."
    $subject = "Encode automation: idle - all jobs completed"
    Send-NotificationEmail -Subject $subject -Body ($lines -join "`n")
    return $true
}

# ---------------------------------------------------------------------
# File gates - stability and lock checks
# ---------------------------------------------------------------------
function Test-FileStable {
    param([Parameter(Mandatory = $true)][System.IO.FileInfo]$File)
    $age = (Get-Date).ToUniversalTime() - $File.LastWriteTimeUtc
    # A future mtime is not "still being written". Sonarr stamps file
    # dates to the episode air date on import, so a complete file can
    # be dated days ahead. Only a RECENT mtime means hands off. A file
    # actually still downloading is caught by the lock check, and a
    # partial file by output verification (duration check).
    if ($age.TotalMinutes -lt 0) { return $true }
    return ($age.TotalMinutes -ge $StabilityMinutes)
}

function Test-FileLocked {
    param([Parameter(Mandatory = $true)][string]$Path)
    $stream = $null
    try {
        $stream = [System.IO.File]::Open($Path, [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::Read, [System.IO.FileShare]::None)
        return $false
    } catch [System.IO.IOException] {
        return $true
    } catch {
        # Anything else (permissions, missing file) - treat as not processable.
        return $true
    } finally {
        if ($null -ne $stream) { $stream.Close() }
    }
}

# ---------------------------------------------------------------------
# Probing (ffprobe) - duration, audio languages, subtitle tracks
# ---------------------------------------------------------------------

# Safe property read for ffprobe JSON objects. Under Set-StrictMode,
# reading a property that does not exist (e.g. $stream.tags on a
# stream with no tags) THROWS instead of returning $null - and a
# plain "$null -ne $stream.tags" guard throws too, because
# evaluating the property is what fails. Test for the property
# first. (A tag-less stream otherwise crashes the probe every loop.)
function Get-JsonProperty {
    param($Object, [string]$Name)
    if ($null -eq $Object) { return $null }
    $prop = $Object.PSObject.Properties[$Name]
    if ($null -eq $prop) { return $null }
    return $prop.Value
}

function Get-MediaInfo {
    param([Parameter(Mandatory = $true)][string]$Path)
    $ffprobeArgs = @("-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", $Path)
    try {
        $jsonLines = & $FFprobe @ffprobeArgs 2>$null
    } catch {
        Write-Log "ffprobe threw an exception for $Path : $_" "ERROR"
        return $null
    }
    if ($LASTEXITCODE -ne 0) {
        Write-Log "ffprobe failed (exit $LASTEXITCODE) for $Path" "ERROR"
        return $null
    }
    # Native output arrives as one string per line - join before parsing,
    # or ConvertFrom-Json would choke on each line separately.
    $jsonText = $jsonLines -join "`n"
    if ([string]::IsNullOrWhiteSpace($jsonText)) {
        Write-Log "ffprobe returned no output for $Path" "ERROR"
        return $null
    }
    try {
        $info = $jsonText | ConvertFrom-Json
    } catch {
        Write-Log "ffprobe returned unparsable JSON for $Path : $_" "ERROR"
        return $null
    }

    $result = @{
        DurationSeconds = $null
        HasVideo        = $false
        HasAudio        = $false
        HasEnglishAudio = $false
        VideoCodec      = $null   # e.g. "h264" - used by the compliance check
        VideoWidth      = $null   # first real video stream (10.12.0: Needs Attention quality label)
        VideoHeight     = $null
        AudioTracks     = @()     # @{ Index; Codec; Channels; Language } - Index is 1-based in source audio order (HandBrake --audio numbering; dual-track selection)
        Subtitles       = @()     # @{ Index; Language; Forced; Title }
    }

    # Duration: container-level first, video stream as fallback.
    $format = Get-JsonProperty $info 'format'
    $formatDuration = Get-JsonProperty $format 'duration'
    if ($null -ne $formatDuration) {
        $result.DurationSeconds = [double]$formatDuration
    }

    $subIndex = 0
    $audioIndex = 0
    foreach ($s in $info.streams) {
        switch ($s.codec_type) {
            "video" {
                # Attached pictures (embedded cover art) are video
                # streams too, but they are NOT the main video. A PNG
                # cover-art stream after the h264 stream used to
                # overwrite VideoCodec to "png", so the compliance
                # check failed every time and the script re-encoded
                # its own output forever. Skip them: by
                # disposition.attached_pic, or by image codec. First
                # real video stream wins - never overwrite VideoCodec.
                $videoCodec = Get-JsonProperty $s 'codec_name'
                if ($null -ne $videoCodec) { $videoCodec = $videoCodec.ToLowerInvariant() }
                $disp = Get-JsonProperty $s 'disposition'
                $isAttachedPic = $false
                if ($null -ne $disp) {
                    $att = Get-JsonProperty $disp 'attached_pic'
                    if ($null -ne $att -and $att -eq 1) { $isAttachedPic = $true }
                }
                $isImageCodec = $videoCodec -in @("png", "mjpeg", "jpg", "jpeg", "bmp", "gif", "webp", "tiff")
                if (-not $isAttachedPic -and -not $isImageCodec) {
                    $result.HasVideo = $true
                    if ($null -eq $result.VideoCodec -and $null -ne $videoCodec) { $result.VideoCodec = $videoCodec }
                    if ($null -eq $result.VideoWidth) {
                        $dimW = Get-JsonProperty $s 'width'
                        if ($null -eq $dimW) { $dimW = Get-JsonProperty $s 'coded_width' }
                        $dimH = Get-JsonProperty $s 'height'
                        if ($null -eq $dimH) { $dimH = Get-JsonProperty $s 'coded_height' }
                        if ($null -ne $dimW) { try { $result.VideoWidth = [int]$dimW } catch { } }
                        if ($null -ne $dimH) { try { $result.VideoHeight = [int]$dimH } catch { } }
                    }
                    $streamDuration = Get-JsonProperty $s 'duration'
                    if ($null -eq $result.DurationSeconds -and $null -ne $streamDuration) {
                        $result.DurationSeconds = [double]$streamDuration
                    }
                }
            }
            "audio" {
                $audioIndex++
                $result.HasAudio = $true
                $lang = ""
                $tags = Get-JsonProperty $s 'tags'
                $tagLang = Get-JsonProperty $tags 'language'
                if ($null -ne $tagLang) { $lang = $tagLang.ToLowerInvariant() }
                # "und" (undetermined) is not a language - it is the
                # MP4/VidCoder default when no language was ever set
                # (MP4 always carries a language code, so stripping
                # the tag with ffmpeg still leaves TAG:language=und).
                # Treat it as untagged, so the file gets the Y/A/N/Q
                # prompt instead of being flagged as foreign. A real
                # foreign tag (fre, jpn, ...) still flags.
                if ($lang -eq "und") { $lang = "" }
                if ($lang -eq $AudioLanguage -or $lang -eq "en") { $result.HasEnglishAudio = $true }
                $audioCodec = ""
                $codecName = Get-JsonProperty $s 'codec_name'
                if ($null -ne $codecName) { $audioCodec = $codecName.ToLowerInvariant() }
                $audioChannels = 0
                $ch = Get-JsonProperty $s 'channels'
                if ($null -ne $ch) { $audioChannels = [int]$ch }
                $result.AudioTracks += @{
                    Index    = $audioIndex   # 1-based, in source order - matches HandBrake's --audio numbering
                    Codec    = $audioCodec
                    Channels = $audioChannels
                    Language = $lang
                }
            }
            "subtitle" {
                $subIndex++
                $lang = ""
                $tags = Get-JsonProperty $s 'tags'
                $tagLang = Get-JsonProperty $tags 'language'
                if ($null -ne $tagLang) { $lang = $tagLang.ToLowerInvariant() }
                $title = ""
                $tagTitle = Get-JsonProperty $tags 'title'
                if ($null -ne $tagTitle) { $title = $tagTitle }
                $forced = $false
                $disp = Get-JsonProperty $s 'disposition'
                $dispForced = Get-JsonProperty $disp 'forced'
                if ($null -ne $dispForced -and $dispForced -eq 1) { $forced = $true }
                if ($title -match "forced") { $forced = $true }
                # Record the subtitle codec too - the keep-all-audio
                # (Convert Anyway) recipe must skip image-based tracks
                # (PGS/VOBSUB), which cannot be stored soft in MP4.
                $subCodec = ""
                $subCodecName = Get-JsonProperty $s 'codec_name'
                if ($null -ne $subCodecName) { $subCodec = $subCodecName.ToLowerInvariant() }
                $result.Subtitles += @{
                    Index    = $subIndex   # 1-based, in source order - matches HandBrake's numbering
                    Language = $lang
                    Forced   = $forced
                    Title    = $title
                    Codec    = $subCodec
                }
            }
        }
    }
    return $result
}

# ---------------------------------------------------------------------
# Compliance check - is this file already in the target format?
#
# Stops the script re-encoding its own work (and VidCoder's). The
# flow is: script encodes -> placed .mp4 -> Sonarr/Radarr adopt it.
# That adopted file is "new" to the scanner (different key than the
# source it replaced), so without this check the script would encode
# it again, forever. A file that already matches the recipe - MP4
# container, H.264 video, at least one English AAC mono/stereo
# track, optionally ONE English AC3/EAC3 surround track (dual-
# track), no other audio codec, every subtitle track English - is
# marked processed and skipped. The AAC-only library passes
# unchanged (grandfathered by the rule itself - dual-track is
# going-forward only). An AC3-only file (no AAC) does NOT pass: the
# AAC track is the compatibility track every client can play.
# (Chapters are not checked; harmless either way. Untagged
# audio/subtitle tracks fail the check, same as the
# no-English-audio rule treats them.)
# ---------------------------------------------------------------------

# Is this ffprobe language tag English? "eng" (the $AudioLanguage
# setting) or "en". Untagged ("") and "und" are not English -
# Get-MediaInfo already normalizes "und" to "".
function Test-IsEnglishLanguage {
    param([string]$Language)
    if ([string]::IsNullOrWhiteSpace($Language)) { return $false }
    $lang = $Language.ToLowerInvariant()
    $wanted = "eng"
    if (-not [string]::IsNullOrWhiteSpace([string]$AudioLanguage)) { $wanted = ([string]$AudioLanguage).ToLowerInvariant() }
    return ($lang -eq $wanted -or $lang -eq "en")
}

# StrictMode-safe field read for a probed audio track. Tracks are
# hashtables from Get-MediaInfo, but test stubs and older callers
# may hand in objects without every field - a missing field reads
# as $null here instead of throwing.
function Get-AudioTrackField {
    param($Track, [string]$Name)
    if ($null -eq $Track) { return $null }
    if ($Track -is [System.Collections.IDictionary]) {
        if ($Track.Contains($Name)) { return $Track[$Name] }
        return $null
    }
    $prop = $Track.PSObject.Properties[$Name]
    if ($null -eq $prop) { return $null }
    return $prop.Value
}

# The audio sanity rule shared by the output verification and the
# replace-verify: at least one AAC track with 1-2 channels; every
# track AAC or AC3/EAC3; at most ONE AC3/EAC3 track; AAC tracks are
# 1-2 channels (an AAC 5.1 track is not the recipe). Language is NOT
# judged here - the compliance check owns language; a Convert
# Anyway output legitimately carries foreign AAC. Returns $null
# when sane, else the reason.
function Test-AudioTracksSane {
    param([Parameter(Mandatory = $true)]$AudioTracks)
    $tracks = @($AudioTracks)
    if ($tracks.Count -eq 0) { return "no audio tracks" }
    $hasAac = $false
    $surroundCount = 0
    foreach ($t in $tracks) {
        $codec = [string](Get-AudioTrackField -Track $t -Name 'Codec')
        $codec = $codec.ToLowerInvariant()
        $channels = 0
        $ch = Get-AudioTrackField -Track $t -Name 'Channels'
        if ($null -ne $ch) { $channels = [int]$ch }
        if ($codec -eq "aac") {
            if ($channels -notin 1, 2) { return ("an AAC track has {0} channels, expected mono/stereo" -f $channels) }
            $hasAac = $true
        } elseif ($codec -in @("ac3", "eac3")) {
            $surroundCount++
            if ($surroundCount -gt 1) { return "more than one AC3/EAC3 track, expected at most one surround track" }
        } else {
            return ("an audio track is {0}, expected AAC or AC3/EAC3" -f $codec)
        }
    }
    if (-not $hasAac) { return "no AAC mono/stereo track (the compatibility track every client can play)" }
    return $null
}

function Test-AlreadyCompliant {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)]$MediaInfo
    )
    if ([System.IO.Path]::GetExtension($Path).ToLowerInvariant() -ne ".mp4") { return $false }
    if ($MediaInfo.VideoCodec -ne "h264") { return $false }
    if (@($MediaInfo.AudioTracks).Count -eq 0) { return $false }
    foreach ($t in @($MediaInfo.AudioTracks)) {
        if (-not (Test-IsEnglishLanguage -Language ([string](Get-AudioTrackField -Track $t -Name 'Language')))) { return $false }
    }
    if ($null -ne (Test-AudioTracksSane -AudioTracks $MediaInfo.AudioTracks)) { return $false }
    foreach ($t in $MediaInfo.Subtitles) {
        if ($t.Language -ne $SubtitleLanguage -and $t.Language -ne "en") { return $false }
    }
    return $true
}

# ---------------------------------------------------------------------
# Subtitle arguments for HandBrakeCLI.
#
# Design (verified against the HandBrake CLI reference, handbrake.fr):
#  - There is no --subtitle-scan flag. The Foreign Audio Scan is the
#    special track name "scan" passed to --subtitle. It scans the
#    source's EXISTING subtitle tracks for one used 10% of the time
#    or less (or with forced flags) - it does NOT create subtitles
#    from nothing, so on a file with no subtitle tracks it is a
#    harmless no-op.
#  - --subtitle-forced / --subtitle-burned take indexes into the list
#    given to --subtitle, so the track to force+burn is listed FIRST
#    (index 1). If the scan finds nothing, that entry produces no
#    track and the flags have nothing to attach to - they do not
#    shift onto the next track.
#  - --native-language pins the scan to English subtitles.
#  - If ffprobe already found a forced English track, burn THAT one
#    directly (no scan needed) - fully deterministic.
# ---------------------------------------------------------------------
function Get-SubtitleArgs {
    param([Parameter(Mandatory = $true)]$MediaInfo)

    $engSubs = @($MediaInfo.Subtitles | Where-Object {
        $_.Language -eq $SubtitleLanguage -or $_.Language -eq "en"
    })
    $forcedSub = $engSubs | Where-Object { $_.Forced } | Select-Object -First 1

    if ($MediaInfo.Subtitles.Count -eq 0) {
        # No subtitle tracks at all - nothing to keep, nothing to scan.
        return @{ SubtitleList = $null; ForcedIndex = $null; BurnedIndex = $null }
    }

    if ($null -ne $forcedSub) {
        # Forced English track found - list it first, force it, burn it.
        $others = @($engSubs | Where-Object { $_.Index -ne $forcedSub.Index } | ForEach-Object { $_.Index })
        $list = @($forcedSub.Index) + $others
        return @{
            SubtitleList = ($list -join ",")
            ForcedIndex  = 1
            BurnedIndex  = 1
        }
    }

    # No flagged forced track - let the scan hunt for a sparse one.
    $list = @("scan") + @($engSubs | ForEach-Object { $_.Index })
    return @{
        SubtitleList = ($list -join ",")
        ForcedIndex  = 1
        BurnedIndex  = 1
    }
}

# ---------------------------------------------------------------------
# Dual-track surround selection.
#
# The best English surround track: English-tagged only (an untagged
# or foreign surround track is NEVER kept - the language logic is
# unchanged: untagged prompts, foreign-only flags), 6+ channels (5.1
# and up). Most channels wins; ties go to the earliest track (the
# main feature track is first in practice). AC3/EAC3 pass through
# untouched (copy:ac3 / copy:eac3); every other surround codec
# (DTS, DTS-HD, TrueHD, AAC 5.1, ...) encodes to AC3 5.1 at 640k -
# DTS passthrough into MP4 is never used (limited player
# compatibility, and the compliance rule rejects it). Returns $null
# when $KeepSurroundTrack is off or no English surround exists -
# the caller then builds the AAC-only args.
# ---------------------------------------------------------------------
function Get-SurroundTrack {
    param([Parameter(Mandatory = $true)]$MediaInfo)
    if (-not $KeepSurroundTrack) { return $null }
    $best = $null
    $position = 0
    foreach ($t in @($MediaInfo.AudioTracks)) {
        $position++
        if (-not (Test-IsEnglishLanguage -Language ([string](Get-AudioTrackField -Track $t -Name 'Language')))) { continue }
        $channels = 0
        $ch = Get-AudioTrackField -Track $t -Name 'Channels'
        if ($null -ne $ch) { $channels = [int]$ch }
        if ($channels -lt 6) { continue }
        $index = $position
        $idx = Get-AudioTrackField -Track $t -Name 'Index'
        if ($null -ne $idx -and [int]$idx -gt 0) { $index = [int]$idx }
        $codec = ([string](Get-AudioTrackField -Track $t -Name 'Codec')).ToLowerInvariant()
        $encoder = "ac3"
        if ($codec -eq "ac3") { $encoder = "copy:ac3" }
        elseif ($codec -eq "eac3") { $encoder = "copy:eac3" }
        $candidate = @{
            Index    = $index
            Codec    = $codec
            Channels = $channels
            Encoder  = $encoder
        }
        if ($null -eq $best -or $channels -gt $best.Channels) { $best = $candidate }
    }
    return $best
}

# The dual-track audio argument string, or $null when no surround
# track is kept. Output order: AAC stereo FIRST (from the surround
# source track - the main feature mix, downmixed; every current
# client keeps working), the surround track second, then every
# OTHER English track as AAC stereo in source order (commentary
# tracks ride along exactly as the AAC-only recipe kept them).
# HandBrake allows multiple output tracks from one input, so the
# surround source index appears twice with different encoders.
# Per-track lists line up positionally: --aencoder, --mixdown,
# --ab. The surround entry's mixdown/bitrate (5point1/640) govern
# the AC3 encode; for a copy:* passthrough they are ignored by
# HandBrake except as fallback settings, and --audio-fallback ac3
# makes even a failed passthrough land as AC3 5.1 instead of
# HandBrake's AAC default (which would produce a non-compliant AAC
# 5.1 track). Explicit --audio replaces --audio-lang-list selection
# here: the probe has already filtered to English tracks, and
# language-list selection cannot express "this track twice, two
# encoders".
function Get-AudioArgs {
    param([Parameter(Mandatory = $true)]$MediaInfo)
    $surround = Get-SurroundTrack -MediaInfo $MediaInfo
    if ($null -eq $surround) { return $null }
    $indexes  = @($surround.Index, $surround.Index)
    $encoders = @("av_aac", $surround.Encoder)
    $mixdowns = @("stereo", "5point1")
    $bitrates = @(160, 640)
    $position = 0
    foreach ($t in @($MediaInfo.AudioTracks)) {
        $position++
        if (-not (Test-IsEnglishLanguage -Language ([string](Get-AudioTrackField -Track $t -Name 'Language')))) { continue }
        $index = $position
        $idx = Get-AudioTrackField -Track $t -Name 'Index'
        if ($null -ne $idx -and [int]$idx -gt 0) { $index = [int]$idx }
        if ($index -eq $surround.Index) { continue }
        $indexes  += $index
        $encoders += "av_aac"
        $mixdowns += "stereo"
        $bitrates += 160
    }
    return ("--audio {0} --aencoder {1} --mixdown {2} --ab {3} --audio-fallback ac3" -f `
        ($indexes -join ","), ($encoders -join ","), ($mixdowns -join ","), ($bitrates -join ","))
}

# ---------------------------------------------------------------------
# HandBrake encode
# ---------------------------------------------------------------------
function Build-HandBrakeArgs {
    param(
        [Parameter(Mandatory = $true)][string]$Source,
        [Parameter(Mandatory = $true)][string]$TempOutput,
        [Parameter(Mandatory = $true)]$SubtitleArgs,
        # Convert Anyway (ignore-list "convert"): keep EVERY audio
        # track (no language filter) and every text subtitle track, no
        # burn. $SubtitleArgs is ignored in this mode; the caller
        # passes the subtitle track list via -KeepSubtitleIndexes.
        [switch]$KeepAllAudio,
        [int[]]$KeepSubtitleIndexes = @(),
        # The source probe, for dual-track surround selection
        # (Get-AudioArgs). $null (older callers) builds the AAC-only
        # args.
        $MediaInfo = $null,
        # The file's untagged audio was decided English (re-tag
        # decision). HandBrake's --audio-lang-list eng cannot be
        # trusted to select a track whose tag says nothing, so decided
        # files get an explicit --audio list.
        [switch]$DecisionEnglish
    )

    # Recipe (verified against the HandBrake CLI reference):
    #  --format av_mp4            MP4 container
    #  --encoder x264 --encoder-preset fast --encoder-profile main --quality 25
    #                             x264, fast preset, main profile (matches the
    #                             VidCoder preset), RF25 constant quality.
    #                             No --encoder-level: x264 picks the level, so
    #                             1080p60 / 4K sources are not constrained.
    #  --crop 0:0:0:0             HandBrake AUTO-CROPS by default; this disables it
    #  --non-anamorphic           square pixels, matches the VidCoder preset
    #  --no-markers               no chapter markers
    #  (no -r / -w / -l flags)    keeps source framerate and resolution
    #  --audio-lang-list eng --all-audio
    #                             select ALL English audio tracks (without
    #                             --all-audio only the first per language is kept)
    #  --aencoder av_aac --mixdown stereo
    #                             every kept track becomes AAC stereo (mono stays mono); no
    #                             passthrough (no --audio-copy-mask needed -
    #                             copying only happens with a "copy" encoder)
    #  Dual-track: when the probe found an English surround track
    #  and $KeepSurroundTrack is on, Get-AudioArgs replaces the two
    #  options above with an explicit per-track list (AAC stereo
    #  first, surround second - see Get-AudioArgs). No English
    #  surround, or the setting off, keeps the AAC-only selection
    #  above.
    #  --native-language eng      pins the subtitle scan to English
    #  --subtitle ...             explicit English subtitle list (see above)
    #  --subtitle-forced=N --subtitle-burned=N
    #                             force + burn the first listed track (the scan
    #                             track, or the flagged forced track). Note the
    #                             = form: these options take optional arguments,
    #                             so "--subtitle-forced 1" would NOT work.
    if ($KeepAllAudio) {
        # Convert Anyway: the file's own language(s) are the point
        # (e.g. One Piece Japanese audio + English subs), so no
        # --audio-lang-list filter and no forced-sub burn - every
        # audio track becomes AAC stereo and the listed text subtitle
        # tracks ride along soft. Image-based subtitle tracks are
        # excluded by the caller (they cannot be stored soft in MP4).
        $hbArgs = "-i `"$Source`" -o `"$TempOutput`" " +
            "--format av_mp4 --encoder x264 --encoder-preset $VideoPreset " +
            "--encoder-profile $VideoProfile --quality $VideoQuality " +
            "--crop 0:0:0:0 --non-anamorphic --no-markers " +
            "--all-audio --aencoder av_aac --mixdown stereo"
        if ($KeepSubtitleIndexes.Count -gt 0) {
            $hbArgs += " --subtitle $($KeepSubtitleIndexes -join ',')"
        }
        return $hbArgs
    }

    $audioArgs = $null
    if ($null -ne $MediaInfo) { $audioArgs = Get-AudioArgs -MediaInfo $MediaInfo }
    if ($null -eq $audioArgs -and $DecisionEnglish -and $null -ne $MediaInfo) {
        # Decided-English tracks (English-tagged plus the untagged
        # tracks the decision settled, already marked eng in the
        # probe) are selected explicitly - language-list selection
        # might skip an untagged track and produce a silent encode.
        $indexes = @()
        $position = 0
        foreach ($t in @($MediaInfo.AudioTracks)) {
            $position++
            if (-not (Test-IsEnglishLanguage -Language ([string](Get-AudioTrackField -Track $t -Name 'Language')))) { continue }
            $index = $position
            $idx = Get-AudioTrackField -Track $t -Name 'Index'
            if ($null -ne $idx -and [int]$idx -gt 0) { $index = [int]$idx }
            $indexes += $index
        }
        if ($indexes.Count -gt 0) {
            $audioArgs = ("--audio {0} --aencoder av_aac --mixdown stereo" -f ($indexes -join ","))
        }
    }
    if ($null -eq $audioArgs) {
        $audioArgs = "--audio-lang-list $AudioLanguage --all-audio --aencoder av_aac --mixdown stereo"
    }

    $hbArgs = "-i `"$Source`" -o `"$TempOutput`" " +
        "--format av_mp4 --encoder x264 --encoder-preset $VideoPreset " +
        "--encoder-profile $VideoProfile --quality $VideoQuality " +
        "--crop 0:0:0:0 --non-anamorphic --no-markers " +
        "$audioArgs " +
        "--native-language $SubtitleLanguage"

    if ($null -ne $SubtitleArgs.SubtitleList) {
        $hbArgs += " --subtitle $($SubtitleArgs.SubtitleList)"
        if ($null -ne $SubtitleArgs.ForcedIndex) { $hbArgs += " --subtitle-forced=$($SubtitleArgs.ForcedIndex)" }
        if ($null -ne $SubtitleArgs.BurnedIndex) { $hbArgs += " --subtitle-burned=$($SubtitleArgs.BurnedIndex)" }
    }
    return $hbArgs
}

function Save-HandBrakeLogArchive {
    # Copy the HandBrake logs to timestamped files so the next attempt
    # does not overwrite the evidence of this failure. Returns the
    # archived .log path, or $null if there was nothing to archive.
    $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
    $archiveDir = Join-Path $PSScriptRoot "handbrake-failures"
    if (-not (Test-Path $archiveDir)) {
        New-Item -ItemType Directory -Path $archiveDir -Force | Out-Null
    }
    $archivedLog = $null
    foreach ($logFile in @($HandBrakeLog, "$HandBrakeLog.err")) {
        if (Test-Path $logFile) {
            $name = "handbrake-failed-$stamp" + [System.IO.Path]::GetExtension($logFile)
            $dest = Join-Path $archiveDir $name
            try {
                Copy-Item $logFile $dest -Force
                if ($logFile -eq $HandBrakeLog) { $archivedLog = $dest }
            } catch {
                Write-Log ("Could not archive HandBrake log {0}: $_" -f $logFile) "WARN"
            }
        }
    }
    if ($null -ne $archivedLog) {
        Write-Log ("HandBrake logs archived to: {0}" -f $archiveDir)
    }
    return $archivedLog
}

function Move-FileWithRetry {
    param(
        [Parameter(Mandatory = $true)][string]$Source,
        [Parameter(Mandatory = $true)][string]$Destination
    )
    # A cross-drive move is a copy + delete, so a transient network
    # hiccup can fail it. Retry a few times before giving up - a failed
    # move must not cost a full re-encode if a retry would do.
    $attempts = 3
    for ($i = 1; $i -le $attempts; $i++) {
        try {
            Move-Item $Source $Destination -Force
            return $true
        } catch {
            Write-Log ("Move attempt {0}/{1} failed for {2}: $_" -f $i, $attempts, $Source) "WARN"
            if ($i -lt $attempts) {
                Start-Sleep -Seconds 30
            }
        }
    }
    return $false
}

# ---------------------------------------------------------------------
# Progress - read the latest HandBrake encode percent from the tail
# of the HandBrake log (stdout). HandBrake writes progress lines like
# "Encoding: task 1 of 1, 45.23 % (123.45 fps, ...)" separated by
# carriage returns. Returns the percent as a double, or $null when
# there is no progress line yet (or the log cannot be read - a read
# failure must never break an encode, so it is swallowed here).
# ---------------------------------------------------------------------
function ConvertFrom-HandBrakeProgressLine {
    # Pure parser (10.10.0): the latest HandBrake progress in
    # a chunk of HandBrake output, as @{ Percent; Fps;
    # EtaSeconds }, or $null when the chunk carries no
    # progress update. HandBrake separates progress updates
    # with carriage returns, so one chunk may carry several
    # updates - the last one wins. The async output events
    # deliver \r updates as lines; the split here stays
    # defensive for chunks that arrive buffered together.
    # Fps is the current rate (the average when no current
    # rate parses); EtaSeconds is HandBrake's own ETA, $null
    # when HandBrake reports none or a zero ETA early in the
    # encode (the caller estimates from elapsed time then).
    param([AllowEmptyString()][string]$Line)
    if ([string]::IsNullOrEmpty($Line)) { return $null }
    $parts = $Line -split "[\r\n]+"
    for ($i = $parts.Count - 1; $i -ge 0; $i--) {
        $m = [regex]::Match($parts[$i], "Encoding: task \d+ of \d+, (\d+(?:\.\d+)?)\s*%(?:\s*\((\d+(?:\.\d+)?) fps(?:, avg (\d+(?:\.\d+)?) fps)?(?:, ETA (\d+)h\s*(\d+)m\s*(\d+)s)?\))?")
        if ($m.Success) {
            $percent = [double]$m.Groups[1].Value
            $fps = $null
            if ($m.Groups[2].Success) { $fps = [double]$m.Groups[2].Value }
            elseif ($m.Groups[3].Success) { $fps = [double]$m.Groups[3].Value }
            $etaSeconds = $null
            if ($m.Groups[4].Success) {
                $etaSeconds = ([int]$m.Groups[4].Value * 3600) + ([int]$m.Groups[5].Value * 60) + [int]$m.Groups[6].Value
                if ($etaSeconds -eq 0 -and $percent -lt 99) { $etaSeconds = $null }
            }
            return @{ Percent = $percent; Fps = $fps; EtaSeconds = $etaSeconds }
        }
    }
    return $null
}

function Get-HandBrakeProgress {
    # The latest progress line as @{ Percent; Fps; EtaSeconds },
    # or $null when there is no progress line yet (or the log
    # cannot be read - a read failure must never break an
    # encode, so it is swallowed here). HandBrake writes lines
    # like "Encoding: task 1 of 1, 45.23 % (123.45 fps, avg
    # 120.00 fps, ETA 00h 12m 34s)". Fps is the current rate
    # (the average when no current rate parses); EtaSeconds is
    # $null when HandBrake reports no ETA or a zero ETA early in
    # the encode (the caller estimates from elapsed time then).
    try {
        if (-not (Test-Path $HandBrakeLog)) { return $null }
        $fs = [System.IO.File]::Open($HandBrakeLog, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
        try {
            $take = [Math]::Min(8192, $fs.Length)
            $fs.Seek(-$take, [System.IO.SeekOrigin]::End) | Out-Null
            $bytes = New-Object byte[] $take
            $read = $fs.Read($bytes, 0, $take)
            $text = [System.Text.Encoding]::UTF8.GetString($bytes, 0, $read)
        } finally {
            $fs.Dispose()
        }
        return (ConvertFrom-HandBrakeProgressLine -Line $text)
    } catch {
        return $null
    }
}

# Stall watchdog (10.9.0), redesigned after the Dec 8 root
# cause: HandBrake was NOT hung - it reached 74% while the
# progress reporting froze at 22.9% (the poll loop blocked in
# a join-scan walk; HandBrake kept encoding). So the watchdog
# never trusts reporting alone. An encode is stalled only
# when ALL THREE liveness signals are dead past the
# threshold: percent advance, HandBrake log growth, and
# HandBrake CPU activity. A CPU-active encode with stale
# reporting is "reporting delayed" - logged, shown honestly
# on the card, and NEVER killed. Suspended (paused) encodes
# are frozen by design and excluded. The predicate is
# implemented inline in the transport runspace below
# (the $allDead check), where the three signal timestamps
# live.

# Encode-result shape (10.11.0). Patch 12 added the stall
# watchdog and its caller reads $encode.Stalled - but the
# success return never carried the key, and under
# Set-StrictMode -Version Latest a missing hashtable key
# THROWS: live Dec 8 14:47:07, Faces of Death V attempt
# 1/3 "failed" with "The property 'Stalled' cannot be
# found on this object" after HandBrake finished cleanly
# at ~385 fps. Every completed encode would crash the
# same way. One factory now builds every result, the
# caller normalizes defensively, and field reads go
# through a StrictMode-safe helper - a missing key can
# never fail an encode again.
function New-EncodeResult {
    param(
        $ExitCode = -1,
        [bool]$TimedOut = $false,
        [bool]$Stalled = $false,
        $LastPercent = 0.0,
        $Error = $null
    )
    return @{
        ExitCode = $ExitCode
        TimedOut = $TimedOut
        Stalled = $Stalled
        LastPercent = [double]$LastPercent
        Error = $Error
    }
}

function Get-EncodeResultField {
    param($Result, [Parameter(Mandatory = $true)][string]$Name, $Default = $null)
    try {
        if ($Result -is [hashtable]) {
            if ($Result.ContainsKey($Name)) { return $Result[$Name] }
            return $Default
        }
        if ($null -ne $Result -and $null -ne $Result.PSObject.Properties[$Name]) {
            return $Result.$Name
        }
    } catch { }
    return $Default
}

function ConvertTo-EncodeResult {
    param($Result)
    return (New-EncodeResult `
        -ExitCode (Get-EncodeResultField $Result "ExitCode" -1) `
        -TimedOut ([bool](Get-EncodeResultField $Result "TimedOut" $false)) `
        -Stalled ([bool](Get-EncodeResultField $Result "Stalled" $false)) `
        -LastPercent (Get-EncodeResultField $Result "LastPercent" 0.0) `
        -Error (Get-EncodeResultField $Result "Error" $null))
}

function Invoke-HandBrakeEncode {
    param(
        [Parameter(Mandatory = $true)][string]$ArgumentList,
        [Parameter(Mandatory = $true)][string]$DisplayName,
        [string]$SourcePath = ""
    )
    # Now-Encoding progress file (10.3.0): written at 0% before
    # HandBrake starts, updated on the poll below, set Idle in
    # the finally. Best-effort throughout - the writer swallows
    # its own failures.
    $script:EncodingProgressWarned = $false
    $encodeStartedAt = (Get-Date).ToUniversalTime().ToString("o")
    $script:CurrentEncodePath = $SourcePath
    $script:CurrentEncodeStartedAt = $encodeStartedAt
    Write-EncodingProgress -Path $SourcePath -Percent 0 -StartedAt $encodeStartedAt
    # Progress transport (10.11.0). Patch 13 launched
    # HandBrake via .NET async reads, but Register-ObjectEvent
    # actions run on the MAIN runspace: a join-scan walk on
    # the encoder thread queued the output handlers and the
    # 1s timer behind it (live Dec 8: percent advancing in
    # 60-90s steps, "No progress reported for 1m" flashing
    # while HandBrake encoded fine). The whole transport -
    # HandBrake launch, async reads, progress-file writes,
    # CPU witness, stall watchdog - now runs in a DEDICATED
    # runspace with its own event pump. The main thread
    # keeps pause/resume, the hung-encode timeout, and join
    # scans, and consumes snapshots from the synchronized
    # witness hashtable ($encodeSync) - a blocked walk can
    # delay the queue, never the card, and never the
    # watchdog. The watchdog evaluation itself is wrapped:
    # an error inside it logs a WARN (via WatchdogError)
    # and counts as not-stalled - the watchdog can never
    # throw into the encode path (Patch 14 hardening after
    # the 'Stalled' property crash failed a healthy encode).
    $stallThresholdSeconds = [Math]::Max(60.0, [double]$StallWatchdogMinutes * 60.0)
    $stalled = $false
    $transportFailed = $false
    $finalExitCode = $null
    $encodeSync = [hashtable]::Synchronized(@{
        Pid = 0; Suspended = $false; Stalled = $false
        ThresholdSeconds = $stallThresholdSeconds
        LogPath = $HandBrakeLog; ProgressPath = (Get-EncodingProgressFilePath)
        Path = $SourcePath; StartedAt = $encodeStartedAt
        StartedUtc = [datetime]::UtcNow; PausedTotalSeconds = 0.0
        LastPercent = 0.0; LastFps = $null; LastEtaSeconds = $null
        EtaFromHandBrake = $false
        LastPercentAdvanceUtc = [datetime]::UtcNow
        LastLogGrowthUtc = [datetime]::UtcNow
        LastOutputUtc = [datetime]::UtcNow
        LastCpuActivityUtc = [datetime]::UtcNow
        LastCpuSeconds = -1.0; LastLogStamp = ""
        LogStartOffset = [long]0
        LastWrittenPercent = -1.0; LastWriteUtc = [datetime]::MinValue
        HbCpuActive = $true; ReportingDelayed = $false
        Done = $false; ExitCode = $null; TransportReady = $false
        StartError = ""; TransportError = ""; WatchdogError = ""
        ProgressRegex = "Encoding: task \d+ of \d+, (\d+(?:\.\d+)?)\s*%(?:\s*\((\d+(?:\.\d+)?) fps(?:, avg (\d+(?:\.\d+)?) fps)?(?:, ETA (\d+)h\s*(\d+)m\s*(\d+)s)?\))?"
    })
    # Fresh logs per encode (the old redirect truncated
    # them). If a truncate ever fails, LogStartOffset keeps
    # the fallback tail parse out of the previous run's
    # bytes.
    foreach ($hbLogPath in @($HandBrakeLog, "$HandBrakeLog.err")) {
        try {
            $truncateStream = [System.IO.File]::Open($hbLogPath, [System.IO.FileMode]::Create, [System.IO.FileAccess]::Write, [System.IO.FileShare]::ReadWrite)
            $truncateStream.Dispose()
        } catch { }
    }
    try { $encodeSync.LogStartOffset = [long]([System.IO.FileInfo]::new($HandBrakeLog)).Length } catch { }
    # The transport script runs in its own runspace. It is
    # fully self-contained (.NET only; no script functions,
    # no script state): the witnesses arrive through the
    # synchronized hashtable, everything else through
    # runspace variables. Its loop pumps events with a
    # 100ms wait and ticks the progress/watchdog work every
    # ~1s, so chunks land within ~1s even while the main
    # thread is buried in a scan walk.
    $transportScript = @"
`$sync = `$Sync
`$hbOutputAction = {
    `$md = `$Event.MessageData
    `$s = `$md.Sync
    try {
        `$line = `$Event.SourceEventArgs.Data
        if (`$null -eq `$line) { return }
        `$nowUtc = [datetime]::UtcNow
        `$s.LastOutputUtc = `$nowUtc
        `$s.LastLogGrowthUtc = `$nowUtc
        try {
            `$appendStream = [System.IO.File]::Open([string]`$md.LogPath, [System.IO.FileMode]::Append, [System.IO.FileAccess]::Write, [System.IO.FileShare]::ReadWrite)
            try {
                `$bytes = [System.Text.Encoding]::UTF8.GetBytes(`$line + `"``n`")
                `$appendStream.Write(`$bytes, 0, `$bytes.Length)
            } finally { `$appendStream.Dispose() }
        } catch { }
        `$parts = `$line -split `"[\r\n]+`"
        for (`$i = `$parts.Count - 1; `$i -ge 0; `$i--) {
            `$m = [regex]::Match(`$parts[`$i], [string]`$s.ProgressRegex)
            if (`$m.Success) {
                `$percent = [double]`$m.Groups[1].Value
                if (`$percent -gt ([double]`$s.LastPercent + 0.005)) {
                    `$s.LastPercentAdvanceUtc = `$nowUtc
                }
                `$s.LastPercent = `$percent
                if (`$m.Groups[2].Success) { `$s.LastFps = [double]`$m.Groups[2].Value }
                elseif (`$m.Groups[3].Success) { `$s.LastFps = [double]`$m.Groups[3].Value }
                if (`$m.Groups[4].Success) {
                    `$hbEtaSeconds = ([int]`$m.Groups[4].Value * 3600) + ([int]`$m.Groups[5].Value * 60) + [int]`$m.Groups[6].Value
                    if (`$hbEtaSeconds -eq 0 -and `$percent -lt 99) { `$hbEtaSeconds = `$null }
                    if (`$null -ne `$hbEtaSeconds) {
                        `$s.LastEtaSeconds = `$hbEtaSeconds
                        `$s.EtaFromHandBrake = `$true
                    }
                }
                break
            }
        }
    } catch { }
}
try {
    `$proc = New-Object System.Diagnostics.Process
    `$hbStartInfo = New-Object System.Diagnostics.ProcessStartInfo
    `$hbStartInfo.FileName = `$HbExe
    `$hbStartInfo.Arguments = `$HbArgs
    `$hbStartInfo.UseShellExecute = `$false
    `$hbStartInfo.CreateNoWindow = `$true
    `$hbStartInfo.RedirectStandardOutput = `$true
    `$hbStartInfo.RedirectStandardError = `$true
    try { `$hbStartInfo.StandardOutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
    try { `$hbStartInfo.StandardErrorEncoding = [System.Text.Encoding]::UTF8 } catch { }
    `$proc.StartInfo = `$hbStartInfo
    `$stdoutEvent = Register-ObjectEvent -InputObject `$proc -EventName OutputDataReceived -MessageData @{ Sync = `$sync; LogPath = `$StdoutLog } -Action `$hbOutputAction
    `$stderrEvent = Register-ObjectEvent -InputObject `$proc -EventName ErrorDataReceived -MessageData @{ Sync = `$sync; LogPath = `$StderrLog } -Action `$hbOutputAction
    try {
        [void]`$proc.Start()
    } catch {
        `$sync.StartError = `"Could not start HandBrakeCLI: `$_`"
        try { Unregister-Event -SourceIdentifier `$stdoutEvent.Name -ErrorAction SilentlyContinue } catch { }
        try { Unregister-Event -SourceIdentifier `$stderrEvent.Name -ErrorAction SilentlyContinue } catch { }
        `$sync.Done = `$true
        return
    }
    `$sync.Pid = `$proc.Id
    `$proc.BeginOutputReadLine()
    `$proc.BeginErrorReadLine()
    `$sync.TransportReady = `$true
    `$tickWatch = [System.Diagnostics.Stopwatch]::StartNew()
    while (-not `$proc.WaitForExit(100)) {
        if (`$tickWatch.ElapsedMilliseconds -lt 900) { continue }
        `$tickWatch.Restart()
        try {
            `$nowUtc = [datetime]::UtcNow
            # --- HandBrake log tail: percent + growth witness
            `$percent = `$null; `$fps = `$null; `$etaSeconds = `$null
            try {
                `$logItem = [System.IO.FileInfo]::new([string]`$sync.LogPath)
                if (`$logItem.Exists) {
                    `$stamp = `"{0}|{1}`" -f `$logItem.Length, `$logItem.LastWriteTimeUtc.Ticks
                    if (`$stamp -ne [string]`$sync.LastLogStamp) {
                        `$sync.LastLogStamp = `$stamp
                        `$sync.LastLogGrowthUtc = `$nowUtc
                    }
                    `$fs = [System.IO.File]::Open([string]`$sync.LogPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
                    try {
                        `$available = `$fs.Length - [long]`$sync.LogStartOffset
                        if (`$available -lt 0) { `$available = `$fs.Length; `$sync.LogStartOffset = [long]0 }
                        `$take = [Math]::Min(8192, `$available)
                        if (`$take -gt 0) {
                            `$fs.Seek(-`$take, [System.IO.SeekOrigin]::End) | Out-Null
                            `$bytes = New-Object byte[] `$take
                            `$read = `$fs.Read(`$bytes, 0, `$take)
                            `$text = [System.Text.Encoding]::UTF8.GetString(`$bytes, 0, `$read)
                            `$parts = `$text -split `"[\r\n]+`"
                            for (`$i = `$parts.Count - 1; `$i -ge 0; `$i--) {
                                `$m = [regex]::Match(`$parts[`$i], [string]`$sync.ProgressRegex)
                                if (`$m.Success) {
                                    `$percent = [double]`$m.Groups[1].Value
                                    if (`$m.Groups[2].Success) { `$fps = [double]`$m.Groups[2].Value }
                                    elseif (`$m.Groups[3].Success) { `$fps = [double]`$m.Groups[3].Value }
                                    if (`$m.Groups[4].Success) {
                                        `$etaSeconds = ([int]`$m.Groups[4].Value * 3600) + ([int]`$m.Groups[5].Value * 60) + [int]`$m.Groups[6].Value
                                        if (`$etaSeconds -eq 0 -and `$percent -lt 99) { `$etaSeconds = `$null }
                                    }
                                    break
                                }
                            }
                        }
                    } finally { `$fs.Dispose() }
                }
            } catch { }
            if (`$null -ne `$percent) {
                # Fallback witness only: the async handlers are
                # primary, so the tail parse may advance the
                # percent but never regress it.
                if (`$percent -gt ([double]`$sync.LastPercent + 0.005)) {
                    `$sync.LastPercentAdvanceUtc = `$nowUtc
                    `$sync.LastPercent = `$percent
                }
                if (`$null -ne `$fps) { `$sync.LastFps = `$fps }
                if (`$null -ne `$etaSeconds) {
                    `$sync.LastEtaSeconds = `$etaSeconds
                    `$sync.EtaFromHandBrake = `$true
                }
            }
            if (-not [bool]`$sync.EtaFromHandBrake) {
                `$currentPercent = [double]`$sync.LastPercent
                if (`$currentPercent -gt 0.5 -and `$currentPercent -lt 100) {
                    `$effective = [Math]::Max(1.0, (`$nowUtc - [datetime]`$sync.StartedUtc).TotalSeconds - [double]`$sync.PausedTotalSeconds)
                    `$sync.LastEtaSeconds = [int](`$effective * (100 - `$currentPercent) / `$currentPercent)
                }
            }
            # --- CPU witness
            try {
                `$hbProc = [System.Diagnostics.Process]::GetProcessById([int]`$sync.Pid)
                `$cpuNow = `$hbProc.TotalProcessorTime.TotalSeconds
                if ([double]`$sync.LastCpuSeconds -ge 0 -and (`$cpuNow - [double]`$sync.LastCpuSeconds) -gt 0.2) {
                    `$sync.LastCpuActivityUtc = `$nowUtc
                }
                `$sync.LastCpuSeconds = `$cpuNow
            } catch { }
            `$sync.HbCpuActive = ((`$nowUtc - [datetime]`$sync.LastCpuActivityUtc).TotalSeconds -lt 30)
            `$sync.ReportingDelayed = ((-not `$sync.Suspended) -and
                ((`$nowUtc - [datetime]`$sync.LastPercentAdvanceUtc).TotalSeconds -gt 60) -and
                [bool]`$sync.HbCpuActive)
            # --- progress file (atomic temp + replace).
            # Heartbeat marks a write carrying no new percent:
            # reporting is alive, the percent is unchanged.
            try {
                `$name = [System.IO.Path]::GetFileName([string]`$sync.Path)
                `$isHeartbeat = ([double]`$sync.LastPercent -le ([double]`$sync.LastWrittenPercent + 0.005))
                `$payload = [ordered]@{
                    State = `$(if (`$sync.Suspended) { `"Paused`" } else { `"Encoding`" })
                    Path = [string]`$sync.Path
                    Name = `$name
                    Percent = [Math]::Round([double]`$sync.LastPercent, 2)
                    Fps = `$sync.LastFps
                    EtaSeconds = `$sync.LastEtaSeconds
                    StartedAt = [string]`$sync.StartedAt
                    UpdatedAt = `$nowUtc.ToString(`"o`")
                    Heartbeat = [bool]`$isHeartbeat
                    LastProgressUtc = ([datetime]`$sync.LastPercentAdvanceUtc).ToString(`"o`")
                    Transport = `"dotnet-async-runspace`"
                    HbCpuActive = [bool]`$sync.HbCpuActive
                    ReportingDelayed = [bool]`$sync.ReportingDelayed
                }
                `$json = `$payload | ConvertTo-Json
                `$tmpPath = ([string]`$sync.ProgressPath) + `".tmp-`" + [System.Diagnostics.Process]::GetCurrentProcess().Id
                [System.IO.File]::WriteAllText(`$tmpPath, `$json)
                # Atomic replace, .NET Framework-safe: the
                # 3-argument File.Move overwrite overload is
                # .NET Core only and would throw on Windows
                # PowerShell 5.1; a null File.Replace
                # backup also throws, so the backup path is
                # real and deleted right after.
                if ([System.IO.File]::Exists([string]`$sync.ProgressPath)) {
                    `$backupPath = `$tmpPath + `".old`"
                    [System.IO.File]::Replace(`$tmpPath, [string]`$sync.ProgressPath, `$backupPath)
                    try { [System.IO.File]::Delete(`$backupPath) } catch { }
                } else {
                    [System.IO.File]::Move(`$tmpPath, [string]`$sync.ProgressPath)
                }
                `$sync.LastWrittenPercent = [double]`$sync.LastPercent
                `$sync.LastWriteUtc = `$nowUtc
            } catch { }
            # --- watchdog: kill only when ALL signals are
            # dead. Wrapped so an evaluation error can never
            # fail the encode: it records WatchdogError (the
            # main thread logs one WARN) and counts as
            # not-stalled.
            try {
                if (-not `$sync.Suspended) {
                    `$threshold = [double]`$sync.ThresholdSeconds
                    `$allDead = (((`$nowUtc - [datetime]`$sync.LastPercentAdvanceUtc).TotalSeconds -ge `$threshold) -and
                                ((`$nowUtc - [datetime]`$sync.LastLogGrowthUtc).TotalSeconds -ge `$threshold) -and
                                ((`$nowUtc - [datetime]`$sync.LastCpuActivityUtc).TotalSeconds -ge `$threshold))
                    if (`$allDead) {
                        try { [System.Diagnostics.Process]::GetProcessById([int]`$sync.Pid).Kill() } catch { }
                        `$sync.Stalled = `$true
                    }
                }
            } catch {
                `$sync.WatchdogError = `$_.Exception.Message
            }
        } catch { }
    }
    # Flush async readers, capture the exit code BEFORE
    # Dispose (a disposed Process reads ExitCode as empty),
    # then unregister and dispose.
    try { `$proc.WaitForExit() } catch { }
    try { `$sync.ExitCode = `$proc.ExitCode } catch { }
    try { Unregister-Event -SourceIdentifier `$stdoutEvent.Name -ErrorAction SilentlyContinue } catch { }
    try { Unregister-Event -SourceIdentifier `$stderrEvent.Name -ErrorAction SilentlyContinue } catch { }
    try { `$proc.Dispose() } catch { }
} catch {
    `$sync.TransportError = `$_.Exception.Message
}
`$sync.Done = `$true
"@
    $transportRunspace = [runspacefactory]::CreateRunspace()
    $transportRunspace.ApartmentState = "MTA"
    $transportRunspace.ThreadOptions = "ReuseThread"
    $transportRunspace.Open()
    $transportRunspace.SessionStateProxy.SetVariable("Sync", $encodeSync)
    $transportRunspace.SessionStateProxy.SetVariable("HbExe", $HandBrakeCLI)
    $transportRunspace.SessionStateProxy.SetVariable("HbArgs", $ArgumentList)
    $transportRunspace.SessionStateProxy.SetVariable("StdoutLog", $HandBrakeLog)
    $transportRunspace.SessionStateProxy.SetVariable("StderrLog", "$HandBrakeLog.err")
    $transportPs = [powershell]::Create()
    $transportPs.Runspace = $transportRunspace
    [void]$transportPs.AddScript($transportScript)
    $transportHandle = $transportPs.BeginInvoke()
    # Wait for HandBrake to actually start (or fail): the
    # pause/timeout machinery below needs the Pid.
    $readyWatch = [System.Diagnostics.Stopwatch]::StartNew()
    while (-not $encodeSync.TransportReady -and -not $encodeSync.Done -and $readyWatch.ElapsedMilliseconds -lt 15000) {
        [System.Threading.Thread]::Sleep(50)
    }
    if (-not [string]::IsNullOrEmpty([string]$encodeSync.StartError)) {
        try { [void]$transportPs.EndInvoke($transportHandle) } catch { }
        try { $transportPs.Dispose() } catch { }
        try { $transportRunspace.Dispose() } catch { }
        Clear-EncodingProgress
        return (New-EncodeResult -ExitCode -1 -Error ([string]$encodeSync.StartError))
    }
    if (-not $encodeSync.TransportReady -and -not $encodeSync.Done) {
        $encodeSync.TransportError = "progress transport did not start within 15s"
    }
    $timeoutMs = [int]($HandBrakeTimeoutHours * 3600000)
    $stopwatch = [System.Diagnostics.Stopwatch]::StartNew()
    $activity = ("Encoding: {0}" -f $DisplayName)
    $timedOut = $false
    $lastPercent = 0.0
    $lastFps = $null
    $lastEtaSeconds = $null
    # Pause (10.4.0): the main loop owns the suspend. While
    # suspended the timeout clock is frozen (paused time
    # never counts toward the hung-encode timeout) and the
    # transport writes the Paused progress state. Resume
    # continues the same HandBrake process - no restart, no
    # lost work.
    $suspended = $false
    $pausedTotalSeconds = 0.0
    $pauseStartedAt = $null
    $lastJoinPollAt = [datetime]::MinValue
    $lastDelayedWarnAt = [datetime]::MinValue
    $watchdogWarned = $false
    $lastDelayedWarnAt = [datetime]::MinValue
    try {
        while (-not $encodeSync.Done) {
            # The transport runspace owns HandBrake and the
            # progress writes; this loop only consumes
            # snapshots (pause, timeout, join scans), so a
            # blocked join scan below can delay the queue,
            # never the card (10.11.0).
            [System.Threading.Thread]::Sleep(100)
            $pauseWanted = Test-PauseRequested
            if ($pauseWanted -and -not $suspended) {
                if (Suspend-ProcessTree -RootPid ([int]$encodeSync.Pid)) {
                    $suspended = $true
                    $pauseStartedAt = Get-Date
                    Write-Log ("Paused: encode suspended in place at {0:N1}% ({1}). HandBrake is frozen; resume continues this encode." -f $lastPercent, $DisplayName)
                } else {
                    Write-Log "Paused: could not suspend HandBrake; holding progress reporting until resume (the encode itself continues)." "WARN"
                    $suspended = $true
                    $pauseStartedAt = Get-Date
                }
            } elseif (-not $pauseWanted -and $suspended) {
                [void](Resume-ProcessTree -RootPid ([int]$encodeSync.Pid))
                if ($null -ne $pauseStartedAt) {
                    $pausedTotalSeconds += ((Get-Date) - $pauseStartedAt).TotalSeconds
                    $pauseStartedAt = $null
                }
                $suspended = $false
                Write-Log ("Resumed: encode continuing at {0:N1}% ({1})." -f $lastPercent, $DisplayName)
            }
            $pausedNowSeconds = $pausedTotalSeconds
            if ($suspended -and $null -ne $pauseStartedAt) {
                $pausedNowSeconds += ((Get-Date) - $pauseStartedAt).TotalSeconds
            }
            $effectiveMs = $stopwatch.ElapsedMilliseconds - [int]($pausedNowSeconds * 1000)
            if (-not $suspended -and $effectiveMs -ge $timeoutMs) {
                try { [System.Diagnostics.Process]::GetProcessById([int]$encodeSync.Pid).Kill() } catch { }
                $timedOut = $true
                break
            }
            $encodeSync.Suspended = $suspended
            $encodeSync.PausedTotalSeconds = $pausedNowSeconds
            $lastPercent = [double]$encodeSync.LastPercent
            if ($encodeSync.Stalled) {
                $stalled = $true
                Write-Log ("STALL WATCHDOG: HandBrake dead on every signal (no percent advance, no log growth, no CPU activity for {0:N0}s) at {1:N1}% ({2}) - killed. Elapsed {3:N0}s." -f $stallThresholdSeconds, $lastPercent, $DisplayName, ($effectiveMs / 1000.0)) "ERROR"
                break
            }
            if (-not $watchdogWarned -and -not [string]::IsNullOrEmpty([string]$encodeSync.WatchdogError)) {
                $watchdogWarned = $true
                Write-Log ("Stall watchdog evaluation error ignored - the encode continues (watchdog errors never fail an encode): {0} ({1})." -f $encodeSync.WatchdogError, $DisplayName) "WARN"
            }
            if (-not [string]::IsNullOrEmpty([string]$encodeSync.TransportError)) {
                $transportFailed = $true
                Write-Log ("Progress transport failed - killing HandBrake so the queue moves on: {0} ({1})." -f $encodeSync.TransportError, $DisplayName) "ERROR"
                try { [System.Diagnostics.Process]::GetProcessById([int]$encodeSync.Pid).Kill() } catch { }
                break
            }
            if ($encodeSync.ReportingDelayed -and (((Get-Date) - $lastDelayedWarnAt).TotalMinutes -ge 5)) {
                $lastDelayedWarnAt = Get-Date
                Write-Log ("Progress reporting delayed - encode still running (HandBrake CPU active) at {0:N1}% ({1}). No kill: the watchdog acts only when every signal is dead." -f $lastPercent, $DisplayName) "WARN"
            }
            if ($suspended) {
                # The timer writes the Paused progress state.
                Write-Progress -Activity $activity -Status ("Paused at {0:N1}%" -f $lastPercent) -PercentComplete ([int][Math]::Floor($lastPercent))
                continue
            }
            # (10.9.0: the in-loop HandBrake progress read is
            # gone - the timer parses the log tail and owns
            # $encodeSync.LastPercent, read above.)
            # Progress writes belong to the transport
            # runspace (10.11.0), never to this loop - a
            # blocked join scan below can delay the queue,
            # not the card.
            Write-Progress -Activity $activity -Status ("{0:N1}% complete" -f $lastPercent) -PercentComplete ([int][Math]::Floor($lastPercent))
            # Scan during processing (10.4.0): every ~60s of
            # wall-clock encode time, look for arrivals and join
            # them to the queue. The due check runs every tick
            # regardless of HandBrake output flow, and the
            # full-walk fallback is time-boxed (10.9.0).
            if (((Get-Date) - $lastJoinPollAt).TotalSeconds -ge 60) {
                $lastJoinPollAt = Get-Date
                try { [void](Invoke-JoinScan -Reason "encode poll") } catch {
                    Write-Log "Join scan (encode poll) failed: $_" "WARN"
                }
            }
        }
    } finally {
        if ($suspended) {
            # Never leave a suspended HandBrake behind (timeout
            # kill, encoder stop): resume first, then the normal
            # exit paths own it.
            try { [void](Resume-ProcessTree -RootPid ([int]$encodeSync.Pid)) } catch { }
            $suspended = $false
        }
        Write-Progress -Activity $activity -Completed
        # Stop the transport first (10.11.0): the runspace
        # finishes on its own when HandBrake exits (Done).
        # On timeout/stall/transport-failure paths HandBrake
        # was killed above, so Done follows within seconds;
        # wait for it (bounded), then collect the exit code
        # the transport captured before disposing its
        # Process - only then may the Decoding/Clear write
        # land, so no late transport tick can overwrite it
        # with Encoding.
        $doneWatch = [System.Diagnostics.Stopwatch]::StartNew()
        while (-not $encodeSync.Done -and $doneWatch.ElapsedMilliseconds -lt 15000) {
            [System.Threading.Thread]::Sleep(50)
        }
        if (-not $encodeSync.Done) {
            try { [System.Diagnostics.Process]::GetProcessById([int]$encodeSync.Pid).Kill() } catch { }
            $doneWatch.Restart()
            while (-not $encodeSync.Done -and $doneWatch.ElapsedMilliseconds -lt 5000) {
                [System.Threading.Thread]::Sleep(50)
            }
        }
        $finalExitCode = $encodeSync.ExitCode
        try { [void]$transportPs.EndInvoke($transportHandle) } catch { }
        try { $transportPs.Dispose() } catch { }
        try { $transportRunspace.Dispose() } catch { }
        # 10.5.0: HandBrake exiting is not the chain ending -
        # decode check and placement follow. Report Decoding;
        # the batch loop clears progress after the file settles.
        # A timed-out (killed) encode settles immediately.
        if ($timedOut -or $stalled -or $transportFailed) { Clear-EncodingProgress } else { Write-DecodingProgress }
    }
    if ($timedOut) {
        return (New-EncodeResult -ExitCode -1 -TimedOut $true -LastPercent ([double]$encodeSync.LastPercent) -Error "Encode exceeded the $($HandBrakeTimeoutHours)h timeout and was killed")
    }
    if ($stalled) {
        return (New-EncodeResult -ExitCode -1 -Stalled $true -LastPercent ([double]$encodeSync.LastPercent) -Error ("HandBrake stalled at {0:N1}% (no percent advance, no log growth, no CPU activity for {1} minute(s)) and was killed by the stall watchdog" -f [double]$encodeSync.LastPercent, $StallWatchdogMinutes))
    }
    if ($transportFailed) {
        return (New-EncodeResult -ExitCode -1 -LastPercent ([double]$encodeSync.LastPercent) -Error ("Progress transport failed during the encode: {0}" -f $encodeSync.TransportError))
    }
    # The exit code was captured by the transport before it
    # disposed its Process (a disposed Process reads
    # ExitCode as empty). A null code here means the capture
    # itself failed; the caller judges by the output file
    # then (a null code must NOT count as failure). Every
    # return carries the full result shape (10.11.0): the
    # missing Stalled key crashed completed encodes under
    # StrictMode (Faces of Death V, Dec 8 14:47:07).
    return (New-EncodeResult -ExitCode $finalExitCode -LastPercent ([double]$encodeSync.LastPercent))
}

# ---------------------------------------------------------------------
# Verification - the output must pass EVERY check before the original
# is touched.
# ---------------------------------------------------------------------

# Decided-output language tag. A conversion run under a re-tag
# decision (untagged source honored as English) inherits the
# source's missing tag, so the placed .mp4 probes untagged and
# queues a fresh prompt. After HandBrake succeeds and before
# placement, a decided output is stream-copy re-tagged to eng (the
# Confirm-ReTag technique) and verified by ffprobe. Any failure
# logs WARN and placement proceeds anyway - the prompt catches it
# exactly as before; the tag step never blocks placement.
# Non-decided files never call this.
function Invoke-DecidedOutputRetag {
    param([Parameter(Mandatory = $true)][string]$OutputPath)
    $tmpPath = "$OutputPath.retag.tmp.mp4"
    try {
        $before = Get-MediaInfo -Path $OutputPath
        if ($null -ne $before -and $before.HasEnglishAudio) {
            $untagged = @($before.AudioTracks | Where-Object { [string]::IsNullOrEmpty($_.Language) }).Count
            if ($untagged -eq 0) {
                Write-Log ("Decided output already probes English - no re-tag needed: {0}" -f [System.IO.Path]::GetFileName($OutputPath))
                return $true
            }
        }
        if (Test-Path -LiteralPath $tmpPath) { Remove-Item -LiteralPath $tmpPath -Force }
        $ffArgs = @("-y", "-v", "error", "-nostdin", "-i", $OutputPath, "-map", "0", "-c", "copy", "-metadata:s:a", "language=eng", $tmpPath)
        $ffOut = & $FFmpeg @ffArgs 2>&1
        if (-not (Test-Path -LiteralPath $tmpPath) -or (Get-Item -LiteralPath $tmpPath).Length -le 0) {
            $detail = ""
            if ($null -ne $ffOut) { $detail = ": " + (($ffOut | Select-Object -First 3) -join " | ") }
            Write-Log ("Decided-output re-tag produced no file for {0}{1} - placing untagged; the prompt will catch it." -f [System.IO.Path]::GetFileName($OutputPath), $detail) "WARN"
            return $false
        }
        $after = Get-MediaInfo -Path $tmpPath
        $ok = $false
        if ($null -ne $after -and $after.HasEnglishAudio) {
            $stillUntagged = @($after.AudioTracks | Where-Object { [string]::IsNullOrEmpty($_.Language) }).Count
            if ($stillUntagged -eq 0) { $ok = $true }
        }
        if (-not $ok) {
            Write-Log ("Decided-output re-tag did not verify as English for {0} - placing untagged; the prompt will catch it." -f [System.IO.Path]::GetFileName($OutputPath)) "WARN"
            try { Remove-Item -LiteralPath $tmpPath -Force } catch { }
            return $false
        }
        Move-Item -LiteralPath $tmpPath -Destination $OutputPath -Force
        Write-Log ("Decided output re-tagged as English (verified by ffprobe): {0}" -f [System.IO.Path]::GetFileName($OutputPath))
        return $true
    } catch {
        Write-Log ("Decided-output re-tag failed for {0}: {1} - placing untagged; the prompt will catch it." -f [System.IO.Path]::GetFileName($OutputPath), $_.Exception.Message) "WARN"
        try { if (Test-Path -LiteralPath $tmpPath) { Remove-Item -LiteralPath $tmpPath -Force } } catch { }
        return $false
    }
}

function Test-OutputValid {
    param(
        [Parameter(Mandatory = $true)]$SourceInfo,
        [Parameter(Mandatory = $true)][System.IO.FileInfo]$SourceFile,
        [Parameter(Mandatory = $true)][string]$OutputPath
    )

    if (-not (Test-Path $OutputPath)) {
        return @{ Valid = $false; Reason = "output file does not exist" }
    }
    $out = Get-Item $OutputPath
    if ($out.Length -le 0) {
        return @{ Valid = $false; Reason = "output file is empty (0 bytes)" }
    }

    # Sane size: at least $MinOutputSizeMB, and at least $MinOutputSizeRatio of the source.
    $minBytes = [Math]::Max([long]($MinOutputSizeMB * 1MB), [long]($SourceFile.Length * $MinOutputSizeRatio))
    if ($out.Length -lt $minBytes) {
        return @{ Valid = $false; Reason = ("output is suspiciously small ({0:N1} MB, minimum {1:N1} MB)" -f ($out.Length / 1MB), ($minBytes / 1MB)) }
    }

    $outInfo = Get-MediaInfo -Path $OutputPath
    if ($null -eq $outInfo) {
        return @{ Valid = $false; Reason = "ffprobe could not read the output file" }
    }
    if (-not $outInfo.HasVideo) {
        return @{ Valid = $false; Reason = "output has no video stream" }
    }
    if (-not $outInfo.HasAudio) {
        return @{ Valid = $false; Reason = "output has no audio stream" }
    }

    # Audio must match the recipe (AAC mono/stereo plus at most one
    # AC3/EAC3 surround track). This catches a HandBrake surprise (a
    # fallback that produced AAC 5.1, a passthrough that landed as
    # DTS) BEFORE placement, so the file retries/flags instead of
    # placing a converted file the replace-verify would refuse
    # forever.
    $audioReason = Test-AudioTracksSane -AudioTracks $outInfo.AudioTracks
    if ($null -ne $audioReason) {
        return @{ Valid = $false; Reason = ("output audio is not the recipe: {0}" -f $audioReason) }
    }

    # Duration must match the source within tolerance (skipped if unknown).
    if ($null -ne $SourceInfo.DurationSeconds -and $null -ne $outInfo.DurationSeconds) {
        $diff = [Math]::Abs($SourceInfo.DurationSeconds - $outInfo.DurationSeconds)
        if ($diff -gt $DurationToleranceSeconds) {
            return @{ Valid = $false; Reason = ("duration mismatch: source {0:N1}s vs output {1:N1}s (tolerance {2}s)" -f $SourceInfo.DurationSeconds, $outInfo.DurationSeconds, $DurationToleranceSeconds) }
        }
    } else {
        Write-Log "Duration check skipped (duration unknown for source or output)" "WARN"
    }

    # Optional full decode check: re-read the whole output with ffmpeg.
    # Catches corruption the metadata checks miss. Off by default (slow).
    if ($EnableDecodeCheck) {
        Write-DecodingProgress
        Write-Log "Decode check running on $OutputPath ..."
        $ffArgs = @("-v", "error", "-nostdin", "-xerror", "-i", $OutputPath, "-f", "null", "-")
        try {
            $decodeErrors = & $FFmpeg @ffArgs 2>&1
        } catch {
            return @{ Valid = $false; Reason = "decode check threw an exception: $_" }
        }
        if ($LASTEXITCODE -ne 0 -or $null -ne $decodeErrors) {
            $detail = ""
            if ($null -ne $decodeErrors) { $detail = ": " + (($decodeErrors | Select-Object -First 3) -join " | ") }
            return @{ Valid = $false; Reason = "decode check found errors in the output$detail" }
        }
        Write-Log "Decode check passed."
    }

    return @{ Valid = $true; Reason = $null }
}

# ---------------------------------------------------------------------
# Candidate scan - oldest eligible file first
# ---------------------------------------------------------------------
function Get-EligibleFiles {
    param(
        [Parameter(Mandatory = $true)]$State,
        [Parameter(Mandatory = $true)]$ProcessedKeys,
        [Parameter(Mandatory = $true)]$FlaggedKeys,
        [Parameter(Mandatory = $true)]$RetryCounts,
        [Parameter(Mandatory = $false)]$PendingKeys = @{},
        # 10.9.0: join scans pass a deadline so a slow share can
        # never freeze the encode poll (and the stall watchdog
        # riding it). 0 = no deadline (the main scan).
        [int]$WalkDeadlineSeconds = 0
    )
    $walkStartedAt = Get-Date

    $outputRoot = $null
    if (-not $OutputFolder.StartsWith("FILL-IN")) {
        $outputRoot = $OutputFolder.TrimEnd("\")
    }

    # Collect EVERY eligible file in one scan instead of returning
    # the first one. The caller works through the whole batch before
    # scanning again - one full-library scan + state load/save per
    # file stalls the queue. Order: folders in $WatchFolders order,
    # oldest first within each folder.
    $eligible = @()

    foreach ($folder in $WatchFolders) {
        if ($WalkDeadlineSeconds -gt 0 -and ((Get-Date) - $walkStartedAt).TotalSeconds -ge $WalkDeadlineSeconds) {
            Write-Log ("Eligible-files walk time-boxed at {0}s - returning {1} file(s) found so far; the next scan continues the walk." -f $WalkDeadlineSeconds, $eligible.Count) "WARN"
            break
        }
        if ($folder.StartsWith("FILL-IN")) { continue }
        $folder = $folder.TrimEnd("\")
        if (-not (Test-Path $folder)) { continue }

        $files = @()
        try {
            $files = Get-ChildItem -Path $folder -Recurse -File -ErrorAction Stop |
                Where-Object { $MediaExtensions -contains $_.Extension.ToLowerInvariant() } |
                Where-Object { $_.Name -notlike "*sample*" } |
                Sort-Object LastWriteTimeUtc
        } catch {
            Write-Log "Could not scan $folder : $_" "WARN"
            continue
        }

        foreach ($file in $files) {
            # Never process files sitting inside the output folder itself.
            if ($null -ne $outputRoot -and $file.FullName.StartsWith($outputRoot, [System.StringComparison]::OrdinalIgnoreCase)) { continue }

            $key = Get-FileKey -File $file
            if ($ProcessedKeys.ContainsKey($key)) { continue }
            if ($FlaggedKeys.ContainsKey($key)) { continue }
            if ($PendingKeys.ContainsKey($key)) { continue }  # waiting on the user's Y/A/N/Q, not on the encoder
            if ($RetryCounts.ContainsKey($key) -and $RetryCounts[$key] -ge $MaxRetries) { continue }
            if (Test-TrustedOutputExcluded -State $State -File $file) { continue }
            if (-not (Test-FileStable -File $file)) { continue }
            if (Test-FileLocked -Path $file.FullName) { continue }

            $eligible += @{ File = $file; WatchFolder = $folder; Key = $key }
        }
    }
    # Recently-aired episodes first (see Sort-QueueByRecentPriority).
    # With the window at 0 the order above is returned untouched.
    $eligible = @(Sort-QueueByRecentPriority -Candidates $eligible)
    return $eligible
}

# ---------------------------------------------------------------------
# Queue priority: episodes aired within $RecentEpisodePriorityDays
# encode ahead of movies and backfill. People watch a new episode
# tonight; movies and old episodes get planned. Air date is the
# signal, not arrival time - a backfill pack also arrives today.
# Resolution reuses the Resolve-ArrTarget matching machinery
# (Get-EpisodePairsFromName / Get-AirDateFromName name parsing,
# Get-SonarrSeries, series path/title match, includeEpisodeFile
# episode lists) but is read-only and never blocks encoding: any
# failure leaves the file in the standard tier. Air dates cache per
# run by episode id and episode lists per series (refreshed once on
# a match miss, so an episode added mid-run still resolves), so a
# season pack costs one lookup per episode, not per loop.
# ---------------------------------------------------------------------

function ConvertTo-AirDateUtcOrNull {
    param([Parameter(Mandatory = $true)]$Episode)
    # Handle the raw JSON value by type BEFORE any string cast.
    # PS 5.1 ConvertFrom-Json leaves ISO dates as strings, but PS 7
    # parses them into [datetime] (Kind=Utc for a Z suffix); a
    # [string] cast drops the Kind and a later Parse re-reads the
    # wall time as local, shifting the instant by the UTC offset.
    $rawValue = Get-JsonProperty $Episode 'airDateUtc'
    if ($null -ne $rawValue) {
        $utc = $null
        if ($rawValue -is [DateTimeOffset]) {
            $utc = $rawValue.UtcDateTime
        } elseif ($rawValue -is [datetime]) {
            if ($rawValue.Kind -eq [DateTimeKind]::Utc) {
                $utc = $rawValue
            } elseif ($rawValue.Kind -eq [DateTimeKind]::Local) {
                $utc = $rawValue.ToUniversalTime()
            } else {
                $utc = [datetime]::SpecifyKind($rawValue, [DateTimeKind]::Utc)
            }
        } else {
            $raw = [string]$rawValue
            if (-not [string]::IsNullOrWhiteSpace($raw)) {
                try {
                    $dto = [DateTimeOffset]::Parse($raw, [Globalization.CultureInfo]::InvariantCulture)
                    $utc = $dto.UtcDateTime
                } catch { }
            }
        }
        if ($null -ne $utc) {
            return @{ Utc = $utc; Text = $utc.ToString("yyyy-MM-dd") }
        }
    }
    $rawDate = [string](Get-JsonProperty $Episode 'airDate')
    if ($rawDate -match '^\d{4}-\d{2}-\d{2}$') {
        try {
            $d = [datetime]::ParseExact($rawDate, "yyyy-MM-dd", [Globalization.CultureInfo]::InvariantCulture)
            return @{ Utc = [datetime]::SpecifyKind($d, [DateTimeKind]::Utc); Text = $rawDate }
        } catch { }
    }
    return $null
}

function Get-SonarrEpisodeList {
    param(
        [Parameter(Mandatory = $true)][int]$SeriesId,
        [switch]$Refresh
    )
    if (-not $Refresh -and $script:SonarrEpisodeListCache.ContainsKey($SeriesId)) {
        return @{ Ok = $true; Episodes = @($script:SonarrEpisodeListCache[$SeriesId]); FromCache = $true; Error = "" }
    }
    $r = Invoke-ArrApi -Kind Sonarr -Method Get -Path "/api/v3/episode?seriesId=$SeriesId&includeEpisodeFile=true"
    if (-not $r.Ok) { return @{ Ok = $false; Episodes = @(); FromCache = $false; Error = [string]$r.Error } }
    $list = @($r.Data)
    $script:SonarrEpisodeListCache[$SeriesId] = $list
    return @{ Ok = $true; Episodes = $list; FromCache = $false; Error = "" }
}

function Resolve-EpisodeAirDate {
    param([Parameter(Mandatory = $true)][string]$Path)
    $slash = $Path.LastIndexOf("\")
    $name = if ($slash -ge 0) { $Path.Substring($slash + 1) } else { $Path }
    $dir = if ($slash -ge 0) { $Path.Substring(0, $slash) } else { "" }
    $pairs = @(Get-EpisodePairsFromName -Name $name)
    $airDateName = ""
    if ($pairs.Count -eq 0) { $airDateName = Get-AirDateFromName -Name $name }
    if ($pairs.Count -eq 0 -and $airDateName.Length -eq 0) {
        return @{ Outcome = "NotTv"; EpisodeIds = @(); AirDateUtc = $null; AirDateText = ""; Error = "" }
    }
    if (-not (Test-ArrConfigured -Kind Sonarr)) {
        return @{ Outcome = "Error"; EpisodeIds = @(); AirDateUtc = $null; AirDateText = ""; Error = "Sonarr API key not configured" }
    }
    $seriesList = Get-SonarrSeries
    if ($null -eq $seriesList) {
        return @{ Outcome = "Error"; EpisodeIds = @(); AirDateUtc = $null; AirDateText = ""; Error = "Sonarr series list unavailable" }
    }
    # Same series match as Resolve-ArrTarget: longest series
    # path that prefixes the file's folder, then a
    # show-folder title fallback.
    $series = $null
    $bestLen = -1
    foreach ($s in $seriesList) {
        $sp = Get-JsonProperty $s 'path'
        if ([string]::IsNullOrWhiteSpace([string]$sp)) { continue }
        $sp = ([string]$sp).TrimEnd("\")
        if (($dir -eq $sp -or $dir.StartsWith($sp + "\", [System.StringComparison]::OrdinalIgnoreCase)) -and $sp.Length -gt $bestLen) {
            $series = $s; $bestLen = $sp.Length
        }
    }
    if ($null -eq $series) {
        $folders = @()
        $d = $dir
        for ($i = 0; $i -lt 3 -and $d.Length -gt 0; $i++) {
            $idx = $d.LastIndexOf("\")
            $leaf = if ($idx -ge 0) { $d.Substring($idx + 1) } else { $d }
            $folders += ConvertTo-TitleKey $leaf
            if ($idx -lt 0) { break }
            $d = $d.Substring(0, $idx)
        }
        foreach ($s in $seriesList) {
            $tk = ConvertTo-TitleKey ([string](Get-JsonProperty $s 'title'))
            if ($tk.Length -gt 0 -and $folders -contains $tk) { $series = $s; break }
        }
    }
    if ($null -eq $series) {
        return @{ Outcome = "NotFound"; EpisodeIds = @(); AirDateUtc = $null; AirDateText = ""; Error = "" }
    }
    $seriesId = [int](Get-JsonProperty $series 'id')
    $matchEpisodes = {
        param($Episodes)
        $ids = @()
        $latest = $null
        foreach ($ep in @($Episodes)) {
            $hit = $false
            if ($airDateName.Length -gt 0) {
                if ([string](Get-JsonProperty $ep 'airDate') -eq $airDateName) { $hit = $true }
            } else {
                $sn = Get-JsonProperty $ep 'seasonNumber'
                $en = Get-JsonProperty $ep 'episodeNumber'
                if ($null -eq $sn -or $null -eq $en) { continue }
                foreach ($pr in $pairs) { if ($pr.Season -eq [int]$sn -and $pr.Episode -eq [int]$en) { $hit = $true; break } }
            }
            if (-not $hit) { continue }
            $eid = [int](Get-JsonProperty $ep 'id')
            $ids += $eid
            if (-not $script:EpisodeAirDateCache.ContainsKey($eid)) {
                $script:EpisodeAirDateCache[$eid] = ConvertTo-AirDateUtcOrNull -Episode $ep
            }
            $airInfo = $script:EpisodeAirDateCache[$eid]
            if ($null -ne $airInfo -and ($null -eq $latest -or $airInfo.Utc -gt $latest.Utc)) { $latest = $airInfo }
        }
        return @{ Ids = $ids; Latest = $latest }
    }
    $listResult = Get-SonarrEpisodeList -SeriesId $seriesId
    if (-not $listResult.Ok) {
        return @{ Outcome = "Error"; EpisodeIds = @(); AirDateUtc = $null; AirDateText = ""; Error = ("Sonarr episode list failed: {0}" -f $listResult.Error) }
    }
    $m = & $matchEpisodes $listResult.Episodes
    if (@($m.Ids).Count -eq 0 -and $listResult.FromCache) {
        # The cached list predates this episode (added mid-run):
        # refresh once and match again.
        $listResult = Get-SonarrEpisodeList -SeriesId $seriesId -Refresh
        if (-not $listResult.Ok) {
            return @{ Outcome = "Error"; EpisodeIds = @(); AirDateUtc = $null; AirDateText = ""; Error = ("Sonarr episode list failed: {0}" -f $listResult.Error) }
        }
        $m = & $matchEpisodes $listResult.Episodes
    }
    if (@($m.Ids).Count -eq 0) {
        return @{ Outcome = "NotFound"; EpisodeIds = @(); AirDateUtc = $null; AirDateText = ""; Error = "" }
    }
    if ($null -eq $m.Latest) {
        return @{ Outcome = "Found"; EpisodeIds = @($m.Ids); AirDateUtc = $null; AirDateText = ""; Error = "" }
    }
    return @{ Outcome = "Found"; EpisodeIds = @($m.Ids); AirDateUtc = $m.Latest.Utc; AirDateText = $m.Latest.Text; Error = "" }
}

function Test-RecentEpisodePriority {
    param(
        [Parameter(Mandatory = $true)]$Candidate,
        [Parameter(Mandatory = $true)][datetime]$NowUtc,
        [Parameter(Mandatory = $true)][int]$WindowDays
    )
    $r = Resolve-EpisodeAirDate -Path $Candidate.File.FullName
    if ($r.Outcome -eq "Error") {
        return @{ Priority = $false; LookupFailed = $true; AirDateText = ""; Error = $r.Error }
    }
    if ($r.Outcome -ne "Found" -or $null -eq $r.AirDateUtc) {
        return @{ Priority = $false; LookupFailed = $false; AirDateText = ""; Error = "" }
    }
    # Future air dates count: (now - air) is negative, which
    # is within any positive window.
    $ageDays = ($NowUtc - $r.AirDateUtc).TotalDays
    return @{ Priority = ($ageDays -le $WindowDays); LookupFailed = $false; AirDateText = $r.AirDateText; Error = "" }
}

function Sort-QueueByRecentPriority {
    param(
        [Parameter(Mandatory = $true)]$Candidates,
        [datetime]$NowUtc = (Get-Date).ToUniversalTime()
    )
    $list = @($Candidates)
    $window = 0
    try { $window = [int]$RecentEpisodePriorityDays } catch { $window = 0 }
    if ($window -le 0 -or $list.Count -eq 0) { return $list }
    $priority = @()
    $standard = @()
    $warned = $false
    foreach ($c in $list) {
        $t = Test-RecentEpisodePriority -Candidate $c -NowUtc $NowUtc -WindowDays $window
        if ($c -is [System.Collections.IDictionary]) {
            $c['QueuePriority'] = [bool]$t.Priority
            if ($t.Priority) { $c['AirDateText'] = [string]$t.AirDateText }
        }
        if ($t.LookupFailed -and -not $warned) {
            Write-Log ("Queue priority: Sonarr air-date lookup failed ({0}) - affected files stay in the standard queue." -f $t.Error) "WARN"
            $warned = $true
        }
        if ($t.Priority) { $priority += $c } else { $standard += $c }
    }
    if ($priority.Count -gt 0) {
        Write-Log ("Queue priority: {0} recently-aired episode(s) ahead of {1} standard file(s)." -f $priority.Count, $standard.Count)
    }
    return @($priority + $standard)
}

# ---------------------------------------------------------------------
# Failure / flag bookkeeping
# ---------------------------------------------------------------------
# Code-error paging (10.12.0): an encode failure
# caused by Convertarr's own code - an unexpected exception
# (the Dec 8 'Stalled' crash shape), a progress-transport
# failure, a HandBrake start failure, an unknown Mode - is
# not a bad file, and waiting for the final-attempt flag
# alert means an overnight repeat burns silently until
# morning. Code errors email immediately on first
# occurrence: one email per distinct error signature per
# run, so the same defect hitting ten files pages once and
# the rest ride the normal retry/flag path. Ordinary file
# failures (unreadable source, HandBrake exit code,
# verification, timeout, placement moves) never page early.
$script:CodeErrorEmailedSignatures = @{}

function Get-CodeErrorSignature {
    param([string]$Reason, [string]$Path)
    $sig = [string]$Reason
    if (-not [string]::IsNullOrWhiteSpace($Path)) {
        $sig = $sig.Replace($Path, "<file>")
        $name = [System.IO.Path]::GetFileName($Path)
        if (-not [string]::IsNullOrWhiteSpace($name)) { $sig = $sig.Replace($name, "<file>") }
    }
    $sig = $sig -replace '\d+', '#'
    $sig = ($sig -replace '\s+', ' ').Trim().ToLowerInvariant()
    if ($sig.Length -gt 240) { $sig = $sig.Substring(0, 240) }
    return $sig
}

function Send-CodeErrorEmail {
    param($Candidate, [string]$Reason, [int]$Attempt)
    # First occurrence only, per distinct signature. The
    # signature is stamped BEFORE the send (the error-email
    # pattern), so a send failure cannot re-page on every
    # retry; the failure itself stays in the log either way.
    try {
        $path = [string]$Candidate.File.FullName
        $sig = Get-CodeErrorSignature -Reason $Reason -Path $path
        if ($script:CodeErrorEmailedSignatures.ContainsKey($sig)) {
            Write-Log ("Code error (already emailed this run - not paging again): {0} - {1}" -f $path, $Reason) "ERROR"
            return $false
        }
        $script:CodeErrorEmailedSignatures[$sig] = (Get-Date).ToString("o")
        $lines = @()
        $lines += ("Convertarr hit a CODE error while processing a file - this is a Convertarr defect, not a bad source file. It is emailed immediately (attempt {0} of {1}) instead of waiting for the final attempt." -f $Attempt, $MaxRetries)
        $lines += ""
        $lines += ("File: {0}" -f $path)
        $lines += ("Error: {0}" -f $Reason)
        $lines += ("Log: {0}" -f $LogFile)
        $lines += ""
        $lines += "The file keeps its normal retries. If the same code error repeats, Convertarr will not page again this run - the final-attempt flag alert still follows if the file flags. A code error overnight usually means every encode is failing the same way: check the log before assuming the queue is healthy."
        Send-NotificationEmail -Subject ("Encode automation: CODE ERROR - {0}" -f $Candidate.File.Name) -Body ($lines -join "`n")
        Write-Log ("Code error emailed immediately (first occurrence): {0} - {1}" -f $path, $Reason) "ERROR"
        return $true
    } catch {
        Write-Log "Code-error email path failed (the encode failure itself is already recorded): $_" "ERROR"
        return $false
    }
}

# Video quality label (10.12.0): Needs Attention
# rows show the file's video quality so a prompt can be
# judged without opening Sonarr/Radarr (the NCIS NY 720p
# untagged prompt). Built from the probe the encoder already
# ran - no extra probing anywhere. "" when the probe carried
# no dimensions: the app then shows nothing, never a guess.
function Get-VideoQualityLabel {
    param($MediaInfo)
    try {
        if ($null -eq $MediaInfo) { return "" }
        $w = 0; $h = 0
        if ($null -ne $MediaInfo.VideoWidth) { $w = [int]$MediaInfo.VideoWidth }
        if ($null -ne $MediaInfo.VideoHeight) { $h = [int]$MediaInfo.VideoHeight }
        if ($w -le 0 -and $h -le 0) { return "" }
        $class = ""
        if ($h -ge 2000 -or $w -ge 3800) { $class = "2160p" }
        elseif ($h -ge 1000 -or $w -ge 1900) { $class = "1080p" }
        elseif ($h -ge 700 -or $w -ge 1260) { $class = "720p" }
        elseif ($h -ge 460 -or $w -ge 840) { $class = "480p" }
        elseif ($h -ge 340 -or $w -ge 620) { $class = "360p" }
        elseif ($h -gt 0) { $class = ("{0}p" -f $h) }
        else { $class = ("{0}w" -f $w) }
        $parts = @($class)
        if ($w -gt 0 -and $h -gt 0) { $parts += ("{0}x{1}" -f $w, $h) }
        $codec = [string]$MediaInfo.VideoCodec
        if (-not [string]::IsNullOrWhiteSpace($codec)) { $parts += $codec }
        return ($parts -join " - ")
    } catch {
        return ""
    }
}

function Record-Failure {
    param($State, $Candidate, [string]$Reason, [string]$TempPath, [switch]$CodeError, [string]$Quality = "")
    # NOTE: [string]$null coerces to "" - so a plain "$null -ne
    # $TempPath" check does NOT catch a missing temp path, and
    # Test-Path "" throws a binding error. That throw would kill
    # Record-Failure before Add-Retry ran, so the file would never be
    # counted and would loop forever.
    if (-not [string]::IsNullOrEmpty($TempPath) -and (Test-Path $TempPath)) {
        try { Remove-Item $TempPath -Force } catch { }
    }
    Add-Retry -State $State -Key $Candidate.Key -Path $Candidate.File.FullName
    $entry = $State.Retries | Where-Object { $_.Key -eq $Candidate.Key } | Select-Object -First 1
    $count = [int]$entry.Count
    if ($count -ge $MaxRetries) {
        Add-Flagged -State $State -Key $Candidate.Key -Path $Candidate.File.FullName `
            -Reason "Failed $count times: $Reason" -Quality $Quality
        Write-Log ("FLAGGED after {0} failures: {1} - {2}" -f $count, $Candidate.File.FullName, $Reason) "ERROR"
        # Into the batch flag alert, not a per-file email (the alert
        # goes out at batch end).
        $script:BatchFlags += [pscustomobject]@{ Path = $Candidate.File.FullName; Reason = ("Failed {0} times: {1} (log: {2})" -f $count, $Reason, $LogFile) }
    } else {
        Write-Log ("Attempt {0}/{1} failed for {2} - {3}" -f $count, $MaxRetries, $Candidate.File.FullName, $Reason) "WARN"
    }
    # Code errors page on first occurrence (10.12.0); the
    # retry counting and final-attempt flag alert above are
    # unchanged for every failure kind.
    if ($CodeError) {
        [void](Send-CodeErrorEmail -Candidate $Candidate -Reason $Reason -Attempt $count)
    }
}

function Flag-File {
    param($State, $Candidate, [string]$Reason, [string]$Quality = "")
    Add-Flagged -State $State -Key $Candidate.Key -Path $Candidate.File.FullName -Reason $Reason -Quality $Quality
    Write-Log ("FLAGGED: {0} - {1}" -f $Candidate.File.FullName, $Reason) "ERROR"
    # No per-file email - collect into the batch flag alert (one
    # email per batch at batch end; see Send-FlagDigest). The flag
    # itself is already durable in state and the log.
    $script:BatchFlags += [pscustomobject]@{ Path = $Candidate.File.FullName; Reason = $Reason }
}

# The no-English-audio flag reason, with subtitle status: Japanese
# audio WITH English subtitles is a keep (the subbed-anime pattern); Japanese audio WITHOUT English subtitles
# is a useless file and a re-grab. The probe already captures every
# subtitle track's language, so the reason says which case it is.
# An untagged or "und" subtitle track is not English.
function Get-NoEnglishAudioReason {
    param([Parameter(Mandatory = $true)]$MediaInfo)
    $hasEnglishSubs = @($MediaInfo.Subtitles | Where-Object { $_.Language -eq $SubtitleLanguage -or $_.Language -eq "en" }).Count -gt 0
    $subNote = "no English subtitles"
    if ($hasEnglishSubs) { $subNote = "English subtitles present" }
    return ("No English audio track; {0}. Skipped per the no-foreign-audio rule - re-search in Sonarr/Radarr for an English release." -f $subNote)
}

# ---------------------------------------------------------------------
# Untagged-audio decisions. The encoder never reads console keys
# (console key reads crash or go deaf in this host), so it does not
# prompt itself. Instead it records untagged files in
# pending-retag.json and opens a SECOND PowerShell window
# (Confirm-ReTag.ps1) that asks the user Y/A/N/Q with Read-Host and
# does the ffmpeg re-tag. The encoder keeps converting and never
# waits. The helper is the only writer of the pending/declined
# files; the encoder is the only writer of state.json (a declined
# file is ignored here, on the next scan).
# ---------------------------------------------------------------------
function Get-PendingReTagEntries {
    if (-not (Test-Path $PendingReTagFile)) { return @() }
    try {
        $json = Get-Content $PendingReTagFile -Raw -Encoding UTF8
        if ([string]::IsNullOrWhiteSpace($json)) { return @() }
        $parsed = $json | ConvertFrom-Json
        $result = @()
        foreach ($item in @($parsed)) {
            # PS 5.1 ConvertFrom-Json can return the array as one
            # pipeline object, so an element here may itself be an
            # array. Flatten one level so the real entries get the
            # Path/Key check (without this, every read comes back empty).
            foreach ($entry in @($item)) {
                if ($null -ne $entry -and $null -ne $entry.PSObject.Properties['Path'] -and $null -ne $entry.PSObject.Properties['Key']) {
                    $result += $entry
                }
            }
        }
        return @($result)
    } catch {
        Write-Log "Pending re-tag list is corrupt, ignoring it: $_" "WARN"
        return @()
    }
}

function Save-PendingReTagEntries {
    param([Parameter(Mandatory = $true)]$Entries)
    try {
        $tmp = "$PendingReTagFile.tmp"
        if (@($Entries).Count -eq 0) {
            "[]" | Set-Content -Path $tmp -Encoding UTF8
        } else {
            ConvertTo-Json -InputObject @($Entries) -Depth 5 | Set-Content -Path $tmp -Encoding UTF8
        }
        Move-Item $tmp $PendingReTagFile -Force
    } catch {
        Write-Log "FAILED to save pending re-tag list ($PendingReTagFile): $_" "ERROR"
    }
}

function Add-PendingReTag {
    param([Parameter(Mandatory = $true)][string]$Path, [Parameter(Mandatory = $true)][string]$Key, [string]$Quality = "")
    $entries = @(Get-PendingReTagEntries)
    $existing = $entries | Where-Object { $_.Key -eq $Key } | Select-Object -First 1
    if ($null -ne $existing) {
        # Refresh the quality label on re-scan (10.12.0) so a
        # prompt recorded before quality capture fills in on
        # the next pass instead of staying blank forever.
        if (-not [string]::IsNullOrWhiteSpace($Quality)) {
            if ($null -eq $existing.PSObject.Properties['Quality']) {
                $existing | Add-Member -NotePropertyName Quality -NotePropertyValue $Quality
            } else {
                $existing.Quality = $Quality
            }
            Save-PendingReTagEntries -Entries $entries
        }
        return
    }
    $entries += [pscustomobject]@{
        Path    = $Path
        Key     = $Key
        AddedAt = (Get-Date).ToString("o")
        Quality = $Quality   # probed video quality label (10.12.0); "" = unknown, app shows nothing
    }
    Save-PendingReTagEntries -Entries $entries
}

function Get-PendingReTagKeys {
    # Prunes stale entries: a file that is gone, or whose key changed
    # (the helper re-tagged it - new mtime means a new key, so the old
    # entry no longer matches and the file converts normally next scan).
    # Returns a hashtable of live pending keys for Get-EligibleFiles.
    $entries = @(Get-PendingReTagEntries)
    $live = @()
    $changed = $false
    foreach ($e in $entries) {
        $stillThere = $false
        try {
            $f = Get-Item -LiteralPath $e.Path -ErrorAction Stop
            if ((Get-FileKey -File $f) -eq $e.Key) { $stillThere = $true }
        } catch { }
        if ($stillThere) { $live += $e } else { $changed = $true }
    }
    if ($changed) { Save-PendingReTagEntries -Entries $live }
    $set = @{}
    foreach ($e in $live) { $set[$e.Key] = $true }
    return $set
}

# The re-tag alert pass. Runs at prompt spawn, at batch end, and
# every loop iteration. Prunes alert records for files no longer
# pending (answered or gone), then emails the files whose alert is
# due: never alerted, or last alerted 24+ hours ago (the error-
# email gate). Records live in state (RetagAlerts: Key +
# LastAlertAt); an older state file simply has none. Stamps are
# written before the send, exactly like the error emails stamp
# LastEmailAt, so a failed send still consumes the gate instead of
# retrying every scan. Saves state when records changed, so stamps
# survive a stop mid-batch. Returns $true when an alert was sent.
# -Now is injectable for tests. Callers wrap it in try/catch; the
# send itself is guarded in Send-RetagAlert.
function Invoke-RetagAlertCheck {
    param(
        [Parameter(Mandatory = $true)]$State,
        [datetime]$Now = (Get-Date)
    )
    if (-not $NotifyRetagImmediate) { return $false }
    if (-not $State.ContainsKey('RetagAlerts') -or $null -eq $State.RetagAlerts) {
        $State.RetagAlerts = @()
    }
    $liveKeys = Get-PendingReTagKeys
    $entries = @(Get-PendingReTagEntries | Where-Object { $liveKeys.ContainsKey([string]$_.Key) })
    $changed = $false
    $kept = @()
    foreach ($r in @($State.RetagAlerts)) {
        if ($null -ne $r -and $null -ne $r.PSObject.Properties['Key'] -and $liveKeys.ContainsKey([string]$r.Key)) {
            $kept += $r
        } else {
            $changed = $true
        }
    }
    $State.RetagAlerts = $kept
    $due = @()
    foreach ($e in $entries) {
        $record = $null
        foreach ($r in @($State.RetagAlerts)) {
            if ([string]$r.Key -eq [string]$e.Key) { $record = $r; break }
        }
        $last = $null
        if ($null -ne $record -and $null -ne $record.PSObject.Properties['LastAlertAt']) {
            $last = ConvertTo-DateOrNull ([string]$record.LastAlertAt)
        }
        if ($null -eq $record -or $null -eq $last -or ($Now - $last).TotalHours -ge 24) {
            $due += $e
            if ($null -eq $record) {
                $State.RetagAlerts += [pscustomobject]@{ Key = [string]$e.Key; LastAlertAt = $Now.ToString("o") }
            } elseif ($null -ne $record.PSObject.Properties['LastAlertAt']) {
                $record.LastAlertAt = $Now.ToString("o")
            } else {
                $record | Add-Member -NotePropertyName 'LastAlertAt' -NotePropertyValue $Now.ToString("o")
            }
            $changed = $true
        }
    }
    if ($changed) { Save-State -State $State }
    if ($due.Count -eq 0) { return $false }
    if (Send-RetagAlert -Entries $due) {
        Write-Log ("Re-tag alert sent ({0} file(s))." -f $due.Count)
        return $true
    }
    return $false
}

# Re-tag decisions. The AVI container cannot carry the per-stream
# language tag ffmpeg writes, so a re-tagged .avi probes untagged
# forever and loops back to the prompt. the user's Y/A answer is
# therefore recorded as a decision the encoder honors directly:
# the prompt appends {Path, DecidedAt, Via} to retag-decisions.json
# (re-read before append, tmp+move, the declined-list pattern), and
# the encoder merges new entries into state RetagDecisions at batch
# start (dedupe by Path+DecidedAt; the transport file is re-read
# before rewriting so an append landing mid-merge is kept, never
# dropped). Decisions are keyed by full path - the user judged that
# file's audio English. Live decisions whose file is gone are
# pruned (folder unreachable = kept, mirroring stale-flag pruning),
# but every decision also lands in the durable history
# (RetagDecisionHistory: path + decided size + Via + DecidedAt).
# A re-grab at the same path inherits the decision ONLY when its
# byte size still matches the size the user judged - same release,
# same audio, same call. A different size is different content
# and re-prompts: untagged audio is never assumed English.
# History entries prune when the file is permanently gone
# (original and converted output both absent) or after 90 days.
# A decision resolves UNTAGGED tracks only: tagged-foreign audio
# still flags, decision or not.
function Get-RetagDecisionEntries {
    if (-not (Test-Path $RetagDecisionsFile)) { return @() }
    try {
        $json = Get-Content $RetagDecisionsFile -Raw -Encoding UTF8
        if ([string]::IsNullOrWhiteSpace($json)) { return @() }
        $parsed = $json | ConvertFrom-Json
        $result = @()
        foreach ($item in @($parsed)) {
            # Same one-level flatten as the pending/declined reads
            # (PS 5.1 ConvertFrom-Json array quirk).
            foreach ($entry in @($item)) {
                if ($null -ne $entry -and $null -ne $entry.PSObject.Properties['Path'] -and $null -ne $entry.PSObject.Properties['DecidedAt']) {
                    $result += $entry
                }
            }
        }
        return @($result)
    } catch {
        Write-Log "Re-tag decisions file is corrupt, ignoring it: $_" "WARN"
        return @()
    }
}

function Save-RetagDecisionEntries {
    param([Parameter(Mandatory = $true)]$Entries)
    try {
        $tmp = "$RetagDecisionsFile.tmp"
        if (@($Entries).Count -eq 0) {
            "[]" | Set-Content -Path $tmp -Encoding UTF8
        } else {
            ConvertTo-Json -InputObject @($Entries) -Depth 5 | Set-Content -Path $tmp -Encoding UTF8
        }
        Move-Item $tmp $RetagDecisionsFile -Force
    } catch {
        Write-Log "FAILED to save re-tag decisions ($RetagDecisionsFile): $_" "ERROR"
    }
}

function Get-RetagDecision {
    # The latest decision for a path, or $null. DecidedAt is an
    # ISO-8601 stamp, so string order is time order.
    param(
        [Parameter(Mandatory = $true)]$State,
        [Parameter(Mandatory = $true)][string]$Path
    )
    if (-not $State.ContainsKey('RetagDecisions') -or $null -eq $State.RetagDecisions) { return $null }
    $best = $null
    foreach ($d in @($State.RetagDecisions)) {
        if ($null -eq $d -or $null -eq $d.PSObject.Properties['Path']) { continue }
        if ([string]$d.Path -ne $Path) { continue }
        if ($null -eq $best -or [string]$d.DecidedAt -gt [string]$best.DecidedAt) { $best = $d }
    }
    return $best
}

function Get-RetagDecisionHistoryEntry {
    # The durable history record for a path, or $null. One entry
    # per path (latest DecidedAt wins at write time).
    param(
        [Parameter(Mandatory = $true)]$State,
        [Parameter(Mandatory = $true)][string]$Path
    )
    if (-not $State.ContainsKey('RetagDecisionHistory') -or $null -eq $State.RetagDecisionHistory) { return $null }
    $best = $null
    foreach ($h in @($State.RetagDecisionHistory)) {
        if ($null -eq $h -or $null -eq $h.PSObject.Properties['Path']) { continue }
        if ([string]$h.Path -ne $Path) { continue }
        if ($null -eq $best -or [string]$h.DecidedAt -gt [string]$best.DecidedAt) { $best = $h }
    }
    return $best
}

function Add-RetagDecisionHistory {
    # Upsert the durable record of the user's call: one entry per
    # path, the latest DecidedAt wins. A $null size (file not
    # statable at record time) never erases a known size, and an
    # older record never overwrites a newer call.
    param(
        [Parameter(Mandatory = $true)]$State,
        [Parameter(Mandatory = $true)][string]$Path,
        $SizeBytes = $null,
        [string]$Via = "Y",
        [string]$DecidedAt = ""
    )
    if (-not $State.ContainsKey('RetagDecisionHistory') -or $null -eq $State.RetagDecisionHistory) {
        $State.RetagDecisionHistory = @()
    }
    if ([string]::IsNullOrWhiteSpace($DecidedAt)) { $DecidedAt = (Get-Date).ToString("o") }
    $existing = Get-RetagDecisionHistoryEntry -State $State -Path $Path
    if (($null -ne $existing) -and ($DecidedAt -lt [string]$existing.DecidedAt)) { return }
    $size = $null
    if ($null -ne $SizeBytes) { $size = [int64]$SizeBytes }
    elseif ($null -ne $existing) { $size = Get-JsonProperty $existing 'SizeBytes' }
    $entry = [pscustomobject]@{ Path = $Path; SizeBytes = $size; Via = $Via; DecidedAt = $DecidedAt }
    $State.RetagDecisionHistory = @($State.RetagDecisionHistory | Where-Object { [string](Get-JsonProperty $_ 'Path') -ne $Path }) + $entry
}

function Resolve-RetagDecisionForFile {
    # The decision that settles this file's untagged audio, or
    # $null (prompt). A live decision wins. Otherwise the durable
    # history honors the user's earlier call ONLY when the file's byte
    # size still equals the size he judged - same-release evidence.
    # A different size (or no history) re-prompts: untagged audio
    # is never assumed English; the user is the stopping-point check.
    param(
        [Parameter(Mandatory = $true)]$State,
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][int64]$SizeBytes
    )
    $live = Get-RetagDecision -State $State -Path $Path
    if ($null -ne $live) {
        # Overnight-replacement audit (Dec 7 22:54): a live
        # decision that carries the byte size the user judged is
        # honored ONLY for a file of exactly that size. If
        # Sonarr/Radarr replaced the file after he clicked (or
        # his click landed on a row rendered before the swap),
        # the decision must not convert content he never saw -
        # fall through to the history check, which applies the
        # same exact-size rule and re-prompts. Decisions without
        # a recorded size (legacy prompt-helper writes, where
        # the helper re-tagged the file itself) keep the
        # path-only honor.
        $liveSize = Get-JsonProperty $live 'SizeBytes'
        if (($null -eq $liveSize) -or ([int64]$liveSize -eq $SizeBytes)) {
            $via = "Y"
            if ($null -ne $live.PSObject.Properties['Via'] -and -not [string]::IsNullOrWhiteSpace([string]$live.Via)) { $via = [string]$live.Via }
            return @{ Source = "Decision"; Via = $via; DecidedAt = [string]$live.DecidedAt }
        }
    }
    $history = Get-RetagDecisionHistoryEntry -State $State -Path $Path
    $histSize = Get-JsonProperty $history 'SizeBytes'
    if (($null -ne $history) -and ($null -ne $histSize) -and ([int64]$histSize -eq $SizeBytes)) {
        $via = "Y"
        if ($null -ne $history.PSObject.Properties['Via'] -and -not [string]::IsNullOrWhiteSpace([string]$history.Via)) { $via = [string]$history.Via }
        return @{ Source = "History"; Via = $via; DecidedAt = [string]$history.DecidedAt }
    }
    return $null
}

function Invoke-RetagDecisionHistoryPrune {
    # History outlives placement pruning, but not forever: an
    # entry prunes when the file is permanently gone (original
    # AND converted output both absent, folders reachable) or
    # when the user's call is older than 90 days. An unreachable
    # folder keeps the entry (the stale-prune rule).
    param([Parameter(Mandatory = $true)]$State)
    if (-not $State.ContainsKey('RetagDecisionHistory') -or $null -eq $State.RetagDecisionHistory) { return 0 }
    if (@($State.RetagDecisionHistory).Count -eq 0) { return 0 }
    $cutoff = (Get-Date).AddDays(-90)
    $kept = @()
    $pruned = 0
    foreach ($h in @($State.RetagDecisionHistory)) {
        $path = [string](Get-JsonProperty $h 'Path')
        $stale = $false
        if ([string]::IsNullOrWhiteSpace($path)) {
            $stale = $true
        } else {
            $decidedAt = ConvertTo-DateOrNull ([string](Get-JsonProperty $h 'DecidedAt'))
            if (($null -ne $decidedAt) -and ($decidedAt -lt $cutoff)) {
                $stale = $true
            } elseif (-not (Test-Path -LiteralPath $path)) {
                $parent = [System.IO.Path]::GetDirectoryName($path)
                if ([string]::IsNullOrWhiteSpace($parent) -or (Test-Path -LiteralPath $parent)) {
                    # Original gone for real. Keep only while a
                    # converted output for it still stands.
                    $outputStands = $false
                    foreach ($p in @($State.Placements)) {
                        if ($null -eq $p) { continue }
                        if (-not [string]::Equals([string](Get-JsonProperty $p 'OriginalPath'), $path, [System.StringComparison]::OrdinalIgnoreCase)) { continue }
                        $out = [string](Get-JsonProperty $p 'OutputPath')
                        if (-not [string]::IsNullOrWhiteSpace($out) -and (Test-Path -LiteralPath $out)) { $outputStands = $true; break }
                    }
                    if (-not $outputStands) { $stale = $true }
                }
            }
        }
        if ($stale) { $pruned++ } else { $kept += $h }
    }
    if ($pruned -gt 0) {
        $State.RetagDecisionHistory = $kept
        Write-Log ("Pruned {0} re-tag decision history entr(ies) - file permanently gone or decision older than 90 days." -f $pruned)
    }
    return $pruned
}

function Merge-RetagDecisions {
    # Merge prompt-written decisions (retag-decisions.json)
    # into state. Dedupe by Path+DecidedAt. The transport file
    # is re-read after merging and only the merged pairs are
    # removed, so a decision the prompt appends while this
    # runs survives for the next merge. Decided paths also
    # leave the pending list here: a decision recorded after
    # a failed ffmpeg re-tag leaves the file (and its key)
    # unchanged, so its pending entry would otherwise exclude
    # it from every batch forever. Returns $true when state
    # changed.
    param([Parameter(Mandatory = $true)]$State)
    if (-not $State.ContainsKey('RetagDecisions') -or $null -eq $State.RetagDecisions) {
        $State.RetagDecisions = @()
    }
    $incoming = @(Get-RetagDecisionEntries)
    if ($incoming.Count -eq 0) { return $false }
    $mergedKeys = @{}
    $added = 0
    foreach ($d in $incoming) {
        $k = ("{0}|{1}" -f [string]$d.Path, [string]$d.DecidedAt)
        $exists = @($State.RetagDecisions | Where-Object { ("{0}|{1}" -f [string]$_.Path, [string]$_.DecidedAt) -eq $k }).Count -gt 0
        if (-not $exists) {
            $via = "Y"
            if ($null -ne $d.PSObject.Properties['Via'] -and -not [string]::IsNullOrWhiteSpace([string]$d.Via)) { $via = [string]$d.Via }
            # Overnight-replacement audit: carry the judged byte
            # size from the decision itself when the writer
            # recorded one (the GUI stamps it at click time).
            # The history size is that judged size - never the
            # size of whatever file happens to sit at the path
            # at merge time, which may be a newer download the user
            # never judged.
            $decidedSize = Get-JsonProperty $d 'SizeBytes'
            $decision = [pscustomobject]@{ Path = [string]$d.Path; DecidedAt = [string]$d.DecidedAt; Via = $via }
            if ($null -ne $decidedSize) {
                $decision | Add-Member -NotePropertyName SizeBytes -NotePropertyValue ([int64]$decidedSize)
            }
            $State.RetagDecisions += $decision
            $added++
            # Durable history (10.2.0): record the decided file's
            # size so a same-size re-grab honors this call after
            # the live decision is pruned at placement.
            $histSize = $null
            if ($null -ne $decidedSize) {
                $histSize = [int64]$decidedSize
            } else {
                try { $histSize = [int64](Get-Item -LiteralPath ([string]$d.Path) -ErrorAction Stop).Length } catch { }
            }
            Add-RetagDecisionHistory -State $State -Path ([string]$d.Path) -SizeBytes $histSize -Via $via -DecidedAt ([string]$d.DecidedAt)
        }
        $mergedKeys[$k] = $true
    }
    $current = @(Get-RetagDecisionEntries)
    $kept = @($current | Where-Object { -not $mergedKeys.ContainsKey(("{0}|{1}" -f [string]$_.Path, [string]$_.DecidedAt)) })
    Save-RetagDecisionEntries -Entries $kept
    $decidedPaths = @{}
    foreach ($d in @($State.RetagDecisions)) { $decidedPaths[[string]$d.Path] = $d }
    $pending = @(Get-PendingReTagEntries)
    # Decided-path pending cleanup, replacement-aware: a decided
    # path leaves the pending list only when the pending entry
    # is the file the decision judged (key size == decided size,
    # or the decision carries no size). A fresh pending entry
    # for a newer download at the same path stays pending -
    # the user never judged that file.
    $livePending = @($pending | Where-Object {
        $keep = $true
        $dec = $decidedPaths[[string]$_.Path]
        if ($null -ne $dec) {
            $decSize = Get-JsonProperty $dec 'SizeBytes'
            if ($null -eq $decSize) {
                $keep = $false
            } else {
                $keyParts = ([string]$_.Key) -split '\|'
                $keySize = $null
                if ($keyParts.Count -ge 3) { $keySize = $keyParts[$keyParts.Count - 2] }
                if ($null -eq $keySize -or [string]$keySize -eq [string][int64]$decSize) { $keep = $false }
            }
        }
        $keep
    })
    if ($livePending.Count -ne $pending.Count) { Save-PendingReTagEntries -Entries $livePending }
    if ($added -gt 0) {
        Write-Log ("Merged {0} re-tag decision(s) - decided files convert as English without re-prompting." -f $added)
    }
    return ($added -gt 0)
}

function Invoke-RetagDecisionPrune {
    # Prune decisions whose file no longer exists (converted and
    # replaced, deleted by hand, re-grabbed away), plus - 10.4.0
    # overnight-replacement audit - decisions whose judged byte
    # size no longer matches the file at the path (the download
    # the user judged was replaced). A file missing because its
    # folder is unreachable keeps its decision - the stale-flag
    # pruning rule.
    param([Parameter(Mandatory = $true)]$State)
    if (-not $State.ContainsKey('RetagDecisions') -or $null -eq $State.RetagDecisions) { return 0 }
    if (@($State.RetagDecisions).Count -eq 0) { return 0 }
    $kept = @()
    $pruned = 0
    foreach ($d in @($State.RetagDecisions)) {
        $path = $null
        if ($null -ne $d -and $null -ne $d.PSObject.Properties['Path']) { $path = [string]$d.Path }
        $stale = $false
        if ([string]::IsNullOrWhiteSpace($path)) {
            $stale = $true
        } elseif (-not (Test-Path -LiteralPath $path)) {
            $parent = [System.IO.Path]::GetDirectoryName($path)
            if ([string]::IsNullOrWhiteSpace($parent) -or (Test-Path -LiteralPath $parent)) {
                $stale = $true
            }
        } else {
            # Overnight-replacement audit: a decision carrying
            # the judged byte size is stale once the file at
            # the path is a different size - the download the user
            # judged was replaced. Prune it so it can never be
            # honored against the new file (Resolve also guards
            # this; pruning keeps state honest). A stat failure
            # keeps the decision (pruning on doubt could drop a
            # call the user still stands behind).
            $decSize = Get-JsonProperty $d 'SizeBytes'
            if ($null -ne $decSize) {
                try {
                    $currentSize = [int64](Get-Item -LiteralPath $path -ErrorAction Stop).Length
                    if ($currentSize -ne [int64]$decSize) { $stale = $true }
                } catch { }
            }
        }
        if ($stale) { $pruned++ } else { $kept += $d }
    }
    if ($pruned -gt 0) {
        $State.RetagDecisions = $kept
        Write-Log ("Pruned {0} re-tag decision(s) - decided file gone." -f $pruned)
    }
    return $pruned
}

function Apply-RetagDecisionToInfo {
    # Honor a decision in-memory: untagged tracks become
    # English for every downstream consumer (compliance,
    # surround selection, explicit audio args). The file on
    # disk is untouched - AVI cannot hold the tag anyway;
    # the user's recorded word is the authority.
    param([Parameter(Mandatory = $true)]$MediaInfo)
    foreach ($t in @($MediaInfo.AudioTracks)) {
        $lang = [string](Get-AudioTrackField -Track $t -Name 'Language')
        if ([string]::IsNullOrEmpty($lang)) {
            if ($t -is [System.Collections.IDictionary]) { $t['Language'] = "eng" }
            elseif ($null -ne $t.PSObject.Properties['Language']) { $t.Language = "eng" }
        }
    }
    $MediaInfo.HasEnglishAudio = $true
}

function Get-DeclinedReTagEntries {
    if (-not (Test-Path $DeclinedReTagFile)) { return @() }
    try {
        $json = Get-Content $DeclinedReTagFile -Raw -Encoding UTF8
        if ([string]::IsNullOrWhiteSpace($json)) { return @() }
        $parsed = $json | ConvertFrom-Json
        $result = @()
        foreach ($item in @($parsed)) {
            # PS 5.1 ConvertFrom-Json can return the array as one
            # pipeline object, so an element here may itself be an
            # array. Flatten one level so the real entries get the
            # Path/Key check (without this, every read comes back empty).
            foreach ($entry in @($item)) {
                if ($null -ne $entry -and $null -ne $entry.PSObject.Properties['Path'] -and $null -ne $entry.PSObject.Properties['Key']) {
                    $result += $entry
                }
            }
        }
        return @($result)
    } catch {
        Write-Log "Declined re-tag list is corrupt, ignoring it: $_" "WARN"
        return @()
    }
}

function Remove-DeclinedReTagKeys {
    # Re-reads before removing: the helper may have appended a new
    # declined file while this batch was running, and deleting the whole
    # file would drop it. Only the keys just flagged are removed.
    param([Parameter(Mandatory = $true)]$Keys)
    try {
        $current = @(Get-DeclinedReTagEntries)
        $kept = @($current | Where-Object { $Keys -notcontains $_.Key })
        if ($kept.Count -eq 0) {
            if (Test-Path $DeclinedReTagFile) { Remove-Item $DeclinedReTagFile -Force }
        } else {
            $tmp = "$DeclinedReTagFile.tmp"
            ConvertTo-Json -InputObject @($kept) -Depth 5 | Set-Content -Path $tmp -Encoding UTF8
            Move-Item $tmp $DeclinedReTagFile -Force
        }
    } catch {
        Write-Log "FAILED to update declined re-tag list ($DeclinedReTagFile): $_" "ERROR"
    }
}

# An N answer ignores the file: never tagged, never asked again,
# out of every problem count - N is the redownload-needed signal.
# The file is recorded processed under its exact key
# (path|size|mtime), so a redownloaded replacement gets a new key
# and processes normally. Returns the keys handled (empty when
# nothing was declined). The handled-keys list stays separate from
# the caller's key-set hashtables (reusing one as scratch clobbers
# the set Get-EligibleFiles checks).
function Process-DeclinedReTags {
    param([Parameter(Mandatory = $true)]$State)
    $declined = @(Get-DeclinedReTagEntries)
    if ($declined.Count -eq 0) { return @() }
    $handledKeys = @()
    foreach ($d in $declined) {
        if ($null -ne $d -and $null -ne $d.PSObject.Properties['Key'] -and $null -ne $d.PSObject.Properties['Path']) {
            Add-Processed -State $State -Key ([string]$d.Key) -Path ([string]$d.Path) -OutputPath ""
            Remove-Retry -State $State -Key ([string]$d.Key)
            $State.Flagged = @($State.Flagged | Where-Object { $_.Key -ne $d.Key })
            Write-Log ("IGNORED (your N answer - redownload needed): {0}" -f $d.Path)
            $handledKeys += [string]$d.Key
        }
    }
    Remove-DeclinedReTagKeys -Keys $handledKeys
    return @($handledKeys)
}

function Test-ReTagHelperRunning {
    # The helper writes its own PID to the lock file on start and deletes
    # it on exit. A lock with a dead PID is stale (window closed with X,
    # finally never ran) - remove it so a new helper can spawn.
    if (-not (Test-Path $ReTagHelperLock)) { return $false }
    try {
        $pidText = (Get-Content $ReTagHelperLock -Raw -Encoding UTF8).Trim()
        $helperPid = 0
        if ([int]::TryParse($pidText, [ref]$helperPid) -and $helperPid -gt 0) {
            $proc = Get-Process -Id $helperPid -ErrorAction SilentlyContinue
            if ($null -ne $proc) { return $true }
        }
    } catch { }
    try { Remove-Item $ReTagHelperLock -Force } catch { }
    return $false
}

function Start-ReTagHelperIfNeeded {
    param([Parameter(Mandatory = $false)]$State = $null)
    # Opens the prompt window only when files are waiting AND no helper
    # is already open. The encoder never waits for it (no -Wait) - the
    # queue keeps converting. Called after each file and at the end of
    # every loop iteration, so the prompt appears as soon as the first
    # untagged file is found, even mid-batch.
    try {
        $pending = @(Get-PendingReTagEntries)
        if ($pending.Count -eq 0) { return }
        if (-not $PromptWindowEnabled) {
            # v10 GUI is the decision surface: never pop a console
            # window. Pending files still wait; the re-tag alert
            # still fires; GUI decisions are honored as before.
            if ($null -ne $State) {
                try {
                    $null = Invoke-RetagAlertCheck -State $State
                } catch {
                    Write-Log "Re-tag alert check failed: $_" "WARN"
                }
            }
            if (-not $script:PromptDisabledLogged) {
                Write-Log ("Re-tag prompt window disabled (PromptWindowEnabled=false): {0} file(s) awaiting a language decision in the GUI / pending list." -f $pending.Count)
                $script:PromptDisabledLogged = $true
            }
            return
        }
        if (Test-ReTagHelperRunning) { return }
        # A just-spawned helper needs a moment to boot and write its
        # lock. Without this pause, a burst of untagged files (a whole
        # season landing in one scan) spawns one helper per file before
        # the first claims the lock. The cooldown lets the first helper
        # claim the lock; Test-ReTagHelperRunning takes over from
        # there. If the helper died on startup, the cooldown expiring
        # lets a later call spawn again.
        if ($script:ReTagHelperSpawnedAt -and ((Get-Date) - $script:ReTagHelperSpawnedAt).TotalSeconds -lt 30) { return }
        if (-not (Test-Path $ReTagHelperScript)) {
            Write-Log "Re-tag helper script not found: $ReTagHelperScript (pending files will wait)" "WARN"
            return
        }
        # Email the decision prompt like an error message - the alert
        # goes out as the window opens.
        if ($null -ne $State) {
            try {
                $null = Invoke-RetagAlertCheck -State $State
            } catch {
                Write-Log "Re-tag alert check failed: $_" "WARN"
            }
        }
        Write-Log ("Opening re-tag prompt window for {0} file(s) awaiting your decision." -f $pending.Count)
        $script:ReTagHelperSpawnedAt = Get-Date
        Start-Process -FilePath "powershell.exe" -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$ReTagHelperScript`"") | Out-Null
    } catch {
        Write-Log "Could not open re-tag prompt window: $_" "WARN"
    }
}

# ---------------------------------------------------------------------
# Ignore list (ignore-list.json). the user edits the JSON; the v10 GUI
# gets buttons. "leave" = never touch matching files. "convert" =
# Convert Anyway & Ignore on Future Scans: a file that would flag
# (foreign-tagged audio) or prompt (untagged audio) is converted
# keeping ALL audio, placed, and never flagged again (the One Piece
# case: Japanese audio + English subs, kept on purpose). Path may
# be a file or a folder; the longest matching path wins.
# ---------------------------------------------------------------------
function Get-IgnoreEntries {
    if (-not (Test-Path $IgnoreListFile)) { return @() }
    try {
        $json = Get-Content $IgnoreListFile -Raw -Encoding UTF8
        if ([string]::IsNullOrWhiteSpace($json)) { return @() }
        $parsed = $json | ConvertFrom-Json
        $result = @()
        foreach ($item in @($parsed)) {
            # Same one-level flatten as the pending/declined reads
            # (PS 5.1 ConvertFrom-Json pipeline nesting).
            foreach ($entry in @($item)) {
                if ($null -ne $entry -and $null -ne $entry.PSObject.Properties['Path'] -and $null -ne $entry.PSObject.Properties['Mode']) {
                    $mode = ([string]$entry.Mode).ToLowerInvariant()
                    if ($mode -in @("leave", "convert")) {
                        $result += [pscustomobject]@{ Path = ([string]$entry.Path).TrimEnd("\"); Mode = $mode }
                    } else {
                        Write-Log ("Ignore list entry skipped (Mode must be leave or convert): {0}" -f $entry.Path) "WARN"
                    }
                }
            }
        }
        return @($result)
    } catch {
        Write-Log "Ignore list is corrupt, ignoring it: $_" "WARN"
        return @()
    }
}

function Get-IgnoreMode {
    param([Parameter(Mandatory = $true)][string]$Path)
    $best = $null
    $bestLen = -1
    foreach ($e in @($script:IgnoreEntries)) {
        $p = $e.Path
        $match = [string]::Equals($Path, $p, [System.StringComparison]::OrdinalIgnoreCase) -or
                 $Path.StartsWith($p + "\", [System.StringComparison]::OrdinalIgnoreCase)
        if ($match -and $p.Length -gt $bestLen) { $best = $e.Mode; $bestLen = $p.Length }
    }
    return $best
}

# A flagged file the user later puts on the ignore list should not stay
# flagged forever (flagged keys are excluded from every batch).
# Sweep the Flagged list each loop: ignore-convert matches are
# unflagged and convert normally this batch; ignore-leave matches
# are unflagged AND recorded processed, so they vanish from every
# problem count. Returns how many flags were removed.
function Invoke-IgnoreFlagSweep {
    param([Parameter(Mandatory = $true)]$State)
    if (@($script:IgnoreEntries).Count -eq 0) { return 0 }
    $kept = @()
    $removed = 0
    foreach ($f in @($State.Flagged)) {
        $mode = $null
        if ($null -ne $f -and $null -ne $f.PSObject.Properties['Path']) {
            $mode = Get-IgnoreMode -Path ([string]$f.Path)
        }
        if ($mode -eq "convert") {
            Write-Log ("Unflagged by ignore list (Mode convert) - will Convert Anyway: {0}" -f $f.Path)
            $removed++
        } elseif ($mode -eq "leave") {
            Add-Processed -State $State -Key ([string]$f.Key) -Path ([string]$f.Path) -OutputPath ""
            Write-Log ("Unflagged by ignore list (Mode leave) - ignored from now on: {0}" -f $f.Path)
            $removed++
        } else {
            $kept += $f
        }
    }
    if ($removed -gt 0) { $State.Flagged = $kept }
    return $removed
}

# Stale flag pruning. A flag is keyed to one exact file
# (path|size|mtime). When the user resolves a flag by hand - marks the
# release failed in Radarr, a fresh copy lands and converts - the
# flagged file is gone or replaced, but the flag entry lived on and
# kept listing in the daily digest. Sweep each loop: prune a
# Flagged entry whose file is missing, or whose current key no
# longer matches the entry's Key (replaced/re-grabbed/re-tagged
# content is a new file and gets judged fresh). An entry whose file
# still matches its key exactly is never pruned. Safety: when the
# file's folder itself is unreachable (dropped share), the entry is
# KEPT - a transient drive drop must not wipe every flag (they
# would all re-flag, and re-alert, when the share returns). Returns
# how many flags were pruned; logs one INFO line.
function Invoke-StaleFlagPrune {
    param([Parameter(Mandatory = $true)]$State)
    if (@($State.Flagged).Count -eq 0) { return 0 }
    $kept = @()
    $pruned = 0
    foreach ($f in @($State.Flagged)) {
        $stale = $false
        $path = $null
        $key = $null
        if ($null -ne $f -and $null -ne $f.PSObject.Properties['Path']) { $path = [string]$f.Path }
        if ($null -ne $f -and $null -ne $f.PSObject.Properties['Key']) { $key = [string]$f.Key }
        if ([string]::IsNullOrWhiteSpace($path) -or [string]::IsNullOrWhiteSpace($key)) {
            # A malformed entry can never match a file on disk.
            $stale = $true
        } elseif (-not (Test-Path -LiteralPath $path)) {
            $parent = [System.IO.Path]::GetDirectoryName($path)
            if ([string]::IsNullOrWhiteSpace($parent) -or (Test-Path -LiteralPath $parent)) {
                $stale = $true
            }
        } else {
            try {
                $currentKey = Get-FileKey -File (Get-Item -LiteralPath $path)
                if ($currentKey -ne $key) { $stale = $true }
            } catch {
                # Exists but cannot be stat'ed right now - keep the
                # flag; pruning on doubt could unflag a file that
                # still needs attention.
                $stale = $false
            }
        }
        if ($stale) { $pruned++ } else { $kept += $f }
    }
    if ($pruned -gt 0) {
        $State.Flagged = $kept
        Write-Log ("Pruned {0} stale flag(s) - flagged file gone or replaced since it was flagged." -f $pruned)
    }
    return $pruned
}

# ---------------------------------------------------------------------
# Sonarr/Radarr API - post-placement unmonitor with quality gate.
#
# Why: once the converted .mp4 sits next to the original, Sonarr/
# Radarr must never re-grab the episode/movie. The script unmonitors
# through the *arr REST APIs right AFTER a successful placement -
# never before, or a failed placement would leave the file
# unmonitored with nothing converted. The quality gate keeps a
# low-quality first grab (720p) monitored so its upgrade path stays
# open: unmonitor only when the source quality ranks at or above
# the profile cutoff (WEB 1080p for HD Default; "any quality" for
# Old Shows). Failures retry every loop and email - never silently
# skipped.
#
# All API object reads go through Get-JsonProperty: under
# Set-StrictMode a bare $obj.missing throws.
# ---------------------------------------------------------------------
function Test-ArrConfigured {
    param([Parameter(Mandatory = $true)][string]$Kind)
    if (-not $EnableArrUnmonitor) { return $false }
    $key = if ($Kind -eq "Sonarr") { $SonarrApiKey } else { $RadarrApiKey }
    return (-not [string]::IsNullOrWhiteSpace($key)) -and (-not $key.StartsWith("FILL-IN"))
}

function Invoke-ArrApi {
    param(
        [Parameter(Mandatory = $true)][string]$Kind,
        [Parameter(Mandatory = $true)][string]$Method,
        [Parameter(Mandatory = $true)][string]$Path,
        $Body
    )
    $base = if ($Kind -eq "Sonarr") { $SonarrUrl } else { $RadarrUrl }
    $key  = if ($Kind -eq "Sonarr") { $SonarrApiKey } else { $RadarrApiKey }
    $uri = $base.TrimEnd("/") + $Path
    try {
        $params = @{
            Uri         = $uri
            Method      = $Method
            Headers     = @{ "X-Api-Key" = $key }
            TimeoutSec  = $ArrApiTimeoutSeconds
            ErrorAction = "Stop"
        }
        if ($null -ne $Body) {
            $params.Body = ($Body | ConvertTo-Json -Depth 5)
            $params.ContentType = "application/json"
        }
        $data = Invoke-RestMethod @params
        return @{ Ok = $true; Data = $data; Error = "" }
    } catch {
        return @{ Ok = $false; Data = $null; Error = "$_" }
    }
}

# Parse (season, episode) pairs from a filename: S16E01, multi-episode
# S01E01E02, ranges S01E01-E03. Season may be a year (S2026E18).
function Get-EpisodePairsFromName {
    param([Parameter(Mandatory = $true)][string]$Name)
    $pairs = @()
    $seen = @{}
    foreach ($m in [regex]::Matches($Name, '(?i)S(\d{1,4})E(\d{1,3})(?:\s*-\s*E(\d{1,3}))?((?:E\d{1,3})*)')) {
        $season = [int]$m.Groups[1].Value
        $first = [int]$m.Groups[2].Value
        $eps = @($first)
        if ($m.Groups[3].Success) {
            $last = [int]$m.Groups[3].Value
            if ($last -gt $first) { $eps = @($first..$last) }
        }
        if ($m.Groups[4].Success -and $m.Groups[4].Value.Length -gt 0) {
            foreach ($em in [regex]::Matches($m.Groups[4].Value, '(?i)E(\d{1,3})')) { $eps += [int]$em.Groups[1].Value }
        }
        foreach ($e in $eps) {
            $k = "$season|$e"
            if (-not $seen.ContainsKey($k)) {
                $seen[$k] = $true
                $pairs += @{ Season = $season; Episode = $e }
            }
        }
    }
    return $pairs
}

# Air date from a daily-show file name ("... - 2026-11-30 - ...").
# Returns "yyyy-MM-dd" or "". Daily series (The Price Is Right) are
# named by date, not SxxExx; Sonarr matches them by airDate.
function Get-AirDateFromName {
    param([Parameter(Mandatory = $true)][string]$Name)
    $m = [regex]::Match($Name, '(\d{4})-(\d{2})-(\d{2})')
    if (-not $m.Success) { return "" }
    $y = [int]$m.Groups[1].Value; $mo = [int]$m.Groups[2].Value; $d = [int]$m.Groups[3].Value
    if ($y -lt 1950 -or $y -gt 2100 -or $mo -lt 1 -or $mo -gt 12 -or $d -lt 1 -or $d -gt 31) { return "" }
    return ("{0:0000}-{1:00}-{2:00}" -f $y, $mo, $d)
}

# Quality rank map for a profile: quality id -> rank. Ranks follow the
# profile's item order (higher rank = better quality); qualities in a
# group share the group's rank; disallowed entries get no rank. This
# mirrors Sonarr/Radarr's own upgrade comparison.
function Get-ProfileQualityRankMap {
    param([Parameter(Mandatory = $true)]$Profile)
    $map = @{}
    $rank = 0
    foreach ($item in @(Get-JsonProperty $Profile 'items')) {
        if ($null -eq $item) { continue }
        $allowed = Get-JsonProperty $item 'allowed'
        if ($null -ne $allowed -and -not $allowed) { continue }
        $q = Get-JsonProperty $item 'quality'
        if ($null -ne $q) {
            $qid = Get-JsonProperty $q 'id'
            if ($null -ne $qid) { $map[[int]$qid] = $rank }
            $rank++
            continue
        }
        $subs = Get-JsonProperty $item 'items'
        if ($null -ne $subs) {
            $anySub = $false
            foreach ($sub in @($subs)) {
                $subAllowed = Get-JsonProperty $sub 'allowed'
                if ($null -ne $subAllowed -and -not $subAllowed) { continue }
                $sq = Get-JsonProperty $sub 'quality'
                if ($null -ne $sq) {
                    $sqid = Get-JsonProperty $sq 'id'
                    if ($null -ne $sqid) { $map[[int]$sqid] = $rank; $anySub = $true }
                }
            }
            if ($anySub) {
                # The group's own id ranks with its members: Sonarr
                # profiles set the cutoff to a group id (e.g. the
                # "WEB 1080p" group), not a single quality id.
                $gid = Get-JsonProperty $item 'id'
                if ($null -ne $gid) { $map[[int]$gid] = $rank }
                $rank++
            }
        }
    }
    return $map
}

# $true = source meets the cutoff (safe to unmonitor), $false = below
# (leave monitored), $null = cannot decide (retry later).
function Test-QualityGate {
    param([Parameter(Mandatory = $true)]$Profile, [Parameter(Mandatory = $true)][int]$SourceQualityId)
    $map = Get-ProfileQualityRankMap -Profile $Profile
    $cutoff = Get-JsonProperty $Profile 'cutoff'
    if ($null -eq $cutoff) { return $null }
    if (-not $map.ContainsKey([int]$cutoff)) { return $null }
    # A source quality the profile does not allow ranks below
    # everything acceptable - Sonarr would upgrade it, so the gate
    # stays closed (do not freeze it).
    if (-not $map.ContainsKey($SourceQualityId)) { return $false }
    return ($map[$SourceQualityId] -ge $map[[int]$cutoff])
}

function Get-SonarrSeries {
    if ($null -ne $script:SonarrSeriesCache) { return $script:SonarrSeriesCache }
    $r = Invoke-ArrApi -Kind Sonarr -Method Get -Path "/api/v3/series"
    if (-not $r.Ok) { return $null }
    $script:SonarrSeriesCache = @($r.Data)
    return $script:SonarrSeriesCache
}

function Get-RadarrMovies {
    if ($null -ne $script:RadarrMovieCache) { return $script:RadarrMovieCache }
    $r = Invoke-ArrApi -Kind Radarr -Method Get -Path "/api/v3/movie"
    if (-not $r.Ok) { return $null }
    $script:RadarrMovieCache = @($r.Data)
    return $script:RadarrMovieCache
}

function Get-ArrProfile {
    param([Parameter(Mandatory = $true)][string]$Kind, [Parameter(Mandatory = $true)][int]$ProfileId)
    $k = "$Kind`:$ProfileId"
    if ($script:ProfileCache.ContainsKey($k)) { return $script:ProfileCache[$k] }
    $r = Invoke-ArrApi -Kind $Kind -Method Get -Path "/api/v3/qualityprofile/$ProfileId"
    if (-not $r.Ok) { return $null }
    $script:ProfileCache[$k] = $r.Data
    return $r.Data
}

# Loose title compare for the path-match fallback: letters/digits only.
function ConvertTo-TitleKey {
    param([string]$Text)
    if ([string]::IsNullOrWhiteSpace($Text)) { return "" }
    return (($Text.ToLowerInvariant()) -replace '[^a-z0-9]', '')
}

# Find the *arr record for a placed file and fill the placement's
# ArrKind / ids / source quality / profile. Outcome: Found (fields
# filled), NotFound (no record - placed without unmonitor), Error
# (API problem - retry next loop).
function Resolve-ArrTarget {
    param([Parameter(Mandatory = $true)]$Placement)
    $path = $Placement.OriginalPath
    # String-based path split (not [System.IO.Path]): the paths are
    # Windows paths by definition, and string ops behave the same
    # everywhere the logic is exercised.
    $slash = $path.LastIndexOf("\")
    $name = if ($slash -ge 0) { $path.Substring($slash + 1) } else { $path }
    $dir = if ($slash -ge 0) { $path.Substring(0, $slash) } else { "" }
    $pairs = @(Get-EpisodePairsFromName -Name $name)
    $airDate = ""
    if ($pairs.Count -eq 0) { $airDate = Get-AirDateFromName -Name $name }

    if ($pairs.Count -gt 0 -or $airDate.Length -gt 0) {
        # TV-shaped name (SxxExx, or a daily show's air date): Sonarr only.
        if (-not (Test-ArrConfigured -Kind Sonarr)) { return @{ Outcome = "Error"; Error = "Sonarr API key not configured" } }
        $seriesList = Get-SonarrSeries
        if ($null -eq $seriesList) { return @{ Outcome = "Error"; Error = "Sonarr series list unavailable" } }
        $series = $null
        $bestLen = -1
        foreach ($s in $seriesList) {
            $sp = Get-JsonProperty $s 'path'
            if ([string]::IsNullOrWhiteSpace([string]$sp)) { continue }
            $sp = ([string]$sp).TrimEnd("\")
            if (($dir -eq $sp -or $dir.StartsWith($sp + "\", [System.StringComparison]::OrdinalIgnoreCase)) -and $sp.Length -gt $bestLen) {
                $series = $s; $bestLen = $sp.Length
            }
        }
        if ($null -eq $series) {
            # Fallback: show-folder name vs series title (covers a
            # drive-letter/UNC difference between the *arr host and
            # this box). Check the file's folder and two parents.
            $folders = @()
            $d = $dir
            for ($i = 0; $i -lt 3 -and $d.Length -gt 0; $i++) {
                $idx = $d.LastIndexOf("\")
                $leaf = if ($idx -ge 0) { $d.Substring($idx + 1) } else { $d }
                $folders += ConvertTo-TitleKey $leaf
                if ($idx -lt 0) { break }
                $d = $d.Substring(0, $idx)
            }
            foreach ($s in $seriesList) {
                $tk = ConvertTo-TitleKey ([string](Get-JsonProperty $s 'title'))
                if ($tk.Length -gt 0 -and $folders -contains $tk) { $series = $s; break }
            }
        }
        if ($null -eq $series) { return @{ Outcome = "NotFound"; Error = "" } }
        $seriesId = [int](Get-JsonProperty $series 'id')
        $r = Invoke-ArrApi -Kind Sonarr -Method Get -Path "/api/v3/episode?seriesId=$seriesId&includeEpisodeFile=true"
        if (-not $r.Ok) { return @{ Outcome = "Error"; Error = ("Sonarr episode list failed: {0}" -f $r.Error) } }
        $ids = @()
        $qualityId = $null
        $qualityName = ""
        $anyFile = $false
        foreach ($ep in @($r.Data)) {
            $hit = $false
            if ($airDate.Length -gt 0) {
                if ([string](Get-JsonProperty $ep 'airDate') -eq $airDate) { $hit = $true }
            } else {
                $sn = Get-JsonProperty $ep 'seasonNumber'
                $en = Get-JsonProperty $ep 'episodeNumber'
                if ($null -eq $sn -or $null -eq $en) { continue }
                foreach ($p in $pairs) { if ($p.Season -eq [int]$sn -and $p.Episode -eq [int]$en) { $hit = $true; break } }
            }
            if (-not $hit) { continue }
            $ids += [int](Get-JsonProperty $ep 'id')
            $efid = Get-JsonProperty $ep 'episodeFileId'
            if ($null -ne $efid -and [int]$efid -gt 0) { $anyFile = $true }
            if ($null -eq $qualityId) {
                $ef = Get-JsonProperty $ep 'episodeFile'
                $qq = Get-JsonProperty (Get-JsonProperty $ef 'quality') 'quality'
                $qid = Get-JsonProperty $qq 'id'
                if ($null -ne $qid) {
                    $qualityId = [int]$qid
                    $qualityName = [string](Get-JsonProperty $qq 'name')
                }
            }
        }
        if ($ids.Count -eq 0) { return @{ Outcome = "NotFound"; Error = "" } }
        if ($null -eq $qualityId) {
            if (-not $anyFile) { return @{ Outcome = "NotFound"; Error = "matched episode currently has no file in Sonarr (deleted or not yet downloaded); placement closed - a future download will place and unmonitor fresh" } }
            return @{ Outcome = "Error"; Error = "matched episode has no file quality in Sonarr yet" }
        }
        $Placement.ArrKind = "Sonarr"
        $Placement.SeriesId = $seriesId
        $Placement.EpisodeIds = @($ids)
        $Placement.SourceQualityId = $qualityId
        $Placement.SourceQualityName = $qualityName
        $Placement.ProfileId = [int](Get-JsonProperty $series 'qualityProfileId')
        return @{ Outcome = "Found"; Error = "" }
    }

    # No SxxExx and no air date in the name: Radarr.
    if (-not (Test-ArrConfigured -Kind Radarr)) { return @{ Outcome = "Error"; Error = "Radarr API key not configured" } }
    $movies = Get-RadarrMovies
    if ($null -eq $movies) { return @{ Outcome = "Error"; Error = "Radarr movie list unavailable" } }
    $movie = $null
    $bestLen = -1
    foreach ($mv in $movies) {
        $mp = Get-JsonProperty $mv 'path'
        if ([string]::IsNullOrWhiteSpace([string]$mp)) { continue }
        $mp = ([string]$mp).TrimEnd("\")
        if (($dir -eq $mp -or $dir.StartsWith($mp + "\", [System.StringComparison]::OrdinalIgnoreCase)) -and $mp.Length -gt $bestLen) {
            $movie = $mv; $bestLen = $mp.Length
        }
    }
    if ($null -eq $movie) {
        $dirLeaf = $dir.Substring($dir.LastIndexOf("\") + 1)
        $folderKey = ConvertTo-TitleKey ($dirLeaf -replace '\s*\(\d{4}\)\s*$', '')
        if ($folderKey.Length -gt 0) {
            foreach ($mv in $movies) {
                if ((ConvertTo-TitleKey ([string](Get-JsonProperty $mv 'title'))) -eq $folderKey) { $movie = $mv; break }
            }
        }
    }
    if ($null -eq $movie) { return @{ Outcome = "NotFound"; Error = "" } }
    $mf = Get-JsonProperty $movie 'movieFile'
    $qq = Get-JsonProperty (Get-JsonProperty $mf 'quality') 'quality'
    $qid = Get-JsonProperty $qq 'id'
    if ($null -eq $qid) { return @{ Outcome = "Error"; Error = "matched movie has no file quality in Radarr yet" } }
    $Placement.ArrKind = "Radarr"
    $Placement.MovieId = [int](Get-JsonProperty $movie 'id')
    $Placement.SourceQualityId = [int]$qid
    $Placement.SourceQualityName = [string](Get-JsonProperty $qq 'name')
    $Placement.ProfileId = [int](Get-JsonProperty $movie 'qualityProfileId')
    return @{ Outcome = "Found"; Error = "" }
}

# Ask the *arr to rescan so it registers the placed .mp4 promptly.
# Best effort: a failed rescan never fails the placement.
function Invoke-ArrRescan {
    param([Parameter(Mandatory = $true)]$Placement)
    try {
        if ($Placement.ArrKind -eq "Sonarr" -and $null -ne $Placement.SeriesId) {
            $r = Invoke-ArrApi -Kind Sonarr -Method Post -Path "/api/v3/command" -Body @{ name = "RescanSeries"; seriesId = [int]$Placement.SeriesId }
            if (-not $r.Ok) { Write-Log ("Sonarr rescan trigger failed for {0}: {1}" -f $Placement.OriginalPath, $r.Error) "WARN" }
        } elseif ($Placement.ArrKind -eq "Radarr" -and $null -ne $Placement.MovieId) {
            $r = Invoke-ArrApi -Kind Radarr -Method Post -Path "/api/v3/command" -Body @{ name = "RescanMovie"; movieId = [int]$Placement.MovieId }
            if (-not $r.Ok) { Write-Log ("Radarr rescan trigger failed for {0}: {1}" -f $Placement.OriginalPath, $r.Error) "WARN" }
        }
    } catch {
        Write-Log ("Rescan trigger threw for {0}: $_" -f $Placement.OriginalPath) "WARN"
    }
}

# Gate decision for a .mp4 original BEFORE placement (10.5.0).
# An in-place placement replaces the original's content at
# placement time, so the gate must be read first: gate-passed
# (or no *arr record) replaces in place as before; below-gate
# or undecidable places the verified output BESIDE the
# original (.convertarr.mp4) so the original survives until
# the user's below-gate click (or the retry loop settles the
# gate). Resolves into a temp placement; the caller copies
# the resolved fields onto the real placement. Outcomes:
# Pass | BelowGate | NotFound | Error | Disabled.
function Get-Mp4GateDecision {
    param(
        [Parameter(Mandatory = $true)][string]$OriginalPath,
        [Parameter(Mandatory = $true)][bool]$IgnoreConvert
    )
    $temp = [pscustomobject]@{
        OriginalPath = $OriginalPath; OutputPath = ""
        ArrKind = ""; EpisodeIds = @(); MovieId = $null; SeriesId = $null
        SourceQualityId = $null; SourceQualityName = ""; ProfileId = $null
        GatePassed = $null; UnmonitorStatus = "Pending"
        Attempts = 0; LastAttemptAt = ""; LastError = ""
    }
    if (-not $EnableArrUnmonitor) { return @{ Outcome = "Disabled"; Placement = $temp } }
    if ($IgnoreConvert) { return @{ Outcome = "Pass"; Placement = $temp } }
    $r = Resolve-ArrTarget -Placement $temp
    if ($r.Outcome -eq "NotFound") { return @{ Outcome = "NotFound"; Placement = $temp } }
    if ($r.Outcome -eq "Error") {
        $temp.LastError = [string]$r.Error
        return @{ Outcome = "Error"; Placement = $temp }
    }
    $profile = Get-ArrProfile -Kind $temp.ArrKind -ProfileId ([int]$temp.ProfileId)
    if ($null -eq $profile) {
        $temp.LastError = "quality profile fetch failed"
        return @{ Outcome = "Error"; Placement = $temp }
    }
    $gate = Test-QualityGate -Profile $profile -SourceQualityId ([int]$temp.SourceQualityId)
    if ($null -eq $gate) {
        $temp.LastError = "quality gate could not be decided (cutoff missing from profile)"
        return @{ Outcome = "Error"; Placement = $temp }
    }
    $temp.GatePassed = $gate
    if ($gate) { return @{ Outcome = "Pass"; Placement = $temp } }
    return @{ Outcome = "BelowGate"; Placement = $temp }
}

# One unmonitor attempt for a placement. Updates its status in place.
# Returns $true when the placement changed (caller saves state).
function Invoke-ArrUnmonitor {
    param([Parameter(Mandatory = $true)]$Placement)
    # With the unmonitor off, make NO API calls at all - not even a
    # rescan trigger - so Sonarr/Radarr/Emby react to the placed
    # files on their own schedules and their natural two-file
    # behavior is what gets observed. Placements wait as Pending
    # until it is enabled.
    if (-not $EnableArrUnmonitor) { return $false }
    if ($Placement.IgnoreConvert) {
        # Convert Anyway placements stay monitored: the original is
        # still present, so there is no re-grab loop, and staying
        # monitored lets a later better release (e.g. an English dub)
        # still arrive. The replace pass never deletes an
        # ignore-convert original.
        if ($Placement.UnmonitorStatus -ne "SkippedIgnoreConvert") {
            $Placement.UnmonitorStatus = "SkippedIgnoreConvert"
            return $true
        }
        return $false
    }
    $resolved = ($Placement.ArrKind -eq "Sonarr" -and @($Placement.EpisodeIds).Count -gt 0) -or
                ($Placement.ArrKind -eq "Radarr" -and $null -ne $Placement.MovieId)
    if (-not $resolved) {
        $r = Resolve-ArrTarget -Placement $Placement
        if ($r.Outcome -eq "NotFound") {
            $Placement.UnmonitorStatus = "NotFound"
            if (-not [string]::IsNullOrWhiteSpace([string]$r.Error)) {
                Write-Log ("UNMONITOR: {0} - {1}" -f $Placement.OriginalPath, $r.Error) "WARN"
            } else {
                Write-Log ("UNMONITOR: {0} not found in Sonarr/Radarr - placed without unmonitor (nothing there to re-grab it)." -f $Placement.OriginalPath) "WARN"
            }
            return $true
        }
        if ($r.Outcome -eq "Error") {
            $Placement.UnmonitorStatus = "Failed"
            $Placement.Attempts = [int]$Placement.Attempts + 1
            $Placement.LastAttemptAt = (Get-Date).ToString("o")
            $Placement.LastError = $r.Error
            Write-Log ("UNMONITOR FAILED (resolve): {0} - {1}" -f $Placement.OriginalPath, $r.Error) "ERROR"
            return $true
        }
    }
    $profile = Get-ArrProfile -Kind $Placement.ArrKind -ProfileId ([int]$Placement.ProfileId)
    if ($null -eq $profile) {
        $Placement.UnmonitorStatus = "Failed"
        $Placement.Attempts = [int]$Placement.Attempts + 1
        $Placement.LastAttemptAt = (Get-Date).ToString("o")
        $Placement.LastError = "quality profile fetch failed"
        Write-Log ("UNMONITOR FAILED (profile): {0}" -f $Placement.OriginalPath) "ERROR"
        return $true
    }
    $gate = Test-QualityGate -Profile $profile -SourceQualityId ([int]$Placement.SourceQualityId)
    if ($null -eq $gate) {
        $Placement.UnmonitorStatus = "Failed"
        $Placement.Attempts = [int]$Placement.Attempts + 1
        $Placement.LastAttemptAt = (Get-Date).ToString("o")
        $Placement.LastError = "quality gate could not be decided (cutoff missing from profile)"
        Write-Log ("UNMONITOR FAILED (gate): {0}" -f $Placement.OriginalPath) "ERROR"
        return $true
    }
    $Placement.GatePassed = $gate
    if (-not $gate) {
        $Placement.UnmonitorStatus = "BelowGate"
        Write-Log ("UNMONITOR SKIPPED (below quality gate): {0} - source quality {1} is under the profile cutoff; left monitored so the upgrade path stays open." -f $Placement.OriginalPath, $Placement.SourceQualityName)
        Invoke-ArrRescan -Placement $Placement
        return $true
    }
    if ($Placement.ArrKind -eq "Sonarr") {
        $ids = @($Placement.EpisodeIds | ForEach-Object { [int]$_ })
        $r = Invoke-ArrApi -Kind Sonarr -Method Put -Path "/api/v3/episode/monitor" -Body @{ episodeIds = $ids; monitored = $false }
    } else {
        $r = Invoke-ArrApi -Kind Radarr -Method Put -Path "/api/v3/movie/editor" -Body @{ movieIds = @([int]$Placement.MovieId); monitored = $false }
    }
    $Placement.LastAttemptAt = (Get-Date).ToString("o")
    if ($r.Ok) {
        $Placement.UnmonitorStatus = "Done"
        $Placement.LastError = ""
        Write-Log ("UNMONITORED in {0}: {1} (source quality {2} meets the gate)." -f $Placement.ArrKind, $Placement.OriginalPath, $Placement.SourceQualityName)
        Invoke-ArrRescan -Placement $Placement
    } else {
        $Placement.UnmonitorStatus = "Failed"
        $Placement.Attempts = [int]$Placement.Attempts + 1
        $Placement.LastError = $r.Error
        Write-Log ("UNMONITOR FAILED: {0} - {1}" -f $Placement.OriginalPath, $r.Error) "ERROR"
    }
    return $true
}

# Retry every placement still waiting on its unmonitor. Runs each
# loop. New failures are emailed once (then daily while they persist)
# as ONE summary email. Returns $true when state changed.
function Process-PendingUnmonitors {
    param([Parameter(Mandatory = $true)]$State)
    # v9.0.13: only Replace (full automation) unmonitors. Place
    # mode records placements for manual cleanup and must never
    # touch a monitor flag.
    if ($Mode -ne "Replace") { return $false }
    if (-not $EnableArrUnmonitor) { return $false }
    if (-not (Test-ArrConfigured -Kind Sonarr) -and -not (Test-ArrConfigured -Kind Radarr)) { return $false }
    $changed = $false
    $newFailures = @()
    foreach ($p in @($State.Placements)) {
        if ($null -eq $p -or $null -eq $p.PSObject.Properties['UnmonitorStatus']) { continue }
        if ($p.UnmonitorStatus -notin @("Pending", "Failed")) { continue }
        # Re-queued (10.2.0): the re-placement owns the unmonitor.
        if (-not [string]::IsNullOrWhiteSpace([string](Get-PlacementField -Placement $p -Name 'RequeuedAt' -Default ''))) { continue }
        if (Invoke-ArrUnmonitor -Placement $p) { $changed = $true }
        if ($p.UnmonitorStatus -eq "Failed") {
            $emailDue = $true
            if (-not [string]::IsNullOrWhiteSpace([string]$p.LastEmailAt)) {
                try { if (((Get-Date) - [datetime]$p.LastEmailAt).TotalHours -lt 24) { $emailDue = $false } } catch { }
            }
            if ($emailDue) {
                $newFailures += $p
                $p.LastEmailAt = (Get-Date).ToString("o")
                $changed = $true
            }
        }
    }
    if ($newFailures.Count -gt 0) {
        $lines = @()
        $lines += ("The encode automation placed {0} converted file(s) but could not unmonitor them in Sonarr/Radarr. The placements are safe; the unmonitor will keep retrying every scan. Until it succeeds, Sonarr/Radarr could re-grab these - unmonitor them by hand if you see a re-download start." -f $newFailures.Count)
        $lines += ""
        foreach ($p in $newFailures) {
            $lines += ("- {0}" -f $p.OriginalPath)
            $lines += ("  Error: {0} (attempt {1})" -f $p.LastError, $p.Attempts)
        }
        Send-NotificationEmail -Subject ("Encode automation: unmonitor failing for {0} file(s)" -f $newFailures.Count) -Body ($lines -join "`n")
    }
    return $changed
}

# ---------------------------------------------------------------------
# Gate-gated replace - delete the original after the replace is
# proven. The replace pass runs every loop over placements whose
# unmonitor is Done (gate passed on SOURCE quality). A delete
# happens only when every precondition holds:
#   1. The original's CURRENT path resolves through the Sonarr/Radarr
#      API by episode/movie id - never the placement-time path, which
#      a Sonarr rename can strand.
#   2. The file at that path is still the file that was converted:
#      byte size from the placement's original key plus a probe
#      match. A fresh re-grab at the same path is a different size -
#      it is never deleted here; it converts on its own and
#      supersedes this placement.
#   3. The converted file verifies independently with ffprobe (video
#      + audio, h264, AAC mono/stereo, duration within tolerance of
#      the original) - state alone is never trusted.
#   4. The original is not in use: file-lock test + Emby active
#      sessions (SABnzbd active-job check when configured). A
#      blocked delete retries every 10 minutes for up to 3 hours
#      (the user's three-hour rule) and deletes at the first free
#      moment; if the window expires, the placement is flagged for
#      manual handling and never retried automatically.
# No size guard (the user's rule): output >= input still replaces; the
# gate is the only quality criterion. Below-gate placements keep
# both files and stay monitored; they ride the daily Needs
# Attention digest. The delete targets exactly one file - sidecars
# (artwork, subtitles, .nfo) are never touched. Hardlink-aware:
# reclaim counts bytes as freed only when the deleted link was the
# last one. Originals already deleted by hand close cleanly: the
# API shows the .mp4 adopted (or the original absent), the .mp4 is
# verified, and the placement completes without error.
# ---------------------------------------------------------------------

# StrictMode-safe access to placement fields. Placements recorded
# before the replace fields existed lack them; a bare
# $p.ReplaceStatus would throw.
function Get-PlacementField {
    param([Parameter(Mandatory = $true)]$Placement, [Parameter(Mandatory = $true)][string]$Name, $Default = "")
    if ($null -eq $Placement) { return $Default }
    $prop = $Placement.PSObject.Properties[$Name]
    if ($null -eq $prop) { return $Default }
    return $prop.Value
}

function Set-PlacementField {
    param([Parameter(Mandatory = $true)]$Placement, [Parameter(Mandatory = $true)][string]$Name, $Value)
    if ($null -ne $Placement.PSObject.Properties[$Name]) {
        $Placement.$Name = $Value
    } else {
        $Placement | Add-Member -NotePropertyName $Name -NotePropertyValue $Value
    }
}

function ConvertTo-DateOrNull {
    param([string]$Text)
    if ([string]::IsNullOrWhiteSpace($Text)) { return $null }
    try { return [datetime]$Text } catch { return $null }
}

# Parse a state key "FullPath|SizeBytes|LastWriteTimeUtcTicks".
# Windows paths cannot contain "|", so splitting on the last two
# separators is exact. Returns @{ Size = [long]; Ticks = [long] }
# or $null when the key does not parse.
function Get-OriginalKeyParts {
    param([Parameter(Mandatory = $true)][string]$Key)
    $parts = $Key -split '\|'
    if ($parts.Count -lt 3) { return $null }
    $size = 0L; $ticks = 0L
    if (-not [long]::TryParse($parts[$parts.Count - 2], [ref]$size)) { return $null }
    if (-not [long]::TryParse($parts[$parts.Count - 1], [ref]$ticks)) { return $null }
    return @{ Size = $size; Ticks = $ticks }
}

# Same media file? Normalized full-path equality, or same file name
# in the same parent folder (covers a drive-letter/UNC difference
# between the *arr/Emby host's view and this box's view).
function Test-SameMediaPath {
    param([string]$A, [string]$B)
    if ([string]::IsNullOrWhiteSpace($A) -or [string]::IsNullOrWhiteSpace($B)) { return $false }
    $na = ($A -replace '/', '\').TrimEnd('\')
    $nb = ($B -replace '/', '\').TrimEnd('\')
    if ([string]::Equals($na, $nb, [System.StringComparison]::OrdinalIgnoreCase)) { return $true }
    $ia = $na.LastIndexOf('\'); $ib = $nb.LastIndexOf('\')
    if ($ia -lt 0 -or $ib -lt 0) { return $false }
    $nameA = $na.Substring($ia + 1); $nameB = $nb.Substring($ib + 1)
    if (-not [string]::Equals($nameA, $nameB, [System.StringComparison]::OrdinalIgnoreCase)) { return $false }
    $dirA = $na.Substring(0, $ia); $dirB = $nb.Substring(0, $ib)
    $ja = $dirA.LastIndexOf('\'); $jb = $dirB.LastIndexOf('\')
    $leafA = if ($ja -ge 0) { $dirA.Substring($ja + 1) } else { $dirA }
    $leafB = if ($jb -ge 0) { $dirB.Substring($jb + 1) } else { $dirB }
    return [string]::Equals($leafA, $leafB, [System.StringComparison]::OrdinalIgnoreCase)
}

function Test-EmbyConfigured {
    return (-not [string]::IsNullOrWhiteSpace($EmbyApiKey)) -and (-not $EmbyApiKey.StartsWith("FILL-IN"))
}

function Test-SabnzbdConfigured {
    return (-not [string]::IsNullOrWhiteSpace($SabnzbdApiKey)) -and (-not $SabnzbdApiKey.StartsWith("FILL-IN"))
}

# Resolve the original's CURRENT path through the *arr API by
# episode/movie id (never trust the placement-time path). Outcomes:
#   Found          - the API tracks a file; Path is its current path
#   AlreadyAdopted - the API already tracks our converted .mp4
#   NoFile         - the episode/movie currently has no file
#   Error          - API problem; retry later
function Resolve-CurrentOriginalPath {
    param([Parameter(Mandatory = $true)]$Placement)
    if ($Placement.ArrKind -eq "Sonarr") {
        if (-not (Test-ArrConfigured -Kind Sonarr)) { return @{ Outcome = "Error"; Path = ""; Error = "Sonarr API key not configured" } }
        $seriesList = Get-SonarrSeries
        if ($null -eq $seriesList) { return @{ Outcome = "Error"; Path = ""; Error = "Sonarr series list unavailable" } }
        $seriesPath = ""
        foreach ($s in $seriesList) {
            if ([int](Get-JsonProperty $s 'id') -eq [int]$Placement.SeriesId) {
                $seriesPath = ([string](Get-JsonProperty $s 'path')).TrimEnd("\")
                break
            }
        }
        if ([string]::IsNullOrWhiteSpace($seriesPath)) { return @{ Outcome = "Error"; Path = ""; Error = "series id no longer in Sonarr" } }
        $r = Invoke-ArrApi -Kind Sonarr -Method Get -Path ("/api/v3/episode?seriesId={0}&includeEpisodeFile=true" -f [int]$Placement.SeriesId)
        if (-not $r.Ok) { return @{ Outcome = "Error"; Path = ""; Error = ("Sonarr episode list failed: {0}" -f $r.Error) } }
        $wanted = @{}
        foreach ($id in @($Placement.EpisodeIds)) { $wanted[[int]$id] = $true }
        $sawEpisode = $false
        foreach ($ep in @($r.Data)) {
            $epid = Get-JsonProperty $ep 'id'
            if ($null -eq $epid -or -not $wanted.ContainsKey([int]$epid)) { continue }
            $sawEpisode = $true
            $efid = Get-JsonProperty $ep 'episodeFileId'
            if ($null -eq $efid -or [int]$efid -le 0) { continue }
            $ef = Get-JsonProperty $ep 'episodeFile'
            $rel = [string](Get-JsonProperty $ef 'relativePath')
            if ([string]::IsNullOrWhiteSpace($rel)) { continue }
            $full = $seriesPath + "\" + ($rel -replace '/', '\').TrimStart('\')
            if (Test-SameMediaPath -A $full -B ([string]$Placement.OutputPath)) {
                return @{ Outcome = "AlreadyAdopted"; Path = $full; Error = "" }
            }
            if (Test-AdoptedOutputMatch -Placement $Placement -ResolvedPath $full) {
                return @{ Outcome = "AlreadyAdopted"; Path = $full; Error = "" }
            }
            return @{ Outcome = "Found"; Path = $full; Error = "" }
        }
        if (-not $sawEpisode) { return @{ Outcome = "Error"; Path = ""; Error = "episode ids no longer in Sonarr" } }
        return @{ Outcome = "NoFile"; Path = ""; Error = "" }
    }
    if ($Placement.ArrKind -eq "Radarr") {
        if (-not (Test-ArrConfigured -Kind Radarr)) { return @{ Outcome = "Error"; Path = ""; Error = "Radarr API key not configured" } }
        $r = Invoke-ArrApi -Kind Radarr -Method Get -Path ("/api/v3/movie/{0}" -f [int]$Placement.MovieId)
        if (-not $r.Ok) { return @{ Outcome = "Error"; Path = ""; Error = ("Radarr movie fetch failed: {0}" -f $r.Error) } }
        $mf = Get-JsonProperty $r.Data 'movieFile'
        $rel = [string](Get-JsonProperty $mf 'relativePath')
        if ([string]::IsNullOrWhiteSpace($rel)) { return @{ Outcome = "NoFile"; Path = ""; Error = "" } }
        $moviePath = ([string](Get-JsonProperty $r.Data 'path')).TrimEnd("\")
        $full = $moviePath + "\" + ($rel -replace '/', '\').TrimStart('\')
        if (Test-SameMediaPath -A $full -B ([string]$Placement.OutputPath)) {
            return @{ Outcome = "AlreadyAdopted"; Path = $full; Error = "" }
        }
        if (Test-AdoptedOutputMatch -Placement $Placement -ResolvedPath $full) {
            return @{ Outcome = "AlreadyAdopted"; Path = $full; Error = "" }
        }
        return @{ Outcome = "Found"; Path = $full; Error = "" }
    }
    return @{ Outcome = "Error"; Path = ""; Error = "placement has no *arr kind" }
}

# Is the API-resolved file our converted .mp4 under a new name?
# Sonarr renames an adopted .mp4 when the episode title is fixed,
# so the recorded OutputPath can go stale while the file itself is
# ours. Byte size from the placement's output key is the identity,
# same as the original side. A different .mp4 release fails the
# size check and reads as Found (the identity check then supersedes
# the placement).
function Test-AdoptedOutputMatch {
    param(
        [Parameter(Mandatory = $true)]$Placement,
        [Parameter(Mandatory = $true)][string]$ResolvedPath
    )
    if ([System.IO.Path]::GetExtension($ResolvedPath).ToLowerInvariant() -ne ".mp4") { return $false }
    $parts = Get-OriginalKeyParts -Key ([string]$Placement.OutputKey)
    if ($null -eq $parts) { return $false }
    try {
        return ((Get-Item -LiteralPath $ResolvedPath -ErrorAction Stop).Length -eq $parts.Size)
    } catch {
        return $false
    }
}

# Independent verification of the converted file before any delete:
# it must exist, probe clean, carry video + audio, be h264 with
# recipe audio (AAC mono/stereo present, optionally one English
# AC3/EAC3 surround track, no other codec - dual-track; AAC-only
# files verify exactly as before), and match the reference duration
# (the original's probe when given, else the duration recorded at
# placement) within tolerance. Never trust state alone.
# -PathOverride verifies a resolved path instead of the recorded
# OutputPath (the adopted-and-renamed case).
function Test-ConvertedFileSane {
    param(
        [Parameter(Mandatory = $true)]$Placement,
        $OriginalInfo = $null,
        [string]$PathOverride = ""
    )
    $outPath = if (-not [string]::IsNullOrWhiteSpace($PathOverride)) { $PathOverride } else { [string]$Placement.OutputPath }
    if (-not (Test-Path -LiteralPath $outPath)) {
        return @{ Sane = $false; Reason = "converted file is missing"; Info = $null }
    }
    $info = Get-MediaInfo -Path $outPath
    if ($null -eq $info) { return @{ Sane = $false; Reason = "ffprobe could not read the converted file"; Info = $null } }
    if (-not $info.HasVideo) { return @{ Sane = $false; Reason = "converted file has no video stream"; Info = $info } }
    if (-not $info.HasAudio) { return @{ Sane = $false; Reason = "converted file has no audio stream"; Info = $info } }
    if ($info.VideoCodec -ne "h264") { return @{ Sane = $false; Reason = ("converted file video codec is {0}, expected h264" -f $info.VideoCodec); Info = $info } }
    $audioReason = Test-AudioTracksSane -AudioTracks $info.AudioTracks
    if ($null -ne $audioReason) { return @{ Sane = $false; Reason = ("converted file audio is not the recipe: {0}" -f $audioReason); Info = $info } }
    foreach ($t in @($info.AudioTracks)) {
        $codec = ([string](Get-AudioTrackField -Track $t -Name 'Codec')).ToLowerInvariant()
        if ($codec -in @("ac3", "eac3") -and -not (Test-IsEnglishLanguage -Language ([string](Get-AudioTrackField -Track $t -Name 'Language')))) {
            return @{ Sane = $false; Reason = "converted file surround track is not English"; Info = $info }
        }
    }
    if ($null -eq $info.DurationSeconds) { return @{ Sane = $false; Reason = "converted file duration is unreadable"; Info = $info } }
    $refDuration = $null
    if ($null -ne $OriginalInfo -and $null -ne $OriginalInfo.DurationSeconds) {
        $refDuration = [double]$OriginalInfo.DurationSeconds
    } else {
        $stored = Get-PlacementField -Placement $Placement -Name 'SourceDurationSeconds' -Default $null
        if ($null -ne $stored) { $refDuration = [double]$stored }
    }
    if ($null -ne $refDuration) {
        $diff = [Math]::Abs($refDuration - [double]$info.DurationSeconds)
        if ($diff -gt $DurationToleranceSeconds) {
            return @{ Sane = $false; Reason = ("converted duration {0:N1}s differs from source {1:N1}s (tolerance {2}s)" -f $info.DurationSeconds, $refDuration, $DurationToleranceSeconds); Info = $info }
        }
    }
    return @{ Sane = $true; Reason = ""; Info = $info }
}

# Is the file at the resolved path still the file that was
# converted? Byte size from the placement's original key is the
# identity (a fresh re-grab at the same path is a different size to
# the byte); a probe match (video present, duration within
# tolerance of the converted file, and dual-track-aware
# English-track accounting - see below) is the belt. A size
# mismatch means Superseded -
# the new file converts on its own; never delete it here. A probe
# failure is not Superseded - it is a Failed verification.
function Test-OriginalMatchesPlacement {
    param(
        [Parameter(Mandatory = $true)]$Placement,
        [Parameter(Mandatory = $true)][string]$ResolvedPath,
        [Parameter(Mandatory = $true)]$ConvertedInfo,
        # State, for the re-tag decision lookup below. $null (older
        # callers/tests) keeps pre-decision accounting.
        $State = $null
    )
    $parts = Get-OriginalKeyParts -Key ([string]$Placement.OriginalKey)
    if ($null -eq $parts) { return @{ Match = $false; Superseded = $false; Reason = "placement original key does not parse"; Info = $null } }
    try {
        $file = Get-Item -LiteralPath $ResolvedPath -ErrorAction Stop
    } catch {
        return @{ Match = $false; Superseded = $false; Reason = "original vanished during verification"; Info = $null }
    }
    if ($file.Length -ne $parts.Size) {
        return @{ Match = $false; Superseded = $true; Reason = ("size changed ({0} bytes now, {1} at placement) - a different release sits at this path" -f $file.Length, $parts.Size); Info = $null }
    }
    $info = Get-MediaInfo -Path $ResolvedPath
    if ($null -eq $info) { return @{ Match = $false; Superseded = $false; Reason = "ffprobe could not read the original"; Info = $null } }
    if (-not $info.HasVideo) { return @{ Match = $false; Superseded = $false; Reason = "original has no video stream"; Info = $info } }
    if ($null -eq $info.DurationSeconds -or $null -eq $ConvertedInfo.DurationSeconds) {
        return @{ Match = $false; Superseded = $false; Reason = "duration unreadable on original or converted file"; Info = $info }
    }
    $diff = [Math]::Abs([double]$info.DurationSeconds - [double]$ConvertedInfo.DurationSeconds)
    if ($diff -gt $DurationToleranceSeconds) {
        return @{ Match = $false; Superseded = $false; Reason = ("original duration {0:N1}s differs from converted {1:N1}s" -f $info.DurationSeconds, $ConvertedInfo.DurationSeconds); Info = $info }
    }
    # Dual-track-aware English-track accounting. The dual-track
    # recipe derives an AAC stereo track FROM the kept surround
    # track, so a one-track English-surround source legitimately
    # becomes two English tracks (AAC + AC3/EAC3). A raw count
    # comparison would refuse exactly that case. Rule: converted
    # English tracks may exceed original English tracks by at most
    # the dual-track allowance (+1 when the converted file carries a
    # kept AC3/EAC3 surround track AND the original has an English
    # surround track, >2 channels - the AAC is derived from that
    # surround). Converted non-English tracks must be zero
    # (compliance already enforces English-only output; identity
    # still fails if any appear), and at least one converted English
    # track must exist. Extra English tracks with no surround to
    # derive them from still fail - the wrong-file guard keeps its
    # teeth.
    # Decided files: a decided file's untagged original tracks ARE
    # the English tracks the user confirmed - the conversion was made on
    # his word because AVI cannot hold the tag, so identity counts
    # them as English here too (including the surround allowance).
    # Without this, every gate-passed decision conversion would fail
    # identity (converted 1 English vs original 0) and its original
    # would never delete. Tagged-foreign tracks never count.
    $decisionEnglish = $false
    if ($null -ne $State) {
        if ($null -ne (Get-RetagDecision -State $State -Path $ResolvedPath)) { $decisionEnglish = $true }
        elseif ($null -ne (Get-RetagDecision -State $State -Path ([string]$Placement.OriginalPath))) { $decisionEnglish = $true }
    }
    $origEng = 0
    $origEngSurround = $false
    foreach ($t in @($info.AudioTracks)) {
        $origLang = [string](Get-AudioTrackField -Track $t -Name 'Language')
        $origIsEng = Test-IsEnglishLanguage $origLang
        if (-not $origIsEng -and $decisionEnglish -and [string]::IsNullOrEmpty($origLang)) { $origIsEng = $true }
        if ($origIsEng) {
            $origEng++
            $ch = Get-AudioTrackField -Track $t -Name 'Channels'
            if ($null -ne $ch -and [int]$ch -gt 2) { $origEngSurround = $true }
        }
    }
    $convEng = 0
    $convNonEng = 0
    $convKeptSurround = $false
    foreach ($t in @($ConvertedInfo.AudioTracks)) {
        if (Test-IsEnglishLanguage ([string](Get-AudioTrackField -Track $t -Name 'Language'))) {
            $convEng++
            $codec = ([string](Get-AudioTrackField -Track $t -Name 'Codec')).ToLowerInvariant()
            if ($codec -in @("ac3", "eac3")) { $convKeptSurround = $true }
        } else {
            $convNonEng++
        }
    }
    if ($convNonEng -gt 0) {
        return @{ Match = $false; Superseded = $false; Reason = ("converted file has {0} non-English audio track(s); a gate-passed conversion keeps English audio only" -f $convNonEng); Info = $info }
    }
    $allowance = 0
    if ($convKeptSurround -and $origEngSurround) { $allowance = 1 }
    if ($convEng -lt 1 -or $convEng -gt ($origEng + $allowance)) {
        return @{ Match = $false; Superseded = $false; Reason = ("converted file has {0} English audio track(s) vs {1} in the original (dual-track allowance +{2})" -f $convEng, $origEng, $allowance); Info = $info }
    }
    return @{ Match = $true; Superseded = $false; Reason = ""; Info = $info }
}

# Same media item, different file version? Same file stem (name
# without extension) in the same parent folder - covers the
# original .mkv vs the converted .mp4 beside it, and any
# drive-letter/UNC difference in the folder chain above it.
function Test-SameMediaStem {
    param([string]$A, [string]$B)
    if ([string]::IsNullOrWhiteSpace($A) -or [string]::IsNullOrWhiteSpace($B)) { return $false }
    $na = ($A -replace '/', '\').TrimEnd('\')
    $nb = ($B -replace '/', '\').TrimEnd('\')
    $ia = $na.LastIndexOf('\'); $ib = $nb.LastIndexOf('\')
    $nameA = if ($ia -ge 0) { $na.Substring($ia + 1) } else { $na }
    $nameB = if ($ib -ge 0) { $nb.Substring($ib + 1) } else { $nb }
    $stemA = $nameA -replace '\.[^.]+$', ''
    $stemB = $nameB -replace '\.[^.]+$', ''
    if (-not [string]::Equals($stemA, $stemB, [System.StringComparison]::OrdinalIgnoreCase)) { return $false }
    $dirA = if ($ia -ge 0) { $na.Substring(0, $ia) } else { "" }
    $dirB = if ($ib -ge 0) { $nb.Substring(0, $ib) } else { "" }
    $ja = $dirA.LastIndexOf('\'); $jb = $dirB.LastIndexOf('\')
    $leafA = if ($ja -ge 0) { $dirA.Substring($ja + 1) } else { $dirA }
    $leafB = if ($jb -ge 0) { $dirB.Substring($jb + 1) } else { $dirB }
    return [string]::Equals($leafA, $leafB, [System.StringComparison]::OrdinalIgnoreCase)
}

# Show/movie title key for a media path: walk up from the file's
# folder past "Season N" folders to the title folder, strip a
# trailing "(year)", letters/digits only - the same walk the
# SABnzbd job match uses.
function Get-TitleKeyFromPath {
    param([Parameter(Mandatory = $true)][string]$Path)
    $dir = ($Path -replace '/', '\')
    $slash = $dir.LastIndexOf("\")
    if ($slash -ge 0) { $dir = $dir.Substring(0, $slash) }
    $d = $dir
    for ($i = 0; $i -lt 3 -and $d.Length -gt 0; $i++) {
        $idx = $d.LastIndexOf("\")
        $leaf = if ($idx -ge 0) { $d.Substring($idx + 1) } else { $d }
        $candidate = ConvertTo-TitleKey ($leaf -replace '\s*\(\d{4}\)\s*$', '')
        if ($candidate.Length -gt 0 -and $candidate -notmatch '^season\d+$') { return $candidate }
        if ($idx -lt 0) { break }
        $d = $d.Substring(0, $idx)
    }
    return ""
}

# "(YYYY)" year from a media path, or 0 when none is named.
function Get-YearFromPath {
    param([Parameter(Mandatory = $true)][string]$Path)
    $m = [regex]::Match($Path, '\((\d{4})\)')
    if ($m.Success) { return [int]$m.Groups[1].Value }
    return 0
}

# Identity of a delete target for Emby session matching: every
# path version of the item (the delete target plus the
# placement's original/output), the show title key + episode
# pairs (or air date for daily shows) from the file name, and
# the movie year. Matching by ITEM - not only by exact path -
# is what stops a delete while someone watches the converted
# file (Dec 2026 incident: the original was deleted with no in-use
# block while the converted version was the one playing). A
# match only ever delays the delete; the locked-file retry rule
# (every 10 minutes for 3 hours, then flag, original kept)
# governs the wait.
function Get-EmbyTargetIdentity {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        $Placement = $null
    )
    $paths = @($Path)
    if ($null -ne $Placement) {
        foreach ($f in @('OriginalPath', 'OutputPath')) {
            $v = [string](Get-PlacementField -Placement $Placement -Name $f -Default '')
            if (-not [string]::IsNullOrWhiteSpace($v) -and $v -notin $paths) { $paths += $v }
        }
    }
    $name = ($Path -replace '/', '\')
    $slash = $name.LastIndexOf("\")
    if ($slash -ge 0) { $name = $name.Substring($slash + 1) }
    $pairs = @(Get-EpisodePairsFromName -Name $name)
    $airDate = ""
    if ($pairs.Count -eq 0) { $airDate = Get-AirDateFromName -Name $name }
    return @{
        Paths = $paths
        TitleKey = Get-TitleKeyFromPath -Path $Path
        EpisodePairs = $pairs
        AirDate = $airDate
        Year = Get-YearFromPath -Path $Path
    }
}

# Does this Emby NowPlayingItem refer to the delete target's
# item? Returns the match kind - "path" (exact file), "version"
# (same stem/folder, another extension), "episode" (same
# series + season + episode, or same daily air date), "movie"
# (same title, year agreeing when both name one) - or "" for no
# match. The exact-path check stays first and still blocks on
# its own; the item matches widen it, never narrow it.
function Test-EmbyItemMatchesTarget {
    param(
        [Parameter(Mandatory = $true)]$Item,
        [Parameter(Mandatory = $true)]$Target
    )
    $playing = [string](Get-JsonProperty $Item 'Path')
    if (-not [string]::IsNullOrWhiteSpace($playing)) {
        foreach ($p in @($Target.Paths)) {
            if (Test-SameMediaPath -A $playing -B $p) { return "path" }
        }
        foreach ($p in @($Target.Paths)) {
            if (Test-SameMediaStem -A $playing -B $p) { return "version" }
        }
    }
    $type = [string](Get-JsonProperty $Item 'Type')
    if ($type -eq "Episode") {
        $seriesKey = ConvertTo-TitleKey ([string](Get-JsonProperty $Item 'SeriesName'))
        if ($seriesKey.Length -eq 0 -or $seriesKey -ne $Target.TitleKey) { return "" }
        $season = Get-JsonProperty $Item 'ParentIndexNumber'
        $epFirst = Get-JsonProperty $Item 'IndexNumber'
        $epLast = Get-JsonProperty $Item 'IndexNumberEnd'
        if ($null -ne $season -and $null -ne $epFirst) {
            $lo = [int]$epFirst
            $hi = $lo
            if ($null -ne $epLast -and [int]$epLast -gt $lo) { $hi = [int]$epLast }
            foreach ($pair in @($Target.EpisodePairs)) {
                if ([int]$pair.Season -eq [int]$season -and [int]$pair.Episode -ge $lo -and [int]$pair.Episode -le $hi) {
                    return "episode"
                }
            }
        }
        # Daily shows match by air date instead of SxxExx.
        if (-not [string]::IsNullOrWhiteSpace([string]$Target.AirDate)) {
            $premiere = [string](Get-JsonProperty $Item 'PremiereDate')
            if ($premiere.StartsWith([string]$Target.AirDate)) { return "episode" }
        }
        return ""
    }
    if ($type -eq "Movie") {
        $movieKey = ConvertTo-TitleKey ([string](Get-JsonProperty $Item 'Name'))
        if ($movieKey.Length -eq 0 -or $movieKey -ne $Target.TitleKey) { return "" }
        $year = Get-JsonProperty $Item 'ProductionYear'
        if ($null -ne $year -and [int]$Target.Year -gt 0 -and [int]$year -ne [int]$Target.Year) { return "" }
        return "movie"
    }
    return ""
}

# Emby active-session check: is anyone watching this item right
# now - the delete target itself, another file version of it,
# or the same episode/movie under any path Emby reports? Emby
# does not lock files during playback, so this API check is the
# stream protection. Checked=$false means the check could not
# run - the caller treats that as blocked, never as free.
function Test-EmbyFileInUse {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        $Placement = $null
    )
    $uri = $EmbyUrl.TrimEnd("/") + "/Sessions"
    try {
        $sessions = Invoke-RestMethod -Uri $uri -Method Get -Headers @{ "X-Emby-Token" = $EmbyApiKey } -TimeoutSec 15 -ErrorAction Stop
    } catch {
        return @{ InUse = $false; Checked = $false; Error = "$_"; MatchedBy = ""; PlayingPath = "" }
    }
    $target = Get-EmbyTargetIdentity -Path $Path -Placement $Placement
    foreach ($s in @($sessions)) {
        $item = Get-JsonProperty $s 'NowPlayingItem'
        if ($null -eq $item) { continue }
        $matchedBy = Test-EmbyItemMatchesTarget -Item $item -Target $target
        if (-not [string]::IsNullOrWhiteSpace($matchedBy)) {
            return @{ InUse = $true; Checked = $true; Error = ""; MatchedBy = $matchedBy; PlayingPath = [string](Get-JsonProperty $item 'Path') }
        }
    }
    return @{ InUse = $false; Checked = $true; Error = ""; MatchedBy = ""; PlayingPath = "" }
}

# SABnzbd active-job check: is a download job matching this
# placement still active (queue, or recent history not yet
# Completed/Failed)? Matching is by normalized job name: the
# show/movie title key plus the SxxExx token when the file has
# one. Checked=$false means the check could not run.
function Test-SabnzbdJobActive {
    param([Parameter(Mandatory = $true)]$Placement)
    $name = [string]$Placement.OriginalPath
    $slash = $name.LastIndexOf("\")
    if ($slash -ge 0) { $name = $name.Substring($slash + 1) }
    $pairs = @(Get-EpisodePairsFromName -Name $name)
    $tokens = @()
    foreach ($p in $pairs) { $tokens += ("s{0:00}e{1:00}" -f $p.Season, $p.Episode) }
    $dir = [string]$Placement.OriginalPath
    $dslash = $dir.LastIndexOf("\")
    if ($dslash -ge 0) { $dir = $dir.Substring(0, $dslash) }
    $titleKey = ""
    $d = $dir
    for ($i = 0; $i -lt 3 -and $d.Length -gt 0; $i++) {
        $idx = $d.LastIndexOf("\")
        $leaf = if ($idx -ge 0) { $d.Substring($idx + 1) } else { $d }
        $candidate = ConvertTo-TitleKey ($leaf -replace '\s*\(\d{4}\)\s*$', '')
        if ($candidate.Length -gt 0 -and $candidate -notmatch '^season\d+$') { $titleKey = $candidate; break }
        if ($idx -lt 0) { break }
        $d = $d.Substring(0, $idx)
    }
    $jobNames = @()
    try {
        $qUri = $SabnzbdUrl.TrimEnd("/") + "/api?mode=queue&output=json&apikey=" + [uri]::EscapeDataString($SabnzbdApiKey)
        $q = Invoke-RestMethod -Uri $qUri -Method Get -TimeoutSec 15 -ErrorAction Stop
        foreach ($slot in @(Get-JsonProperty (Get-JsonProperty $q 'queue') 'slots')) {
            $jobNames += [string](Get-JsonProperty $slot 'filename')
        }
        $hUri = $SabnzbdUrl.TrimEnd("/") + "/api?mode=history&limit=15&output=json&apikey=" + [uri]::EscapeDataString($SabnzbdApiKey)
        $h = Invoke-RestMethod -Uri $hUri -Method Get -TimeoutSec 15 -ErrorAction Stop
        foreach ($slot in @(Get-JsonProperty (Get-JsonProperty $h 'history') 'slots')) {
            $status = [string](Get-JsonProperty $slot 'status')
            if ($status -in @("Completed", "Failed")) { continue }
            $jobNames += [string](Get-JsonProperty $slot 'name')
        }
    } catch {
        return @{ Active = $false; Checked = $false; Error = "$_" }
    }
    foreach ($job in $jobNames) {
        if ([string]::IsNullOrWhiteSpace($job)) { continue }
        $jobKey = ConvertTo-TitleKey $job
        if ($titleKey.Length -gt 0 -and -not $jobKey.Contains($titleKey)) { continue }
        if ($tokens.Count -eq 0) { return @{ Active = $true; Checked = $true; Error = "" } }
        foreach ($t in $tokens) {
            if ($jobKey.Contains($t)) { return @{ Active = $true; Checked = $true; Error = "" } }
        }
    }
    return @{ Active = $false; Checked = $true; Error = "" }
}

# Combined in-use decision for a delete target. Blocked=$true with
# a plain reason whenever the file is in use OR a configured check
# could not run - a delete never proceeds on a guess.
function Test-ReplaceBlocked {
    param(
        [Parameter(Mandatory = $true)]$Placement,
        [Parameter(Mandatory = $true)][string]$Path
    )
    if (Test-FileLocked -Path $Path) {
        return @{ Blocked = $true; Reason = "file is locked (in use)" }
    }
    if (Test-EmbyConfigured) {
        $emby = Test-EmbyFileInUse -Path $Path -Placement $Placement
        if (-not $emby.Checked) { return @{ Blocked = $true; Reason = ("Emby in-use check failed: {0}" -f $emby.Error) } }
        if ($emby.InUse) {
            $reason = "being watched in Emby"
            if ($emby.MatchedBy -eq "version") { $reason = "being watched in Emby (converted file of the same episode/movie)" }
            elseif ($emby.MatchedBy -eq "episode") { $reason = "being watched in Emby (same episode)" }
            elseif ($emby.MatchedBy -eq "movie") { $reason = "being watched in Emby (same movie)" }
            return @{ Blocked = $true; Reason = $reason }
        }
    } elseif (-not $AllowDeleteWithoutEmbyCheck) {
        return @{ Blocked = $true; Reason = "Emby API key not configured - fill in `$EmbyApiKey or set `$AllowDeleteWithoutEmbyCheck" }
    }
    if (Test-SabnzbdConfigured) {
        $sab = Test-SabnzbdJobActive -Placement $Placement
        if (-not $sab.Checked) { return @{ Blocked = $true; Reason = ("SABnzbd check failed: {0}" -f $sab.Error) } }
        if ($sab.Active) { return @{ Blocked = $true; Reason = "a matching SABnzbd job is still active" } }
    }
    return @{ Blocked = $false; Reason = "" }
}

# Hardlink count via fsutil. $null when it cannot be determined
# (fsutil missing or failed) - reclaim reporting then counts the
# size but the log says the count was unknown.
function Get-HardlinkCount {
    param([Parameter(Mandatory = $true)][string]$Path)
    try {
        $out = & fsutil hardlink list $Path 2>$null
        if ($LASTEXITCODE -ne 0) { return $null }
        $lines = @($out | Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) })
        if ($lines.Count -eq 0) { return $null }
        return $lines.Count
    } catch {
        return $null
    }
}

# "Show - Season N" (or the folder name for movies/daily shows) -
# the grouping label for the below-gate email. String ops only, the
# paths are Windows paths by definition.
function Get-ShowSeasonLabel {
    param([Parameter(Mandatory = $true)][string]$Path)
    $slash = $Path.LastIndexOf("\")
    $name = if ($slash -ge 0) { $Path.Substring($slash + 1) } else { $Path }
    $dir = if ($slash -ge 0) { $Path.Substring(0, $slash) } else { "" }
    $show = ""
    $d = $dir
    for ($i = 0; $i -lt 3 -and $d.Length -gt 0; $i++) {
        $idx = $d.LastIndexOf("\")
        $leaf = if ($idx -ge 0) { $d.Substring($idx + 1) } else { $d }
        if ($leaf -notmatch '(?i)^season\s*\d+$') { $show = $leaf; break }
        if ($idx -lt 0) { break }
        $d = $d.Substring(0, $idx)
    }
    if ([string]::IsNullOrWhiteSpace($show)) { $show = $name }
    $pairs = @(Get-EpisodePairsFromName -Name $name)
    if ($pairs.Count -gt 0) { return ("{0} - Season {1}" -f $show, $pairs[0].Season) }
    return $show
}

# ---------------------------------------------------------------------
# Arr audit: once a day, inside the Needs Attention digest, ask
# Sonarr/Radarr for everything downloaded but still monitored and
# account for each item against Convertarr's own state. Convertarr's
# ledger says what it DID; the audit checks what the *arrs currently
# BELIEVE - drift between the two (a manual re-monitor, an *arr
# database restore, a pre-gate conversion or compliant skip that
# never got an unmonitor) surfaces here instead of hiding.
# Classification:
#   ExpectedHold    - below the quality gate (placement-backed,
#                     or a compliant skip / pre-gate file): left
#                     monitored on purpose so the upgrade path
#                     stays open.
#   Pending         - Convertarr already owns it: flagged, awaiting
#                     a re-tag decision, or a placement whose
#                     unmonitor is Pending/Failed (the retry loop
#                     and the error emails own those).
#   RepairCandidate - the gate passes and Convertarr believes the
#                     unmonitor is done (or the file is a compliant
#                     skip / pre-gate conversion that never had
#                     one): re-run the unmonitor now.
#   Unexplained     - no Convertarr record accounts for it.
# Sonarr items also carry a Live/Dormant dimension: Sonarr only
# searches monitored SERIES, so an episode-monitored file in an
# unmonitored series is dormant (no re-download loop can start from
# it). Dormant items run the same bucket logic for reporting, but
# land on their own digest line, never count as unexplained, and
# never force a send. Gate-passed dormant items are still
# unmonitored (harmless board hygiene) and reported as cleaned under
# the dormant line. A missing series monitored flag reads as live -
# never hide an item from the unexplained list on absent data.
# Radarr has no series level; movies are live by definition.
# Repairs are the only writes; everything else is read-only. A
# clean audit never forces the digest to send ("nothing needs
# attention = no email" stands); unexplained items, repairs, and an
# audit that could not run do.
# ---------------------------------------------------------------------

function Get-ArrAuditItems {
    # Fresh *arr state: the series/movie caches are deliberately
    # bypassed - the audit grades what the *arrs believe NOW,
    # not a snapshot from earlier in the run. All-or-nothing:
    # any failed call fails the audit, so a "clean" verdict
    # always means everything was actually checked.
    # includeEpisodeFile=true carries each episode's file path,
    # quality, and size in the episode list itself (the same
    # shape Resolve-ArrTarget uses), so classification needs
    # no per-episode file calls.
    $items = @()
    $sonarr = Test-ArrConfigured -Kind Sonarr
    $radarr = Test-ArrConfigured -Kind Radarr
    if (-not $sonarr -and -not $radarr) {
        return @{ Ok = $false; Skipped = $true; Error = "Sonarr/Radarr unmonitor not configured"; Items = @() }
    }
    if ($sonarr) {
        $r = Invoke-ArrApi -Kind Sonarr -Method Get -Path "/api/v3/series"
        if (-not $r.Ok) { return @{ Ok = $false; Skipped = $false; Error = ("Sonarr series list failed: {0}" -f $r.Error); Items = @() } }
        foreach ($s in @($r.Data)) {
            if ($null -eq $s) { continue }
            $seriesId = Get-JsonProperty $s 'id'
            if ($null -eq $seriesId) { continue }
            $er = Invoke-ArrApi -Kind Sonarr -Method Get -Path ("/api/v3/episode?seriesId={0}&includeEpisodeFile=true" -f [int]$seriesId)
            if (-not $er.Ok) { return @{ Ok = $false; Skipped = $false; Error = ("Sonarr episode list failed for series {0}: {1}" -f $seriesId, $er.Error); Items = @() } }
            $seriesPath = ([string](Get-JsonProperty $s 'path')).TrimEnd("\")
            # Series-level monitored flag (the dormant split): Sonarr
            # only searches monitored SERIES, so an episode-monitored
            # file in an unmonitored series is dormant - no
            # re-download loop can start from it.
            $seriesMonitored = Get-JsonProperty $s 'monitored'
            foreach ($ep in @($er.Data)) {
                if ($null -eq $ep) { continue }
                if ((Get-JsonProperty $ep 'monitored') -ne $true) { continue }
                if ((Get-JsonProperty $ep 'hasFile') -ne $true) { continue }
                $episodeId = Get-JsonProperty $ep 'id'
                if ($null -eq $episodeId) { continue }
                $ef = Get-JsonProperty $ep 'episodeFile'
                $rel = [string](Get-JsonProperty $ef 'relativePath')
                $filePath = ""
                if (-not [string]::IsNullOrWhiteSpace($rel) -and -not [string]::IsNullOrWhiteSpace($seriesPath)) {
                    $filePath = $seriesPath + "\" + ($rel -replace '/', '\').TrimStart('\')
                }
                $qq = Get-JsonProperty (Get-JsonProperty $ef 'quality') 'quality'
                $items += @{
                    Kind = "Sonarr"
                    EpisodeId = [int]$episodeId
                    MovieId = $null
                    SeriesId = [int]$seriesId
                    SeriesTitle = [string](Get-JsonProperty $s 'title')
                    SeriesMonitored = $seriesMonitored
                    Season = [int](Get-JsonProperty $ep 'seasonNumber')
                    Episode = [int](Get-JsonProperty $ep 'episodeNumber')
                    Title = [string](Get-JsonProperty $ep 'title')
                    Year = $null
                    ProfileId = Get-JsonProperty $s 'qualityProfileId'
                    FilePath = $filePath
                    QualityId = Get-JsonProperty $qq 'id'
                    QualityName = [string](Get-JsonProperty $qq 'name')
                    Size = Get-JsonProperty $ef 'size'
                    Detail = ""
                }
            }
        }
    }
    if ($radarr) {
        $r = Invoke-ArrApi -Kind Radarr -Method Get -Path "/api/v3/movie"
        if (-not $r.Ok) { return @{ Ok = $false; Skipped = $false; Error = ("Radarr movie list failed: {0}" -f $r.Error); Items = @() } }
        foreach ($mv in @($r.Data)) {
            if ($null -eq $mv) { continue }
            if ((Get-JsonProperty $mv 'monitored') -ne $true) { continue }
            if ((Get-JsonProperty $mv 'hasFile') -ne $true) { continue }
            $movieId = Get-JsonProperty $mv 'id'
            if ($null -eq $movieId) { continue }
            $mf = Get-JsonProperty $mv 'movieFile'
            $filePath = [string](Get-JsonProperty $mf 'path')
            if ([string]::IsNullOrWhiteSpace($filePath)) {
                $rel = [string](Get-JsonProperty $mf 'relativePath')
                $moviePath = ([string](Get-JsonProperty $mv 'path')).TrimEnd("\")
                if (-not [string]::IsNullOrWhiteSpace($rel) -and -not [string]::IsNullOrWhiteSpace($moviePath)) {
                    $filePath = $moviePath + "\" + ($rel -replace '/', '\').TrimStart('\')
                }
            }
            $qq = Get-JsonProperty (Get-JsonProperty $mf 'quality') 'quality'
            $items += @{
                Kind = "Radarr"
                EpisodeId = $null
                MovieId = [int]$movieId
                SeriesId = $null
                SeriesTitle = ""
                SeriesMonitored = $true   # Radarr has no series level; a monitored movie is live by definition
                Season = $null
                Episode = $null
                Title = [string](Get-JsonProperty $mv 'title')
                Year = Get-JsonProperty $mv 'year'
                ProfileId = Get-JsonProperty $mv 'qualityProfileId'
                FilePath = $filePath
                QualityId = Get-JsonProperty $qq 'id'
                QualityName = [string](Get-JsonProperty $qq 'name')
                Size = Get-JsonProperty $mf 'size'
                Detail = ""
            }
        }
    }
    return @{ Ok = $true; Skipped = $false; Error = ""; Items = $items }
}

function Get-ArrAuditPathKey {
    param([string]$Path)
    if ([string]::IsNullOrWhiteSpace($Path)) { return "" }
    return (($Path -replace '/', '\').TrimEnd('\')).ToLowerInvariant()
}

function Get-ArrAuditLeafKey {
    # Parent-folder leaf + file name + byte size: the
    # drive-view-proof identity (same shape Test-SameMediaPath
    # compares, with size corroboration).
    param([string]$Path, $Size)
    $norm = Get-ArrAuditPathKey -Path $Path
    $idx = $norm.LastIndexOf('\')
    if ($idx -lt 0) { return ("{0}|{1}" -f $norm, $Size) }
    $name = $norm.Substring($idx + 1)
    $dir = $norm.Substring(0, $idx)
    $j = $dir.LastIndexOf('\')
    $leaf = if ($j -ge 0) { $dir.Substring($j + 1) } else { $dir }
    return ("{0}|{1}|{2}" -f $leaf, $name, $Size)
}

function Get-ArrAuditContext {
    # Lookup structures over Convertarr state: placements by
    # episode/movie id (later placements win - the most recent
    # placement is the live one), flagged and live pending
    # paths, and the Processed ledger in three match tiers.
    param([Parameter(Mandatory = $true)]$State)
    $byEpisode = @{}
    $byMovie = @{}
    foreach ($p in @($State.Placements)) {
        if ($null -eq $p) { continue }
        foreach ($eid in @(Get-PlacementField -Placement $p -Name 'EpisodeIds' -Default @())) {
            if ($null -ne $eid) { $byEpisode[[int]$eid] = $p }
        }
        $mid = Get-PlacementField -Placement $p -Name 'MovieId' -Default $null
        if ($null -ne $mid) { $byMovie[[int]$mid] = $p }
    }
    $flaggedPaths = @()
    foreach ($f in @($State.Flagged)) {
        if ($null -ne $f -and $null -ne $f.PSObject.Properties['Path']) { $flaggedPaths += [string]$f.Path }
    }
    $pendingPaths = @()
    $liveKeys = Get-PendingReTagKeys
    foreach ($e in @(Get-PendingReTagEntries)) {
        if ($null -eq $e -or $null -eq $e.PSObject.Properties['Key']) { continue }
        if (-not $liveKeys.ContainsKey([string]$e.Key)) { continue }
        $pendingPaths += [string]$e.Path
    }
    $processedKeys = @{}
    $processedPaths = @{}
    $processedLeaf = @{}
    foreach ($e in @($State.Processed)) {
        if ($null -eq $e) { continue }
        $k = [string](Get-JsonProperty $e 'Key')
        if (-not [string]::IsNullOrWhiteSpace($k)) {
            $processedKeys[$k] = $true
            $parts = Get-OriginalKeyParts -Key $k
            $kp = [string](Get-JsonProperty $e 'Path')
            if ($null -ne $parts -and -not [string]::IsNullOrWhiteSpace($kp)) {
                $processedLeaf[(Get-ArrAuditLeafKey -Path $kp -Size $parts.Size)] = $true
            }
        }
        foreach ($pp in @([string](Get-JsonProperty $e 'Path'), [string](Get-JsonProperty $e 'OutputPath'))) {
            if (-not [string]::IsNullOrWhiteSpace($pp)) { $processedPaths[(Get-ArrAuditPathKey -Path $pp)] = $true }
        }
    }
    return @{
        ByEpisode = $byEpisode
        ByMovie = $byMovie
        FlaggedPaths = $flaggedPaths
        PendingPaths = $pendingPaths
        ProcessedKeys = $processedKeys
        ProcessedPaths = $processedPaths
        ProcessedLeaf = $processedLeaf
    }
}

function Test-ArrAuditProcessedHit {
    # Did Convertarr process this exact file (compliant skip or
    # pre-gate-era conversion)? Three tiers: (1) exact state
    # key from a live stat; (2) same full path in the ledger
    # (the path-only fallback when the file cannot be stat'ed);
    # (3) parent leaf + name + byte size (drive-view-proof).
    param(
        [Parameter(Mandatory = $true)]$Item,
        [Parameter(Mandatory = $true)]$Context
    )
    $path = [string]$Item.FilePath
    if ([string]::IsNullOrWhiteSpace($path)) { return $false }
    try {
        $f = Get-Item -LiteralPath $path -ErrorAction Stop
        if ($Context.ProcessedKeys.ContainsKey((Get-FileKey -File $f))) { return $true }
    } catch { }
    if ($Context.ProcessedPaths.ContainsKey((Get-ArrAuditPathKey -Path $path))) { return $true }
    if ($null -ne $Item.Size) {
        if ($Context.ProcessedLeaf.ContainsKey((Get-ArrAuditLeafKey -Path $path -Size $Item.Size))) { return $true }
    }
    return $false
}

function Classify-ArrAuditItem {
    param(
        [Parameter(Mandatory = $true)]$Item,
        [Parameter(Mandatory = $true)]$Context
    )
    $placement = $null
    if ($Item.Kind -eq "Sonarr" -and $null -ne $Item.EpisodeId -and $Context.ByEpisode.ContainsKey([int]$Item.EpisodeId)) {
        $placement = $Context.ByEpisode[[int]$Item.EpisodeId]
    }
    if ($Item.Kind -eq "Radarr" -and $null -ne $Item.MovieId -and $Context.ByMovie.ContainsKey([int]$Item.MovieId)) {
        $placement = $Context.ByMovie[[int]$Item.MovieId]
    }
    if ($null -ne $placement) {
        # Output missing (10.2.0): the converted file vanished
        # (re-grabbed?) and the original is re-queued for
        # conversion - pending pipeline work, never an expected
        # hold and never a repair candidate.
        if (Test-PlacementOutputMissing -Placement $placement) {
            return @{ Class = "Pending"; Detail = "converted output missing - re-conversion queued" }
        }
        # Both-files re-grab (10.3.0): a re-grab landed beside
        # the standing converted file and re-conversion is
        # queued - pending pipeline work, never a hold (the
        # below-gate bucket below would misread it as the user's
        # call while the pipeline already owns it).
        if (-not [string]::IsNullOrWhiteSpace([string](Get-PlacementField -Placement $placement -Name 'RegrabbedAt' -Default ''))) {
            return @{ Class = "Pending"; Detail = "re-grab beside output - re-conversion queued" }
        }
        if ((Get-PlacementField -Placement $placement -Name 'IgnoreConvert' -Default $false) -eq $true) {
            return @{ Class = "ExpectedHold"; Detail = "ignore-convert keep (stays monitored on purpose)" }
        }
        $gate = Get-PlacementField -Placement $placement -Name 'GatePassed' -Default $null
        $us = [string](Get-PlacementField -Placement $placement -Name 'UnmonitorStatus' -Default '')
        if ($gate -eq $false) {
            return @{ Class = "ExpectedHold"; Detail = ("below the quality gate (source quality: {0})" -f (Get-PlacementField -Placement $placement -Name 'SourceQualityName' -Default '')) }
        }
        if ($gate -eq $true -and $us -eq "Done") {
            return @{ Class = "RepairCandidate"; Detail = "placement was unmonitored, but the *arr shows it monitored again" }
        }
        # Failed/Pending (the retry loop owns it, error emails
        # already cover it) and every other placement state
        # (NotFound, Disabled, gate not yet decided): Convertarr
        # has a record, so the audit leaves it to the pipeline.
        return @{ Class = "Pending"; Detail = ("placement unmonitor {0}" -f $us) }
    }
    $path = [string]$Item.FilePath
    if (-not [string]::IsNullOrWhiteSpace($path)) {
        foreach ($fp in @($Context.FlaggedPaths)) {
            if (Test-SameMediaPath -A $path -B $fp) { return @{ Class = "Pending"; Detail = "flagged file" } }
        }
        foreach ($pp in @($Context.PendingPaths)) {
            if (Test-SameMediaPath -A $path -B $pp) { return @{ Class = "Pending"; Detail = "awaiting your re-tag decision" } }
        }
    }
    if (Test-ArrAuditProcessedHit -Item $Item -Context $Context) {
        # Compliant skip or a conversion from before the gate/
        # unmonitor existed: Convertarr processed the file but
        # no placement (hence no unmonitor) was ever recorded.
        # The gate decides now, from the *arr's own quality,
        # exactly as it would have then.
        if ($null -eq $Item.QualityId -or $null -eq $Item.ProfileId) {
            return @{ Class = "Unexplained"; Detail = "processed file, but the *arr reports no file quality/profile to gate on" }
        }
        $profile = Get-ArrProfile -Kind $Item.Kind -ProfileId ([int]$Item.ProfileId)
        if ($null -eq $profile) {
            return @{ Class = "Unexplained"; Detail = "processed file, but the quality profile fetch failed" }
        }
        $gate = Test-QualityGate -Profile $profile -SourceQualityId ([int]$Item.QualityId)
        if ($gate -eq $true) {
            return @{ Class = "RepairCandidate"; Detail = ("Convertarr-processed (trusted output or pre-gate conversion) - source quality {0} meets the gate" -f $Item.QualityName) }
        }
        if ($gate -eq $false) {
            return @{ Class = "ExpectedHold"; Detail = ("below the quality gate (source quality: {0})" -f $Item.QualityName) }
        }
        return @{ Class = "Unexplained"; Detail = "processed file, but the quality gate could not be decided" }
    }
    return @{ Class = "Unexplained"; Detail = "no Convertarr record (not processed, placed, flagged, or pending)" }
}

function Invoke-ArrAuditUnmonitor {
    # The same unmonitor calls Invoke-ArrUnmonitor makes,
    # batched (one PUT for all ids). A batch failure falls
    # back to per-item calls so one bad id cannot sink the
    # rest. Returns the ids whose unmonitor failed.
    param(
        [Parameter(Mandatory = $true)][string]$Kind,
        [Parameter(Mandatory = $true)][int[]]$Ids
    )
    $failed = @()
    if ($Ids.Count -eq 0) { return $failed }
    if ($Kind -eq "Sonarr") {
        $r = Invoke-ArrApi -Kind Sonarr -Method Put -Path "/api/v3/episode/monitor" -Body @{ episodeIds = $Ids; monitored = $false }
    } else {
        $r = Invoke-ArrApi -Kind Radarr -Method Put -Path "/api/v3/movie/editor" -Body @{ movieIds = $Ids; monitored = $false }
    }
    if ($r.Ok) { return $failed }
    Write-Log ("Arr audit: batched {0} unmonitor failed ({1}); retrying per item." -f $Kind, $r.Error) "WARN"
    foreach ($id in $Ids) {
        if ($Kind -eq "Sonarr") {
            $r = Invoke-ArrApi -Kind Sonarr -Method Put -Path "/api/v3/episode/monitor" -Body @{ episodeIds = @($id); monitored = $false }
        } else {
            $r = Invoke-ArrApi -Kind Radarr -Method Put -Path "/api/v3/movie/editor" -Body @{ movieIds = @($id); monitored = $false }
        }
        if (-not $r.Ok) { $failed += $id }
    }
    return $failed
}

function Get-ArrAuditItemLabel {
    param([Parameter(Mandatory = $true)]$Item)
    if ($Item.Kind -eq "Sonarr") {
        $label = ("{0} S{1:00}E{2:00}" -f $Item.SeriesTitle, [int]$Item.Season, [int]$Item.Episode)
        if (-not [string]::IsNullOrWhiteSpace([string]$Item.Title)) { $label += (" `"{0}`"" -f $Item.Title) }
        return $label
    }
    if ($null -ne $Item.Year) { return ("{0} ({1})" -f $Item.Title, $Item.Year) }
    return [string]$Item.Title
}

function Invoke-ArrAudit {
    # Runs the audit: fetch, classify, repair. Never throws -
    # any failure becomes a could-not-run result so the digest
    # still sends and says why. Read-only against state; the
    # repair unmonitor calls are the only writes anywhere.
    param([Parameter(Mandatory = $true)]$State)
    $result = @{
        Ran = $false; Skipped = $false; Error = ""
        ExpectedHolds = @(); Pending = @(); Repaired = @(); Unexplained = @(); Dormant = @()
    }
    try {
        $fetch = Get-ArrAuditItems
        if ($fetch.Skipped) {
            $result.Skipped = $true
            $result.Error = $fetch.Error
            Write-Log ("Arr audit skipped: {0}." -f $fetch.Error)
            return $result
        }
        if (-not $fetch.Ok) {
            $result.Error = $fetch.Error
            Write-Log ("Arr audit could not run: {0}" -f $fetch.Error) "WARN"
            return $result
        }
        $context = Get-ArrAuditContext -State $State
        $repairItems = @()
        $dormantRepairItems = @()
        foreach ($item in @($fetch.Items)) {
            $c = Classify-ArrAuditItem -Item $item -Context $context
            $item.Detail = $c.Detail
            if ($item.Kind -eq "Sonarr" -and $item.SeriesMonitored -eq $false) {
                # Dormant: same bucket logic, separate accounting.
                # Gate-passed dormant items are still cleaned
                # (unmonitored) below - harmless, and it empties
                # the board - but they never count as repaired
                # or unexplained and never force a send.
                $item.Cleaned = $false
                $result.Dormant += $item
                if ($c.Class -eq "RepairCandidate") { $dormantRepairItems += $item }
                continue
            }
            switch ($c.Class) {
                "ExpectedHold"    { $result.ExpectedHolds += $item }
                "Pending"         { $result.Pending += $item }
                "RepairCandidate" { $repairItems += $item }
                default           { $result.Unexplained += $item }
            }
        }
        if ($repairItems.Count -gt 0) {
            $failedSonarr = @()
            $failedRadarr = @()
            $sonarrIds = @($repairItems | Where-Object { $_.Kind -eq "Sonarr" } | ForEach-Object { [int]$_.EpisodeId })
            $radarrIds = @($repairItems | Where-Object { $_.Kind -eq "Radarr" } | ForEach-Object { [int]$_.MovieId })
            if ($sonarrIds.Count -gt 0) { $failedSonarr = @(Invoke-ArrAuditUnmonitor -Kind Sonarr -Ids $sonarrIds) }
            if ($radarrIds.Count -gt 0) { $failedRadarr = @(Invoke-ArrAuditUnmonitor -Kind Radarr -Ids $radarrIds) }
            foreach ($item in $repairItems) {
                $failed = ($item.Kind -eq "Sonarr" -and $failedSonarr -contains [int]$item.EpisodeId) -or
                          ($item.Kind -eq "Radarr" -and $failedRadarr -contains [int]$item.MovieId)
                if ($failed) {
                    $item.Detail = ("repair unmonitor failed ({0})" -f $item.Detail)
                    $result.Unexplained += $item
                    Write-Log ("Arr audit: repair unmonitor FAILED for {0}." -f (Get-ArrAuditItemLabel -Item $item)) "WARN"
                } else {
                    $result.Repaired += $item
                    Write-Log ("Arr audit: re-unmonitored {0} ({1})." -f (Get-ArrAuditItemLabel -Item $item), $item.Detail)
                }
            }
        }
        if ($dormantRepairItems.Count -gt 0) {
            $dormantIds = @($dormantRepairItems | ForEach-Object { [int]$_.EpisodeId })
            $failedDormant = @(Invoke-ArrAuditUnmonitor -Kind Sonarr -Ids $dormantIds)
            foreach ($item in $dormantRepairItems) {
                if ($failedDormant -contains [int]$item.EpisodeId) {
                    Write-Log ("Arr audit: dormant clean unmonitor FAILED for {0} (stays dormant; no re-download risk)." -f (Get-ArrAuditItemLabel -Item $item)) "WARN"
                } else {
                    $item.Cleaned = $true
                    Write-Log ("Arr audit: cleaned dormant {0} ({1})." -f (Get-ArrAuditItemLabel -Item $item), $item.Detail)
                }
            }
        }
        $result.Ran = $true
        $dormantCleaned = @($result.Dormant | Where-Object { $_.Cleaned -eq $true }).Count
        Write-Log ("Arr audit: {0} downloaded+monitored item(s) - {1} expected hold(s), {2} pending, {3} repaired, {4} unexplained, {5} dormant ({6} cleaned)." -f @($fetch.Items).Count, @($result.ExpectedHolds).Count, @($result.Pending).Count, @($result.Repaired).Count, @($result.Unexplained).Count, @($result.Dormant).Count, $dormantCleaned)
    } catch {
        $result.Error = ("audit failed: {0}" -f $_)
        Write-Log ("Arr audit could not run: {0}" -f $result.Error) "WARN"
    }
    return $result
}

function Format-ArrAuditGroupLines {
    # Episodes group by series (a 71-episode hold is one line,
    # not 71); a lone episode keeps its SxxEyy + title. Movies
    # list individually.
    param([Parameter(Mandatory = $true)]$Items)
    $lines = @()
    $seriesOrder = @()
    $bySeries = @{}
    foreach ($item in @($Items)) {
        if ($item.Kind -ne "Sonarr") { continue }
        $t = [string]$item.SeriesTitle
        if (-not $bySeries.ContainsKey($t)) { $bySeries[$t] = @(); $seriesOrder += $t }
        $bySeries[$t] += $item
    }
    foreach ($t in $seriesOrder) {
        $group = @($bySeries[$t])
        if ($group.Count -eq 1) {
            $lines += ("  - {0}" -f (Get-ArrAuditItemLabel -Item $group[0]))
        } else {
            $lines += ("  - {0} ({1} episodes)" -f $t, $group.Count)
        }
    }
    foreach ($item in @($Items)) {
        if ($item.Kind -ne "Radarr") { continue }
        $lines += ("  - {0}" -f (Get-ArrAuditItemLabel -Item $item))
    }
    return $lines
}

function Format-ArrAuditLines {
    param([Parameter(Mandatory = $true)]$Audit)
    $lines = @()
    $lines += ""
    $lines += "Arr Audit (Sonarr/Radarr):"
    if (-not $Audit.Ran) {
        $lines += ("Arr audit could not run: {0}" -f $Audit.Error)
        return $lines
    }
    $holds = @($Audit.ExpectedHolds).Count
    $pending = @($Audit.Pending).Count
    $repaired = @($Audit.Repaired).Count
    $unexplained = @($Audit.Unexplained).Count
    if ($repaired -eq 0 -and $unexplained -eq 0) {
        $lines += ("Arr audit clean: every downloaded movie/episode is unmonitored or accounted for ({0} expected holds, {1} pending)." -f $holds, $pending)
    }
    if ($repaired -gt 0) {
        $lines += ("Repaired - downloaded but still monitored; Convertarr re-unmonitored them ({0}):" -f $repaired)
        $lines += Format-ArrAuditGroupLines -Items $Audit.Repaired
    }
    if ($unexplained -gt 0) {
        $lines += ("Downloaded but still monitored - needs review ({0}):" -f $unexplained)
        $lines += Format-ArrAuditGroupLines -Items $Audit.Unexplained
        $lines += "Convertarr has no record accounting for these. Check them in Sonarr/Radarr: re-monitored by hand, added outside Convertarr's view, or a miss to explain."
    }
    if ($holds -gt 0) {
        $lines += ("Expected holds - below the quality gate, left monitored on purpose ({0}):" -f $holds)
        $lines += Format-ArrAuditGroupLines -Items $Audit.ExpectedHolds
    }
    $dormantItems = @($Audit.Dormant | Where-Object { $null -ne $_ })
    if ($dormantItems.Count -gt 0) {
        $seriesOrder = @()
        $bySeries = @{}
        foreach ($item in $dormantItems) {
            $t = [string]$item.SeriesTitle
            if (-not $bySeries.ContainsKey($t)) { $bySeries[$t] = 0; $seriesOrder += $t }
            $bySeries[$t] = [int]$bySeries[$t] + 1
        }
        $parts = @()
        foreach ($t in $seriesOrder) { $parts += ("{0} ({1})" -f $t, $bySeries[$t]) }
        $epWord = if ($dormantItems.Count -eq 1) { "episode" } else { "episodes" }
        $dormantLine = ("Dormant (series unmonitored, no re-download risk): {0} {1} across {2} series - {3}." -f $dormantItems.Count, $epWord, $seriesOrder.Count, ($parts -join ", "))
        $cleaned = @($dormantItems | Where-Object { $_.Cleaned -eq $true }).Count
        if ($cleaned -gt 0) { $dormantLine += (" {0} cleaned (episodes unmonitored)." -f $cleaned) }
        $lines += $dormantLine
    }
    if (($repaired -gt 0 -or $unexplained -gt 0) -and $pending -gt 0) {
        $lines += ("Plus {0} pending item(s) already listed in the sections above." -f $pending)
    }
    return $lines
}

# ONE daily Needs Attention digest listing everything that would
# appear in v10's Needs Attention panel - language decisions
# pending, below-gate placements, flagged files, unresolved errors
# - one row per file, grouped by show/season. Returns $true when a
# digest was sent; when nothing needs attention it sends nothing
# (no news = no email). The below-gate section keeps the wording:
# "Selected Quality Not Met, Original Files were not deleted".
function Send-NeedsAttentionDigest {
    param(
        [Parameter(Mandatory = $true)]$State,
        [datetime]$Now = (Get-Date)
    )
    # Section 1: language decisions pending (files awaiting Y/Q/N).
    $languageRows = @()
    $liveKeys = Get-PendingReTagKeys
    foreach ($e in @(Get-PendingReTagEntries)) {
        if ($null -eq $e -or $null -eq $e.PSObject.Properties['Key']) { continue }
        if (-not $liveKeys.ContainsKey([string]$e.Key)) { continue }
        $languageRows += [pscustomobject]@{ Path = [string]$e.Path; Detail = "audio has no language tag - awaiting your Y/A/N/Q in the prompt window" }
    }
    # Section 2: below-gate placements whose original still exists
    # (an original already gone was handled by hand - the user's accept
    # call - and drops off the digest on its own), plus Place-mode
    # manual-cleanup placements awaiting the user's per-file call.
    $belowGateRows = @()
    foreach ($p in @($State.Placements)) {
        if ($null -eq $p -or $null -eq $p.PSObject.Properties['UnmonitorStatus']) { continue }
        if ($p.UnmonitorStatus -notin @('BelowGate', 'ManualCleanup')) { continue }
        if (-not (Test-Path -LiteralPath ([string]$p.OriginalPath))) { continue }
        # Superseded (10.3.0 both-files re-grab): the original
        # was replaced by a newer download and re-conversion is
        # queued - pipeline work, not a hold. (RequeuedAt below
        # covers the same record; this guards the digest even
        # if a future path stamps one without the other.)
        if (([string](Get-PlacementField -Placement $p -Name 'ReplaceStatus' -Default '')) -eq 'Superseded') { continue }
        # Output missing (10.2.0): re-conversion is queued, so
        # this is pipeline work, not a hold awaiting the user's call.
        if (-not [string]::IsNullOrWhiteSpace([string](Get-PlacementField -Placement $p -Name 'RequeuedAt' -Default ''))) { continue }
        if (Test-PlacementOutputMissing -Placement $p) { continue }
        $detail = if ($p.UnmonitorStatus -eq 'ManualCleanup') { "placed next to the original (Place mode) - cleanup is manual" } else { ("source quality: {0}" -f $p.SourceQualityName) }
        $belowGateRows += [pscustomobject]@{ Path = [string]$p.OriginalPath; Detail = $detail }
    }
    # Section 3: flagged files.
    $flaggedRows = @()
    foreach ($f in @($State.Flagged)) {
        if ($null -eq $f -or $null -eq $f.PSObject.Properties['Path']) { continue }
        $when = ""
        try { $when = ([datetime]$f.FlaggedAt).ToString("yyyy-MM-dd") } catch { }
        $flaggedRows += [pscustomobject]@{ Path = [string]$f.Path; Detail = ("{0} (flagged {1})" -f $f.Reason, $when) }
    }
    # Section 4: unresolved errors - failed unmonitors and failed/
    # missing/blocked/flagged replaces, one row per file with every
    # reason. A flagged replace (gave up after its 3-hour window)
    # lists only while its original still exists - an original the user
    # deleted by hand means they resolved it, and the row drops off
    # (the same hand-handled rule as below-gate above).
    $errorByPath = @{}
    $errorOrder = @()
    foreach ($p in @($State.Placements)) {
        if ($null -eq $p -or $null -eq $p.PSObject.Properties['UnmonitorStatus']) { continue }
        $reasons = @()
        if ($p.UnmonitorStatus -eq 'Failed') { $reasons += ("unmonitor failing: {0}" -f $p.LastError) }
        $rs = [string](Get-PlacementField -Placement $p -Name 'ReplaceStatus' -Default 'Pending')
        if ($rs -in @('Failed', 'Missing', 'Blocked')) {
            $reasons += ("replace {0}: {1}" -f $rs.ToLowerInvariant(), (Get-PlacementField -Placement $p -Name 'ReplaceError' -Default ''))
        }
        if ($rs -eq 'Flagged' -and (Test-Path -LiteralPath ([string]$p.OriginalPath))) {
            $reasons += ("replace flagged: {0}" -f (Get-PlacementField -Placement $p -Name 'ReplaceError' -Default ''))
        }
        if ($reasons.Count -eq 0) { continue }
        $path = [string]$p.OriginalPath
        if (-not $errorByPath.ContainsKey($path)) { $errorByPath[$path] = @(); $errorOrder += $path }
        $errorByPath[$path] += $reasons
    }
    $errorRows = @()
    foreach ($path in $errorOrder) {
        $errorRows += [pscustomobject]@{ Path = $path; Detail = ($errorByPath[$path] -join "; ") }
    }
    # Section 5: arr audit - Sonarr/Radarr downloaded-but-still-
    # monitored items, accounted for against state. Findings
    # (unexplained, repaired, or an audit that could not run) count
    # as digest content; a clean audit alone never forces a send
    # (the empty-digest rule stands).
    $audit = $null
    $auditContent = 0
    if ($ArrAuditInDigest) {
        $audit = Invoke-ArrAudit -State $State
        if ($null -ne $audit -and -not $audit.Skipped) {
            if (-not $audit.Ran) { $auditContent = 1 }
            else { $auditContent = @($audit.Unexplained).Count + @($audit.Repaired).Count }
        }
    }
    $total = $languageRows.Count + $belowGateRows.Count + $flaggedRows.Count + $errorRows.Count + $auditContent
    if ($total -eq 0) { return $false }
    $lines = @()
    $lines += ("Needs Attention - {0:yyyy-MM-dd}: {1} item(s) need a decision or a look. Error emails still arrive as failures happen; this is the daily window." -f $Now, $total)
    $sections = @(
        @{ Title = "Language decisions pending - audio with no language tag"; Rows = $languageRows; Note = "Answer Y (re-tag as English and convert), A (yes to all in the batch), N (ignore - redownload needed), or Q (skip for now) in the prompt window." },
        @{ Title = "Selected Quality Not Met, Original Files were not deleted"; Rows = $belowGateRows; Note = "Source quality is below the profile cutoff, so both files stay and the episodes stay monitored. Your call per show: accept best-available (delete the originals and unmonitor in Sonarr/Radarr) or leave the pairs waiting for an upgrade." },
        @{ Title = "Flagged files"; Rows = $flaggedRows; Note = "Flagged files are skipped until their flags are cleared; the originals were left untouched. Re-search bad sources in Sonarr/Radarr, or add a file to ignore-list.json with Mode convert to convert it anyway." },
        @{ Title = "Unresolved errors"; Rows = $errorRows; Note = "No original was deleted for any of these. Failures and blocked replaces keep retrying on later scans; a replace flagged after its 3-hour retry window has given up and needs manual handling - delete the original by hand once the file is free, or re-arm it in state.json (encoder stopped: ReplaceStatus Blocked, ReplaceFirstBlockedAt blank)." }
    )
    foreach ($section in $sections) {
        $rows = @($section.Rows)
        if ($rows.Count -eq 0) { continue }
        $lines += ""
        $lines += ("{0} ({1}):" -f $section.Title, $rows.Count)
        $lines += $section.Note
        $groups = @{}
        $order = @()
        foreach ($r in $rows) {
            $label = Get-ShowSeasonLabel -Path $r.Path
            if (-not $groups.ContainsKey($label)) { $groups[$label] = @(); $order += $label }
            $groups[$label] += $r
        }
        foreach ($label in $order) {
            $lines += ("  {0}:" -f $label)
            foreach ($r in @($groups[$label])) {
                $slash = $r.Path.LastIndexOf("\")
                $name = if ($slash -ge 0) { $r.Path.Substring($slash + 1) } else { $r.Path }
                $lines += ("  - {0}" -f $name)
                $lines += ("    {0}" -f $r.Detail)
            }
        }
    }
    if ($null -ne $audit -and -not $audit.Skipped) {
        $lines += Format-ArrAuditLines -Audit $audit
    }
    $subject = ("Encode automation: Needs Attention - {0} item(s)" -f $total)
    Send-NotificationEmail -Subject $subject -Body ($lines -join "`n")
    return $true
}

# Records one blocked replace attempt (file in use, a lock that
# raced the checks, or the file surviving a delete). Starts the
# three-hour clock on the first block. While the window is open the
# placement stays Blocked and retries on the 10-minute cadence.
# When the window has expired, the give-up rule applies: flag the
# placement for manual handling, keep the original, send the expiry
# error email, and never re-enter the retry window on later scans.
# A flagged placement rides the daily Needs Attention digest until
# the user resolves it by hand. Returns 'Flagged' when it gave up,
# 'Blocked' while the window is open.
function Set-ReplaceBlockedState {
    param(
        [Parameter(Mandatory = $true)]$Placement,
        [Parameter(Mandatory = $true)][string]$Reason,
        [Parameter(Mandatory = $true)][datetime]$Now
    )
    $first = ConvertTo-DateOrNull ([string](Get-PlacementField -Placement $Placement -Name 'ReplaceFirstBlockedAt' -Default ''))
    if ($null -eq $first) {
        $first = $Now
        Set-PlacementField -Placement $Placement -Name 'ReplaceFirstBlockedAt' -Value $Now.ToString("o")
    }
    if (($Now - $first).TotalHours -ge $DeleteRetryWindowHours) {
        Set-PlacementField -Placement $Placement -Name 'ReplaceStatus' -Value 'Flagged'
        Set-PlacementField -Placement $Placement -Name 'ReplaceError' -Value ("still blocked after {0} hours ({1}) - gave up and flagged for manual handling; original kept, no further automatic retries" -f $DeleteRetryWindowHours, $Reason)
        Write-Log ("REPLACE GIVEN UP after {0} hours: {1} - {2}. Flagged for manual handling; original kept, no further automatic retries." -f $DeleteRetryWindowHours, $Placement.OriginalPath, $Reason) "ERROR"
        # Force: the expiry email goes out even if another replace
        # email for this placement went out inside the 24h gate -
        # giving up is the one replace event the user must not miss.
        $script:ReplaceEmailEvents += @{ Placement = $Placement; Force = $true; Reason = ("still blocked after {0} hours ({1}) - original NOT deleted; Convertarr gave up and flagged it for manual handling" -f $DeleteRetryWindowHours, $Reason) }
        return 'Flagged'
    }
    Set-PlacementField -Placement $Placement -Name 'ReplaceStatus' -Value 'Blocked'
    Set-PlacementField -Placement $Placement -Name 'ReplaceError' -Value $Reason
    return 'Blocked'
}

# One replace attempt for a placement. Updates its v9 fields in
# place and appends email-worthy events to $script:ReplaceEmailEvents
# (the caller sends one summary, 24h-gated per placement). Returns
# $true when the placement changed (caller saves state). -Now is
# injectable so the retry-window logic is testable without waiting.
function Invoke-ReplaceDelete {
    param(
        [Parameter(Mandatory = $true)]$Placement,
        [datetime]$Now = (Get-Date),
        # State for the decision-aware identity check.
        $State = $null
    )
    # Re-queued (10.2.0): the converted output vanished and the
    # original is converting again - this record is superseded by
    # the re-placement and must never delete anything.
    if (-not [string]::IsNullOrWhiteSpace([string](Get-PlacementField -Placement $Placement -Name 'RequeuedAt' -Default ''))) { return $false }
    $rs = [string](Get-PlacementField -Placement $Placement -Name 'ReplaceStatus' -Default 'Pending')
    # Flagged = gave up after the 3-hour window: the replace pass
    # never touches it again. Manual handling only - the user deletes the
    # original by hand, or re-arms the placement in state.json with
    # the encoder stopped.
    if ($rs -in @('Done', 'AlreadyGone', 'Superseded', 'Missing', 'NotApplicable', 'ReplacedInPlace', 'Flagged')) { return $false }
    $us = [string]$Placement.UnmonitorStatus
    if ($Placement.IgnoreConvert -or $us -eq 'SkippedIgnoreConvert') {
        # Convert Anyway placements are never deleted: the episode
        # stays monitored so a later better release (an English dub)
        # can still arrive, and deleting the original under a
        # monitored below-cutoff .mp4 would start a re-grab loop. The
        # pair stays; v10's per-file decision owns it.
        Set-PlacementField -Placement $Placement -Name 'ReplaceStatus' -Value 'NotApplicable'
        Set-PlacementField -Placement $Placement -Name 'ReplaceError' -Value 'ignore-convert placement - original kept so a later release can still arrive'
        Write-Log ("REPLACE SKIPPED (ignore-convert): {0} - original kept, episode stays monitored." -f $Placement.OriginalPath)
        return $true
    }
    if ($us -eq 'NotFound') {
        Set-PlacementField -Placement $Placement -Name 'ReplaceStatus' -Value 'NotApplicable'
        Set-PlacementField -Placement $Placement -Name 'ReplaceError' -Value 'no Sonarr/Radarr record - no gate was decided, original kept'
        Write-Log ("REPLACE SKIPPED (no *arr record): {0} - original kept." -f $Placement.OriginalPath)
        return $true
    }
    if ($us -eq 'BelowGate') {
        Set-PlacementField -Placement $Placement -Name 'ReplaceStatus' -Value 'NotApplicable'
        Set-PlacementField -Placement $Placement -Name 'ReplaceError' -Value 'below quality gate - original kept, upgrade path stays open'
        return $true
    }
    if ($us -ne 'Done') { return $false }   # unmonitor pass owns it still
    if ($Placement.GatePassed -ne $true) {
        Set-PlacementField -Placement $Placement -Name 'ReplaceStatus' -Value 'Failed'
        Set-PlacementField -Placement $Placement -Name 'ReplaceError' -Value 'unmonitor is Done but the gate flag is not set - refusing to delete'
        Write-Log ("REPLACE FAILED (gate state): {0}" -f $Placement.OriginalPath) "ERROR"
        $script:ReplaceEmailEvents += @{ Placement = $Placement; Reason = 'unmonitor is Done but the gate flag is not set - original NOT deleted' }
        return $true
    }
    if (Test-SameMediaPath -A ([string]$Placement.OutputPath) -B ([string]$Placement.OriginalPath)) {
        Set-PlacementField -Placement $Placement -Name 'ReplaceStatus' -Value 'ReplacedInPlace'
        Set-PlacementField -Placement $Placement -Name 'ReplaceError' -Value 'original was an .mp4 replaced in place at placement - nothing to delete'
        Write-Log ("REPLACE: {0} was replaced in place at placement - nothing to delete." -f $Placement.OriginalPath)
        return $true
    }
    if ($rs -eq 'Deleted') {
        # Confirm the *arr adopted the .mp4 after the rescan. The
        # episode/movie is unmonitored, so even a slow adoption
        # cannot re-grab; this is confirmation, not a safety gate.
        $res = Resolve-CurrentOriginalPath -Placement $Placement
        if ($res.Outcome -eq 'AlreadyAdopted') {
            if (-not [string]::IsNullOrWhiteSpace([string]$res.Path) -and
                -not (Test-SameMediaPath -A ([string]$res.Path) -B ([string]$Placement.OutputPath))) {
                $Placement.OutputPath = [string]$res.Path
            }
            Set-PlacementField -Placement $Placement -Name 'ReplaceStatus' -Value 'Done'
            Write-Log ("REPLACED (adoption confirmed): {0} - {1} now tracks the converted file." -f $Placement.OriginalPath, $Placement.ArrKind)
            return $true
        }
        $checks = [int](Get-PlacementField -Placement $Placement -Name 'ReplaceAttempts' -Default 0) + 1
        Set-PlacementField -Placement $Placement -Name 'ReplaceAttempts' -Value $checks
        if ($checks -ge 6) {
            Set-PlacementField -Placement $Placement -Name 'ReplaceStatus' -Value 'Done'
            Write-Log ("REPLACED (adoption unconfirmed after {0} checks): {1} - the file is unmonitored, so no re-grab can follow; check {2} if the episode looks fileless." -f $checks, $Placement.OriginalPath, $Placement.ArrKind) "WARN"
            return $true
        }
        Invoke-ArrRescan -Placement $Placement
        return $true
    }
    # Retry cadence: a Blocked or Failed placement is re-attempted
    # at most every $DeleteRetryIntervalMinutes.
    if ($rs -in @('Blocked', 'Failed')) {
        $last = ConvertTo-DateOrNull ([string](Get-PlacementField -Placement $Placement -Name 'ReplaceLastAttemptAt' -Default ''))
        if ($null -ne $last -and ($Now - $last).TotalMinutes -lt $DeleteRetryIntervalMinutes) { return $false }
    }
    Set-PlacementField -Placement $Placement -Name 'ReplaceLastAttemptAt' -Value $Now.ToString("o")
    Set-PlacementField -Placement $Placement -Name 'ReplaceAttempts' -Value ([int](Get-PlacementField -Placement $Placement -Name 'ReplaceAttempts' -Default 0) + 1)

    $res = Resolve-CurrentOriginalPath -Placement $Placement
    if ($res.Outcome -eq 'Error') {
        Set-PlacementField -Placement $Placement -Name 'ReplaceStatus' -Value 'Failed'
        Set-PlacementField -Placement $Placement -Name 'ReplaceError' -Value $res.Error
        Write-Log ("REPLACE FAILED (path resolve): {0} - {1}" -f $Placement.OriginalPath, $res.Error) "ERROR"
        $script:ReplaceEmailEvents += @{ Placement = $Placement; Reason = ("could not resolve the original's current path: {0}" -f $res.Error) }
        return $true
    }
    if ($res.Outcome -in @('AlreadyAdopted', 'NoFile') -or -not (Test-Path -LiteralPath $res.Path)) {
        # The original is already gone (deleted by hand, or the
        # *arr already adopted the .mp4). Verify the converted file
        # and close without error; a missing/insane converted file
        # is the one real problem here. An adopted .mp4 may sit at
        # a renamed path - verify that path and record the rename.
        $verifyPath = ""
        if ($res.Outcome -eq 'AlreadyAdopted' -and -not [string]::IsNullOrWhiteSpace([string]$res.Path) -and
            -not (Test-SameMediaPath -A ([string]$res.Path) -B ([string]$Placement.OutputPath))) {
            $verifyPath = [string]$res.Path
        }
        $check = Test-ConvertedFileSane -Placement $Placement -PathOverride $verifyPath
        if ($check.Sane) {
            if ($verifyPath.Length -gt 0) {
                Write-Log ("REPLACE: converted file was renamed by {0} ({1} -> {2}) - recording the new path." -f $Placement.ArrKind, $Placement.OutputPath, $verifyPath)
                $Placement.OutputPath = $verifyPath
            }
            Set-PlacementField -Placement $Placement -Name 'ReplaceStatus' -Value 'AlreadyGone'
            Set-PlacementField -Placement $Placement -Name 'ReplaceError' -Value ''
            Write-Log ("REPLACE: original already gone, converted file verified - placement complete: {0}" -f $Placement.OriginalPath)
        } else {
            Set-PlacementField -Placement $Placement -Name 'ReplaceStatus' -Value 'Missing'
            Set-PlacementField -Placement $Placement -Name 'ReplaceError' -Value ("original is gone and the converted file failed verification: {0}" -f $check.Reason)
            Write-Log ("REPLACE MISSING: {0} - original gone, converted file failed verification ({1})." -f $Placement.OriginalPath, $check.Reason) "ERROR"
            $script:ReplaceEmailEvents += @{ Placement = $Placement; Reason = ("the original is gone and the converted file failed verification ({0}) - check the library copy" -f $check.Reason) }
        }
        return $true
    }
    $targetPath = [string]$res.Path
    # Identity first (size), then the converted file's independent
    # verification against the original's probe.
    $parts = Get-OriginalKeyParts -Key ([string]$Placement.OriginalKey)
    if ($null -eq $parts) {
        Set-PlacementField -Placement $Placement -Name 'ReplaceStatus' -Value 'Failed'
        Set-PlacementField -Placement $Placement -Name 'ReplaceError' -Value 'placement original key does not parse - refusing to delete'
        Write-Log ("REPLACE FAILED (key): {0} - original key does not parse. Original kept." -f $Placement.OriginalPath) "ERROR"
        $script:ReplaceEmailEvents += @{ Placement = $Placement; Reason = 'the placement record is damaged (original key does not parse) - original NOT deleted' }
        return $true
    }
    $sizeOk = $false
    try { $sizeOk = ((Get-Item -LiteralPath $targetPath -ErrorAction Stop).Length -eq $parts.Size) } catch { $sizeOk = $false }
    if (-not $sizeOk) {
        Set-PlacementField -Placement $Placement -Name 'ReplaceStatus' -Value 'Superseded'
        Set-PlacementField -Placement $Placement -Name 'ReplaceError' -Value 'a different release sits at the resolved path - it converts on its own'
        Write-Log ("REPLACE SUPERSEDED: {0} - the file at the resolved path is a different release; it will convert on its own. Nothing deleted." -f $Placement.OriginalPath) "WARN"
        return $true
    }
    $origInfo = Get-MediaInfo -Path $targetPath
    $check = Test-ConvertedFileSane -Placement $Placement -OriginalInfo $origInfo
    if (-not $check.Sane) {
        Set-PlacementField -Placement $Placement -Name 'ReplaceStatus' -Value 'Failed'
        Set-PlacementField -Placement $Placement -Name 'ReplaceError' -Value ("converted file failed verification: {0}" -f $check.Reason)
        Write-Log ("REPLACE FAILED (verification): {0} - {1}. Original kept." -f $Placement.OriginalPath, $check.Reason) "ERROR"
        $script:ReplaceEmailEvents += @{ Placement = $Placement; Reason = ("the converted file failed verification ({0}) - original NOT deleted" -f $check.Reason) }
        return $true
    }
    $identity = Test-OriginalMatchesPlacement -Placement $Placement -ResolvedPath $targetPath -ConvertedInfo $check.Info -State $State
    if (-not $identity.Match) {
        if ($identity.Superseded) {
            Set-PlacementField -Placement $Placement -Name 'ReplaceStatus' -Value 'Superseded'
            Set-PlacementField -Placement $Placement -Name 'ReplaceError' -Value $identity.Reason
            Write-Log ("REPLACE SUPERSEDED: {0} - {1}. Nothing deleted." -f $Placement.OriginalPath, $identity.Reason) "WARN"
        } else {
            Set-PlacementField -Placement $Placement -Name 'ReplaceStatus' -Value 'Failed'
            Set-PlacementField -Placement $Placement -Name 'ReplaceError' -Value ("original identity check failed: {0}" -f $identity.Reason)
            Write-Log ("REPLACE FAILED (identity): {0} - {1}. Original kept." -f $Placement.OriginalPath, $identity.Reason) "ERROR"
            $script:ReplaceEmailEvents += @{ Placement = $Placement; Reason = ("the original failed its identity check ({0}) - NOT deleted" -f $identity.Reason) }
        }
        return $true
    }
    $blocked = Test-ReplaceBlocked -Placement $Placement -Path $targetPath
    if ($blocked.Blocked) {
        $outcome = Set-ReplaceBlockedState -Placement $Placement -Reason $blocked.Reason -Now $Now
        if ($outcome -eq 'Blocked') {
            Write-Log ("REPLACE BLOCKED: {0} - {1}. Retrying every {2} minutes for up to {3} hours." -f $Placement.OriginalPath, $blocked.Reason, $DeleteRetryIntervalMinutes, $DeleteRetryWindowHours) "WARN"
        }
        return $true
    }
    # Delete exactly the resolved original file. Sidecars (artwork,
    # subtitles, .nfo - same base name, other extensions) are never
    # touched. A delete that throws (a lock raced the checks) is a
    # blocked delete, not a failure.
    $size = 0L
    try { $size = (Get-Item -LiteralPath $targetPath -ErrorAction Stop).Length } catch { }
    $links = Get-HardlinkCount -Path $targetPath
    try {
        Remove-Item -LiteralPath $targetPath -Force -ErrorAction Stop
    } catch {
        # A delete that throws is a blocked delete on the same
        # three-hour budget - the helper starts the clock if needed
        # and gives up + flags on expiry.
        $outcome = Set-ReplaceBlockedState -Placement $Placement -Reason ("delete failed: $_") -Now $Now
        if ($outcome -eq 'Blocked') {
            Write-Log ("REPLACE BLOCKED (delete failed): {0} - $_" -f $targetPath) "WARN"
        }
        return $true
    }
    if (Test-Path -LiteralPath $targetPath) {
        $outcome = Set-ReplaceBlockedState -Placement $Placement -Reason 'delete reported success but the file is still there' -Now $Now
        if ($outcome -eq 'Blocked') {
            Write-Log ("REPLACE BLOCKED: {0} still exists after delete." -f $targetPath) "WARN"
        }
        return $true
    }
    $reclaimed = $size
    $linkNote = ""
    if ($null -ne $links -and $links -gt 1) {
        $reclaimed = 0L
        $linkNote = (" (hardlinked x{0} - space frees when the last link goes)" -f $links)
    } elseif ($null -eq $links) {
        $linkNote = " (hardlink count unknown)"
    }
    # 10.5.0: a beside-placed .convertarr.mp4 output (below-
    # gate .mp4 original whose gate later passed) takes the
    # original's name now that the original is deleted, so
    # the *arr adopts it at the tracked path.
    $outPathNow = [string](Get-PlacementField -Placement $Placement -Name 'OutputPath' -Default '')
    if ($outPathNow -match '\.convertarr\.mp4$' -and (Test-Path -LiteralPath $outPathNow)) {
        try {
            Move-Item -LiteralPath $outPathNow -Destination $targetPath -Force -ErrorAction Stop
            $renamed = Get-Item -LiteralPath $targetPath
            Set-PlacementField -Placement $Placement -Name 'OutputPath' -Value $targetPath
            Set-PlacementField -Placement $Placement -Name 'OutputKey' -Value (Get-FileKey -File $renamed)
            Write-Log ("REPLACE: converted file renamed into place: {0}" -f $targetPath)
        } catch {
            Write-Log ("REPLACE: original deleted but renaming {0} into place failed: $_ - rename it by hand." -f $outPathNow) "ERROR"
        }
    }
    Set-PlacementField -Placement $Placement -Name 'ReplaceStatus' -Value 'Deleted'
    Set-PlacementField -Placement $Placement -Name 'ReplaceError' -Value ''
    Set-PlacementField -Placement $Placement -Name 'ReplaceFirstBlockedAt' -Value ''
    Set-PlacementField -Placement $Placement -Name 'DeletedAt' -Value $Now.ToString("o")
    Set-PlacementField -Placement $Placement -Name 'ReclaimedBytes' -Value $reclaimed
    Set-PlacementField -Placement $Placement -Name 'HardlinkCount' -Value $links
    Set-PlacementField -Placement $Placement -Name 'ReplaceAttempts' -Value 0
    Write-Log ("REPLACED: {0} - original deleted ({1:N1} MB reclaimed{2}). Converted file verified; {3} rescan triggered." -f $Placement.OriginalPath, ($reclaimed / 1MB), $linkNote, $Placement.ArrKind)
    Invoke-ArrRescan -Placement $Placement
    return $true
}

# The replace pass. Runs every loop after the unmonitor pass. Sends
# one replace-attention summary for new failures (24h-gated per
# placement - the error-email design). Below-gate placements are
# NOT emailed here; they ride the daily Needs Attention digest.
# Returns $true when state changed. -Now is injectable for tests.
function Process-PendingReplaces {
    param(
        [Parameter(Mandatory = $true)]$State,
        [datetime]$Now = (Get-Date)
    )
    # v9.0.13: only Replace (full automation) deletes originals.
    # Place mode never deletes - cleanup is the user's per-file call
    # in the GUI. Converted never places, so it has no replaces.
    if ($Mode -ne "Replace") { return $false }
    if (-not $EnableReplaceDeletes) { return $false }
    if (-not (Test-ArrConfigured -Kind Sonarr) -and -not (Test-ArrConfigured -Kind Radarr)) { return $false }
    $script:ReplaceEmailEvents = @()
    $changed = $false
    foreach ($p in @($State.Placements)) {
        if ($null -eq $p -or $null -eq $p.PSObject.Properties['UnmonitorStatus']) { continue }
        try {
            if (Invoke-ReplaceDelete -Placement $p -Now $Now -State $State) { $changed = $true }
        } catch {
            Write-Log ("Replace attempt threw for {0}: $_" -f $p.OriginalPath) "ERROR"
            $script:ReplaceEmailEvents += @{ Placement = $p; Reason = ("replace attempt threw an error: $_") }
        }
    }
    # One attention summary for new replace events (first failure,
    # then daily while they persist - the unmonitor pattern).
    $due = @()
    foreach ($e in @($script:ReplaceEmailEvents)) {
        $last = ConvertTo-DateOrNull ([string](Get-PlacementField -Placement $e.Placement -Name 'ReplaceLastEmailAt' -Default ''))
        # Force events (the 3-hour give-up) bypass the 24h gate: the
        # expiry email must go out even if a failure email for the
        # same placement went out hours earlier.
        if (($e.ContainsKey('Force') -and $e.Force) -or $null -eq $last -or ($Now - $last).TotalHours -ge 24) {
            $due += $e
            Set-PlacementField -Placement $e.Placement -Name 'ReplaceLastEmailAt' -Value $Now.ToString("o")
            $changed = $true
        }
    }
    if ($due.Count -gt 0) {
        $lines = @()
        $lines += ("The encode automation could not finish the replace for {0} file(s). No original was deleted for these - the converted files are placed and safe. Failures keep retrying on later scans; a file flagged after its 3-hour retry window has given up and needs manual handling (see its reason below)." -f $due.Count)
        $lines += ""
        foreach ($e in $due) {
            $lines += ("- {0}" -f $e.Placement.OriginalPath)
            $lines += ("  {0}" -f $e.Reason)
        }
        Send-NotificationEmail -Subject ("Encode automation: replace needs attention for {0} file(s)" -f $due.Count) -Body ($lines -join "`n")
    }
    return $changed
}

# ---------------------------------------------------------------------
# The per-file pipeline: probe -> encode -> verify -> place output
# ---------------------------------------------------------------------
function Process-File {
    param(
        [Parameter(Mandatory = $true)]$State,
        [Parameter(Mandatory = $true)]$Candidate
    )
    $file = $Candidate.File
    $tempPath = $null
    $qualityLabel = ""   # probed video quality (10.12.0); set after the probe, "" until then

    # Staleness guard: a batch can run for hours (a long encode), so
    # a file found at scan time may have changed by the time we reach
    # it (Sonarr re-download, delete, replace). Re-stat it now; if it
    # is gone, changed, or locked, leave it alone - the next scan
    # picks up the new version. Never mark a stale key as processed.
    try {
        $freshFile = Get-Item -LiteralPath $file.FullName -ErrorAction Stop
        if ((Get-FileKey -File $freshFile) -ne $Candidate.Key) {
            Write-Log ("Skipping (changed since scan): {0}" -f $file.FullName)
            return "Stale"
        }
        if (Test-FileLocked -Path $file.FullName) {
            Write-Log ("Skipping (locked since scan): {0}" -f $file.FullName)
            return "Stale"
        }
    } catch {
        Write-Log ("Skipping (gone since scan): {0}" -f $file.FullName)
        return "Stale"
    }

    try {
        # Never process re-tag/encode temp artifacts (X.mkv.tmp.mkv
        # from the re-tag helper, *.encoding.tmp). A scan can catch
        # one mid-flight; the staleness guard above usually skips it,
        # but a crashed helper could leave one behind. Recorded
        # processed under the temp name only - if the helper later
        # moves it into place, the real name has a different key and
        # processes normally.
        if (($file.Name -match '\.tmp\.(mkv|mp4)$') -or ($file.Name -match '\.encoding\.tmp$')) {
            Write-Log ("SKIPPED (temp artifact, not a library file): {0}" -f $file.Name)
            Add-Processed -State $State -Key $Candidate.Key -Path $file.FullName -OutputPath $file.FullName
            return "Skipped"
        }

        if ($Candidate -is [System.Collections.IDictionary] -and $Candidate.ContainsKey('QueuePriority') -and $Candidate['QueuePriority']) {
            Write-Log ("Queue priority: recently aired episode (aired {0}) - encoding ahead of the standard queue." -f $Candidate['AirDateText'])
        }
        Write-Log ("Processing: {0} ({1:N1} MB)" -f $file.FullName, ($file.Length / 1MB))

        # 1. Probe the source.
        $sourceInfo = Get-MediaInfo -Path $file.FullName
        if ($null -eq $sourceInfo) {
            Record-Failure -State $State -Candidate $Candidate -Reason "ffprobe could not read the source file" -TempPath $null
            return "Failed"
        }
        if (-not $sourceInfo.HasVideo) {
            Flag-File -State $State -Candidate $Candidate -Reason "No video stream in the source file."
            return "Flagged"
        }
        $qualityLabel = Get-VideoQualityLabel -MediaInfo $sourceInfo

        # Ignore list. "leave" = never touch this file (recorded
        # processed so it is not re-probed every scan; a changed file
        # gets a new key and is re-evaluated against the list).
        # "convert" = Convert Anyway & Ignore on Future Scans: the
        # no-English / untagged branches below convert with ALL audio
        # kept instead of flagging or prompting.
        $ignoreMode = Get-IgnoreMode -Path $file.FullName
        if ($ignoreMode -eq "leave") {
            Write-Log ("SKIPPED (ignore list - leave alone): {0}" -f $file.Name)
            Add-Processed -State $State -Key $Candidate.Key -Path $file.FullName -OutputPath $file.FullName
            Remove-Retry -State $State -Key $Candidate.Key
            return "Skipped"
        }
        $convertAnyway = ($ignoreMode -eq "convert")
        $decisionEnglish = $false   # set when a re-tag decision settles this file's untagged audio as English

        if (-not $sourceInfo.HasEnglishAudio) {
            # Distinguish untagged audio (might be English) from
            # genuinely foreign audio (a language tag that is not
            # English). Untagged = at least one audio track with no
            # language tag; "und" counts as untagged (Get-MediaInfo
            # normalizes it - MP4 files default to und when no
            # language is set, so stripping the tag with ffmpeg still
            # leaves TAG:language=und). Untagged is NOT assumed
            # English: an untagged file can be foreign-only with no
            # English track, and assuming English would mislabel it.
            # The file goes on the pending list; a second window
            # (Confirm-ReTag.ps1) asks the user Y/A/N/Q and does the
            # re-tag. The encoder never waits.
            $hasUntaggedAudio = @($sourceInfo.AudioTracks | Where-Object { [string]::IsNullOrEmpty($_.Language) }).Count -gt 0
            if ($convertAnyway) {
                # Convert Anyway: the user put this file/folder on the
                # ignore list with Mode convert - convert it keeping
                # ALL audio, no prompt, no flag. Falls through to the
                # encode below.
                Write-Log ("Convert Anyway (ignore list): {0} - converting with all audio kept." -f $file.Name)
            } elseif ($hasUntaggedAudio) {
                # A recorded re-tag decision (the user's Y/A in the
                # prompt, or seeded from his earlier Y answers)
                # settles the untagged tracks as English. AVI cannot
                # carry the tag ffmpeg writes, so a re-tagged .avi
                # probes untagged forever and loops back to the
                # prompt. the user's confirmation is the authority; the
                # tag write is best-effort. Tagged-foreign audio never
                # reaches this branch (no untagged track) and still
                # flags.
                $decision = Resolve-RetagDecisionForFile -State $State -Path $file.FullName -SizeBytes $file.Length
                if ($null -ne $decision) {
                    if ($decision.Source -eq "History") {
                        # Re-grab of the release the user already judged:
                        # the live decision was pruned at placement,
                        # but the durable history + matching byte
                        # size carry his call forward.
                        Write-Log ("Untagged audio treated as English per your prior re-tag decision (Via {0}, {1}) - prior decision honored (same size): {2}" -f $decision.Via, $decision.DecidedAt, $file.Name)
                    } else {
                        Write-Log ("Untagged audio treated as English per your re-tag decision (Via {0}, {1}): {2}" -f $decision.Via, $decision.DecidedAt, $file.Name)
                        # Backfill durable history with the size
                        # the user judged, so a same-size re-grab
                        # honors this call after pruning.
                        Add-RetagDecisionHistory -State $State -Path $file.FullName -SizeBytes $file.Length -Via $decision.Via -DecidedAt $decision.DecidedAt
                    }
                    Apply-RetagDecisionToInfo -MediaInfo $sourceInfo
                    $decisionEnglish = $true
                } else {
                    Write-Log ("Untagged audio - needs your decision: {0}" -f $file.Name)
                    Add-PendingReTag -Path $file.FullName -Key $Candidate.Key -Quality $qualityLabel
                    return "Pending"
                }
            } else {
                # The reason carries subtitle status - subbed
                # foreign audio is a keep, unsubbed is a re-grab.
                Flag-File -State $State -Candidate $Candidate -Reason (Get-NoEnglishAudioReason -MediaInfo $sourceInfo) -Quality $qualityLabel
                return "Flagged"
            }
        }

        # Encode-always (10.5.0, scope 10.5.1): only
        # Convertarr's OWN outputs skip here. A NEW foreign
        # file that merely matches the format profile encodes
        # anyway - its source cannot be verified, and the
        # replacement Convertarr makes end to end is the
        # trusted file (Dec 2026). Grandfathered past
        # compliant skips never reach this point: their
        # Processed records exclude them at eligibility, and
        # only a compliance re-queue (the user's click) or a
        # re-grab (new state key) brings one back.
        if (Test-ConvertarrTrustedOutput -State $State -File $file) {
            Write-Log ("SKIPPED (trusted Convertarr output): {0}" -f $file.Name)
            Add-Processed -State $State -Key $Candidate.Key -Path $file.FullName -OutputPath $file.FullName
            Remove-Retry -State $State -Key $Candidate.Key
            return "Skipped"
        }
        if (Test-AlreadyCompliant -Path $file.FullName -MediaInfo $sourceInfo) {
            Write-Log ("Foreign file in compliant format - encoding anyway (security: only Convertarr-made files are trusted): {0}" -f $file.Name)
        }

        # Placement-ledger skip. Sonarr re-stamps a monitored file's
        # timestamp (air-date stamp) after a re-tag rewrites it, which
        # changes the file key AFTER the file was converted and placed
        # - the next scan would then re-encode it. If this exact path
        # is a placement's original, the byte size still matches the
        # size recorded at conversion, and the converted output is
        # still on disk, the file was already converted: record the
        # current key as processed and skip the encode. A different
        # size means new content (re-grab) and falls through to
        # normal processing; a missing output falls through so the
        # encode regenerates it.
        $priorPlacement = Find-LatestPlacementForOriginal -State $State -OriginalPath $file.FullName
        if ($null -ne $priorPlacement) {
            $priorParts = Get-OriginalKeyParts -Key ([string]$priorPlacement.OriginalKey)
            # A re-queued placement (10.3.0 both-files re-grab, or
            # Patch 5 output-missing) never settles the file: the
            # scan validation already judged this source a
            # re-grab, and the skip would undo the re-queue.
            $priorRequeued = -not [string]::IsNullOrWhiteSpace([string](Get-PlacementField -Placement $priorPlacement -Name 'RequeuedAt' -Default ''))
            if ((-not $priorRequeued) -and ($null -ne $priorParts) -and ($priorParts.Size -eq $file.Length) -and
                (Test-Path -LiteralPath ([string]$priorPlacement.OutputPath))) {
                Write-Log ("SKIPPED (already converted - placement on record, timestamp changed since placement): {0}" -f $file.Name)
                Add-Processed -State $State -Key $Candidate.Key -Path $file.FullName -OutputPath ([string]$priorPlacement.OutputPath)
                Remove-Retry -State $State -Key $Candidate.Key
                return "Skipped"
            }
        }

        # 2. Work out temp + final paths for this mode.
        $baseName = [System.IO.Path]::GetFileNameWithoutExtension($file.Name)
        if ($Mode -eq "Converted") {
            # Flat output, no subfolders - Sonarr/Radarr import from here
            # and their import expects the files directly in the folder.
            $destDir = $OutputFolder
            $finalPath = Join-Path $destDir ($baseName + ".mp4")
        } else {
            $destDir = $file.DirectoryName
            $finalPath = Join-Path $destDir ($baseName + ".mp4")
        }
        if (-not (Test-Path $destDir)) {
            New-Item -ItemType Directory -Path $destDir -Force | Out-Null
        }
        # Encode to the LOCAL temp folder, not the destination -
        # local encode + network move is faster and sidesteps any
        # network hiccup mid-encode.
        $tempPath = Join-Path $LocalTempFolder ($baseName + ".encoding.tmp")

        # Never blindly overwrite an existing .mp4 that is NOT this
        # source (Replace and Place alike), with one exception: if
        # the existing .mp4 is OUR earlier placement for this
        # original (the original changed since, e.g. a proper
        # landed, and we re-converted), overwriting our own
        # placement is correct.
        if (($Mode -in @("Replace", "Place")) -and (Test-Path $finalPath) -and
            ($finalPath -ne $file.FullName) -and
            ($null -eq (Find-PlacementForOriginal -State $State -OriginalPath $file.FullName))) {
            Flag-File -State $State -Candidate $Candidate -Reason "An .mp4 with the same name already exists in the folder and Convertarr did not place it. Not overwriting it." -Quality $qualityLabel
            return "Flagged"
        }

        # Clear any stale temp file from a crashed earlier run.
        if (Test-Path $tempPath) { Remove-Item $tempPath -Force }

        # 3. Encode.
        if ($convertAnyway) {
            # Keep every text subtitle track; image-based tracks (PGS,
            # VOBSUB, DVB) cannot be stored soft in MP4, so they are
            # left out of a Convert Anyway encode.
            $keepSubs = @($sourceInfo.Subtitles | Where-Object { $_.Codec -notin @("hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub") } | ForEach-Object { [int]$_.Index })
            $hbArgs = Build-HandBrakeArgs -Source $file.FullName -TempOutput $tempPath -SubtitleArgs @{ SubtitleList = $null; ForcedIndex = $null; BurnedIndex = $null } -KeepAllAudio -KeepSubtitleIndexes $keepSubs
        } else {
            $subtitleArgs = Get-SubtitleArgs -MediaInfo $sourceInfo
            $hbArgs = Build-HandBrakeArgs -Source $file.FullName -TempOutput $tempPath -SubtitleArgs $subtitleArgs -MediaInfo $sourceInfo -DecisionEnglish:$decisionEnglish
        }
        if ($hbArgs -match '--aencoder av_aac,(copy:ac3|copy:eac3|ac3)') {
            Write-Log ("Dual-track audio: AAC stereo + English surround kept ({0})." -f $Matches[1])
        }
        Write-Log "HandBrake starting: $hbArgs"
        $encode = ConvertTo-EncodeResult (Invoke-HandBrakeEncode -ArgumentList $hbArgs -DisplayName $file.Name -SourcePath $file.FullName)
        if ($encode.Stalled) {
            # Stall watchdog (10.9.0): one retry from scratch -
            # a transient hang deserves a second chance. A
            # second stall means the file itself is suspect:
            # flag it for the user's call (Retry encode / Skip &
            # Ignore in Needs Attention), keep the original,
            # and let the queue move on.
            Save-HandBrakeLogArchive | Out-Null
            if (Test-Path $tempPath) { Remove-Item $tempPath -Force }
            Write-Log ("Retrying after stall (attempt 2 of 2): {0}" -f $file.Name) "WARN"
            Write-Log "HandBrake starting: $hbArgs"
            $encode = ConvertTo-EncodeResult (Invoke-HandBrakeEncode -ArgumentList $hbArgs -DisplayName $file.Name -SourcePath $file.FullName)
            if ($encode.Stalled) {
                Save-HandBrakeLogArchive | Out-Null
                if (Test-Path $tempPath) { Remove-Item $tempPath -Force }
                Flag-File -State $State -Candidate $Candidate -Reason ("Encode stalled twice - file may be damaged. HandBrake made no progress for {0} minute(s) on both attempts (last stall at {1:N1}%). The original was kept." -f $StallWatchdogMinutes, [double]$encode.LastPercent) -Quality $qualityLabel
                return "Flagged"
            }
        }
        if ($encode.TimedOut) {
            Save-HandBrakeLogArchive | Out-Null
            Record-Failure -State $State -Candidate $Candidate -Reason $encode.Error -TempPath $tempPath -Quality $qualityLabel
            return "Failed"
        }
        if (-not [string]::IsNullOrWhiteSpace([string]$encode.Error)) {
            # A non-empty Error with no timeout/stall is
            # Convertarr-side: the progress transport failed
            # or HandBrake never started. That is a code/
            # environment error, not a bad file - it pages
            # immediately (10.12.0) instead of hiding behind
            # a misleading "exited with code -1".
            Save-HandBrakeLogArchive | Out-Null
            Record-Failure -State $State -Candidate $Candidate -Reason ([string]$encode.Error) -TempPath $tempPath -CodeError -Quality $qualityLabel
            return "Failed"
        }
        # Exit-code trap: HandBrakeCLI's exit code comes back $null
        # under Start-Process + redirection in PS 5.1 even on a clean
        # exit - the .err log proves it ("libhb: work result = 0",
        # "Encode done!"). And $null -ne 0 is TRUE, so a naive check
        # misreads every successful encode as a failure and deletes
        # the good output. Only a real non-zero code is a failure; a
        # null code means "judge by the output file" - Test-OutputValid
        # below is the real test.
        if ($null -ne $encode.ExitCode -and $encode.ExitCode -ne 0) {
            $archived = Save-HandBrakeLogArchive
            $see = if ($null -ne $archived) { $archived } else { $HandBrakeLog }
            Record-Failure -State $State -Candidate $Candidate -Reason ("HandBrakeCLI exited with code {0} (see {1})" -f $encode.ExitCode, $see) -TempPath $tempPath -Quality $qualityLabel
            return "Failed"
        }
        if ($null -eq $encode.ExitCode) {
            Write-Log "HandBrake exit code was null (known PS 5.1 quirk) - judging by the output file instead" "WARN"
        }

        # 4. Verify BEFORE touching the original.
        $check = Test-OutputValid -SourceInfo $sourceInfo -SourceFile $file -OutputPath $tempPath
        if (-not $check.Valid) {
            Save-HandBrakeLogArchive | Out-Null
            Record-Failure -State $State -Candidate $Candidate -Reason ("Verification failed: {0}" -f $check.Reason) -TempPath $tempPath -Quality $qualityLabel
            return "Failed"
        }

        # A decided conversion's output carries the eng tag before
        # placement (best-effort; never blocks).
        if ($decisionEnglish) {
            [void](Invoke-DecidedOutputRetag -OutputPath $tempPath)
        }

        # 5. Place the output. The temp is local, the destination is
        # on the network, so this move is a copy - retry it on hiccups
        # instead of re-encoding the whole file.
        # Capture the output size NOW - after the move the FileInfo
        # reports 0 (the file is gone from the temp path), which
        # would log "0.0 MB".
        $outFile = Get-Item $tempPath
        $outSizeMB = $outFile.Length / 1MB
        if ($Mode -eq "Converted") {
            if (-not (Move-FileWithRetry -Source $tempPath -Destination $finalPath)) {
                Record-Failure -State $State -Candidate $Candidate -Reason "Could not move the verified output to $OutputFolder after 3 attempts" -TempPath $tempPath -Quality $qualityLabel
                return "Failed"
            }
            Add-Processed -State $State -Key $Candidate.Key -Path $file.FullName -OutputPath $finalPath
            Remove-Retry -State $State -Key $Candidate.Key
            Write-Log ("CONVERTED: {0} -> {1} ({2:N1} MB -> {3:N1} MB). Original untouched. Ready for Sonarr/Radarr import." -f $file.Name, $finalPath, ($file.Length / 1MB), $outSizeMB)
            return "Converted"
        } elseif ($Mode -in @("Replace", "Place")) {
            # Place the verified output NEXT TO the original. The
            # original is NOT deleted here: in Replace mode the
            # replace pass owns deletion (gate permitting); in
            # Place mode cleanup is manual and nothing is deleted
            # or unmonitored automatically. First, the
            # proper/repack race guard: if the
            # original changed while we encoded (Sonarr imported a
            # better release over it), our output is for a stale
            # source - throw it away and let the next scan convert
            # the new file. Never place over a race.
            $guard = Test-OriginalStillCurrent -CandidateKey $Candidate.Key -FileAtScan $file -SourceInfo $sourceInfo
            $stillCurrent = $guard.Current
            $effectiveOriginalKey = $guard.EffectiveKey
            if ($stillCurrent -and ($effectiveOriginalKey -ne $Candidate.Key)) {
                Write-Log ("Original's timestamp changed during encode but size, duration, codec, and audio tracks match - placing (a re-stamp, not a new release): {0}" -f $file.FullName) "WARN"
            }
            if (-not $stillCurrent) {
                Write-Log ("Placement skipped (original changed during encode - a proper/repack may have landed): {0}. The new file converts on the next scan." -f $file.FullName) "WARN"
                if (Test-Path $tempPath) { try { Remove-Item $tempPath -Force } catch { } }
                return "Stale"
            }
            # Re-check the stranger-.mp4 guard at place time. The
            # pre-encode check cannot see an .mp4 Sonarr imports WHILE
            # we encode, and Move-Item -Force would overwrite it.
            # Blocked placement falls through to the Converted folder
            # fallback below - nothing is overwritten.
            $strangerBlocked = $false
            if (($finalPath -ne $file.FullName) -and (Test-Path $finalPath) -and
                ($null -eq (Find-PlacementForOriginal -State $State -OriginalPath $file.FullName))) {
                $strangerBlocked = $true
                Write-Log ("Placement blocked: an .mp4 Convertarr did not place appeared during encode: {0}. The encode goes to the Converted folder instead." -f $finalPath) "ERROR"
            }
            $placed = $false
            # 10.5.0: a .mp4 original in Replace mode reads the
            # gate BEFORE placement. Below-gate (or undecidable)
            # places beside the original as .convertarr.mp4 -
            # the original is never overwritten before the user's
            # below-gate click; the close/replace rename settles
            # the name afterward. Gate-passed replaces in place.
            $mp4Beside = $false
            $mp4Gate = $null
            if (($finalPath -eq $file.FullName) -and ($Mode -eq "Replace")) {
                $mp4Gate = Get-Mp4GateDecision -OriginalPath $file.FullName -IgnoreConvert $convertAnyway
                if ($mp4Gate.Outcome -in @("BelowGate", "Error")) { $mp4Beside = $true }
            }
            if ($strangerBlocked) {
                # Skip both move branches; the fallback below owns it.
            } elseif ($mp4Beside) {
                $finalPath = Join-Path $destDir ($baseName + ".convertarr.mp4")
                if (Move-FileWithRetry -Source $tempPath -Destination $finalPath) {
                    $placed = $true
                }
            } elseif (($finalPath -eq $file.FullName) -and ($Mode -eq "Place")) {
                # Place mode never overwrites an .mp4 original (that
                # would destroy it without a gate decision). The
                # output lands beside it with a distinct name and
                # cleanup stays manual.
                $finalPath = Join-Path $destDir ($baseName + ".convertarr.mp4")
                if (Move-FileWithRetry -Source $tempPath -Destination $finalPath) {
                    $placed = $true
                }
            } elseif ($finalPath -eq $file.FullName) {
                # .mp4 original: same filename, so placement replaces
                # the content in place. Stage the output into the
                # folder first, verify its size, then rename over the
                # original (same-volume rename; the original is never
                # half-overwritten by a network copy).
                $stagedPath = Join-Path $destDir ($baseName + ".convertarr.tmp.mp4")
                if (Move-FileWithRetry -Source $tempPath -Destination $stagedPath) {
                    try {
                        $staged = Get-Item $stagedPath
                        if ($staged.Length -eq $outFile.Length) {
                            Move-Item $stagedPath $finalPath -Force
                            $placed = $true
                        } else {
                            Write-Log ("Staged placement size mismatch for {0} ({1} vs {2} bytes) - not replacing." -f $file.Name, $staged.Length, $outFile.Length) "ERROR"
                            try { Remove-Item $stagedPath -Force } catch { }
                        }
                    } catch {
                        Write-Log ("Placement rename failed for {0}: $_" -f $file.Name) "ERROR"
                        try { Remove-Item $stagedPath -Force } catch { }
                    }
                }
            } else {
                if (Move-FileWithRetry -Source $tempPath -Destination $finalPath) {
                    $placed = $true
                }
            }
            if (-not $placed) {
                # Fallback: the encode is verified and good - do not
                # waste it. Send it to the Converted folder for manual
                # import, and say so loudly.
                $fallbackPath = Join-Path $OutputFolder ($baseName + ".mp4")
                if (Test-Path $tempPath) {
                    if (Move-FileWithRetry -Source $tempPath -Destination $fallbackPath) {
                        Add-Processed -State $State -Key $effectiveOriginalKey -Path $file.FullName -OutputPath $fallbackPath
                        if ($effectiveOriginalKey -ne $Candidate.Key) {
                            Add-Processed -State $State -Key $Candidate.Key -Path $file.FullName -OutputPath $fallbackPath
                        }
                        Remove-Retry -State $State -Key $Candidate.Key
                        Write-Log ("PLACEMENT FAILED, fell back to Converted folder: {0} -> {1}. Import it by hand." -f $file.Name, $fallbackPath) "ERROR"
                        Send-NotificationEmail -Subject ("Encode automation: placement failed - {0}" -f $file.Name) -Body ("The converted file could not be placed next to its original, so it went to the Converted folder for manual import.`n`nFile: {0}`nConverted: {1}`n`nCheck the log for the move error: {2}" -f $file.FullName, $fallbackPath, $LogFile)
                        return "Converted"
                    }
                }
                Record-Failure -State $State -Candidate $Candidate -Reason "Could not place the verified output next to the original, and the Converted-folder fallback also failed" -TempPath $tempPath -Quality $qualityLabel
                return "Failed"
            }
            # Placed. Pre-record BOTH keys as processed: the output so
            # the next scan never probes it, the original so it is not
            # re-converted while it awaits replace deletion. (If the
            # original later changes - a proper - its key changes and
            # it converts again, superseding this placement.)
            $placedFile = Get-Item $finalPath
            $outputKey = Get-FileKey -File $placedFile
            # Record the original under its CURRENT key (the
            # timestamp-only acceptance above may have moved it), so
            # the next scan does not re-convert a restamped original.
            Add-Processed -State $State -Key $effectiveOriginalKey -Path $file.FullName -OutputPath $finalPath
            if ($effectiveOriginalKey -ne $Candidate.Key) {
                Add-Processed -State $State -Key $Candidate.Key -Path $file.FullName -OutputPath $finalPath
            }
            Add-Processed -State $State -Key $outputKey -Path $finalPath -OutputPath $finalPath
            Remove-Retry -State $State -Key $Candidate.Key
            $placement = Add-Placement -State $State -OriginalPath $file.FullName -OutputPath $finalPath -OriginalKey $effectiveOriginalKey -OutputKey $outputKey -IgnoreConvert $convertAnyway -SourceDurationSeconds $sourceInfo.DurationSeconds -SourceVideoCodec ([string]$sourceInfo.VideoCodec) -SourceAudioLayout (Get-AudioLayoutSignature -MediaInfo $sourceInfo) -SourceResolution $qualityLabel
            if ($null -ne $mp4Gate) {
                # Carry the pre-placement resolution onto the
                # real placement so the unmonitor below does
                # not resolve twice.
                $gp = $mp4Gate.Placement
                $placement.ArrKind = $gp.ArrKind
                $placement.EpisodeIds = $gp.EpisodeIds
                $placement.MovieId = $gp.MovieId
                $placement.SeriesId = $gp.SeriesId
                $placement.SourceQualityId = $gp.SourceQualityId
                $placement.SourceQualityName = $gp.SourceQualityName
                $placement.ProfileId = $gp.ProfileId
                $placement.GatePassed = $gp.GatePassed
                if ($mp4Gate.Outcome -eq "BelowGate") {
                    $placement.UnmonitorStatus = "BelowGate"
                    Write-Log ("PLACED (below gate, beside original): {0} -> {1} ({2:N1} MB -> {3:N1} MB). Source quality {4} is under the profile cutoff - the original stays until your Needs Attention call." -f $file.Name, $finalPath, ($file.Length / 1MB), $outSizeMB, $placement.SourceQualityName)
                    return "Placed"
                }
                if ($mp4Gate.Outcome -eq "Error") {
                    $placement.UnmonitorStatus = "Failed"
                    $placement.Attempts = 1
                    $placement.LastAttemptAt = (Get-Date).ToString("o")
                    $placement.LastError = [string]$gp.LastError
                    Write-Log ("PLACED (gate undecided, beside original): {0} -> {1}. The unmonitor retry loop will settle the gate; the original stays until then." -f $file.Name, $finalPath) "WARN"
                    return "Placed"
                }
            }
            if ($Mode -eq "Place") {
                # Manual cleanup: no unmonitor attempt, no replace
                # eligibility. The placement waits in Needs
                # Attention for the user's per-file call.
                $placement.UnmonitorStatus = "ManualCleanup"
                $placement.ReplaceStatus = "NotApplicable"
                $placement.ReplaceError = "Place mode - cleanup is manual (settle in Needs Attention)"
                Write-Log ("PLACED: {0} -> {1} ({2:N1} MB -> {3:N1} MB). Place mode: cleanup is manual - the original is kept and stays monitored until you settle it in Needs Attention." -f $file.Name, $finalPath, ($file.Length / 1MB), $outSizeMB)
                return "Placed"
            }
            if ($finalPath -eq $file.FullName) {
                Write-Log ("PLACED (replaced in place): {0} ({1:N1} MB -> {2:N1} MB)" -f $file.Name, ($file.Length / 1MB), $outSizeMB)
            } else {
                Write-Log ("PLACED: {0} -> {1} ({2:N1} MB -> {3:N1} MB). Original kept until the replace pass verifies and deletes it." -f $file.Name, $finalPath, ($file.Length / 1MB), $outSizeMB)
            }
            # Unmonitor right after placement (never before). A failure
            # here does not fail the placement - the retry loop owns it.
            try {
                [void](Invoke-ArrUnmonitor -Placement $placement)
            } catch {
                Write-Log ("Unmonitor attempt threw for {0}: $_ (the retry loop will pick it up)" -f $file.FullName) "ERROR"
            }
            return "Placed"
        } else {
            # Unreachable: startup rejects any Mode outside
            # Replace/Place/Converted. The legacy immediate-delete
            # Replace branch that lived here was removed in
            # v9.0.13 - no mode deletes an original without the
            # quality gate, verification, and in-use checks.
            Record-Failure -State $State -Candidate $Candidate -Reason ("Unknown Mode '{0}' - refusing to place or delete anything" -f $Mode) -TempPath $tempPath -CodeError -Quality $qualityLabel
            return "Failed"
        }
    } catch {
        Write-Log ("Unexpected error processing {0}: $_" -f $file.FullName) "ERROR"
        if ($null -ne $tempPath -and (Test-Path $tempPath)) {
            try { Remove-Item $tempPath -Force } catch { }
        }
        Record-Failure -State $State -Candidate $Candidate -Reason ("Unexpected error: $_") -TempPath $null -CodeError -Quality $qualityLabel
        return "Error"
    }
}

# ---------------------------------------------------------------------
# First-run baseline - mark the existing library as already processed,
# so the automation only ever touches NEW downloads. With $BaselineAgeDays
# = 0, every file present at first run is baselined; only files that
# arrive after the baseline are ever encoded.
# ---------------------------------------------------------------------
function Invoke-LibraryBaseline {
    param(
        [Parameter(Mandatory = $true)]$State,
        [Parameter(Mandatory = $true)]$Folders
    )
    $outputRoot = $null
    if (-not $OutputFolder.StartsWith("FILL-IN")) {
        $outputRoot = $OutputFolder.TrimEnd("\")
    }
    $cutoff = (Get-Date).ToUniversalTime().AddDays(-$BaselineAgeDays)
    $count = 0
    foreach ($folder in $Folders) {
        $folder = $folder.TrimEnd("\")
        if (-not (Test-Path $folder)) { continue }
        try {
            $files = Get-ChildItem -Path $folder -Recurse -File -ErrorAction Stop |
                Where-Object { $MediaExtensions -contains $_.Extension.ToLowerInvariant() } |
                Where-Object { $_.Name -notlike "*sample*" } |
                Where-Object { $_.LastWriteTimeUtc -lt $cutoff }
        } catch {
            Write-Log "Baseline could not scan $folder : $_" "WARN"
            continue
        }
        foreach ($file in $files) {
            if ($null -ne $outputRoot -and $file.FullName.StartsWith($outputRoot, [System.StringComparison]::OrdinalIgnoreCase)) { continue }
            Add-Processed -State $State -Key (Get-FileKey -File $file) -Path $file.FullName -OutputPath ""
            $count++
        }
    }
    return $count
}

# ---------------------------------------------------------------------
# Startup + main loop
# ---------------------------------------------------------------------
$mutex = $null
try {
    # One instance only. A second copy (e.g. a stray manual run) exits quietly.
    $mutex = New-Object System.Threading.Mutex($false, "Global\VidCoderEncodeAutomation")
    $acquired = $false
    try {
        $acquired = $mutex.WaitOne(0)
    } catch [System.Threading.AbandonedMutexException] {
        $acquired = $true  # previous instance died without releasing; we own it now
    }
    if (-not $acquired) {
        Write-Log "Another instance is already running. Exiting." "WARN"
        exit 0
    }

    Rotate-Log
    Write-Log "=== Encode automation starting (Mode: $Mode) ==="
    Write-Log ("Convertarr version: $ScriptVersion")

    if ($Mode -notin @("Converted", "Place", "Replace")) {
        Write-Log "Bad Mode setting: '$Mode'. Must be 'Converted', 'Place', or 'Replace'. Exiting." "ERROR"
        exit 1
    }

    foreach ($tool in @($HandBrakeCLI, $FFprobe, $FFmpeg)) {
        try {
            Get-Command $tool -ErrorAction Stop | Out-Null
        } catch {
            Write-Log "Required tool not found: $tool. The bundled tools live in the tools folder beside this script - re-run the Convertarr Setup exe to restore them, or set a full tool path in Config. Then restart the task." "ERROR"
            exit 1
        }
    }

    if ($Mode -in @("Converted", "Place", "Replace")) {
        # Every mode needs the output folder: Converted writes
        # there directly; Replace and Place use it as the fallback
        # when a placement move fails.
        if ($OutputFolder.StartsWith("FILL-IN")) {
            Write-Log "An output folder is required in every mode - fill in `$OutputFolder and restart." "ERROR"
            exit 1
        }
        if (-not (Test-Path $OutputFolder)) {
            New-Item -ItemType Directory -Path $OutputFolder -Force | Out-Null
            Write-Log "Created output folder: $OutputFolder"
        }
    }

    if (-not (Test-Path $LocalTempFolder)) {
        New-Item -ItemType Directory -Path $LocalTempFolder -Force | Out-Null
        Write-Log "Created local temp folder: $LocalTempFolder"
    }

    $usableFolders = @($WatchFolders | Where-Object { -not $_.StartsWith("FILL-IN") })
    foreach ($f in $WatchFolders) {
        if ($f.StartsWith("FILL-IN")) { Write-Log "Watch folder not configured yet: $f" "WARN" }
    }
    if ($usableFolders.Count -eq 0) {
        Write-Log "No watch folders configured. Fill in `$WatchFolders and restart." "ERROR"
        exit 1
    }

    # Drive readiness before anything touches the library (state
    # load, baseline, first scan). The logon task can fire immediately
    # at logon and this wait holds startup until the mapped drives
    # answer.
    $null = Wait-ForWatchFolders -Folders $usableFolders -TimeoutMinutes $StartupDriveWaitMinutes

    if (Test-EmailConfigured) {
        Write-Log "Email notifications enabled (to $EmailTo)."
        # Notification policy at a glance.
        $notifyParts = @("error emails immediate")
        if ($NotifyNeedsAttentionDigest) { $notifyParts += "Needs Attention digest daily 06:15" }
        if ($ArrAuditInDigest) { $notifyParts += "arr audit in digest" }
        if ($NotifyDailyStatus) { $notifyParts += "daily status ON" }
        if ($NotifyCompliantDigest) { $notifyParts += "compliant-skips digest ON" }
        if ($NotifyFlagImmediate) { $notifyParts += "flag alerts immediate" }
        if ($NotifyRetagImmediate) { $notifyParts += "re-tag alerts immediate" }
        if ($NotifyFlagDigest) { $notifyParts += "flag digest ON" }
        if ($NotifyOnIdle) { $notifyParts += "idle alert ON" }
        Write-Log ("Notifications: {0}." -f ($notifyParts -join "; "))
    } else {
        Write-Log "Email notifications DISABLED - SMTP settings are placeholders. Flags will only go in the log." "WARN"
    }

    # Dual-track surround state at a glance.
    if ($KeepSurroundTrack) {
        Write-Log "Audio: AAC stereo + English surround kept when the source has one (dual-track)."
    } else {
        Write-Log "Audio: AAC mono/stereo only (surround keeping is OFF - `$KeepSurroundTrack)."
    }

    # Queue priority state at a glance.
    if ($RecentEpisodePriorityDays -gt 0) {
        Write-Log ("Queue priority: episodes aired within {0} day(s) encode ahead of movies and backfill." -f $RecentEpisodePriorityDays)
    } else {
        Write-Log "Queue priority: OFF (`$RecentEpisodePriorityDays = 0) - folder order, oldest first."
    }

    # Scan interval state at a glance.
    Write-Log "Scan interval: $LoopIntervalSeconds second(s) idle wait between scans."

    if ($Mode -eq "Place") {
        Write-Log "Place mode: converted files are placed next to their originals and cleanup is manual - nothing is unmonitored or deleted automatically. Settle each placement in Needs Attention."
    }
    # *arr unmonitor readiness. Placement works without the keys;
    # the unmonitor waits (placements stay Pending) until they exist.
    if ($Mode -eq "Replace") {
        if (-not $EnableArrUnmonitor) {
            Write-Log "Sonarr/Radarr unmonitor is OFF (placement test phase) - placements are recorded and will unmonitor when it is enabled."
        } else {
            $arrReady = @()
            if (Test-ArrConfigured -Kind Sonarr) { $arrReady += "Sonarr" }
            if (Test-ArrConfigured -Kind Radarr) { $arrReady += "Radarr" }
            if ($arrReady.Count -gt 0) {
                Write-Log ("Sonarr/Radarr unmonitor enabled ({0} configured)." -f ($arrReady -join ", "))
            } else {
                Write-Log "Sonarr/Radarr API keys are still FILL-IN placeholders - placements will work, unmonitors will wait. Fill in the keys and restart." "WARN"
            }
        }
        $startupIgnore = @(Get-IgnoreEntries)
        if ($startupIgnore.Count -gt 0) {
            Write-Log ("Ignore list loaded: {0} entr{1}." -f $startupIgnore.Count, $(if ($startupIgnore.Count -eq 1) { "y" } else { "ies" }))
        }
        # Replace readiness. Deletes need the *arr APIs (path
        # resolution) and, unless the user opted out, the Emby in-use
        # check. Say plainly at startup which guards are live.
        if (-not $EnableReplaceDeletes) {
            Write-Log "Replace deletes are OFF - originals are kept (v8 behavior). Placements still record replace bookkeeping."
        } else {
            if (Test-EmbyConfigured) {
                Write-Log "Replace deletes enabled (gate-passed originals deleted after verification; Emby in-use check live)."
            } elseif ($AllowDeleteWithoutEmbyCheck) {
                Write-Log "Replace deletes enabled (Emby in-use check NOT configured - deletes rely on the file-lock test only; fill in `$EmbyApiKey to protect active streams)." "WARN"
            } else {
                Write-Log "Replace deletes enabled but WAITING: the Emby API key is a FILL-IN placeholder, so deletes hold until it is filled in (or `$AllowDeleteWithoutEmbyCheck is set)." "WARN"
            }
            if (Test-SabnzbdConfigured) {
                Write-Log "SABnzbd active-job check live for deletes."
            }
        }
    }

    $state = Load-State
    if ($BaselineLibraryOnFirstRun -and -not (Test-Path $StateFile)) {
        Write-Log "First run - baselining the library (files older than $BaselineAgeDays days marked as already processed)..."
        $baselined = Invoke-LibraryBaseline -State $state -Folders $usableFolders
        Save-State -State $state
        Write-Log "Baseline complete: $baselined existing files marked as processed. Only new files will be encoded."
    }
    Write-Log ("State loaded: {0} processed, {1} flagged, {2} awaiting retry, {3} placements." -f $state.Processed.Count, $state.Flagged.Count, $state.Retries.Count, @($state.Placements).Count)
    # Encode-always scope fix (10.5.1): grandfather past
    # compliant skips; restore any the 10.5.0 migration
    # re-queued. Runs once (stamped 10.5.1).
    if ((Invoke-EncodeAlwaysScopeFix -State $state) -gt 0) { Save-State -State $state }
    # Patch 14 (10.11.0): one-time Needs Attention reset -
    # encoder-owned attention records clear before the first
    # scan; the app clears its own (compliance findings,
    # derived holds) on its side.
    $attentionResetStampBefore = [string]$state['AttentionResetPatch14']
    [void](Invoke-AttentionResetPatch14 -State $state)
    if ($attentionResetStampBefore -ne "10.11.0") { Save-State -State $state }
    Clear-EncodingProgress   # a crashed run's stale progress file must not read as a live encode (10.3.0)
    if (Test-PauseRequested) {
        Write-Log "Pause control is ON at startup - the encoder will hold until resumed from Convertarr."
    }

    $lastHeartbeat = Get-Date
    $lastFolderWarning = @{}
    $hadWork = $false  # true while a batch is running; the first empty scan after work sends the idle alert once

    while ($true) {
        $didWork = $false
        $batchWasEmpty = $false
        $batchHadRealWork = $false  # true only when a file was converted, replaced, flagged, or failed - a skip/stale must not re-arm the idle alert
        $pendingCount = 0  # untagged files waiting on the user's Y/A/N/Q - set fresh each loop, guards the idle alert
        try {
            # Pause hold (10.4.0): a paused encoder does no scan
            # work until resumed. Digests below still run on
            # schedule - pause holds encoding, not reporting.
            Wait-WhilePaused -Context "scan"
            # Reload state each loop so manual edits (e.g. clearing a flag) take effect.
            $state = Load-State
            # Compliance requeue funnel (10.4.0): app-written
            # requeue requests invalidate processed records before
            # this scan, so the scan sees the files again.
            try {
                if ((Merge-RequeueRequests -State $state) -gt 0) { Save-State -State $state }
            } catch {
                Write-Log "Requeue request merge failed: $_" "ERROR"
            }
            $processedKeys = Get-StateKeySet -Entries $state.Processed
            $flaggedKeys = Get-StateKeySet -Entries $state.Flagged
            $retryCounts = Get-RetryCounts -Entries $state.Retries

            # Per-loop resets: batch flag alert collection, *arr
            # caches (one series/movie/profile fetch per loop), the
            # ignore list (reloaded so the user's edits take effect
            # without a restart), and the unmonitor retry pass.
            $script:BatchFlags = @()
            $script:SonarrSeriesCache = $null
            $script:RadarrMovieCache = $null
            $script:ProfileCache = @{}
            $script:IgnoreEntries = @(Get-IgnoreEntries)
            try {
                if ((Invoke-IgnoreFlagSweep -State $state) -gt 0) {
                    Save-State -State $state
                    $flaggedKeys = Get-StateKeySet -Entries $state.Flagged
                    $processedKeys = Get-StateKeySet -Entries $state.Processed
                }
            } catch {
                Write-Log "Ignore flag sweep failed: $_" "ERROR"
            }
            # Prune flags whose file is gone or replaced, so a
            # resolved flag (marked failed, re-grabbed, converted)
            # self-clears from the digest instead of listing forever.
            try {
                if ((Invoke-StaleFlagPrune -State $state) -gt 0) {
                    Save-State -State $state
                    $flaggedKeys = Get-StateKeySet -Entries $state.Flagged
                }
            } catch {
                Write-Log "Stale flag prune failed: $_" "ERROR"
            }
            # Re-grab detection (10.2.0): a placement whose
            # converted output vanished while its original is
            # present (Sonarr re-grabbed the same release -
            # identical state key, so the scan cannot see it) is
            # re-queued for conversion before this scan's batch.
            # Own try/catch: validation must never break the loop.
            try {
                if ((Invoke-PlacementOutputValidation -State $state) -gt 0) {
                    Save-State -State $state
                    $processedKeys = Get-StateKeySet -Entries $state.Processed
                    $retryCounts = Get-RetryCounts -Entries $state.Retries
                }
            } catch {
                Write-Log "Placement output validation failed: $_" "ERROR"
            }
            # Both-files re-grab detection (10.3.0): the converted
            # output stands but the source at the original path is
            # not the kept original (a re-grab landed beside the
            # old converted file, invisible to the scan when its
            # key matches a processed entry). Identity-check and
            # re-queue before this scan's batch. Own try/catch:
            # validation must never break the loop.
            try {
                if ((Invoke-PlacementRegrabValidation -State $state) -gt 0) {
                    Save-State -State $state
                    $processedKeys = Get-StateKeySet -Entries $state.Processed
                    $retryCounts = Get-RetryCounts -Entries $state.Retries
                }
            } catch {
                Write-Log "Placement re-grab validation failed: $_" "ERROR"
            }
            try {
                if (Process-PendingUnmonitors -State $state) { Save-State -State $state }
            } catch {
                Write-Log "Pending-unmonitor pass failed: $_" "ERROR"
            }
            # The replace pass - delete originals whose replace is
            # proven (gate passed, converted file verified, original
            # not in use). Runs after the unmonitor pass so a
            # placement unmonitored this loop can replace in the same
            # loop. Its own try/catch: a replace failure must never
            # break the encode loop.
            try {
                if (Process-PendingReplaces -State $state) { Save-State -State $state }
            } catch {
                Write-Log "Pending-replace pass failed: $_" "ERROR"
            }

            # Untagged-audio decisions. Load the pending list (prunes
            # files that are gone or were re-tagged since) and exclude
            # pending keys from this batch - they wait on the user, not on
            # the encoder. Declined files (his N answers) are ignored
            # here: recorded processed, never flagged, never asked
            # again - the redownload-needed signal. No email - he made
            # the call himself in the prompt window. The encoder is
            # the only writer of state.json.
            # Merge re-tag decisions the prompt recorded
            # (retag-decisions.json) into state, then prune decisions
            # whose file is gone. Runs before the pending load so
            # decided files leave pending and convert this batch
            # instead of re-prompting. Own try/catch: a merge failure
            # must never break the encode loop.
            try {
                $decisionsChanged = Merge-RetagDecisions -State $state
                if ((Invoke-RetagDecisionPrune -State $state) -gt 0) { $decisionsChanged = $true }
                if ((Invoke-RetagDecisionHistoryPrune -State $state) -gt 0) { $decisionsChanged = $true }
                if ($decisionsChanged) { Save-State -State $state }
            } catch {
                Write-Log "Re-tag decision merge failed: $_" "ERROR"
            }
            $pendingKeys = Get-PendingReTagKeys
            $pendingCount = $pendingKeys.Count
            $declinedKeys = @(Process-DeclinedReTags -State $state)
            if ($declinedKeys.Count -gt 0) {
                foreach ($k in $declinedKeys) { $processedKeys[$k] = $true }
                Save-State -State $state
            }

            # Warn (at most hourly per folder) about watch folders that are gone.
            foreach ($folder in $usableFolders) {
                if (-not (Test-Path $folder)) {
                    $now = Get-Date
                    if (-not $lastFolderWarning.ContainsKey($folder) -or ($now - $lastFolderWarning[$folder]).TotalHours -ge 1) {
                        Write-Log "Watch folder not reachable (skipping for now): $folder" "WARN"
                        $lastFolderWarning[$folder] = $now
                    }
                }
            }

            # One scan, whole batch. Get-EligibleFiles returns every
            # eligible file (oldest first); the loop works through
            # them all before scanning again. State is saved right
            # after any encode/failure (that work must be durable) and
            # once at the end of the batch (which persists
            # skips/flags). Skips and flags are cheap to redo, so they
            # do not force a full state save each.
            # Scan visibility (10.8.0): every scan cycle announces
            # itself and times the walk, so a stalled scan is
            # visible in the log instead of hiding behind silence
            # (Dec 8: 32 min without a Found line while compliance
            # probing starved the walk).
            $scanStartedAt = Get-Date
            Write-Log "Scan: walking watch folders for eligible files..."
            $batch = @(Get-EligibleFiles -State $state -ProcessedKeys $processedKeys -FlaggedKeys $flaggedKeys -RetryCounts $retryCounts -PendingKeys $pendingKeys)
            $scanSeconds = ((Get-Date) - $scanStartedAt).TotalSeconds
            if ($batch.Count -gt 0) {
                Write-Log ("Found {0} file(s) to process." -f $batch.Count)
                $didWork = $true
                $script:QueueSnapshotBatchStartedAt = (Get-Date).ToUniversalTime().ToString("o")
                $script:QueueSnapshotEntries = @(New-QueueSnapshotEntries -Batch $batch -State $state)
                Write-QueueSnapshot -Entries $script:QueueSnapshotEntries -BatchStartedAt $script:QueueSnapshotBatchStartedAt
                $batchCounts = @{ Placed = 0; Converted = 0; Skipped = 0; Flagged = 0; Failed = 0; Pending = 0; Stale = 0 }
                # Live queue (10.4.0): the batch is a queue, not a
                # fixed list. Join scans (encode poll + between
                # files) append arrivals; the queue re-sorts under
                # the priority rules after each file. The current
                # encode is never preempted.
                $queue = [System.Collections.ArrayList]@($batch)
                $batchTotal = $batch.Count
                $script:PendingJoins = @()
                $script:LastJoinScanUtc = (Get-Date).ToUniversalTime()
                $script:LastFullJoinWalkUtc = (Get-Date).ToUniversalTime()
                while ($queue.Count -gt 0) {
                    $candidate = $queue[0]
                    $queue.RemoveAt(0)
                    $script:JoinContext = @{
                        State = $state
                        ProcessedKeys = $processedKeys
                        FlaggedKeys = $flaggedKeys
                        RetryCounts = $retryCounts
                        PendingKeys = $pendingKeys
                        QueuedPaths = @(@($queue | ForEach-Object { [string]$_.File.FullName }) + @([string]$candidate.File.FullName))
                    }
                    Wait-WhilePaused -Context "next file"
                    Set-QueueSnapshotStatus -Path $candidate.File.FullName -Status "Encoding"
                    $result = Process-File -State $state -Candidate $candidate
                    # 10.5.0: the file's chain has settled
                    # (placed, failed, skipped, or held) - only
                    # now may the progress file read Idle.
                    Clear-EncodingProgress
                    $script:CurrentEncodePath = ""
                    $script:CurrentEncodeStartedAt = ""
                    switch ($result) {
                        # A placement IS a conversion (encoded, then
                        # placed): count it in both, so the batch
                        # line never reads "9 placed, 0 converted".
                        "Placed"    { $batchCounts.Placed++; $batchCounts.Converted++ }
                        "Converted" { $batchCounts.Converted++ }
                        "Skipped"   { $batchCounts.Skipped++ }
                        "Flagged"   { $batchCounts.Flagged++ }
                        "Pending"   { $batchCounts.Pending++ }
                        "Stale"     { $batchCounts.Stale++ }
                        default     { $batchCounts.Failed++ }
                    }
                    Set-QueueSnapshotStatus -Path $candidate.File.FullName -Status "Done"
                    # A skip (or a stale file) is not real work - it
                    # must not re-arm the idle alert. Only a convert,
                    # replace, flag, failure, or error counts; a
                    # pending decision is not real work either.
                    if ($result -notin @("Skipped", "Stale", "Pending")) {
                        $batchHadRealWork = $true
                    }
                    if ($result -in @("Converted", "Placed", "Failed", "Error")) {
                        Save-State -State $state
                    }
                    # Prompt replace: run the replace pass right after
                    # a placement so a gate-passed original deletes
                    # seconds after its placement instead of waiting
                    # for the whole encode batch to drain. The
                    # placement's unmonitor already ran inside
                    # Process-File, so the pass sees it eligible. Own
                    # try/catch: a replace failure must never break the
                    # batch. The loop-top pass still runs for anything
                    # this one leaves behind.
                    if ($result -eq "Placed") {
                        try {
                            if (Process-PendingReplaces -State $state) { Save-State -State $state }
                        } catch {
                            Write-Log "Prompt replace pass failed: $_" "ERROR"
                        }
                    }
                    # Hourly heartbeat so the log shows the script is alive,
                    # even during a long batch.
                    if (((Get-Date) - $lastHeartbeat).TotalHours -ge 1) {
                        $pendingUnmonitors = @($state.Placements | Where-Object { $_.UnmonitorStatus -in @("Pending", "Failed") }).Count
                        $pendingReplaces = @($state.Placements | Where-Object { $_.UnmonitorStatus -eq "Done" -and ([string](Get-PlacementField -Placement $_ -Name 'ReplaceStatus' -Default 'Pending')) -in @("Pending", "Blocked", "Failed", "Deleted") }).Count
                        Write-Log ("Heartbeat: running. Mode={0}. Processed total={1}. Flagged total={2}. Placements={3} ({4} awaiting unmonitor, {5} awaiting replace)." -f $Mode, $state.Processed.Count, $state.Flagged.Count, @($state.Placements).Count, $pendingUnmonitors, $pendingReplaces)
                        $lastHeartbeat = Get-Date
                    }
                    # If an untagged file is waiting on the user, open the
                    # prompt window now (a no-op if one is already
                    # open). The encoder does not wait for it.
                    Start-ReTagHelperIfNeeded -State $state
                    # Scan during processing (10.4.0): refresh the
                    # key sets from the post-file state, merge any
                    # compliance requeues, join new arrivals, and
                    # re-sort the remaining queue under the
                    # priority rules.
                    try {
                        $processedKeys = Get-StateKeySet -Entries $state.Processed
                        $flaggedKeys = Get-StateKeySet -Entries $state.Flagged
                        $retryCounts = Get-RetryCounts -Entries $state.Retries
                        $pendingKeys = Get-PendingReTagKeys
                        $pendingCount = $pendingKeys.Count
                        $script:JoinContext = @{
                            State = $state
                            ProcessedKeys = $processedKeys
                            FlaggedKeys = $flaggedKeys
                            RetryCounts = $retryCounts
                            PendingKeys = $pendingKeys
                            QueuedPaths = @($queue | ForEach-Object { [string]$_.File.FullName })
                        }
                        if ((Merge-RequeueRequests -State $state) -gt 0) {
                            Save-State -State $state
                            $processedKeys = Get-StateKeySet -Entries $state.Processed
                            $retryCounts = Get-RetryCounts -Entries $state.Retries
                            $script:JoinContext.ProcessedKeys = $processedKeys
                            $script:JoinContext.RetryCounts = $retryCounts
                        }
                        [void](Invoke-JoinScan -Reason "between files")
                        if (@($script:PendingJoins).Count -gt 0) {
                            # Drain-time trust re-check (10.12.0): a
                            # placement recorded after a join was
                            # discovered still never enters the queue
                            # (the snapshot rebuild below drops it too).
                            $script:PendingJoins = @($script:PendingJoins | Where-Object { -not (Test-TrustedOutputExcluded -State $state -File $_.File) })
                        }
                        if (@($script:PendingJoins).Count -gt 0) {
                            $batchTotal += @($script:PendingJoins).Count
                            $merged = @(@($queue) + @($script:PendingJoins))
                            $script:PendingJoins = @()
                            $queue = [System.Collections.ArrayList]@(Sort-QueueByRecentPriority -Candidates $merged)
                            $script:QueueSnapshotEntries = @(New-QueueSnapshotEntries -Batch @($queue) -State $state)
                            Write-QueueSnapshot -Entries $script:QueueSnapshotEntries -BatchStartedAt $script:QueueSnapshotBatchStartedAt
                        }
                    } catch {
                        Write-Log "Join scan (between files) failed: $_" "WARN"
                    }
                }
                $script:JoinContext = $null
                $script:PendingJoins = @()
                Save-State -State $state
                Write-Log ("Batch complete: {0} file(s) - {2} converted, {1} placed, {3} skipped, {4} flagged, {5} failed/error, {6} pending decision, {7} stale." -f $batchTotal, $batchCounts.Placed, $batchCounts.Converted, $batchCounts.Skipped, $batchCounts.Flagged, $batchCounts.Failed, $batchCounts.Pending, $batchCounts.Stale)
                $script:QueueSnapshotEntries = @()
                Write-QueueSnapshot -Entries @() -BatchStartedAt $script:QueueSnapshotBatchStartedAt
                # One flag email for the whole batch (the flags
                # themselves are already durable in state/log). The
                # toggle gate lives in Send-FlagDigest. Flags also
                # keep riding the daily Needs Attention digest.
                if (@($script:BatchFlags).Count -gt 0) {
                    try {
                        if (Send-FlagDigest -Flags $script:BatchFlags) {
                            Write-Log ("Flag alert sent ({0} file(s))." -f @($script:BatchFlags).Count)
                        }
                    } catch {
                        Write-Log "Flag alert failed: $_" "ERROR"
                    }
                    $script:BatchFlags = @()
                }
                # Re-tag alert for files that joined the pending list
                # during this batch (the prompt-spawn alert covers the
                # first files; this coalesces the rest, mirroring the
                # flag alert above).
                try {
                    $null = Invoke-RetagAlertCheck -State $state
                } catch {
                    Write-Log "Re-tag alert check failed: $_" "WARN"
                }
            } else {
                $batchWasEmpty = $true
                # Per-scan heartbeat (10.8.0): one line per idle
                # scan cycle with the walk duration and queue
                # state. A scan that never completes leaves its
                # "Scan: walking..." line unmatched - the stall
                # names itself.
                Write-Log ("Scan heartbeat: scan complete in {0:N1}s - 0 eligible file(s), queue empty. Processed total={1}. Flagged total={2}. Placements={3}." -f $scanSeconds, $state.Processed.Count, $state.Flagged.Count, @($state.Placements).Count)
                # Keep the snapshot fresh while idle, so the app
                # can tell "queue empty" from "encoder gone".
                # Decision-recorded files excluded from this scan
                # (locked, still settling) still count as queued
                # (10.3.0) - an empty batch does not hide them.
                $script:QueueSnapshotEntries = @(New-QueueSnapshotEntries -Batch @() -State $state)
                Write-QueueSnapshot -Entries $script:QueueSnapshotEntries
                # Hourly heartbeat so the log shows the script is alive.
                if (((Get-Date) - $lastHeartbeat).TotalHours -ge 1) {
                    $pendingUnmonitors = @($state.Placements | Where-Object { $_.UnmonitorStatus -in @("Pending", "Failed") }).Count
                    $pendingReplaces = @($state.Placements | Where-Object { $_.UnmonitorStatus -eq "Done" -and ([string](Get-PlacementField -Placement $_ -Name 'ReplaceStatus' -Default 'Pending')) -in @("Pending", "Blocked", "Failed", "Deleted") }).Count
                    Write-Log ("Heartbeat: running. Mode={0}. Processed total={1}. Flagged total={2}. Placements={3} ({4} awaiting unmonitor, {5} awaiting replace)." -f $Mode, $state.Processed.Count, $state.Flagged.Count, @($state.Placements).Count, $pendingUnmonitors, $pendingReplaces)
                    $lastHeartbeat = Get-Date
                }
            }
        } catch {
            Write-Log "Loop iteration failed: $_" "ERROR"
        }
        # Re-tag prompt window. Its own try/catch so a failure here
        # can never break the loop. Runs every iteration so a pending
        # file found on an empty scan still opens the prompt.
        try {
            Start-ReTagHelperIfNeeded -State $state
            # 24h re-alerts and alert-record pruning run every
            # iteration, even while the prompt window is already
            # open.
            if ($null -ne $state) { $null = Invoke-RetagAlertCheck -State $state }
        } catch {
            Write-Log "Re-tag prompt check failed: $_" "ERROR"
        }
        # Daily 6:30am compliant-skips digest (off by default - the
        # notification policy keeps only error emails, immediate
        # alerts, and the Needs Attention digest). The day is still
        # stamped and the skip list cleared when off, so turning it
        # back on later does not dump months of history. Its own
        # try/catch so a digest failure can never break the loop.
        try {
            if ($null -ne $state) {
                $now = Get-Date
                $digestTime = Get-Date -Hour $DigestHour -Minute $DigestMinute -Second 0
                $today = $now.ToString("yyyy-MM-dd")
                if ($now -ge $digestTime -and $state.LastDigestDate -ne $today) {
                    if ($NotifyCompliantDigest -and @($state.CompliantSkips).Count -gt 0) {
                        if (Send-CompliantDigest -State $state) {
                            Write-Log ("Compliant-skips digest sent for {0}." -f $today)
                        }
                    }
                    $state.LastDigestDate = $today
                    $state.CompliantSkips = @()
                    Save-State -State $state
                }
            }
        } catch {
            Write-Log "Daily digest check failed: $_" "ERROR"
        }
        # Daily 7:00am status report (off by default - counts go
        # quiet under the notification policy). The day is still
        # stamped when off so the report window stays sane if it is
        # turned back on. Its own try/catch so a status failure can
        # never break the loop.
        try {
            if ($null -ne $state) {
                $now = Get-Date
                $statusTime = Get-Date -Hour $StatusHour -Minute $StatusMinute -Second 0
                $today = $now.ToString("yyyy-MM-dd")
                $sentToday = $false
                if (-not [string]::IsNullOrWhiteSpace($state.LastStatusSent)) {
                    try { $sentToday = ([datetime]$state.LastStatusSent).ToString("yyyy-MM-dd") -eq $today } catch { }
                }
                if ($now -ge $statusTime -and -not $sentToday) {
                    if ($NotifyDailyStatus) {
                        if (Send-DailyStatus -State $state) {
                            Write-Log ("Daily status sent for {0}." -f $today)
                        }
                    }
                    $state.LastStatusSent = $now.ToString("o")
                    Save-State -State $state
                }
            }
        } catch {
            Write-Log "Daily status check failed: $_" "ERROR"
        }
        # Daily 06:15 Needs Attention digest: one email listing
        # everything that would appear in v10's Needs Attention
        # panel. Sent on the first loop at or after 06:15, once a
        # day; when nothing needs attention no email sends, but the
        # day is still stamped (it is a daily window, not an immediate
        # alert - error emails cover immediacy). Its own try/catch so
        # a digest failure can never break the loop.
        try {
            if ($null -ne $state) {
                $now = Get-Date
                $attentionTime = Get-Date -Hour $AttentionHour -Minute $AttentionMinute -Second 0
                $today = $now.ToString("yyyy-MM-dd")
                $sentToday = $false
                if (-not [string]::IsNullOrWhiteSpace($state.LastAttentionSent)) {
                    try { $sentToday = ([datetime]$state.LastAttentionSent).ToString("yyyy-MM-dd") -eq $today } catch { }
                }
                if ($now -ge $attentionTime -and -not $sentToday) {
                    if ($NotifyNeedsAttentionDigest) {
                        if (Send-NeedsAttentionDigest -State $state -Now $now) {
                            Write-Log ("Needs Attention digest sent for {0}." -f $today)
                        } else {
                            Write-Log ("Needs Attention digest for {0}: nothing needs attention - no email sent." -f $today)
                        }
                    }
                    $state.LastAttentionSent = $now.ToString("o")
                    Save-State -State $state
                }
            }
        } catch {
            Write-Log "Needs Attention digest check failed: $_" "ERROR"
        }
        # Idle alert: when a batch finishes and the next scan finds
        # nothing left, email once. $hadWork is true while real work
        # is running; the first empty scan after work flips it back
        # and sends the alert. Later empty scans do not send again
        # until new real work arrives and completes. A skip-only batch
        # does not set $hadWork - one imported file must not re-arm
        # the alert. $batchWasEmpty (not $didWork) is the guard - a
        # scan that threw must not look like an empty queue.
        # Its own try/catch so an email failure can never break the loop.
        try {
            if ($null -ne $state) {
                if ($batchHadRealWork) {
                    $hadWork = $true
                } elseif ($batchWasEmpty -and $hadWork -and $pendingCount -eq 0) {
                    # Files waiting on the user's Y/A/N/Q are not an empty
                    # queue - no idle email until he has answered them.
                    if (Send-IdleNotification -State $state) {
                        Write-Log "Idle alert sent - queue is empty."
                    }
                    $hadWork = $false
                }
            }
        } catch {
            Write-Log "Idle alert check failed: $_" "ERROR"
        }
        # Only wait when there was nothing to do - after a batch, loop
        # straight back and scan again so a backlog clears instead of
        # idling between files. A thrown error still waits, so a
        # broken loop cannot spin hot.
        if (-not $didWork) {
            Start-Sleep -Seconds $LoopIntervalSeconds
        }
    }
} finally {
    if ($null -ne $mutex) {
        try { $mutex.ReleaseMutex() } catch { }
        $mutex.Dispose()
    }
}
