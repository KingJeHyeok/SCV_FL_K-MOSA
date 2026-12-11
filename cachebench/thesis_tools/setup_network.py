"""DEV preparation only. Fail before capture on any command or readback error.

The harness PATH is fixed independently of the unchanged node env -i contract.
No sockets are opened by unit tests: Runner's subprocess backend is replaceable.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

HARNESS_PATH = '/usr/bin:/bin:/sbin:/usr/sbin'
OFFLOAD = {'tso': 'tcp-segmentation-offload', 'gso': 'generic-segmentation-offload',
           'gro': 'generic-receive-offload', 'lro': 'large-receive-offload',
           'tx': 'tx-checksumming', 'rx': 'rx-checksumming', 'sg': 'scatter-gather'}

class SetupError(RuntimeError):
    pass

def require(ok, message):
    if not ok:
        raise SetupError(message)

class Runner:
    def __init__(self, logs, backend=subprocess.run):
        self.logs = Path(logs)
        self.backend = backend
        self.completed = set()
        self.records = []

    def run(self, step, argv):
        require(step not in self.completed, 'duplicate preparation step: ' + step)
        started = time.monotonic()
        record = dict(step=step, argv=argv, started_epoch=time.time())
        try:
            result = self.backend(argv, capture_output=True, text=True, check=False)
            record.update(rc=result.returncode, stdout=result.stdout, stderr=result.stderr)
        except OSError as e:
            record.update(rc=None, stdout='', stderr=str(e))
        record['seconds'] = time.monotonic() - started
        self.records.append(record)
        with (self.logs/'setup_commands.jsonl').open('a') as f:
            f.write(json.dumps(record) + '\n')
        require(record['rc'] == 0, 'preparation command failed: ' + json.dumps(record))
        self.completed.add(step)
        return record['stdout']

def nodes(n):
    return [('srv', 'vs', '02:00:00:00:00:01', '10.77.0.1')] + [
        (f'c{i}', f'vc{i}', f'02:00:00:00:01:{i:02x}', f'10.77.0.{10+i}') for i in range(n)]

def in_ns(ns, cmd):
    return ['ip', 'netns', 'exec', ns] + cmd if ns else cmd

def off_cmd(nic):
    return ['ethtool', '-K', nic] + [v for key in OFFLOAD for v in (key, 'off')]

def ipv6_cmd(*interfaces):
    return ['sysctl', '-qw'] + [f'net.ipv6.conf.{i}.disable_ipv6=1' for i in interfaces]

def setup_steps(n, snoop):
    # Existing run_cell values, topology and delays; no new measurement constants.
    yield 'mount_run', ['mount', '-t', 'tmpfs', 'tmpfs', '/run']
    yield 'mkdir_netns', ['mkdir', '-p', '/run/netns']
    # Disable defaults BEFORE creating any link or namespace; do not emit RS first.
    yield 'root_ipv6', ipv6_cmd('all', 'default', 'lo')
    yield 'loopback', ['ip', 'link', 'set', 'lo', 'up']
    yield 'bridge_create', ['ip', 'link', 'add', 'br0', 'type', 'bridge', 'ageing_time', '360000', 'stp_state', '0', 'mcast_snooping', str(snoop)]
    yield 'bridge_ipv6', ipv6_cmd('br0')
    yield 'bridge_up', ['ip', 'link', 'set', 'br0', 'mtu', '1500', 'up']
    for ns, nic, mac, addr in nodes(n):
        peer = nic + '_p'
        for suffix, cmd in [
            ('namespace', ['ip', 'netns', 'add', ns]),
            ('ipv6_defaults', in_ns(ns, ipv6_cmd('all', 'default', 'lo'))),
            ('veth', ['ip', 'link', 'add', nic, 'type', 'veth', 'peer', 'name', peer]),
            ('move', ['ip', 'link', 'set', nic, 'netns', ns]),
            ('master', ['ip', 'link', 'set', peer, 'master', 'br0']),
            ('peer_ipv6', ipv6_cmd(peer)),
            ('peer_offload', off_cmd(peer)),
            ('peer_up', ['ip', 'link', 'set', peer, 'mtu', '1500', 'up']),
            ('nic_ipv6', in_ns(ns, ipv6_cmd(nic))),
            ('lo_up', in_ns(ns, ['ip', 'link', 'set', 'lo', 'up'])),
            ('nic_config', in_ns(ns, ['ip', 'link', 'set', nic, 'mtu', '1500', 'address', mac])),
            ('nic_offload', in_ns(ns, off_cmd(nic))),
            ('address', in_ns(ns, ['ip', 'addr', 'add', addr+'/24', 'dev', nic])),
            ('nic_up', in_ns(ns, ['ip', 'link', 'set', nic, 'up'])),
            ('route', in_ns(ns, ['ip', 'route', 'add', '224.0.0.0/4', 'dev', nic]))]:
            yield ns + '.' + suffix, cmd
    # Bridge MTU can be adjusted when ports are attached; reapply existing setting.
    yield 'bridge_mtu', ['ip', 'link', 'set', 'br0', 'mtu', '1500']
    for ns, nic, mac, addr in nodes(n)[1:]:
        yield ns+'.ping_server', in_ns(ns, ['ping', '-c1', '-W2', '-q', '10.77.0.1'])
        yield ns+'.ping_client', in_ns('srv', ['ping', '-c1', '-W2', '-q', addr])
    if snoop:
        yield 'bridge_query', ['ip', 'link', 'set', 'br0', 'type', 'bridge', 'mcast_query_response_interval', '100', 'mcast_startup_query_interval', '100']
        yield 'bridge_querier', ['ip', 'link', 'set', 'br0', 'type', 'bridge', 'mcast_querier', '1']
        yield 'query_settle', ['sleep', '2.5']
    yield 'settle', ['sleep', '1']

def check_offload(text, label):
    values = {}
    for line in text.splitlines():
        match = re.fullmatch(r'\s*([\w-]+): (on|off)(?: \[fixed\])?\s*', line)
        if match:
            values[match[1]] = match[2]
    for key, feature in OFFLOAD.items():
        require(values.get(feature) == 'off', f'{label}: {key}/{feature} must be off, got {values.get(feature)!r}')
    return {key: values[feature] for key, feature in OFFLOAD.items()}

def one_link(text, nic):
    links = json.loads(text)
    require(len(links) == 1 and links[0].get('ifname') == nic, 'wrong link readback: '+nic)
    link = links[0]
    require(link.get('mtu') == 1500 and 'UP' in link.get('flags', []), 'MTU/up mismatch: '+nic)
    return link

def verify(runner, n, snoop, required_steps):
    missing = set(required_steps) - runner.completed
    require(not missing, 'omitted preparation commands: ' + ', '.join(sorted(missing)))
    r = runner.run
    state = dict(classification='DEV', promotable=False, status='CHECKING', interfaces=[], ipv6=[])
    # Raw command stdout/stderr is retained even if parsing/validation fails.
    br = one_link(r('read.bridge', ['ip', '-j', '-d', 'link', 'show', 'br0']), 'br0')
    require(br.get('linkinfo', {}).get('info_kind') == 'bridge', 'br0 is not a bridge')
    data = br['linkinfo'].get('info_data', {})
    expected = dict(ageing_time=360000, stp_state=0, mcast_snooping=snoop)
    if snoop:
        # iproute2 (ss200127) emits ABBREVIATED JSON keys for these two bridge knobs:
        # 'mcast_query_response_intvl' / 'mcast_startup_query_intvl' (the text output of
        # `ip -d link show` uses the long '..._interval' spelling, the JSON does not).
        # coordinator verified empirically in a scratch netns on 2026-11-24: the SET value
        # IS applied (100) and only the readback key name was wrong, so the readback never
        # matched and reported None. Accept EITHER spelling but FAIL when NEITHER key is
        # present -- an absent key must never pass as "verified".
        expected.update(mcast_querier=1)
        expected_alt = {('mcast_query_response_intvl', 'mcast_query_response_interval'): 100,
                        ('mcast_startup_query_intvl', 'mcast_startup_query_interval'): 100}
    else:
        expected_alt = {}
    for key, value in expected.items():
        require(data.get(key) == value, f'bridge {key}: expected {value}, got {data.get(key)!r}')
    for keys, value in expected_alt.items():
        present = [k for k in keys if k in data]
        require(present, 'bridge readback key absent (all spellings): ' + '/'.join(keys))
        for k in present:
            require(data.get(k) == value, f'bridge {k}: expected {value}, got {data.get(k)!r}')
    state['bridge'] = br
    scopes = [(None, ['all', 'default', 'lo', 'br0'] + [nic+'_p' for _, nic, _, _ in nodes(n)])]
    for ns, nic, mac, addr in nodes(n):
        scopes.append((ns, ['all', 'default', 'lo', nic]))
        for where, name in [(ns, nic), (None, nic+'_p')]:
            label = (where or 'root') + '.' + name
            link = one_link(r('read.link.'+label, in_ns(where, ['ip', '-j', '-d', 'link', 'show', name])), name)
            if where:
                require(link.get('address') == mac, 'MAC mismatch: '+label)
            else:
                require(link.get('master') == 'br0', 'bridge membership mismatch: '+label)
            off = check_offload(r('read.offload.'+label, in_ns(where, ['ethtool', '-k', name])), label)
            state['interfaces'].append(dict(namespace=where, nic=name, link=link, offload=off))
    for ns, interfaces in scopes:
        for nic in interfaces:
            key = f'net.ipv6.conf.{nic}.disable_ipv6'
            value = r('read.ipv6.'+(ns or 'root')+'.'+nic, in_ns(ns, ['sysctl', '-n', key])).strip()
            require(value == '1', f'{ns or "root"}: {key} must be 1, got {value!r}')
            state['ipv6'].append(dict(namespace=ns, sysctl=key, value=value))
        addresses = json.loads(r('read.addresses.'+(ns or 'root'), in_ns(ns, ['ip', '-j', 'addr', 'show'])))
        require(not any(a.get('family') == 'inet6' for link in addresses for a in link.get('addr_info', [])), f'IPv6 address remains in {ns or "root"}')
    # JSON parsing distinguishes a legitimate empty MDB from command/error text.
    mdb = json.loads(r('read.mdb_json', ['bridge', '-j', 'mdb', 'show']))
    require(isinstance(mdb, list), 'invalid MDB readback')
    state['mdb'] = mdb
    (runner.logs/'mdb_before.txt').write_text(r('read.mdb_text', ['bridge', 'mdb', 'show']))
    (runner.logs/'fdb_setup.txt').write_text(r('read.fdb', ['bridge', 'fdb', 'show']))
    (runner.logs/'bridge_knob.txt').write_text(' '.join(f'{k} {data[k]}' for k in ('mcast_snooping', 'mcast_querier', 'mcast_router') if k in data)+f' snoop_requested={snoop}\n')
    state.update(status='PASS_PREPARATION_ONLY', captured_interfaces=n+1, checked_veth_ends=len(state['interfaces']), required_commands=len(required_steps))
    return state

def preflight(logs, path):
    found = {tool: shutil.which(tool, path=path) for tool in ('sysctl', 'ethtool', 'bridge', 'ip', 'mount', 'mkdir', 'ping', 'sleep')}
    (Path(logs)/'setup_tools.json').write_text(json.dumps(dict(PATH=path, tools=found), indent=2)+'\n')
    require(all(found.values()), 'missing preparation commands: ' + ', '.join(k for k, v in found.items() if not v))
    return found

def prepare(logs, n, snoop, runner=None):
    logs = Path(logs)
    logs.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    result = dict(classification='DEV', promotable=False, status='FAIL')
    try:
        preflight(logs, os.environ.get('PATH', ''))
        runner = runner or Runner(logs)
        steps = list(setup_steps(n, snoop))
        for step, argv in steps:
            runner.run(step, argv)
        result = verify(runner, n, snoop, [step for step, _ in steps])
        (logs/'nics.txt').write_text(''.join(f'{ns} {nic} {mac}\n' for ns, nic, mac, _ in nodes(n)))
        (logs/'netns_settings.txt').write_text('MTU=1500; IPv6 disabled; all veth offloads off; see setup_readback.json and setup_commands.jsonl\n')
    except Exception as e:
        result['error'] = str(e)
        raise
    finally:
        result['seconds'] = time.monotonic() - started
        (logs/'setup_readback.json').write_text(json.dumps(result, indent=2)+'\n')

if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('logs', type=Path); p.add_argument('n', type=int); p.add_argument('snoop', type=int, choices=(0, 1))
    a = p.parse_args()
    try:
        prepare(a.logs, a.n, a.snoop)
    except Exception as e:
        print('SETUP FAIL: '+str(e), file=sys.stderr)
        sys.exit(1)
