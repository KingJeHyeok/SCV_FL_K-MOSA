"""Rebuild the thesis §6.6 30-client TCP extension inputs from the frozen SDA-FL checkout."""
import argparse
import csv
import io
import json
from pathlib import Path

from cachebench.workload import MODEL_BYTES, Recorder, digest, load_bundle

CANDIDATE = Path('loop/code/flcomm_bench_c3_20261126/candidates/FLCOMM-CAND-20261126-C3')
FINGERPRINTS = {
    'scvfl-s11': ('48f4cf660666b3abf371fc8b743a30d488763541709d2b0594b3d507c9db6206', '10c5c0bd580d1eb3f3089c6b6637a7c77a5caf4a8fd35b477cb31809347abb8a', '22710527a8cb9d2354d970760bd9e6a2250d4db35c1e31aa1dad520abd97ac45'),
    'scvfl-s23': ('6737a14263b1272238078601c559d3bb279a318f7e614c08faad6d2c41f9f66a', '508c242a02e413bfb05c17f8d21b23cc968b2d95a9dc577cdd8ea1e9d98f87ec', '6865daf363c986d69b2fa1053e24d79bfb62357af8374e2e18214a9e6721b178'),
    'scvfl-s37': ('1230fdde9fe198c37ad1220cb648b4a1f5f62db51114056c52b46fa8bc21e17a', '99a3f188e2d8e98bca5e81b78afd5e55ba7c4a3c750745fbd4283a7ff13ad727', '0090500a97dd01e426aeba7bf999bed9e604fe62513359df8bdd5b2586e0317d'),
    'fedavg-s11': ('18c82a4dc51e514e42f3626a373f6f261bf092ae306d9b3206a3384a680525a5', 'e6502e2460c4906ad1ff33f976670b37b5ea904a4b9d1a56c1b503ee550f5c93', '42c258cd8540bcbf73fabf884477f13a6416f413e0165902bf71aa08150c4853'),
}


def required(condition, message):
    if not condition:
        raise ValueError(message)


def contents(path, expected):
    data = path.read_bytes()
    required(digest(data) == expected, f'wrong source content: {path.name}')
    return data.decode('utf-8')


def csv_rows(text):
    return list(csv.DictReader(line for line in text.splitlines() if not line.startswith('#')))


def build(source, destination, name):
    alg, seed_text = name.split('-s')
    seed = int(seed_text)
    fed = alg == 'fedavg'
    case = 'barrier-fedavg' if fed else 'pull-sdafl'
    base = source / CANDIDATE / 'inputs' / f'CORE-{case}-tcp.unicast-s{seed}-r1'
    manifest = json.loads((base / 'plan.json').read_text())
    sched_sha, registry_sha, pub_sha = FINGERPRINTS[name]
    sched = contents(base / 'inputs' / sched_sha / 'schedule.tsv', sched_sha)
    registry = csv_rows(contents(base / 'registry' / registry_sha / 'versions.csv', registry_sha))
    # Historic manifests contain host-specific prefixes; resolve under the supplied checkout.
    original = source / 'loop/results/flcomm_engine_gates_20261118/gates_root'
    trace = original / 'flcomm_core_trace_20261118' / Path(manifest['trace_cell']).name
    snapshot = original / 'flcomm_core_trace_20261118_wsnap' / Path(manifest['snapshot_dir']).name
    publications = csv_rows(contents(trace / 'publish_log.csv', pub_sha))
    required(manifest['N'] == 30 and manifest['seed'] == seed and manifest['schedule_sha256'] == sched_sha
             and manifest['trace_sha256']['publish_log.csv'] == pub_sha, 'wrong source candidate')
    meta = dict(dataset='HCRL', byzantine_fraction=0, policy='HONEST', seed=seed,
                trained_jobs=900, candidate=manifest['candidate_id'], schedule_sha256=sched_sha,
                registry_sha256=registry_sha, publish_log_sha256=pub_sha, trace=trace.name)
    if not fed:
        meta['buffer_size'] = 5
    rec = Recorder(alg, 30, 'Original thesis replay t_req_us; publication T_pub rounded to microseconds from t=0', meta)
    required(len(registry) == len(publications) == (31 if fed else 181), 'wrong version count')
    for v, (reg, pub) in enumerate(zip(registry, publications)):
        raw = (snapshot / f'w_v{v}.f32').read_bytes()
        required(int(reg['v']) == int(pub['v']) == v and int(reg['nbytes']) == len(raw) == MODEL_BYTES
                 and reg['sha256'] == pub['sha256'] == digest(raw), f'incorrect model v{v}')
        rec.publish(v, round(float(pub['T_pub']) * 1000000), raw)

    table = sched[sched.index('event_idx\tkind\t'):]
    jobs = set()
    for i, row in enumerate(csv.DictReader(io.StringIO(table), delimiter='\t')):
        v = int(row['version'])
        due = int(row['t_req_us'])
        mask = int(row['recipients'], 16)
        targets = [cid for cid in range(30) if mask & (1 << cid)]
        required(i == int(row['event_idx']) and mask < (1 << 30), 'unexpected event index or mask')
        if fed:
            required(row['kind'] == 'BARRIER_PUB' and v == i and len(targets) == 30
                     and due == rec.plan['publications'][v]['offset_us'], 'incorrect FedAvg publication')
        else:
            job = row['job_id']
            required(row['kind'] == 'PULL_JOB' and len(targets) == 1 and
                     targets[0] == int(job.split(':')[0]) and job not in jobs, 'incorrect SCV-FL grant')
            jobs.add(job)
        rec.request(v, due, targets)
        if not fed:
            rec.plan['events'][-1]['source_job_id'] = job
    required(len(rec.plan['events']) == (31 if fed else 900), 'incorrect event count')
    rec.write(destination / name)
    bundle = load_bundle(destination / name, load_models=True)
    print(name, len(bundle['events']), len(bundle['versions']), bundle['bundle_id'], flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True, help='root of the SDA-FL measurement checkout')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--plan', choices=list(FINGERPRINTS), action='append', help='default: all four traces')
    args = parser.parse_args()
    for name in args.plan or FINGERPRINTS:
        build(args.source, args.output, name)


if __name__ == '__main__':
    main()
