"""Exercise the live Python learners and session protocol with in-memory delivery."""

from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import numpy as np

from field.evidence import verify
from field.run import load_hosts
from live.algorithm import Client, Server
from live.data import prepare
from live.link import ALL, MODEL, digest
from live.session import Ledger, client_run, server_run, IncompleteRun


class LocalLink:
    """Deliver messages to the addressed Python participant, without DDS or NIC counters."""

    def __init__(self, cid, queues):
        self.cid, self.queues = cid, queues

    def send(self, kind, cid, meta, blob=b""):
        if blob:
            meta = dict(meta, sha256=digest(blob), nbytes=len(blob))
        if self.cid >= 0:
            self.queues[-1].put((kind, self.cid, meta, blob))
        else:
            targets = range(len(self.queues) - 1) if kind == MODEL and cid == ALL else (cid,)
            for target in targets:
                self.queues[target].put((kind, target, meta, blob))

    def recv(self, timeout=30):
        return self.queues[self.cid].get(timeout=timeout)


class BoardProfiles(unittest.TestCase):
    def test_four_board_multicast_accounting(self):
        # One SCV-FL grant targets board 0. Every other board must log a discard.
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            server = root / "server"
            server.mkdir()
            events = [
                dict(event="grant_model", cid=0, source_version=0, source_sha256="original"),
                dict(event="update_received", cid=0, source_version=0, sha256="trained"),
            ]
            def write_log(path, entries):
                path.write_text("".join(json.dumps(dict(e, job_id=0, seq=i)) + "\n"
                                        for i, e in enumerate(entries, 1)))

            write_log(server / "events.jsonl", events)
            counts = (" session=pilot mode=multicast n_clients=4 model_requests={req} "
                      "model_writes={req} updates_received={req} model_applied={used} "
                      "model_discarded={other} update_writes={used}\n")
            (server / "bridge.log").write_text("BRIDGE_DONE role=server cid=-1" +
                                               counts.format(req=1, used=0, other=0))
            for cid in range(4):
                dest = root / f"board{cid}"
                dest.mkdir()
                used = int(cid == 0)
                write_log(dest / "events.jsonl", [
                    dict(event="model_received", source_version=0, sha256="original"),
                    dict(event="update_sent", source_version=0, sha256="trained"),
                ] if used else [])
                (dest / "bridge.log").write_text(f"BRIDGE_DONE role=client cid={cid}" +
                                                 counts.format(req=0, used=used, other=1-used))
            proof = verify(root, "pilot", "scvfl", "multicast", 1, partial=[0], clients=4)
            self.assertEqual((proof["model_writes"], proof["model_discards"]), (1, 3))
            # A count from another population must invalidate the result.
            path = root / "board3" / "bridge.log"
            path.write_text(path.read_text().replace("n_clients=4", "n_clients=5"))
            with self.assertRaisesRegex(ValueError, "mixed DDS endpoint"):
                verify(root, "pilot", "scvfl", "multicast", 1, partial=[0], clients=4)

    def test_subset_identity(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            full = prepare(None, root / "all")
            self.assertEqual(full["attacker"], 4)
            for n in (1, 4):
                subset = root / str(n)
                manifest = prepare(None, subset, clients=n)
                self.assertNotEqual(manifest["dataset_id"], full["dataset_id"])
                self.assertEqual(manifest["active_train_rows"], sum(full["shard_sizes"][:n]))
                self.assertIsNone(manifest["attacker"])
                self.assertEqual(len(list(subset.glob("client_*.npz"))), n)
                for cid in range(n):
                    name = f"client_{cid}.npz"
                    with np.load(root / "all" / name) as a, np.load(subset / name) as b:
                        for key in ("X", "y", "attack"):
                            np.testing.assert_array_equal(a[key], b[key])
            inventory = Path(__file__).resolve().parents[1] / "field" / "inventory.example.json"
            hosts, _ = load_hosts(inventory, 4)
            self.assertEqual([h.ssh for h in hosts], [None, "board0", "board1", "board2", "board3"])

    def test_sessions(self):
        with TemporaryDirectory() as tmp:
            for n, jobs in ((1, 10), (4, 20), (5, 10)):
                data = Path(tmp) / str(n)
                prepare(None, data, clients=n)
                for algorithm in ("fedavg", "scvfl"):
                    with self.subTest(clients=n, algorithm=algorithm):
                        self.exercise(data, n, jobs, algorithm)

    def exercise(self, data, n, jobs, algorithm):
        queues = {cid: Queue() for cid in range(-1, n)}
        common = dict(algorithm=algorithm, clients=n, buffer_size=5, seed=53, jobs=jobs,
                      session="test", mode="unicast", domain=42, iface=None, ready_timeout=30, timeout=30)
        learners = [Server(data / "server.npz")]
        learners.extend(Client(data / f"client_{cid}.npz", cid) for cid in range(n))
        ledgers = []
        with ThreadPoolExecutor(max_workers=n + 1) as pool:
            futures = []
            for cid, learner in zip(queues, learners):
                args = SimpleNamespace(**common, cid=cid, role="server" if cid == -1 else "client")
                ledger = Ledger(args, io.StringIO())
                ledgers.append(ledger)
                fn = server_run if cid == -1 else client_run
                futures.append(pool.submit(fn, LocalLink(cid, queues), args, learner, ledger))
            for future in futures:
                try:
                    future.result(timeout=60)
                except IncompleteRun:
                    # Legitimate if every participant reports the same policy halt.
                    self.assertEqual(algorithm, "scvfl")
        server, *boards = ledgers
        record = server.result
        total = record["updates_received"]
        if record.get("failure_reason"):
            self.assertEqual(record["failure_reason"], "all_clients_blocked")
            self.assertTrue(all(b.result.get("failure_reason") == "all_clients_blocked" for b in boards))
            self.assertEqual(sorted(record["blocked_clients"]), list(range(n)))
        else:
            self.assertEqual(total, jobs)
            self.assertEqual(record["aggregation_count"], jobs // (n if algorithm == "fedavg" else 5))
            self.assertTrue(0 <= record["final_metrics"]["macro_f1"] <= 1)
        self.assertGreater(total, 0)
        self.assertEqual(total, sum(b.result["jobs_trained"] for b in boards))

        def updates(items, event):
            records = (json.loads(line) for item in items for line in item.stream.getvalue().splitlines())
            return {r["job_id"]: (r["source_version"], r["sha256"]) for r in records if r["event"] == event}

        self.assertEqual(updates([server], "update_received"), updates(boards, "update_sent"))
        if n == 1:
            self.assertTrue(any(v > 0 for v, _ in updates(boards, "model_received").values()))
