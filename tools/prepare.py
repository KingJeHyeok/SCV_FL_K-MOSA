#!/usr/bin/env python3
"""Prepare a replay bundle for the Linux board nodes (Python 3.8+)."""
import argparse
import csv
import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import struct
import sys
import tempfile


MODEL_BYTES = 13712
U32 = 2**32 - 1
I64 = 2**63 - 1
EVENT = ('event_id', 'offset_us', 'version', 'recipient')
VERSION = ('v', 'sha256', 'nbytes')
DISPATCH = ('job_id', 'cid', 'seq', 'clock', 'E2', 'v_server_E2', 'outcome', 'v_train')


def uint(text, label, maximum):
    if not re.fullmatch(r'[0-9]+', text or '') or int(text) > maximum:
        raise ValueError(f'{label}: expected an integer between 0 and {maximum}')
    return int(text)


def rows(path, columns, engine=False):
    with path.open(encoding='utf-8', newline='') as stream:
        lines = (line for line in stream if not line.startswith('#')) if engine else stream
        reader = csv.DictReader(lines, strict=True)
        names = reader.fieldnames or []
        if (len(names) != len(set(names)) or not set(columns).issubset(names)
                or (not engine and tuple(names) != columns)):
            raise ValueError(f'{path}: expected columns {",".join(columns)}')
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f'{path}: wrong number of fields at CSV row {reader.line_num}')
            yield row


def canonical(path, clients):
    for row in rows(path, EVENT):
        yield tuple(uint(row[k], f'{path} {k}', limit)
                    for k, limit in zip(EVENT, (U32, I64, U32, clients - 1)))


def from_dispatch(path, clients):
    # The instrumented engine labels each row with its client:sequence job key.
    # It records the model used at E2 for each grant.
    with path.open(encoding='utf-8') as stream:
        for line in stream:
            if not line.startswith('#'):
                break
            if line.startswith('# cfg='):
                cfg = json.loads(line.partition('=')[2])
                if (not isinstance(cfg, dict) or cfg.get('n_clients') != clients
                        or cfg.get('method') != 'sdafl'
                        or cfg.get('dist') != 'pull'):
                    raise ValueError(f'{path}: expected an SCV-FL pull trace for {clients} clients')
    seen = set()
    i = 0
    for r in rows(path, DISPATCH, engine=True):
        cid = uint(r['cid'], 'cid', clients - 1)
        seq = uint(r['seq'], 'seq', U32)
        key = r['job_id']
        if key != f'{cid}:{seq}' or key in seen or r['clock'] != 'sim':
            raise ValueError(f'{path}: invalid or duplicate simulated job {key}')
        seen.add(key)
        if r['outcome'] in ('banned_wait', 'rejected'):
            continue
        if r['outcome'] != 'granted':
            raise ValueError(f'{path}: unknown outcome for {key}')
        version = uint(r['v_server_E2'], 'v_server_E2', U32)
        seconds = float(r['E2'])
        if not (math.isfinite(seconds) and 0 <= seconds <= I64 / 1e6):
            raise ValueError(f'{path}: invalid E2 for {key}')
        offset = round(seconds * 1e6)
        if offset > I64 or version != uint(r['v_train'], 'v_train', U32):
            raise ValueError(f'{path}: invalid request time or train version for {key}')
        if i > U32:
            raise ValueError(f'{path}: too many dispatches')
        yield i, offset, version, cid
        i += 1


def example(clients):
    for i in range(3 * clients):
        yield i, 250000 * i, i // clients, i % clients


def example_model(version):
    # Exact binary fractions yield portable finite float32 payloads.
    return b''.join(struct.pack('<f', ((j * 31 + version * 7) % 251 - 125) / 128)
                    for j in range(MODEL_BYTES // 4))


def expected_hashes(path, publication=False):
    names = ('v', 'sha256') if publication else VERSION
    hashes = {}
    for r in rows(path, names, engine=publication):
        v = uint(r['v'], 'v', U32)
        digest = r['sha256']
        if (v in hashes or not re.fullmatch(r'[0-9a-f]{64}', digest)
                or (not publication and uint(r['nbytes'], 'nbytes', I64) != MODEL_BYTES)):
            raise ValueError(f'{path}: invalid registry entry for version {v}')
        hashes[v] = digest
    return hashes


def publish(staging, dest):
    # POSIX rename may replace an existing empty directory. Linux NOREPLACE
    # handles simultaneous invocations and existing outputs in one operation.
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, 'renameat2', None)
    if rename is None:
        raise OSError('atomic output requires Linux renameat2 (glibc 2.28+)')
    if rename(-100, os.fsencode(staging), -100, os.fsencode(dest), 1):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(dest))


