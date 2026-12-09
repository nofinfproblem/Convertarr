"""Auth: PBKDF2 password hashing, hashed session tokens, login throttling.

One admin account (full access) plus Demo Mode: temporary
read-only viewer accounts the admin can provision (Patch 7
amendment (Dec 2026)
22:05 MST: "Multiple users can be provisioned. But those users
that are provisioned are read only."). Viewer sessions carry
role "readonly"; the server rejects every mutating request from
them. Passwords are only ever stored as PBKDF2 hashes and are
never logged.

App-owned state lives in <install>/v10/app_state.json (never in encoder config.json).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets as pysecrets
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

PBKDF2_ROUNDS = 240_000
SESSION_TTL = 12 * 3600
REMEMBER_TTL = 30 * 24 * 3600
MAX_FAILURES = 5
LOCKOUT_SECONDS = 15 * 60
RECOVERY_CODE_TTL = 15 * 60          # tray recovery code: 15 minutes, single use
RESET_TOKEN_TTL = 30 * 60            # emailed reset link: 30 minutes, single use
RECOVERY_MAX_ATTEMPTS = 5            # wrong codes burn the recovery code
RESET_EMAIL_MAX = 3                  # reset emails per window, per IP
RESET_EMAIL_WINDOW = 15 * 60


def _hash_password(password: str, salt_hex: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                               bytes.fromhex(salt_hex), PBKDF2_ROUNDS).hex()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class AppState:
    """Small JSON store for GUI-owned data (auth, appearance, GUI snoozes)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self.data = self._load()

    def _load(self) -> dict:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
        return {}

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(self.data, fh, indent=2)
                os.replace(tmp, self.path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value) -> None:
        with self._lock:
            self.data[key] = value
            self.save()


