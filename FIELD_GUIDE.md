# K-MOSA 스위치에서 실제 학습 한 세트 실행하기

아래는 서버 PC 1대와 클라이언트 보드 5대로 수행하는 본 실험입니다. 보드가 자기 샤드에서 MLP를 학습해 가중치를 업로드하고, 서버가 FedAvg 집계 또는 SCV-FL Phase 1·2 검증과 집계를 수행합니다. 서버 명령 **한 번**이 데이터 분배, 네 가지 학습, 로그 수거, 전달 검증 및 결과표 작성을 수행합니다. 보드가 1대 또는 4대일 때 사용할 명령과 결과 해석은 [단계별 현장 실험계획](JETSON_EXPERIMENT.md)에 있습니다.

## 1. 최초 장비 설정

1. 서버와 보드 5대의 데이터 포트를 스위치의 같은 VLAN에 연결하고 고유한 유선 IPv4 주소를 설정합니다. 각 장비에서 `ip -br -4 addr`로 데이터 인터페이스 이름을 기록합니다. 같은 이미지를 복제한 보드끼리는 Linux machine-id가 같아도 되지만, 서버의 machine-id는 모든 보드와 달라야 합니다. 보드는 데이터 인터페이스의 MAC 주소로 구분합니다.
2. 서버에서 `board0`부터 `board4`까지 다섯 이름으로 SSH 키 로그인이 되게 합니다. 이름은 `~/.ssh/config`의 별칭이어도 됩니다. 예를 들어 `ssh board0 hostname`이 암호 입력 없이 성공해야 합니다. SSH 호스트 키는 처음 접속할 때 확인합니다. 관리용 포트가 별도로 있으면 SSH는 그 포트를 쓰고 DDS는 실측용 이더넷을 씁니다.
3. 서버와 각 보드의 홈 디렉터리에 아래 저장소를 받고 같은 커밋을 빌드합니다. 처음 설치하거나 Raspberry Pi·Jetson 보드를 준비할 때는 Fast DDS 및 Python 환경 준비 절차를 확인하세요. [설치 안내](field/INSTALL.md)

```sh
cd ~
git clone https://github.com/KingJeHyeok/SCV_FL_K-MOSA.git
cd SCV_FL_K-MOSA
bash field/setup.sh
```

이미 설치한 장비는 같은 위치에서 `git pull --ff-only && bash field/setup.sh`를 실행합니다. CPU 학습을 사용합니다. 배포판·Python·휠·Fast DDS가 설치 가능한 64비트 Linux가 필요합니다. 서로 다른 보드 기종을 사용해도 각 ID에는 네 실험 모두 동일한 물리 보드를 배정합니다.

4. **서버에서만** 다음을 실행합니다. `server_interface`에는 서버의 데이터 NIC 이름, 각 `boards` 항목에는 해당 보드의 SSH 별칭과 데이터 NIC 이름을 입력합니다. 배열 순서가 클라이언트 ID 0~4입니다. 기본 원격 저장소 경로는 SSH 사용자의 홈 기준 `SCV_FL_K-MOSA`입니다. 경로가 다르면 보드별 `repo`와 `python`을 지정할 수 있습니다. `ssh_config`에는 별도 SSH 설정 파일의 경로를 지정할 수도 있습니다.

```sh
cd ~/SCV_FL_K-MOSA
cp field/inventory.example.json field/inventory.local.json
nano field/inventory.local.json
```

라즈베리파이·Jetson 및 실제 스위치에서의 성능은 해당 장비에서 아래 명령으로 얻습니다. 공개 전 통합 시험은 x86-64 Linux의 격리된 네트워크 환경에서 수행했습니다.

## 2. 데이터 준비

| 입력 | 서버에 둘 파일 | 보드에 직접 복사할 파일 |
|---|---|---|
| 설치 점검 | 없음. `--example`이 4클래스 합성 데이터를 생성 | 없음 |
| 논문 조건을 축소한 HCRL 측정 | 저장소에 포함된 `data/processed/hcrldedup_f15.npz` | 없음. 실행기가 SSH로 자기 샤드만 전송 |

