"""Replay identical model requests under matched TCP and DDS caching policies."""

import argparse
import csv
import datetime
import json
from pathlib import Path
import random
import re
import statistics
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from field.run import dump, load_hosts, parallel
from cachebench.workload import load_bundle


def remote(host, program, args, data=b"", timeout=180):
    cmd = host.argv(args, program=program)
    r = subprocess.run(
        cmd, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, cwd=ROOT
    )
    if r.returncode:
        raise RuntimeError(f"{host.label}: " + r.stderr.decode(errors="replace")[-2000:])
    return r.stdout


def stage(host, directory, plan):
    # Store metadata only. The model payload must arrive through the selected transport.
    code = (
        "import pathlib,sys; p=pathlib.Path(sys.argv[1]); p.mkdir(parents=True); "
        "(p/'plan.json').write_bytes(sys.stdin.buffer.read())"
    )
    remote(host, "-c", [code, str(directory)], plan)


def row(summaries, algorithm, transport, policy, session):
    origin, *boards = summaries
    n = len(boards)
    keys = ["status", "session", "transport", "policy", "clients"]
    expected = ["completed", session, transport, policy, n]
    for i, rec in enumerate(summaries):
        if [rec[k] for k in keys] != expected or rec["cid"] != i - 1 or rec["algorithm"] != algorithm:
            raise ValueError("mixed or incomplete endpoint evidence")
        if (
            rec["trace_fingerprint"] != origin["trace_fingerprint"]
            or rec["jobs_verified"] != rec["jobs_expected"]
        ):
            raise ValueError("model verification or trace fingerprint mismatch")
    jobs = origin["jobs_verified"]
    if jobs <= 0 or sum(b["jobs_verified"] for b in boards) != jobs:
        raise ValueError("expected job count differs across endpoints")
    nics = [r["nic_training"] for r in summaries]
    if any(x[k] < 0 for x in nics for k in ("tx_bytes", "rx_bytes", "tx_dropped", "rx_dropped")):
        raise ValueError("invalid interface counters")
    return dict(
        session=session,
        algorithm=algorithm,
        transport=transport,
        policy=policy,
        fingerprint=origin["trace_fingerprint"],
        jobs=jobs,
        cache_hits=origin["cache_hits"],
        cache_hits_at_grant_arrival=origin["cache_hits_at_grant_arrival"],
        model_present_at_grant_arrival=origin["model_present_at_grant_arrival"],
        relay_forwarded_writes=boards[0]["transport_stats"].get("relay_writes", 0),
        total_applied_model_receives=origin["total_model_receives"],
        origin_model_writes=origin["model_origin_writes"],
        server_tx_B=nics[0]["tx_bytes"],
        server_rx_B=nics[0]["rx_bytes"],
        boards_rx_B=sum(x["rx_bytes"] for x in nics[1:]),
        boards_tx_B=sum(x["tx_bytes"] for x in nics[1:]),
        board0_tx_B=nics[1]["tx_bytes"],
        board0_rx_B=nics[1]["rx_bytes"],
        endpoint_drops=sum(x["rx_dropped"] + x["tx_dropped"] for x in nics),
        ack_p50_ms=origin["latency_p50_ms"],
        ack_p95_ms=origin["latency_p95_ms"],
        dispatch_lateness_p95_ms=origin["lateness_p95_ms"],
    )