class Auth:
    def __init__(self, state: AppState):
        self.state = state

    @property
    def has_admin(self) -> bool:
        return bool(self.state.get("admin"))

    def create_admin(self, username: str, password: str) -> None:
        salt = pysecrets.token_hex(16)
        self.state.set("admin", {
            "username": username.strip(),
            "salt": salt,
            "password_hash": _hash_password(password, salt),
            "created_at": int(time.time()),
        })

    def change_password(self, password: str) -> None:
        admin = dict(self.state.get("admin") or {})
        salt = pysecrets.token_hex(16)
        admin["salt"] = salt
        admin["password_hash"] = _hash_password(password, salt)
        self.state.set("admin", admin)
        self.state.set("sessions", {})

    # -- Demo Mode: read-only viewer accounts (temporary) --------------
    @property
    def admin_username(self) -> str:
        return str((self.state.get("admin") or {}).get("username") or "")

    def _users(self) -> dict:
        users = self.state.get("users")
        return dict(users) if isinstance(users, dict) else {}

    @staticmethod
    def _user_key(username: str) -> str:
        return str(username or "").strip().lower()

    def _find_user(self, username: str) -> dict | None:
        entry = self._users().get(self._user_key(username))
        return dict(entry) if isinstance(entry, dict) else None

    def list_users(self) -> list[dict]:
        """Viewer accounts for display — never includes hashes/salts."""
        out = []
        for entry in self._users().values():
            if not isinstance(entry, dict):
                continue
            out.append({
                "username": str(entry.get("username") or ""),
                "role": "readonly",
                "enabled": bool(entry.get("enabled", True)),
                "created_at": int(entry.get("created_at") or 0),
                "invite_label": str(entry.get("invite_label") or ""),
                "last_login_at": int(entry.get("last_login_at") or 0),
            })
        out.sort(key=lambda u: u["username"].lower())
        return out

    def create_user(self, username: str, password: str,
                    invite_label: str = "") -> tuple[bool, str]:
        name = str(username or "").strip()
        if not name or len(name) > 64 or any(c.isspace() for c in name):
            return False, "Viewer not created: choose a username (no spaces, up to 64 characters)."
        if len(password or "") < 8:
            return False, "Viewer not created: the password needs at least 8 characters."
        if self._user_key(name) == self._user_key(self.admin_username):
            return False, "Viewer not created: that username belongs to the admin account."
        users = self._users()
        if self._user_key(name) in users:
            return False, f"Viewer not created: a viewer named {name} already exists."
        salt = pysecrets.token_hex(16)
        users[self._user_key(name)] = {
            "username": name,
            "salt": salt,
            "password_hash": _hash_password(password, salt),
            "role": "readonly",
            "enabled": True,
            "created_at": int(time.time()),
            # Patch 12: which invite created this account, so
            # Config → Security can show it beside Disable/
            # Delete when the admin revokes access.
            "invite_label": str(invite_label or ""),
            "last_login_at": 0,
        }
        self.state.set("users", users)
        return True, f"Demo Mode viewer {name} created. They can sign in and view, but cannot change anything."

    def set_user_enabled(self, username: str, enabled: bool) -> tuple[bool, str]:
        users = self._users()
        entry = users.get(self._user_key(username))
        if not isinstance(entry, dict):
            return False, "No viewer account with that username."
        entry = dict(entry)
        entry["enabled"] = bool(enabled)
        users[self._user_key(username)] = entry
        self.state.set("users", users)
        if not enabled:
            self._revoke_user_sessions(entry.get("username") or username)
        state = "enabled" if enabled else "disabled — their sessions were signed out"
        return True, f"Viewer {entry.get('username')} {state}."

    def reset_user_password(self, username: str, password: str) -> tuple[bool, str]:
        if len(password or "") < 8:
            return False, "Password not reset: the new password needs at least 8 characters."
        users = self._users()
        entry = users.get(self._user_key(username))
        if not isinstance(entry, dict):
            return False, "No viewer account with that username."
        entry = dict(entry)
        salt = pysecrets.token_hex(16)
        entry["salt"] = salt
        entry["password_hash"] = _hash_password(password, salt)
        users[self._user_key(username)] = entry
        self.state.set("users", users)
        self._revoke_user_sessions(entry.get("username") or username)
        return True, f"Password reset for viewer {entry.get('username')}. Their sessions were signed out."

    def delete_user(self, username: str) -> tuple[bool, str]:
        users = self._users()
        entry = users.pop(self._user_key(username), None)
        if not isinstance(entry, dict):
            return False, "No viewer account with that username."
        self.state.set("users", users)
        self._revoke_user_sessions(entry.get("username") or username)
        return True, f"Viewer {entry.get('username')} deleted. Their sessions were signed out."

    # -- Demo account self-creation (Patch 8; one-time codes
    # Patch 12; fresh start + auto-generated Patch 14)
    # Dec 2026: the sign-in screen offers "Create a Demo
    # account" so invited viewers can make their own read-only
    # logins — gated behind invite codes the admin sends out.
    # Patch 12 (Dec 2026): codes are ONE-TIME use —
    # each redeems exactly once, then it is dead. Every code
    # carries a name label (who got it), can be revoked while
    # unused, and stays listed as history after redemption.
    # Patch 14 (Dec 2026): the invite system starts
    # fresh — every pre-14 code (the migrated "Shared" code
    # and anything created/tested under Patch 12) is wiped;
    # demo accounts already created stay valid. A code is
    # REQUIRED: no code, no account. Codes are AUTO-GENERATED
    # by Convertarr from the name label alone (grouped,
    # human-transcribable, shown exactly once); the user never
    # types a code. Codes are stored PBKDF2-hashed over the
    # normalized form (case/hyphens ignored at redemption),
    # never plaintext, never logged. Wrong-code attempts
    # throttle like logins. Production rule: the Config →
    # Security toggle removes the sign-in link and the
    # endpoint refuses.
    INVITE_RESET_PATCH14 = "10.11.0"

    def _invites(self) -> list:
        """All invite codes, with the Patch 14 fresh start.

        First read under 10.11.0 wipes every existing code
        (Patch 12 list + the legacy Patch 8 single code) and
        stamps the reset; the enabled toggle on demo_invite
        survives, and demo accounts already created are
        untouched.
        """
        if self.state.get("demo_invites_reset_patch14") != self.INVITE_RESET_PATCH14:
            self.state.set("demo_invites", [])
            legacy = dict(self.state.get("demo_invite") or {})
            legacy.pop("code_hash", None)
            legacy.pop("salt", None)
            self.state.set("demo_invite", legacy)
            self.state.set("demo_invites_reset_patch14",
                           self.INVITE_RESET_PATCH14)
            return []
        invites = self.state.get("demo_invites")
        if isinstance(invites, list):
            return [dict(i) for i in invites if isinstance(i, dict)]
        self.state.set("demo_invites", [])
        return []

    def _save_invites(self, invites: list) -> None:
        self.state.set("demo_invites", invites)

    def list_invite_codes(self) -> list:
        """Admin invite lifecycle list — never the code.

        Patch 14 (Dec 2026): one list covering the
        full lifecycle per invite: who was invited (label),
        pending or redeemed (+ when, + the username chosen),
        revoked, disabled (redeemed account disabled), or
        deleted (redeemed account deleted). The lifecycle
        state is derived by joining the invite record with
        the account it created.
        """
        users = self._users()
        out = []
        for i in self._invites():
            status = str(i.get("status") or "unused")
            username = str(i.get("redeemed_by") or "")
            account = users.get(self._user_key(username)) if username else None
            account_exists = isinstance(account, dict)
            account_enabled = bool(account.get("enabled", True)) if account_exists else False
            if status == "revoked":
                lifecycle = "revoked"
            elif status == "redeemed" and not account_exists:
                lifecycle = "deleted"
            elif status == "redeemed" and not account_enabled:
                lifecycle = "disabled"
            elif status == "redeemed":
                lifecycle = "redeemed"
            else:
                lifecycle = "pending"
            out.append({
                "id": str(i.get("id") or ""),
                "label": str(i.get("label") or "Invite"),
                "created_at": str(i.get("created_at") or ""),
                "status": status,
                "lifecycle": lifecycle,
                "redeemed_by": username,
                "username": username,
                "redeemed_at": str(i.get("redeemed_at") or ""),
                "account_exists": account_exists,
                "account_enabled": account_enabled,
                "last_login_at": int(account.get("last_login_at") or 0)
                if account_exists else 0,
            })
        return out

    @property
    def demo_creation_enabled(self) -> bool:
        invite = self.state.get("demo_invite") or {}
        return bool(invite.get("enabled", True))

    @property
    def demo_invite_set(self) -> bool:
        return any(i.get("status") == "unused" and i.get("code_hash")
                   for i in self._invites())

    def set_demo_creation_enabled(self, enabled: bool) -> None:
        invite = dict(self.state.get("demo_invite") or {})
        invite["enabled"] = bool(enabled)
        self.state.set("demo_invite", invite)

    # Patch 14: codes are auto-generated, grouped for
    # transcription (4x4 from an unambiguous alphabet -
    # no 0/O/1/I/L confusables), ~80 bits of entropy.
    # Matching ignores case and separators, so a code read
    # aloud or typed without hyphens still redeems.
    _INVITE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"

    @staticmethod
    def _normalize_invite_code(code: str) -> str:
        return "".join(c for c in str(code or "").upper() if c.isalnum())

    def _generate_invite_code(self) -> str:
        """A fresh auto-generated code, unique across all invites."""
        for _ in range(100):
            groups = ["".join(pysecrets.choice(self._INVITE_ALPHABET)
                              for _ in range(4)) for _ in range(4)]
            code = "-".join(groups)
            if self._match_any_invite(code) is None:
                return code
        raise RuntimeError("could not generate a unique invite code")

    def _match_any_invite(self, code: str) -> dict | None:
        """Any invite (any status) matching `code`, or None."""
        normalized = self._normalize_invite_code(code)
        if not normalized:
            return None
        for i in self._invites():
            if not i.get("code_hash"):
                continue
            candidate = _hash_password(normalized, str(i.get("salt", "")))
            if hmac.compare_digest(candidate, str(i.get("code_hash", ""))):
                return i
        return None

    def add_invite_code(self, label: str, code: str = "") -> tuple[bool, str, str]:
        """Create a one-time invite code for a name label.

        Patch 14: Convertarr always generates the code; any
        supplied `code` is ignored (the user never types one).
        Returns (ok, message, plaintext_code) — the plaintext
        is returned only here, for the one-time display;
        storage keeps the PBKDF2 hash of the normalized code.
        """
        label = str(label or "").strip()[:60] or "Invite"
        code = self._generate_invite_code()
        salt = pysecrets.token_hex(16)
        invites = self._invites()
        invites.append({
            "id": pysecrets.token_hex(6),
            "label": label,
            "salt": salt,
            "code_hash": _hash_password(
                self._normalize_invite_code(code), salt),
            "created_at": _now_iso(),
            "status": "unused",
            "redeemed_by": "",
            "redeemed_at": "",
        })
        self._save_invites(invites)
        return True, (f"Invite code created for {label}. It works exactly "
                      "once — send it only to them."), code

    def set_invite_code(self, code: str = "") -> tuple[bool, str]:
        """Generate a fresh "Shared" code (Patch 14).

        The Patch 8 typed-code path is gone: any supplied
        code is ignored, Convertarr generates one, prior
        unused Shared codes are revoked, and the generated
        code rides in the message for the one-time display.
        """
        ok, _message, generated = self.add_invite_code("Shared")
        if not ok:
            return False, "Shared invite code not created."
        invites = self._invites()
        newest = invites[-1]
        for i in invites:
            if (i.get("label") == "Shared" and i.get("status") == "unused"
                    and i.get("id") != newest.get("id")):
                i["status"] = "revoked"
        self._save_invites(invites)
        return True, (f"Shared invite code generated. The code is: "
                      f"{generated} — copy it now; it will not be shown "
                      "again. It works exactly once; generating a new "
                      "one revokes the old Shared code at once.")

    def delete_invite_record(self, invite_id: str) -> tuple[bool, str]:
        """Remove an invite record from the list (Patch 14).

        Deleting the record never touches an account the
        invite created — account deletion is its own
        control in the list.
        """
        invites = self._invites()
        kept = [i for i in invites
                if str(i.get("id") or "") != str(invite_id or "")]
        if len(kept) == len(invites):
            return False, "No invite code with that id."
        removed = next(i for i in invites
                       if str(i.get("id") or "") == str(invite_id or ""))
        self._save_invites(kept)
        label = removed.get("label") or "Invite"
        if removed.get("status") == "redeemed":
            return True, (f"Invite record for {label} deleted. The "
                          "account it created was not touched.")
        return True, f"Invite record for {label} deleted."

    def revoke_invite_code(self, invite_id: str) -> tuple[bool, str]:
        """Kill an unused invite. Redeemed codes are history."""
        invites = self._invites()
        for i in invites:
            if str(i.get("id") or "") == str(invite_id or ""):
                if i.get("status") == "redeemed":
                    return False, (f"That code was already redeemed by "
                                   f"{i.get('redeemed_by') or 'an account'} — "
                                   "it stays as history.")
                if i.get("status") == "revoked":
                    return False, "That code is already revoked."
                i["status"] = "revoked"
                self._save_invites(invites)
                return True, f"Invite code for {i.get('label') or 'Invite'} revoked. It can no longer create an account."
        return False, "No invite code with that id."

    def _match_invite(self, code: str) -> dict | None:
        """The unused invite matching `code`, or None. No consume.

        Patch 14: matching is over the normalized code
        (uppercase, separators ignored), so a generated code
        typed in lowercase or without hyphens still redeems.
        """
        normalized = self._normalize_invite_code(code)
        if not normalized:
            return None
        for i in self._invites():
            if i.get("status") != "unused" or not i.get("code_hash"):
                continue
            candidate = _hash_password(normalized, str(i.get("salt", "")))
            if hmac.compare_digest(candidate, str(i.get("code_hash", ""))):
                return i
        return None

    def verify_invite_code(self, code: str, throttle_key: str):
        """The matching unused invite while creation is on, else None.

        Verification does NOT consume the code — redemption
        does, after the account is actually created, so a
        failed signup (password mismatch, taken username)
        never burns a one-time code. Wrong attempts record
        failures on the shared throttle (5 fails → 15-minute
        lockout), keyed "invite|<ip>".
        """
        if not self.demo_creation_enabled or not self.demo_invite_set:
            return None
        if self.lockout_remaining(throttle_key) > 0:
            return None
        matched = self._match_invite(code)
        if matched is not None:
            self._clear_failures(throttle_key)
            return matched
        time.sleep(0.35)
        self._record_failure(throttle_key)
        return None

    def redeem_invite_code(self, code: str, username: str) -> dict | None:
        """Consume a one-time code for a created account.

        Re-matches at redemption time (a revoke between verify
        and create wins), marks it redeemed with who/when, and
        returns the invite. A second redemption of the same
        code finds no unused match and returns None.
        """
        matched = self._match_invite(code)
        if matched is None:
            return None
        invites = self._invites()
        for i in invites:
            if str(i.get("id") or "") == str(matched.get("id") or ""):
                i["status"] = "redeemed"
                i["redeemed_by"] = str(username or "")
                i["redeemed_at"] = _now_iso()
                self._save_invites(invites)
                return i
        return None

    def _revoke_user_sessions(self, username: str) -> None:
        key = self._user_key(username)
        sessions = dict(self.state.get("sessions") or {})
        kept = {h: s for h, s in sessions.items()
                if self._user_key(str((s or {}).get("username") or "")) != key}
        if len(kept) != len(sessions):
            self.state.set("sessions", kept)

    # -- throttling ----------------------------------------------------
    def _throttle(self) -> dict:
        return dict(self.state.get("login_throttle") or {})

    def lockout_remaining(self, key: str) -> int:
        entry = self._throttle().get(key) or {}
        until = int(entry.get("locked_until") or 0)
        return max(0, until - int(time.time()))

    def _record_failure(self, key: str) -> None:
        throttle = self._throttle()
        entry = dict(throttle.get(key) or {"failures": 0, "locked_until": 0})
        entry["failures"] = int(entry.get("failures") or 0) + 1
        entry["last_failure"] = int(time.time())
        if entry["failures"] >= MAX_FAILURES:
            entry["locked_until"] = int(time.time()) + LOCKOUT_SECONDS
            entry["failures"] = 0
        throttle[key] = entry
        self.state.set("login_throttle", throttle)

    def _clear_failures(self, key: str) -> None:
        throttle = self._throttle()
        if key in throttle:
            del throttle[key]
            self.state.set("login_throttle", throttle)

    # -- login / sessions ----------------------------------------------
    def verify_user(self, username: str, password: str, throttle_key: str) -> dict | None:
        """Return {"username", "role"} on success, else None.

        Throttling is keyed per username (the server passes
        "username|ip"), so locking one account never locks
        another. Disabled viewers cannot sign in.
        """
        if self.lockout_remaining(throttle_key) > 0:
            return None
        name = str(username or "").strip()
        found = None
        admin = self.state.get("admin") or {}
        if admin and hmac.compare_digest(
                str(admin.get("username", "")).lower(), name.lower()):
            candidate = _hash_password(password, str(admin.get("salt", "")))
            if hmac.compare_digest(candidate, str(admin.get("password_hash", ""))):
                found = {"username": str(admin.get("username") or name),
                         "role": "admin"}
        if found is None:
            entry = self._find_user(name)
            if entry and entry.get("enabled", True):
                candidate = _hash_password(password, str(entry.get("salt", "")))
                if hmac.compare_digest(candidate, str(entry.get("password_hash", ""))):
                    found = {"username": str(entry.get("username") or name),
                             "role": "readonly"}
        if found is not None:
            self._clear_failures(throttle_key)
            if found.get("role") == "readonly":
                # Patch 12: last-login stamp for the Config →
                # Security account list (revocation decisions).
                users = self._users()
                entry = users.get(self._user_key(found["username"]))
                if isinstance(entry, dict):
                    entry = dict(entry)
                    entry["last_login_at"] = int(time.time())
                    users[self._user_key(found["username"])] = entry
                    self.state.set("users", users)
        else:
            # Small constant delay blunts online guessing; lockout does the heavy lifting.
            time.sleep(0.35)
            self._record_failure(throttle_key)
        return found

    def verify(self, username: str, password: str, throttle_key: str) -> bool:
        return self.verify_user(username, password, throttle_key) is not None

    def create_session(self, remember: bool, username: str = "",
                       role: str = "admin") -> str:
        token = pysecrets.token_urlsafe(32)
        sessions = dict(self.state.get("sessions") or {})
        ttl = REMEMBER_TTL if remember else SESSION_TTL
        sessions[_token_hash(token)] = {
            "created_at": int(time.time()),
            "expires_at": int(time.time()) + ttl,
            "remember": bool(remember),
            "username": str(username or self.admin_username),
            "role": "readonly" if role == "readonly" else "admin",
        }
        self.state.set("sessions", sessions)
        return token

    def session_user(self, token: str | None) -> dict | None:
        """The signed-in user for a session token, or None.

        Sessions minted before viewer accounts existed carry no
        username; only the admin could have created them, so
        they resolve to the admin. A viewer session stops
        resolving the moment the account is disabled or deleted,
        even if a stale session record survived.
        """
        if not token:
            return None
        sessions = self.state.get("sessions") or {}
        entry = sessions.get(_token_hash(token))
        if not entry:
            return None
        if int(entry.get("expires_at") or 0) <= int(time.time()):
            return None
        username = str(entry.get("username") or "")
        if not username:
            return {"username": self.admin_username, "role": "admin"}
        if self._user_key(username) == self._user_key(self.admin_username) \
                and entry.get("role") != "readonly":
            return {"username": self.admin_username, "role": "admin"}
        user = self._find_user(username)
        if user and user.get("enabled", True):
            return {"username": str(user.get("username") or username),
                    "role": "readonly"}
        return None

    def session_valid(self, token: str | None) -> bool:
        return self.session_user(token) is not None

    def destroy_session(self, token: str | None) -> None:
        if not token:
            return
        sessions = dict(self.state.get("sessions") or {})
        sessions.pop(_token_hash(token), None)
        self.state.set("sessions", sessions)

    # -- admin password recovery (Forgot your password?) ---------------
    @staticmethod
    def _normalize_code(code: str) -> str:
        return "".join(c for c in str(code or "").upper() if c.isalnum())

    def generate_recovery_code(self) -> str:
        """One-time admin recovery code (tray menu, shown locally).

        Only the hash is stored; the code expires in 15 minutes
        and is single-use. Generating a new code replaces any
        previous one.
        """
        alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no look-alikes
        raw = "".join(pysecrets.choice(alphabet) for _ in range(12))
        code = f"{raw[:4]}-{raw[4:8]}-{raw[8:]}"
        self.state.set("admin_recovery", {
            "code_hash": _token_hash(self._normalize_code(code)),
            "expires_at": int(time.time()) + RECOVERY_CODE_TTL,
            "attempts": 0,
        })
        return code

    def redeem_recovery_code(self, username: str, code: str,
                             new_password: str) -> bool:
        """Set a new admin password from a tray recovery code.

        Fails closed and indistinguishably: wrong username,
        wrong/expired/burned code, and short password all
        return False. Five wrong codes burn the code.
        """
        if len(new_password or "") < 8:
            return False
        recovery = dict(self.state.get("admin_recovery") or {})
        if not recovery:
            return False
        if int(recovery.get("expires_at") or 0) <= int(time.time()):
            self.state.set("admin_recovery", {})
            return False
        if int(recovery.get("attempts") or 0) >= RECOVERY_MAX_ATTEMPTS:
            self.state.set("admin_recovery", {})
            return False
        user_ok = bool(self.admin_username) and hmac.compare_digest(
            self._user_key(username), self._user_key(self.admin_username))
        code_ok = hmac.compare_digest(
            _token_hash(self._normalize_code(code)),
            str(recovery.get("code_hash") or ""))
        if not (user_ok and code_ok):
            recovery["attempts"] = int(recovery.get("attempts") or 0) + 1
            if recovery["attempts"] >= RECOVERY_MAX_ATTEMPTS:
                self.state.set("admin_recovery", {})
            else:
                self.state.set("admin_recovery", recovery)
            time.sleep(0.35)
            return False
        self.state.set("admin_recovery", {})
        self.state.set("admin_reset_tokens", {})
        self.change_password(new_password)  # revokes every session
        return True

    def create_reset_token(self) -> str:
        """Emailed reset-link token (hash stored, 30 min, single use)."""
        token = pysecrets.token_urlsafe(32)
        tokens = dict(self.state.get("admin_reset_tokens") or {})
        now = int(time.time())
        tokens = {h: e for h, e in tokens.items()
                  if int((e or {}).get("expires_at") or 0) > now}
        tokens[_token_hash(token)] = {"expires_at": now + RESET_TOKEN_TTL}
        self.state.set("admin_reset_tokens", tokens)
        return token

    def reset_token_valid(self, token: str | None) -> bool:
        if not token:
            return False
        entry = (self.state.get("admin_reset_tokens") or {}).get(_token_hash(token))
        return bool(entry) and int(entry.get("expires_at") or 0) > int(time.time())

    def redeem_reset_token(self, token: str | None, new_password: str) -> bool:
        if len(new_password or "") < 8 or not self.reset_token_valid(token):
            return False
        self.state.set("admin_reset_tokens", {})
        self.state.set("admin_recovery", {})
        self.change_password(new_password)  # revokes every session
        return True

    def note_reset_email_request(self, ip: str) -> bool:
        """Rate-limit reset emails: RESET_EMAIL_MAX per window per IP."""
        throttle = self._throttle()
        key = f"resetreq|{ip}"
        entry = dict(throttle.get(key) or {"failures": 0, "locked_until": 0})
        now = int(time.time())
        if int(entry.get("locked_until") or 0) > now:
            return False
        entry["failures"] = int(entry.get("failures") or 0) + 1
        if entry["failures"] >= RESET_EMAIL_MAX:
            entry["locked_until"] = now + RESET_EMAIL_WINDOW
            entry["failures"] = 0
        throttle[key] = entry
        self.state.set("login_throttle", throttle)
        return True

    def csrf_token(self, session_token: str) -> str:
        return hmac.new(b"convertarr-csrf", session_token.encode("utf-8"), hashlib.sha256).hexdigest()

    def csrf_valid(self, session_token: str | None, presented: str | None) -> bool:
        if not session_token or not presented:
            return False
        return hmac.compare_digest(self.csrf_token(session_token), presented)
