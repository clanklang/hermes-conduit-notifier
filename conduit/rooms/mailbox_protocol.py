"""Validate mailbox addresses, sign requests and decode deliveries."""

from __future__ import annotations

import base64
import binascii
import hashlib
import ipaddress
import logging
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, TypeGuard

from ... import sealing  # ty: ignore[import-not-found]
from . import room_identity

logger = logging.getLogger(__name__)

DEFAULT_URL = "https://rooms.milim.dev"

SENDER_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")

INBOX_ID = re.compile(r"^[A-Za-z0-9_-]{43}\Z")

IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")

SEND_TOKEN = re.compile(r"^[\x21-\x7e]{1,512}\Z")

# The mailbox's own MAILBOX_REGISTRATION_TOKEN rule.
REGISTRATION_TOKEN = re.compile(r"^[\x21-\x7e]{16,256}\Z")

_NUMERIC_LABEL = re.compile(r"^(?:\d+|0[xX][0-9A-Fa-f]*)\Z")

_RETRYABLE_STATUSES = frozenset({429, 502, 503, 504, 507})


class MailboxError(Exception):
    def __init__(
        self, code: str, message: str, status: int = 0, server_time: float | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        # The answer's Date, for telling a skewed clock from a refusal.
        self.server_time = server_time

    @property
    def retryable(self) -> bool:
        """Whether the same request may work later without anything changed."""
        return (
            self.code in ("unreachable", "bad_answer", "clock_off")
            or self.status in _RETRYABLE_STATUSES
        )


@dataclass(frozen=True)
class Delivered:
    seq: int
    sender: str
    received_at: int
    body: bytes
    # How long it waited at the mailbox by the mailbox's clock: the read's
    # Date less ``received_at``, or None when the read had no Date.
    age: int | None = None


def base_url(value: Any) -> str:
    """``value`` as a mailbox URL: https at the root of an ASCII host name,
    or http only on this host (tests, a mailbox run beside Hermes). Raises
    MailboxError("bad_url") for anything else."""
    refused = MailboxError(
        "bad_url",
        "A mailbox's URL is https://, with nothing after its host name (like "
        f"{DEFAULT_URL}), or http:// only on this host",
    )
    if (
        not isinstance(value, str)
        or len(value) > 2048
        or "?" in value
        or "#" in value
        or not value.isascii()
    ):
        raise refused
    try:
        parts = urllib.parse.urlsplit(value.strip())
        port = parts.port
    except ValueError:
        raise refused from None
    host = parts.hostname
    if (
        parts.scheme not in ("https", "http")
        or not host
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or port == 0
    ):
        raise refused
    canonical = _canonical_host(host)
    if canonical is None or (parts.scheme == "http" and not _on_this_host(canonical)):
        raise refused
    return f"{parts.scheme}://{_host_and_port(parts.scheme, canonical, port)}"


def url_host(url: str) -> str:
    """The host an owner signs: as a URL parser gives it, lowercase, with
    the port only when it isn't the scheme's."""
    parts = urllib.parse.urlsplit(url)
    canonical = _canonical_host(parts.hostname or "")
    if canonical is None:
        raise MailboxError("bad_url", f"{url} has no host this plugin can sign")
    return _host_and_port(parts.scheme, canonical, parts.port)


def signed_string(method: str, host: str, target: str, ts: int, nonce: str, body: bytes) -> bytes:
    digest = sealing.b64u(hashlib.sha256(bytes(body)).digest())
    return f"mailbox-v1\n{method}\n{host}\n{target}\n{ts}\n{nonce}\n{digest}".encode()


def owner_authorization(
    identity: room_identity.Identity,
    method: str,
    host: str,
    target: str,
    body: bytes,
    *,
    ts: int,
    nonce: str | None = None,
) -> str:
    # Ed25519 signs the same bytes the same way, so a fresh nonce is what
    # keeps a retry, or a second poll in one second, from reading as a replay.
    nonce = nonce if nonce is not None else sealing.b64u(secrets.token_bytes(18))
    signature = sealing.b64u(identity.sign(signed_string(method, host, target, ts, nonce, body)))
    return f"Mailbox-Ed25519 ts={ts},nonce={nonce},sig={signature}"


def token_sha256(token: str) -> str:
    return sealing.b64u(hashlib.sha256(token.encode("utf-8")).digest())


def new_token() -> str:
    return sealing.b64u(secrets.token_bytes(32))


def _canonical_host(host: str) -> str | None:
    # A trailing dot spells the same name from the DNS root; the mailbox's
    # own URL leaves it off.
    host = host.lower().removesuffix(".")
    if not host or not host.isascii():
        return None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        return f"[{address.compressed}]" if address.version == 6 else address.compressed
    # A URL parser reads a host whose last label is a number as an IPv4
    # address in some short form (127.1, 0x7f.1), and signs its own spelling.
    if ":" in host or _NUMERIC_LABEL.match(host.rsplit(".", 1)[-1]):
        return None
    if not re.match(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)*\Z", host):
        return None
    return host


def _on_this_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _host_and_port(scheme: str, host: str, port: int | None) -> str:
    default = 443 if scheme == "https" else 80
    return host if port is None or port == default else f"{host}:{port}"


def _check_sender(sender: Any) -> None:
    if not isinstance(sender, str) or not SENDER_ID.match(sender):
        raise MailboxError("bad_request", "a sender id is 1 to 64 letters, digits, _ or -")


def _whole(value: Any) -> TypeGuard[int]:
    return type(value) is int and value >= 0


def _delivered(row: Any, host: str, read_at: float | None) -> Delivered:
    if (
        not isinstance(row, dict)
        or not _whole(row.get("seq"))
        or not isinstance(row.get("sender"), str)
        or not _whole(row.get("received_at"))
        or not isinstance(row.get("body"), str)
    ):
        raise MailboxError("bad_answer", f"The mailbox at {host} answered a read oddly")
    try:
        body = base64.b64decode(row["body"], validate=True)
    except (binascii.Error, ValueError):
        raise MailboxError("bad_answer", f"The mailbox at {host} answered a read oddly") from None
    age = None if read_at is None else max(0, int(read_at) - row["received_at"])
    return Delivered(
        seq=row["seq"], sender=row["sender"], received_at=row["received_at"], body=body, age=age
    )
