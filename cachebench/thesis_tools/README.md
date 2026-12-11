# Ethernet capture for the 30-client thesis replay

`setup_network.py` is the archived C3 topology builder. It creates the bridge, primes the server/client neighbors and verifies MTU 1500, the IPv6 settings and disabled NIC offloads on each virtual Ethernet endpoint and peer. Run it only in a fresh user, mount and network namespace. The study harness calls `prepare(log_path,30,1)` with bridge snooping enabled.

`pcapcap.c` is the capture source from the November 27 drain-diagnostics repair. Build it against libpcap on Linux before running the harness. With a C compiler and the libpcap development package installed, run the following from the repository root.

```sh
mkdir -p build
cc -std=gnu11 -O2 cachebench/thesis_tools/pcapcap.c -lpcap -o build/thesis_pcapcap
```

For a Debian or Ubuntu installation that has the runtime package only, use `-l:libpcap.so.0.8` in place of `-lpcap`.

The harness starts one capture on each endpoint before launching applications and retains four seconds after application exit. The default absolute capture budget is 1,800 seconds. The optional `budget_seconds` argument may be set from the recording duration and endpoint deadlines. Each libpcap handle independently reconciles saved records with its kernel count and has a final drain cap of five seconds. A recorded frame contains the captured Ethernet header and payload. Physical-layer preamble, interframe gap and Ethernet FCS are outside this veth capture.

The session keeps all pcap files, libpcap statistics and exit statuses under `pcap/`. `capture.json` includes server-source downlink bytes, relay-source downlink bytes, every client’s full inbound bytes, server egress and the sum of all endpoint sightings. Multiset matching uses the complete captured Ethernet bytes as keys. Duplicate frames retain their individual counts. For general bridge queries there is no bridge-origin TX capture, so the validator checks equal copies across all endpoint ports. Group-specific queries use recorded membership. Unidentified external sources, unresolved membership, malformed packets, missing copies, extra copies and capture loss invalidate the session.
