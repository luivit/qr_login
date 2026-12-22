"""Actionable push notifications for approval requests."""

import logging
import secrets
import unicodedata

from homeassistant.core import Event, EventOrigin, HomeAssistant
from homeassistant.helpers.entity_registry import async_get as async_get_entity_registry
from homeassistant.util import slugify

try:
    # Private constant of the legacy notify platform, imported
    # defensively so its removal degrades to the slugify fallback below.
    from homeassistant.components.notify.legacy import NOTIFY_SERVICES
except ImportError:
    NOTIFY_SERVICES = "notify_services"

from .approval import (
    STATUS_DENIED,
    STATUS_ERROR,
    async_issue_token,
    claim_session,
    discard_session,
)
from .auth_util import async_resolve_user
from .const import (
    ACTION_APPROVE_PREFIX,
    ACTION_DENY_PREFIX,
    CHANNEL_NOTIFY,
    DOMAIN,
    EVENT_MOBILE_APP_NOTIFICATION_ACTION,
    NOTIFICATION_TAG,
)
from .session import QRLoginSession, record_outcome

_LOGGER = logging.getLogger(__name__)


def _mobile_app_entry(hass: HomeAssistant, entity_id: str):
    """Return the mobile_app config entry behind a notify entity."""
    if not entity_id:
        return None, None
    registry = async_get_entity_registry(hass)
    entry = registry.async_get(entity_id)
    if entry is None or entry.config_entry_id is None:
        return None, None
    config_entry = hass.config_entries.async_get_entry(entry.config_entry_id)
    if config_entry is None or config_entry.domain != "mobile_app":
        return entry, None
    return entry, config_entry


def _async_resolve_notify_service(
    hass: HomeAssistant, entity_id: str
) -> tuple[str | None, str | None]:
    """Resolve the per-device notify service and the owning HA user id.

    The service is named after the device registration, not the entity id,
    which can be renamed at any time, so match on the webhook id instead.
    """
    entry, config_entry = _mobile_app_entry(hass, entity_id)
    if entry is None or config_entry is None:
        return None, None

    user_id = config_entry.data.get("user_id")
    webhook_id = config_entry.data.get("webhook_id")
    for services in hass.data.get(NOTIFY_SERVICES, {}).values():
        for service in services:
            for name, target in getattr(service, "registered_targets", {}).items():
                if target == webhook_id:
                    return name, user_id

    device_name = config_entry.data.get("device_name")
    if entry.platform and device_name:
        return slugify(f"{entry.platform}_{device_name}"), user_id

    return None, user_id


_NOTIFICATION_STRINGS = {
    "en": {
        "title": "QR Login access request",
        "for_account": "Access requested for '{account}'",
        "username": "Requested username: {username}",
        "user_agent": "Device",
        "instructions": (
            "Tap the number shown on the screen requesting access. "
            "If you did not start this request, tap Reject."
        ),
        "deny": "Reject",
    },
    "it": {
        "title": "Richiesta accesso QR Login",
        "for_account": "Richiesta di accesso per '{account}'",
        "username": "Username richiesto: {username}",
        "user_agent": "Dispositivo",
        "instructions": (
            "Tocca il numero mostrato sullo schermo che chiede l'accesso. "
            "Se non hai avviato tu la richiesta, tocca Rifiuta."
        ),
        "deny": "Rifiuta",
    },
}


def _notification_strings(hass: HomeAssistant) -> dict[str, str]:
    """Pick the notification wording for the instance language."""
    language = (getattr(hass.config, "language", None) or "en").lower()
    return (
        _NOTIFICATION_STRINGS.get(language)
        or _NOTIFICATION_STRINGS.get(language.split("-")[0])
        or _NOTIFICATION_STRINGS["en"]
    )


def _safe_text(value: str, max_length: int) -> str:
    """Strip control characters from attacker-supplied text and bound it."""
    cleaned = "".join(
        ch if unicodedata.category(ch)[0] != "C" else " " for ch in value or ""
    )
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_length:
        cleaned = cleaned[: max_length - 1] + "…"
    return cleaned