HCRL 파일은 논문 전처리를 마친 **15개 특성, 학습 28,101건·시험 4,885건**의 NPZ입니다. 입력의 SHA-256은 `6cb25dc34f0e113a28eceba4718e035d626d8a79210b84880e6a55b6b879bcb6`입니다. 서버가 이를 확인해 샤드 5개를 한 번 생성하고 각 보드에서 복사본의 해시를 검증합니다. 시험 세트는 서버에 둡니다. 전처리 파일은 저장소에 포함되어 있어 서버에서 `git pull`하면 함께 받습니다. 이전 다운링크 재생용 모델 번들에는 보드 학습 샘플이 없어 이 입력을 대신할 수 없습니다. [분할·공격 배정 및 원본 엔진과의 대조](LIVE_FIDELITY.md)

## 3. 서버에서 실행

처음에는 아래 한 줄로 **작업 10건씩** 네 실험을 수행해 보드 배치와 DDS 설정을 확인합니다.

```sh
.venv/bin/python field/run.py --example --jobs 10 --study switch-check-01
```

HCRL 실측은 같은 위치에서 다음 **한 줄**입니다. 저장소 루트에서 실행하세요.

```sh
.venv/bin/python field/run.py --hcrl data/processed/hcrldedup_f15.npz --study hcrl-01
```

기본값은 조건당 학습 작업 150건, 조건당 1회입니다. 반복 측정하려면 새 이름에 `--repeat 3`을 추가합니다. 각 반복에서 네 조건을 순차 실행하며 짝수 번째 반복은 순서를 뒤집습니다. 세션을 겹치지 마세요. 한 장비가 느릴 경우 `--minutes`로 회차 전체 제한 시간(기본 60분)을 조정할 수 있습니다. 부팅·DDS 탐색과 학습 시작 전 데이터 배포는 학습 시간에서 제외됩니다.

| 알고리즘 | UDP 유니캐스트 다운링크 | UDP 멀티캐스트 다운링크 |
|---|---|---|
| FedAvg | 라운드별 동일 모델을 5대에 개별 전송 | 라운드별 동일 모델을 그룹에 1회 전송. 5대 모두 사용 |
| SCV-FL | 선언 통과 때 현재 버전을 승인 보드 1대에 전송 | 같은 시점에 그룹에 전송. 승인 보드만 사용하고 나머지는 폐기 |

네 조건에서 제어와 업데이트 업로드는 동일한 방식의 신뢰성 있는 DDS UDPv4 유니캐스트를 사용합니다. 모델 그룹은 고정된 다섯 보드, 사용자 멀티캐스트 주소는 `239.255.77.1:7500`입니다. IP 단편화를 줄이도록 전송 최대 메시지 1,400바이트를 사용합니다. 공유 메모리와 프로세스 내 전달은 비활성입니다. 스위치의 VLAN, IGMP snooping 및 querier 설정을 현장 실험 기록에 함께 적으세요.

## 4. 결과 확인

```sh
cat runs/hcrl-01/status.json
cat runs/hcrl-01/RESULTS.md
```

`status.json`의 `completed`와 완료한 회차 수(1회 반복은 4)를 확인합니다. `RESULTS.md`와 `measurements.csv`에 회차별 학습 시간, Phase 1·2 검증 시간, 최종 Macro-F1, 업·다운링크 바이트가 기록됩니다. 시간 단위는 초, 전송량 단위는 바이트입니다. 실패하면 같은 폴더의 상태·콘솔·이벤트 로그가 남고, 통과한 회차만 누적표에 들어갑니다. 재실행에는 새 `--study` 이름을 사용합니다.

