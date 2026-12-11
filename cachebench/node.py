"""Replay an immutable distribution plan over a real transport. Only the server opens model files."""

import argparse
from collections import Counter, defaultdict
import csv
import json
import math
from pathlib import Path
import socket
import sys
import threading
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from live.link import ALL, CLIENT_CONTROL, MODEL, SERVER_CONTROL, Link, digest
from cachebench.workload import load_bundle

MODEL_BYTES = 13712


def require(condition, message):
    if not condition:
        raise ValueError(message)


class Plan:
    """For each approval, identify the exact model publication that satisfies it."""

    def __init__(self, bundle, policy):
        self.bundle = bundle
        self.clients = bundle["clients"]
        self.calls = defaultdict(list)
        self.jobs = {}
        self.models = {cid: {} for cid in range(self.clients)}
        retained = {}
        self.timeline = []
        if policy == "publish":
            for row in bundle["publications"]:
                version = row["version"]
                # Request IDs are nonnegative. Give proactively published versions their own IDs.
                origin = -1 - version
                self.timeline.append((row["offset_us"], 0, origin, version, ()))
                self.calls[origin].append(ALL)
                for cid in range(self.clients):
                    self.models[cid][origin] = version
                    retained[cid, version] = origin
        for event in bundle["events"]:
            eid, version, members = event["event_id"], event["version"], event["recipients"]
            self.timeline.append((event["offset_us"], 1, eid, version, members))
            if policy == "none":
                targets = list(members)
            elif policy == "publish":
                targets = []
            else:
                targets = [cid for cid in members if (cid, version) not in retained]
            if len(targets) == self.clients:
                self.calls[eid].append(ALL)
            else:
                self.calls[eid].extend(targets)
            for cid in targets:
                self.models[cid][eid] = version
                retained[cid, version] = eid
            for cid in members:
                origin = retained[cid, version]
                self.jobs[eid, cid] = (version, origin)
        # Stable source order for ties within publications and within grants.
        self.timeline.sort(key=lambda item: (item[0], item[1]))
        self.horizon_us = max(bundle["publications"][-1]["offset_us"], bundle["events"][-1]["offset_us"])

    def origin_writes(self, transport):
        return sum(
            self.clients if target == ALL and transport in ("tcp", "dds-uc") else 1
            for targets in self.calls.values()
            for target in targets
        )


def percentile(values, pct):
    """Linear interpolation on sorted observations, including a singleton."""
    values = sorted(values)
    if not values:
        return None
    index = (len(values) - 1) * pct / 100
    low, high = int(index), math.ceil(index)
    return values[low] + (index - low) * (values[high] - values[low])


def nic_snapshot(iface):
    path = Path("/sys/class/net") / iface
    return (
        int((path / "ifindex").read_text()),
        {
            k: int((path / "statistics" / k).read_text())
            for k in ("tx_bytes", "rx_bytes", "tx_dropped", "rx_dropped")
        },
        time.monotonic_ns(),
    )


def nic_range(iface, before, after):
    require(before[0] == after[0], "interface changed during replay")
    delta = {k: after[1][k] - v for k, v in before[1].items()}
    require(all(v >= 0 for v in delta.values()), "interface counters decreased during replay")
    return dict(iface=iface, ifindex=before[0], start_ns=before[2], end_ns=after[2], **delta)


def local_clock_identity():
    # Independent time namespaces can share the same kernel boot ID and use different offsets.
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    offsets = Path("/proc/self/timens_offsets")
    mono_offset = [0, 0]
    if offsets.exists():
        mono = next(
            line.split() for line in offsets.read_text().splitlines() if line.startswith("monotonic ")
        )
        mono_offset = [int(x) for x in mono[1:]]
    return dict(clock="CLOCK_MONOTONIC", boot_id=boot, offset=mono_offset)


