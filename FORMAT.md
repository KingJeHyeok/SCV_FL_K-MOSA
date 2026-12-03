# Board replay inputs

A bundle fixes which model each training job requests, its recipient and the time the server should issue that request. Prepare one bundle on Linux and copy that same directory to the hosts used for each DDS transport comparison. The preparation tool needs Python 3.8 or later and uses only its standard library. Its atomic directory rename uses Linux and glibc 2.28 or later.

## Five-client example

From the package root, run:

```sh
python3 tools/prepare.py --example --clients 5 --output bundle-example
```

This creates 15 requests spaced 250,000 µs apart. Version 0 goes to clients 0 through 4 in turn, followed by versions 1 and 2 in the same order. Each snapshot contains 3,428 deterministic, little-endian float32 values. This synthetic fixture tests the replay installation. It contains no learned weights, Phase 1 decisions, or measured performance results.

## Events with actual model snapshots

```sh
python3 tools/prepare.py --clients 5 \
  --events inputs/events.csv --models inputs/models \
  --versions inputs/versions.csv --output bundle-study
```

Use the supplied model bytes exactly as exported during training. An optional `--versions` file lets the tool verify every requested version against an independently recorded digest. Without this argument, the tool checks each model's length and computes a fresh digest. A fresh digest can detect subsequent corruption but cannot establish which training run produced the input.

| Bundle path | Format |
|---|---|
| `clients.txt` | The number of subscribed clients, an integer from 1 to 30 followed by LF. Client IDs are zero-based. |
| `events.csv` | Header `event_id,offset_us,version,recipient`. One request per row, one required recipient per request. |
| `models/w_vN.f32` | The raw bytes of version N. Exactly 13,712 bytes, representing 3,428 little-endian float32 weights in the original model's parameter order. No file-format header. |
| `versions.csv` | Header `v,sha256,nbytes`. One row per requested version, sorted numerically by version. SHA-256 covers the exact model bytes and is written as 64 lowercase hexadecimal digits. |

The tool writes UTF-8-compatible ASCII CSV with LF line endings and decimal integers. Event IDs must strictly increase and fit in 32 unsigned bits. The tool preserves supplied IDs, including gaps. A version is a nonnegative 32-bit integer and may be requested repeatedly. A recipient must be less than the client count. There is no broadcast recipient value. The DDS multicast group can still contain every client.

`offset_us` is elapsed time from the replay start, expressed as nonnegative integer microseconds in signed 64-bit range. Offsets must be nondecreasing. Equal offsets keep their input order and a nonzero first offset retains the initial wait. Each referenced version must have a snapshot. A reference registry may include further versions that were never requested. Only requested versions are copied. The preparation step populates a temporary sibling directory and publishes the complete bundle in a single rename. An existing output directory, even an empty one, is preserved.

## Native SCV-FL dispatch records

For a five-client study with buffer size five, supply the dispatch and publication logs and snapshots from the **same five-client, B=5 training run**. The client-count argument describes the registered client population. The buffer size is a training setting and should be confirmed in the original run's configuration or summary. In SCV-FL's per-request policy, a Phase 1 grant requests the then-current server model for that one client. Several grants may legitimately request the same version. The replay measures these requests on the boards.

```sh
python3 tools/prepare.py --clients 5 \
  --dispatch-log inputs/dispatch_log.csv --models inputs/snapshots \
  --output bundle-study
```

The converter uses the native `publish_log.csv` next to `dispatch_log.csv` to check each snapshot's version and SHA-256. Alternatively, provide the original version registry with `--versions`. When both references are present, both must agree with each requested model. If the dispatch file has an engine `# cfg=` header, the converter also checks the algorithm, pull policy and client count. Preserve this header when exporting the trace.

| Native field | Replay rule |
|---|---|
| `outcome` | Emit one event per `granted` row. `rejected` and `banned_wait` produce no model request. |
| `clock`, `E2` | Require the simulation clock. Convert the recorded model-request time in seconds with `round(float(E2) * 1_000_000)`, preserving the original time origin. |
| `cid`, `seq`, `job_id` | Verify the native `cid:seq` job identifier and reject duplicates. Copy `cid` to `recipient`. |
| `v_server_E2`, `v_train` | Require both version numbers to agree for each granted job. Copy that version to the replay event. |

The converter preserves row order and numbers emitted events from zero. It keeps equal-time requests separate. To trace a replay event back to its job, use its zero-based position among the granted native rows. A 30-client run still requires 30 logical participants. Filtering or renumbering a subset of those clients changes its workload and does not reproduce a five-client training run.
