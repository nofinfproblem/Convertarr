"""Ombi webhook receiver.

Ombi (your Ombi server) POSTs request events to
/webhook/ombi. The shared secret is the Application Token from
Ombi's Settings -> Webhook form; it is generated here, shown in
Config -> Connections -> Ombi, and pasted into Ombi by the user.

Token transport varies by Ombi version, so the receiver accepts
the token from the X-Application-Token / Application-Token /
X-Ombi-Token header, an Authorization Bearer header, a ?token=
query parameter, or a JSON field (applicationToken / token /
ApplicationToken). Comparison is constant-time.

Phase 1 scope: record events and badge matching library titles
"Requested" in Up Next / Needs Attention. Encoder-side queue
priority for requested titles is a later phase.
"""
from __future__ import annotations

import hmac
import re
import secrets as pysecrets
from datetime import datetime, timezone

MAX_EVENTS = 200


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()


def _norm_title(value: str) -> str:
    text = str(value or "").lower()
    text = re.sub(r"\(\d{4}\)", " ", text)          # drop (year)
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    return " ".join(text.split())


class OmbiReceiver:
    def __init__(self, app_state, log_action=None):
        self.app_state = app_state
        self._log = log_action or (lambda _msg: None)

    # -- state ---------------------------------------------------------
    def _state(self) -> dict:
        return dict(self.app_state.get("ombi") or {})

    def _save(self, state: dict) -> None:
        self.app_state.set("ombi", state)

    @property
    def enabled(self) -> bool:
        return bool(self._state().get("enabled"))

    @property
    def token(self) -> str:
        return str(self._state().get("token") or "")

    def events(self) -> list[dict]:
        return list(self._state().get("events") or [])

    # -- admin -----------------------------------------------------------
    def enable(self) -> dict:
        state = self._state()
        state["enabled"] = True
        if not state.get("token"):
            state["token"] = pysecrets.token_urlsafe(32)
        state.setdefault("events", [])
        self._save(state)
        self._log("Ombi webhook receiver enabled (token generated if it was missing).")
        return {"ok": True, "message": "Ombi receiver enabled. Paste the endpoint and token into Ombi (Settings → Webhook), enable it there, and send a test."}

    def disable(self) -> dict:
        state = self._state()
        state["enabled"] = False
        self._save(state)
        self._log("Ombi webhook receiver disabled.")
        return {"ok": True, "message": "Ombi receiver disabled. Incoming webhooks are refused until it is enabled again."}

    def regenerate(self) -> dict:
        state = self._state()
        state["token"] = pysecrets.token_urlsafe(32)
        state["enabled"] = True
        state.setdefault("events", [])
        self._save(state)
        self._log("Ombi webhook token regenerated (the old token stops working immediately).")
        return {"ok": True, "message": "New Ombi token generated. Update Ombi's Webhook settings — the old token no longer works."}

    # -- webhook ---------------------------------------------------------
    def _token_ok(self, candidates) -> bool:
        expected = self.token
        if not expected:
            return False
        for candidate in candidates:
            if candidate and hmac.compare_digest(str(candidate), expected):
                return True
        return False

    def handle(self, headers, query: dict, payload) -> tuple[int, dict]:
        """Process one webhook POST. Returns (http_status, json_body)."""
        if not self.enabled:
            return 403, {"ok": False, "error": "Ombi receiver is disabled in Convertarr Config → Connections."}
        payload = payload if isinstance(payload, dict) else {}
        candidates = [
            headers.get("X-Application-Token"),
            headers.get("Application-Token"),
            headers.get("X-Ombi-Token"),
            (query.get("token") or [None])[0] if isinstance(query.get("token"), list) else query.get("token"),
            payload.get("applicationToken"),
            payload.get("ApplicationToken"),
            payload.get("token"),
        ]
        auth = str(headers.get("Authorization") or "")
        if auth.lower().startswith("bearer "):
            candidates.append(auth[7:].strip())
        if not self._token_ok(candidates):
            self._log("Ombi webhook refused: application token missing or wrong.")
            return 401, {"ok": False, "error": "Invalid application token."}
        event = self._event_from(payload)
        state = self._state()
        events = list(state.get("events") or [])
        events.append(event)
        state["events"] = events[-MAX_EVENTS:]
        self._save(state)
        if event["notification_type"].lower() == "test":
            self._log("Ombi webhook test received — connection verified.")
            return 200, {"ok": True, "message": "Test received. Convertarr's Ombi receiver is connected."}
        self._log(f"Ombi request event: {event['notification_type']} — {event['title'] or '(untitled)'}")
        return 200, {"ok": True, "recorded": event["title"]}

    @staticmethod
    def _event_from(payload: dict) -> dict:
        def pick(*keys):
            for k in keys:
                v = payload.get(k)
                if v not in (None, ""):
                    return v
            return ""
        return {
            "received_at": _now_iso(),
            "notification_type": str(pick("notificationType", "NotificationType", "type") or "request"),
            "title": str(pick("subject", "Subject", "title", "Title", "name") or ""),
            "media_type": str(pick("mediaType", "MediaType") or ""),
            "tmdb_id": pick("tmdbId", "TmdbId", "tmdb_id"),
            "tvdb_id": pick("tvdbId", "TvdbId", "tvdb_id"),
            "request_id": pick("requestId", "RequestId"),
        }

    # -- matching ---------------------------------------------------------
    def requested_titles(self) -> set[str]:
        titles = set()
        for e in self.events():
            ntype = str(e.get("notification_type") or "").lower()
            if ntype == "test":
                continue
            norm = _norm_title(e.get("title") or "")
            if norm:
                titles.add(norm)
        return titles

    def is_requested(self, *, title: str = "", path: str = "") -> bool:
        """True when a recorded Ombi request matches this title/path."""
        wanted = self.requested_titles()
        if not wanted:
            return False
        if title and _norm_title(title) in wanted:
            return True
        if path:
            parts = [p for p in re.split(r"[\\/]+", str(path)) if p]
            for part in parts:
                if _norm_title(part) in wanted:
                    return True
            # File names carry episode suffixes; a title prefix match
            # on the normalized file stem still counts.
            if parts:
                stem = _norm_title(re.sub(r"\.[a-z0-9]{2,4}$", "", parts[-1], flags=re.I))
                for w in wanted:
                    if stem.startswith(w):
                        return True
        return False
