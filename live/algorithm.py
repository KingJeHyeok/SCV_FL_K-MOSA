"""CPU learning endpoints for SCV-FL and synchronous FedAvg."""

from collections import deque
import json
import math
from time import perf_counter

import numpy as np
import torch

from .data import B, C, F, SEED
from .vendor import model
from .vendor.common import av3_peer_threshold, make_summary, per_class_f1
from .vendor.local import local_train
from .vendor.phase1 import Phase1
from .vendor.phase2 import kappa_threshold_quantile, probe_grad, probe_loss_only, synth_probe

CONSTANTS = dict(alpha_fp=0.02, theta=20, n_trees=150, h_fallback_min=40)
PARAMS = dict(
    reference=dict(if_max_samples=256, exclude_own_cid_when_scoring=True, evict_by_theta=True),
    fallback=dict(mad_scale=1.4826, eps=1.0e-9),
)
MODEL_BYTES = 3428 * 4


def _net(seed):
    torch.set_num_threads(1)
    torch.manual_seed(seed)
    return model.MLP(F, C)


def _weights(data):
    if len(data) != MODEL_BYTES:
        raise ValueError("wrong model byte length")
    vec = np.frombuffer(data, dtype="<f4")
    if not np.isfinite(vec).all():
        raise ValueError("nonfinite model")
    return torch.from_numpy(vec.astype(np.float32, copy=True))


def _pack(weights):
    return weights.detach().numpy().astype("<f4", copy=False).tobytes()


def _number(value):
    return float(value) if math.isfinite(value) else None


class Client:
    def __init__(self, path, cid, seed=SEED):
        with np.load(path, allow_pickle=False) as shard:
            self.cid, self.seed = int(shard["cid"]), int(shard["seed"])
            if cid != self.cid or seed != self.seed or seed != SEED:
                raise ValueError("client artifact does not match requested cid/seed")
            self.dataset_id = str(shard["dataset_id"])
            self.attack = str(shard["attack"]) or None
            x, y = shard["X"], shard["y"]
        self.Xt, self.yt = torch.from_numpy(x), torch.from_numpy(y)
        self.n_samples = len(y)
        self.summary = make_summary(x, y, C)
        self.net = _net(seed)
        self.device = torch.device("cpu")
        self.C = C
        self.local = dict(lr=0.05, momentum=0.0, batch_size=32, local_steps=18)

    def declaration(self):
        return dict(
            cid=self.cid,
            dataset_id=self.dataset_id,
            n_samples=self.n_samples,
            vec=self.summary["vec"].tolist(),
        )

    def train(self, weights, job_id):
        if type(job_id) is not int or job_id < 0:
            raise ValueError("invalid training job ID")
        self.w = _weights(weights)
        # Real workers cannot share the simulator's single mutable scheduling RNG.
        # A grant's global job number and client ID select its reproducible batch stream.
        self.rng = np.random.default_rng(np.random.SeedSequence([self.seed, self.cid, job_id]))
        learned = local_train(self, self)
        return _pack(self.w + (learned - self.w))


