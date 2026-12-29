"""Load test for a running server: python -m kedis_python.benchmark --help

Each client is one thread and one connection, sending a SET then a GET and
waiting for each reply. The keys start with "bench:" and are deleted afterwards.
On a server near its key cap, they can still evict other keys.
"""

import argparse
import socket
import sys
import threading
import time

from .parser import IncompleteReply, KESPDecoder, KESPEncoder

KEYS_PER_CLIENT = 10


def call(sock: socket.socket, buffer: bytearray, *command: str):
    """Sends one command and returns its decoded reply."""
    sock.sendall(KESPEncoder.encode(list(command)))
    while True:
        try:
            value, used = KESPDecoder.decode(bytes(buffer))
        except IncompleteReply:
            chunk = sock.recv(65536)
            if not chunk:
                raise ConnectionError("the server closed the connection")
            buffer += chunk
            continue
        del buffer[:used]
        return value


def _client(number: int, args, latencies: list, failures: list) -> None:
    payload = "x" * args.size
    keys = [f"bench:{number}:{n}" for n in range(KEYS_PER_CLIENT)]
    buffer = bytearray()
    try:
        with socket.create_connection((args.host, args.port), timeout=10) as sock:
            for i in range(args.requests):
                key = keys[i % KEYS_PER_CLIENT]
                for command, expected in (
                    (("SET", key, payload), "OK"),
                    (("GET", key), payload),
                ):
                    start = time.perf_counter()
                    reply = call(sock, buffer, *command)
                    latencies.append(time.perf_counter() - start)
                    if str(reply).lstrip("+") != expected:
                        raise ValueError(f"{command[0]} answered {str(reply)[:80]!r}")
            call(sock, buffer, "DEL", *keys)
    except (OSError, ValueError) as e:
        failures.append(f"client {number}: {e}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Load test a running Kedis server.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=6379)
    parser.add_argument("--clients", type=int, default=10)
    parser.add_argument("--requests", type=int, default=5000, help="SET+GET pairs each")
    parser.add_argument("--size", type=int, default=16, help="value size in bytes")
    args = parser.parse_args(argv)
    if min(args.clients, args.requests) < 1 or args.size < 1:
        parser.error("--clients, --requests and --size must be at least 1")

    latencies: list = []
    failures: list = []
    threads = [
        threading.Thread(target=_client, args=(n, args, latencies, failures))
        for n in range(args.clients)
    ]
    start = time.perf_counter()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    elapsed = time.perf_counter() - start

    for failure in failures:
        print(failure, file=sys.stderr)
    if not latencies:
        return 1
    latencies.sort()
    print(f"{len(latencies):,} requests in {elapsed:.2f} s")
    print(f"{len(latencies) / elapsed:,.0f} requests/s")
    for percent in (50, 99):
        value = latencies[(len(latencies) - 1) * percent // 100] * 1000
        print(f"p{percent} latency: {value:.2f} ms")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
