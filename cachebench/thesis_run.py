"""Run the 30-client TCP controls for thesis section 6.6 on one Linux host."""

import argparse
import csv
import fcntl
import json
from pathlib import Path
import random
import subprocess
import sys
import time

from cachebench import thesis_capture
from cachebench.thesis_tools.setup_network import nodes, prepare
from cachebench.workload import load_bundle

ROOT = Path(__file__).resolve().parents[1]
TRACES = ("scvfl-s11", "scvfl-s23", "scvfl-s37", "fedavg-s11")
ARMS = {"lazy": ("tcp", "lazy"), "publish": ("tcp", "publish"), "relay": ("tcp-relay", "publish")}


def ensure(condition, message):
    if not condition:
        raise ValueError(message)


def read_csv(path):
    with path.open() as f:
        return list(csv.DictReader(f))


def write_json(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=2, allow_nan=False) + "\n")
    tmp.replace(path)


def verify(out, plan, topology, arm, name):
    # Joining client monotonic clocks to the server clock is valid in these
    # network namespaces on the same host (no time namespaces).
    source = {(e["event_id"], c): (e["offset_us"], e["version"]) for e in plan["events"] for c in e["recipients"]}
    publications = {p["version"]: p for p in plan["publications"]}
    acks = read_csv(out / "srv/jobs.csv")
    issued = {(int(a["event_id"]), int(a["cid"])): a for a in acks}
    ensure(len(acks) == len(source) and issued.keys() == source.keys(), "missing or duplicate server receipt")
    epochs = {int(a["scheduled_ns"]) - source[k][0]*1000 for k, a in issued.items()}
    ensure(len(epochs) == 1, "modified recorded schedule")
    epoch = epochs.pop()
    expected_models = {cid: {} for cid in range(30)}
    if arm == "lazy":
        seen = set()
        for e in plan["events"]:
            for cid in e["recipients"]:
                pair = cid, e["version"]
                if pair not in seen:
                    expected_models[cid][e["event_id"]] = pair[1]
                    seen.add(pair)
    else:
        for cid in expected_models:
            expected_models[cid] = {-1-v: v for v in publications}
    local_ready = []
    receipts = {v: [] for v in publications}
    summaries = [json.loads((out/ns/"summary.json").read_text()) for ns, *_ in topology]
    for rec in summaries:
        ensure(rec["status"] == "completed" and rec["trace_fingerprint"] == plan["bundle_id"] and
               rec["session"] == name and rec["jobs_expected"] == rec["jobs_verified"], "endpoint incomplete")
    for cid in range(30):
        folder = out / f"c{cid}"
        models = read_csv(folder/"local_models.csv")
        mapped = {}
        for m in models:
            v, origin = int(m["version"]), int(m["model_send_id"])
            ensure(int(m["cid"]) == cid and m["sha256"] == publications[v]["sha256"], "misdirected model")
            mapped[origin] = v
            receipts[v].append((int(m["verified_ns"]), cid))
        ensure(len(models) == len(mapped) and mapped == expected_models[cid], "model set mismatch")
        jobs = read_csv(folder/"local_jobs.csv")
        seen_jobs = set()
        for j in jobs:
            key = int(j["event_id"]), int(j["cid"])
            a = issued[key]
            due, v = source[key]
            t = int(j["ready_ns"])
            ensure(key[1] == cid and key not in seen_jobs and mapped[int(j["model_send_id"])] == v and
                   int(j["version"]) == int(a["version"]) == v and j["sha256"] == a["sha256"] == publications[v]["sha256"]
                   and epoch + due*1000 <= int(a["grant_send_ns"]) <= t <= int(a["ack_ns"]), "invalid job receipt")
            seen_jobs.add(key)
            local_ready.append((key[0], cid, t-(epoch+due*1000)))
        ensure(seen_jobs == {k for k in source if k[1] == cid}, "missing client grant")
    with (out/"client_ready.csv").open("w") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(("event_id","cid","due_to_ready_ns"))
        w.writerows(sorted(local_ready))
    if arm != "lazy":
        with (out/"last_clients.csv").open("w") as f:
            w = csv.writer(f, lineterminator="\n")
            w.writerow(("version","last_cid","publication_due_to_last_verified_ns","first_to_last_ns"))
            for v, times in receipts.items():
                due = epoch + publications[v]["offset_us"] * 1000
                last, cid = max(times)
                ensure(len(times) == 30 and min(times)[0] >= due, "missing or early publication")
                w.writerow((v, cid, last-due, last-min(times)[0]))
    relay = summaries[1]["transport_stats"]
    copies = len(publications)*29 if arm == "relay" else 0
    ensure(relay["relay_writes"] == copies and relay["relay_model_bytes_forwarded"] == copies*13712,
           "relay count or byte mismatch")
    return dict(jobs=len(source), model_receipts=sum(map(len, expected_models.values())),
                relay_copies=copies, relay_model_bytes=relay["relay_model_bytes_forwarded"],
                bundle_id=plan["bundle_id"], publications=len(publications))


