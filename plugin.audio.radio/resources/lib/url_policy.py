# SPDX-License-Identifier: GPL-2.0-or-later
"""Validate every HTTP destination once, returning numeric socket addresses."""
import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urlsplit


_NAT64 = (ipaddress.ip_network('64:ff9b::/96'), ipaddress.ip_network('64:ff9b:1::/48'))


def _unsafe_embedded_ipv4(address):
    if address.version != 6:
        return False
    # Translation prefixes may route to IPv4 despite a global IPv6 classification.
    if address.ipv4_mapped is not None or any(address in prefix for prefix in _NAT64):
        return True
    if address.sixtofour is not None and not address.sixtofour.is_global:
        return True
    # ISATAP interface identifiers embed an IPv4 in the low 32 bits behind
    # the 0:5efe:/0200:5efe: prefix; a tunnel host would route to that IPv4.
    interface_id = int(address) & ((1 << 64) - 1)
    if (interface_id >> 32) & 0xfdffffff == 0x5efe:
        return not ipaddress.ip_address(interface_id & 0xffffffff).is_global
    # Teredo embeds both the server and client; neither may target a local network.
    return address.teredo is not None and any(not value.is_global for value in address.teredo)


class UnsafeUrl(ValueError):
    pass


def origin(url):
    parts = urlsplit(url)
    return (parts.scheme.lower(), parts.hostname, parts.port or (443 if parts.scheme == 'https' else 80))


@dataclass(frozen=True)
class Destination:
    scheme: str
    hostname: str
    port: int
    addresses: tuple


class UrlPolicy:
    """Production rejects non-global addresses; tests may allow exact origins."""
    def __init__(self, test_origins=frozenset(), resolver=None):
        self.test_origins = frozenset(origin(url) for url in test_origins)
        self.resolver = resolver or socket.getaddrinfo

    def resolve(self, url):
        try:
            parts = urlsplit(url)
            if (parts.scheme not in ('http', 'https') or not parts.hostname
                    or parts.username is not None or parts.password is not None
                    or len(url) > 16384
                    or any(ord(c) < 33 or ord(c) == 127 for c in url)):
                raise UnsafeUrl('Unsupported or unsafe URL')
            hostname = parts.hostname.encode('idna').decode('ascii')
            port = parts.port or (443 if parts.scheme == 'https' else 80)
            if not 1 <= port <= 65535:
                raise UnsafeUrl('Invalid port')
            allowed = origin(url) in self.test_origins
            records = self.resolver(hostname, port, type=socket.SOCK_STREAM)
            addresses = []
            for family, socktype, proto, _, sockaddr in records:
                address = ipaddress.ip_address(sockaddr[0])
                if not allowed and (
                        not address.is_global or _unsafe_embedded_ipv4(address)
                        or (address.version == 6 and (address.is_reserved or address.is_multicast))):
                    raise UnsafeUrl('Non-public destination')
                if family in (socket.AF_INET, socket.AF_INET6):
                    entry = (family, socktype, proto, sockaddr)
                    if entry not in addresses:
                        addresses.append(entry)
            if not addresses:
                raise UnsafeUrl('Destination has no usable addresses')
            return Destination(parts.scheme, hostname, port, tuple(addresses))
        except (ValueError, UnicodeError) as error:
            raise UnsafeUrl('Unsupported or unsafe URL') from error