def report(out, records):
    with (out / "measurements.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=records[0])
        writer.writeheader()
        writer.writerows(records)
    lines = [
        "# Cache and transport comparison",
        "",
        "Per-arm arithmetic means across completed repetitions. MB = 1,000,000 bytes. "
        "ACK P95 is the mean of per-session P95 values from scheduled grant to verified ACK at the server.",
        "",
        "| Trace | Transport | Cache policy | Runs | Jobs/run | Origin TX (MB) | Board RX sum (MB) | Board 0 TX (MB) | ACK P95 (ms) |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for key in sorted({(r["algorithm"], r["transport"], r["policy"]) for r in records}):
        group = [r for r in records if (r["algorithm"], r["transport"], r["policy"]) == key]

        def avg(field):
            return statistics.mean(r[field] for r in group)

        lines.append(
            "| {} | {} | {} | {} | {} | {:.4f} | {:.4f} | {:.4f} | {:.3f} |".format(
                *key,
                len(group),
                group[0]["jobs"],
                avg("server_tx_B") / 1e6,
                avg("boards_rx_B") / 1e6,
                avg("board0_tx_B") / 1e6,
                avg("ack_p95_ms"),
            )
        )
    (out / "RESULTS.md").write_text("\n".join(lines) + "\n")


def run(args):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,25}", args.study) or not 1 <= args.repeat <= 99:
        raise ValueError("invalid study name or repetition count")
    if not 1024 <= args.port <= 65534 or args.minutes <= 0:
        raise ValueError("use a positive timeout and an available TCP port pair within 1024..65535")
    hosts, domain = load_hosts(args.inventory, 5)
    out = ROOT / "runs" / args.study
    out.mkdir(parents=True, exist_ok=False)
    records, attempts = [], []
    try:
        env = parallel(hosts, lambda h: json.loads(h.call("probe", args.study)))
        dump(out / "environment.json", {h.label: p for h, p in zip(hosts, env)})
        if len({(p["commit"], p["code_diff_sha256"]) for p in env}) != 1 or len(
            {p["ip"] for p in env}
        ) != len(hosts):
            raise ValueError("each host needs the same Git revision and a distinct data IP")
        if len({p["nic_mac_hash"] for p in env}) != len(hosts) or any(
            p["machine_id_hash"] == env[0]["machine_id_hash"] for p in env[1:]
        ):
            raise ValueError("check NIC and DDS host identities in environment.json")
        rng = random.Random(53)
        for algorithm in ("fedavg", "scvfl"):
            source = (args.inputs / algorithm).resolve()
            bundle = load_bundle(source, load_models=True)
            if (bundle["algorithm"], bundle["clients"]) != (algorithm, len(hosts) - 1):
                raise ValueError("bundle algorithm or client count differs from the field experiment")
            expected_jobs = sum(len(e["recipients"]) for e in bundle["events"])
            plan = (source / "plan.json").read_bytes()
            (out / (algorithm + "-plan.json")).write_bytes(plan)

            def board_input(host):
                return Path("runs") / "cache-nodes" / args.study / host.label / algorithm

            parallel(hosts[1:], lambda h: stage(h, board_input(h), plan))
            for rep in range(1, args.repeat + 1):
                arms = [(t, p) for t in ("tcp", "dds-uc", "dds-mc") for p in ("none", "lazy", "publish")]
                arms.append(("tcp-relay", "publish"))
                rng.shuffle(arms)
                for transport, policy in arms:
                    session = f"{args.study}-{algorithm}-{rep:02}-{transport}-{policy}"
                    d = out / session
                    d.mkdir()
                    attempts.append(dict(session=session, status="running"))
                    dump(out / "attempts.json", attempts)
                    print(session, flush=True)

                    def launch(h):
                        role = "server" if h.cid < 0 else "client"
                        local_output = d / h.label if h.cid < 0 else board_input(h) / session
                        cli = [
                            role,
                            "--bundle",
                            str(source if h.cid < 0 else board_input(h)),
                            "--out",
                            str(local_output),
                            "--session",
                            session,
                            "--transport",
                            transport,
                            "--policy",
                            policy,
                            "--clients",
                            "5",
                            "--iface",
                            h.iface,
                            "--ip",
                            env[h.cid + 1]["ip"],
                            "--server-ip",
                            env[0]["ip"],
                            "--relay-ip",
                            env[1]["ip"],
                            "--domain",
                            str(domain),
                            "--port",
                            str(args.port),
                        ]
                        if h.cid >= 0:
                            cli += ["--cid", str(h.cid)]
                        try:
                            remote(h, "-m", ["cachebench.node", *cli], timeout=args.minutes * 60)
                        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                            return str(exc)

                    errors = parallel(hosts, launch)

                    def collect(h):
                        path = board_input(h) / session / "summary.json"
                        text = remote(
                            h,
                            "-c",
                            ["import pathlib,sys; print(pathlib.Path(sys.argv[1]).read_text())", str(path)],
                        )
                        dest = d / h.label
                        dest.mkdir()
                        (dest / "summary.json").write_bytes(text)

                    try:
                        parallel(hosts[1:], collect)
                        if any(errors):
                            raise RuntimeError("; ".join(filter(None, errors)))
                        summaries = [json.loads((d / h.label / "summary.json").read_text()) for h in hosts]
                        record = row(summaries, algorithm, transport, policy, session)
                        if bundle["bundle_id"] != record["fingerprint"] or record["jobs"] != expected_jobs:
                            raise ValueError("trace changed between paired sessions")
                        records.append(record)
                        report(out, records)
                    except Exception as exc:
                        attempts[-1].update(status="failed", error=str(exc), endpoints=errors)
                        raise
                    attempts[-1]["status"] = "completed"
                    dump(out / "attempts.json", attempts)
    finally:
        dump(out / "attempts.json", attempts)
    print(out / "RESULTS.md")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--inventory", type=Path, default=ROOT / "field/inventory.local.json")
    p.add_argument("--inputs", type=Path, default=ROOT / "data/cachebench")
    p.add_argument("--study", default=datetime.datetime.now().strftime("cache-%Y%m%d-%H%M%S"))
    p.add_argument("--repeat", type=int, default=3)
    p.add_argument("--port", type=int, default=36510)
    p.add_argument("--minutes", type=int, default=10)
    run(p.parse_args())