def write_timing(path, columns, rows):
    with path.open("x", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(columns)
        writer.writerows(rows)


class Endpoint:
    def __init__(self, args, plan, link):
        self.args, self.plan, self.link = args, plan, link
        self.fingerprint = plan.bundle["bundle_id"]
        self.local_clock = local_clock_identity() if args.local_timing else None
        self.before = None
        self.tx = Counter()
        self.rx = Counter()
        self.job_control_tx_bytes = Counter()

    def start_window(self):
        self.before = nic_snapshot(self.args.iface) if self.args.iface else None

    def end_window(self):
        return nic_range(self.args.iface, self.before, nic_snapshot(self.args.iface)) if self.before else None

    def send(self, kind, cid, meta, blob=b""):
        self.link.send(kind, cid, meta, blob)
        self.tx[meta["op"]] += 1
        if meta["op"] in ("grant", "ack"):
            # Both transports encode the same compact JSON and four-byte metadata length.
            size = len(json.dumps(meta, separators=(",", ":"), allow_nan=False).encode("utf-8")) + 4
            self.job_control_tx_bytes[meta["op"]] += size

    def receive(self, timeout=None):
        kind, cid, meta, blob = self.link.recv(timeout)
        self.rx[meta["op"]] += 1
        return kind, cid, meta, blob

    def control_all(self, op):
        for cid in range(self.args.clients):
            self.send(SERVER_CONTROL, cid, dict(op=op))

    def barrier(self, op):
        seen = set()
        deadline = time.monotonic() + self.args.ready_timeout
        while len(seen) < self.args.clients:
            left = deadline - time.monotonic()
            require(left > 0, f"{op} deadline expired")
            kind, cid, meta, _ = self.receive(left)
            require(
                kind == CLIENT_CONTROL
                and 0 <= cid < self.args.clients
                and cid not in seen
                and meta["op"] == op,
                f"unexpected {op} message",
            )
            if op == "ready":
                require(
                    meta["fingerprint"] == self.fingerprint
                    and meta["session"] == self.args.session
                    and meta["transport"] == self.args.transport
                    and meta["policy"] == self.args.policy
                    and meta["cid"] == cid
                    and meta.get("local_clock") == self.local_clock,
                    f"client {cid} replay settings differ",
                )
            seen.add(cid)


def grant_meta(eid, cid, version, sha, op):
    return dict(op=op, event_id=eid, cid=cid, version=version, sha256=sha)


def client(ep):
    args, plan = ep.args, ep.plan
    cid = args.cid
    local_clock = getattr(ep, "local_clock", None)
    model_timing, job_timing = [], []
    wanted = {eid: (v, origin) for (eid, c), (v, origin) in plan.jobs.items() if c == cid}
    expected_models = plan.models[cid]
    ep.send(
        CLIENT_CONTROL,
        cid,
        dict(
            op="ready",
            **({"local_clock": local_clock} if local_clock else {}),
            fingerprint=ep.fingerprint,
            session=args.session,
            transport=args.transport,
            policy=args.policy,
            cid=cid,
        ),
    )
    kind, target, info, _ = ep.receive(args.ready_timeout)
    require((kind, target, info["op"]) == (SERVER_CONTROL, cid, "start"), "expected start")
    ep.start_window()
    ep.send(CLIENT_CONTROL, cid, dict(op="started"))
    versions = plan.bundle["versions"]
    buffers = {}  # Keyed by publication ID. A no-cache job cannot satisfy a later grant.
    seen_models, seen_grants, completed = set(), set(), set()
    waiting = defaultdict(list)
    hits = hits_on_arrival = already_present = 0
    drained = False
    released = False

    def apply(eid):
        version, origin = wanted[eid]
        blob = buffers[origin]
        actual = digest(blob)
        require(len(blob) == MODEL_BYTES and actual == versions[version], "wrong model at grant fulfillment")
        ack = grant_meta(eid, cid, version, actual, "ack")
        if local_clock:
            ready_ns = time.monotonic_ns()
        ep.send(CLIENT_CONTROL, cid, ack)
        if local_clock:
            job_timing.append((eid, cid, version, actual, origin, ready_ns))
        completed.add(eid)
        if args.policy == "none":
            del buffers[origin]

    while True:
        if (
            released
            and not drained
            and len(completed) == len(wanted)
            and len(seen_models) == len(expected_models)
        ):
            ep.send(
                CLIENT_CONTROL,
                cid,
                dict(
                    op="drained",
                    jobs=len(completed),
                    models=len(seen_models),
                    hits=hits,
                    hits_at_arrival=hits_on_arrival,
                    present=already_present,
                ),
            )
            drained = True
        # Inter-request gaps may be longer than the per-transfer timeout.
        max_offset = plan.horizon_us / 1e6
        kind, target, meta, blob = ep.receive(args.timeout + max_offset)
        require(target == cid, "misdirected delivery")
        op = meta["op"]
        if (kind, op) == (SERVER_CONTROL, "go"):
            require(not released, "duplicate release")
            released = True
            continue
        if (kind, op) == (SERVER_CONTROL, "stop"):
            require(drained and not waiting, "premature stop or unresolved grants")
            nic = ep.end_window()
            ep.send(CLIENT_CONTROL, cid, dict(op="stopped"))
            if local_clock:
                write_timing(
                    args.out / "local_models.csv",
                    ("model_send_id", "cid", "version", "sha256", "verified_ns"),
                    model_timing,
                )
                write_timing(
                    args.out / "local_jobs.csv",
                    ("event_id", "cid", "version", "sha256", "model_send_id", "ready_ns"),
                    job_timing,
                )
            return dict(
                jobs_expected=len(wanted),
                jobs_verified=len(completed),
                cache_hits=hits,
                cache_hits_at_grant_arrival=hits_on_arrival,
                model_present_at_grant_arrival=already_present,
                model_receives=len(seen_models),
                model_received_bytes=MODEL_BYTES * len(seen_models),
                nic_training=nic,
            )
        eid = meta["event_id"]
        if (kind, op) == (MODEL, "model"):
            require(eid in expected_models and eid not in seen_models, "unplanned or duplicate model payload")
            version = expected_models[eid]
            require(
                meta["version"] == version
                and meta["sha256"] == versions[version]
                and len(blob) == MODEL_BYTES
                and digest(blob) == versions[version],
                "model registry mismatch",
            )
            if local_clock:
                model_timing.append((eid, cid, version, versions[version], time.monotonic_ns()))
            seen_models.add(eid)
            buffers[eid] = blob
            for grant_id in waiting.pop(eid, []):
                apply(grant_id)
        else:
            require(
                (kind, op) == (SERVER_CONTROL, "grant") and eid in wanted and eid not in seen_grants,
                "unplanned or duplicate grant",
            )
            version, origin = wanted[eid]
            require(meta == grant_meta(eid, cid, version, versions[version], "grant"), "incorrect grant")
            seen_grants.add(eid)
            reused = origin != eid
            hits += reused
            if origin in buffers:
                already_present += 1
                hits_on_arrival += reused
                apply(eid)
            else:
                waiting[origin].append(eid)


def server(ep):
    args, plan = ep.args, ep.plan
    events, versions, models = (plan.bundle[k] for k in ("events", "versions", "models"))
    require(
        all(len(models[v]) == MODEL_BYTES and digest(models[v]) == sha for v, sha in versions.items()),
        "source payload does not match registry",
    )
    expected = Counter(cid for _, cid in plan.jobs)
    by_client_hits = Counter(cid for (eid, cid), (_, origin) in plan.jobs.items() if eid != origin)
    ep.barrier("ready")
    ep.control_all("start")
    ep.barrier("started")
    ep.start_window()
    ep.control_all("go")
    epoch = time.monotonic_ns()
    issued, replies, drained = {}, {}, {}
    exceptions = []
    failed = threading.Event()
    due = {e["event_id"]: epoch + 1000 * e["offset_us"] for e in events}
    horizon = epoch + 1000 * plan.horizon_us
    deadline = horizon / 1e9 + args.timeout

    def collect():
        try:
            while len(drained) < args.clients:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("deadline for all grant acknowledgments and publications expired")
                kind, cid, meta, _ = ep.receive(left)
                stamp = time.monotonic_ns()
                require(
                    kind == CLIENT_CONTROL and 0 <= cid < args.clients and cid not in drained,
                    "unexpected response",
                )
                if meta["op"] == "drained":
                    require(
                        meta["jobs"] == expected[cid]
                        and meta["models"] == len(plan.models[cid])
                        and meta["hits"] == by_client_hits[cid]
                        and sum(c == cid for _, c in replies) == expected[cid],
                        f"client {cid} failed replay count checks",
                    )
                    drained[cid] = meta
                    continue
                key = (meta["event_id"], cid)
                require(key in issued and key not in replies, "unknown or duplicate job acknowledgment")
                version = plan.jobs[key][0]
                require(
                    meta == grant_meta(key[0], cid, version, versions[version], "ack"),
                    "acknowledged wrong job, recipient, version or digest",
                )
                replies[key] = stamp
        except Exception as exc:
            exceptions.append(exc)
            failed.set()

    worker = threading.Thread(target=collect, name="grant-acks", daemon=True)
    worker.start()
    dispatch = {}
    sends = []
    for offset_us, _, eid, version, members in plan.timeline:
        left = (epoch + offset_us * 1000 - time.monotonic_ns()) / 1e9
        if left > 0:
            failed.wait(left)
        if failed.is_set():
            raise exceptions[0]
        dispatch[eid] = time.monotonic_ns()
        for target in plan.calls[eid]:
            stamp = time.monotonic_ns()
            ep.send(MODEL, target, dict(op="model", event_id=eid, version=version), models[version])
            sends.append(
                dict(
                    model_send_id=eid,
                    version=version,
                    target=target,
                    sha256=versions[version],
                    scheduled_ns=epoch + 1000 * offset_us,
                    send_ns=stamp,
                    return_ns=time.monotonic_ns(),
                )
            )
        for cid in members:
            issued[eid, cid] = time.monotonic_ns()
            ep.send(SERVER_CONTROL, cid, grant_meta(eid, cid, version, versions[version], "grant"))
    # All arms observe the workload through its terminal publication, even if they send
    # nothing there. The final drain also covers any delayed relay or subscriber.
    left = (horizon - time.monotonic_ns()) / 1e9
    if left > 0:
        failed.wait(left)
    worker.join(max(0.0, deadline - time.monotonic()) + 1.0)
    if exceptions:
        raise exceptions[0]
    require(not worker.is_alive() and len(replies) == len(plan.jobs), "incomplete replay")
    end = time.monotonic_ns()
    nic = ep.end_window()
    ep.control_all("stop")
    ep.barrier("stopped")
    rows = []
    for (eid, cid), (version, origin) in plan.jobs.items():
        rows.append(
            dict(
                event_id=eid,
                cid=cid,
                version=version,
                sha256=versions[version],
                model_send_id=origin,
                planned_cache_hit=int(origin != eid),
                scheduled_ns=due[eid],
                dispatch_ns=dispatch[eid],
                grant_send_ns=issued[eid, cid],
                ack_ns=replies[eid, cid],
                latency_ms=(replies[eid, cid] - due[eid]) / 1e6,
                grant_lateness_ms=(issued[eid, cid] - due[eid]) / 1e6,
            )
        )
    with (args.out / "jobs.csv").open("x", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    with (args.out / "model_sends.csv").open("x", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(sends[0]))
        writer.writeheader()
        writer.writerows(sends)
    lag = [r["grant_lateness_ms"] for r in rows]
    latency = [r["latency_ms"] for r in rows]
    calls = sum(map(len, plan.calls.values()))
    return dict(
        jobs_expected=len(plan.jobs),
        jobs_verified=len(replies),
        grant_count=len(issued),
        cache_hits=sum(by_client_hits.values()),
        cache_hits_at_grant_arrival=sum(x["hits_at_arrival"] for x in drained.values()),
        model_present_at_grant_arrival=sum(x["present"] for x in drained.values()),
        model_send_calls=calls,
        model_app_bytes=MODEL_BYTES * calls,
        model_origin_writes=plan.origin_writes(args.transport),
        total_model_receives=sum(x["models"] for x in drained.values()),
        latency_p50_ms=percentile(latency, 50),
        latency_p95_ms=percentile(latency, 95),
        lateness_p50_ms=percentile(lag, 50),
        lateness_p95_ms=percentile(lag, 95),
        lateness_max_ms=max(lag),
        scheduled_horizon_us=plan.horizon_us,
        wall_seconds=(end - epoch) / 1e9,
        nic_training=nic,
    )


def arguments():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("role", choices=("server", "client"))
    p.add_argument("--bundle", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--session", required=True)
    p.add_argument("--transport", required=True, choices=("tcp", "tcp-relay", "dds-uc", "dds-mc"))
    p.add_argument("--policy", required=True, choices=("none", "lazy", "publish"))
    p.add_argument("--clients", type=int, default=5)
    p.add_argument("--cid", type=int, default=-1)
    p.add_argument("--ip", required=True)
    p.add_argument("--server-ip")
    p.add_argument("--relay-ip")
    p.add_argument("--port", type=int, default=19042)
    p.add_argument("--domain", type=int, default=42)
    p.add_argument("--bridge", type=Path, default=Path("build/live_bridge"))
    p.add_argument("--iface")
    p.add_argument(
        "--local-timing",
        action="store_true",
        help="Record client model verification and job readiness on a shared Linux monotonic clock",
    )
    p.add_argument("--timeout", type=float, default=120)
    p.add_argument("--ready-timeout", type=float, default=300)
    args = p.parse_args()
    if (args.role == "server" and args.cid != -1) or (
        args.role == "client" and not 0 <= args.cid < args.clients
    ):
        p.error("invalid role/CID")
    if args.transport.startswith("tcp") and not args.server_ip:
        p.error("--server-ip required for TCP")
    if args.transport == "tcp-relay" and (not args.relay_ip or args.policy != "publish"):
        p.error("tcp-relay requires --relay-ip and --policy publish")
    if args.iface and (Path(args.iface).name != args.iface or args.iface in (".", "..")):
        p.error("invalid network interface")
    if not all(math.isfinite(x) and x > 0 for x in (args.timeout, args.ready_timeout)):
        p.error("timeouts must be positive and finite")
    args.mode = "multicast" if args.transport == "dds-mc" else "unicast"
    return args


def main():
    args = arguments()
    args.out.mkdir(parents=True, exist_ok=True)
    path = args.out / "summary.json"
    with path.open("x", encoding="utf-8") as output:
        result = dict(
            status="failed",
            role=args.role,
            cid=args.cid,
            clients=args.clients,
            session=args.session,
            policy=args.policy,
            transport=args.transport,
            host=socket.gethostname(),
        )
        link = None
        try:
            bundle = load_bundle(args.bundle, load_models=args.role == "server")
            require(bundle["clients"] == args.clients, "bundle client count differs")
            result.update(trace_fingerprint=bundle["bundle_id"], algorithm=bundle["algorithm"])
            plan = Plan(bundle, args.policy)
            if args.transport.startswith("tcp"):
                from cachebench.tcp import TcpLink

                link = TcpLink(args)
            else:
                link = Link(args)
            link.ready(args.ready_timeout)
            ep = Endpoint(args, plan, link)
            if ep.local_clock:
                result["local_clock"] = ep.local_clock
            result.update((server if args.role == "server" else client)(ep))
            closing, link = link, None
            closing.close(successful=True)
            if args.transport.startswith("tcp"):
                stats = closing.stats
            else:
                records = [
                    line
                    for line in (args.out / "bridge.log").read_text().splitlines()
                    if line.startswith("BRIDGE_DONE ")
                ]
                require(len(records) == 1, "missing or duplicate DDS completion")
                values = dict(word.split("=", 1) for word in records[0].split()[1:])
                require(
                    values["session"] == args.session
                    and int(values["cid"]) == args.cid
                    and values["role"] == args.role
                    and values["mode"] == args.mode,
                    "mixed DDS bridge logs",
                )
                stats = {
                    k: int(values[k])
                    for k in ("model_requests", "model_writes", "model_applied", "model_discarded")
                }
            if args.role == "server":
                require(
                    stats["model_requests"] == result["model_send_calls"]
                    and stats["model_writes"] == result["model_origin_writes"],
                    "model write counts differ",
                )
            else:
                require(
                    stats["model_applied"] == result["model_receives"],
                    "application and transport model counts differ",
                )
                if args.transport == "tcp-relay" and args.cid == 0:
                    require(
                        stats["relay_writes"] == result["model_receives"] * (args.clients - 1),
                        "incomplete relay dissemination",
                    )
            result["transport_stats"] = stats
            result.update(
                status="completed",
                messages_sent=dict(ep.tx),
                messages_received=dict(ep.rx),
                job_control_app_tx_bytes=dict(ep.job_control_tx_bytes),
            )
        except BaseException as exc:
            result["error"] = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            try:
                if link is not None:
                    link.close()
            finally:
                json.dump(result, output, indent=2, allow_nan=False)
                output.write("\n")


if __name__ == "__main__":
    main()
