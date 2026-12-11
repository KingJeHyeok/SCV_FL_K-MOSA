"""Extract the last-reader delay of archived DDS multicast model publications."""
import argparse
import csv
from decimal import Decimal
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path

from cachebench.thesis_history import checked, fields, quantiles, write
from cachebench.workload import load_bundle


def values_at_readers(session, origin, pubs):
    e6 = {p['version']: {} for p in pubs}
    visible = {p['version']: {} for p in pubs}
    for cid in range(30):
        tsv = (session / f'cache_{cid}.tsv').read_text().splitlines()
        checked(len(tsv) == len(pubs), f'{session.name}: missing cache entry for C{cid}')
        for line in tsv:
            s_version, s_us, sha = line.split('\t')
            v, us = int(s_version), int(s_us)
            checked(v in visible and cid not in visible[v] and sha == pubs[v]['sha256'], session)
            visible[v][cid] = us
        client_log = (session / 'logs' / f'client_{cid}.log').read_text().splitlines()
        confirmed = set()
        for line in client_log:
            if line.startswith('RX_TIME '):
                f = fields(line)
                v = int(f['event_id'])
                e5, end = int(f['E5_us']), int(f['E6_us'])
                checked(v in e6 and cid not in e6[v] and int(f['cid']) == cid and f['clock'] == 'wall', session)
                checked(origin + pubs[v]['offset_us'] <= e5 <= end <= visible[v][cid], session)
                e6[v][cid] = end
            if line.startswith('CACHE_VERIFIED '):
                f = fields(line)
                v = int(f['version'])
                checked(v not in confirmed and int(f['event_id']) == v and int(f['cid']) == cid
                        and f['clock'] == 'wall' and f['sha256'] == pubs[v]['sha256']
                        and int(f['verified_us']) == visible[v][cid], session)
                confirmed.add(v)
        checked(confirmed == set(e6) and all(cid in t for t in e6.values()), session)
    return e6, visible


def timing(timestamps, due):
    low, high = min(timestamps.values()), max(timestamps.values())
    first = [cid for cid, t in timestamps.items() if t == low]
    last = [cid for cid, t in timestamps.items() if t == high]
    return (1000 * (high - due), 1000 * (high - low), min(first), min(last), len(last),
            '|'.join(map(str, sorted(last))))


def session_rows(session, bundle, seed, rep):
    manifest = json.loads((session / 'plan.json').read_text())
    summary = json.loads((session / 'summary.json').read_text())
    pubs = bundle['publications']
    checked(summary['valid'] and summary['delivery_complete'] and summary['model_receipts'] == 5430
            and manifest['policy'] == 'cache' and manifest['original_schedule_sha256'] == bundle['provenance']['schedule_sha256']
            and len(pubs) == 181 and len(bundle['events']) == 900 and not manifest['explicit_pilot'], session)
    schedule_dir = Path(manifest['schedule_file']).parent.name
    schedule = (session / schedule_dir / 'schedule.tsv').read_bytes()
    checked(sha256(schedule).hexdigest() == schedule_dir, session)
    text = schedule.decode('utf-8')
    table = text[text.index('event_idx\tkind\t'):]
    entries = list(csv.DictReader(StringIO(table), delimiter='\t'))
    checked(len(entries) == len(pubs), session)
    origin = int((session / 'origin_us').read_text())
    log = (session / 'logs/server.log').read_text().splitlines()
    declared, = [fields(line) for line in log if line.startswith('CACHE_ORIGIN ')]
    checked(int(declared['origin_us']) == origin and declared['clock'] == 'wall', session)
    sends = [fields(line) for line in log if line.startswith('SENT ')]
    checked(len(sends) == len(pubs), session)
    for v, (entry, pub, sent) in enumerate(zip(entries, pubs, sends)):
        due = origin + pub['offset_us']
        checked(pub['version'] == int(entry['event_idx']) == int(entry['version']) == int(sent['k']) == v
                and entry['kind'] == 'BARRIER_PUB' and int(entry['recipients'], 16) == 2**30-1
                and int(entry['t_req_us']) == pub['offset_us'] and int(sent['to']) == 30 and int(sent['rc']) == 0
                and abs(Decimal(sent['t_due']) * 10**6 - due) <= Decimal('0.5'), session)
    e6, visible = values_at_readers(session, origin, pubs)
    output = []
    for p in pubs:
        v, offset = p['version'], p['offset_us']
        due = origin + offset
        last_ns, span, first, last, count, ids = timing(e6[v], due)
        file_ns, file_span, _, file_last, _, file_last_ids = timing(visible[v], due)
        output.append(dict(algorithm='scvfl', seed=seed, rep=rep, attempt=session.name,
                           version=v, sha256=p['sha256'], offset_us=offset, origin_us=origin,
                           publication_due_us=due, verified_clients=len(e6[v]), last_cid=last,
                           publication_due_to_last_verified_ns=last_ns, first_to_last_ns=span,
                           first_cid=first, last_tie_count=count, last_cids=ids,
                           publication_due_to_last_cache_visible_ns=file_ns,
                           cache_visible_first_to_last_ns=file_span, cache_visible_last_cid=file_last,
                           cache_visible_last_cids=file_last_ids))
    return output


def report(records, directory):
    aggregates = []
    metrics = ('publication_due_to_last_verified', 'first_to_last',
               'publication_due_to_last_cache_visible', 'cache_visible_first_to_last')
    for seed in (11, 23, 37, 'all'):
        selected = [r for r in records if seed == 'all' or r['seed'] == seed]
        row = dict(algorithm='scvfl', seed=seed, transport='dds-mc', policy='publish',
                   sessions=len({r['attempt'] for r in selected}), publications=len(selected),
                   client_verifications=sum(r['verified_clients'] for r in selected))
        for metric in metrics:
            stats = quantiles([r[metric + '_ns'] // 1000 for r in selected])
            for name, duration in stats.items():
                row[metric + '_' + name] = duration
        aggregates.append(row)
    directory.mkdir(parents=True, exist_ok=True)
    write(directory / 'historical_last.csv', records)
    write(directory / 'historical_last_summary.csv', aggregates)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--bundles', type=Path, default=Path('data/thesis30'))
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    records = []
    for seed in (11, 23, 37):
        bundle = load_bundle(args.bundles / f'scvfl-s{seed}', load_models=True)
        for rep in (1, 2, 3):
            path = args.source / 'loop/results/flcomm_cache_20261127' / f'cache_s{seed}_r{rep}'
            records.extend(session_rows(path, bundle, seed, rep))
    report(records, args.output)


if __name__ == '__main__':
    main()
