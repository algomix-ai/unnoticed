"""macOS loopback servers for the sandboxed pytest interpreter."""

import socket
import struct


# Seatbelt's (local ip "localhost:*") also permits wildcard listeners.
# Keep bind/listen denied in the sandbox. Only hand in sockets we created
# ourselves, bound to a fixed address. Never accept a descriptor or a host
# name from the sandbox. The four bytes select IPv6, UDP and a port.
def serve(channel):
    request = channel.recv(5)
    if len(request) != 4:
        raise RuntimeError("invalid loopback request")
    ipv6, udp, port = struct.unpack("!??H", request)
    try:
        with socket.socket(
            socket.AF_INET6 if ipv6 else socket.AF_INET, socket.SOCK_DGRAM if udp else socket.SOCK_STREAM
        ) as server:
            server.bind(("::1" if ipv6 else "127.0.0.1", port))
            if not udp:
                server.listen()
            socket.send_fds(channel, [b"\0"], [server.fileno()])
    except OSError as exc:
        channel.send(bytes([exc.errno]))


# Runs inside the sandbox. Bypassing this adapter only loses access to bind.
ADAPTER = r"""
def install_loopback(channel_fd):
    import socket, struct, threading, weakref
    channel = socket.socket(fileno=channel_fd)
    lock = threading.Lock()
    listening = weakref.WeakSet()
    original_bind, original_listen = socket.socket.bind, socket.socket.listen
    lookup = socket.getaddrinfo

    def getaddrinfo(host, port, family=0, *args, **kwargs):
        if host in ("localhost", b"localhost"):
            host = "::1" if family == socket.AF_INET6 else "127.0.0.1"
        return lookup(host, port, family, *args, **kwargs)

    def bind(sock, address):
        ipv6 = sock.family == socket.AF_INET6
        if (sock.family not in (socket.AF_INET, socket.AF_INET6)
                or sock.type not in (socket.SOCK_STREAM, socket.SOCK_DGRAM)
                or address[0] not in ("localhost", "::1" if ipv6 else "127.0.0.1")
                or sock.getsockname()[1]):
            return original_bind(sock, address)
        with lock:
            channel.send(struct.pack("!??H", ipv6, sock.type == socket.SOCK_DGRAM, address[1]))
            status, fds, *_ = socket.recv_fds(channel, 1, 1)
        if not fds:
            raise OSError(status[0], os.strerror(status[0]))
        with socket.socket(fileno=fds[0]) as server:
            os.dup2(server.fileno(), sock.fileno(), inheritable=False)
        sock.settimeout(sock.gettimeout())
        if sock.type == socket.SOCK_STREAM:
            listening.add(sock)

    def listen(sock, *args, **kwargs):
        if sock not in listening:
            return original_listen(sock, *args, **kwargs)

    socket.getaddrinfo = getaddrinfo
    socket.socket.bind, socket.socket.listen = bind, listen
if "UNNOTICED_LOOPBACK_FD" in os.environ:
    install_loopback(int(os.environ.pop("UNNOTICED_LOOPBACK_FD")))
"""
