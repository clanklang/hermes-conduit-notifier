"""Which relay URLs this host will send a pairing code or credential to.

Shared by `hermes conduit-push pair` (client.py) and the dashboard's pairing
route, so both pairing paths apply the same rules:

- Pairing codes and credentials go to an HTTPS relay. Plain HTTP is allowed
  only to this machine (loopback), where nothing crosses a network.
- The saved relay is the one the relay names when it is a valid HTTPS URL on
  the same origin as the claim, or on any origin when the claim went to a
  private address. Otherwise the claimed URL itself is kept, if it is fit to
  carry a credential.

No URL with credentials, a query or a fragment is ever used. Error messages
never echo the URL, which may hold a secret.

An operator can pin the relays this host talks to with the environment
variable CONDUIT_RELAY_ALLOWLIST: relay origins separated by commas or spaces
(`https://push.milim.dev`). When it's set, a claim and every request that
carries a credential must go to one of them, by scheme, host and port, and a
relay the claim answers with that isn't on it is not saved. A value with no
valid origin allows none. Unset or empty, nothing changes (notifier issue 156).
"""

from __future__ import annotations

import http.client
import ipaddress
import os
import re
import socket
import urllib.parse
import urllib.request
from typing import cast

from ... import host_policy  # ty: ignore[import-not-found]

_CGNAT = ipaddress.ip_network("100.64.0.0/10")  # Tailscale addresses
_PRIVATE_SUFFIXES = (".ts.net", ".local", ".localhost", ".internal", ".lan", ".home.arpa")
# Cloud instance metadata services: no relay lives there, so no URL may name
# one, over any scheme. This checks the name as written, not what it resolves to.
_METADATA = {
    ipaddress.ip_address(a)
    for a in ("169.254.169.254", "169.254.170.2", "100.100.100.200", "fd00:ec2::254")
}
_METADATA_NAMES = (
    "metadata.google.internal",
    "metadata",
    "instance-data",
    "instance-data.ec2.internal",
)


ALLOWLIST_ENV = "CONDUIT_RELAY_ALLOWLIST"


class RelayURLError(ValueError):
    """A relay URL this host won't use. The message is safe to show."""


def allowed_origins() -> frozenset[tuple[str, str, int]] | None:
    """The relay origins CONDUIT_RELAY_ALLOWLIST allows, or None when it's unset (any relay)."""
    raw = str(os.environ.get(ALLOWLIST_ENV) or "").strip()
    if not raw:
        return None
    origins = set()
    for entry in re.split(r"[\s,]+", raw):
        try:
            parts = urllib.parse.urlsplit(entry)
            if parts.scheme in ("https", "http") and parts.hostname and parts.username is None:
                origins.add(_origin(parts))
        except ValueError:
            continue
    return frozenset(origins)


def _check_allowed(parts: urllib.parse.SplitResult, policy: dict) -> None:
    if policy.get("mode") != "personal":
        origins = set()
        for value in policy.get("relay_allowlist", ()):
            try:
                entry = _split(value)
                if entry.scheme == "https" and entry.path in ("", "/") and "?" not in value:
                    origins.add(_origin(entry))
            except RelayURLError:
                continue
        host = parts.hostname or ""
        if (
            parts.scheme != "https"
            or is_private(host)
            or (_ip(host) is not None and not _public_address(host))
            or _origin(parts) not in origins
        ):
            raise RelayURLError(
                "This host only uses public HTTPS relays in its administrator's policy."
            )
        return
    allowed = allowed_origins()
    if allowed is not None and _origin(parts) not in allowed:
        raise RelayURLError(
            f"This host only uses the relays its administrator allows ({ALLOWLIST_ENV})."
        )


def _split(url: object) -> urllib.parse.SplitResult:
    if (
        not isinstance(url, str)
        or not url
        or len(url) > 2048
        or any(not 0x21 <= ord(c) <= 0x7E for c in url)
        or "\\" in url
    ):
        raise RelayURLError("The relay URL must be an http(s) address.")
    try:
        parts = urllib.parse.urlsplit(url)
        host, _ = parts.hostname, parts.port  # .port raises on a bad port
    except ValueError:
        raise RelayURLError("The relay URL must be an http(s) address.") from None
    if parts.scheme not in ("https", "http") or not host:
        raise RelayURLError("The relay URL must be an http(s) address.")
    if parts.username is not None or parts.password is not None or parts.fragment or "#" in url:
        raise RelayURLError("The relay URL must not contain credentials or a fragment.")
    if _is_metadata(host):
        raise RelayURLError("The relay URL can't be a cloud metadata address.")
    return parts


