# 기록 재생으로 모델 배포 측정하기

이 문서는 저장된 배포 기록을 재생하는 경로입니다. 보드에서 FedAvg와 SCV-FL을 실제로 학습하려면 [실제 학습 현장 가이드](FIELD_GUIDE.md)를 사용하세요.

**서버 PC 1대가 모델을 보내고 보드 5대가 받습니다.** 스위치의 같은 VLAN에 총 6개 포트를 사용합니다. 각 보드는 클라이언트 1개를 담당합니다. 아래 순서를 예제 입력으로 먼저 실행하면 장비 간 전달과 결과 수집을 확인할 수 있습니다. 이후 동일한 절차에 실제 학습 기록을 넣습니다.

## 어떤 보드와 데이터가 필요한가

| 장비 | 필요한 것 | 하는 일 |
|---|---|---|
| 서버 | Linux PC, 유선 NIC, 각 버전의 모델 파일 및 배포 일정 | 입력 준비, 모델 송신, 결과 수집 |
| 보드 0–4 | 유선 IPv4 Linux, 각 보드용 C++17 실행 파일과 Fast DDS, Python 3.8 이상 | 해당 보드의 모델 수신·검증 및 인터페이스 계측 |
| 스위치 | 서버 및 보드 사이의 DDS 탐색과 IPv4 사용자 멀티캐스트가 전달되는 포트/VLAN | 같은 토폴로지에서 두 전송 방식 비교 |

라즈베리파이 또는 Jetson Nano를 후보로 쓸 수 있습니다. 가지고 있는 **보드의 OS에서 빌드와 DDS 탐색이 통과하는지** 한 대에서 먼저 확인하세요. 이 프로젝트의 공개 전 검증 환경은 x86-64 Linux입니다. ARM 바이너리는 각 기기에서 빌드합니다. GPU, CUDA, PyTorch는 보드 재생에 필요하지 않습니다. 서로 다른 기종을 섞을 때도 각 클라이언트 ID는 두 모드에서 같은 보드에 배정합니다.

| 목적 | 서버가 준비할 데이터 | 보드에 배치할 것 |
|---|---|---|
| 스위치에서 바로 통신 시험 | 입력 파일을 내려받을 필요 없이 `--example --clients 5`로 생성 | 생성한 번들 |
| 실제 HCRL 배포 기록 재생 | 같은 **5클라이언트·버퍼 5** SCV-FL 학습 실행의 `dispatch_log.csv`, `publish_log.csv`, 요청된 모든 `w_vN.f32` | 해당 기록으로 만든 번들 |
| 학습 기록부터 새로 생성 | 학습 서버에서 학습 엔진, 그 실행의 전처리된 HCRL 학습·시험 데이터 및 학습 설정 필요 | 학습 종료 후 재생 번들만 복사 |

이번 5대 재생 검증에 사용한 학습 입력은 `data/processed/hcrldedup_f15.npz`입니다. 특성 15개, 학습 28,101건, 시험 4,885건이며 SHA-256은 `6cb25dc34f0e113a28eceba4718e035d626d8a79210b84880e6a55b6b879bcb6`입니다. 시드 11, 오염 0%, HONEST 선언, 버퍼 5로 학습한 150개 작업에서 모델 버전 30개가 요청됐습니다. 이 수치는 아래 합성 예제의 15건과 구분합니다. 번들 생성은 Linux의 glibc 2.28 이상에서 실행합니다.

보드에서 HCRL 원자료를 읽거나 재학습하지 않습니다. 큐에 들어간 작업 수, 차단 결과, 모델 버전과 요청 시각은 학습 기록이 결정합니다. `kappa.csv`만으로는 요청마다 보낸 모델 바이트와 요청 시각을 복원할 수 없습니다. 예제로 얻은 성능을 보고할 때는 입력을 **합성 모델 배포 기록**으로 표기합니다.

## 1. 장비 준비 및 설치

서버와 각 보드에서 다음을 확인합니다. `eth0`는 예시이므로 `ip -br -4 addr`에 표시된 실측 인터페이스명을 사용합니다. 각 장비의 IP는 모두 달라야 합니다.

```sh
uname -m
cat /etc/os-release
python3 --version
cmake --version
c++ --version
ip -br -4 addr
ip link show dev eth0
cat /sys/class/net/eth0/mtu
cat /sys/class/net/eth0/speed
```

기록할 항목은 장비 모델, OS, NIC 이름과 링크 속도, MTU, 스위치 포트, VLAN, IGMP snooping·querier 설정입니다. 같은 OS 이미지를 복제했다면 서버의 `/etc/machine-id`가 모든 보드와 다른지 현장에서 확인합니다. Fast DDS는 machine-id가 같은 상대를 같은 호스트로 보고 유니캐스트 주소를 버리므로, 이 값이 중복된 모의 장비에서는 탐색 패킷이 오가도 송수신 연결이 성립하지 않았습니다. 보드끼리는 데이터를 주고받지 않으므로 실행기는 보드 사이의 중복을 막지 않고, 보드는 데이터 인터페이스의 MAC 주소로 구분합니다.

