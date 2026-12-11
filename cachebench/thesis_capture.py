"""Full-session Ethernet accounting on the isolated, IPv4-only thesis bridge."""

from collections import Counter, defaultdict
import hashlib
import heapq
from itertools import islice
import ipaddress
import json
import math
from pathlib import Path
import re
import struct
import subprocess
import time


def _save(path, value):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n")
    tmp.replace(path)


def _mac(text):
    value = bytes.fromhex(text.replace(":", ""))
    if len(value) != 6:
        raise ValueError("invalid Ethernet address: " + text)
    return value


def _end(handles):
    for process in handles.values():
        if process.poll() is None:
            process.terminate()
    codes = {}
    for nic, process in handles.items():
        try:
            codes[nic] = process.wait(timeout=12)
        except subprocess.TimeoutExpired:
            process.kill()
            codes[nic] = process.wait()
    return codes


def start(out, nodes, binary, budget_seconds=1800):
    """Start every capture before the first endpoint. The absolute drain budget includes the trial."""
    if not math.isfinite(budget_seconds) or budget_seconds <= 0:
        raise ValueError("capture budget must be positive and finite")
    out = Path(out).resolve()
    binary = Path(binary).resolve(strict=True)
    nodes = list(nodes)
    if len(nodes) < 2 or any(len({x[i] for x in nodes}) != len(nodes) for i in range(4)):
        raise ValueError("need unique namespaces, NICs, MAC addresses and IPv4 addresses")
    pcap = out / "pcap"
    pcap.mkdir(parents=True, exist_ok=False)
    br = json.loads(subprocess.check_output(["ip", "-j", "-d", "link", "show", "dev", "br0"]))
    settings = br[0]["linkinfo"]["info_data"]
    mdb = subprocess.check_output(["bridge", "mdb", "show"], text=True)
    (pcap / "mdb_before.txt").write_text(mdb)
    _save(pcap / "configuration.json", dict(nodes=nodes, bridge_mac=br[0]["address"],
          snooping=int(settings["mcast_snooping"]), bridge=br[0], capture_budget_seconds=budget_seconds,
          capture_binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(), tail_seconds=4))
    handles = {}
    try:
        deadline = time.monotonic() + budget_seconds
        for ns, nic, _, _ in nodes:
            with (pcap / (nic + ".stderr")).open("xb") as log:
                args = ["ip", "netns", "exec", ns, "nice", "-n", "19", str(binary), nic,
                        str(pcap / (nic + ".pcap")), str(pcap / (nic + ".stats")), "65535", str(deadline)]
                handles[nic] = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=log)
        ready_until = min(time.monotonic() + 30, deadline)
        for nic, process in handles.items():
            path = pcap / (nic + ".stats")
            while not (path.exists() and "ready" in path.read_text().splitlines()):
                if process.poll() is not None or time.monotonic() >= ready_until:
                    raise RuntimeError("capture startup failed on " + nic)
                time.sleep(0.025)
        return handles
    except BaseException:
        _save(pcap / "exit_codes.json", _end(handles))
        raise


def stop(out, handles, nodes):
    """Call after all endpoints exit. Persist evidence and return the validated metrics."""
    pcap = Path(out).resolve() / "pcap"
    try:
        time.sleep(4)
        (pcap / "mdb_after.txt").write_text(subprocess.check_output(["bridge", "mdb", "show"], text=True))
    finally:
        _save(pcap / "exit_codes.json", _end(handles))
    return analyze(out, nodes)


_MAGIC = {
    b"\xd4\xc3\xb2\xa1": ("<", 1000), b"\xa1\xb2\xc3\xd4": (">", 1000),
    b"\x4d\x3c\xb2\xa1": ("<", 1), b"\xa1\xb2\x3c\x4d": (">", 1),
}


def _records(path, nic, errors):
    """Yield one complete original Ethernet frame at a time, preserving pcap time precision."""
    try:
        with path.open("rb", buffering=1024 * 1024) as f:
            global_header = f.read(24)
            if len(global_header) != 24 or global_header[:4] not in _MAGIC:
                raise ValueError("missing or invalid classic pcap header")
            endian, scale = _MAGIC[global_header[:4]]
            major, minor, _, _, snap, link = struct.unpack(endian+"HHIIII", global_header[4:])
            if (major, minor, link) != (2, 4, 1) or snap < 65535:
                raise ValueError("expected full-length Ethernet pcap")
            header = struct.Struct(endian+"IIII")
            while True:
                raw = f.read(16)
                if not raw:
                    return
                if len(raw) != 16:
                    raise ValueError("truncated packet header")
                sec, frac, captured, length = header.unpack(raw)
                if not 14 <= captured == length <= snap or frac * scale >= 10**9:
                    raise ValueError("truncated/invalid frame or timestamp")
                frame = f.read(length)
                if len(frame) != length:
                    raise ValueError("truncated frame data")
                yield (sec * 10**9 + frac * scale, nic, frame)
    except (OSError, ValueError) as exc:
        errors.append(f"{nic}: {exc}")


