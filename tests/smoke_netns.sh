#!/usr/bin/env bash
# Run both transports on an isolated Linux bridge. Invoke from the project root.
set -euo pipefail

if [[ ${1:-} == --endpoint ]]; then
    # Fast DDS can recognize host identity via machine-id. Emulate separate hosts
    # even when the six Linux network namespaces share the same root filesystem.
    mount --bind "$2" /etc/machine-id
    shift 2
    exec python3 tools/run_endpoint.py "$@"
fi

if [[ ${1:-} != --inside ]]; then
    if [[ $# -lt 1 || $# -gt 2 ]]; then
        echo "usage: bash tests/smoke_netns.sh NEW_RESULTS_DIRECTORY [FIVE_CLIENT_BUNDLE]" >&2
        exit 2
    fi
    test -x build/board_node
    if [[ $# == 2 ]]; then
        test "$(cat "$2/clients.txt")" = 5
        bundle=$(realpath "$2")
    else
        bundle=""
    fi
    mkdir -- "$1"
    exec unshare --user --map-root-user --mount --net bash "$0" --inside "$(realpath "$1")" "$bundle"
fi

out=$2
mount --make-rprivate /
mount -t tmpfs tmpfs /run
mkdir -p /run/netns
ip link add br0 type bridge mcast_snooping 0
ip link set br0 up
names=(server board0 board1 board2 board3 board4)
for i in "${!names[@]}"; do
    name=${names[i]}
    printf '%032x\n' "$((i+1))" > "$out/$name.machine-id"
    ip netns add "$name"
    ip link add "p$i" type veth peer name eth0 netns "$name"
    ip link set "p$i" master br0
    ip link set "p$i" up
    ip -n "$name" link set lo up
    ip -n "$name" addr add "192.0.2.$((10+i))/24" dev eth0
    ip -n "$name" link set eth0 up
    ip -n "$name" route add 224.0.0.0/4 dev eth0
done
bundle=$3
if [[ -z $bundle ]]; then
    bundle="$out/bundle"
    python3 tools/prepare.py --example --clients 5 --output "$bundle"
fi
pids=()
cleanup() {
    for name in "${names[@]}"; do
        ip netns pids "$name" | xargs -r kill 2>/dev/null || true
    done
}
trap cleanup EXIT
for mode in unicast multicast; do
    logs="$out/$mode"
    mkdir "$logs"
    args=(--bundle "$bundle" --logs "$logs" --interface eth0 --mode "$mode" --session "smoke-$mode")
    for cid in {0..4}; do
        ip netns exec "board$cid" unshare -m bash "$0" --endpoint "$out/board$cid.machine-id" client --cid "$cid" "${args[@]}" &
        pids+=("$!")
    done
    ip netns exec server unshare -m bash "$0" --endpoint "$out/server.machine-id" server "${args[@]}"
    for pid in "${pids[@]}"; do wait "$pid"; done
    pids=()
    python3 tools/summarize.py --bundle "$bundle" --mode "$mode" --logs "$logs" --output "$logs/summary.json"
    python3 - "$logs/summary.json" <<'PY'
import json, sys
with open(sys.argv[1]) as file:
    run = json.load(file)
if not (run["delivery_valid"] and run["nic"].get("eligible_for_cost_comparison")):
    sys.exit("incomplete delivery or NIC evidence")
print("{}: {} intended, {} total verified RX records, NIC {}".format(
    run["mode"], run["intended_verified"], run["verified_rx_records"], run["nic"]["status"]))
PY
done
