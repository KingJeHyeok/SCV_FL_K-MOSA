# Measuring one board replay

Use a fresh directory and a unique session label for each mode and repetition. Keep the same bundle, boards, interface assignment and network topology for a paired comparison. Run one server and one process per client. Collect each board’s log and optional counter file **after the process has exited**. Copy files after measurement so their transfer does not inflate the counters.

For a two-client run the directory should contain `server.log`, `client-0.log`, and `client-1.log`. With interface counters it also contains `server.nic.json`, `client-0.nic.json`, and `client-1.nic.json`. The endpoint launcher generates these names. Point the verifier to the exact bundle used at launch.

```sh
python3 tools/summarize.py --bundle bundle --mode unicast \
  --logs runs/uc-r1 --output runs/uc-r1/summary.json
python3 tools/summarize.py --bundle bundle --mode multicast \
  --logs runs/mc-r1 --output runs/mc-r1/summary.json
```

Omit `--output` for JSON on standard output. The command refuses to overwrite an output file. Exit status 0 means the delivery check passed and any supplied counter files formed a complete, successful window set. Missing optional counters on **all** nodes allow a delivery-only result.

## Delivery evidence

For each row of `events.csv`, the verifier expects one server `SEND` with the recorded event ID, model version and recipient. It looks up the version in `versions.csv`. Each event has exactly one intended client. With *E* events and *N* clients the checks are:

| Evidence | DDS unicast | DDS multicast |
| --- | ---: | ---: |
| Server sends | E | E |
| Intended applications | E | E |
| Other clients’ application-level discard records | 0 | E × (N − 1) |
| Expected RX records, all clients | E | E × N |

Each intended client must log `decision=apply` and the checked model’s SHA-256 and length. Other multicast subscribers must log `decision=discard`. The discard count measures delivery to subscriber applications. The verifier checks each individual event and client, including a terminal `DONE` record from clients with zero unicast work, and compares terminal counts to the plan. Each terminal record must name the same session label, mode, client count and DDS domain. Duplicate, missing, unplanned and malformed records, incorrect decisions, identity or model mismatches, and explicit node errors invalidate the delivery result.

- `intended_completion_rate` is the number of **distinct** planned applications with a matching version, digest and length divided by E. `intended_complete` means this fraction reached 1.
- `delivery_valid` also requires all planned sends, mode-specific receipts, terminal counts and integrity checks to pass. A duplicated application or missing multicast discard can therefore invalidate a run with 100% intended completion.
- `clients` and `server` report expected and verified counts, including a sample of missing IDs. `issues.counts` counts diagnostics by category. `issues.examples` gives up to 30 examples with file and line where available. Retain both failed and passed runs when reporting the number attempted.

## Linux interface counters

The endpoint launcher wraps each process with the following command. It may also be run directly around a foreground executable:

```sh
python3 tools/nic_window.py eth0 server.nic.json -- ./build/board_node \
  server unicast 2 -1 192.168.10.10 42 uc-r1 bundle >server.log 2>&1
```

Use the interface and IPv4 address assigned to the board. The wrapper samples Linux `/sys/class/net/IFACE/statistics/{tx_bytes,rx_bytes,tx_dropped,rx_dropped}` before launch and after child exit, stores both readings and their differences, and records interface identity, elapsed monotonic time and the child’s exit status. Standard output and standard error pass through to the caller. A decreasing counter or changed interface index invalidates that window. A failed child leaves its recorded status in the JSON and returns a nonzero exit code. Counter output paths are exclusive.

The summary reports server `tx_bytes` and the sum of client `rx_bytes` in **bytes**, with all four counters per board. It checks the recorded replay command’s role, mode, client ID and count, domain, and session against the logs. It detects multiple windows for the same Linux interface and incomplete or inconsistent sets. A wrapper measurement around any other command is available as a standalone counter file. For a paired transfer-cost comparison use complete counters and `eligible_for_cost_comparison: true` in **both** arms. Report driver drops per endpoint even when delivery passes. A nonzero drop counter records an interface-level discard, and by itself does not identify the flow, recover lost bytes or indicate a missed packet capture.

These are whole-interface observations over the individual node lifetimes. Discovery, connection setup, model traffic, transport control, any retransmissions, and unrelated SSH or background traffic crossing that interface can all contribute. Driver accounting and offloads affect the byte definition. The counters cannot isolate those components, count physical-layer overhead, or reproduce the paper’s packet-filtered byte metrics. Avoid concurrent traffic on the measured interface and use a separate interface for management when available. Archive board/OS, NIC, Fast DDS version, topology and start procedure alongside the results.

`duration_ns` is the elapsed window on each board’s own monotonic clock and includes waiting for peers. `offset_us` specifies the planned request schedule in the bundle. Neither quantity measures one-way model delivery latency. This tool does not derive latency percentiles from unsynchronized hosts.