def _igmp(frame):
    """Return IPv4 multicast destination and membership/control information."""
    if frame[12:14] != b"\x08\x00" or len(frame) < 34:
        return None, None, (), None
    dip = frame[30:34]
    if frame[23] != 2:
        return dip, None, (), None
    pos = 14 + (frame[14] & 15) * 4
    end = 14 + int.from_bytes(frame[16:18], "big")
    if pos < 34 or end > len(frame) or pos + 8 > end:
        raise ValueError("invalid IGMP length")
    kind = frame[pos]
    group = frame[pos+4:pos+8]
    if kind == 0x16:                        # v2 membership report
        return dip, kind, (group,), group
    if kind in (0x11, 0x17):                # query / v2 leave
        return dip, kind, (), group
    if kind != 0x22:
        raise ValueError("unrecognized IGMP type")
    num = int.from_bytes(frame[pos+6:pos+8], "big")
    pos += 8
    joins = []
    for _ in range(num):
        if pos + 8 > end:
            raise ValueError("truncated IGMPv3 group record")
        record, aux = frame[pos], frame[pos+1]
        sources = int.from_bytes(frame[pos+2:pos+4], "big")
        if record not in (3, 4):
            raise ValueError("unrecognized thesis IGMPv3 membership record")
        if record == 4 or sources:
            joins.append(frame[pos+4:pos+8])
        pos += 8 + 4 * (sources + aux)
    if pos != end:
        raise ValueError("invalid IGMPv3 group records")
    return dip, kind, tuple(joins), None


def _stats(path):
    result = {}
    for line in path.read_text().splitlines():
        key, value = line.split()
        if key in result:
            raise ValueError("duplicate capture statistic")
        result[key] = int(value)
    return result


def _members(pcap, nics):
    by_port = {n+"_p": n for n in nics}
    groups = defaultdict(set)
    for path in [pcap/"mdb_before.txt", pcap/"mdb_after.txt"]:
        for line in path.read_text().splitlines():
            found = re.search(r"\bdev br0 port (\S+) grp (\S+)", line)
            if found and found[1] in by_port:
                groups[ipaddress.ip_address(found[2]).packed].add(by_port[found[1]])
    return groups


