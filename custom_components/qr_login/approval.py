"""Token issuance and session teardown shared by the web and push paths."""

import logging
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant

from .auth_util import async_create_token_for_user, revoke_refresh_token
from .session import QRLoginSession, record_outcome

if TYPE_CHECKING:
    from homeassistant.auth.models import User

_LOGGER = logging.getLogger(__name__)

STATUS_PENDING = "pending"
STATUS_PROCESSING = "processing"
STATUS_APPROVED = "approved"
STATUS_DENIED = "denied"
STATUS_ERROR = "error"


def claim_session(session: QRLoginSession) -> bool:
    """Atomically move a pending session to processing.

    Runs without awaiting, so on the event loop no other approval, denial
    or cancellation can interleave between the check and the update.
    """
    if session.status != STATUS_PENDING:
        return False
    session.status = STATUS_PROCESSING
    return True


def discard_session(hass: HomeAssistant, data, session_id: str, outcome: str = "") -> None:
    """Drop a session, revoking any token minted but never collected."""
    session = data.sessions.pop(session_id, None)
    if session is None:
        return
    if outcome:
        record_outcome(data, session, outcome)
    revoke_session_token(hass, session)


def revoke_session_token(hass: HomeAssistant, session: QRLoginSession) -> None:
    """Revoke the session's uncollected refresh token and forget it."""
    revoke_refresh_token(hass, session.refresh_token_id)
    session.refresh_token_id = None
    session.access_token = None
    session.refresh_token = None


def discard_all_sessions(hass: HomeAssistant, data) -> None:
    for session_id in list(data.sessions):
        discard_session(hass, data, session_id, "cancelled")


async def async_issue_token(
    hass: HomeAssistant,
    data,
    session: QRLoginSession,
    user: "User",
    decided_by: str,
) -> str | None:
    """Mint the token for a claimed session.

    Returns None on success, or an error code. The session must already be
    in processing state (see claim_session).
    """
    try:
        access_token, refresh_token, expires_in, token_id = (
            await async_create_token_for_user(
                hass,
                user,
                client_ip=session.client_ip,
                client_id=session.client_id or None,
            )
        )
    except PermissionError:
        _LOGGER.warning(
            "Account '%s' is local-only and the request for session %s does "
            "not come from the local network",
            user.name or user.id,
            session.short_id,
        )
        session.status = STATUS_ERROR
        record_outcome(data, session, STATUS_ERROR, decided_by)
        return "local_only_user"
    except Exception:
        _LOGGER.exception("Could not issue the token for session %s", session.short_id)
        session.status = STATUS_ERROR
        record_outcome(data, session, STATUS_ERROR, decided_by)
        return "token_creation_failed"

    # The session may have been cancelled, expired or the feature switched
    # off while the token was being created: never hand it out then.
    if (
        data.sessions.get(session.session_id) is not session
        or session.status != STATUS_PROCESSING
        or not data.config.get("enabled", True)
    ):
        revoke_refresh_token(hass, token_id)
        return "session_already_processed"

    session.access_token = access_token
    session.refresh_token = refresh_token
    session.refresh_token_id = token_id
    session.token_expires_in = expires_in
    session.status = STATUS_APPROVED
    record_outcome(data, session, STATUS_APPROVED, decided_by)
    return None
