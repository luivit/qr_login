"""HTTP endpoints and pages for QR Login."""

import logging
import secrets
import time
from pathlib import Path
from urllib.parse import urlparse

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.helpers.network import NoURLAvailableError, get_url

from .approval import (
    STATUS_APPROVED,
    STATUS_DENIED,
    STATUS_ERROR,
    async_issue_token,
    claim_session,
    discard_session,
    revoke_session_token,
)
from .auth_util import async_resolve_user, is_local_ip
from .const import (
    CHANNEL_NOTIFY,
    CHANNEL_QR,
    CONF_CHANNEL,
    CONF_DEFAULT_CHANNEL,
    CONF_ENABLED_CHANNELS,
    CONF_LOCAL_NETWORK_ONLY,
    CONF_NOTIFY_TARGET,
    CONF_RECAPTCHA_SECRET_KEY,
    CONF_RECAPTCHA_SITE_KEY,
    CONF_SESSION_TIMEOUT,
    CONF_TARGET_USER,
    CONF_USER_MAPPINGS,
    DEFAULT_CHANNEL,
    DEFAULT_ENABLED_CHANNELS,
    DEFAULT_SESSION_TIMEOUT,
    DOMAIN,
    VALID_CHANNELS,
)
from .notify_channel import send_approval_notification
from .session import QRLoginSession, hash_secret, new_match_choices, record_outcome

_LOGGER = logging.getLogger(__name__)

WWW_DIR = Path(__file__).parent / "www"

NO_STORE = {"Cache-Control": "no-store"}

# The pages only talk to this instance; reCAPTCHA is the one third party
# and only when configured.
_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://www.google.com/recaptcha/ "
    "https://www.gstatic.com/recaptcha/; "
    "frame-src https://www.google.com/recaptcha/ https://recaptcha.google.com/recaptcha/; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'self'"
)

