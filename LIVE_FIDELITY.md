# Five-client live training profile

## Data preparation

Run these commands from the project root on the machine that holds the data.

```sh
# HCRL experiment
python3 -m live.data --source data/processed/hcrldedup_f15.npz --output private-shards

# Synthetic installation check, using generated four-class samples
python3 -m live.data --example --output smoke-shards
```

The HCRL input is the preprocessed archive with SHA-256 `6cb25dc34f0e113a28eceba4718e035d626d8a79210b84880e6a55b6b879bcb6`. It contains 28,101 training samples and 4,885 held-out test samples, each with 15 features. The preprocessing uses a temporal split by device stream, training-only standardization and removal of test rows that exactly match training features. The live loader uses the arrays as stored.

Preparation writes one `client_i.npz` per client, `server.npz`, and `manifest.json`. Give each board only its own client NPZ. It contains that board's local training rows and targets, identity and experimental attack assignment. The server NPZ contains the test set, expected shard sizes, partition identity and RNG state. It contains no client training samples. The manifest identifies the source digest, split parameters, attacker, sample counts and SHA-256 of each prepared NPZ. Save the manifest on the preparation host to verify copied files. A shared dataset ID binds the artifacts to a source and preparation profile. The synthetic fixture uses a separate ID and 1,000 training / 200 test samples; report it as synthetic.

## Learning and verification

The profile uses five clients, buffer size five, Dirichlet α = 0.5, seed 53, 20% mixed contamination and HONEST declarations. Seed 53 occurs in the original 30-seed evaluation. The five-client profile is a board-scale execution. Original experiment code comes from revision `09d4e0d823060c8fd8c29ca7b90ad43ea8f796f0`. The reusable partition, model, SGD, declaration, detector, probe and metric routines are in `live/vendor/`. `live/algorithm.py` applies only the selected Full SCV-FL or synchronous FedAvg policy.

- **Partition and attack.** The reference client-partition and mixed-attack RNGs assign the attacker independently of the train/test split. At this seed, C4 draws symmetric label flipping from the original six-type pool. Its local training labels are mapped to `3 − y`, and it declares the summary of the transformed training data. The HCRL training shard sizes are 4,532, 12,329, 921, 1,588 and 8,731 for C0 through C4.
- **Local model.** The 15→64→32→4 MLP applies affine LayerNorm and ReLU in each hidden layer. Each job trains the model version sent to that client using 18 mini-batch SGD steps, batch size 32, learning rate 0.05, zero momentum and class-balanced cross entropy. The payload is 3,428 little-endian float32 parameters, 13,712 bytes.
- **Phase 1.** The client sends 79 summary values: class means (4×15), feature variances (15) and class proportions (4). Scoring excludes the client's own history. The original MAD fallback and isolation forest use a 20-version window, 40-reference switch, 150 trees and 0.02 target false-positive rate. A flagged declaration is denied. The flagged history admission cap is one per client per 20-version window. A ban starting at version t remains active through t+10.
- **Phase 2.** Each of five arrivals is tested using a 384-sample probe from its own declaration and a second probe from a randomly selected *other buffer entry*. κ is the cosine of the submitted delta and negative probe gradient at the current model. The no-floor κ quantile and peer-loss tests use retained reference histories and the original cold-start rules. Phase 2 can exclude an update from a client previously approved by Phase 1. Peer references include pre-peer κ passes, as in the original code.
- **SCV-FL aggregation.** Accepted deltas are clipped at the median accepted norm and weighted by staleness and declaration relevance (β = 0.6, λ = 0.3). If every update is rejected, the model version stays fixed. The disjoint elapsed-time counters report Phase 2 verification, Phase 1 history maintenance (eviction/refit), and subsequent aggregation work.
- **FedAvg.** One synchronous round has one update per client against the same source version. The original baseline assigns equal weights in this case. The live implementation computes the same mean of deltas, skips both filters and records zero Phase 2 seconds. Accuracy and macro-F1 use the server test split.

## Timing and randomness

Board arrival order drives buffering and staleness. The simulator used one RNG for local mini-batch seeds, simulated training durations and parts of Phase 1. The distributed implementation assigns local mini-batch RNG streams using `(seed, cid, job_id)`. The server starts its Phase 1 RNG at the original state after partitioning. Synthetic jitter and speed delays are omitted. The own-probe and peer-probe streams retain their original seed offsets. Different transport, arrival order and parallel CPU execution can therefore yield different model trajectories. Report the measured sequence and held-out metrics for each physical run.

The native FedAvg reference uses no Phase 1 declaration exchange. Dataset identity and shard size in connection metadata identify clients independently of that comparison.

## Controlled numerical comparison

On the authenticated HCRL split, the five local tensors, attacked labels, 79-value declarations and initial model bytes matched the original engine. For identical initial weights and a shared mini-batch RNG state, one local training result also matched byte for byte. A controlled run supplied the same 150 ordered updates and synchronized the forest RNG before each declaration. The live implementation agreed with the reference on all declaration outcomes (150 grants, one rejection, three ban waits), update decisions and κ scores. It rejected six updates in peer verification. All 30 resulting global models matched byte for byte. The terminal test macro-F1 was 0.7873409505933731 in both implementations. This is a policy-equivalence check under matched inputs; physical board runs determine their own timing and order.
