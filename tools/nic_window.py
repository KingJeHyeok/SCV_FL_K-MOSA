#!/usr/bin/env python3
"""Capture Linux interface counters around a foreground command, preserving its exit status."""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time


COUNTERS = ("rx_bytes", "tx_bytes", "rx_dropped", "tx_dropped")


def snapshot(iface):
    device = Path("/sys/class/net") / iface
    return (int((device / "ifindex").read_text()),
            {key: int((device / "statistics" / key).read_text()) for key in COUNTERS})


def main():
    parser = argparse.ArgumentParser(description=__doc__, usage="%(prog)s IFACE OUT.json -- COMMAND [ARG ...]")
    parser.add_argument("iface")
    parser.add_argument("output", type=Path)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command or not args.iface or Path(args.iface).name != args.iface or args.iface in (".", ".."):
        parser.error("supply a Linux interface name and foreground command")

    # Reserve before spawning. A failed/partial run must never overwrite another measurement.
    with args.output.open("x", encoding="utf-8") as output:
        result = dict(schema=1, host=socket.gethostname(), iface=args.iface, command=command,
                      child_returncode=None, valid_window=False)
        try:
            result["boot_id"] = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            result["netns_inode"] = os.stat("/proc/self/ns/net").st_ino
            result["ifindex"], result["before"] = snapshot(args.iface)
            result["start_monotonic_ns"] = time.monotonic_ns()
            try:
                child = subprocess.run(command, check=False)
                result["child_returncode"] = child.returncode
            finally:
                result["end_monotonic_ns"] = time.monotonic_ns()
                end_index, result["after"] = snapshot(args.iface)
            if end_index != result["ifindex"]:
                raise ValueError("interface changed during command")
            delta = {k: result["after"][k] - result["before"][k] for k in COUNTERS}
            if min(delta.values()) < 0:
                raise ValueError("interface counter decreased during command")
            result.update(delta=delta, valid_window=True)
        except (OSError, ValueError, KeyboardInterrupt) as exc:
            result["error"] = str(exc) or type(exc).__name__
            print("nic_window:", result["error"], file=sys.stderr)
        json.dump(result, output, ensure_ascii=False, indent=2)
        output.write("\n")
    rc = result["child_returncode"]
    if rc:
        return 128-rc if rc < 0 else rc
    return 0 if result["valid_window"] and rc == 0 else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except OSError as error:
        sys.exit(str(error))