PAGE_HEADERS = {
    "Cache-Control": "no-cache",
    "Content-Security-Policy": _CSP,
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


def _get_data(hass: HomeAssistant):
    """Return the single QrLoginData holder, or None before setup."""
    return hass.data.get(DOMAIN)


async def _read_json_object(request: web.Request) -> dict | None:
    """Parse a request body that must be a JSON object."""
    try:
        payload = await request.json()
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def _clean_str(value, max_length: int = 255) -> str:
    """Coerce an untrusted JSON value to a bounded, stripped string."""
    if not isinstance(value, str):
        return ""
    return value.strip()[:max_length]


def _known_netlocs(hass: HomeAssistant) -> set[str]:
    """Hosts Home Assistant is configured to be reached at."""
    result = set()
    for prefer_external in (False, True):
        try:
            url = get_url(hass, prefer_external=prefer_external)
        except NoURLAvailableError:
            continue
        netloc = urlparse(url).netloc
        if netloc:
            result.add(netloc.casefold())
    return result


def _origin_from_request(request: web.Request) -> str:
    """Return the origin the page was served from, used as token client_id.

    Origin and Referer are attacker-controlled, so only accept a value
    pointing at the host this request was addressed to, or at one of the
    URLs Home Assistant is configured with (reverse proxies may rewrite
    the Host header).
    """
    candidate = request.headers.get("Origin") or request.headers.get("Referer")
    if not candidate:
        return ""
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    netloc = parsed.netloc.casefold()
    allowed = _known_netlocs(request.app["hass"])
    if request.host:
        allowed.add(request.host.casefold())
    if netloc not in allowed:
        _LOGGER.debug("Origin '%s' does not match this instance, ignoring it", candidate)
        return ""
    return f"{parsed.scheme}://{parsed.netloc}/"


async def _session_access(
    hass: HomeAssistant, approver, session: QRLoginSession
):
    """Decide whether an authenticated user may see and act on a session.

    Returns (allowed, target_user). Admins may act on anything; for a
    mapped request, the target account and the owner of the mapped device
    may too; an unmapped request is always approved for the approver's own
    account, so any user may handle it.
    """
    if session.target_from_mapping and session.target_user:
        user = await async_resolve_user(hass, session.target_user)
        allowed = approver.is_admin or (
            user is not None
            and approver.id in (user.id, session.notify_user_id)
        )
        return allowed, user
    return True, approver


class QRLoginStartView(HomeAssistantView):
    url = "/api/qr_login/start"
    name = "api:qr_login:start"
    requires_auth = False

    async def post(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        data = _get_data(hass)

        if data is None or not data.config.get("enabled", True):
            return self.json({"error": "disabled"}, status_code=503)

        client_ip = request.remote or "unknown"

        if data.config.get(CONF_LOCAL_NETWORK_ONLY) and not is_local_ip(client_ip):
            return self.json({"error": "local_network_only"}, status_code=403)

        if not data.rate_limiter.check_ip_limit(client_ip):
            return self.json(
                {
                    "error": "rate_limited",
                    "retry_after": data.rate_limiter.ip_window,
                },
                status_code=429,
            )

        payload = await _read_json_object(request)
        if payload is None:
            return self.json({"error": "invalid_json"}, status_code=400)

        username = _clean_str(payload.get("username"))
        requested_channel = payload.get("channel")
        recaptcha_token = payload.get("recaptcha_token")

        if data.config.get(CONF_RECAPTCHA_SECRET_KEY):
            from .recaptcha import verify_recaptcha

            if not isinstance(recaptcha_token, str) or not recaptcha_token:
                return self.json({"error": "recaptcha_required"}, status_code=400)
            if not await verify_recaptcha(hass, recaptcha_token, request):
                return self.json({"error": "recaptcha_failed"}, status_code=400)

        # Counted only after reCAPTCHA, so bots that fail it cannot use up
        # the shared quota and lock everyone out.
        if not data.rate_limiter.check_global_limit():
            return self.json(
                {
                    "error": "rate_limited_global",
                    "retry_after": data.rate_limiter.global_window,
                },
                status_code=429,
            )

        user_mappings = data.config.get(CONF_USER_MAPPINGS, {})
        mapping = user_mappings.get(username) if username else None

        enabled_channels = data.config.get(
            CONF_ENABLED_CHANNELS, DEFAULT_ENABLED_CHANNELS
        )
        if (
            requested_channel in VALID_CHANNELS
            and requested_channel in enabled_channels
        ):
            channel = requested_channel
        else:
            channel = data.config.get(CONF_DEFAULT_CHANNEL, DEFAULT_CHANNEL)
            if channel not in enabled_channels:
                channel = enabled_channels[0] if enabled_channels else CHANNEL_QR

        public_channel = channel

        target_user = ""
        target_from_mapping = False
        notify_target = ""
        if mapping:
            target_user = mapping.get(CONF_TARGET_USER) or ""
            target_from_mapping = bool(target_user)
            notify_target = mapping.get(CONF_NOTIFY_TARGET) or ""
            mapped_channel = mapping.get(CONF_CHANNEL)
            # A channel the administrator disabled stays disabled, mapping
            # or not.
            if mapped_channel in VALID_CHANNELS and mapped_channel in enabled_channels:
                channel = mapped_channel

        session_id = secrets.token_urlsafe(24)
        poll_secret = secrets.token_urlsafe(32)
        match_code, match_choices = new_match_choices()

        session = QRLoginSession(
            session_id=session_id,
            username=username,
            target_user=target_user,
            notify_target=notify_target,
            channel=channel,
            public_channel=public_channel,
            target_from_mapping=target_from_mapping,
            client_id=_origin_from_request(request),
            client_ip=client_ip,
            user_agent=_clean_str(request.headers.get("User-Agent")) or "unknown",
            expires_at=time.time()
            + data.config.get(CONF_SESSION_TIMEOUT, DEFAULT_SESSION_TIMEOUT),
            poll_secret_hash=hash_secret(poll_secret),
            match_code=match_code,
            match_choices=match_choices,
        )
        data.sessions[session_id] = session

        if mapping and notify_target and channel == CHANNEL_NOTIFY:
            cooldown_key = f"notify_{notify_target}"
            if data.rate_limiter.check_notification_cooldown(cooldown_key):
                # Sent in the background so the response time does not tell
                # mapped usernames apart from unknown ones.
                hass.async_create_task(_async_notify(hass, session))

        return self.json(
            {
                "status": "pending",
                "session_id": session_id,
                "poll_secret": poll_secret,
                "match_code": match_code,
                "channel": public_channel,
                "expires_in": data.config.get(
                    CONF_SESSION_TIMEOUT, DEFAULT_SESSION_TIMEOUT
                ),
            },
            headers=NO_STORE,
        )


async def _async_notify(hass: HomeAssistant, session: QRLoginSession) -> None:
    try:
        await send_approval_notification(hass, session)
    except Exception:
        _LOGGER.warning(
            "Could not send the approval notification to %s",
            session.notify_target,
            exc_info=True,
        )


class QRLoginStatusView(HomeAssistantView):
    """Polled by the requesting browser.

    Tokens go only to the holder of the poll secret, which /start returned
    to that browser alone: the session id in the QR code is not enough.
    """

    url = "/api/qr_login/status"
    name = "api:qr_login:status"
    requires_auth = False

    async def post(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        data = _get_data(hass)

        payload = await _read_json_object(request)
        if payload is None:
            return self.json({"error": "invalid_json"}, status_code=400)

        session_id = payload.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return self.json({"error": "session_id_required"}, status_code=400)

        if data is None:
            return self.json({"error": "session_not_found"}, status_code=404)

        if not data.config.get("enabled", True):
            return self.json({"error": "disabled"}, status_code=503)

        session = data.sessions.get(session_id)
        if session is None or not session.check_poll_secret(payload.get("poll_secret")):
            return self.json({"error": "session_not_found"}, status_code=404)

        if session.is_expired():
            discard_session(hass, data, session_id, "expired")
            return self.json({"status": "expired"}, headers=NO_STORE)

        if session.status in (STATUS_APPROVED, STATUS_DENIED, STATUS_ERROR):
            data.sessions.pop(session_id, None)
            result = session.to_public_dict(
                include_tokens=(session.status == STATUS_APPROVED)
            )
            # Delivered: the browser owns the token now, drop our copy.
            session.access_token = None
            session.refresh_token = None
            session.refresh_token_id = None
            return self.json(result, headers=NO_STORE)

        return self.json(session.to_public_dict(), headers=NO_STORE)


class QRLoginSessionInfoView(HomeAssistantView):
    """Request details for the approver.

    Authenticated on purpose: the anonymous /status endpoint must not
    disclose which account a request maps to.
    """

    url = "/api/qr_login/session"
    name = "api:qr_login:session"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        data = _get_data(hass)
        session_id = request.query.get("session_id")

        if not session_id:
            return self.json({"error": "session_id_required"}, status_code=400)

        if data is None or not data.config.get("enabled", True):
            return self.json({"error": "disabled"}, status_code=503)

        session = data.sessions.get(session_id)
        if session is None:
            return self.json({"error": "session_not_found"}, status_code=404)

        if session.is_expired():
            discard_session(hass, data, session_id, "expired")
            return self.json({"status": "expired"})

        approver = request["hass_user"]
        allowed, user = await _session_access(hass, approver, session)
        if not allowed:
            return self.json({"error": "admin_required"}, status_code=403)

        details = session.to_detail_dict()
        details["match_choices"] = list(session.match_choices)
        if user is not None:
            details["target_user_name"] = user.name or user.id
        else:
            details["target_user_name"] = session.target_user

        return self.json(details, headers=NO_STORE)


class QRLoginSessionsView(HomeAssistantView):
    """Admin-only overview of the requests currently in flight."""

    url = "/api/qr_login/sessions"
    name = "api:qr_login:sessions"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        data = _get_data(hass)

        if not request["hass_user"].is_admin:
            return self.json({"error": "admin_required"}, status_code=403)

        if data is None:
            return self.json({"error": "not_initialized"}, status_code=503)

        names = {
            user.id: user.name
            for user in await hass.auth.async_get_users()
            if user.name
        }

        sessions = []
        for session in list(data.sessions.values()):
            # Pending only: a resolved session would make the cancel button
            # look like a no-op, since the row would simply reappear.
            if session.is_expired() or session.status != "pending":
                continue
            details = session.to_detail_dict()
            details["target_user_name"] = names.get(
                session.target_user, session.target_user
            )
            sessions.append(details)

        sessions.sort(key=lambda item: item["age"])

        now = time.time()
        history = []
        for entry in data.history:
            item = dict(entry)
            item["target_user_name"] = names.get(
                entry["target_user"], entry["target_user"]
            )
            item["age"] = max(0, int(now - entry["at"]))
            history.append(item)

        return self.json(
            {
                "enabled": data.config.get("enabled", True),
                "sessions": sessions,
                "history": history,
            }
        )


class QRLoginSessionCancelView(HomeAssistantView):
    """Admin-only cancellation of a request in flight."""

    url = "/api/qr_login/sessions/{session_id}"
    name = "api:qr_login:session_cancel"
    requires_auth = True

    async def delete(self, request: web.Request, session_id: str) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        data = _get_data(hass)

        if not request["hass_user"].is_admin:
            return self.json({"error": "admin_required"}, status_code=403)

        if data is None:
            return self.json({"error": "not_initialized"}, status_code=503)

        session = data.sessions.get(session_id)
        if session is None:
            return self.json({"error": "session_not_found"}, status_code=404)

        # Also covers a session being approved right now: the issuing code
        # sees the status change and revokes the token it just created.
        session.status = STATUS_DENIED
        revoke_session_token(hass, session)

        admin_label = request["hass_user"].name or request["hass_user"].id
        record_outcome(data, session, "cancelled", admin_label)

        _LOGGER.info(
            "QR Login session %s cancelled by '%s'", session.short_id, admin_label
        )
        return self.json({"status": "denied"})


class QRLoginApproveView(HomeAssistantView):
    url = "/api/qr_login/approve"
    name = "api:qr_login:approve"
    requires_auth = True

    async def post(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        data = _get_data(hass)

        if data is None or not data.config.get("enabled", True):
            return self.json({"error": "disabled"}, status_code=503)

        payload = await _read_json_object(request)
        if payload is None:
            return self.json({"error": "invalid_json"}, status_code=400)

        session_id = payload.get("session_id")
        action = payload.get("action")

        if not isinstance(session_id, str) or not session_id:
            return self.json({"error": "invalid_request"}, status_code=400)
        if action not in ("approve", "deny"):
            return self.json({"error": "invalid_request"}, status_code=400)

        session = data.sessions.get(session_id)
        if session is None:
            return self.json({"error": "session_not_found"}, status_code=404)

        if session.is_expired():
            discard_session(hass, data, session_id, "expired")
            return self.json({"status": "expired"})

        approver = request["hass_user"]
        approver_label = approver.name or approver.id

        allowed, user = await _session_access(hass, approver, session)
        if not allowed:
            _LOGGER.warning(
                "User '%s' may not handle QR Login session %s for another account",
                approver_label,
                session.short_id,
            )
            return self.json({"error": "admin_required"}, status_code=403)

        # Claimed synchronously: a concurrent approval, denial or
        # cancellation can no longer slip in while the token is created.
        if not claim_session(session):
            return self.json({"error": "session_already_processed"}, status_code=400)

        if action == "deny":
            session.status = STATUS_DENIED
            record_outcome(data, session, STATUS_DENIED, approver_label)
            return self.json({"status": "denied"})

        if not session.check_match_code(payload.get("match_code")):
            # One attempt only, so the code cannot be guessed by retrying.
            session.status = STATUS_DENIED
            record_outcome(
                data, session, STATUS_DENIED, f"{approver_label} (wrong code)"
            )
            return self.json({"error": "wrong_match_code"}, status_code=400)

        if user is None:
            session.status = STATUS_ERROR
            record_outcome(data, session, STATUS_ERROR, approver_label)
            return self.json({"error": "target_user_not_found"}, status_code=404)

        if not session.target_from_mapping:
            session.target_user = user.id

        error = await async_issue_token(hass, data, session, user, approver_label)
        if error is not None:
            status = 403 if error == "local_only_user" else 400
            if error == "token_creation_failed":
                status = 500
            return self.json({"error": error}, status_code=status)

        return self.json(
            {
                "status": "approved",
                "target_user": session.target_user,
                "target_user_name": user.name or session.target_user,
            }
        )


def _page_response(name: str) -> web.FileResponse:
    return web.FileResponse(WWW_DIR / name, headers=PAGE_HEADERS)


class QRLoginStartPageView(HomeAssistantView):
    url = "/qr_login/start"
    name = "qr_login:start_page"
    requires_auth = False

    async def get(self, request: web.Request) -> web.StreamResponse:
        return _page_response("qr_login_start.html")


class QRLoginApprovePageView(HomeAssistantView):
    url = "/qr_login/approve"
    name = "qr_login:approve_page"
    requires_auth = False

    async def get(self, request: web.Request) -> web.StreamResponse:
        return _page_response("qr_login_approve.html")


class QRLoginSessionsPageView(HomeAssistantView):
    """The admin panel page. Its data comes from the admin-only API."""

    url = "/qr_login/sessions"
    name = "qr_login:sessions_page"
    requires_auth = False

    async def get(self, request: web.Request) -> web.StreamResponse:
        return _page_response("qr_login_sessions.html")


class QRLoginAssetView(HomeAssistantView):
    """Serve the static assets bundled with the component."""

    url = "/qr_login/static/{filename}"
    name = "qr_login:static"
    requires_auth = False

    _ALLOWED = {
        "qrcode.min.js": "application/javascript",
        "i18n.js": "application/javascript",
    }

    async def get(self, request: web.Request, filename: str) -> web.StreamResponse:
        content_type = self._ALLOWED.get(filename)
        if content_type is None:
            return web.Response(text="Not found", status=404)

        return web.FileResponse(
            WWW_DIR / "static" / filename,
            headers={
                "Content-Type": content_type,
                "Cache-Control": "public, max-age=3600",
                "X-Content-Type-Options": "nosniff",
            },
        )


class QRLoginPublicConfigView(HomeAssistantView):
    url = "/api/qr_login/config"
    name = "api:qr_login:config"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        data = _get_data(request.app["hass"])
        if data is None:
            return self.json(
                {"error": "not_initialized"}, status_code=503
            )

        return self.json(
            {
                "enabled_channels": data.config.get(
                    CONF_ENABLED_CHANNELS, DEFAULT_ENABLED_CHANNELS
                ),
                "recaptcha_site_key": data.config.get(
                    CONF_RECAPTCHA_SITE_KEY, ""
                ),
                "default_channel": data.config.get(
                    CONF_DEFAULT_CHANNEL, DEFAULT_CHANNEL
                ),
            }
        )
