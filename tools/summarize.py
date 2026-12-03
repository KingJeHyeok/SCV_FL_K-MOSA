#!/usr/bin/env python3
"""Check one board replay against the exact bundle used to launch its nodes."""
import argparse
from collections import Counter
import csv
import json
from pathlib import Path
import re
import sys

from nic_window import COUNTERS


class Issues:
    def __init__(self):
        self.counts = Counter()
        self.examples = []

    def add(self, issue, detail):
        self.counts[issue] += 1
        if len(self.examples) < 30:
            self.examples.append(f"{issue}: {detail}")

    def report(self):
        return dict(counts=dict(self.counts), examples=self.examples)


def integer(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+", value):
        raise ValueError(f"expected nonnegative integer, got {value!r}")
    return int(value)


def rows(path, header):
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        if reader.fieldnames != header.split(","):
            raise ValueError(f"{path}: expected header {header}")
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f"{path}:{reader.line_num}: field count mismatch")
            yield row


def load_bundle(path):
    n = integer((path / "clients.txt").read_text().strip())
    if not 1 <= n <= 30:
        raise ValueError("clients.txt must specify 1..30 clients")
    registry = {}
    for row in rows(path / "versions.csv", "v,sha256,nbytes"):
        ver, size, digest = integer(row["v"]), integer(row["nbytes"]), row["sha256"]
        if ver > 2**32-1 or ver in registry or size != 13712 or not re.fullmatch("[a-f0-9]{64}", digest):
            raise ValueError(f"invalid or duplicate registry entry for version {ver}")
        registry[ver] = (digest, size)
    events = {}
    prev_id = prev_time = -1
    for row in rows(path / "events.csv", "event_id,offset_us,version,recipient"):
        eid, offset, ver, cid = (integer(row[k]) for k in ("event_id", "offset_us", "version", "recipient"))
        if (eid <= prev_id or eid > 2**32-1 or offset < prev_time or offset > 2**63-1
                or ver not in registry or cid >= n):
            raise ValueError(f"invalid event {eid}: check ID, order, offset, version and recipient")
        events[eid] = (ver, cid)
        prev_id, prev_time = eid, offset
    if not events:
        raise ValueError("bundle contains no events")
    return n, registry, events


def tokens(words):
    result = {}
    for word in words:
        if "=" in word:
            key, val = word.split("=", 1)
            if key in result:
                raise ValueError(f"duplicate log field {key}")
            result[key] = val
    return result


def check_node(path, cid, mode, n, events, registry, issues):
    server = cid is None
    expected = {eid for eid, (_, dest) in events.items() if server or mode == "multicast" or cid == dest}
    intended = {eid for eid, (_, dest) in events.items() if dest == cid}
    seen, valid = set(), set()
    applied = 0
    discarded = 0
    done = []
    try:
        with path.open(encoding="utf-8", errors="strict") as stream:
            for line_num, line in enumerate(stream, 1):
                parts = line.split()
                if not parts:
                    continue
                kind = parts[0]
                where = f"{path.name}:{line_num}"
                if kind == "ERROR":
                    issues.add("node_error", where+" "+line.strip())
                    continue
                if kind not in ("SEND", "RX", "DONE"):
                    continue
                try:
                    f = tokens(parts[1:])
                    if kind == "DONE":
                        done.append(f)
                        continue
                    if done:
                        issues.add("record_after_done", where)
                    if kind != ("SEND" if server else "RX"):
                        issues.add("wrong_log_role", where)
                        continue
                    eid = integer(f["event_id"])
                    if eid in seen:
                        issues.add("duplicate_record", f"{where} event {eid}")
                    seen.add(eid)
                    if eid not in expected:
                        issues.add("unexpected_record", f"{where} event {eid}")
                        continue
                    ver, dest = events[eid]
                    if integer(f["version"]) != ver:
                        raise ValueError(f"expected version {ver}")
                    if server:
                        if integer(f["recipient"]) != dest:
                            raise ValueError(f"expected recipient {dest}")
                    else:
                        if integer(f["cid"]) != cid:
                            raise ValueError(f"expected cid {cid}")
                        decision = "apply" if dest == cid else "discard"
                        if f["decision"] != decision:
                            raise ValueError(f"expected {decision}")
                        if decision == "apply":
                            digest, size = registry[ver]
                            if f["sha256"] != digest or integer(f["nbytes"]) != size:
                                raise ValueError("payload digest or length differs from registry")
                            applied += 1
                        else:
                            discarded += 1
                    valid.add(eid)
                except (ValueError, KeyError) as exc:
                    issues.add("bad_record", f"{where} {exc}")
    except (OSError, UnicodeError) as exc:
        issues.add("log_read_error", str(exc))
    if len(done) != 1:
        issues.add("done_count", f"{path.name} observed {len(done)} summaries")
    else:
        desired = (dict(role="server", sent=str(len(expected))) if server else
                   dict(role="client", cid=str(cid), received=str(len(expected)),
                        applied=str(len(intended)), discarded=str(len(expected-intended))))
        desired.update(mode=mode, n_clients=str(n))
        if (not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", done[0].get("session", ""))
                or not re.fullmatch(r"[0-9]+", done[0].get("domain", ""))):
            issues.add("bad_identity", f"{path.name} missing or invalid session/domain")
        if any(done[0].get(k) != v for k, v in desired.items()):
            issues.add("done_mismatch", f"{path.name} expected {desired}, got {done[0]}")
    missing = expected-valid
    if missing:
        issues.add("incomplete_node", f"{path.name} lacks {len(missing)} verified records")
    identity = done[0] if len(done) == 1 else {}
    summary = dict(session=identity.get("session"), domain=identity.get("domain"),
                   expected=len(expected), verified=len(valid), missing=len(missing),
                   missing_first_ids=sorted(missing)[:20])
    if not server:
        summary.update(cid=cid, intended=len(intended), verified_intended=len(valid & intended),
                       apply_records=applied, discard_records=discarded)
    return summary