def session(args):
    out = args.output.resolve()
    if Path("/proc/self/uid_map").read_text().split()[-1] != "1":
        raise RuntimeError("invoke through the outer runner with unshare -Urnm")
    subprocess.run(["mount", "--make-rprivate", "/"], check=True)
    topology = nodes(30)
    prepare(out/"logs", 30, 1)
    bundle = ROOT/"data/thesis30"/args.trace
    plan = load_bundle(bundle, load_models=True)
    board_input = out/"metadata"
    board_input.mkdir()
    (board_input/"plan.json").write_bytes((bundle/"plan.json").read_bytes())
    transport, policy = ARMS[args.arm]
    handles = thesis_capture.start(out, topology, args.binary)
    processes = []
    try:
        for i, (ns, iface, _, addr) in enumerate(topology):
            folder = out/ns
            folder.mkdir()
            cmd = ["ip","netns","exec",ns,sys.executable,"-m","cachebench.node","server" if i==0 else "client",
                   "--bundle",str(bundle if i==0 else board_input),"--out",str(folder),"--session",out.name,
                   "--transport",transport,"--policy",policy,"--clients","30","--ip",addr,"--iface",iface,
                   "--server-ip",topology[0][3],"--relay-ip",topology[1][3],"--cid",str(i-1),"--local-timing"]
            with (folder/"process.log").open("wb") as f:
                processes.append(subprocess.Popen(cmd, stdout=f, stderr=subprocess.STDOUT, cwd=ROOT))
        horizon = max(plan["publications"][-1]["offset_us"],plan["events"][-1]["offset_us"])/1e6
        end = time.monotonic()+horizon+180
        while any(p.poll() is None for p in processes):
            if time.monotonic() >= end or any(p.returncode not in (None,0) for p in processes):
                raise RuntimeError("endpoint failure; see process.log")
            time.sleep(0.15)
        ensure(all(p.returncode == 0 for p in processes), "node exited unsuccessfully")
    finally:
        for p in processes:
            if p.poll() is None:
                p.kill()
        for p in processes:
            p.wait()
        capture = thesis_capture.stop(out,handles,topology)
    outcome = verify(out, plan, topology, args.arm, out.name)
    write_json(out/"delivery.json", outcome)
    ensure(capture["capture_valid"], "invalid capture; see capture.json")


def series(args):
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    with (out/".study.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f"study already running at {out}") from None
        run_cells(args, out)


def run_cells(args, out):
    binary = args.binary.resolve()
    ensure(binary.is_file(), "compile pcapcap first")
    order = []
    rng = random.Random(66)
    for rep in range(1, 4):
        for trace in TRACES:
            arms = list(ARMS)
            rng.shuffle(arms)
            order.extend((trace, arm, rep) for arm in arms)
    for trace, arm, rep in order:
        cell = f"{trace}-{arm}-r{rep}"
        for i in range(1, 5):
            run = out/f"{cell}-a{i}"
            status = run/"status.json"
            if run.exists():
                if status.exists():
                    if json.loads(status.read_text())["valid"]:
                        break
                else:
                    write_json(status, dict(trace=trace, arm=arm, rep=rep, attempt=i, valid=False,
                                            returncode=None, reason="interrupted before verification"))
                continue
            run.mkdir()
            print(run.name, flush=True)
            cmd = ["unshare","-Urnm",sys.executable,"-m","cachebench.thesis_run",str(run),"--inner",
                   "--trace",trace,"--arm",arm,"--binary",str(binary)]
            with (run/"run.log").open("wb") as f:
                code = subprocess.run(cmd, stdout=f,stderr=subprocess.STDOUT,cwd=ROOT).returncode
            write_json(status,dict(trace=trace,arm=arm,rep=rep,attempt=i,valid=code==0,returncode=code))
            if code == 0:
                break
            print(f"{run.name} failed; evidence retained", flush=True)
            # Stop on setup/implementation failures instead of retrying identical failures.
            if not (run/"delivery.json").exists():
                raise RuntimeError(f"inspect {run}/run.log")
        else:
            raise RuntimeError(f"could not obtain a valid capture for {cell}")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    p.add_argument("--binary", type=Path, default=ROOT/"build/thesis_pcapcap")
    p.add_argument("--inner", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--trace", choices=TRACES)
    p.add_argument("--arm", choices=ARMS)
    args = p.parse_args()
    (session if args.inner else series)(args)