| 결과 | 무엇을 잰 값인가 |
|---|---|
| `wall_s` | 다섯 보드의 준비를 확인한 서버가 START를 보내기 직전부터 마지막 버퍼/라운드의 집계를 마칠 때까지의 단조 시계 경과 시간. 모델 배포·보드 SGD·업로드·서버 검증·집계·대기·실행 중 로그 기록이 포함됨 |
| `phase1_s`, `phase2_s`, `verification_s` | 서버의 선언 판정 및 Phase 1 참조 관리, 버퍼 Phase 2 검정, 이 둘의 합. 총 경과 시간에 포함됨 |
| `periodic_eval_s`, `macro_f1` | 학습 도중 서버 버전 25의 배수에서 수행한 평가 시간, 종료 모델의 보류 시험 세트 Macro-F1. 마지막 모델 평가는 학습 시계 종료 뒤 수행 |
| `uplink_server_rx_B`, `downlink_server_tx_B` | 학습 구간 서버 NIC의 RX·TX. DDS 제어·신뢰성 트래픽 및 같은 NIC의 배경 트래픽 포함 |
| `boards_tx_B`, `boards_rx_B` | 보드별 START 수신부터 STOP 수신까지의 NIC TX·RX 합계. 멀티캐스트의 비지정 보드 수신까지 포함 |
| `model_writes`, `model_payload_downlink_B` | 서버 DDS 모델 쓰기 횟수와 그 횟수 × 13,712 모델 바이트. 헤더·재전송을 포함하는 NIC 실측치와 별도로 제공 |
| `trained_jobs`, `accepted_updates` | 실제 학습 후 회신한 작업 수와 최종 집계에 채택한 수. SCV-FL은 실제 도착 순서와 검증 결과에 따라 보드별 학습 건수가 달라짐 |

서버의 RX/TX는 양방향 각각 한 번씩 셉니다. 서버 값에 보드 값을 더하면 같은 트래픽을 중복 계산할 수 있습니다. 보드별 시계 구간에는 START/STOP 도착 시각 차이가 있으며, 편도 네트워크 지연은 이 값으로 계산하지 않습니다. 인터페이스 바이트만으로 제어 패킷과 재전송의 바이트를 각각 분리할 수 없습니다.

상세 결과는 `runs/<study>/<trial>/server`와 `board0`…`board4`에 있습니다. `events.jsonl`의 작업 ID로 모델 수신, 로컬 학습 결과, 업데이트 수신과 판정을 연결할 수 있습니다. `bridge.log`는 배포·폐기 횟수, `nic.json`은 DDS 탐색·종료까지 포함하는 전체 프로세스 구간 카운터입니다. 논문에 사용할 주 실측 구간은 `summary.json`의 `nic_training`입니다. 연결 실패 시 `status.json`, 해당 장비의 `console.log`와 `bridge.log`를 먼저 확인합니다.

### 다섯 보드가 모두 차단된 경우

SCV-FL의 차단 기간은 서버 모델 버전으로 셉니다. 실제 참여 순서에 따라 전원이 차단되어 다음 버퍼를 채우지 못할 수 있습니다. 이 경우 서버와 다섯 보드가 중단에 합의하고 회차를 `all_clients_blocked`로 기록합니다. 버전을 강제로 진행하거나 거절을 승인으로 바꾸지 않습니다. 실행기는 다음 조건을 계속 측정하고 마지막에 종료 코드 2와 `finished_with_incomplete_trials`를 반환합니다. CSV의 `time_to_halt_s` 및 바이트는 그때까지의 부분 측정이며 완료 시간과 최종 F1은 비워 둡니다. 조건별로 시도·완료·중단 횟수를 같이 보고하세요. 통신 단절 등 다른 오류는 종료 코드 1로 중단됩니다.

### 한 Linux 호스트에서 전체 경로 시험

설치 후 사용자·마운트·네트워크 네임스페이스를 허용하는 Linux에서 SSH 서버 실행 파일(`openssh-server`), iproute2, util-linux 및 bash를 사용할 수 있으면, 일반 사용자 계정으로 `bash tests/live_field.sh --example --jobs 10`을 실행할 수 있습니다. 실제 SSH와 Fast DDS, 네트워크 네임스페이스 6개를 사용해 같은 실행기의 네 조건을 검사합니다. 실제 HCRL 파일은 `--hcrl data/processed/hcrldedup_f15.npz`로 지정하면 됩니다. 생성된 수치는 네임스페이스 환경의 기능 시험 기록으로 해석합니다.