def _is_metadata(host: str) -> bool:
    host = host.lower().rstrip(".")
    ip = _ip(host)
    if ip is not None:
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return ip in _METADATA
    return any(host == name or host.endswith("." + name) for name in _METADATA_NAMES)


def _ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return None


def is_loopback(host: str) -> bool:
    host = host.lower().rstrip(".")
    ip = _ip(host)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback if ip is not None else host == "localhost"


def is_private(host: str) -> bool:
    """Loopback, RFC 1918, unique-local, link-local, Tailscale or a local-only name."""
    host = host.lower().rstrip(".")
    ip = _ip(host)
    if ip is not None:
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return ip.is_loopback or ip.is_private or ip.is_link_local or ip in _CGNAT
    return host == "localhost" or host.endswith(_PRIVATE_SUFFIXES)


def _origin(parts: urllib.parse.SplitResult) -> tuple[str, str, int]:
    port = parts.port
    return (
        parts.scheme,
        (parts.hostname or "").lower(),
        port if port is not None else (443 if parts.scheme == "https" else 80),
    )


def _public_address(address: str) -> bool:
    ip = _ip(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip is not None
        and ip.is_global
        and not ip.is_multicast
        and not ip.is_reserved
        and not is_private(address)
        and not _is_metadata(address)
    )


def restricted_relay(url: str) -> bool:
    """Recheck the destination immediately before transport, including for saved relay state."""
    parts = _split(url)
    if parts.scheme != "https" and not is_loopback(parts.hostname or ""):
        raise RelayURLError("The relay URL must use https://.")
    policy = host_policy.read()
    _check_allowed(parts, policy)
    return policy.get("mode") != "personal"


def connect_public(
    host: str, port: int, timeout: float, source_address: tuple | None = None
) -> socket.socket:
    peers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not peers or any(not _public_address(cast(str, peer[4][0])) for peer in peers):
        raise RelayURLError("The relay must resolve only to public addresses.")
    for family, kind, proto, _, address in peers:
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(address)
            return sock
        except OSError:
            sock.close()
    raise OSError("Couldn't connect to the relay.")


class PublicRelayHTTPSHandler(urllib.request.HTTPSHandler):
    class Connection(http.client.HTTPSConnection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._create_connection = self._connect_public

        @staticmethod
        def _connect_public(address, timeout, source):
            return connect_public(*address, timeout, source)

    def https_open(self, req):
        return self.do_open(self.Connection, req, context=self._context)  # ty: ignore[missing-attribute]


def is_https(url: str) -> bool:
    """Whether a URL that passed these checks uses HTTPS (any letter case)."""
    return isinstance(url, str) and url[:6].lower() == "https:"


def check_request_url(url: object) -> str:
    """A URL fit to carry a relay credential: HTTPS, or HTTP to this machine."""
    parts = _split(url)
    checked_url = cast(str, url)
    if parts.query or "?" in checked_url:
        raise RelayURLError("The relay URL must not contain a query.")
    if parts.scheme != "https" and not is_loopback(parts.hostname or ""):
        raise RelayURLError("The relay URL must use https://.")
    _check_allowed(parts, host_policy.read())
    return checked_url


def check_claim_base(url: object) -> str:
    """The relay base to claim a pairing code at, without trailing slashes."""
    return check_request_url(url).rstrip("/")


def paired_relay_url(returned: object, claimed: str) -> str:
    """The relay URL to save after claiming at `claimed` (see the module doc)."""
    claimed_parts = _split(claimed)
    if returned:
        try:
            checked_url = check_request_url(returned)
            parts = _split(checked_url)
            if is_private(claimed_parts.hostname or "") or _origin(parts) == _origin(claimed_parts):
                return checked_url.rstrip("/")
        except RelayURLError:
            pass
    try:
        return check_request_url(claimed).rstrip("/")
    except RelayURLError:
        raise RelayURLError(
            "The relay didn't return an https:// address to use after pairing. "
            "Set its PUBLIC_URL to an https:// URL and pair again."
        ) from None


def replaced_pairing_query(previous: dict, current: dict) -> str:
    """Names the phone a re-pair moved to, for the relay that revokes the
    old pairing: the Apple Watch's ring follows the pairing to that phone
    (a new iPhone, same Watch). Only on the same relay, which alone knows
    that installation."""
    installation = current.get("installation_id")
    if (
        not isinstance(installation, str)
        or not re.fullmatch(r"[0-9a-fA-F-]{36}", installation)
        or installation == previous.get("installation_id")
        or str(previous.get("relay_url") or "").rstrip("/")
        != str(current.get("relay_url") or "").rstrip("/")
    ):
        return ""
    return f"?replaced_by={installation}"
