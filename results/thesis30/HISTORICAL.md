# 학위논문 6.6절 비교 기준과 원자료

[재생 입력](../../data/thesis30), [시도별 측정값](historical.csv), [원시 지연을 합친 백분위수](historical_pooled.csv)는 HCRL, 클라이언트 30대, 비잔틴 0%, HONEST 선언 조건의 FedAvg와 SCV-FL을 다룬다. 통신 실험은 학습 기록을 재생했다. 모델 배포 지연이 다시 학습 순서에 미치는 영향은 측정 범위 밖이다.

## 어떤 요청을 재생했는가

| 알고리즘 | 시드 | 한 세션의 원래 배포 기록 | 예정 수신 쌍 | 글로벌 모델 |
|---|---|---|---:|---:|
| FedAvg | 11 | 초기 모델과 30번의 집계 결과를 매번 30대 모두에 배포 | 31 × 30 = 930 | 31 |
| SCV-FL, 버퍼 크기 5 | 11, 23, 37 | Phase 1 승인 시마다 당시의 글로벌 모델을 승인된 1대에 배포 | 시드마다 900 | 시드마다 181 |

FedAvg 학습 작업 수는 900이다. 이 논문의 배포 기록에는 학습 종료 시 생성한 모델의 전체 배포까지 들어 있어 930건이 전달 성공률의 분모가 된다. SCV-FL의 요청별 전송은 고정 승인 기록을 따르고, 공표 후 캐시 정책은 초기 모델과 새 버전을 모두 공표한다. 공표 후 승인 시에는 작업이 지정한 버전을 사용한다.

각 입력의 `plan.json`은 원래 스케줄의 정수 마이크로초, 행 순서, 수신자 비트마스크에 해당하는 클라이언트 목록, 모델 버전을 보존한다. SCV-FL에는 원 승인 식별자도 있다. 버전별 공표 시각은 학습 기록의 `T_pub`을 마이크로초로 반올림한 값이다. 모델 한 개는 리틀 엔디언 float32, 13,712 B다. 생성기는 버전 레지스트리, 학습 공표 기록, 실제 모델 파일의 SHA-256 세 값을 대조한다. 각 계획의 `provenance`에 원본 스케줄, 레지스트리, 공표 파일의 SHA-256이 있다. 확인된 모델은 세 시드와 두 알고리즘에 걸쳐 총 574개다. [입력 생성기](../../cachebench/thesis_inputs.py)

## 이전 측정의 세션 모집단

| CSV의 source_series | 사용된 측정 | 기록된 시도 | 전달 완료 | 유효 세션 | 유효 세션의 예정 수신 쌍 |
|---|---|---:|---:|---:|---:|
| thesis6.6 | FedAvg 1시드, SCV-FL 3시드 × TCP 유니캐스트·Fast DDS UDP 유니캐스트·멀티캐스트 | 47 | 47 | 36 | 32,670 |
| paired-dds-mc | SCV-FL 3시드 × Fast DDS 멀티캐스트 요청별 전송·공표 후 캐시 | 19 | 19 | 18 | 16,200 |

첫 행은 최초 실험과 보강 실험에서 해당 두 알고리즘만 고른 모집단이다. 원래 시도 총 79회에는 버퍼 기반 비동기 학습도 포함됐다. 둘째 행은 동일 네트워크·캡처 장치 구성에서 두 정책을 짝지어 측정한 별도 실험이다. 시드·전송·정책 조합마다 유효 3회가 있다. CSV의 `policy=pull`은 SCV-FL에서 요청별 전송, FedAvg에서 원래의 전체 배포를 뜻한다. 원래 멀티캐스트 요청별 전송과 후속 짝 비교의 요청별 전송은 각기 다른 실제 세션이다. 동일 시드라고 해서 반복 수를 합산하면 원래 설계의 가중치가 달라진다.

원래 실험의 무효 11회와 짝 비교의 무효 1회도 전달 완료 건수·무효 사유·캡처 지표를 CSV에 보존했다. 바이트와 지연 열은 유효 세션에서만 채웠다. UDP 수신 버퍼에서 소켓 드롭이 관측된 유효 세션은 각각 6회와 3회다. 해당 지표는 `udp_rcvbuf_errors`이고, 캡처 장치 쪽 드롭은 `capture_ps_drop`과 `capture_ps_ifdrop`이다. 각 기록군의 모든 시도에서 예정한 모델 확보를 완료했다. 원래 실험은 42,630/42,630건, 짝 비교는 17,100/17,100건이다.

