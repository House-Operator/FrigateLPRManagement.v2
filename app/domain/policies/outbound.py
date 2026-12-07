"""Outbound-target policy (pure): which addresses an admin-supplied host may resolve to.

Admins configure hosts/URLs the server then connects to (Frigate, MQTT, ESPHome). LAN
addresses are expected and allowed; loopback, link-local (incl. the cloud metadata
address 169.254.169.254), unspecified, multicast and reserved ranges are not — they turn
"Test connection" into a probe of the server's own loopback or the node's metadata service.
"""

from __future__ import annotations

import ipaddress


def blocked_reason(address: str, *, allow_loopback: bool = False) -> str | None:
    """Why ``address`` (an IP literal) may not be targeted, or None if it is allowed."""
    try:
        ip = ipaddress.ip_address(address.strip("[]").split("%")[0])
    except ValueError:
        return None  # not an IP literal (a hostname) — resolved + re-checked by the caller
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return None if allow_loopback else "loopback addresses are not allowed"
    if ip.is_link_local:
        return "link-local / metadata addresses are not allowed"
    if ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        return "unspecified, multicast and reserved addresses are not allowed"
    return None
