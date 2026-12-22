"""Server-side reCAPTCHA v3 verification."""

import logging
from urllib.parse import urlparse

import aiohttp
from aiohttp import web

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.network import NoURLAvailableError, get_url

from .const import (
    CONF_RECAPTCHA_SECRET_KEY,
    CONF_RECAPTCHA_THRESHOLD,
    DEFAULT_RECAPTCHA_THRESHOLD,
    DOMAIN,
    MIN_RECAPTCHA_THRESHOLD,
    RECAPTCHA_ACTION,
)

_LOGGER = logging.getLogger(__name__)

RECAPTCHA_VERIFY_URL = "https://www.google.com/recaptcha/api/siteverify"


def _expected_hostnames(hass: HomeAssistant, request: web.Request | None) -> set[str]:
    """Hostnames a genuine token for this instance can be issued on."""
    names = set()
    if request is not None and request.url.host:
        names.add(request.url.host.strip("[]").casefold())
    for prefer_external in (False, True):
        try:
            host = urlparse(get_url(hass, prefer_external=prefer_external)).hostname
        except NoURLAvailableError:
            continue
        if host:
            names.add(host.casefold())
    return names


async def verify_recaptcha(
    hass: HomeAssistant, token: str, request: web.Request | None = None
) -> bool:
    """Verify a reCAPTCHA v3 token server-side using HA's shared session.

    Fails closed: any error, missing score, wrong action or foreign
    hostname rejects the request.
    """
    data = hass.data.get(DOMAIN)
    if data is None:
        return False

    config = data.config
    secret_key = config.get(CONF_RECAPTCHA_SECRET_KEY)
    threshold = max(
        float(config.get(CONF_RECAPTCHA_THRESHOLD, DEFAULT_RECAPTCHA_THRESHOLD)),
        MIN_RECAPTCHA_THRESHOLD,
    )

    if not secret_key:
        return True

    session = async_get_clientsession(hass)
    try:
        async with session.post(
            RECAPTCHA_VERIFY_URL,
            data={"secret": secret_key, "response": token},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            result = await resp.json()

        if not result.get("success", False):
            _LOGGER.debug(
                "reCAPTCHA rejected: %s", result.get("error-codes")
            )
            return False

        action = result.get("action")
        if action != RECAPTCHA_ACTION:
            _LOGGER.warning(
                "reCAPTCHA token has unexpected action '%s' (expected '%s')",
                action,
                RECAPTCHA_ACTION,
            )
            return False

        hostname = (result.get("hostname") or "").casefold()
        expected = _expected_hostnames(hass, request)
        if expected and hostname not in expected:
            _LOGGER.warning(
                "reCAPTCHA token was issued for hostname '%s', not this instance",
                hostname,
            )
            return False

        score = result.get("score")
        if not isinstance(score, (int, float)) or score < threshold:
            _LOGGER.debug(
                "reCAPTCHA score %s below threshold %.2f", score, threshold
            )
            return False

        return True
    except Exception:
        _LOGGER.warning("reCAPTCHA verification failed", exc_info=True)
        return False