## 바이트 · 지연의 경계

- **캡처 범위.** 한 호스트의 독립 Linux 네트워크 네임스페이스 31개에서 서버·클라이언트 쪽 veth를 각각 캡처했다. 캡처를 준비한 뒤 노드를 시작하고 종료 트래픽을 포함해 캡처를 끝냈다. TCP 연결, Fast DDS 발견과 제어, ACK, 재전송, 종료, 비의도 수신 후 폐기한 프레임도 관측된 위치의 기록에 들어간다. 합산 단위는 pcap에 기록된 Ethernet 프레임의 원래 길이(B)다.
- **서버와 보드 양방향.** `server_tx_B`와 `server_rx_B`는 서버 NIC의 송·수신이다. `boards_rx_B`는 송신자가 누구인지에 관계없이 보드 30대에서 수신한 합계다. `boards_tx_B`는 보드 송신 합계이며 `board0_tx_B`, `board0_rx_B`는 클라이언트 0의 양방향 값이다. 로컬 NIC의 MAC이 프레임 송신 MAC과 같으면 송신으로 분류한다.
- **원고의 클라이언트 수신량.** `server_originated_boards_rx_B`가 원고의 D_rx다. 보드 NIC에서 관측된 프레임 중 출발지 MAC이 서버인 프레임만 합산한다. 따라서 다른 보드가 보낸 프레임까지 집계하는 `boards_rx_B`와 값이 달라질 수 있다. 중계 보드가 모델을 전달하는 실험의 전체 보드 비용을 비교할 때는 `boards_rx_B`와 중계 보드 송신을 함께 확인할 수 있다.
- **전체 W.** `wire_B`는 31개 인터페이스에서 관측된 모든 송신과 수신을 합한 값이다. 예를 들어 같은 모델 프레임이 서버에서 한 번 송신되고 30대에서 수신되면 모든 관측 길이가 합산된다. `B_disc`, `B_rtps_ctl`, `B_retx`는 원래 분석기가 W 중 발견·RTPS 제어·재전송으로 분류한 바이트다. 역사적 TCP의 ACK와 연결 제어는 다른 바이트 분류에도 포함된다.
- **완료 지연.** 원래 세션은 예정 요청부터 의도 수신자의 모델 해시 검증 완료(E6)까지다. 짝 비교의 요청별 전송도 지정 수신자의 검증 완료까지다. 공표 후 캐시는 작업 승인 신호와 정확한 버전의 검증된 사본이 모두 도착하고, 읽기·해시 검증을 거쳐 해당 작업이 준비된 시점까지다. 캐시 세션의 별도 TCP 승인 신호도 전체 바이트에 포함된다. 지연 P50·P95는 유효 세션의 개별 수신 쌍을 합쳐 오름차순으로 정렬한 뒤 최근접 순위로 구했다. `seed=all`은 SCV-FL 각 조건 8,100건, FedAvg 각 조건 2,790건이다.

## 공표 시각에서 30번째 클라이언트 검증까지

SCV-FL의 기존 DDS 멀티캐스트 공표 후 캐시 실험에서 시드 3개 × 반복 3회 × 버전 181개, 총 1,629개 공표를 복원했다. 각 공표의 수신자는 30대로 고정돼 있다. 예정 승인 작업 900건은 별도의 관측 단위다. 초기 버전과 학습 종료 후 마지막 버전 모두 공표에 포함한다. [공표별 마지막 수신자와 지연](historical_last.csv) · [시드별·전체 요약](historical_last_summary.csv)

| 한 공표의 측정 구간 | 전체 P50 (ms) | P95 (ms) | 최댓값 (ms) |
|---|---:|---:|---:|
| 예정 공표 → 마지막 클라이언트의 응용 SHA 검증 완료(E6) | 4.067 | 4.599 | 16.507 |
| 첫 번째 → 마지막 클라이언트의 E6 | 0.973 | 1.264 | 8.746 |
| 예정 공표 → 마지막 클라이언트의 검증된 캐시 파일 공개 | 4.488 | 6.422 | 16.681 |
| 첫 번째 → 마지막 클라이언트의 캐시 파일 공개 | 1.154 | 2.817 | 12.828 |