Fast DDS 3.6.2, Fast CDR 2.4.0 및 OpenSSL 개발 라이브러리를 설치한 뒤, 서버와 보드 모두 홈 디렉터리에서 같은 커밋을 빌드합니다. colcon으로 Fast DDS를 설치했다면 새 셸에서 해당 설치의 `install/setup.bash`를 먼저 불러옵니다. [Fast DDS 설치 안내](https://fast-dds.docs.eprosima.com/en/v3.6.2/installation/sources/sources_linux.html)

```sh
cd ~
git clone https://github.com/KingJeHyeok/SCV_FL_K-MOSA.git
cd SCV_FL_K-MOSA
git rev-parse HEAD
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build --parallel 1
ldd build/board_node
```

`ldd` 출력에서 `not found`가 있는 장비는 해당 라이브러리 경로를 먼저 맞춥니다. 보드가 5대보다 적으면 예제의 `--clients`와 실행할 ID 수를 함께 줄여 작은 구성부터 시험할 수 있습니다. 실제 학습 기록에는 그 기록과 일치하는 클라이언트 수를 사용합니다.

## 2. 서버에서 입력 생성 및 배포

모든 명령은 각 장비의 `~/SCV_FL_K-MOSA`에서 실행합니다. 아래에서 board0–board4는 자신의 보드에 연결되는 SSH 별칭 또는 호스트 이름으로 바꿉니다.

```sh
python3 tools/prepare.py --example --clients 5 --output bundle-example
BUNDLE=bundle-example
for board in board0 board1 board2 board3 board4; do
  scp -r "$BUNDLE" "$board:SCV_FL_K-MOSA/" || break
done
```

실제 기록을 쓰는 회차에서는 위 생성 명령을 다음으로 교체합니다. `inputs`는 서버에서 확보한 학습 파일 디렉터리입니다. 생성하고 복사할 때, 실행하고 요약할 때 모두 같은 번들 이름을 사용합니다. [입력 필드와 SHA-256 검증](FORMAT.md)

```sh
python3 tools/prepare.py --clients 5 --dispatch-log inputs/dispatch_log.csv \
  --models inputs/snapshots --output bundle-study
```

`inputs/publish_log.csv`는 배포 로그 옆에 둡니다. 운영 번들은 서버에서 한 번만 생성하고 각 보드로 복사하세요. 네트워크 비용 측정 시간에는 파일 전송을 마칩니다.

## 3. 보드 다섯 대에서 수신 시작, 서버에서 송신

먼저 **보드마다** 터미널을 열고 아래를 실행합니다. `CID=0`은 보드 0에 해당합니다. 보드 1, 2, 3, 4는 각각 자기 번호를 입력합니다. 동일한 세션의 모든 장비에서 `MODE`, `SESSION`, `BUNDLE`, DDS 도메인 값을 일치시킵니다.

```sh
cd ~/SCV_FL_K-MOSA
CID=0
IFACE=eth0
MODE=unicast
SESSION=uc-01
BUNDLE=bundle-example
python3 tools/run_endpoint.py client --cid "$CID" --interface "$IFACE" \
  --mode "$MODE" --session "$SESSION" --domain 42 \
  --bundle "$BUNDLE" --logs "runs/$SESSION"
```

**서버**에서 90초 이내에 다음을 실행합니다. 서버 인터페이스도 서버의 실제 이름으로 바꿉니다.

```sh
cd ~/SCV_FL_K-MOSA
IFACE=eth0
MODE=unicast
SESSION=uc-01
BUNDLE=bundle-example
python3 tools/run_endpoint.py server --interface "$IFACE" \
  --mode "$MODE" --session "$SESSION" --domain 42 \
  --bundle "$BUNDLE" --logs "runs/$SESSION"
```

## 4. 서버에서 결과 수집 및 판정

여섯 프로세스가 모두 끝난 뒤 서버 터미널에서 실행합니다. 각 파일을 같은 회차 폴더에 모읍니다.

```sh
for cid in 0 1 2 3 4; do
  scp "board${cid}:SCV_FL_K-MOSA/runs/$SESSION/client-${cid}.*" "runs/$SESSION/" || break
done
python3 tools/summarize.py --bundle "$BUNDLE" --mode "$MODE" \
  --logs "runs/$SESSION" --output "runs/$SESSION/summary.json"
cat "runs/$SESSION/summary.json"
```

`delivery_valid=true`, `intended_completion_rate=1.0`, `nic.eligible_for_cost_comparison=true`이면 전달과 인터페이스 계측의 대조가 통과한 회차입니다. 서버 송신은 `nic.server_tx_bytes`, 전체 보드 수신은 `nic.client_rx_bytes_sum`, 보드별 값은 `nic.nodes`에 있습니다. 실패한 회차는 해당 폴더에 보관하고 새 세션 이름으로 다시 실행합니다. [실패 원인 및 지표 정의](METRICS.md)

## 5. 같은 입력으로 멀티캐스트와 반복 측정

모든 보드와 서버에서 `MODE=multicast`, `SESSION=mc-01`로 바꾸고 3절과 4절을 그대로 반복합니다. `--cid`, 번들, 보드 포트 및 MTU는 유지합니다. 5대 예제에서 예정 전달은 두 방식 모두 15건입니다. 전체 보드 수신은 유니캐스트 15건, 멀티캐스트 75건이며 이 중 60건은 비지정 보드의 폐기입니다.

두 방식의 실측치를 비교할 때는 한 번에 한 세션만 실행하고 반복 횟수와 순서를 기록합니다. 예를 들어 3회씩이면 `uc-01 → mc-01 → mc-02 → uc-02 → uc-03 → mc-03` 순서로 진행할 수 있습니다. 실제 보드별 바이트 수는 매 실행 결과에서 읽습니다. 탐색 제한 시간 오류는 인터페이스/VLAN, 서로 다른 보드 ID, 서버와 보드의 machine-id 차이, 도메인 및 그룹 전달을 먼저 확인합니다. 모델 해시 오류는 번들과 스냅샷 출처를 먼저 확인합니다.
