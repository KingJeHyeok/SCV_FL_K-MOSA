#!/usr/bin/env python3
"""Run one real SCV-FL or FedAvg participant using a local Fast DDS bridge."""

import argparse
from collections import deque
import json
import os
from pathlib import Path
import re
import socket
import sys
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from live.link import ALL, CLIENT_CONTROL, MODEL, SERVER_CONTROL, UPDATE, Link, digest


class IncompleteRun(RuntimeError):
    """All peers acknowledged an honest early stop at an unsatisfiable buffer."""


def require(condition, message):
    if not condition:
        raise ValueError(message)


def atomic_json(path, value):
    tmp = path.with_suffix(".tmp")
    with tmp.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write("\n")
    os.replace(tmp, path)


class Ledger:
    def __init__(self, args, stream):
        self.args, self.stream = args, stream
        self.base = dict(
            role=args.role,
            cid=args.cid,
            algorithm=args.algorithm,
            clients=args.clients,
            buffer_size=args.buffer_size,
            seed=args.seed,
            jobs_planned=args.jobs,
            session=args.session,
            mode=args.mode,
            domain=args.domain,
            host=socket.gethostname(),
        )
        self.result = dict(self.base, status="starting", nic_training=None)
        self.sequence = 0
        self.start_ns = None
        self.before = None
        self.workload = None

    def event(self, name, **data):
        self.sequence += 1
        record = dict(
            seq=self.sequence, event=name, monotonic_ns=time.monotonic_ns(), unix_ns=time.time_ns(), **data
        )
        self.stream.write(json.dumps(record, allow_nan=False, separators=(",", ":")) + "\n")
        self.stream.flush()

    def capture_request(self, learner, recipients):
        if self.workload:
            offset_us = (time.monotonic_ns() - self.start_ns) // 1000
            self.workload.request(learner.version, offset_us, recipients)

    def finish_workload(self, status):
        if self.workload and self.workload.plan["events"]:
            self.workload.plan["provenance"].update(
                outcome=status, grants=self.result["jobs_issued"],
                aggregated_jobs=self.result["jobs_aggregated"],
            )
            self.workload.write(self.args.export_workload)
            self.result["workload_id"] = self.workload.plan["bundle_id"]

    def nic(self):
        if not self.args.iface:
            return None
        path = Path("/sys/class/net") / self.args.iface
        counts = {
            k: int((path / "statistics" / k).read_text())
            for k in ("tx_bytes", "rx_bytes", "tx_dropped", "rx_dropped")
        }
        return int((path / "ifindex").read_text()), counts

    def begin(self):
        self.before = self.nic()
        self.start_ns = time.monotonic_ns()
        self.result.update(status="running", start_monotonic_ns=self.start_ns)
        self.event("training_start")

    def end(self, end_ns):
        require(self.start_ns is not None, "no measurement start")
        after = self.nic()
        self.result.update(wall_seconds=(end_ns - self.start_ns) / 1e9, end_monotonic_ns=end_ns)
        if after:
            require(self.before[0] == after[0], "interface changed during measurement")
            diffs = {k: n - self.before[1][k] for k, n in after[1].items()}
            require(min(diffs.values()) >= 0, "interface counters decreased")
            self.result["nic_training"] = dict(iface=self.args.iface, ifindex=after[0], **diffs)


def barrier(link, args, operation, timeout, validate=None):
    seen = {}
    deadline = time.monotonic() + timeout
    while len(seen) < args.clients:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(operation + " barrier timed out")
        kind, cid, meta, _ = link.recv(remaining)
        require(
            kind == CLIENT_CONTROL
            and 0 <= cid < args.clients
            and cid not in seen
            and meta["op"] == operation,
            f"unexpected {operation} barrier message from {cid}: {meta['op']}",
        )
        if validate:
            validate(cid, meta)
        seen[cid] = meta
    return seen


def send_controls(link, args, op, **metadata):
    for cid in range(args.clients):
        link.send(SERVER_CONTROL, cid, dict(op=op, **metadata))


