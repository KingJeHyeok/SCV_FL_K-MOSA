#!/usr/bin/env python3
"""Run the four live learning trials on the selected physical boards."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
import datetime
import io
import json
import math
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tarfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from field.evidence import verify


class Host:
    def __init__(self, cid, iface, ssh=None, repo=None, python=None, ssh_config=None):
        self.cid, self.iface, self.ssh, self.repo = cid, iface, ssh, repo
        self.python = python or sys.executable
        self.ssh_config = ssh_config

    @property
    def label(self):
        return "server" if self.cid == -1 else "board" + str(self.cid)

    def argv(self, endpoint, program="field/endpoint.py"):
        args = [self.python, program, *endpoint]
        if self.ssh is None:
            return args
        remote = "cd " + shlex.quote(self.repo) + " && exec " + shlex.join(args)
        config = ["-F", self.ssh_config] if self.ssh_config else []
        return ["ssh", *config, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", self.ssh, remote]

    def call(self, action, study, args=(), data=b"", timeout=120):
        endpoint = [action, "--cid", str(self.cid), "--iface", self.iface, "--study", study, *args]
        r = subprocess.run(
            self.argv(endpoint),
            cwd=ROOT,
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
        if r.returncode:
            raise RuntimeError(f"{self.label} {action}: {r.stderr.decode(errors='replace')[-2000:]}")
        return r.stdout


def load_hosts(path, clients=None):
    cfg = json.loads(path.read_text())
    boards = cfg["boards"]
    if clients is None:
        clients = len(boards)
    if clients not in (1, 4, 5) or not clients <= len(boards) <= 5:
        raise ValueError("provide enough ordered inventory entries for the selected 1, 4 or 5 boards")
    hosts = [Host(-1, cfg["server_interface"])]
    for i, b in enumerate(boards[:clients]):
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*", b["ssh"]):
            raise ValueError("use an SSH host alias or user@hostname")
        hosts.append(
            Host(
                i,
                b["interface"],
                b["ssh"],
                b.get("repo", cfg["remote_repo"]),
                b.get("python", cfg.get("remote_python", ".venv/bin/python")),
                cfg.get("ssh_config"),
            )
        )
    return hosts, cfg.get("domain", 42)


def parallel(nodes, fn):
    with ThreadPoolExecutor(max_workers=len(nodes)) as pool:
        return list(pool.map(fn, nodes))


def dump(path, obj):
    path.write_text(json.dumps(obj, indent=2, allow_nan=False) + "\n")


def collect(host, study, trial, directory):
    data = host.call("collect", study, ["--trial", trial])
    dest = directory / host.label
    dest.mkdir()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for item in archive:
            if not item.isfile() or item.name not in (
                "events.jsonl",
                "summary.json",
                "bridge.log",
                "nic.json",
                "console.log",
            ):
                raise ValueError("unexpected item in endpoint evidence archive")
            with (dest / item.name).open("xb") as f:
                f.write(archive.extractfile(item).read())


def result(directory, trial, algorithm, mode, jobs, dataset_id, halted=False, clients=5):
    nodes = ["server"] + ["board" + str(i) for i in range(clients)]
    summaries = []
    for node in nodes:
        d = directory / node
        rec = json.loads((d / "summary.json").read_text())
        outer = json.loads((d / "nic.json").read_text())
        expected_status = "failed" if halted else "completed"
        if halted and rec.get("failure_reason") != "all_clients_blocked":
            raise ValueError("endpoints did not agree on all-clients-blocked halt")
        if (
            rec["status"] != expected_status
            or not outer["valid_window"]
            or outer["child_returncode"] != (1 if halted else 0)
        ):
            raise ValueError(f"{node} did not finish cleanly")
        if rec["algorithm"] != algorithm or rec["session"] != trial or rec["mode"] != mode:
            raise ValueError(f"{node} summary does not match this trial")
        if (rec["data_fingerprint"], rec["seed"], rec["buffer_size"], rec["clients"]) != (
            dataset_id, 53, 5, clients
        ):
            raise ValueError("inconsistent training preset")
        nic = rec["nic_training"]
        for k in ("tx_bytes", "rx_bytes", "tx_dropped", "rx_dropped"):
            if type(nic[k]) is not int or not 0 <= nic[k] <= outer["delta"][k]:
                raise ValueError(f"{node} {k} is outside the enclosing process window")
        summaries.append(rec)
    s = summaries[0]
    partial = s.get("partial_buffer_jobs", [])
    trained = s["updates_received"]
    if halted and (algorithm != "scvfl" or sorted(s["blocked_clients"]) != list(range(clients)) or trained >= jobs):
        raise ValueError("inconsistent all-clients-blocked halt")
    if (
        s["jobs_planned"] != jobs
        or not (s["jobs_issued"] == trained == s["jobs_aggregated"] + len(partial))
        or (not halted and trained != jobs)
    ):
        raise ValueError("incomplete work budget")
    proof = verify(directory, trial, algorithm, mode, trained, partial, clients=clients)
    if s["updates_accepted"] != proof["accepted"]:
        raise ValueError("accepted update count differs from the event log")
    nics = [r["nic_training"] for r in summaries]
    f1 = None if halted else s["final_metrics"]["macro_f1"]
    if (
        (f1 is not None and not 0 <= f1 <= 1)
        or not math.isfinite(s["wall_seconds"])
        or s["wall_seconds"] <= 0
    ):
        raise ValueError("invalid final metrics")
    return dict(
        trial=trial,
        clients=clients,
        dataset_id=dataset_id,
        algorithm=algorithm,
        dds=mode,
        status="all_clients_blocked" if halted else "completed",
        planned_jobs=jobs,
        trained_jobs=trained,
        time_to_halt_s=s["wall_seconds"] if halted else None,
        accepted_updates=s["updates_accepted"],
        wall_s=None if halted else s["wall_seconds"],
        phase1_s=s["p1_seconds"],
        phase2_s=s["p2_seconds"],
        aggregate_s=s["aggregate_seconds"],
        verification_s=s["p1_seconds"] + s["p2_seconds"],
        periodic_eval_s=s["periodic_eval_seconds"],
        initial_model_sha256=s["initial_model_sha256"],
        p1_rejected=s["p1_counts"]["rejected"],
        p1_banned_wait=s["p1_counts"]["banned_wait"],
        model_writes=proof["model_writes"],
        intended_model_receipts=proof["intended_verified"],
        other_model_discards=proof["model_discards"],
        model_payload_downlink_B=13712 * proof["model_writes"],
        macro_f1=f1,
        uplink_server_rx_B=nics[0]["rx_bytes"],
        downlink_server_tx_B=nics[0]["tx_bytes"],
        boards_tx_B=sum(n["tx_bytes"] for n in nics[1:]),
        boards_rx_B=sum(n["rx_bytes"] for n in nics[1:]),
        interface_rx_drops=sum(n["rx_dropped"] for n in nics),
        interface_tx_drops=sum(n["tx_dropped"] for n in nics),
    )


def reports(out, rows):
    with (out / "measurements.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    lines = [
        f"# Live learning measurements ({rows[0]['clients']} boards)",
        "",
        "Trial-level results. Bytes cover the measured interface window. Timing is server monotonic wall time.",
        "",
        "| Trial | Outcome | Jobs | Accepted | Wall (s) | Phase 1 (s) | Phase 2 (s) | Macro-F1 | Server RX (B) | Server TX (B) | Board RX sum (B) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        wall = "—" if r["wall_s"] is None else format(r["wall_s"], ".3f")
        f1 = "—" if r["macro_f1"] is None else format(r["macro_f1"], ".5f")
        lines.append(
            "| {trial} | {status} | {trained_jobs}/{planned_jobs} | {accepted_updates} | {wall} | {phase1_s:.3f} | {phase2_s:.3f} | {f1} | {uplink_server_rx_B} | {downlink_server_tx_B} | {boards_rx_B} |".format(
                wall=wall, f1=f1, **r
            )
        )
    lines.extend(
        [
            "",
            "All-blocked rows contain partial measurements. Completion time and terminal Macro-F1 are reported only for completed trials.",
        ]
    )
    (out / "RESULTS.md").write_text("\n".join(lines) + "\n")


def run(args, hosts, domain):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", args.study) or not 1 <= args.repeat <= 99:
        raise ValueError("use a unique study label of 1..32 letters/digits/_/- and 1..99 repetitions")
    clients = len(hosts) - 1
    if args.jobs is None:
        args.jobs = 160 if clients == 4 else 150
    if not 0 <= domain <= 230 or args.jobs <= 0 or args.jobs % 5 or args.jobs % clients or args.minutes <= 0:
        raise ValueError(f"check domain and timeout; jobs must be positive and divisible by 5 and {clients}")
    out = (ROOT / "runs" / args.study).resolve()
    out.parent.mkdir(exist_ok=True)
    out.mkdir()
    print("Results:", out, flush=True)
    dump(out / "status.json", {"status": "running"})
    try:
        pre = parallel(hosts, lambda h: json.loads(h.call("probe", args.study)))
        dump(out / "environment.json", dict(zip((h.label for h in hosts), pre)))
        for key in ("commit", "code_diff_sha256", "numpy", "scipy", "sklearn"):
            if len({p[key] for p in pre}) != 1:
                raise ValueError("hosts differ in " + key)
        if len({p["torch"].split("+")[0] for p in pre}) != 1:
            raise ValueError("hosts differ in PyTorch version")
        # Stock Jetson images share /etc/machine-id. Fast DDS drops unicast locators of peers
        # with its own machine-id, so only the server's must differ; the NIC MAC identifies boards.
        for key in ("nic_mac_hash", "ip"):
            if len({p[key] for p in pre}) != len(hosts):
                raise ValueError("duplicate " + key + " in inventory")
        if any(p["machine_id_hash"] == pre[0]["machine_id_hash"] for p in pre[1:]):
            raise ValueError("a board shares the server's /etc/machine-id")
        split = out / "input"
        source = ["--example"] if args.example else ["--source", str(args.hcrl.resolve())]
        subprocess.run(
            [sys.executable, "-m", "live.data", *source, "--clients", str(clients), "--output", str(split)],
            cwd=ROOT, check=True
        )
        manifest = json.loads((split / "manifest.json").read_text())

        def stage(h):
            b = (split / ("client_%d.npz" % h.cid)).read_bytes()
            h.call("stage", args.study, ["--digest", manifest["artifact_sha256"]["client_%d.npz" % h.cid]], b)

        parallel(hosts[1:], stage)
        rows = []
        for rep in range(args.repeat):
            arms = [
                ("fedavg", "unicast"),
                ("scvfl", "unicast"),
                ("scvfl", "multicast"),
                ("fedavg", "multicast"),
            ]
            for alg, mode in arms if rep % 2 == 0 else reversed(arms):
                trial = f"{args.study}-{rep + 1:02}-{alg}-{mode}"
                print("Starting", trial, flush=True)
                d = out / trial
                d.mkdir()
                common = [
                    "--trial",
                    trial,
                    "--algorithm",
                    alg,
                    "--mode",
                    mode,
                    "--jobs",
                    str(args.jobs),
                    "--clients",
                    str(clients),
                    "--domain",
                    str(domain),
                    "--minutes",
                    str(args.minutes),
                ]

                def launch(h):
                    extra = ["--server-data", str(split)] if h.cid == -1 else []
                    if h.cid == -1 and args.export_workloads and rep == 0 and mode == "unicast":
                        extra.extend(["--export-workload", str(out/"workloads"/alg)])
                    try:
                        h.call("run", args.study, common + extra, timeout=args.minutes * 60 + 45)
                    except Exception as exc:
                        return str(exc)

                errors = parallel(hosts, launch)
                parallel(hosts, lambda h: collect(h, args.study, trial, d))
                halted = all(errors) and all(
                    (d / h.label / "summary.json").exists()
                    and json.loads((d / h.label / "summary.json").read_text()).get("failure_reason")
                    == "all_clients_blocked"
                    for h in hosts
                )
                if any(errors) and not halted:
                    raise RuntimeError("; ".join(filter(None, errors)))
                record = result(d, trial, alg, mode, args.jobs, manifest["dataset_id"], halted, clients=clients)
                if rows and rows[0]["initial_model_sha256"] != record["initial_model_sha256"]:
                    raise ValueError("arms started with different model weights")
                rows.append(record)
                reports(out, rows)
        finished = sum(r["status"] == "completed" for r in rows)
        dump(
            out / "status.json",
            {
                "status": "completed" if finished == len(rows) else "finished_with_incomplete_trials",
                "attempted": len(rows),
                "completed": finished,
                "all_clients_blocked": len(rows) - finished,
                "source": "fixture" if args.example else "HCRL",
            },
        )
        print(out / "RESULTS.md", flush=True)
    except BaseException as exc:
        dump(out / "status.json", {"status": "incomplete", "error": str(exc)})
        raise
    return out


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--inventory", type=Path, default=ROOT / "field" / "inventory.local.json")
    p.add_argument("--clients", type=int, choices=(1, 4, 5),
                   help="use the first N inventory boards (default: all configured boards)")
    p.add_argument("--study", default=datetime.datetime.now().strftime("fl-%Y%m%d-%H%M%S"))
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--hcrl", type=Path)
    group.add_argument("--example", action="store_true")
    p.add_argument("--jobs", type=int, help="jobs per arm (default: 160 with four boards; otherwise 150)")
    p.add_argument("--export-workloads", action="store_true",
                   help="save the first unicast source run for each algorithm under STUDY/workloads")
    p.add_argument("--repeat", type=int, default=1)
    p.add_argument("--minutes", type=int, default=60, help="hard timeout per trial")
    return p


if __name__ == "__main__":
    args = parser().parse_args()
    directory = run(args, *load_hosts(args.inventory, args.clients))
    if json.loads((directory / "status.json").read_text())["status"] != "completed":
        sys.exit(2)
