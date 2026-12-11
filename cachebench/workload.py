"""Build and verify immutable model requests for downlink replay (Python 3.8+).

The server reads plan.json and every models/w_vN.f32. A board needs only
plan.json. Integer offsets are microseconds on the source training clock.
Publications describe all available global model versions including the initial
and final snapshots. Each event names exactly the clients granted that version:
all workers in a synchronous FedAvg round, one approved worker for SCV-FL.

For a real DDS training source, use live.session server --export-workload DIR.
For an instrumented HCRL simulator source, supply the original dispatch_log.csv,
publish_log.csv and summary.json in --native-cell and real snapshots in --snapshots.
"""
import argparse
import csv
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import tempfile


MODEL_BYTES = 13712
FORMAT = 'scv-downlink-1'


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


def integer(value, name):
    if type(value) is not int or value < 0:
        raise ValueError(f'invalid {name}')
    return value


def identity(plan):
    data = {k: v for k, v in plan.items() if k != 'bundle_id'}
    return digest(json.dumps(data, sort_keys=True, separators=(',', ':'), allow_nan=False).encode())


def validate(plan):
    if plan['format'] != FORMAT or identity(plan) != plan['bundle_id']:
        raise ValueError('workload format or bundle digest mismatch')
    n = integer(plan['clients'], 'client count')
    if not 1 <= n <= 30 or plan['algorithm'] not in ('fedavg', 'scvfl'):
        raise ValueError('unsupported population or algorithm')
    versions = {}
    times = []
    for row in plan['publications']:
        v = integer(row['version'], 'published version')
        t = integer(row['offset_us'], 'publication time')
        sha = row['sha256']
        if v != len(times) or (times and t < times[-1]) or not re.fullmatch(r'[0-9a-f]{64}', sha):
            raise ValueError('invalid publication timeline')
        versions[v] = sha
        times.append(t)
    if not times or times[0] != 0 or not plan['events']:
        raise ValueError('empty workload or missing initial publication')
    last = -1
    for i, row in enumerate(plan['events']):
        idx = integer(row['event_id'], 'event ID')
        t = integer(row['offset_us'], 'request time')
        v = integer(row['version'], 'request version')
        recipients = row['recipients']
        if idx != i or t < last or v not in versions or t < times[v]:
            raise ValueError('invalid request order, version or time')
        if (not isinstance(recipients, list) or not recipients or
                any(integer(c, 'recipient') >= n for c in recipients) or
                (plan['algorithm'] == 'fedavg' and sorted(recipients) != list(range(n))) or
                (plan['algorithm'] == 'scvfl' and len(recipients) != 1)):
            raise ValueError('invalid required recipients')
        last = t
    return versions


def load_bundle(path, load_models=False):
    """A client needs only the plan. A server also verifies each binary snapshot."""
    path = Path(path)
    plan = json.loads((path/'plan.json').read_text(encoding='utf-8'))
    versions = validate(plan)
    models = {}
    if load_models:
        for v, sha in versions.items():
            blob = (path/'models'/f'w_v{v}.f32').read_bytes()
            if len(blob) != MODEL_BYTES or digest(blob) != sha:
                raise ValueError(f'model {v} digest or byte count mismatch')
            models[v] = blob
    return dict(plan, versions=versions, models=models)


class Recorder:
    """Collect immutable snapshots and request timestamps; write only complete bundles."""
    def __init__(self, algorithm, clients, timing_origin, provenance):
        self.models = {}
        self.plan = dict(format=FORMAT, algorithm=algorithm, clients=clients,
                         timing_origin=timing_origin, provenance=provenance, publications=[], events=[])

    def publish(self, version, offset_us, blob):
        if version != len(self.plan['publications']) or len(blob) != MODEL_BYTES:
            raise ValueError('unexpected publication version or model size')
        self.models[version] = bytes(blob)
        self.plan['publications'].append(dict(version=version, offset_us=offset_us, sha256=digest(blob)))

    def request(self, version, offset_us, recipients):
        events = self.plan['events']
        events.append(dict(event_id=len(events), version=version, offset_us=offset_us,
                           recipients=list(recipients)))

    def write(self, path):
        path = Path(path)
        if path.exists() or path.is_symlink():
            raise FileExistsError(path)
        self.plan['bundle_id'] = identity(self.plan)
        validate(self.plan)
        path.parent.mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix='.workload-', dir=path.parent))
        try:
            (stage/'models').mkdir()
            for v, data in self.models.items():
                (stage/'models'/f'w_v{v}.f32').write_bytes(data)
            (stage/'plan.json').write_text(json.dumps(self.plan, indent=2, allow_nan=False)+'\n')
            stage.rename(path)
        finally:
            if stage.exists():
                shutil.rmtree(stage)


