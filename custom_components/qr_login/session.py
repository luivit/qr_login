"""Pending login sessions and their outcome history."""

import hashlib
import hmac
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

HISTORY_SIZE = 25
MATCH_CHOICES = 3


def record_outcome(data, session, outcome: str, decided_by: str = "") -> None:
    """Append a request's outcome to the in-memory history, once."""
    if session.recorded:
        return
    session.recorded = True
    data.history.appendleft(session.to_history_dict(outcome, decided_by))


def new_history() -> deque:
    return deque(maxlen=HISTORY_SIZE)


def hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def new_match_choices() -> tuple[str, list[str]]:
    """Return a two-digit verification code and shuffled distinct choices.

    The requesting browser shows the code; the approver has to pick it among
    decoys, so a blind "Approve" tap on an unsolicited request fails.
    """
    rng = secrets.SystemRandom()
    choices = rng.sample(range(10, 100), MATCH_CHOICES)
    code = str(choices[0])
    shuffled = [str(c) for c in choices]
    rng.shuffle(shuffled)
    return code, shuffled


@dataclass
class QRLoginSession:
    session_id: str
    username: str
    target_user: str
    notify_target: str
    channel: str
    client_ip: str
    user_agent: str
    expires_at: float
    public_channel: str = ""
    # Only an admin-configured mapping may retarget the token; a username
    # typed by the anonymous requester must never be trusted as a target.
    target_from_mapping: bool = False
    client_id: str = ""
    status: str = "pending"
    access_token: str | None = None
    refresh_token: str | None = None
    refresh_token_id: str | None = None
    token_expires_in: int = 1800
    created_at: float = field(default_factory=time.time)
    recorded: bool = False
    # Secret only the requesting browser holds: required to collect tokens.
    poll_secret_hash: str = ""
    # Secret only the notified device receives: required to approve by push.
    approval_nonce: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    # HA user owning the mobile_app registration the push was sent to.
    notify_user_id: str = ""
    notified: bool = False
    match_code: str = ""
    match_choices: list[str] = field(default_factory=list)

    @property
    def short_id(self) -> str:
        """Log-safe prefix of the session id."""
        return self.session_id[:6] + "…"

    def is_expired(self) -> bool:
        return time.time() > self.expires_at

    def expires_in(self) -> int:
        return max(0, int(self.expires_at - time.time()))

    def age(self) -> int:
        return max(0, int(time.time() - self.created_at))

    def check_poll_secret(self, value: Any) -> bool:
        if not isinstance(value, str) or not value or not self.poll_secret_hash:
            return False
        return hmac.compare_digest(hash_secret(value), self.poll_secret_hash)

    def check_match_code(self, value: Any) -> bool:
        if not isinstance(value, str) or not self.match_code:
            return False
        return hmac.compare_digest(value, self.match_code)

    def check_approval_nonce(self, value: str) -> bool:
        return bool(value) and hmac.compare_digest(value, self.approval_nonce)

    def to_public_dict(self, include_tokens: bool = False) -> dict[str, Any]:
        """Payload for the anonymous requester polling /status.

        Deliberately free of username, target account, IP and user agent.
        """
        payload: dict[str, Any] = {
            "status": self.status,
            "channel": self.public_channel or self.channel,
            "expires_in": self.expires_in(),
        }
        if include_tokens:
            payload["access_token"] = self.access_token
            payload["refresh_token"] = self.refresh_token
            payload["token_expires_in"] = self.token_expires_in
        return payload

    def to_history_dict(self, outcome: str, decided_by: str = "") -> dict[str, Any]:
        """Compact, token-free record of how a request ended."""
        return {
            "session_id": self.session_id,
            "outcome": outcome,
            "at": time.time(),
            "username": self.username,
            "target_user": self.target_user,
            "target_from_mapping": self.target_from_mapping,
            "channel": self.channel,
            "client_ip": self.client_ip,
            "decided_by": decided_by,
        }

    def to_detail_dict(self) -> dict[str, Any]:
        """Payload for the authenticated approver reviewing the request."""
        return {
            "session_id": self.session_id,
            "status": self.status,
            "username": self.username,
            "target_user": self.target_user,
            "target_from_mapping": self.target_from_mapping,
            "channel": self.channel,
            "client_ip": self.client_ip,
            "user_agent": self.user_agent,
            "expires_in": self.expires_in(),
            "age": self.age(),
        }
