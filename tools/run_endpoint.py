#!/usr/bin/env python3
"""Run one board or server on its wired IPv4 interface and retain its measurements."""
import argparse
import fcntl
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys


def interface_ipv4(interface):
    encoded = interface.encode("ascii")
    if not 0 < len(encoded) < 16 or "/" in interface:
        raise ValueError("expected a Linux network interface name")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        request = struct.pack("256s", encoded)
        result = fcntl.ioctl(sock.fileno(), 0x8915, request)  # Linux SIOCGIFADDR
    return socket.inet_ntoa(result[20:24])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("server", "client"))
    parser.add_argument("--cid", type=int, help="board ID, starting at 0 (clients only)")
    parser.add_argument("--mode", required=True, choices=("unicast", "multicast"))
    parser.add_argument("--session", required=True, help="one shared label for this repetition")
    parser.add_argument("--domain", type=int, default=42)
    parser.add_argument("--interface", required=True, help="wired Linux interface, e.g. eth0")
    parser.add_argument("--bundle", required=True, type=Path)
    parser.add_argument("--logs", required=True, type=Path)
    parser.add_argument("--node", type=Path, default=Path("build/board_node"))
    args = parser.parse_args()

    n = int((args.bundle / "clients.txt").read_text().strip())
    if args.role == "server":
        if args.cid is not None:
            parser.error("use --cid on client endpoints only")
        cid, label = -1, "server"
    else:
        if args.cid is None or not 0 <= args.cid < n:
            parser.error("client --cid must be between 0 and the bundle client count minus one")
        cid, label = args.cid, "client-" + str(args.cid)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.session):
        parser.error("use 1 to 64 letters, digits, underscores or hyphens for --session")
    ip = interface_ipv4(args.interface)
    node = args.node.resolve(strict=True)
    command = [str(node), args.role, args.mode, str(n), str(cid), ip, str(args.domain),
               args.session, str(args.bundle.resolve())]
    args.logs.mkdir(parents=True, exist_ok=True)
    logfile = args.logs / (label + ".log")
    counters = args.logs / (label + ".nic.json")
    if counters.exists():
        parser.error("counter file exists; choose a new run directory")
    wrapper = Path(__file__).with_name("nic_window.py")
    print("Starting {} on {} ({}); output: {}".format(label, args.interface, ip, logfile),
          file=sys.stderr, flush=True)
    with logfile.open("x") as log:
        return subprocess.run([sys.executable, str(wrapper), args.interface, str(counters), "--",
                               *command], stdout=log, stderr=subprocess.STDOUT).returncode


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as exc:
        sys.exit("run_endpoint: " + str(exc))
