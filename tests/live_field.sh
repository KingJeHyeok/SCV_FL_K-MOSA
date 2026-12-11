#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ ${1:-} != --inner ]]; then
    if [[ $# == 0 || $(id -u) == 0 ]]; then
        echo "Run as a non-root user: bash tests/live_field.sh --example --jobs 10 (or --hcrl FILE)" >&2
        exit 2
    fi
    test -x .venv/bin/python && test -x build/live_bridge
    command -v sshd >/dev/null || test -x /usr/sbin/sshd
    work=$(mktemp -d /tmp/kmosa-live-topology.XXXXXX)
    exec unshare -Urnm bash tests/live_field.sh --inner "$work" "$(id -u)" "$(id -g)" "$(id -un)" "$@"
fi
dir=$2 uid=$3 gid=$4 user=$5
shift 5
mount --make-rprivate /
mount -t tmpfs tmpfs /run
mkdir -p /run/netns
ip link add br0 type bridge mcast_snooping 0
ip link set br0 up
ssh-keygen -q -t ed25519 -f "$dir/client-key" -N ''
ssh-keygen -q -t ed25519 -f "$dir/host-key" -N ''
: >"$dir/ssh-config"
finish() { for name in server board{0..4}; do ip netns pids "$name" 2>/dev/null | xargs -r kill 2>/dev/null || true; done; }
finish_test() {
    finish
    rm -f -- "$dir/client-key" "$dir/host-key"
}
trap finish_test EXIT
for i in {0..5}; do
    name=board$((i-1))
    if [[ $i == 0 ]]; then name=server; fi
    ip netns add "$name"
    ip link add "p$i" type veth peer name eth0 netns "$name"
    ip link set "p$i" master br0
    ip link set "p$i" up
    ip -n "$name" link set lo up
    ip -n "$name" addr add "192.0.2.$((10+i))/24" dev eth0
    ip -n "$name" link set eth0 up
    ip -n "$name" route add 224.0.0.0/4 dev eth0
    printf '%032x\n' "$((i+1))" >"$dir/mid-$i"
    if [[ $i == 0 ]]; then continue; fi
    cat >"$dir/daemon-$i" <<EOF
ListenAddress 192.0.2.$((10+i)):2222
HostKey $dir/host-key
PidFile $dir/pid-$i
AuthorizedKeysFile $dir/client-key.pub
PasswordAuthentication no
UsePAM no
StrictModes no
DisableForwarding yes
PermitTTY no
LogLevel ERROR
EOF
    cat >>"$dir/ssh-config" <<EOF
Host $name
 HostName 192.0.2.$((10+i))
 Port 2222
 User $user
 IdentityFile $dir/client-key
 IdentitiesOnly yes
 UserKnownHostsFile $dir/known
 StrictHostKeyChecking yes
EOF
    echo "[192.0.2.$((10+i))]:2222 $(cat "$dir/host-key.pub")" >>"$dir/known"
    ip netns exec "$name" unshare -m bash -c 'mount --bind "$1" /etc/machine-id; shift; exec python3 -S tests/netns_sshd_user.py "$@"' _ "$dir/mid-$i" "$uid" "$gid" /usr/sbin/sshd -D -e -f "$dir/daemon-$i" >"$dir/sshd-$i.log" 2>&1 &
done
python3 - "$dir" <<'PY'
import json,sys,os
d=sys.argv[1]
inv=dict(server_interface="eth0",remote_repo=os.getcwd(),remote_python=".venv/bin/python",domain=42,ssh_config=d+"/ssh-config",boards=[dict(ssh="board%d"%i,interface="eth0") for i in range(5)])
open(d+"/inventory.json","w").write(json.dumps(inv))
PY
echo "$dir"
sleep .5
entry=field/run.py
if [[ ${1:-} == --cachebench ]]; then
    entry=cachebench/compare.py
    shift
fi
ip netns exec server unshare -m bash -c 'mount --bind "$1" /etc/machine-id; shift; exec "$@"' _ "$dir/mid-0" .venv/bin/python "$entry" --inventory "$dir/inventory.json" "$@"
