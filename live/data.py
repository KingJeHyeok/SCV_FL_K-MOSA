"""Prepare a fixed five-way partition and stage the active prefix of board IDs."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import tempfile

import numpy as np

from .vendor.common import dirichlet_partition

SEED = 53
N = 5
B = 5
BOARD_COUNTS = (1, 4, 5)
C = 4
F = 15
HCRL_SHA256 = "6cb25dc34f0e113a28eceba4718e035d626d8a79210b84880e6a55b6b879bcb6"
POOL = ("label_flip_sym", "feature_noise", "gradient_reversal", "sign_flip", "alie", "minmax")


def example():
    rng = np.random.default_rng(107)
    centres = rng.normal(size=(C, F))
    arrays = []
    for n in (1000, 200):
        y = rng.permutation(np.arange(n, dtype=np.int64) % C)
        x = (centres[y] + rng.normal(0, 0.7, (n, F))).astype(np.float32)
        arrays.extend((x, y))
    return arrays


def prepare(source, dest, seed=SEED, clients=N):
    if clients not in BOARD_COUNTS:
        raise ValueError("choose 1, 4 or 5 physical boards")
    if seed != SEED:
        raise ValueError("the live profile fixes seed 53")
    if dest.exists() or dest.is_symlink():
        raise FileExistsError(dest)
    if source:
        source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
        if source_hash != HCRL_SHA256:
            raise ValueError("HCRL source SHA-256 differs from the canonical preprocessed archive")
        with np.load(source, allow_pickle=False) as archive:
            x, y, test_x, test_y = (archive[k] for k in ("X_train", "y_train", "X_test", "y_test"))
        kind = "hcrl"
    else:
        x, y, test_x, test_y = example()
        source_hash = hashlib.sha256(b"".join(a.tobytes() for a in (x, y, test_x, test_y))).hexdigest()
        kind = "synthetic"
    rng = np.random.default_rng(seed)
    shards = dirichlet_partition(y, N, 0.5, C, rng)
    rng.standard_normal(N)  # Original speed draw precedes shard fallback; real boards set their own pace.
    attack_rng = np.random.default_rng(seed * 1000003 + N)
    attacker = int(attack_rng.choice(N, 1, replace=False)[0])
    attack = POOL[int(attack_rng.integers(0, len(POOL)))]
    assert attack == "label_flip_sym"
    dataset_id = hashlib.sha256(
        f"scv-live-v1/{source_hash}/{seed}/{N}/{B}/0.5/0.2/honest".encode()
    ).hexdigest()
    if clients != N:
        dataset_id = hashlib.sha256(f"{dataset_id}/first-{clients}".encode()).hexdigest()
    dest.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(dir=dest.parent, prefix=".shards-"))
    try:
        sizes = []
        for cid, ids in enumerate(shards[:clients]):
            if len(ids) < 2:
                ids = rng.choice(len(y), 2, replace=False)
            labels = C - 1 - y[ids] if cid == attacker else y[ids]
            sizes.append(len(ids))
            np.savez(
                stage / f"client_{cid}.npz",
                X=x[ids],
                y=labels,
                cid=cid,
                seed=seed,
                dataset_id=dataset_id,
                attack=attack if cid == attacker else "",
            )
        np.savez(
            stage / "server.npz",
            X=test_x,
            y=test_y,
            sizes=sizes,
            seed=seed,
            dataset_id=dataset_id,
            rng_state=json.dumps(rng.bit_generator.state),
        )
        manifest = dict(
            dataset_id=dataset_id,
            dataset=kind,
            source_sha256=source_hash,
            seed=seed,
            n_clients=clients,
            partition_clients=N,
            buffer_size=B,
            alpha=0.5,
            byzantine_fraction=int(attacker < clients) / clients,
            attacker=attacker if attacker < clients else None,
            attack=attack if attacker < clients else None,
            policy="HONEST",
            shard_sizes=sizes,
            n_train=len(y),
            active_train_rows=sum(sizes),
            n_test=len(test_y),
        )
        manifest["artifact_sha256"] = {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(stage.glob("*.npz"))
        }
        (stage / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        stage.rename(dest)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--source", type=Path, help="preprocessed HCRL archive in data/processed/hcrldedup_f15.npz")
    group.add_argument("--example", action="store_true", help="public synthetic smoke fixture")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=SEED, choices=[SEED])
    parser.add_argument("--clients", type=int, choices=BOARD_COUNTS, default=N)
    args = parser.parse_args()
    print(json.dumps(prepare(args.source, args.output, args.seed, args.clients), indent=2))


if __name__ == "__main__":
    main()
