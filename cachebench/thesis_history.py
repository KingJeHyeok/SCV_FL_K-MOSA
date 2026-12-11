"""Reconstruct the historical thesis comparison from source results and Ethernet captures."""
import argparse
import csv
from collections import defaultdict
from decimal import Decimal
import hashlib
import json
import math
import mmap
from pathlib import Path
import struct

from cachebench.workload import load_bundle


def rows(path):
    with path.open(newline='', encoding='utf-8') as stream:
        return list(csv.DictReader(stream))


def checked(condition, detail):
    if not condition:
        raise ValueError(detail)


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_capture(path, own, server):
    with path.open('rb') as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
        order = {b'\xd4\xc3\xb2\xa1':'<', b'\xa1\xb2\xc3\xd4':'>'}[data[:4]]
        checked(struct.unpack_from(order+'I', data, 20)[0] == 1, path)
        length = struct.Struct(order+'II')
        offset = 24
        tx = rx = from_server = 0
        while offset < len(data):
            saved, wire = length.unpack_from(data, offset+8)
            checked(14 <= saved <= wire and offset+16+saved <= len(data), path)
            src = data[offset+22:offset+28]
            if src == own:
                tx += wire
            else:
                rx += wire
            if src == server:
                from_server += wire
            offset += 16 + saved
        return tx, rx, from_server, hashlib.sha256(data).hexdigest()


def wire_info(folder):
    nics = [l.split() for l in (folder/'logs/nics.txt').read_text().splitlines()]
    checked([nic for _,nic,_ in nics] == ['vs'] + [f'vc{i}' for i in range(30)], folder)
    srv = bytes.fromhex(nics[0][2].replace(':',''))
    totals, hashes = [], []
    for _, nic, mac in nics:
        tx, rx, from_server, sha = read_capture(folder/'pcap'/f'{nic}.pcap', bytes.fromhex(mac.replace(':','')), srv)
        totals.append((tx,rx,from_server))
        hashes.append(f'{sha}  {nic}.pcap\n')
    return dict(server_tx_B=totals[0][0], server_rx_B=totals[0][1], boards_tx_B=sum(x[0] for x in totals[1:]),
                boards_rx_B=sum(x[1] for x in totals[1:]), board0_tx_B=totals[1][0], board0_rx_B=totals[1][1],
                server_originated_boards_rx_B=sum(x[2] for x in totals[1:]),
                wire_B=sum(tx+rx for tx,rx,_ in totals), pcap_manifest_sha256=hashlib.sha256(''.join(hashes).encode()).hexdigest())


def fields(line):
    return dict(t.split('=',1) for t in line.split() if '=' in t)


def due_to_e6(folder,bundle):
    server=(folder/'logs/server.log').read_text().splitlines()
    origin, = [Decimal(fields(l)['t_origin'])*10**6 for l in server if l.startswith('SEND_START ')]
    times = {int(f['k']):Decimal(f['t_due'])*10**6 for f in map(fields,(l for l in server if l.startswith('SENT ')))}
    expected=set()
    for e in bundle['events']:
        k=e['event_id']
        checked(abs(times[k]-origin-e['offset_us']) <= Decimal('.5'), folder)
        expected.update((k,c) for c in e['recipients'])
    values={}
    for cid in range(30):
        for line in (folder/'logs'/f'client_{cid}.log').read_text().splitlines():
            if line.startswith('RX_TIME '):
                f=fields(line); k=int(f['event_id'])
                if f['E6_us'] != 'NA':
                    checked((k,cid) in expected and (k,cid) not in values and int(f['cid'])==cid,folder)
                    values[k,cid]=Decimal(f['E6_us'])-times[k]
    checked(set(values)==expected and min(values.values())>=0,folder)
    return list(values.values())


def quantiles(values):
    ordered=sorted(values)
    def rank(q):
        return round(float(ordered[math.ceil(q*len(ordered))-1])/1000,3)
    return dict(p50_ms=rank(.5),p95_ms=rank(.95),max_ms=rank(1))


