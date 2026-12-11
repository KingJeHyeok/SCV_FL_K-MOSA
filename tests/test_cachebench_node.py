"""Regression tests for out-of-order delivery and post-grant terminal publication."""

from types import SimpleNamespace
import unittest

from cachebench.node import Plan, client, grant_meta
from live.link import CLIENT_CONTROL, MODEL, SERVER_CONTROL, digest


class ReplayTests(unittest.TestCase):
    @staticmethod
    def plan(policy):
        payloads = {v: bytes([v]) * 13712 for v in range(2)}
        bundle = dict(
            clients=2,
            events=[
                dict(event_id=0, version=0, offset_us=0, recipients=[1]),
                dict(event_id=1, version=0, offset_us=1, recipients=[1]),
            ],
            publications=[dict(version=0, offset_us=0), dict(version=1, offset_us=2)],
            versions={v: digest(b) for v, b in payloads.items()},
        )
        return Plan(bundle, policy), payloads

    def test_same_version_jobs_have_distinct_requirements_without_reuse(self):
        self.assertEqual(self.plan("none")[0].jobs, {(0, 1): (0, 0), (1, 1): (0, 1)})
        self.assertEqual(self.plan("lazy")[0].jobs, {(0, 1): (0, 0), (1, 1): (0, 0)})
        plan, _ = self.plan("publish")
        self.assertEqual(plan.jobs, {(0, 1): (0, -1), (1, 1): (0, -1)})
        self.assertEqual(plan.models[0], {-1: 0, -2: 1})
        self.assertEqual(plan.horizon_us, 2)

    def test_grants_can_arrive_before_exact_model_and_terminal_must_be_consumed(self):
        plan, payloads = self.plan("publish")
        version0 = digest(payloads[0])
        incoming = [
            (SERVER_CONTROL, 1, {"op": "start"}, b""),
            (SERVER_CONTROL, 1, {"op": "go"}, b""),
            (SERVER_CONTROL, 1, grant_meta(0, 1, 0, version0, "grant"), b""),
            (SERVER_CONTROL, 1, grant_meta(1, 1, 0, version0, "grant"), b""),
            (MODEL, 1, dict(op="model", event_id=-1, version=0, sha256=version0), payloads[0]),
            (MODEL, 1, dict(op="model", event_id=-2, version=1, sha256=digest(payloads[1])), payloads[1]),
            (SERVER_CONTROL, 1, {"op": "stop"}, b""),
        ]
        sent = []

        def send(kind, cid, meta):
            self.assertEqual((kind, cid), (CLIENT_CONTROL, 1))
            sent.append((meta, len(incoming)))

        ep = SimpleNamespace(
            args=SimpleNamespace(
                cid=1, ready_timeout=1, timeout=1, policy="publish", transport="tcp-relay", session="test"
            ),
            fingerprint="bundle",
            plan=plan,
            send=send,
            receive=lambda timeout: incoming.pop(0),
            start_window=lambda: None,
            end_window=lambda: None,
        )
        result = client(ep)
        self.assertEqual(result["jobs_verified"], 2)
        self.assertEqual(result["cache_hits"], 2)
        self.assertEqual(result["cache_hits_at_grant_arrival"], 0)
        self.assertEqual(result["model_receives"], 2)
        self.assertEqual([left for msg, left in sent if msg["op"] == "ack"], [2, 2])
        self.assertEqual([left for msg, left in sent if msg["op"] == "drained"], [1])


if __name__ == "__main__":
    unittest.main()