시작 시점은 서버의 정수 마이크로초 기준시각(`origin_us`)에 원래 공표 일정의 `t_req_us`를 더한 값이다. 모든 공표에서 버전·대상 30대·오프셋을 검증하고 서버 `SENT.t_due`와 0.5 μs 이내로 일치하는지 확인했다. E6는 클라이언트 응용 로그의 `RX_TIME.E6_us`다. 같은 버전을 해시 검증한 후 파일을 쓰고 원자적으로 링크한 시각이 `cache_<cid>.tsv`의 `verified_us`다. 48,870건 각각에서 버전별 모델 SHA-256, 캐시 로그, 응용 로그, 예정 공표 → 수신(E5) → E6 → 캐시 공개의 시간 순서를 검증했다. 중계 조건과 응용 검증을 비교할 때는 첫째·둘째 행이 해당한다. 데이터를 실제로 받는 시간 외에 서버 송신 일정 지연, 프로세스 스케줄링과 해시 계산 시간도 들어간다.

각 공표에서 30대 중 가장 늦은 관측값 한 개를 취한 뒤 공표별 분포의 최근접 순위 백분위수를 구했다. 시각은 같은 호스트의 CLOCK_REALTIME에서 마이크로초 단위로 기록됐다. 행 단위 CSV의 `_ns` 열은 단위 변환만 적용했다. 동일 마이크로초에 여러 클라이언트가 검증을 마쳤으면 `last_cids`에 모두 기록하고, `last_cid`에는 가장 작은 번호를 넣었다. 이 번호는 해당 마이크로초 안의 선후관계를 뜻하지 않는다. [추출·검증 코드](../../cachebench/thesis_last.py)

## 출처와 재생성

각 시도 행의 `source_path`는 SDA-FL 측정 자료 루트에 대한 상대 경로이고 `source_sha256`은 해당 결과 JSON 전체의 SHA-256이다. 원래 36회와 짝 비교 18회의 31개 NIC의 pcap을 다시 읽어 서버 송신, 서버 발신 보드 수신 합계, 전체 W를 원래 표와 대조했다. 54회 모두 바이트 단위로 일치했다. `pcap_manifest_sha256`은 vs, vc0, …, vc29 순서로 각 pcap 전체 SHA-256과 파일명을 `<64자리 해시>  <NIC>.pcap\n` 형식으로 연결한 값의 SHA-256이다. 시도별 지연 통계도 원래 표와 대조했다. 별도 공개된 시드별 18개 셀의 P50·P95·최댓값이 모두 재현됐다.

| 원자료 경로 (SDA-FL 측정 자료 루트 기준) | SHA-256 |
|---|---|
| loop/code/flcomm_supplement_20261127/supplement/attempts.csv | e07546d19a034445e7a2e82818aef1ea4ed7cbc94e65566cbc313095a357f22b |
| loop/code/flcomm_supplement_20261127/supplement/capture_quality.csv | 8c10573b95034fefd0991b08fb0a74abbabac4bb8a2e4b30d9785a45d2a03445 |
| loop/code/flcomm_latency_20261127/completion_summary.json | 71b263726c86b2cc841312e295bd5e6cd10b464730728e6ec77215515081f174 |
| loop/ledgers/FLCOMM_CACHE_COMPARISON_20261127/attempts.csv | 0b6f2de396381f356627d83cde52044fc23119e97d0f27fc151e916eb5ad19ae |
| loop/ledgers/FLCOMM_CACHE_COMPARISON_20261127/conditions.csv | e07c689b826a2b1f48b42581e627fbc642c19d750b313083ab02558192118152 |

아래 명령은 원본 스케줄, 모델 파일, 캡처, 응용 로그를 보유한 측정 자료 디렉터리를 사용한다. 배포된 재생 입력과 요약 CSV는 이 저장소에서 바로 읽을 수 있다. [이전 측정 검증·집계 코드](../../cachebench/thesis_history.py)

```bash
python3 -m cachebench.thesis_inputs --source "$SDA_MEASUREMENTS" --output /tmp/thesis-input-check
python3 -m cachebench.thesis_history --source "$SDA_MEASUREMENTS" --bundles /tmp/thesis-input-check --output /tmp/thesis-history-check
python3 -m cachebench.thesis_last --source "$SDA_MEASUREMENTS" --bundles /tmp/thesis-input-check --output /tmp/thesis-history-check
diff -qr data/thesis30 /tmp/thesis-input-check
diff results/thesis30/historical.csv /tmp/thesis-history-check/historical.csv
diff results/thesis30/historical_pooled.csv /tmp/thesis-history-check/historical_pooled.csv
diff results/thesis30/historical_last.csv /tmp/thesis-history-check/historical_last.csv
diff results/thesis30/historical_last_summary.csv /tmp/thesis-history-check/historical_last_summary.csv
```
