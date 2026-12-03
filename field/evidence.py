"""Cross-check DDS writes and training-job identities across the participating endpoints."""

import json


def ledger(directory):
    with (directory / "events.jsonl").open() as stream:
        for seq, line in enumerate(stream, 1):
            record = json.loads(line)
            if record["seq"] != seq:
                raise ValueError(f"non-contiguous ledger in {directory}")
            yield record


def bridge_counts(directory, role, cid, trial, mode, clients=5):
    lines = [s for s in (directory / "bridge.log").read_text().splitlines() if s.startswith("BRIDGE_DONE ")]
    if len(lines) != 1:
        raise ValueError(f"missing or duplicate final DDS counters in {directory}")
    fields = dict(part.split("=", 1) for part in lines[0].split()[1:])
    if (fields["role"], int(fields["cid"]), fields["session"], fields["mode"], int(fields["n_clients"])) != (
        role,
        cid,
        trial,
        mode,
        clients,
    ):
        raise ValueError("mixed DDS endpoint counters")
    return {
        k: int(fields[k])
        for k in (
            "model_requests",
            "model_writes",
            "model_applied",
            "model_discarded",
            "update_writes",
            "updates_received",
        )
    }


def verify(directory, trial, algorithm, mode, jobs, partial=(), clients=5):
    grants, models, uploads, received, decisions = {}, {}, {}, {}, {}

    def add(mapping, job, value):
        if job not in range(jobs) or job in mapping:
            raise ValueError(f"unexpected or repeated job {job}")
        mapping[job] = value

    for e in ledger(directory / "server"):
        kind = e["event"]
        if kind == "grant_model":
            add(grants, e["job_id"], (e["cid"], e["source_version"], e["source_sha256"]))
        elif kind == "round_model":
            if sorted(e["recipients"]) != list(range(clients)):
                raise ValueError("incorrect FedAvg recipients")
            for cid in e["recipients"]:
                add(grants, e["base_job_id"] + cid, (cid, e["source_version"], e["source_sha256"]))
        elif kind == "update_received":
            add(received, e["job_id"], (e["cid"], e["source_version"], e["sha256"]))
        elif kind in ("phase2", "fedavg_member"):
            add(decisions, e["job_id"], (e["cid"], e["accepted"]))
    writes = bridge_counts(directory / "server", "server", -1, trial, mode, clients)
    requests = jobs // clients if algorithm == "fedavg" else jobs
    expected_writes = requests if mode == "multicast" else jobs
    if (
        writes["model_writes"] != expected_writes
        or writes["model_requests"] != requests
        or writes["updates_received"] != jobs
    ):
        raise ValueError("DDS model publication or upload count differs from plan")
    discarded = 0
    for cid in range(clients):
        d = directory / f"board{cid}"
        for e in ledger(d):
            if e["event"] in ("model_received", "update_sent"):
                mapping = models if e["event"] == "model_received" else uploads
                add(mapping, e["job_id"], (cid, e["source_version"], e["sha256"]))
        counts = bridge_counts(d, "client", cid, trial, mode, clients)
        trained = sum(v[0] == cid for v in models.values())
        other = jobs - trained if (mode, algorithm) == ("multicast", "scvfl") else 0
        if (
            counts["model_applied"] != trained
            or counts["update_writes"] != trained
            or counts["model_discarded"] != other
        ):
            raise ValueError(f"board {cid} model delivery or upload count differs from ledger")
        discarded += other
    if len(grants) != jobs or grants != models or uploads != received or received.keys() != grants.keys():
        raise ValueError("model grants/receipts or uploaded/received model digests differ")
    if (
        set(decisions) & set(partial)
        or set(decisions) | set(partial) != set(grants)
        or any(cid != grants[j][0] for j, (cid, _) in decisions.items())
        or any(model[:2] != uploads[j][:2] for j, model in grants.items())
    ):
        raise ValueError("update identity or aggregation decisions differ")
    return dict(
        accepted=sum(accepted for _, accepted in decisions.values()),
        model_writes=expected_writes,
        intended_verified=jobs,
        model_discards=discarded,
    )