class Server:
    def __init__(self, path, seed=SEED):
        with np.load(path, allow_pickle=False) as shard:
            self.seed = int(shard["seed"])
            if self.seed != seed or seed != SEED:
                raise ValueError("server artifact does not match requested seed")
            self.dataset_id = str(shard["dataset_id"])
            self.sizes = list(map(int, shard["sizes"]))
            self.Xte, self.yte = torch.from_numpy(shard["X"]), shard["y"]
            rng_state = json.loads(str(shard["rng_state"]))
        self.net = _net(seed)
        self.w = model.get_flat(self.net).clone()
        self.version = 0
        rng = np.random.default_rng()
        rng.bit_generator.state = rng_state
        self.p1 = Phase1(CONSTANTS, PARAMS, rng)
        self.p1.refit(0)
        self.banned = {}
        self.flagged_admissions = {}
        self.kappa_hist, self.peer_hist = deque(), deque()
        self.probe_rng = np.random.default_rng(seed + 991)
        self.peer_rng = np.random.default_rng(seed + 5151977)

    @property
    def weights(self):
        return _pack(self.w)

    def _summary(self, cid, declaration):
        if not (
            0 <= cid < len(self.sizes)
            and declaration["cid"] == cid
            and declaration["dataset_id"] == self.dataset_id
            and declaration["n_samples"] == self.sizes[cid]
        ):
            raise ValueError("declaration shard identity mismatch")
        v = np.asarray(declaration["vec"], dtype=np.float64)
        if v.shape != (C * F + F + C,) or not np.isfinite(v).all():
            raise ValueError("invalid declaration vector")
        means = v[: C * F].reshape(C, F).astype(np.float32)
        var = v[C * F : -C].astype(np.float32)
        hist = v[-C:]
        if (var < 0).any() or (hist < 0).any() or not np.isclose(hist.sum(), 1):
            raise ValueError("invalid class histogram or variance")
        return dict(vec=v, class_means=means, var=var, hist=hist)

    def declare(self, cid, declaration):
        s = self._summary(cid, declaration)
        if cid in self.banned and self.version - self.banned[cid] <= 10:
            return dict(status="banned_wait", version=self.version, score=None, threshold=None)
        self.banned.pop(cid, None)
        score, threshold, mode = self.p1.score_for(cid, s["vec"])
        rejected = math.isfinite(threshold) and score > threshold
        if rejected:
            self.banned[cid] = self.version
            admitted = self.flagged_admissions.get(cid)
            if admitted is None or self.version - admitted > CONSTANTS["theta"]:
                self.p1.add(s["vec"], self.version, cid)
                self.flagged_admissions[cid] = self.version
        else:
            self.p1.add(s["vec"], self.version, cid)
        return dict(
            status="rejected" if rejected else "granted",
            version=self.version,
            score=_number(score),
            threshold=_number(threshold),
            mode=mode,
        )

    def _decide(self, updates, sums, local_weights):
        scores, peer_losses = [], []
        for i, (s, wi) in enumerate(zip(sums, local_weights)):
            x, y = synth_probe(s, 384, self.probe_rng)
            grad, _ = probe_grad(self.net, self.w, x, y, C, "cpu")
            delta = wi - self.w
            scores.append(float(torch.dot(delta, -grad) / (delta.norm() * grad.norm() + 1e-12)))
            peers = [j for j in range(len(sums)) if j != i]
            j = peers[int(self.peer_rng.integers(0, len(peers)))]
            x, y = synth_probe(sums[j], 384, self.peer_rng)
            before = probe_loss_only(self.net, self.w, x, y, C, "cpu")
            after = probe_loss_only(self.net, self.w + delta, x, y, C, "cpu")
            peer_losses.append(after - before)
        model.set_flat(self.net, self.w)
        median = float(np.median(scores))
        kappa_cut = -math.inf
        if median > 0:
            history = [k for _, values in self.kappa_hist for k in values]
            kappa_cut, _, _ = kappa_threshold_quantile(
                history, 0.02, median, float(np.median(np.abs(np.array(scores) - median)))
            )
        reference = [k for _, values in self.peer_hist for k in values]
        peer_cut = av3_peer_threshold(reference, 0.02)
        pool = [p for k, p in zip(scores, peer_losses) if k >= kappa_cut]
        self.kappa_hist.append((self.version, scores))
        if pool:
            self.peer_hist.append((self.version, pool))
        for history in (self.kappa_hist, self.peer_hist):
            while history and history[0][0] < self.version - CONSTANTS["theta"]:
                history.popleft()
        decisions = []
        for u, k, p in zip(updates, scores, peer_losses):
            accepted = k >= kappa_cut and p <= peer_cut
            if not accepted:
                self.banned[u["cid"]] = self.version
            decisions.append(
                dict(
                    cid=u["cid"],
                    job_id=u["job_id"],
                    accepted=bool(accepted),
                    score=_number(k),
                    threshold=_number(kappa_cut),
                    peer_score=_number(p),
                    peer_threshold=_number(peer_cut),
                    peer_rejected=bool(p > peer_cut),
                    abstained=median <= 0,
                )
            )
        return decisions

    def aggregate(self, updates):
        if len(updates) != B:
            raise ValueError("SCV-FL expects one complete B=5 buffer")
        start = perf_counter()
        previous = self.version
        sums = [self._summary(u["cid"], u["declaration"]) for u in updates]
        weights = [_weights(u["weights"]) for u in updates]
        if any(not 0 <= u["source_version"] <= previous for u in updates):
            raise ValueError("invalid source version")
        decisions = self._decide(updates, sums, weights)
        judged = perf_counter()
        keep = [i for i, row in enumerate(decisions) if row["accepted"]]
        maintenance = 0.0
        if keep:
            began_evict = perf_counter()
            self.p1.evict(previous)
            maintenance += perf_counter() - began_evict
            ref = np.asarray(self.p1.H_vec).mean(axis=0) if self.p1.size() else None
            deltas = torch.stack([weights[i] - self.w for i in keep])
            norms = deltas.norm(dim=1)
            scales = torch.clamp(float(norms.median()) / (norms + 1e-12), max=1.0)
            mix = []
            for i in keep:
                decay = math.exp(-0.3 * (previous - updates[i]["source_version"]))
                if ref is None:
                    mix.append(decay)
                else:
                    v = sums[i]["vec"]
                    relevance = 0.5 * (
                        1 + float(np.dot(v, ref) / (np.linalg.norm(v) * np.linalg.norm(ref) + 1e-12))
                    )
                    mix.append(0.6 * decay + 0.4 * relevance)
            wt = torch.as_tensor(np.asarray(mix, dtype=np.float32))
            clipped = deltas * scales[:, None]
            if float(wt.sum()) > 1e-12:
                self.w = self.w + (wt[:, None] * clipped).sum(0) / float(wt.sum())
            self.version += 1
            began_refit = perf_counter()
            self.p1.refit(self.version)
            maintenance += perf_counter() - began_refit
        return dict(
            previous_version=previous,
            version=self.version,
            n_acc=len(keep),
            decisions=decisions,
            p2_seconds=judged - start,
            p1_maintenance_seconds=maintenance,
            aggregate_seconds=perf_counter() - judged - maintenance,
        )

    def fedavg(self, updates):
        start = perf_counter()
        previous = self.version
        clients = len(self.sizes)
        if sorted(u["cid"] for u in updates) != list(range(clients)) or any(
            u["source_version"] != previous for u in updates
        ):
            raise ValueError("FedAvg expects each active client once on the same current version")
        deltas = torch.stack([_weights(u["weights"]) - self.w for u in updates])
        self.w = self.w + deltas.sum(0) / clients
        self.version += 1
        decisions = [
            dict(
                cid=u["cid"],
                job_id=u["job_id"],
                accepted=True,
                score=None,
                threshold=None,
                peer_score=None,
                peer_threshold=None,
                peer_rejected=False,
            )
            for u in updates
        ]
        return dict(
            previous_version=previous,
            version=self.version,
            n_acc=clients,
            decisions=decisions,
            p2_seconds=0.0,
            p1_maintenance_seconds=0.0,
            aggregate_seconds=perf_counter() - start,
        )

    def evaluate(self):
        model.set_flat(self.net, self.w)
        with torch.no_grad():
            pred = self.net(self.Xte).argmax(1).numpy()
        return dict(
            macro_f1=float(np.mean(per_class_f1(self.yte, pred, C))),
            accuracy=float((pred == self.yte).mean()),
        )