def analyze(out, nodes=None):
    """Offline exact per-port multiset comparison. A repeated identical frame counts each time."""
    out = Path(out).resolve()
    pcap = out/"pcap"
    configuration = json.loads((pcap/"configuration.json").read_text())
    topology = [tuple(x) for x in configuration["nodes"]]
    if nodes is not None and topology != [tuple(x) for x in nodes]:
        raise ValueError("capture topology does not match the supplied interfaces")
    codes = json.loads((pcap/"exit_codes.json").read_text())
    server, relay = [_mac(row[2]) for row in topology[:2]]
    brmac = _mac(configuration["bridge_mac"])
    snoop = configuration["snooping"]
    mac_to_nic = {_mac(mac): nic for _, nic, mac, _ in topology}
    nics = list(mac_to_nic.values())
    by_nic = {nic: dict(ns=ns, mac=mac, ip=ip, tx_bytes=0, rx_bytes=0, tx_frames=0, rx_frames=0,
                        rx_from_server_bytes=0, rx_from_relay_bytes=0, rx_from_other_bytes=0,
                        rx_from_bridge_bytes=0) for ns, nic, mac, ip in topology}
    stats = {}
    errors = []
    members = _members(pcap, nics)
    # For normal unicast/broadcast, cancel TX expectations against actual RX
    # when the two copies appear. Keep full bytes as keys: no fingerprint
    # shortcut, and Python hash collisions are resolved by byte comparison.
    delta = Counter()
    def add(nic, frame, count):
        key = (nic, frame)
        delta[key] += count
        if delta[key] == 0:
            del delta[key]
    # Multicast may depend on a later IGMP report/bridge MDB sample. Retain
    # only those distinct transmissions until all NICs have been streamed.
    deferred = Counter()
    queries = defaultdict(Counter)
    unclassified = Counter()
    observed = dict(expected=0, received=0)
    files = [_records(pcap/(nic+".pcap"), nic, errors) for nic in nics]
    for _, nic, frame in heapq.merge(*files):
        src, dst = frame[6:12], frame[:6]
        sender = mac_to_nic.get(src)
        tx = sender == nic
        row = by_nic[nic]
        direction = "tx" if tx else "rx"
        row[direction+"_bytes"] += len(frame)
        row[direction+"_frames"] += 1
        if not tx:
            origin = "server" if src == server else "relay" if src == relay else "bridge" if src == brmac else "other"
            row["rx_from_"+origin+"_bytes"] += len(frame)
            observed["received"] += 1
        if sender is None:
            try:
                dip, kind, _, group = _igmp(frame)
                if src != brmac or kind != 0x11 or not (dst[0] & 1):
                    raise ValueError("unidentified external-source frame")
                queries[frame][nic] += 1
            except ValueError as exc:
                unclassified[str(exc)] += 1
            continue
        if not tx:
            add(nic,frame,-1)
            continue
        if dst == b"\xff"*6 or (dst[0] & 1 and not snoop):
            targets = (n for n in nics if n != sender)
        elif not dst[0] & 1:
            if dst not in mac_to_nic:
                unclassified["unidentified unicast destination"] += 1
            targets = [mac_to_nic[dst]] if dst in mac_to_nic and mac_to_nic[dst] != sender else []
        else:
            try:
                dip, kind, joins, _ = _igmp(frame)
                for group in joins:
                    members[group].add(sender)
                if dip is None:
                    raise ValueError("unrecognized non-IPv4 multicast")
                if dip[:3] == b"\xe0\x00\x00":
                    targets = (n for n in nics if n != sender)
                elif kind is not None:       # Report consumed by snooping; no router ports.
                    targets = ()
                else:
                    deferred[(sender, dip, frame)] += 1
                    continue
            except ValueError as exc:
                unclassified[str(exc)] += 1
                continue
        for target in targets:
            add(target,frame,1)
            observed["expected"] += 1
    for (sender, group, frame), count in deferred.items():
        for nic in members.get(group, nics):
            if nic != sender:
                add(nic, frame, count)
                observed["expected"] += count
    for frame, counts in queries.items():
        _, _, _, group = _igmp(frame)
        if group == b"\x00"*4 or not snoop:
            targets = nics
        elif group in members:
            targets = members[group]
        else:
            unclassified["unresolved group-specific bridge query membership"] += 1
            targets = ()
        repetitions = max(counts.values())  # br0 has no endpoint TX capture
        for nic in set(targets).union(counts):
            expected = repetitions if nic in targets else 0
            observed["expected"] += expected
            add(nic, frame, expected - counts[nic])
    invalid = []
    for _, nic, _, _ in topology:
        try:
            values = _stats(pcap/(nic+".stats"))
        except (ValueError, OSError) as exc:
            values = {}
            errors.append(f"{nic}: unreadable capture statistics: {exc}")
        row = by_nic[nic]
        records = row["tx_frames"] + row["rx_frames"]
        values["pcap_records"] = records
        values["pcap_bytes"] = row["tx_bytes"] + row["rx_bytes"]
        if not (codes.get(nic) == 0 and values.get("datalink") == 1 and values.get("capture_ok") == 1
                and values.get("stats_valid") == 1 and values.get("drain_timeout") == 0
                and values.get("ps_drop") == values.get("ps_ifdrop") == 0
                and values.get("ps_recv") == values.get("saved_records") == records):
            invalid.append(nic)
        stats[nic] = values
    def per_client(field):
        return [by_nic[n][field] for n in nics[1:]]
    srv_rx = per_client("rx_from_server_bytes")
    relay_rx = per_client("rx_from_relay_bytes")
    all_rx = per_client("rx_bytes")
    sample = [dict(nic=nic, missing_minus_extra=count, length=len(frame),
                   sha256=hashlib.sha256(frame).hexdigest(), dst=frame[:6].hex(), src=frame[6:12].hex())
              for (nic, frame), count in islice(delta.items(), 12)]
    mismatch = len(delta) + sum(unclassified.values())
    result = dict(capture_valid=not (invalid or errors or mismatch),
                  D_srv=by_nic[nics[0]]["tx_bytes"], D_rx=sum(srv_rx), D_rx_by_client=srv_rx,
                  D_rx_all=sum(all_rx), D_rx_all_by_client=all_rx, D_rx_relay=sum(relay_rx),
                  D_rx_relay_by_client=relay_rx, W=sum(s["pcap_bytes"] for s in stats.values()),
                  by_nic=by_nic,capture_stats=stats,capture_exit_codes=codes,capture_errors=errors,
                  capture_invalid_nics=invalid,conservation_mismatches=mismatch,
                  raw_conservation_mismatches=mismatch,unmatched_port_frame_keys=len(delta),
                  missing_observations=sum(max(0,v) for v in delta.values()),
                  extra_observations=sum(max(0,-v) for v in delta.values()),
                  unresolved_classifications=dict(unclassified),violation_sample=sample,
                  expected_rx_observations=observed["expected"],observed_rx_observations=observed["received"],
                  bridge_query_sightings=sum(sum(counts.values()) for counts in queries.values()),
                  bridge_query_distinct_frames=len(queries))
    _save(out/"capture.json", result)
    return result