async def send_approval_notification(
    hass: HomeAssistant, session: QRLoginSession
) -> None:
    """Send a push notification with number-matching approve actions."""
    service_name, user_id = _async_resolve_notify_service(hass, session.notify_target)
    if service_name is None or not user_id:
        _LOGGER.error(
            "No mobile_app notify service found for entity '%s' "
            "(renamed entity, or not a mobile_app one?)",
            session.notify_target,
        )
        return

    if not hass.services.has_service("notify", service_name):
        _LOGGER.error(
            "Notify service '%s' is not available for entity '%s'",
            service_name,
            session.notify_target,
        )
        return

    target_user = await async_resolve_user(hass, session.target_user)
    target_label = (
        target_user.name if target_user and target_user.name else session.target_user
    )

    strings = _notification_strings(hass)

    message = (
        f"{strings['for_account'].format(account=_safe_text(target_label, 64))}\n"
        f"{strings['username'].format(username=_safe_text(session.username, 32))}\n"
        f"IP: {session.client_ip}\n"
        f"{strings['user_agent']}: {_safe_text(session.user_agent, 80)}\n"
        f"{strings['instructions']}"
    )

    # Correct code plus one decoy: Android shows at most three actions.
    decoy = next(c for c in session.match_choices if c != session.match_code)
    numbers = [session.match_code, decoy]
    secrets.SystemRandom().shuffle(numbers)

    actions = [
        {
            "action": f"{ACTION_APPROVE_PREFIX}{session.approval_nonce}_{number}",
            "title": number,
        }
        for number in numbers
    ]
    actions.append(
        {
            "action": f"{ACTION_DENY_PREFIX}{session.approval_nonce}",
            "title": strings["deny"],
            "destructive": True,
        }
    )

    session.notify_user_id = user_id
    session.notified = True

    await hass.services.async_call(
        "notify",
        service_name,
        {
            "message": message,
            "title": strings["title"],
            "data": {"actions": actions, "tag": NOTIFICATION_TAG},
        },
        blocking=False,
    )


def _find_session_by_nonce(data, nonce: str) -> QRLoginSession | None:
    for session in data.sessions.values():
        if session.check_approval_nonce(nonce):
            return session
    return None


def async_setup_notification_listener(hass: HomeAssistant):
    """Listen for mobile_app_notification_action events."""

    async def handle_notification_action(event: Event) -> None:
        action = event.data.get("action")
        if not isinstance(action, str):
            return

        if action.startswith(ACTION_APPROVE_PREFIX):
            nonce, _, chosen = action[len(ACTION_APPROVE_PREFIX) :].rpartition("_")
            approve = True
        elif action.startswith(ACTION_DENY_PREFIX):
            nonce, chosen = action[len(ACTION_DENY_PREFIX) :], ""
            approve = False
        else:
            return

        data = hass.data.get(DOMAIN)
        if data is None or not nonce:
            return

        if not data.config.get("enabled", True):
            _LOGGER.warning("Approval action ignored: QR Login is disabled")
            return

        # The nonce is only ever sent to the notified device, never to the
        # requester, so knowing the session id is not enough to approve.
        session = _find_session_by_nonce(data, nonce)
        if session is None:
            return

        # The event must come from the companion app of the user the push
        # was sent to: mobile_app fires it as a remote event in the context
        # of the registration's owner. Anything else (another user's
        # registration, an automation, a script) is rejected.
        if (
            session.channel != CHANNEL_NOTIFY
            or not session.notified
            or not session.notify_user_id
            or event.origin != EventOrigin.remote
            or event.context.user_id != session.notify_user_id
        ):
            _LOGGER.warning(
                "Rejected QR Login notification action for session %s: it did "
                "not come from the notified device's owner",
                session.short_id,
            )
            return

        if session.is_expired():
            discard_session(hass, data, session.session_id, "expired")
            return

        if not claim_session(session):
            return

        decided_by = f"notification → {session.notify_target}"

        if not approve:
            session.status = STATUS_DENIED
            record_outcome(data, session, STATUS_DENIED, decided_by)
            return

        if not session.check_match_code(chosen):
            _LOGGER.warning(
                "Wrong verification code chosen for session %s: request rejected",
                session.short_id,
            )
            session.status = STATUS_DENIED
            record_outcome(data, session, STATUS_DENIED, f"{decided_by} (wrong code)")
            return

        if not (session.target_from_mapping and session.target_user):
            session.status = STATUS_ERROR
            record_outcome(data, session, STATUS_ERROR, decided_by)
            return

        user = await async_resolve_user(hass, session.target_user)
        if user is None:
            session.status = STATUS_ERROR
            record_outcome(data, session, STATUS_ERROR, decided_by)
            return

        await async_issue_token(hass, data, session, user, decided_by)

    return hass.bus.async_listen(
        EVENT_MOBILE_APP_NOTIFICATION_ACTION, handle_notification_action
    )
