import ipaddress

_NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))
_METADATA_IPS = frozenset(map(ipaddress.ip_address, (
    "169.254.169.254", "100.100.100.200", "168.63.129.16", "fd00:ec2::254",
)))


def native_address(address: str):
    ip = ipaddress.ip_address(address)
    return ip.ipv4_mapped or ip if isinstance(ip, ipaddress.IPv6Address) else ip


def is_transition_address(ip) -> bool:
    return ip.version == 6 and bool(ip.sixtofour or ip.teredo or any(ip in network for network in _NAT64))


def is_public_address(address: str) -> bool:
    ip = native_address(address)
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or is_transition_address(ip))


def is_ollama_address(address: str) -> bool:
    ip = native_address(address)
    if ip.is_loopback:
        return True
    return not (
        ip in _METADATA_IPS or ip.is_link_local or ip.is_multicast or ip.is_unspecified
        or ip.is_reserved or is_transition_address(ip)
    )
