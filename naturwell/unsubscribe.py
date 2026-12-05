"""Recipient opt-out: signed unsubscribe tokens, mail footer and List-Unsubscribe headers.

Every live outreach mail carries:
- a ``List-Unsubscribe`` header with a ``mailto:`` address (always) and, when
  ``PUBLIC_BASE_URL`` and a signing secret are configured, an HTTPS link plus
  ``List-Unsubscribe-Post`` for RFC 8058 one-click unsubscribe;
- a short footer in the mail's language telling the reader how to opt out.

Tokens are HMAC-SHA256 over the normalised recipient address, so a link can
only ever suppress the address it was issued for.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import urllib.parse

from .config import Settings

_TOKEN_CONTEXT = b"naturwell-unsubscribe-v1:"


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64d(data: str) -> bytes:
    return base64.urlsafe_b64decode((data + "=" * (-len(data) % 4)).encode("ascii"))


def _normalise(email: str) -> str:
    return (email or "").strip().lower()


def make_token(email: str, secret: str) -> str:
    if not secret:
        raise ValueError("UNSUBSCRIBE_SECRET_MISSING")
    addr = _normalise(email)
    if "@" not in addr:
        raise ValueError("INVALID_EMAIL")
    payload = _b64e(addr.encode("utf-8"))
    sig = hmac.new(secret.encode("utf-8"), _TOKEN_CONTEXT + payload.encode("ascii"), hashlib.sha256).digest()
    return f"{payload}.{_b64e(sig)}"


def verify_token(token: str, secret: str) -> str | None:
    """Return the address a valid token was issued for, else None."""
    if not token or not secret or token.count(".") != 1:
        return None
    payload, sig = token.split(".", 1)
    try:
        expected = _b64e(
            hmac.new(secret.encode("utf-8"), _TOKEN_CONTEXT + payload.encode("ascii"), hashlib.sha256).digest()
        )
    except UnicodeEncodeError:
        return None
    if not hmac.compare_digest(sig.encode("ascii", "ignore"), expected.encode("ascii")):
        return None
    try:
        addr = _b64d(payload).decode("utf-8")
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return None
    return addr if "@" in addr else None


def unsubscribe_url(settings: Settings, email: str) -> str | None:
    if not (settings.public_base_url.startswith("https://") and settings.unsubscribe_secret):
        return None
    token = make_token(email, settings.unsubscribe_secret)
    return f"{settings.public_base_url}/unsubscribe?t={urllib.parse.quote(token)}"


def unsubscribe_mailto(settings: Settings) -> str:
    return f"mailto:{settings.hostinger_email}?subject=unsubscribe"


_FOOTERS = {
    "de": "Wenn Sie keine weiteren Nachrichten von uns wünschen, {action}.",
    "en": "If you do not wish to hear from us again, {action}.",
    "tr": "Bizden başka mesaj almak istemiyorsanız {action}.",
}
_ACTION_LINK = {
    "de": "klicken Sie hier: {url}",
    "en": "unsubscribe here: {url}",
    "tr": "buradan çıkabilirsiniz: {url}",
}
_ACTION_REPLY = {
    "de": "antworten Sie einfach mit „Abmelden“",
    "en": "simply reply with \"unsubscribe\"",
    "tr": "bu e-postayı \"abonelikten çık\" yazarak yanıtlayın",
}


def build_footer(settings: Settings, email: str, language: str) -> str:
    lang = language if language in _FOOTERS else "en"
    url = unsubscribe_url(settings, email)
    action = _ACTION_LINK[lang].format(url=url) if url else _ACTION_REPLY[lang]
    return "\n\n--\n" + _FOOTERS[lang].format(action=action)


def list_unsubscribe_headers(settings: Settings, email: str) -> dict[str, str]:
    targets = []
    url = unsubscribe_url(settings, email)
    if url:
        targets.append(f"<{url}>")
    targets.append(f"<{unsubscribe_mailto(settings)}>")
    headers = {"List-Unsubscribe": ", ".join(targets)}
    if url:
        headers["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    return headers