def read_window(path):
    with path.open(encoding="utf-8") as stream:
        d = json.load(stream)
    if (d.get("schema") != 1 or d.get("valid_window") is not True or
            type(d.get("child_returncode")) is not int or d["child_returncode"] != 0):
        raise ValueError(f"failed window or child: {d.get('error', d.get('child_returncode'))}")
    for k in COUNTERS:
        before, after, delta = d["before"][k], d["after"][k], d["delta"][k]
        if any(type(v) is not int or v < 0 for v in (before, after, delta)) or after-before != delta:
            raise ValueError(f"inconsistent {k}")
    duration = d["end_monotonic_ns"] - d["start_monotonic_ns"]
    if duration < 0 or not d["boot_id"] or not d["iface"]:
        raise ValueError("invalid duration or interface identity")
    identity = d["boot_id"], d["netns_inode"], d["ifindex"]
    return identity, dict(host=d["host"], iface=d["iface"], duration_ns=duration, **d["delta"]), d["command"]


def summarize_nics(logs, roles, mode, server, delivery_valid):
    nodes, identities, errors = {}, set(), {}
    paths = {r:logs / (r+".nic.json") for r in roles}
    for p in sorted(logs.glob("*.nic.json")):
        if p not in paths.values():
            errors[p.name] = "unexpected counter file"
    if not errors and not any(p.exists() for p in paths.values()):
        return dict(status="not_measured")
    for role, path in paths.items():
        try:
            identity, nodes[role], command = read_window(path)
            if not isinstance(command, list) or len(command) != 9:
                raise ValueError("counter command does not identify one replay endpoint")
            _, node_role, arm, n, cid, _, domain, session, _ = command
            label = "server" if node_role == "server" and cid == "-1" else f"{node_role}-{cid}"
            if (role != label or arm != mode or n != str(len(roles)-1)
                    or domain != server["domain"] or session != server["session"]):
                raise ValueError("counter command disagrees with replay logs")
            if identity in identities:
                raise ValueError("same interface counted for multiple nodes")
            identities.add(identity)
        except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
            errors[role] = str(exc)
    if errors:
        return dict(status="incomplete_or_invalid", nodes=nodes, errors=errors)
    return dict(status="complete", eligible_for_cost_comparison=delivery_valid, nodes=nodes,
                server_tx_bytes=nodes["server"]["tx_bytes"],
                client_rx_bytes_sum=sum(nodes[r]["rx_bytes"] for r in roles if r!="server"),
                rx_dropped_sum=sum(x["rx_dropped"] for x in nodes.values()),
                tx_dropped_sum=sum(x["tx_dropped"] for x in nodes.values()))


def summarize(bundle, mode, logs):
    n, registry, events = load_bundle(bundle)
    issues = Issues()
    roles = ["server"]+[f"client-{c}" for c in range(n)]
    expected_logs = {r+".log" for r in roles}
    for p in sorted(logs.glob("client-*.log")):
        if p.name not in expected_logs:
            issues.add("unexpected_log", p.name)
    server = check_node(logs/"server.log", None, mode, n, events, registry, issues)
    clients = [check_node(logs/(roles[c+1]+".log"), c, mode, n, events, registry, issues) for c in range(n)]
    for c in clients:
        if (c["session"], c["domain"]) != (server["session"], server["domain"]):
            issues.add("mixed_session_or_domain", f"client-{c['cid']}.log disagrees with server")
    completed = sum(c["verified_intended"] for c in clients)
    valid = not issues.counts
    return dict(mode=mode, session=server["session"], domain=server["domain"], client_count=n, event_count=len(events), delivery_valid=valid,
                intended_complete=completed == len(events), intended_verified=completed,
                intended_completion_rate=completed/len(events),
                expected_rx_records=sum(c["expected"] for c in clients),
                verified_rx_records=sum(c["verified"] for c in clients),
                server=server, clients=clients, issues=issues.report(), nic=summarize_nics(logs, roles, mode, server, valid))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--mode", choices=["unicast", "multicast"], required=True)
    parser.add_argument("--logs", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = summarize(args.bundle, args.mode, args.logs)
    text = json.dumps(result, ensure_ascii=False, indent=2)+"\n"
    if args.output:
        with args.output.open("x", encoding="utf-8") as out:
            out.write(text)
    else:
        sys.stdout.write(text)
    return 0 if result["delivery_valid"] and result["nic"]["status"] != "incomplete_or_invalid" else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, UnicodeError, csv.Error, ValueError) as error:
        sys.exit(str(error))
