import socket

import pytest

from sipai.network import bind_udp_socket, get_local_ip


def test_get_local_ip_returns_ipv4():
    socket.inet_aton(get_local_ip())


def test_bind_udp_socket_any_port():
    with bind_udp_socket("127.0.0.1") as sock:
        assert sock.getsockname()[1] > 0
        assert not sock.getblocking()


def test_bind_udp_socket_in_range_fails_when_range_is_taken():
    with bind_udp_socket("127.0.0.1") as taken:
        port = taken.getsockname()[1]
        with pytest.raises(OSError):
            bind_udp_socket("127.0.0.1", (port, port))
