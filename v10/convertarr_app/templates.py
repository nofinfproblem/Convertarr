"""Server-rendered pages matching the Dec 6 mockup structure and styling."""
from __future__ import annotations

import html
from datetime import datetime
from pathlib import Path

from .compliance import CHECKS
from .config_store import DEFAULTS
from .state_reader import fmt_mb

VERSION = "10.12.1"


def esc(v) -> str:
    return html.escape(str(v if v is not None else ""), quote=True)


def initials(name: str) -> str:
    # Letters only, matching the live JS renderer: "(2027)" and
    # "S01E01" contribute S, not "(" or "S" from digits — "Recap
    # (2027) - S01E01" renders "RS" on both surfaces.
    words = [w for w in Path(str(name)).stem.replace("-", " ").replace("_", " ").split() if w]
    letters = []
    for w in words:
        alpha = next((c for c in w if c.isalpha()), "")
        if alpha:
            letters.append(alpha.upper())
        if len(letters) == 2:
            break
    return "".join(letters) or "CV"


def thumb_html(item: dict, posters: bool = True) -> str:
    kind = str(item.get("arr_kind") or item.get("kind") or "")
    raw_id = item.get("series_id") or item.get("movie_id")
    label = initials(item.get("name") or item.get("path") or item.get("title") or "")
    try:
        item_id = int(raw_id) if raw_id not in (None, "") else None
    except (TypeError, ValueError):
        item_id = None
    # Posters render on the Dashboard surfaces (Now Encoding, Needs
    # Attention, Up Next, Recently Converted). Queue / History stays
    # initials/text (Dec 2026): callers there pass posters=False.
    if posters and kind.lower() in ("sonarr", "radarr") and item_id:
        return (f'<div class="thumb"><img src="/poster/{esc(kind.lower())}/{item_id}" '
                f'alt="" loading="lazy" onerror="this.parentNode.textContent=\'{esc(label)}\'"></div>')
    return f'<div class="thumb">{esc(label)}</div>'


def shell(title: str, body: str, *, active: str, status: dict, appearance: dict,
          flash: str = "", flash_err: bool = False, csrf: str = "",
          user: dict | None = None) -> str:
    counts = status.get("counts") or {}
    pill = status.get("pill", "Idle")
    pill_cls = {"Encoding": "green", "Paused": "amber", "Stopped": "red"}.get(pill, "grey")
    font_cls = ""
    if appearance.get("opendyslexic"):
        font_cls = "dyslexic"
    elif appearance.get("font") == "Segoe UI":
        font_cls = "font-segoe"
    elif appearance.get("font") == "Verdana":
        font_cls = "font-verdana"
    readonly = bool(user and user.get("role") == "readonly")
    user_badge = ""
    if user:
        user_badge = (f'<span class="meta">{esc(user.get("username") or "")}</span>'
                      + (' <span class="tag amber">Demo Mode — view only</span>' if readonly else ""))
    enc = status.get("encoder") or {}
    pause_form = ""
    if readonly:
        pause_form = ""  # viewers watch the pill; only the admin drives it
    elif enc.get("paused"):
        pause_form = (f'<form method="post" action="/encoder/resume" style="display:inline">'
                      f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
                      f'<button class="btn sm primary" type="submit">Resume</button></form>')
    elif enc.get("running"):
        pause_form = (f'<form method="post" action="/encoder/pause" style="display:inline">'
                      f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
                      f'<button class="btn sm" type="submit">Pause</button></form>')
    else:
        pause_form = (f'<form method="post" action="/encoder/start" style="display:inline">'
                      f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
                      f'<button class="btn sm primary" type="submit">Start encoder</button></form>')
    setup_done = bool(status.get("setup_completed"))
    nav = [
        ("dashboard", "/", "Dashboard", ""),
        ("attention", "/attention", "Needs Attention",
         f'<span class="badge" id="attention-badge">{counts.get("needs_attention", 0)}</span>' if counts.get("needs_attention") else '<span class="badge" id="attention-badge" style="display:none">0</span>'),
        ("audit", "/audit", "Arr Audit", ""),
        ("queue", "/queue", "Queue / History", ""),
        ("logs", "/logs", "Logs", ""),
        ("config", "/config", "Config", ""),
    ]
    if not setup_done and not readonly:
        nav.append(("setup", "/setup", "First-Run Setup", ""))
    nav_html = "".join(
        f'<a href="{href}" class="{"active" if key == active else ""}">{label}{badge}</a>'
        for key, href, label, badge in nav)
    flash_html = f'<div class="flash{" err" if flash_err else ""}">{esc(flash)}</div>' if flash else ""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)} — Convertarr</title><link rel="icon" href="/static/convertarr.ico"><link rel="apple-touch-icon" href="/static/apple-touch-icon.png"><link rel="manifest" href="/static/manifest.webmanifest"><meta name="theme-color" content="#2a1e4d"><meta name="mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-title" content="Convertarr">
<link rel="stylesheet" href="/static/app.css?v=20261209a">
<link rel="icon" href="/static/convertarr.png">
</head>
<body class="{font_cls}">
<div id="app">
<header class="topbar">
  <button class="icon-btn hamb" id="sidebar-toggle" type="button" aria-label="Open navigation" aria-expanded="false" aria-controls="app-sidebar"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><line x1="3" y1="6" x2="21" y2="6"/><line x1="3" y1="12" x2="21" y2="12"/><line x1="3" y1="18" x2="21" y2="18"/></svg></button>
  <a class="brand" href="/"><img src="/static/convertarr.png" alt="" width="26" height="26" style="vertical-align:-6px;margin-right:8px;border-radius:6px"><span class="name">Convert<span>arr</span></span></a>
  <span class="pill {pill_cls}" id="status-pill"><span class="dot"></span>{esc(pill)}</span>
  {pause_form}
  <div class="spacer"></div>
  {user_badge}
  <form method="post" action="/logout" style="display:inline">
    <input type="hidden" name="csrf" value="{esc(csrf)}">
    <button class="btn sm ghost" type="submit">Sign out</button>
  </form>
</header>
<div class="sidebar-scrim" id="sidebar-scrim"></div>
<aside class="sidebar" id="app-sidebar">
  <div class="side-sub">Version {VERSION}<br>{counts.get('placements', 0)} placements · {counts.get('processed', 0)} processed</div>
  <nav class="nav">{nav_html}
  </nav>
</aside>
<main class="center">
{flash_html}
{body}
</main>
</div>
<script src="/static/app.js?v=20261209a"></script>
</body></html>"""


def login_page(error: str = "", setup: bool = False,
               demo_enabled: bool = True, notice: str = "") -> str:
    err = f'<div class="login-err" style="display:block">{esc(error)}</div>' if error else ""
    note = (f'<div class="login-err" style="display:block;background:var(--green-dim);'
            f'border-color:#166534;color:#bbf7d0">{esc(notice)}</div>' if notice else "")
    # Patch 8 (Dec 2026): the old always-required paragraph is
    # gone. In its place, while Demo account creation is on:
    # "Create a Demo account." Production turns the Security
    # toggle off and this link (and its endpoint) goes away.
    demo_link = ("" if setup or not demo_enabled else
                 '<p style="text-align:center"><a href="/demo">Create a Demo account</a></p>')
    heading = "Create your admin account" if setup else "Sign in to continue"
    button = "Create account and continue" if setup else "Sign in"
    action = "/setup" if setup else "/login"
    remember = "" if setup else (
        '<label style="display:flex;gap:8px;align-items:center;font-weight:600">'
        '<input type="checkbox" name="remember" value="1" style="width:auto"> Remember Me</label>')
    confirm = ('<label>Confirm password</label><input type="password" name="confirm" autocomplete="new-password" required>'
               if setup else "")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Convertarr — Sign in</title><link rel="icon" href="/static/convertarr.ico"><link rel="apple-touch-icon" href="/static/apple-touch-icon.png"><link rel="manifest" href="/static/manifest.webmanifest"><meta name="theme-color" content="#2a1e4d"><meta name="mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-title" content="Convertarr"><link rel="stylesheet" href="/static/app.css?v=20261209a">
<link rel="icon" href="/static/convertarr.png"></head>
<body><div id="loginScreen"><div class="login-card">
<div class="brand"><img src="/static/convertarr.png" alt="" width="34" height="34" style="vertical-align:-9px;margin-right:10px;border-radius:8px"><span class="name" style="font-size:22px;font-weight:800">Convert<span style="color:var(--violet2)">arr</span></span></div>
<h1>{heading}</h1>
{err}
{note}
<form method="post" action="{action}">
<label>Username</label><input type="text" name="username" autocomplete="username" required>
<label>Password</label><input type="password" name="password" autocomplete="{'new-password' if setup else 'current-password'}" required>
{confirm}
{remember}
<button class="btn primary" type="submit">{button}</button>
</form>
{'' if setup else '<p style="text-align:center"><a href="/forgot">Forgot your password?</a></p>'}
{demo_link}
</div></div></body></html>"""