def receive_update(cid, msg, payload, pending, ledger):
    require(cid in pending, f"unsolicited update from {cid}")
    task = pending[cid]
    require(
        msg["op"] == "update"
        and msg["job_id"] == task["job_id"]
        and msg["source_version"] == task["source_version"]
        and msg["source_sha256"] == task["source_sha256"],
        f"wrong job or source model reported by {cid}",
    )
    del pending[cid]
    ledger.result["updates_received"] += 1
    ledger.result["client_jobs"][str(cid)] += 1
    ledger.event(
        "update_received",
        cid=cid,
        job_id=task["job_id"],
        source_version=task["source_version"],
        sha256=msg["sha256"],
        source_sha256=task["source_sha256"],
        client_train_seconds=msg["train_seconds"],
    )
    return dict(task, cid=cid, weights=payload)


def aggregate(server, batch, ledger, fedavg=False):
    result = ledger.result
    record = server.fedavg(batch) if fedavg else server.aggregate(batch)
    end_ns = time.monotonic_ns()
    if ledger.workload and server.version != record["previous_version"]:
        ledger.workload.publish(server.version, (end_ns - ledger.start_ns) // 1000, server.weights)
    terminal = result["jobs_aggregated"] + len(batch) == ledger.args.jobs
    if terminal:
        ledger.end(end_ns)
    require(
        len(record["decisions"]) == len(batch)
        and sorted((d["cid"], d["job_id"]) for d in record["decisions"])
        == sorted((t["cid"], t["job_id"]) for t in batch),
        "missing or mismatched aggregation decision",
    )
    require(
        record["version"] == server.version
        and sum(bool(d["accepted"]) for d in record["decisions"]) == record["n_acc"],
        "incorrect aggregation counts",
    )
    result["jobs_aggregated"] += len(batch)
    result["updates_accepted"] += record["n_acc"]
    result["aggregation_count"] += 1
    for field in ("p1_maintenance_seconds", "p2_seconds", "aggregate_seconds"):
        require(record[field] >= 0, f"invalid {field}")
        result[field] += record[field]
    result["p1_seconds"] += record["p1_maintenance_seconds"]
    for decision in record["decisions"]:
        ledger.event("fedavg_member" if fedavg else "phase2", **decision)
    ledger.event(
        "aggregate",
        previous_version=record["previous_version"],
        version=server.version,
        n_buffer=len(batch),
        n_acc=record["n_acc"],
        model_sha256=digest(server.weights),
        p1_maintenance_seconds=record["p1_maintenance_seconds"],
        p2_seconds=record["p2_seconds"],
        aggregate_seconds=record["aggregate_seconds"],
    )
    if not terminal and server.version != record["previous_version"] and server.version % 25 == 0:
        start = time.monotonic_ns()
        metrics = server.evaluate()
        elapsed = (time.monotonic_ns() - start) / 1e9
        result["periodic_eval_seconds"] += elapsed
        result["periodic_eval_count"] += 1
        ledger.event("periodic_evaluation", version=server.version, seconds=elapsed, **metrics)


def fedavg_rounds(link, args, server, ledger):
    for base in range(0, args.jobs, args.clients):
        source = dict(source_version=server.version, source_sha256=digest(server.weights))
        pending = {c: dict(job_id=base + c, **source) for c in range(args.clients)}
        ledger.capture_request(server, pending)
        link.send(MODEL, ALL, dict(op="round_model", base_job_id=base, **source), server.weights)
        ledger.result["jobs_issued"] += args.clients
        ledger.event("round_model", base_job_id=base, recipients=list(pending), **source)
        batch = []
        while pending:
            kind, cid, msg, blob = link.recv()
            require(kind == UPDATE, "expected a synchronous update")
            batch.append(receive_update(cid, msg, blob, pending, ledger))
        aggregate(server, sorted(batch, key=lambda u: u["cid"]), ledger, fedavg=True)


def asynchronous(link, args, server, ledger):
    # Reserve each invitation against the remaining job budget before sending it.
    # A rejected client becomes eligible to declare again after the buffer is processed.
    result = ledger.result
    order = deque(range(args.clients))
    asked, pending, rejected_group, batch = {}, {}, {}, []
    serial = 0
    while result["jobs_aggregated"] < args.jobs:
        for _ in range(args.clients):
            cid = order[0]
            order.rotate(-1)
            if result["jobs_issued"] + len(asked) >= args.jobs:
                break
            if cid in pending or cid in asked or rejected_group.get(cid) == result["aggregation_count"]:
                continue
            serial += 1
            asked[cid] = serial
            link.send(SERVER_CONTROL, cid, dict(op="request_declaration", request_id=serial))
        if not (asked or pending):
            reason = f"no eligible clients can fill the remaining buffer ({len(batch)}/{args.buffer_size})"
            ledger.end(time.monotonic_ns())
            result.update(
                failure_reason="all_clients_blocked",
                final_version=server.version,
                partial_buffer_jobs=[u["job_id"] for u in batch],
                blocked_clients=sorted(rejected_group),
                model_sha256=digest(server.weights),
            )
            send_controls(link, args, "halt", reason=reason, version=server.version)
            stopped = barrier(link, args, "halted", args.timeout)
            require(
                all(result["client_jobs"][str(c)] == z["jobs_trained"] for c, z in stopped.items()),
                "client job count mismatch at incomplete stop",
            )
            ledger.finish_workload("all_clients_blocked")
            raise IncompleteRun(reason)
        kind, cid, msg, blob = link.recv()
        if kind == UPDATE:
            batch.append(receive_update(cid, msg, blob, pending, ledger))
            if len(batch) == args.buffer_size:
                aggregate(server, batch, ledger)
                batch.clear()
            continue
        require(
            kind == CLIENT_CONTROL
            and msg["op"] == "declaration"
            and cid in asked
            and asked[cid] == msg["request_id"],
            "unexpected or duplicate declaration",
        )
        declaration = msg["declaration"]
        require(
            declaration["cid"] == cid and declaration["dataset_id"] == server.dataset_id,
            "declaration shard identity mismatch",
        )
        request_id = asked.pop(cid)
        t = time.monotonic_ns()
        decision = server.declare(cid, declaration)
        elapsed = (time.monotonic_ns() - t) / 1e9
        result["p1_seconds"] += elapsed
        result["p1_declaration_seconds"] += elapsed
        status = decision["status"]
        require(status in ("granted", "rejected", "banned_wait"), "unknown Phase 1 decision")
        result["p1_counts"][status] += 1
        ledger.event("phase1", cid=cid, request_id=request_id, p1_seconds=elapsed, decision=decision)
        if status != "granted":
            rejected_group[cid] = result["aggregation_count"]
            link.send(SERVER_CONTROL, cid, dict(op="denied", request_id=request_id, status=status))
            continue
        job_id = result["jobs_issued"]
        source = dict(job_id=job_id, source_version=server.version, source_sha256=digest(server.weights))
        pending[cid] = dict(source, declaration=declaration)
        result["jobs_issued"] += 1
        ledger.capture_request(server, [cid])
        link.send(MODEL, cid, dict(op="grant_model", request_id=request_id, **source), server.weights)
        ledger.event("grant_model", cid=cid, request_id=request_id, **source)
    require(not (asked or pending or batch), "session ended with outstanding work")


def server_run(link, args, learner, ledger):
    result = ledger.result
    result.update(
        jobs_issued=0,
        updates_received=0,
        jobs_aggregated=0,
        updates_accepted=0,
        aggregation_count=0,
        client_jobs={str(c): 0 for c in range(args.clients)},
        p1_counts=dict(granted=0, rejected=0, banned_wait=0),
        p1_seconds=0.0,
        p1_declaration_seconds=0.0,
        p1_maintenance_seconds=0.0,
        p2_seconds=0.0,
        aggregate_seconds=0.0,
    )
    result.update(
        initial_model_sha256=digest(learner.weights),
        initial_version=learner.version,
        evaluation_schedule="every_25_advanced_versions_in_window_plus_final_after_window",
        periodic_eval_seconds=0.0,
        periodic_eval_count=0,
    )
    common = dict(
        algorithm=args.algorithm,
        seed=args.seed,
        clients=args.clients,
        jobs=args.jobs,
        buffer_size=args.buffer_size,
        dataset_id=learner.dataset_id,
    )

    def verify(cid, meta):
        require(
            meta["cid"] == cid and all(meta.get(k) == v for k, v in common.items()),
            f"configuration or data fingerprint mismatch for client {cid}",
        )
        require(
            meta["n_samples"] == learner.sizes[cid] and meta["n_samples"] > 0,
            f"shard size mismatch for {cid}",
        )

    hellos = barrier(link, args, "ready", args.ready_timeout, verify)
    ledger.event(
        "ready_barrier",
        data_fingerprint=learner.dataset_id,
        clients=[
            dict(cid=c, n_samples=z["n_samples"], attack=z.get("attack")) for c, z in sorted(hellos.items())
        ],
    )
    if getattr(args, "export_workload", None):
        from cachebench.workload import Recorder
        ledger.workload = Recorder(
            args.algorithm, args.clients,
            "live server CLOCK_MONOTONIC microseconds from training start; model send call and completed aggregate",
            dict(implementation="live.session", seed=args.seed, dataset_id=learner.dataset_id,
                 jobs_planned=args.jobs, buffer_size=args.buffer_size, training_transport=args.mode),
        )
        ledger.workload.publish(learner.version, 0, learner.weights)
    ledger.begin()
    send_controls(link, args, "start")
    barrier(link, args, "started", args.timeout)
    if args.algorithm == "fedavg":
        fedavg_rounds(link, args, learner, ledger)
    else:
        asynchronous(link, args, learner, ledger)
    require(
        result["jobs_issued"] == result["updates_received"] == result["jobs_aggregated"] == args.jobs,
        "incomplete job accounting",
    )
    result.update(final_version=learner.version, model_sha256=digest(learner.weights))
    send_controls(link, args, "stop", version=learner.version)
    closed = barrier(link, args, "stopped", args.timeout)
    require(
        all(result["client_jobs"][str(c)] == z["jobs_trained"] for c, z in closed.items()),
        "client and server job counts disagree",
    )
    eval_start = time.monotonic_ns()
    result["final_metrics"] = learner.evaluate()
    result["final_eval_seconds"] = (time.monotonic_ns() - eval_start) / 1e9
    ledger.event(
        "final_evaluation",
        version=learner.version,
        seconds=result["final_eval_seconds"],
        **result["final_metrics"],
    )
    ledger.finish_workload("completed")


def client_run(link, args, learner, ledger):
    hello = dict(
        op="ready",
        cid=args.cid,
        algorithm=args.algorithm,
        seed=args.seed,
        clients=args.clients,
        jobs=args.jobs,
        buffer_size=args.buffer_size,
        dataset_id=learner.dataset_id,
        n_samples=learner.n_samples,
        attack=learner.attack,
    )
    link.send(CLIENT_CONTROL, args.cid, hello)
    kind, cid, msg, _ = link.recv(args.ready_timeout)
    require((kind, cid, msg["op"]) == (SERVER_CONTROL, args.cid, "start"), "expected measurement start")
    ledger.begin()
    link.send(CLIENT_CONTROL, cid, dict(op="started"))
    jobs = set()
    request = None
    total = 0.0
    while True:
        kind, cid, msg, blob = link.recv()
        require(cid == args.cid, "wrong target client")
        op = msg["op"]
        if kind == SERVER_CONTROL and op in ("stop", "halt"):
            ledger.end(time.monotonic_ns())
            require(request is None, "client stopped while awaiting grant")
            ledger.result.update(jobs_trained=len(jobs), train_seconds=total, final_version=msg["version"])
            link.send(
                CLIENT_CONTROL, cid, dict(op="halted" if op == "halt" else "stopped", jobs_trained=len(jobs))
            )
            ledger.event(op, jobs_trained=len(jobs))
            if op == "halt":
                ledger.result["failure_reason"] = "all_clients_blocked"
                raise IncompleteRun(msg["reason"])
            return
        if (kind, op) == (SERVER_CONTROL, "request_declaration"):
            require(args.algorithm == "scvfl" and request is None, "duplicate declaration request")
            request = msg["request_id"]
            link.send(
                CLIENT_CONTROL,
                cid,
                dict(op="declaration", request_id=request, declaration=learner.declaration()),
            )
            continue
        if (kind, op) == (SERVER_CONTROL, "denied"):
            require(request is not None and request == msg["request_id"], "mismatched rejection")
            ledger.event("denied", request_id=request, status=msg["status"])
            request = None
            continue
        if args.algorithm == "fedavg":
            require((kind, op) == (MODEL, "round_model"), "expected FedAvg round model")
            job_id = msg["base_job_id"] + cid
        else:
            require(
                (kind, op) == (MODEL, "grant_model") and request is not None and request == msg["request_id"],
                "unexpected SCV-FL model grant",
            )
            request = None
            job_id = msg["job_id"]
        require(
            job_id not in jobs and 0 <= job_id < args.jobs and msg["sha256"] == msg["source_sha256"],
            "duplicate job, out-of-range job or incorrect source model",
        )
        jobs.add(job_id)
        ledger.event(
            "model_received", job_id=job_id, source_version=msg["source_version"], sha256=msg["sha256"]
        )
        start = time.monotonic_ns()
        updated = learner.train(blob, job_id)
        elapsed = (time.monotonic_ns() - start) / 1e9
        total += elapsed
        link.send(
            UPDATE,
            cid,
            dict(
                op="update",
                job_id=job_id,
                source_version=msg["source_version"],
                source_sha256=msg["sha256"],
                train_seconds=elapsed,
            ),
            updated,
        )
        ledger.event(
            "update_sent",
            job_id=job_id,
            source_version=msg["source_version"],
            train_seconds=elapsed,
            sha256=digest(updated),
        )


def arguments():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("role", choices=("server", "client"))
    ap.add_argument("--algorithm", choices=("fedavg", "scvfl"), required=True)
    ap.add_argument("--clients", type=int, default=5)
    ap.add_argument("--jobs", type=int, default=150)
    ap.add_argument("--buffer-size", type=int, default=5)
    ap.add_argument("--seed", type=int, default=53)
    ap.add_argument("--data", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--mode", choices=("unicast", "multicast"), required=True)
    ap.add_argument("--ip", required=True)
    ap.add_argument("--domain", type=int, default=42)
    ap.add_argument("--session", required=True)
    ap.add_argument("--bridge", type=Path, default=Path("build/live_bridge"))
    ap.add_argument("--cid", type=int, default=-1)
    ap.add_argument("--iface")
    ap.add_argument("--export-workload", type=Path, metavar="NEW_BUNDLE_DIR",
                    help="server only: save all model publications and timed requests for replay")
    ap.add_argument("--timeout", type=float, default=120)
    ap.add_argument("--ready-timeout", type=float, default=300)
    args = ap.parse_args()
    from live.data import B, BOARD_COUNTS
    batch = args.clients if args.algorithm == "fedavg" else B
    if args.clients not in BOARD_COUNTS or args.buffer_size != B or args.jobs <= 0 or args.jobs % batch:
        ap.error("use 1, 4 or 5 clients, SCV-FL buffer 5, and a whole number of rounds or buffers")
    if (args.role == "server" and args.cid != -1) or (
        args.role == "client" and not 0 <= args.cid < args.clients
    ):
        ap.error("server CID is -1; client ID must be in the active board range")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.session) or min(args.timeout, args.ready_timeout) <= 0:
        ap.error("invalid session label or timeout")
    if args.iface is not None and (
        not args.iface or args.iface in (".", "..") or Path(args.iface).name != args.iface
    ):
        ap.error("invalid interface name")
    if args.export_workload is not None and (
        args.role != "server" or args.export_workload.exists() or args.export_workload.is_symlink()
    ):
        ap.error("--export-workload requires a new server-side output directory")
    return args


def main():
    args = arguments()
    args.out.mkdir(parents=True, exist_ok=True)
    if any((args.out / f).exists() for f in ("summary.json", "summary.tmp", "bridge.log")):
        raise FileExistsError("existing session output; choose a new endpoint directory")
    with (args.out / "events.jsonl").open("x", encoding="utf-8") as stream:
        ledger = Ledger(args, stream)
        link = None
        try:
            from live.algorithm import Client, Server

            if args.role == "server":
                learner = Server(args.data / "server.npz", seed=args.seed)
                require(len(learner.sizes) == args.clients, "server data and active board count differ")
            else:
                learner = Client(args.data / f"client_{args.cid}.npz", args.cid, seed=args.seed)
            require(learner.seed == args.seed, "shard seed differs from session")
            ledger.result.update(data_fingerprint=learner.dataset_id)
            link = Link(args)
            link.ready(args.ready_timeout)
            ledger.event("dds_ready")
            (server_run if args.role == "server" else client_run)(link, args, learner, ledger)
            closing = link
            link = None
            closing.close(successful=True)
            ledger.result["status"] = "completed"
        except BaseException as exc:
            ledger.result.update(status="failed", error=f"{type(exc).__name__}: {exc}")
            ledger.event("error", message=ledger.result["error"])
            if isinstance(exc, IncompleteRun) and link:
                closing = link
                link = None
                closing.close(successful=True)
            raise
        finally:
            if link:
                link.close()
            atomic_json(args.out / "summary.json", ledger.result)


if __name__ == "__main__":
    main()
