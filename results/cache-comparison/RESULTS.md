# Cache and transport comparison

Per-arm arithmetic means across completed repetitions. MB = 1,000,000 bytes. ACK P95 is the mean of per-session P95 values from scheduled grant to verified ACK at the server.

| Trace | Transport | Cache policy | Runs | Jobs/run | Origin TX (MB) | Board RX sum (MB) | Board 0 TX (MB) | ACK P95 (ms) |
|---|---|---|---:|---:|---:|---:|---:|---:|
| fedavg | dds-mc | lazy | 3 | 150 | 0.5033 | 2.3803 | 0.0188 | 5.568 |
| fedavg | dds-mc | none | 3 | 150 | 0.5022 | 2.3781 | 0.0170 | 5.684 |
| fedavg | dds-mc | publish | 3 | 150 | 0.5174 | 2.4557 | 0.0184 | 5.195 |
| fedavg | dds-uc | lazy | 3 | 150 | 2.3384 | 2.3959 | 0.0169 | 5.945 |
| fedavg | dds-uc | none | 3 | 150 | 2.3378 | 2.3960 | 0.0170 | 6.128 |
| fedavg | dds-uc | publish | 3 | 150 | 2.4152 | 2.4749 | 0.0170 | 5.633 |
| fedavg | tcp | lazy | 3 | 150 | 2.1276 | 2.1294 | 0.0083 | 2.228 |
| fedavg | tcp | none | 3 | 150 | 2.1276 | 2.1284 | 0.0082 | 2.158 |
| fedavg | tcp | publish | 3 | 150 | 2.1973 | 2.1983 | 0.0083 | 1.882 |
| fedavg | tcp-relay | publish | 3 | 150 | 0.4657 | 2.2070 | 1.7399 | 2.311 |
| scvfl | dds-mc | lazy | 3 | 135 | 1.4119 | 6.9593 | 0.0247 | 5.417 |
| scvfl | dds-mc | none | 3 | 135 | 2.0911 | 10.3547 | 0.0242 | 5.471 |
| scvfl | dds-mc | publish | 3 | 135 | 0.4766 | 2.2828 | 0.0240 | 4.818 |
| scvfl | dds-uc | lazy | 3 | 135 | 1.4292 | 1.5420 | 0.0254 | 5.117 |
| scvfl | dds-uc | none | 3 | 135 | 2.1160 | 2.2229 | 0.0241 | 5.226 |
| scvfl | dds-uc | publish | 3 | 135 | 2.1920 | 2.2957 | 0.0246 | 4.809 |
| scvfl | tcp | lazy | 3 | 135 | 1.2937 | 1.2946 | 0.0082 | 1.727 |
| scvfl | tcp | none | 3 | 135 | 1.9209 | 1.9218 | 0.0088 | 1.717 |
| scvfl | tcp | publish | 3 | 135 | 1.9958 | 1.9970 | 0.0092 | 1.294 |
| scvfl | tcp-relay | publish | 3 | 135 | 0.4285 | 2.0108 | 1.5776 | 1.309 |