def native_rows(path, expected_hash):
    # The engine hashes UTF-8 data rows, including LF, excluding column names
    # and provenance comments. Verify those very rows before parsing them.
    body = [line for line in path.read_bytes().splitlines(keepends=True) if not line.startswith(b'#')]
    if not body or digest(b''.join(body[1:])) != expected_hash:
        raise ValueError(f'native CSV digest mismatch for {path.name}')
    return list(csv.DictReader(line.decode('utf-8') for line in body))


def offset(text):
    t = float(text)
    if not math.isfinite(t) or t < 0:
        raise ValueError('invalid native simulated timestamp')
    return round(t*1_000_000)


def compile_native(cell, snapshots, out):
    dispatch = cell/'dispatch_log.csv'
    published = cell/'publish_log.csv'
    summary = json.loads((cell/'summary.json').read_text())
    meta = {}
    with dispatch.open() as stream:
        for line in stream:
            if not line.startswith('# '):
                break
            k, _, val = line[2:].strip().partition('=')
            meta[k] = val
    cfg = json.loads(meta['cfg'])
    algorithm = {'sdafl':'scvfl','fedavg':'fedavg'}[cfg['method']]
    schedule = {'scvfl':'pull', 'fedavg':'barrier'}[algorithm]
    if cfg['dist'] != schedule:
        raise ValueError('unexpected deployment policy')
    clients = cfg['n_clients']
    # Header timestamps and wall-clock timings vary between runs. Hash the deterministic
    # CSV bodies for repeatable identity, retaining the source config/engine fingerprints.
    provenance = dict(engine_git=meta['git_sha'], config_hash=meta['config_hash'],
                      dataset='HCRL', seed=cfg['seed'], clients=clients, policy=cfg['policy'],
                      model=cfg['model'], alpha=cfg['dirichlet_alpha'], attack=cfg['attack'],
                      byzantine_fraction=cfg['byz_frac'], buffer_size=summary['buffer_size_used'],
                      jobs=summary['client_jobs'], final_macro_f1=summary['macro_f1'],
                      dispatch_sha256=summary['dispatch_log_sha256'], publish_sha256=summary['publish_log_sha256'])
    rec = Recorder(algorithm, clients, 'native simulation seconds rounded to microseconds from t=0; E2 request, T_pub publication', provenance)
    for row in native_rows(published, provenance['publish_sha256']):
        v = int(row['v'])
        blob = (snapshots/f'w_v{v}.f32').read_bytes()
        if digest(blob) != row['sha256']:
            raise ValueError(f'publication hash mismatch for v{v}')
        rec.publish(v, offset(row['T_pub']), blob)
    grants = []
    seen = set()
    for row in native_rows(dispatch, provenance['dispatch_sha256']):
        if row['clock'] != 'sim' or row['outcome'] not in ('granted','rejected','banned_wait'):
            raise ValueError('unexpected dispatch clock or decision')
        if row['outcome'] != 'granted':
            continue
        if row['job_id'] in seen or row['v_server_E2'] != row['v_train']:
            raise ValueError('duplicate job or unbound assigned version')
        seen.add(row['job_id'])
        grants.append((int(row['v_train']), offset(row['E2']), int(row['cid'])))
    if len(grants) != summary['client_jobs']:
        raise ValueError('training job count mismatch')
    group = clients if algorithm == 'fedavg' else 1
    for i in range(0, len(grants), group):
        block = grants[i:i+group]
        v, t, _ = block[0]
        if len(block) != group or any((a,b) != (v,t) for a,b,_ in block):
            raise ValueError('FedAvg co-delivery jobs differ in model or request time')
        rec.request(v, t, [cid for _,_,cid in block])
    rec.write(out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--native-cell', required=True, type=Path)
    parser.add_argument('--snapshots', required=True, type=Path)
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args()
    compile_native(args.native_cell, args.snapshots, args.out)


if __name__ == '__main__':
    main()
