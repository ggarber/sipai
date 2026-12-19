"""Socket helpers."""

from __future__ import annotations

import random
import socket


def get_local_ip() -> str:
    """Return the IP address of the interface used for outbound traffic.

    No packet is sent: connecting a UDP socket only selects a route.

    Returns:
        The local IP address, or ``127.0.0.1`` if there is no route.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("192.0.2.1", 9))  # TEST-NET-1, never routed for real.
            return str(sock.getsockname()[0])
        except OSError:
            return "127.0.0.1"


def bind_udp_socket(host: str, port_range: tuple[int, int] | None = None) -> socket.socket:
    """Bind a non-blocking UDP socket.

    Args:
        host: Address to bind to.
        port_range: Inclusive ``(min, max)`` ports to choose from at random. ``None`` lets the OS pick.

    Returns:
        The bound socket.

    Raises:
        OSError: No port in the range is free.
    """
    ports = [0]
    if port_range is not None:
        ports = list(range(port_range[0], port_range[1] + 1))
        random.shuffle(ports)
    last_error: OSError | None = None
    for port in ports:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind((host, port))
        except OSError as e:
            sock.close()
            last_error = e
            continue
        sock.setblocking(False)
        return sock
    raise OSError(f"no free UDP port in range {port_range}") from last_error