def prepare(args):
    if not 1 <= args.clients <= 30:
        raise ValueError('--clients must be between 1 and 30')
    if args.example and (args.models or args.versions):
        raise ValueError('--example generates its own models and registry')
    if not args.example and (not args.models or not args.models.is_dir()):
        raise ValueError('--models must name a directory containing the source snapshots')
    dest = args.output.absolute()
    if os.path.lexists(dest):
        raise FileExistsError(f'output already exists: {dest}')
    registries = []
    if args.versions:
        registries.append(expected_hashes(args.versions))
    if args.dispatch_log:
        pub = args.dispatch_log.with_name('publish_log.csv')
        if pub.is_file():
            registries.append(expected_hashes(pub, publication=True))
        if not registries:
            raise ValueError('dispatch conversion requires adjacent publish_log.csv or --versions')
        events = from_dispatch(args.dispatch_log, args.clients)
    elif args.example:
        events = example(args.clients)
    else:
        events = canonical(args.events, args.clients)

    dest.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(dir=dest.parent, prefix='.prepare-'))
    try:
        models = stage / 'models'
        models.mkdir()
        (stage / 'clients.txt').write_text(f'{args.clients}\n', encoding='ascii')
        versions = set()
        last_id = last_offset = -1
        with (stage / 'events.csv').open('w', newline='', encoding='ascii') as stream:
            writer = csv.writer(stream, lineterminator='\n')
            writer.writerow(EVENT)
            for eid, offset, v, cid in events:
                if eid <= last_id or offset < last_offset:
                    raise ValueError(f'event {eid}: event IDs must increase and offsets cannot decrease')
                writer.writerow((eid, offset, v, cid))
                versions.add(v)
                last_id, last_offset = eid, offset
        if not versions:
            raise ValueError('no model delivery events')
        with (stage / 'versions.csv').open('w', newline='', encoding='ascii') as stream:
            writer = csv.writer(stream, lineterminator='\n')
            writer.writerow(VERSION)
            for v in sorted(versions):
                name = f'w_v{v}.f32'
                if args.example:
                    data = example_model(v)
                else:
                    with (args.models / name).open('rb') as source:
                        data = source.read(MODEL_BYTES + 1)
                digest = hashlib.sha256(data).hexdigest()
                if len(data) != MODEL_BYTES or any(hashes.get(v) != digest for hashes in registries):
                    raise ValueError(f'{name}: length or reference SHA-256 mismatch')
                (models / name).write_bytes(data)
                writer.writerow((v, digest, len(data)))
        publish(stage, dest)
    finally:
        # renameat2 consumes the staging path on success.
        if stage.exists():
            shutil.rmtree(stage)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument('--example', action='store_true', help='create synthetic model data and timing')
    src.add_argument('--events', type=Path, help='input event_id,offset_us,version,recipient CSV')
    src.add_argument('--dispatch-log', type=Path, help='instrumented SCV-FL pull dispatch_log.csv')
    parser.add_argument('--models', type=Path, help='directory containing w_vN.f32 files')
    parser.add_argument('--versions', type=Path, help='reference v,sha256,nbytes CSV to verify')
    parser.add_argument('--clients', type=int, required=True, help='number of subscribed board clients')
    parser.add_argument('--output', type=Path, required=True, help='new bundle directory')
    args = parser.parse_args()
    try:
        prepare(args)
    except (OSError, ValueError, csv.Error) as err:
        parser.exit(1, f'prepare: {err}\n')
    print(args.output)


if __name__ == '__main__':
    main()