def collect(source, bundles):
    old=source/'loop/code/flcomm_supplement_20261127/supplement'
    latency=json.loads((source/'loop/code/flcomm_latency_20261127/completion_summary.json').read_text())
    completion={r['attempt']:r for r in latency['attempts']}
    quality={r['attempt']:r for r in rows(old/'capture_quality.csv')}
    valid_rows=[]
    pooled=defaultdict(list)
    records=[]
    def add(row, filename, expected_axes, values, published, buckets):
        row.update(source_path=str(filename.relative_to(source)),source_sha256=file_hash(filename))
        if row['measurement_valid']:
            folder=filename.parent
            wire=wire_info(folder)
            actual=[wire[k] for k in ('server_tx_B','server_originated_boards_rx_B','wire_B')]
            checked(actual==list(map(int,expected_axes)), f'{folder}: Ethernet axes mismatch')
            checked(len(values)==row['completed'],folder)
            percentiles=quantiles(values)
            checked(all(abs(percentiles[k]-float(published[k])) < .000001 for k in percentiles),folder)
            row.update(wire)
            row.update(percentiles)
            for col in ('B_disc','B_rtps_ctl','B_retx'):
                row[col]=buckets.get(col,0)
            for seed in (row['seed'],'all'):
                key=(row['algorithm'],seed,row['transport'],row['policy'],row['source_series'])
                pooled[key].extend(values)
            valid_rows.append(row)
        records.append(row)
    for r in rows(old/'attempts.csv'):
        if r['algo'] not in ('fedavg','sdafl'):
            continue
        alg={'sdafl':'scvfl','fedavg':'fedavg'}[r['algo']]
        arm={'tcp.unicast':'tcp','fastdds.unicast':'dds-uc','fastdds.multicast':'dds-mc'}[r['arm']]
        att=r['attempt']; f=source/r['source']; c=completion[att]; q=quality[att]
        row=dict(algorithm=alg,seed=int(r['seed']),transport=arm,policy='pull',source_series='thesis6.6',
                 attempt=att,rep=int(r['rep']),measurement_valid=c['valid'],delivery_complete=r['delivery_complete']=='True',
                 required=c['required'],completed=c['completed'], invalid_reason=r['invalid_reasons'],
                 udp_rcvbuf_errors=q['udp_rcvbuf_errors'],capture_ps_drop=q['capture_ps_drop'],
                 capture_ps_ifdrop=q['capture_ps_ifdrop'],received_minus_saved=q['received_minus_saved'])
        checked(c['valid']==(r['measurement_valid']=='True'),att)
        vals=[]; buckets={}
        if c['valid']:
            vals=due_to_e6(f.parent,load_bundle(bundles/f"{alg}-s{r['seed']}"))
            buckets=json.loads((f.parent/'analysis_raw.json').read_text())['link']['total_wire_W'][2]
        add(row,f,[r['D_srv'],r['D_rx'],r['W']],vals,c.get('completion'),buckets)
    for r in rows(source/'loop/ledgers/FLCOMM_CACHE_COMPARISON_20261127/attempts.csv'):
        att=r['attempt']; f=source/'loop/results/flcomm_cache_20261127'/att/'summary.json'
        summary=json.loads(f.read_text())
        stats=list(summary['capture_stats'].values())
        row=dict(algorithm='scvfl',seed=int(r['seed']),transport='dds-mc',policy={'pull':'pull','cache':'publish'}[r['policy']],
                 source_series='paired-dds-mc',attempt=att,rep=int(r['rep']),measurement_valid=summary['valid'],
                 delivery_complete=summary['delivery_complete'],required=summary['required_jobs'],completed=summary['completed_jobs'],
                 invalid_reason=json.dumps(summary['invalid_reasons']),udp_rcvbuf_errors=summary['Udp_RcvbufErrors'],
                 capture_ps_drop=sum(s['ps_drop'] for s in stats),capture_ps_ifdrop=sum(s['ps_ifdrop'] for s in stats),
                 received_minus_saved=sum(s['ps_recv']-s['saved_records'] for s in stats))
        checked(summary['valid']==(r['used_in_paired_table']=='True'),att)
        vals=[]; buckets=summary.get('W_by_bucket',{})
        if summary['valid']:
            jobs=rows(f.parent/'jobs.csv')
            vals=[int(j['ready_us'])-int(j['due_us']) for j in jobs]
            checked(len({j['job_id'] for j in jobs})==len(vals) and min(vals)>=0,att)
        add(row,f,[r['D_srv'],r['D_rx'],r['W']],vals,r,buckets)
    results=[]
    for (a,s,t,p,h),vals in pooled.items():
        n=sum(x['algorithm']==a and (s=='all' or s==x['seed']) and
              (x['transport'],x['policy'],x['source_series'])==(t,p,h) for x in valid_rows)
        results.append(dict(algorithm=a,seed=s,transport=t,policy=p,source_series=h,sessions=n,samples=len(vals),**quantiles(vals)))
    return records,results


def write(path,data):
    with path.open('w',newline='') as stream:
        out=csv.DictWriter(stream,fieldnames=list(dict.fromkeys(k for row in data for k in row)),lineterminator='\n')
        out.writeheader(); out.writerows(data)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',type=Path,required=True)
    parser.add_argument('--bundles',type=Path,default=Path('data/thesis30'))
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    records,pooled=collect(args.source,args.bundles)
    args.output.mkdir(parents=True,exist_ok=True)
    write(args.output/'historical.csv',records)
    write(args.output/'historical_pooled.csv',pooled)


if __name__=='__main__':
    main()