def _login_shell(title: str, inner: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Convertarr — {esc(title)}</title><link rel="icon" href="/static/convertarr.ico"><link rel="apple-touch-icon" href="/static/apple-touch-icon.png"><link rel="manifest" href="/static/manifest.webmanifest"><meta name="theme-color" content="#2a1e4d"><link rel="stylesheet" href="/static/app.css?v=20261209a">
<link rel="icon" href="/static/convertarr.png"></head>
<body><div id="loginScreen"><div class="login-card">
<div class="brand"><img src="/static/convertarr.png" alt="" width="34" height="34" style="vertical-align:-9px;margin-right:10px;border-radius:8px"><span class="name" style="font-size:22px;font-weight:800">Convert<span style="color:var(--violet2)">arr</span></span></div>
{inner}
</div></div></body></html>"""


def demo_create_page(error: str = "") -> str:
    """Create a Demo account (Patch 8): invite-code gated,
    read-only. The account it mints is a Demo Mode viewer —
    same server-side view-only enforcement as admin-provisioned
    viewers; it can never become an admin."""
    err = f'<div class="login-err" style="display:block">{esc(error)}</div>' if error else ""
    inner = f"""
<h1>Create a Demo account</h1>
{err}
<p>A Demo account can sign in and view Convertarr live — Dashboard, Queue, History, Logs, Needs Attention, Compliance reports — and change nothing. You need the invite code the admin sent you.</p>
<form method="post" action="/demo/create">
<label>Invite code</label><input type="text" name="invite_code" autocomplete="one-time-code" required>
<label>Choose a username</label><input type="text" name="username" autocomplete="username" required>
<label>Choose a password</label><input type="password" name="password" autocomplete="new-password" required>
<label>Confirm password</label><input type="password" name="confirm_password" autocomplete="new-password" required>
<button class="btn primary" type="submit">Create Demo account</button>
</form>
<p style="text-align:center"><a href="/login">Back to sign in</a></p>"""
    return _login_shell("Create a Demo account", inner)


def forgot_page(message: str = "") -> str:
    """Forgot your password? — one page, three honest paths.

    The page never confirms whether a username exists: the
    email request answers identically for admin, Demo Mode
    viewer, and unknown usernames.
    """
    note = f'<div class="login-err" style="display:block">{esc(message)}</div>' if message else ""
    inner = f"""
<h1>Forgot your password?</h1>
{note}
<p><strong>Demo Mode viewers:</strong> ask the admin to reset your password — it takes them a few seconds in Config → Security → Demo Mode. There is no self-service reset for viewer accounts, on purpose.</p>
<p><strong>Admin:</strong> two ways back in. (1) Email: if SMTP is configured in Config, request a single-use reset link below. (2) Recovery code: on the Convertarr PC, right-click the tray icon → <strong>Reset admin password</strong> — it shows a one-time code on that screen (expires in 15 minutes). Enter it below with a new password.</p>
<form method="post" action="/forgot/request">
<label>Username (for an emailed reset link)</label><input type="text" name="username" autocomplete="username">
<button class="btn primary" type="submit">Email me a reset link</button>
</form>
<hr>
<form method="post" action="/forgot/redeem">
<label>Admin username</label><input type="text" name="username" autocomplete="username">
<label>Recovery code from the tray menu</label><input type="text" name="code" autocomplete="one-time-code" placeholder="XXXX-XXXX-XXXX">
<label>New password</label><input type="password" name="new_password" autocomplete="new-password">
<label>Confirm new password</label><input type="password" name="confirm_password" autocomplete="new-password">
<button class="btn primary" type="submit">Reset password with recovery code</button>
</form>
<p style="text-align:center"><a href="/login">Back to sign in</a></p>
<div class="login-note">Recovery attempts are rate-limited and logged. A recovery code works once, expires in 15 minutes, and resetting signs out every session.</div>"""
    return _login_shell("Forgot your password?", inner)


def forgot_reset_page(token: str) -> str:
    inner = f"""
<h1>Set a new admin password</h1>
<p>This reset link works once and expires 30 minutes after it was sent.</p>
<form method="post" action="/forgot/reset">
<input type="hidden" name="token" value="{esc(token)}">
<label>New password</label><input type="password" name="new_password" autocomplete="new-password" required>
<label>Confirm new password</label><input type="password" name="confirm_password" autocomplete="new-password" required>
<button class="btn primary" type="submit">Set new password</button>
</form>
<p style="text-align:center"><a href="/login">Back to sign in</a></p>"""
    return _login_shell("Reset password", inner)


def _action_form(action: str, fields: dict, label: str, csrf: str, cls: str = "btn sm",
                 confirm: str = "") -> str:
    hidden = "".join(f'<input type="hidden" name="{esc(k)}" value="{esc(v)}">' for k, v in fields.items())
    confirm_attr = f' data-confirm="{esc(confirm)}"' if confirm else ""
    return (f'<form method="post" action="{esc(action)}" style="display:inline"{confirm_attr}>'
            f'<input type="hidden" name="csrf" value="{esc(csrf)}">{hidden}'
            f'<button class="{cls}" type="submit">{esc(label)}</button></form>')


def _requested_tag(item: dict) -> str:
    return ' <span class="tag violet">Requested</span>' if item.get("requested") else ""


def _quality_html(quality: str, source_quality: str = "") -> str:
    """Patch 15 (Dec 2026): Needs Attention rows show the
    file's video quality so a prompt can be judged without
    opening Sonarr/Radarr. `quality` is the encoder's probed
    label ("720p - 1280x720 - h264"); `source_quality` is the
    arr quality name when a placement recorded one. Both
    absent -> nothing renders (never a guess, never stale).
    """
    quality = str(quality or "").strip()
    source_quality = str(source_quality or "").strip()
    if not quality and not source_quality:
        return ""
    bits = []
    if quality:
        bits.append(f"Video: {esc(quality)}")
    if source_quality:
        bits.append(f"source quality {esc(source_quality)}")
    return f'<div class="meta">{" · ".join(bits)}</div>'


def attention_rows(data: dict, csrf: str, limit: int | None = None,
                   readonly: bool = False) -> str:
    rows = []

    def _check(value: str) -> str:
        if readonly:
            return ""
        return (f'<label><input type="checkbox" class="attn-check" '
                f'form="selected-form" name="selected" value="{esc(value)}"></label>')

    def _actions(inner: str) -> str:
        if readonly:
            return ('<div class="meta">Demo Mode — view only: decisions on this '
                    'file are admin-only.</div>')
        return f'<div class="row-actions">{inner}</div>'
    # Queue-blocked imports
    for b in data.get("queue_blocked") or []:
        rows.append(f"""<div class="row">{thumb_html(b)}<div class="row-main">
<div class="fname">{esc(b.get('title'))} <span class="tag amber">Import blocked</span>{_requested_tag(b)}</div>
<div class="meta">The download finished, but Sonarr cannot import it yet. {esc(b.get('message'))}<br>
Convertarr cannot import for Sonarr; a manual import in Sonarr (Activity → Queue → Manual Import) clears it. Blocked imports usually clear on their own once the mapping confirms.</div>
</div></div>""")
    # Compliance findings
    for f in data.get("compliance") or []:
        fid = str(f.get("id") or "")
        fix_kind = str(f.get("fix") or "ignore")
        fix_labels = {
            "requeue": "Re-queue for conversion",
            "subtitle-standardize": "Standardize to SRT",
            "remnant-delete": "Delete remnant",
        }
        fix_btn = ""
        if fix_kind in fix_labels:
            fix_btn = _action_form('/attention/compliance-fix', {'finding': fid},
                                   fix_labels[fix_kind], csrf, 'btn sm primary')
        rows.append(f"""<div class="row">{_check(f'compliance:{fid}')}<div class="thumb">CV</div><div class="row-main">
<div class="fname">{esc(f.get('title') or 'Compliance finding')} <span class="tag amber">Compliance</span></div>
<div class="meta">{esc(f.get('detail') or '')}</div>
{_actions(fix_btn + _action_form('/attention/compliance-ignore', {'finding': fid}, 'Ignore', csrf, 'btn sm') + '<a class="btn sm ghost" href="/config?section=Compliance">Open Compliance</a>')}
</div></div>""")
    # Language pendings
    for e in data.get("pending") or []:
        path = str(e.get("Path") or "")
        rows.append(f"""<div class="row">{_check(f'retag:{path}')}{thumb_html({**e, 'path': path})}<div class="row-main">
<div class="fname">{esc(Path(path).name)} <span class="tag red">No language tags found</span>{_requested_tag(e)}</div>
<div class="meta mono">{esc(path)}</div>
{_quality_html(e.get('Quality'))}
<div class="meta">Untagged audio is never assumed to be English — it waits for your decision. The queue is not blocked while it waits.</div>
{_actions(
    _action_form('/attention/retag', {'path': path, 'answer': 'Y'}, 'Tag and convert (Y)', csrf, 'btn sm primary')
    + _action_form('/attention/retag', {'path': path, 'answer': 'A'}, 'Tag all as English', csrf, 'btn sm', 'Record a yes for every file in the current pending batch? Each file is still logged individually.')
    + _action_form('/attention/retag', {'path': path, 'answer': 'N'}, 'Skip & Ignore (N)', csrf, 'btn sm danger')
    + _action_form('/attention/retag', {'path': path, 'answer': 'Q'}, 'Ignore Until Next Scan (Q)', csrf, 'btn sm ghost'))}
</div></div>""")
    # Flagged (tagged foreign etc.)
    for f in data.get("flagged") or []:
        path = str(f.get("Path") or "")
        reason_text = str(f.get('Reason') or 'Flagged by the encoder.')
        if "stalled twice" in reason_text.lower():
            # Patch 12: the stall watchdog flagged this file
            # suspect-corrupt after two hung encodes. the user's
            # calls: retry it fresh, or leave it alone forever.
            rows.append(f"""<div class="row">{_check(f'flagged:{path}')}{thumb_html({**f, 'path': path})}<div class="row-main">
<div class="fname">{esc(Path(path).name)} <span class="tag red">Encode stalled — file may be damaged</span>{_requested_tag(f)}</div>
<div class="meta mono">{esc(path)}</div>
{_quality_html(f.get('Quality'))}
<div class="meta">{esc(reason_text)}</div>
{_actions(_action_form('/attention/stall-retry', {'path': path}, 'Retry encode', csrf, 'btn sm primary') + _action_form('/attention/stall-ignore', {'path': path}, 'Skip & Ignore', csrf, 'btn sm danger') + '<span class="meta">Retry clears the flag and encodes fresh; Skip &amp; Ignore leaves the original untouched forever.</span>')}
</div></div>""")
            continue
        rows.append(f"""<div class="row">{_check(f'flagged:{path}')}{thumb_html({**f, 'path': path})}<div class="row-main">
<div class="fname">{esc(Path(path).name)} <span class="tag red">Flagged</span>{_requested_tag(f)}</div>
<div class="meta mono">{esc(path)}</div>
{_quality_html(f.get('Quality'))}
<div class="meta">{esc(reason_text)}</div>
{_actions(_action_form('/attention/flagged-convert', {'path': path}, 'Convert Anyway & Ignore on Future Scans', csrf, 'btn sm') + '<span class="meta">Leave flagged = do nothing; it stays here.</span>')}
</div></div>""")
    # Below-gate holds + Place-mode manual-cleanup placements
    for p in data.get("below_gate") or []:
        original = p["original_path"]
        if p.get("output_missing"):
            # Patch 6: re-converting pairs leave Needs Attention
            # entirely — no row here or on the Dashboard preview.
            # The Queue page lists them with their state instead.
            continue
        if p.get("manual_cleanup"):
            badge = '<span class="tag amber">Placed — cleanup manual</span>'
            reason = (f"Placed next to the original in Place mode ({fmt_mb(p.get('original_mb'))} → {fmt_mb(p.get('output_mb'))}). "
                      "Nothing was deleted or unmonitored automatically — cleanup is your call.")
        else:
            badge = '<span class="tag amber">Selected Quality Not Met</span>'
            reason = (f"Source quality: {esc(p.get('source_quality') or 'below cutoff')} — under the profile cutoff, so the gate stayed closed. "
                      f"Converted file is placed ({fmt_mb(p.get('original_mb'))} → {fmt_mb(p.get('output_mb'))}); the original was not deleted.")
        rows.append(f"""<div class="row">{_check(f'belowgate:{original}')}{thumb_html(p)}<div class="row-main">
<div class="fname">{esc(Path(original).name)} {badge}{_requested_tag(p)}</div>
<div class="meta">{reason}</div>
{_quality_html(p.get('quality'))}
<div class="meta mono">{esc(original)}</div>
{_actions(
    _action_form('/attention/belowgate-close', {'path': original}, 'Process Anyway (accept best-available)', csrf, 'btn sm primary', 'Verify the converted .mp4, delete the original, unmonitor, and rescan? The original is deleted only after the .mp4 verifies.')
    + _action_form('/attention/belowgate-ignore', {'path': original}, 'Skip & Ignore', csrf, 'btn sm')
    + _action_form('/attention/belowgate-ignore', {'path': original, 'until_next_scan': '1'}, 'Ignore Until Next Scan', csrf, 'btn sm ghost'))}
</div></div>""")
    # Replace blocked
    for r in data.get("replace_blocked") or []:
        rows.append(f"""<div class="row">{_check("replaceblocked:" + str(r['original_path']))}{thumb_html(r)}<div class="row-main">
<div class="fname">{esc(Path(r['original_path']).name)} <span class="tag red">Replace {esc(r['status'])}</span>{_requested_tag(r)}</div>
<div class="meta">{esc(r.get('error') or 'The original could not be replaced; it was kept. The converted file is placed and safe.')}</div>
{_quality_html(r.get('quality'), r.get('source_quality'))}
<div class="meta mono">{esc(r['original_path'])}</div>
</div></div>""")
    if limit is not None:
        rows = rows[:limit]
    if not rows:
        return '<div class="row"><div class="row-main"><div class="fname">All clear</div><div class="meta">Nothing needs your call right now.</div></div></div>'
    return "".join(rows)


def _fmt_eta(seconds) -> str:
    try:
        total = int(seconds)
    except Exception:
        return "TBD"
    if total <= 0:
        return "TBD"
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _up_next_overflow_row(overflow: int) -> str:
    # Patch 7 amendment (Dec 2026): Up Next shows up to
    # 10 items; anything beyond is named, never silently dropped.
    if not overflow:
        return ""
    return (f'<div class="row"><div class="row-main"><div class="meta">'
            f'+{overflow} more queued</div></div></div>')


def _fmt_span(seconds) -> str:
    """Duration like the encoder's ETA format (app.js fmtEta):
    h:mm:ss or m:ss; None/<=0 -> "TBD" (Patch 10 timer)."""
    if seconds is None:
        return "TBD"
    try:
        total = int(round(float(seconds)))
    except Exception:
        return "TBD"
    if total <= 0:
        return "TBD"
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _compliance_timer_text(comp: dict) -> str:
    """Elapsed + remaining for the progress bar (Patch 10): mirrors the encoder — remaining is "TBD" until a
    rate is estimable, then counts down; elapsed always counts
    up, including for indeterminate checks."""
    elapsed = comp.get("elapsed_seconds")
    elapsed_text = _fmt_span(elapsed) if elapsed else "0:00"
    return f"elapsed {elapsed_text} · remaining {_fmt_span(comp.get('eta_seconds'))}"


def compliance_progress_card_html(compliance: dict | None) -> str:
    """Dashboard compliance progress bar (Patch 9).

    Sits between Now Encoding and Needs Attention. Visible only
    while a compliance check runs; names the check, shows its
    percent (or a named indeterminate state for checks without a
    countable total), and resets when the next check starts. The
    5s status poll keeps it live; data-check/data-sequence let
    the poll detect a check change and restart the bar.
    """
    comp = compliance or {}
    running = comp.get("running")
    if not running:
        return ('<div class="card" id="compliance-progress-card" '
                'data-check="" data-sequence="" style="display:none"></div>')
    title = str(comp.get("title") or running)
    n = comp.get("n")
    total_checks = comp.get("total_checks") or len(CHECKS)
    percent = comp.get("percent")
    indeterminate = bool(comp.get("indeterminate"))
    done = comp.get("done") or 0
    total = comp.get("total") or 0
    current = str(comp.get("current") or "")
    seq = comp.get("sequence") or ""
    run_all = bool(comp.get("run_all"))
    head = (f"Compliance check {n} of {total_checks} running" if run_all and n
            else "Compliance check running")
    if indeterminate:
        bar = '<div class="progress indeterminate"><div></div></div>'
        meta = (f"{esc(title)} — working… this check does not report a "
                "file total, so the bar runs until it finishes.")
        pct_text = "…"
    else:
        pct = float(percent or 0)
        bar = f'<div class="progress"><div style="width:{min(100.0, pct)}%"></div></div>'
        meta = (f"{esc(title)} — {done:,} / {total:,} checked"
                + (f" · {esc(current)}" if current else ""))
        pct_text = f"{pct:.0f}%"
    why = str(comp.get("why") or "")
    why_html = (f'<div class="meta" id="compliance-progress-why">Looking for: {esc(why)}</div>'
                if why else '<div class="meta" id="compliance-progress-why"></div>')
    paused_html = ('<div class="meta" id="compliance-progress-paused">Paused — the encoder '
                   'has priority right now; probing resumes when it is free.</div>'
                   if comp.get("paused") else
                   '<div class="meta" id="compliance-progress-paused"></div>')
    return f"""<div class="card" id="compliance-progress-card" data-check="{esc(running)}" data-sequence="{esc(seq)}">
<div class="card-head"><h3>{esc(head)}</h3><span class="pill green" id="compliance-progress-pct">{esc(pct_text)}</span></div>
<div class="card-body"><div class="fname" id="compliance-progress-title">{esc(title)}</div>
<div id="compliance-progress-bar">{bar}</div>
<div class="meta" id="compliance-progress-meta">{meta}<span class="eta" id="compliance-eta" style="float:right">{esc(_compliance_timer_text(comp))}</span></div>
{why_html}{paused_html}
<div class="meta">Checks run in the background — encoding continues. The bar resets for each check and disappears when the run finishes.</div></div></div>"""


def dashboard_page(status: dict, attention: dict, up_next: list, recent: list, csrf: str,
                   up_overflow: int = 0, readonly: bool = False) -> str:
    counts = status["counts"]
    now_enc = status.get("now_encoding")
    enc_paused = bool(now_enc and now_enc.get("paused")) or bool(status["encoder"].get("paused"))
    enc_phase = str((now_enc or {}).get("phase") or "")
    if now_enc:
        progress = now_enc.get("progress")
        eta = now_enc.get("eta_seconds")
        bar = (f'<div class="progress"><div style="width:{min(100, progress or 0)}%"></div></div>'
               if progress is not None else "")
        eta_text = "Paused" if enc_paused else (enc_phase if enc_phase else _fmt_eta(eta))
        # Patch 12: stale progress is said out loud, never
        # dressed up as a live percent/ETA loop (Dec 8 break:
        # 22.9% frozen, ETA bouncing 38:55 <-> 38:59).
        stale_seconds = now_enc.get("stale_seconds")
        stale_note = ""
        if now_enc.get("reporting_delayed") and not enc_paused and not enc_phase:
            # Patch 12: HandBrake is CPU-active but its output
            # is buffered — the encode is running, reporting
            # lags. Said plainly; never dressed as a stall.
            # Patch 14: the ETA keeps counting down (held
            # between samples) instead of flipping to TBD.
            stale_note = ('<div class="meta">Progress reporting delayed — '
                          'the encode is still running (HandBrake is active). '
                          'The percent will catch up.</div>')
            eta_text = _fmt_eta(eta)
        elif stale_seconds and not enc_paused and not enc_phase:
            stale_minutes = max(1, int(stale_seconds) // 60)
            stale_note = (f'<div class="meta">No progress reported for '
                          f'{stale_minutes}m — checking… The stall watchdog '
                          f'kills and retries a hung encode automatically.</div>')
            eta_text = "checking…"
        elif now_enc.get("percent_stalled") and not enc_paused and not enc_phase:
            # Patch 13: reporting is alive (fresh heartbeat)
            # but the percent has not advanced — HandBrake is
            # encoding; the percent updates as it reports.
            # Patch 14: the held ETA keeps counting down;
            # "encoding…" is the note, not a TBD flip.
            stale_note = ('<div class="meta">Encoding — the percent '
                          'updates as HandBrake reports.</div>')
            eta_text = _fmt_eta(eta)
        paused_note = (stale_note if stale_note else
                       '<div class="meta">Paused — the encode is suspended in place. '
                       'Resume continues it at this percent; nothing is lost.</div>'
                       if enc_paused else
                       '<div class="meta">Building file — the encode is done; '
                       'Convertarr is verifying and placing the new file. '
                       'The original is untouched until verification passes.</div>'
                       if enc_phase == "Building file" else
                       '<div class="meta">Encoder details and the exact HandBrake command live in Logs — this card stays glanceable.</div>')
        # Patch 15: a label ETA (Paused / Building file /
        # checking…) rides in data-label so the 1s ticker
        # holds it instead of overwriting it with TBD.
        eta_label = eta_text if eta_text in ("Paused", "Building file", "checking…") else ""
        enc_body = (f'<div class="row">{thumb_html(now_enc)}<div class="row-main">'
                    f'<div class="fname">{esc(now_enc["name"])}</div>'
                    f'<div class="meta">{"" if progress is None else f"{progress:.1f}% · "}{fmt_mb(now_enc.get("size_mb"))} · started {esc(now_enc.get("started_at"))}'
                    f'<span class="eta" id="eta-countdown" data-eta-seconds="{esc(eta if eta is not None else "")}" data-label="{esc(eta_label)}" style="float:right">{esc(eta_text)}</span></div>{bar}'
                    f'{paused_note}'
                    "</div></div>")
    elif enc_paused:
        enc_body = ('<div class="meta">Paused — the encoder is holding. '
                    'Resume to continue; queued files wait in Up Next.</div>')
    else:
        enc_body = ('<div class="meta">Nothing is encoding right now. '
                    + ("The encoder is running and watching for new files." if status["encoder"].get("running")
                       else "The encoder is stopped — start it from the header or the tray menu.")
                    + "</div>")
    up_rows = "".join(
        f'<div class="row">{thumb_html(u)}<div class="row-main"><div class="fname">{esc(u["name"])}{_requested_tag(u)}</div>'
        f'<div class="meta">{"Priority queue · " if u.get("priority") else "Standard queue · "}{"Decision recorded · queued · " if u.get("decided") else ""}{fmt_mb(u.get("size_mb"))}</div></div></div>'
        for u in up_next) or '<div class="row"><div class="row-main"><div class="meta">Queue is empty.</div></div></div>'
    recent_rows = "".join(
        f'<div class="row">{thumb_html(r)}<div class="row-main"><div class="fname">{esc(Path(r["path"]).name)}</div>'
        f'<div class="meta">{esc(r["outcome"])}{" · reclaimed " + fmt_mb(r["reclaimed_mb"]) if r.get("reclaimed_mb") else ""} · {esc(r["placed_at"][:16].replace("T", " "))}</div></div>'
        f'<span class="tag {"green" if r["outcome"] in ("Replaced", "Closed — original deleted") else "amber" if "hold" in r["outcome"] or "manual" in r["outcome"] or "missing" in r["outcome"] else "grey"}">{esc(r["outcome"])}</span></div>'
        for r in recent) or '<div class="row"><div class="row-main"><div class="meta">No conversions yet.</div></div></div>'
    # Patch 11: the header number is counted from the same
    # attention data the rows below render, so header and body
    # can never disagree (Dec 8: "172 files" over "All clear").
    attn_total = (len(attention.get("pending") or []) + len(attention.get("flagged") or [])
                  + len([p for p in (attention.get("below_gate") or [])
                         if not p.get("output_missing") and not p.get("original_replaced")])
                  + len(attention.get("replace_blocked") or [])
                  + len(attention.get("queue_blocked") or [])
                  + len(attention.get("compliance") or []))
    attn_card_cls = "card alert" if attn_total else "card allclear"
    return f"""
<section class="page"><h2>Dashboard</h2>
<div class="card"><div class="card-head"><h3>Now Encoding</h3><span class="pill {'amber' if enc_paused else 'green' if now_enc else 'grey'}" id="now-encoding-badge">{'Paused' if enc_paused else enc_phase if enc_phase else 'Encoding' if now_enc else 'Idle'}</span></div>
<div class="card-body" id="now-encoding-body">{enc_body}</div></div>
{compliance_progress_card_html(status.get("compliance"))}
<div class="{attn_card_cls}" id="attention-card"><div class="card-head"><h3>Needs Attention</h3><span class="tag red" id="attention-count">{attn_total} files</span>
<a class="btn sm" href="/attention" id="attention-review" style="margin-left:auto">Review all {attn_total}</a></div>
{attention_rows(attention, csrf, limit=3, readonly=readonly)}
<div class="card-body"><span class="meta">Showing up to 3. Every decision is per file, on its own row — bulk actions live on the full panel.</span></div></div>
<div class="grid2">
<div class="card" id="up-next-card"><div class="card-head"><h3>Up Next</h3></div><div id="up-next-body">{up_rows}{_up_next_overflow_row(up_overflow)}</div></div>
<div class="card"><div class="card-head"><h3>Recently Converted</h3></div>{recent_rows}</div>
</div></section>"""


def attention_page(data: dict, csrf: str, readonly: bool = False) -> str:
    below_all = data.get("below_gate") or []
    # Patch 6: re-converting pairs are gone from this panel
    # entirely — no rows, no counts segment (Queue page shows
    # them). Only actionable pairs count anywhere here.
    below_actionable = [p for p in below_all
                        if not p.get("output_missing") and not p.get("original_replaced")]
    total = (len(data.get("pending") or []) + len(data.get("flagged") or [])
             + len(below_actionable) + len(data.get("replace_blocked") or [])
             + len(data.get("queue_blocked") or []) + len(data.get("compliance") or []))
    language_count = len(data.get("pending") or [])
    # Rows carrying a checkbox — the Apply Selected Fixes count.
    selectable = (language_count + len(data.get("flagged") or [])
                  + len(below_actionable) + len(data.get("replace_blocked") or [])
                  + len(data.get("compliance") or []))
    counts_line = (f"{total} item(s) total · language {language_count} · flagged {len(data.get('flagged') or [])} "
                   f"· below-gate {len(below_actionable)} · replace {len(data.get('replace_blocked') or [])} "
                   f"· import-blocked {len(data.get('queue_blocked') or [])} · compliance {len(data.get('compliance') or [])}")
    # Patch 6: each bulk button renders only when its own count
    # is above zero; with no button to show there is no bulk bar.
    # Read-only viewers get the counts and no buttons at all.
    buttons = []
    if readonly:
        bulkbar = (f'<div class="card-body"><span class="meta">{counts_line}</span> '
                   '<span class="tag amber">Demo Mode — view only</span> '
                   '<span class="meta">You can review every row; decisions are admin-only.</span></div>')
        return f"""
<section class="page"><h2>Needs Attention</h2>
<p class="lede">One row per file, each with its own buttons — the gate decides per file, so the accept decision is per file too. Bulk buttons act on the whole panel and name their count, so the blast radius is visible before the click. “Ignore All” means manual intervention: you take those files by hand and Convertarr stops asking. Blocked downloads Sonarr cannot import yet surface here too, instead of hiding in Sonarr's queue. Tick rows and use Apply Selected Fixes to run each row's own fix — you confirm the per-file effects before anything executes.</p>
<div class="card" id="attention-main-card" data-total="{total}">{bulkbar}
{attention_rows(data, csrf, readonly=True)}
</div></section>"""
    if language_count:
        buttons.append(_action_form(
            '/attention/retag-all', {},
            f'Tag all as English ({language_count})', csrf, 'btn sm primary',
            f'Record a yes for all {language_count} file(s) waiting on a language '
            'decision? Each file is still logged individually, and untagged '
            'audio on future files still waits for your decision.'))
    if below_actionable:
        buttons.append(_action_form(
            '/attention/belowgate-close-all', {},
            f'Accept best-available: close all below-gate ({len(below_actionable)})',
            csrf, 'btn sm primary',
            'Close every below-gate pair? Each original is deleted only after its .mp4 verifies and the Emby in-use check passes.'))
        buttons.append(_action_form(
            '/attention/belowgate-preview', {}, 'Preview closes (dry run)', csrf, 'btn sm'))
    if selectable:
        buttons.append(f"""<form method="post" action="/attention/apply-selected" id="selected-form" style="display:inline">
<input type="hidden" name="csrf" value="{esc(csrf)}">
<button class="btn sm" id="apply-selected-btn" type="submit" disabled>Apply Selected Fixes (0)</button>
</form>""")
    if buttons:
        bulkbar = ('<div class="bulkbar">' + "\n".join(buttons)
                   + f'<span class="meta">{counts_line}</span></div>')
    else:
        bulkbar = f'<div class="card-body"><span class="meta">{counts_line}</span></div>'
    return f"""
<section class="page"><h2>Needs Attention</h2>
<p class="lede">One row per file, each with its own buttons — the gate decides per file, so the accept decision is per file too. Bulk buttons act on the whole panel and name their count, so the blast radius is visible before the click. “Ignore All” means manual intervention: you take those files by hand and Convertarr stops asking. Blocked downloads Sonarr cannot import yet surface here too, instead of hiding in Sonarr's queue. Tick rows and use Apply Selected Fixes to run each row's own fix — you confirm the per-file effects before anything executes.</p>
<div class="card" id="attention-main-card" data-total="{total}">{bulkbar}
{attention_rows(data, csrf)}
</div></section>"""


def selected_fixes_page(fixes: list[dict], selected: list[str], csrf: str) -> str:
    rows = "".join(
        f"""<tr><td>{esc(f['name'])}</td><td>{esc(f['effect'])}</td>
<td><span class="tag {'green' if f['actionable'] else 'grey'}">{'Will run' if f['actionable'] else 'Skipped'}</span></td></tr>"""
        for f in fixes) or '<tr><td colspan="3">Nothing selected.</td></tr>'
    hidden = "".join(f'<input type="hidden" name="selected" value="{esc(v)}">' for v in selected)
    actionable = sum(1 for f in fixes if f["actionable"])
    return f"""
<section class="page"><h2>Apply Selected Fixes</h2>
<p class="lede">Exactly what will happen, per file, before anything runs. Nothing has executed yet.</p>
<div class="card"><div class="card-body">
<table class="data"><thead><tr><th>File</th><th>Fix</th><th></th></tr></thead><tbody>{rows}</tbody></table>
{f'''<form method="post" action="/attention/apply-selected-execute" style="display:inline">
<input type="hidden" name="csrf" value="{esc(csrf)}">{hidden}
<button class="btn primary" type="submit">Apply {actionable} fix(es)</button>
</form>''' if actionable else '<p class="meta">Nothing here can run — every selected row is skipped above.</p>'}
<a class="btn ghost" href="/attention">Cancel — back to Needs Attention</a>
</div></div></section>"""


def audit_page(audit: dict, csrf: str) -> str:
    rows = []
    for item in audit.get("items") or []:
        rows.append(f"""<tr><td>{esc(item['title'])}</td><td>{esc(item['app'])}</td>
<td><span class="tag {'amber' if item['bucket'] == 'Expected hold' else 'red' if item['bucket'] == 'Unexplained' else 'grey'}">{esc(item['bucket'])}</span></td>
<td>{esc(item['why'])}</td></tr>""")
    table = ("".join(rows) or '<tr><td colspan="4">Audit clean: every downloaded movie/episode is unmonitored or accounted for.</td></tr>')
    return f"""
<section class="page"><h2>Arr Audit</h2>
<p class="lede">Movies and episodes that are downloaded but still monitored in Sonarr or Radarr — the daily cleanup check. Gate-passed items are auto-repaired by the audit itself; this panel is for your judgment on the rest. Downloads stuck before import surface in Needs Attention as import-blocked, where the manual-import guidance lives.</p>
<div class="card"><div class="card-head"><h3>Downloaded but still monitored</h3>
<span class="meta">{esc(audit.get('summary') or '')}</span></div>
<div class="card-body"><table class="data"><thead><tr><th>Title</th><th>App</th><th>Bucket</th><th>Why it is still monitored</th></tr></thead>
<tbody>{table}</tbody></table>
<p class="meta">Buckets: Expected hold = below-gate or ignore-convert placements kept on purpose (counted, not nagged) · Pending = flagged or awaiting your decision · Repair-ready = gate passed, the audit unmonitors it automatically · Dormant = series unmonitored, no re-download risk · Unexplained = drift for your eyes. If the audit cannot reach Sonarr or Radarr, it says so plainly instead of guessing.</p>
</div></div></section>"""


def compliance_section_html(results: dict, running: str | None, csrf: str,
                            progress: dict | None = None,
                            readonly: bool = False) -> str:
    """The Compliance suite body — rendered as a section inside Config.

    Patch 7: every engine is real. Cards render the stored result
    (summary + headline stats + open-finding count) and live
    progress while a check runs; the 5s status poll swaps this
    section in place when a run finishes.
    """
    progress = progress or {}
    cards = []
    for check in CHECKS:
        result = results.get(check["id"]) or {}
        is_running = running == check["id"]
        open_findings = len(result.get("findings") or [])
        if is_running:
            status = "Running…"
            done = progress.get("done") or 0
            total = progress.get("total") or 0
            pct = int(100 * done / total) if total else 0
            current = progress.get("current") or ""
            detail = (f"<div class='progress'><div style='width:{pct}%'></div></div>"
                      f"<p class='meta' data-compliance-progress='{esc(check['id'])}'>"
                      f"{done:,} / {total:,} checked"
                      + (f" · {esc(current)}" if current else "") + "</p>")
        elif result.get("status") == "error":
            status = "Error"
            detail = f"<p class='meta'>{esc(result.get('summary') or 'The check failed.')}</p>"
        elif result.get("ran_at"):
            status = "Findings" if open_findings else "Clean"
            stats = []
            for key, label in (("files_seen", "Files seen"), ("probed", "Probed"),
                               ("noncompliant", "Not compliant"), ("non_mp4_video", "Non-MP4 video"),
                               ("with_surround", "With surround"), ("aac_only", "AAC-only"),
                               ("non_srt", "Not SRT"), ("remnants", "Remnants"),
                               ("items", "Items"), ("sampled", "Sampled"),
                               ("flagged", "Flagged"), ("unreadable", "Unreadable")):
                if isinstance(result.get(key), int):
                    stats.append(f"<div class='stat'><div class='n'>{result[key]:,}</div><div class='l'>{label}</div></div>")
            stats.append(f"<div class='stat'><div class='n'>{open_findings}</div><div class='l'>Open findings</div></div>")
            stats.append(f"<div class='stat'><div class='n'>{esc(result.get('ran_at', ''))}</div><div class='l'>Last run</div></div>")
            detail = (f"<div class='grid3'>{''.join(stats)}</div>"
                      f"<p class='meta'>{esc(result.get('summary', ''))}</p>")
            if result.get("findings_capped"):
                detail += ("<p class='meta'>The finding list is capped for display — "
                           "fix or ignore rows and re-run to surface the rest.</p>")
            if check["id"] == "arr-audit":
                detail += '<a class="btn sm" href="/audit">Open Arr Audit panel</a>'
            if open_findings:
                detail += '<a class="btn sm" href="/attention">Review findings in Needs Attention</a>'
        else:
            status = "Ready"
            detail = ('<p class="meta">Not run yet. Checks run in the background and never block encoding.</p>'
                      if readonly else
                      '<p class="meta">Not run yet — press Run. Checks run in the background and never block encoding.</p>')
        label = "Running…" if is_running else "Run"
        run_btn = ("" if readonly else
                   _action_form("/compliance/run", {"check": check["id"]}, label, csrf, "btn sm primary"))
        cards.append(f"""<div class="card"><div class="card-head"><h3>{check['n']} · {esc(check['title'])}</h3>
<span class="tag {'green' if status == 'Clean' else 'amber' if status in ('Findings', 'Error') else 'grey'}">{esc(status)}</span>
<span class="meta">{esc(check['estimate'])}</span><span style="margin-left:auto">{run_btn}</span></div>
<div class="card-body"><p>{esc(check['desc'])}</p><p class="meta">Looking for: {esc(check.get('looking_for') or '')}</p>{detail}<p class="meta">Fix: {esc(check['fix'])}</p></div></div>""")
    run_all_label = "Running…" if running else "Run All"
    run_all_btn = ("" if readonly else _action_form(
        "/compliance/run", {"check": "run-all"}, run_all_label, csrf, "btn sm primary",
        "Run All runs all 8 checks in order. This may take up to a week or longer "
        "based on the size of the library. Encoding continues while they run. Continue?"))
    # Patch 9 (Dec 2026): bring First-Run Setup back to the
    # sidebar on demand. Completion hides it again.
    reset_setup_btn = ("" if readonly else _action_form(
        "/compliance/reset-setup", {}, "Re-run First-Run Setup", csrf, "btn sm",
        "Bring First-Run Setup back to the sidebar so you can re-run it? "
        "Completing setup hides it again. Check results and findings are not touched."))
    return f"""
<div id="compliance-section" data-running="{esc(running or '')}">
<p class="lede">A suite of library-standardization checks — each runs on its own, with its own report, fixes, and time estimate, or run them all together. Results stay until every finding is cleared or ignored; open findings also appear as rows in Needs Attention. Checks run in the background and never block the Dashboard.</p>
<div class="card"><div class="card-head"><h3>Run All {len(CHECKS)} checks</h3><span class="meta">Combined estimate: up to a week (dominated by the video scan)</span><span style="margin-left:auto">{run_all_btn}</span></div>
<div class="card-body"><p>Runs every check below in order and rolls the results into one standardization report. Individual checks are the everyday tool; Run All is the deep clean.</p>
<p class="meta">Before you start: this may take up to a week or longer based on the size of the library.</p>
<p class="meta">First-Run Setup lives here once it has run: <a href="/setup">open First-Run Setup</a> to re-run the setup checks any time. {reset_setup_btn}</p>
<p class="meta">Re-run First-Run Setup puts it back in the sidebar (for testing or a fresh walkthrough); completing setup hides it again. While any check runs, the Dashboard shows a live progress bar naming the check.</p></div></div>
{''.join(cards)}</div>"""


def queue_page(up_next: list, history: dict, csrf: str, snapshot: dict | None = None,
               reconverting: list | None = None, up_overflow: int = 0) -> str:
    if snapshot:
        # Patch 6: the header counts everything listed beneath
        # it (the Up Next rows, decision-recorded included).
        snapshot_line = (f"Queue snapshot {esc(snapshot.get('updated_local') or '')} "
                         f"· {len(up_next)} file(s)")
    else:
        snapshot_line = "Queue snapshot: none yet — the encoder writes queue.json at batch start."
    up_rows = "".join(
        f'<div class="row">{thumb_html(u, posters=False)}<div class="row-main"><div class="fname">{esc(u["name"])}{_requested_tag(u)}</div>'
        f'<div class="meta">{"Priority queue" if u.get("priority") else "Standard queue"}{" · Decision recorded — queued" if u.get("decided") else ""} · {fmt_mb(u.get("size_mb"))} · <span class="mono">{esc(u["path"])}</span></div></div></div>'
        for u in up_next) or '<div class="row"><div class="row-main"><div class="meta">Queue is empty.</div></div></div>'
    # Patch 6: re-converting files live here, not in Needs
    # Attention — queued until the encoder picks them up,
    # converting while the progress file names them; done files
    # drop off the list on their own.
    def _reconv_row(r):
        converting = r.get("state") == "converting"
        pct = r.get("progress")
        pct_text = f" · {pct:.1f}%" if pct is not None else ""
        return (
            f'<div class="row">{thumb_html(r, posters=False)}<div class="row-main">'
            f'<div class="fname">{esc(r["name"])} '
            f'<span class="tag {"green" if converting else "amber"}">'
            f'{"Converting" if converting else "Queued"}</span></div>'
            f'<div class="meta">Converted file missing — re-conversion '
            f'{"in progress" if converting else "queued"}{pct_text}'
            f' · <span class="mono">{esc(r["original_path"])}</span></div></div></div>')

    reconv_rows = "".join(_reconv_row(r) for r in (reconverting or []))
    reconv_card = ""
    if reconverting:
        reconv_card = (f'<div class="card"><div class="card-head"><h3>Re-converting</h3>'
                       f'<span class="meta">{len(reconverting)} file(s) whose converted '
                       f'output went missing (re-grabbed?) — Convertarr re-converts them '
                       f'on its own; no decision needed.</span></div>{reconv_rows}</div>')
    hist_rows = "".join(
        f"<tr><td>{esc(h['placed_at'][:16].replace('T', ' '))}</td><td>{esc(Path(h['path']).name)}</td>"
        f"<td>{esc(h['outcome'])}</td><td>{fmt_mb(h['reclaimed_mb']) if h.get('reclaimed_mb') else '—'}</td></tr>"
        for h in history["items"]) or '<tr><td colspan="4">No history yet.</td></tr>'
    return f"""
<section class="page"><h2>Queue / History</h2>
<p class="lede">What encodes next, and what Convertarr did while you were away — read from the existing ledger.</p>
<div class="grid3">
<div class="stat"><div class="n">{fmt_mb(history['reclaimed_mb'])}</div><div class="l">Reclaimed all time</div></div>
<div class="stat"><div class="n">{history['placements']}</div><div class="l">Placements</div></div>
<div class="stat"><div class="n">{history['processed']}</div><div class="l">Processed</div></div>
</div>
<div class="card" id="up-next-card"><div class="card-head"><h3>Up Next</h3><span class="meta"><span id="queue-snapshot-line">{snapshot_line}</span> · Recently-aired episodes encode ahead of movies and backfill; within each tier, oldest first.</span></div><div id="up-next-body">{up_rows}{_up_next_overflow_row(up_overflow)}</div></div>
{reconv_card}
<div class="card"><div class="card-head"><h3>Activity history</h3></div><div class="card-body">
<table class="data"><thead><tr><th>When</th><th>File</th><th>Result</th><th>Reclaimed</th></tr></thead><tbody>{hist_rows}</tbody></table>
</div></div></section>"""


def logs_page(log_lines: list[str], hb_lines: list[str], dry_run: str,
              app_lines: list[str] | None = None) -> str:
    return f"""
<section class="page"><h2>Logs</h2>
<p class="lede">The encoder's own words — including the details the Dashboard deliberately leaves out. A dry-run preview shows the exact options a file would use, without encoding anything.</p>
<div class="card"><div class="card-head"><h3>Encoder log</h3><span class="pill green"><span class="dot"></span>Live</span></div>
<div class="card-body"><pre class="log" id="log-encoder">{esc(chr(10).join(log_lines[-200:]))}</pre></div></div>
<div class="card"><div class="card-head"><h3>Convertarr app actions</h3><span class="meta">Decisions, closes, and fixes you made in this interface</span></div>
<div class="card-body"><pre class="log" id="log-actions">{esc(chr(10).join((app_lines or [])[-100:])) or 'No app actions recorded yet.'}</pre></div></div>
<div class="card"><div class="card-head"><h3>HandBrake (last run)</h3></div>
<div class="card-body"><pre class="log" id="log-handbrake">{esc(chr(10).join(hb_lines[-80:]))}</pre></div></div>
<div class="card"><div class="card-head"><h3>Dry-run preview</h3></div>
<div class="card-body"><pre class="log">{esc(dry_run)}</pre>
<p class="meta">Depth: Convert → Place → Unmonitor → Replace (gate permitting). No file is touched by a dry run.</p></div></div></section>"""


CONFIG_GROUPS = [
    ("General", ["Mode", "LoopIntervalSeconds", "StartupDriveWaitMinutes", "StabilityMinutes",
                 "LogMaxSizeMB", "BaselineLibraryOnFirstRun", "BaselineAgeDays"]),
    ("Library / Folders", ["WatchFolders", "OutputFolder", "LocalTempFolder", "MediaExtensions",
                           "LogFile", "StateFile", "HandBrakeLog", "IgnoreListFile"]),
    ("Conversion Profiles", ["VideoQuality", "VideoPreset", "VideoProfile", "AudioLanguage",
                             "SubtitleLanguage", "KeepSurroundTrack", "EnableDecodeCheck",
                             "DurationToleranceSeconds", "MinOutputSizeRatio", "MinOutputSizeMB",
                             "HandBrakeCLI", "FFprobe", "FFmpeg"]),
    ("Queue", ["RecentEpisodePriorityDays", "MaxRetries", "HandBrakeTimeoutHours"]),
    ("Quality Gate & Replace", ["EnableArrUnmonitor", "EnableReplaceDeletes",
                                "DeleteRetryIntervalMinutes", "DeleteRetryWindowHours",
                                "AllowDeleteWithoutEmbyCheck", "ArrApiTimeoutSeconds"]),
    ("Language", ["PendingReTagFile", "DeclinedReTagFile", "RetagDecisionsFile",
                  "ReTagHelperLock", "ReTagHelperScript", "PromptWindowEnabled"]),
    ("Notifications", ["SmtpServer", "SmtpPort", "SmtpUseSsl", "SmtpUser", "EmailFrom", "EmailTo",
                       "NotifyOnIdle", "NotifyNeedsAttentionDigest", "AttentionHour", "AttentionMinute",
                       "NotifyFlagImmediate", "NotifyRetagImmediate", "NotifyDailyStatus",
                       "NotifyCompliantDigest", "NotifyFlagDigest", "ArrAuditInDigest",
                       "DigestHour", "DigestMinute", "StatusHour", "StatusMinute"]),
    ("Connections", ["SonarrUrl", "RadarrUrl", "EmbyUrl", "SabnzbdUrl"]),
]

HELP = {
    "Mode": "Replace: Full automation. If Quality Gate and language tags are met, then original is deleted, and monitor flag is turned off. Place: New file is placed next to the original. Clean up would be manual. Convert only: Places the new file in a folder you select for later action you decide. Full manual mode.",
    "OutputFolder": "Where Convert only mode puts finished files. Created automatically if it doesn't exist yet. (Place mode also uses it as a fallback if a placement move fails.)",
    "LoopIntervalSeconds": "Idle wait between folder scans, in seconds (90 is the proven setting).",
    "StartupDriveWaitMinutes": "At startup, how long to wait for the watch-folder drives to come online before giving up.",
    "StabilityMinutes": "A file must sit unchanged this long before Convertarr touches it — protects downloads still in flight.",
    "LogMaxSizeMB": "The encoder log rolls over when it reaches this size.",
    "BaselineLibraryOnFirstRun": "On the very first run, record the existing library as already-seen instead of converting everything at once.",
    "BaselineAgeDays": "With first-run baselining on, only files at least this many days old count as pre-existing (0 = all of them).",
    "WatchFolders": "One folder per line. Mapped drives only exist for the logged-on user, by design.",
    "LocalTempFolder": "Scratch folder for in-progress encodes. A file is only placed after it verifies.",
    "MediaExtensions": "One extension per line — the file types Convertarr considers media.",
    "LogFile": "The encoder's log file (a file name in the install folder).",
    "StateFile": "The encoder's ledger: what's processed, placed, and flagged (a file name in the install folder).",
    "HandBrakeLog": "The last HandBrake run's output (a file name in the install folder).",
    "IgnoreListFile": "Per-path leave/convert overrides (ignore-list.json).",
    "VideoQuality": "RF constant quality. Lower is better-looking and bigger; 25 is the proven library setting.",
    "VideoPreset": "HandBrake speed preset — faster encodes, slightly bigger files. “fast” is the proven setting.",
    "VideoProfile": "H.264 profile for the output. “main” is the proven setting.",
    "AudioLanguage": "Language code to keep (eng = English). Untagged audio is never assumed to be this — it waits for your decision.",
    "SubtitleLanguage": "Subtitle language to keep (eng = English).",
    "KeepSurroundTrack": "On: AAC stereo plus the original English surround track when the source has one (about +290 MB per hour). Off: smaller AAC-only files.",
    "EnableDecodeCheck": "Decode check — after converting, verify the new file decodes cleanly (catches corrupt encodes before the original is touched).",
    "DurationToleranceSeconds": "The converted file's duration must match the original within this many seconds, or it fails verification.",
    "MinOutputSizeRatio": "The converted file must be at least this fraction of the original's size, or it's treated as a failed encode.",
    "MinOutputSizeMB": "The converted file must be at least this many MB, or it's treated as a failed encode.",
    "HandBrakeCLI": "The HandBrake command-line tool Convertarr encodes with. Bundled with Convertarr (tools folder); a bare name uses the bundled copy, a full path overrides it.",
    "FFprobe": "The ffprobe tool Convertarr inspects files with. Bundled with Convertarr (tools folder); a bare name uses the bundled copy, a full path overrides it.",
    "FFmpeg": "The ffmpeg tool Convertarr re-tags and verifies with. Bundled with Convertarr (tools folder); a bare name uses the bundled copy, a full path overrides it.",
    "RecentEpisodePriorityDays": "Episodes that aired within this window encode ahead of movies and backfill. Set 0 to turn priority off.",
    "MaxRetries": "How many times a failed encode is retried before it's flagged for you.",
    "HandBrakeTimeoutHours": "An encode running longer than this is stopped and flagged.",
    "EnableArrUnmonitor": "After a gate-passing placement, flip the episode/movie to unmonitored in Sonarr/Radarr so it isn't re-downloaded.",
    "EnableReplaceDeletes": "When the gate passes: unmonitor, then delete the original — only after verification, identity match, and in-use checks.",
    "DeleteRetryIntervalMinutes": "Locked-file retry: check every N minutes…",
    "DeleteRetryWindowHours": "…for up to this many hours, then give up, keep the original, and flag it.",
    "AllowDeleteWithoutEmbyCheck": "Allow deleting an original even when Emby can't be reached to confirm nobody is watching. Off is safer.",
    "ArrApiTimeoutSeconds": "How long to wait on Sonarr/Radarr API calls before giving up.",
    "PendingReTagFile": "Files waiting for your language decision.",
    "DeclinedReTagFile": "Files you said No to — that exact file is ignored from then on.",
    "RetagDecisionsFile": "Your recorded Y/A language decisions, honored on every scan.",
    "ReTagHelperLock": "Lock file so only one language-decision prompt opens at a time.",
    "ReTagHelperScript": "The prompt helper that asks you about untagged audio.",
    "PromptWindowEnabled": "On: the encoder opens a console window to ask about untagged audio. Off: no window pops up — language decisions happen in Needs Attention only, and pending files still wait safely. With the v10 app managing the encoder, off is the right choice.",
    "SmtpServer": "Mail server Convertarr sends notifications through.",
    "SmtpPort": "Mail server port (587 is the usual submission port).",
    "SmtpUseSsl": "Use TLS when talking to the mail server.",
    "SmtpUser": "Mail account Convertarr signs in as.",
    "EmailFrom": "Address notification emails come from.",
    "EmailTo": "Address notification emails go to.",
    "NotifyOnIdle": "Email when the encoder goes idle.",
    "NotifyNeedsAttentionDigest": "The daily Needs Attention digest email.",
    "AttentionHour": "Hour the Needs Attention digest sends (24-hour clock).",
    "AttentionMinute": "Minute the Needs Attention digest sends.",
    "NotifyFlagImmediate": "Instant email the moment a file gets flagged.",
    "NotifyRetagImmediate": "Instant email the moment files land in the re-tag queue. Production default off.",
    "NotifyDailyStatus": "Daily status-count email (off in production).",
    "NotifyCompliantDigest": "Daily compliant-skips digest (off in production).",
    "NotifyFlagDigest": "Daily flag digest (off in production; immediate alerts replace it).",
    "ArrAuditInDigest": "Include the Arr Audit section in the daily digest.",
    "DigestHour": "Hour the daily digest sends (24-hour clock).",
    "DigestMinute": "Minute the daily digest sends.",
    "StatusHour": "Hour the daily status email sends, when enabled (24-hour clock).",
    "StatusMinute": "Minute the daily status email sends, when enabled.",
    "SonarrUrl": "Where Sonarr lives (for example http://localhost:8989).",
    "RadarrUrl": "Where Radarr lives (for example http://localhost:7878).",
    "EmbyUrl": "Where Emby lives — used to check nobody is watching before an original is deleted.",
    "SabnzbdUrl": "Where SABnzbd lives — used to avoid touching files still downloading.",
}

# Plain-language labels. Setting keys never change — only what's shown.
LABELS = {
    "Mode": "Mode", "OutputFolder": "Output Folder",
    "LoopIntervalSeconds": "Scan interval (seconds)",
    "StartupDriveWaitMinutes": "Startup drive wait (minutes)",
    "StabilityMinutes": "File stability wait (minutes)",
    "LogMaxSizeMB": "Log rollover size (MB)",
    "BaselineLibraryOnFirstRun": "Baseline library on first run",
    "BaselineAgeDays": "Baseline age (days)",
    "WatchFolders": "Watch folders", "LocalTempFolder": "Temp folder",
    "MediaExtensions": "Media extensions", "LogFile": "Encoder log file",
    "StateFile": "State file", "HandBrakeLog": "HandBrake log file",
    "IgnoreListFile": "Ignore list file",
    "VideoQuality": "Video quality (RF)", "VideoPreset": "Video preset",
    "VideoProfile": "Video profile", "AudioLanguage": "Audio language",
    "SubtitleLanguage": "Subtitle language",
    "KeepSurroundTrack": "Keep surround track",
    "EnableDecodeCheck": "Decode check",
    "DurationToleranceSeconds": "Duration tolerance (seconds)",
    "MinOutputSizeRatio": "Minimum output size (ratio)",
    "MinOutputSizeMB": "Minimum output size (MB)",
    "HandBrakeCLI": "HandBrakeCLI tool", "FFprobe": "ffprobe tool",
    "FFmpeg": "FFmpeg tool",
    "RecentEpisodePriorityDays": "Recent-episode priority (days)",
    "MaxRetries": "Max encode retries",
    "HandBrakeTimeoutHours": "Encode timeout (hours)",
    "EnableArrUnmonitor": "Unmonitor in Sonarr/Radarr",
    "EnableReplaceDeletes": "Replace originals (delete after verify)",
    "DeleteRetryIntervalMinutes": "Locked-file retry interval (minutes)",
    "DeleteRetryWindowHours": "Locked-file retry window (hours)",
    "AllowDeleteWithoutEmbyCheck": "Delete without Emby check",
    "ArrApiTimeoutSeconds": "*arr API timeout (seconds)",
    "PendingReTagFile": "Pending language decisions file",
    "DeclinedReTagFile": "Declined language decisions file",
    "RetagDecisionsFile": "Language decisions file",
    "ReTagHelperLock": "Language prompt lock file",
    "ReTagHelperScript": "Language prompt helper",
    "PromptWindowEnabled": "Console prompt window",
    "SmtpServer": "SMTP server", "SmtpPort": "SMTP port",
    "SmtpUseSsl": "SMTP use TLS", "SmtpUser": "SMTP username",
    "EmailFrom": "Email from", "EmailTo": "Email to",
    "NotifyOnIdle": "Email on idle",
    "NotifyNeedsAttentionDigest": "Needs Attention digest email",
    "AttentionHour": "Digest hour", "AttentionMinute": "Digest minute",
    "NotifyFlagImmediate": "Instant flag alerts",
    "NotifyRetagImmediate": "Instant language-decision alerts",
    "NotifyDailyStatus": "Daily status email",
    "NotifyCompliantDigest": "Compliant-skips digest email",
    "NotifyFlagDigest": "Flag digest email",
    "ArrAuditInDigest": "Arr Audit in digest",
    "DigestHour": "Daily digest hour", "DigestMinute": "Daily digest minute",
    "StatusHour": "Status email hour", "StatusMinute": "Status email minute",
    "SonarrUrl": "Sonarr address", "RadarrUrl": "Radarr address",
    "EmbyUrl": "Emby address", "SabnzbdUrl": "SABnzbd address",
    "SonarrApiKey": "Sonarr API key", "RadarrApiKey": "Radarr API key",
    "EmbyApiKey": "Emby API key", "SabnzbdApiKey": "SABnzbd API key",
    "SmtpPassword": "SMTP password",
}

# Mode dropdown: UI label -> encoder value (v9.0.13 semantics).
# Replace = full automation (gate + language met -> original
# deleted, monitor off). Place = placed beside the original,
# cleanup manual. "Convert only" is the encoder's "Converted"
# mode (flat output to OutputFolder, originals untouched).
MODE_OPTIONS = [("Replace", "Replace"), ("Place", "Place"), ("Converted", "Convert only")]


def _field_html(name: str, value, settings: dict | None = None) -> str:
    default = DEFAULTS[name]
    help_text = HELP.get(name, "")
    label = LABELS.get(name, name)
    if name == "Mode":
        current = str(value or DEFAULTS[name])
        options = "".join(
            f'<option value="{esc(v)}" {"selected" if current == v else ""}>{esc(text)}</option>'
            for v, text in MODE_OPTIONS)
        output_value = (settings or {}).get("OutputFolder", DEFAULTS["OutputFolder"])
        convert_only = current == "Converted"
        hidden = "" if convert_only else ' style="display:none"'
        return (f'<div class="field"><label>{esc(label)}</label>'
                f'<select name="s_Mode" id="mode-select">{options}</select>'
                f'<div class="help">{esc(help_text)}</div></div>'
                f'<div class="field" id="mode-output-folder"{hidden}><label>{esc(LABELS["OutputFolder"])}</label>'
                f'<input type="text" name="s_OutputFolder" id="mode-output-input" value="{esc(output_value)}"'
                f'{" required" if convert_only else ""}>'
                f'<div class="help">Required in Convert only mode: finished files land here, flat. '
                f'The folder is created automatically if it doesn\'t exist yet.</div></div>')
    if isinstance(default, bool):
        checked = "checked" if value else ""
        return (f'<div class="field"><div class="checkrow"><label class="switch">'
                f'<input type="checkbox" name="s_{esc(name)}" value="1" {checked}><span class="track"></span></label>'
                f'<div><label>{esc(label)}</label><div class="help">{esc(help_text)}</div></div></div></div>')
    if isinstance(default, list):
        text = "\n".join(str(v) for v in (value or []))
        return (f'<div class="field"><label>{esc(label)}</label>'
                f'<textarea name="s_{esc(name)}" rows="4">{esc(text)}</textarea>'
                f'<div class="help">{esc(help_text)}</div></div>')
    input_type = "number" if isinstance(default, (int, float)) else "text"
    step = ' step="any"' if isinstance(default, float) else ""
    return (f'<div class="field"><label>{esc(label)}</label>'
            f'<input type="{input_type}"{step} name="s_{esc(name)}" value="{esc(value)}">'
            f'<div class="help">{esc(help_text)}</div></div>')


def _ombi_html(ombi: dict | None, csrf: str, readonly: bool = False) -> str:
    ombi = ombi or {}
    enabled = bool(ombi.get("enabled"))
    token = str(ombi.get("token") or "")
    events = ombi.get("events") or []
    if readonly:
        event_rows = "".join(
            f"<p class='meta'>{esc(str(e.get('received_at') or '')[:16].replace('T', ' '))} · "
            f"{esc(e.get('notification_type') or '')} · {esc(e.get('title') or '(untitled)')}</p>"
            for e in reversed(events)) or '<p class="meta">No Ombi events recorded yet.</p>'
        return (f"<h3>Ombi (requests)</h3>"
                f"<p class='meta'>Receiver: {'on' if enabled else 'off'}. "
                "The application token and receiver controls are admin-only.</p>"
                f"<h3>Recent Ombi events</h3>{event_rows}")
    if enabled and token:
        token_block = f"""<div class="field"><label>Application token</label>
<input type="text" id="ombi-token" value="{esc(token)}" readonly>
<div class="help">Paste this into Ombi (Settings → Webhook → Application Token), set the endpoint to <span class="mono">http://&lt;this-pc&gt;:6969/webhook/ombi</span>, enable the webhook there, and send a test. Requested titles get a “Requested” badge in Up Next and Needs Attention.</div>
<button class="btn sm" type="button" id="ombi-copy">Copy token</button></div>"""
        actions = (
            _action_form("/config/ombi", {"op": "regenerate"}, "Regenerate token", csrf, "btn sm",
                         "Generate a new token? The old one stops working immediately — update Ombi right after.")
            + _action_form("/config/ombi", {"op": "disable"}, "Disable receiver", csrf, "btn sm ghost"))
    else:
        token_block = ('<div class="field"><label>Application token</label>'
                       '<div class="help">The receiver is off. Enable it to generate a token, '
                       'then paste the endpoint <span class="mono">http://&lt;this-pc&gt;:6969/webhook/ombi</span> '
                       'and the token into Ombi (Settings → Webhook).</div></div>')
        actions = _action_form("/config/ombi", {"op": "enable"}, "Enable Ombi receiver", csrf, "btn sm primary")
    event_rows = "".join(
        f"<p class='meta'>{esc(str(e.get('received_at') or '')[:16].replace('T', ' '))} · "
        f"{esc(e.get('notification_type') or '')} · {esc(e.get('title') or '(untitled)')}</p>"
        for e in reversed(events)) or '<p class="meta">No Ombi events recorded yet.</p>'
    return f"<h3>Ombi (requests)</h3>{token_block}<p>{actions}</p><h3>Recent Ombi events</h3>{event_rows}"


POWER_ACTIONS = [
    ("restart-encoder", "Restart encoder",
     "Stops the encoder (and HandBrake with it) and starts it again. "
     "Settings changes take effect; the web interface stays up."),
    ("restart-convertarr", "Restart Convertarr",
     "Stops the encoder cleanly, restarts the Convertarr app itself, "
     "and starts the encoder again. Use after an update or a port change."),
    ("shutdown-convertarr", "Shut down Convertarr",
     "Stops the encoder cleanly and exits Convertarr completely. "
     "Nothing converts until you start Convertarr again."),
]


def encode_cost_text(cost: dict | None) -> str:
    """Plain-language mid-encode cost for power confirm steps."""
    cost = cost or {}
    if not cost.get("encoding"):
        return "Nothing is encoding right now — no encode progress will be lost."
    progress = cost.get("progress")
    progress_text = f" — {progress:.1f}% done" if progress is not None else ""
    minutes = cost.get("minutes_lost")
    if minutes is not None:
        lost = f" Restarting discards about {minutes:.1f} minute(s) of encoding; the file restarts from the beginning."
    else:
        lost = " Restarting discards the progress made so far; the file restarts from the beginning."
    return f"Encoding now: {cost.get('name') or 'a file'}{progress_text}.{lost}"


def power_section_html(cost: dict | None, csrf: str) -> str:
    """Config → Restart/Shutdown body (Patch 6)."""
    cards = []
    for action, label, desc in POWER_ACTIONS:
        form = _action_form("/config/power/confirm", {"action": action},
                            label, csrf,
                            "btn sm danger" if action == "shutdown-convertarr" else "btn sm primary")
        cards.append(f"""<div class="field"><label>{esc(label)}</label>
<div class="help">{esc(desc)}</div><p>{form}</p></div>""")
    return f"""
<p class="lede">Restart or shut down Convertarr from here — no need to touch the tray or Task Manager. Every action asks for confirmation first and shows exactly what it costs when a file is mid-encode. A stopped encode is safe by design: the file restarts from the beginning on the next start, and nothing already placed is touched.</p>
<div class="field"><label>Right now</label><div class="help">{esc(encode_cost_text(cost))}</div></div>
{''.join(cards)}"""


def power_confirm_page(action: str, cost: dict | None, csrf: str) -> str:
    """Confirm step for a power action: cost first, execute second."""
    label = next((text for key, text, _desc in POWER_ACTIONS if key == action),
                 "Power action")
    return f"""
<section class="page"><h2>Confirm — {esc(label)}</h2>
<p class="lede">Nothing has happened yet. Confirm to go ahead, or cancel and nothing changes.</p>
<div class="card"><div class="card-body">
<p>{esc(encode_cost_text(cost))}</p>
<form method="post" action="/config/power/execute" style="display:inline">
<input type="hidden" name="csrf" value="{esc(csrf)}">
<input type="hidden" name="action" value="{esc(action)}">
<input type="hidden" name="confirm" value="yes">
<button class="btn primary" type="submit">Yes — {esc(label)}</button>
</form>
<a class="btn ghost" href="/config?section=Restart%2FShutdown">Cancel</a>
</div></div></section>"""


def power_done_page(message: str) -> str:
    """Shown as Convertarr exits (restart/shutdown) — the server
    is about to go away, so the page must stand on its own."""
    return f"""
<section class="page"><h2>Restart/Shutdown</h2>
<div class="card"><div class="card-body"><p>{esc(message)}</p></div></div></section>"""


def _demo_invite_html(csrf: str, creation_enabled: bool = True,
                      invite_set: bool = False,
                      invites: list | None = None) -> str:
    """Invite-code Demo account creation controls.

    Patch 14 (Dec 2026): codes are required
    (no code, no account) and auto-generated by Convertarr
    from the name label alone — the user never types a code;
    the generated code is shown exactly once. One list
    covers the full lifecycle per invite: invited (pending)
    -> redeemed (username + when shown) -> disabled (the
    redeemed account's access revoked) -> deleted (account
    gone), with revoke for unused codes and delete for the
    account and/or the invite record. The toggle is the
    Production switch: off removes "Create a Demo account"
    from the sign-in screen and the endpoint refuses.
    """
    state_tag = ('<span class="tag green">Invite code set</span>' if invite_set
                 else '<span class="tag amber">No invite code set</span>')
    toggle_label = "Turn Demo account creation off" if creation_enabled else "Turn Demo account creation on"
    rows = []
    for inv in invites or []:
        label = str(inv.get("label") or "Invite")
        lifecycle = str(inv.get("lifecycle") or inv.get("status") or "pending")
        username = str(inv.get("username") or inv.get("redeemed_by") or "")
        created = esc(str(inv.get("created_at") or "")[:10])
        redeemed_on = esc(str(inv.get("redeemed_at") or "")[:10])
        invite_id = str(inv.get("id") or "")
        actions = []
        if lifecycle == "redeemed":
            status_tag = '<span class="tag green">Redeemed</span>'
            detail = (f"Redeemed by <strong>{esc(username or 'an account')}</strong> "
                      f"on {redeemed_on}. The account is active.")
            actions.append(_action_form(
                "/config/users/toggle",
                {"username": username, "op": "disable"},
                "Disable account", csrf, "btn sm",
                f"Disable the account {username}? Their sessions sign out immediately."))
            actions.append(_action_form(
                "/config/users/delete", {"username": username},
                "Delete account", csrf, "btn sm danger",
                f"Delete the account {username}? Their sessions sign out immediately and the account is gone."))
        elif lifecycle == "disabled":
            status_tag = '<span class="tag amber">Disabled</span>'
            detail = (f"Redeemed by <strong>{esc(username or 'an account')}</strong> "
                      f"on {redeemed_on}. Access is disabled — they cannot sign in.")
            actions.append(_action_form(
                "/config/users/toggle",
                {"username": username, "op": "enable"},
                "Enable account", csrf, "btn sm", ""))
            actions.append(_action_form(
                "/config/users/delete", {"username": username},
                "Delete account", csrf, "btn sm danger",
                f"Delete the account {username}? The account is gone."))
        elif lifecycle == "deleted":
            status_tag = '<span class="tag grey">Account deleted</span>'
            detail = (f"Redeemed by <strong>{esc(username or 'an account')}</strong> "
                      f"on {redeemed_on}. The account was deleted.")
        elif lifecycle == "revoked":
            status_tag = '<span class="tag amber">Revoked</span>'
            detail = "Revoked before use — this code is dead."
        else:
            status_tag = '<span class="tag green">Pending</span>'
            detail = "Invited — not redeemed yet. It works exactly once."
            actions.append(_action_form(
                "/config/security/demo-invite-revoke",
                {"invite_id": invite_id},
                "Revoke invite", csrf, "btn sm danger",
                f"Revoke the invite code for {label}? It stops working at once."))
        actions.append(_action_form(
            "/config/security/demo-invite-delete",
            {"invite_id": invite_id},
            "Delete record", csrf, "btn sm danger",
            f"Delete the invite record for {label}? This removes the row from this list; it does not touch any account."))
        rows.append(f"""<div class="field"><label>{esc(label)} {status_tag}</label>
<div class="help">Invited {created}. {detail}</div><p>{' '.join(actions)}</p></div>""")
    listing = "".join(rows) or '<p class="meta">No invites yet. Create one below for each person.</p>'
    return f"""
<h3>Demo account creation (invite codes)</h3>
<p class="meta">While this is on, the sign-in screen offers <strong>Create a Demo account</strong>, and an invite code is <strong>required</strong> — no code, no account. Each code works <strong>exactly once</strong>. Convertarr generates every code; you only name who it is for. Wrong-code guesses are throttled like failed logins. Turn it off and the link disappears and creation is refused — that is the Production setting. {state_tag}</p>
<h3>Invites</h3>
{listing}
<h3>Create an invite</h3>
<form method="post" action="/config/security/demo-invite-add">
<input type="hidden" name="csrf" value="{esc(csrf)}">
<div class="field"><label>Name (who gets this invite)</label><input type="text" name="label" autocomplete="off" required>
<div class="help">Convertarr generates the code and shows it to you once — copy it and send it to them. Stored hashed (PBKDF2), never shown again, never logged.</div></div>
<button class="btn primary" type="submit">Create invite</button>
</form>
<p>{_action_form("/config/security/demo-toggle", {"enabled": "0" if creation_enabled else "1"}, toggle_label, csrf, "btn sm")}</p>"""


def _viewer_accounts_html(users: list | None, admin_username: str, csrf: str,
                          demo_creation_enabled: bool = True,
                          demo_invite_set: bool = False,
                          demo_invites: list | None = None) -> str:
    """Config → Security viewer provisioning (temporary feature).

    Design note: multiple users can be
    provisioned, provisioned users are read only, and the
    controls live in Security beside change-password.
    """
    rows = []
    for u in users or []:
        name = str(u.get("username") or "")
        enabled = bool(u.get("enabled", True))
        status_tag = ('<span class="tag green">Enabled</span>' if enabled
                      else '<span class="tag amber">Disabled</span>')
        toggle = _action_form(
            "/config/users/toggle",
            {"username": name, "op": "disable" if enabled else "enable"},
            "Disable" if enabled else "Enable", csrf, "btn sm",
            f"Disable viewer {name}? Their sessions sign out immediately." if enabled else "")
        reset = f"""<form method="post" action="/config/users/reset" style="display:inline">
<input type="hidden" name="csrf" value="{esc(csrf)}"><input type="hidden" name="username" value="{esc(name)}">
<input type="password" name="new_password" autocomplete="new-password" placeholder="New password" required>
<input type="password" name="confirm_password" autocomplete="new-password" placeholder="Confirm" required>
<button class="btn sm" type="submit">Reset password</button></form>"""
        delete = _action_form(
            "/config/users/delete", {"username": name}, "Delete", csrf, "btn sm danger",
            f"Delete viewer {name}? Their sessions sign out immediately and the account is gone.")
        def _fmt_ts(ts) -> str:
            try:
                ts = int(ts or 0)
            except (TypeError, ValueError):
                ts = 0
            if ts <= 0:
                return "never"
            return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
        invite_label = str(u.get("invite_label") or "")
        origin = (f'Created {_fmt_ts(u.get("created_at"))}'
                  + (f' with invite code "{esc(invite_label)}"' if invite_label else "")
                  + f'. Last login: {_fmt_ts(u.get("last_login_at"))}.')
        rows.append(f"""<div class="field"><label>{esc(name)} {status_tag} <span class="tag grey">Demo Mode</span></label>
<div class="help">{origin}</div>
<div class="help">Can sign in and view Dashboard, Queue, History, Logs, Needs Attention, and Compliance reports. Cannot change settings, decide files, run checks, pause, restart, or manage accounts. Disable signs them out everywhere at once; Delete removes the account.</div>
<p>{toggle} {delete}</p><p>{reset}</p></div>""")
    listing = "".join(rows) or ('<p class="meta">No Demo Mode viewers yet. Create one below '
                                'and share its username and password with that person.</p>')
    return f"""
<h3>Demo Mode</h3>
<p class="meta">Temporary feature: Demo Mode provisions read-only viewer accounts. Provision extra users who can sign in and look around — Dashboard, Queue, History, Logs, Needs Attention, and Compliance reports — without being able to change anything. Every action button is hidden for them, and the server rejects changes from a viewer session even if a button is somehow reached. The admin account ({esc(admin_username)}) is unchanged and keeps full access.</p>
{_demo_invite_html(csrf, demo_creation_enabled, demo_invite_set, demo_invites)}
{listing}
<h3>Add a Demo Mode viewer</h3>
<form method="post" action="/config/users/create">
<input type="hidden" name="csrf" value="{esc(csrf)}">
<div class="field"><label>Demo Mode username</label><input type="text" name="username" autocomplete="off" required>
<div class="help">No spaces. This is what the viewer types on the sign-in page.</div></div>
<div class="field"><label>Demo Mode password</label><input type="password" name="password" autocomplete="new-password" required>
<div class="help">At least 8 characters. Stored hashed (PBKDF2), never in plain text, never logged.</div></div>
<div class="field"><label>Confirm Demo Mode password</label><input type="password" name="confirm_password" autocomplete="new-password" required></div>
<button class="btn primary" type="submit">Create Demo Mode viewer</button>
</form>"""


def config_page(settings: dict, secret_set: dict, appearance: dict, health: dict,
                csrf: str, section: str = "General", compliance_results: dict | None = None,
                compliance_running: str | None = None, ombi: dict | None = None,
                compliance_progress: dict | None = None,
                power_cost: dict | None = None,
                readonly: bool = False, users: list | None = None,
                admin_username: str = "", demo_creation_enabled: bool = True,
                demo_invite_set: bool = False,
                demo_invites: list | None = None) -> str:
    def _nav_link(name: str) -> str:
        from urllib.parse import quote
        cls = ' class="active"' if name == section else ""
        return f'<a href="/config?section={quote(name)}"{cls}>{esc(name)}</a>'

    nav = "".join(_nav_link(g[0]) for g in CONFIG_GROUPS)
    nav += _nav_link("Compliance") + _nav_link("Appearance")
    if not readonly:
        nav += _nav_link("Security") + _nav_link("Restart/Shutdown")
    if readonly and section in ("Security", "Restart/Shutdown"):
        return f"""
<section class="page"><h2>Config</h2>
<p class="lede">Every setting lives here, with a plain-language line under it — the help text is the manual. Safety rules are not toggles: untagged audio is never assumed to be your language, deletes happen only after verification and in-use checks, and the original is replaced regardless of size because the re-encode is the clean copy.</p>
<div class="cfg-grid"><div class="card"><div class="card-body cfg-nav">{nav}</div></div>
<div><div class="card"><div class="card-head"><h3>{esc(section)}</h3></div><div class="card-body">
<p><span class="tag amber">Demo Mode — view only</span></p>
<p class="meta">This section is admin-only. Your viewer account can review the other Config sections and the Compliance reports, but cannot change settings, passwords, accounts, or power state.</p>
</div></div></div></div></section>"""
    if section == "Restart/Shutdown":
        body = power_section_html(power_cost, csrf)
        return f"""
<section class="page"><h2>Config</h2>
<p class="lede">Every setting lives here, with a plain-language line under it — the help text is the manual. Safety rules are not toggles: untagged audio is never assumed to be your language, deletes happen only after verification and in-use checks, and the original is replaced regardless of size because the re-encode is the clean copy.</p>
<div class="cfg-grid"><div class="card"><div class="card-body cfg-nav">{nav}</div></div>
<div><div class="card"><div class="card-head"><h3>Restart/Shutdown</h3></div><div class="card-body">
{body}
</div></div></div></div></section>"""
    if section == "Compliance":
        body = compliance_section_html(compliance_results or {}, compliance_running, csrf,
                                       compliance_progress, readonly=readonly)
        return f"""
<section class="page"><h2>Config</h2>
<p class="lede">Every setting lives here, with a plain-language line under it — the help text is the manual. Safety rules are not toggles: untagged audio is never assumed to be your language, deletes happen only after verification and in-use checks, and the original is replaced regardless of size because the re-encode is the clean copy.</p>
<div class="cfg-grid"><div class="card"><div class="card-body cfg-nav">{nav}</div></div>
<div><div class="card"><div class="card-head"><h3>Compliance</h3></div><div class="card-body">
{body}
</div></div></div></div></section>"""
    after_form = ""
    if section == "Appearance":
        body = f"""
<div class="field"><label>Font</label>
<select name="font">
<option {'selected' if appearance.get('font') == 'System Default' else ''}>System Default</option>
<option {'selected' if appearance.get('font') == 'Segoe UI' else ''}>Segoe UI</option>
<option {'selected' if appearance.get('font') == 'Verdana' else ''}>Verdana</option>
</select>
<div class="help">The font dropdown defaults to System Default so Convertarr looks native out of the box.</div></div>
<div class="field"><div class="checkrow"><label class="switch">
<input type="checkbox" name="opendyslexic" value="1" {'checked' if appearance.get('opendyslexic') else ''}><span class="track"></span></label>
<div><label>OpenDyslexic</label><div class="help">A Font to help Dyslexic people read a little better.</div></div></div></div>
<div class="field"><label>Port</label><input type="number" name="port" value="{esc(appearance.get('port', 6969))}">
<div class="help">The dashboard lives here. Changing it needs an app restart.</div></div>
<div class="field"><label>Instance name</label><input type="text" name="instance_name" value="{esc(appearance.get('instance_name', 'Convertarr'))}">
<div class="help">Shown in the browser tab and in notification subjects.</div></div>"""
        form_action = "/config/appearance"
    elif section == "Security":
        body = f"""
<div class="field"><label>Admin account</label>
<div class="help">Login is always required on the public route. Failed-login throttling is active per account: repeated failures slow down, then temporarily lock, that account's sign-in.</div></div>
<div class="field"><label>New password</label><input type="password" name="new_password" autocomplete="new-password">
<div class="help">Stored hashed (PBKDF2), never in plain text. Changing it signs out every session.</div></div>
<div class="field"><label>Confirm new password</label><input type="password" name="confirm_password" autocomplete="new-password"></div>"""
        form_action = "/config/password"
        after_form = _viewer_accounts_html(users, admin_username, csrf,
                                           demo_creation_enabled, demo_invite_set,
                                           demo_invites)
    else:
        group = next((g for g in CONFIG_GROUPS if g[0] == section), CONFIG_GROUPS[0])
        fields = "".join(_field_html(name, settings.get(name), settings) for name in group[1])
        secrets_html = ""
        if section in ("Connections", "Notifications"):
            names = ["SonarrApiKey", "RadarrApiKey", "EmbyApiKey", "SabnzbdApiKey"] if section == "Connections" else ["SmtpPassword"]
            rows = []
            for name in names:
                state = "set" if secret_set.get(name) else "not set"
                if readonly:
                    rows.append(f'<div class="field"><label>{esc(LABELS.get(name, name))} <span class="tag {"green" if secret_set.get(name) else "amber"}">{state}</span></label>'
                                f'<div class="help">Stored DPAPI-encrypted for this Windows account/machine; never echoed back. Changing secrets is admin-only.</div></div>')
                else:
                    rows.append(f'<div class="field"><label>{esc(LABELS.get(name, name))} <span class="tag {"green" if secret_set.get(name) else "amber"}">{state}</span></label>'
                                f'<input type="password" name="secret_{esc(name)}" autocomplete="off" placeholder="Leave blank to keep the current value">'
                                f'<div class="help">Stored DPAPI-encrypted for this Windows account/machine; never echoed back.</div></div>')
            secrets_html = "<h3>Secrets</h3>" + "".join(rows)
        health_html = ""
        if section == "Connections":
            health_html = "<h3>Connection health</h3>" + "".join(
                f'<p class="meta">{esc(k)}: {esc(v.get("message"))}</p>' for k, v in health.items())
        body = fields + secrets_html + health_html
        form_action = "/config/save"
        after_form = _ombi_html(ombi, csrf, readonly=readonly) if section == "Connections" else ""
    if readonly:
        form_html = (f'<p><span class="tag amber">Demo Mode — view only</span> '
                     '<span class="meta">You can review these settings; changing them is admin-only.</span></p>'
                     f'<form method="post" action="{form_action}">'
                     f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
                     f'<input type="hidden" name="section" value="{esc(section)}">'
                     f'<fieldset disabled>{body}</fieldset></form>')
    else:
        form_html = (f'<form method="post" action="{form_action}">'
                     f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
                     f'<input type="hidden" name="section" value="{esc(section)}">'
                     f'{body}'
                     '<button class="btn primary" type="submit">Save</button>'
                     '<span class="meta"> Saving writes config.json (with a timestamped backup). Restart the encoder for settings to take effect.</span>'
                     '</form>')
    return f"""
<section class="page"><h2>Config</h2>
<p class="lede">Every setting lives here, with a plain-language line under it — the help text is the manual. Safety rules are not toggles: untagged audio is never assumed to be your language, deletes happen only after verification and in-use checks, and the original is replaced regardless of size because the re-encode is the clean copy.</p>
<div class="cfg-grid"><div class="card"><div class="card-body cfg-nav">{nav}</div></div>
<div class="card"><div class="card-head"><h3>{esc(section)}</h3></div><div class="card-body">
{form_html}{after_form}</div></div></div></section>"""


def setup_page(status: dict, health: dict, settings: dict, csrf: str,
               compliance_results: dict | None = None,
               users: list | None = None,
               foreign_findings: list | None = None,
               compliance_running: str | None = None,
               tools_status: dict | None = None) -> str:
    # Bundled tools (10.12.1): the Setup exe installs
    # HandBrakeCLI/ffmpeg/ffprobe - First-Run confirms them
    # instead of sending the user on a tool hunt. Missing tools
    # get the repair path, never a silent skip.
    if tools_status:
        missing = [n for n, s in tools_status.items() if not s.get("found")]
        if not missing:
            tools_html = ('<p class="meta">Bundled tools: HandBrakeCLI, ffmpeg and '
                          'ffprobe are installed with Convertarr (tools folder) — '
                          'nothing to download before your first encode.</p>')
        else:
            tools_html = ('<p class="meta"><strong>Tools missing: '
                          + esc(", ".join(missing)) + '.</strong> Re-run the '
                          'Convertarr Setup exe to restore the bundled tools, or '
                          'point Config → Tool paths at your own copies.</p>')
    else:
        tools_html = ""
    folders = "".join(
        f"<tr><td class='mono'>{esc(f)}</td><td>{'OK' if Path(str(f)).exists() else 'Not reachable from this sandbox/session'}</td></tr>"
        for f in settings.get("WatchFolders") or [])
    conn = "".join(f"<p class='meta'>{esc(k)} — {esc(v.get('message'))}</p>" for k, v in health.items())
    results = compliance_results or {}
    if results:
        lines = []
        for check in CHECKS:
            r = results.get(check["id"]) or {}
            # Patch 11: each setup check says what it looks for,
            # in plain language, beside its result.
            why = f" Looking for: {esc(check.get('looking_for') or '')}"
            if r.get("status") == "done":
                lines.append(f"<p class='meta'>{esc(check['title'])}: {esc(r.get('summary') or 'ran')} "
                             f"({esc(r.get('ran_at', ''))}){why}</p>")
            elif r.get("status") == "error":
                lines.append(f"<p class='meta'>{esc(check['title'])}: {esc(r.get('summary') or 'failed')}{why}</p>")
            else:
                lines.append(f"<p class='meta'>{esc(check['title'])}: not run yet.{why}</p>")
        checks_html = "<h3>Setup check results</h3>" + "".join(lines)
    else:
        checks_html = '<p class="meta">Setup checks have not run yet.</p>'
    run_checks_btn = _action_form(
        "/setup/run-checks", {}, "Run All Setup Checks", csrf, "btn primary",
        "This may take up to a week or longer depending on the size of your "
        "media library, but will not prevent conversions from happening.")
    foreign_html = _foreign_review_setup_html(
        (compliance_results or {}).get("foreign-review") or {},
        foreign_findings or [], csrf, compliance_running)
    return f"""
<section class="page"><h2>First-Run Setup</h2>
<p class="lede">What a fresh install walks through before it touches a single file. Self-explanatory by design — a new user should never need to ask how to install it.</p>
<div class="card"><div class="card-head"><h3>1 · Welcome</h3></div><div class="card-body">
<p>Convertarr converts the files already in your library to your chosen format, in place, and replaces the originals only after every safety check passes. Your admin account exists — no default password is shipped.</p>
<p class="meta">Encoder: {'running' if status['encoder'].get('running') else 'stopped'} · placements {status['counts']['placements']} · processed {status['counts']['processed']}</p>
{tools_html}
<p>{run_checks_btn}</p>
<p class="meta">Language decisions happen in Needs Attention — the encoder's console prompt window can be turned off in Config → Language (“Console prompt window”) so nothing pops up on this PC. It stays on until you flip it; Convertarr never changes it behind your back.</p>
{checks_html}</div></div>
<div class="card"><div class="card-head"><h3>2 · Find your apps</h3></div><div class="card-body">{conn}
<p class="meta">Nothing found? Enter an address and key by hand in Config → Connections. A bad key or unreachable address shows as a clear health warning — never a silent skip.</p></div></div>
<div class="card"><div class="card-head"><h3>3 · Folders</h3></div><div class="card-body">
<table class="data"><thead><tr><th>Watch folder</th><th>Health</th></tr></thead><tbody>{folders}</tbody></table>
<p class="meta">Temp folder: <span class="mono">{esc(settings.get('LocalTempFolder'))}</span> — encodes land here first; a file is only placed after it verifies.</p></div></div>
<div class="card"><div class="card-head"><h3>4 · Conversion profile</h3></div><div class="card-body">
<p>Depth: Convert → Place → Unmonitor → Replace (gate permitting). Keep surround track: {'on' if settings.get('KeepSurroundTrack') else 'off'} — AAC stereo plus the original surround when the source has one, about +290 MB per hour. Video codec: H.264 (x264) default; compliance follows the profile.</p></div></div>
<div class="card"><div class="card-head"><h3>5 · Notifications</h3></div><div class="card-body">
<p>Production default: everything off. A fresh install sends nothing until you opt in in Config → Notifications. Skipping is a first-class choice: the dashboard is the live source of truth.</p></div></div>
<div class="card"><div class="card-head"><h3>6 · First scan</h3></div><div class="card-body">
<p>Before Convertarr acts on a whole library, it scans and reports — with a time estimate (“about 4 days” for a full convert; a rescan can take up to a week, maybe longer, based on the size of the library). You pick what to fix.</p>
<a class="btn primary" href="/compliance">Open the Compliance suite</a></div></div>
<div class="card"><div class="card-head"><h3>7 · Demo Mode (optional)</h3></div><div class="card-body">
<p>Want to show Convertarr to someone without handing over your admin login? <strong>Create login</strong> here provisions a Demo Mode account: it can sign in and view everything — Dashboard, Queue, History, Logs, Needs Attention, Compliance reports — and change nothing. Every action button is hidden for Demo Mode, and the server rejects changes from a Demo Mode session. A login created here is always a Demo Mode (view-only) account; it can never become an admin.</p>
<p class="meta">Demo Mode is a temporary feature. Skip this step if you don't need it — viewers can be added, disabled, reset, or deleted any time in Config → Security → Demo Mode. Skipping changes nothing about setup.</p>
{_demo_mode_setup_html(users, csrf)}
</div></div>
<div class="card"><div class="card-head"><h3>8 · Review files Convertarr didn't make (optional)</h3></div><div class="card-body">
<p>Some files in your library weren't made by Convertarr — files skipped as already-compliant in earlier versions, or baselined on first run. Normal operation leaves those grandfathered files alone; new files always get encoded. This review lists them so you can decide, file by file, whether Convertarr should replace them with files it made end to end. <strong>Review-only: nothing queues without your explicit click.</strong> This check also runs as part of Run All Setup Checks.</p>
{foreign_html}
</div></div></section>"""


def _foreign_review_setup_html(result: dict, findings: list, csrf: str,
                               running: str | None = None) -> str:
    run_btn = _action_form(
        "/setup/foreign-review", {}, "Review files Convertarr didn't make",
        csrf, "btn primary")
    if running == "foreign-review":
        return (f"<p>{run_btn}</p>"
                '<p class="meta">Review running — it walks the library '
                "without probing, so it finishes quickly. Refresh to see "
                "the list.</p>")
    if result.get("status") != "done":
        return (f"<p>{run_btn}</p>"
                '<p class="meta">Not run yet. Running the review only '
                "lists files — it queues nothing.</p>")
    count = int(result.get("foreign_count") or 0)
    head = (f"<p><strong>{count:,}</strong> file(s) Convertarr didn't make "
            f"({int(result.get('convertarr_made') or 0):,} Convertarr-made) "
            f"· reviewed {esc(result.get('ran_at', ''))}.</p>")
    if not findings:
        return f"<p>{run_btn}</p>{head}<p class='meta'>Nothing waiting on your call.</p>"
    shown = findings[:50]
    rows = "".join(
        f"<tr><td class='mono'>{esc(str(f.get('path') or ''))}</td>"
        f"<td>{_action_form('/setup/foreign-queue', {'finding': str(f.get('id') or '')}, 'Queue re-encode', csrf, 'btn sm')}</td></tr>"
        for f in shown)
    more = (f"<p class='meta'>Showing {len(shown)} of {len(findings)} listed — "
            "the full list also lives in Needs Attention.</p>"
            if len(findings) > len(shown) else "")
    bulk = _action_form(
        "/setup/foreign-queue", {"scope": "all"},
        f"Queue all {len(findings)} listed for re-encode", csrf, "btn primary",
        f"Queue {len(findings)} file(s) for re-encode? Each is replaced "
        "by a Convertarr-made file after verification. This can take a "
        "while on a big list; conversions continue in the background.")
    return (f"<p>{run_btn}</p>{head}"
            f"<table class='data'><thead><tr><th>File</th><th>Your call</th></tr></thead>"
            f"<tbody>{rows}</tbody></table>{more}<p>{bulk}</p>"
            '<p class="meta">Queueing is the only thing that acts. '
            "Closing this page changes nothing.</p>")


def _demo_mode_setup_html(users: list | None, csrf: str) -> str:
    existing = ""
    if users:
        rows = "".join(
            f"<p class='meta'>{esc(u.get('username') or '')} — "
            f"{'enabled' if u.get('enabled', True) else 'disabled'} · Demo Mode (view only)</p>"
            for u in users)
        existing = f"<h3>Demo Mode logins so far</h3>{rows}"
    return f"""{existing}
<form method="post" action="/setup/create-demo-login">
<input type="hidden" name="csrf" value="{esc(csrf)}">
<div class="field"><label>Demo Mode username</label><input type="text" name="username" autocomplete="off" required>
<div class="help">No spaces. This is what the viewer types on the sign-in page.</div></div>
<div class="field"><label>Demo Mode password</label><input type="password" name="password" autocomplete="new-password" required>
<div class="help">At least 8 characters. Stored hashed (PBKDF2), never in plain text, never logged.</div></div>
<div class="field"><label>Confirm Demo Mode password</label><input type="password" name="confirm_password" autocomplete="new-password" required></div>
<button class="btn primary" type="submit">Create login (Demo Mode)</button>
</form>"""
