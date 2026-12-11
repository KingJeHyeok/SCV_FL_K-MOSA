# K-MOSA 스위치에서 FedAvg와 SCV-FL 실측

서버 1대와 보드 5대에서 MLP를 실제로 학습하고, 같은 HCRL 샤드로 FedAvg와 SCV-FL의 완료 시간·서버 검증 시간·Macro-F1·양방향 네트워크 바이트를 측정합니다. 같은 실험을 Fast DDS UDP 유니캐스트와 멀티캐스트에서 각각 수행합니다.

현재 Jetson 4대와 추가할 1대로 실측할 때는 **[1대·4대·5대 현장 실험계획](JETSON_EXPERIMENT.md)**을 따릅니다. 장비별 설치와 SSH 목록 설정은 [현장 가이드](FIELD_GUIDE.md)에 있습니다. 서버에서 한 줄로 네 조건을 실행하고 결과표를 생성합니다.

```sh
.venv/bin/python field/run.py --hcrl data/processed/hcrldedup_f15.npz --study hcrl-01
```

HCRL 파일 없이 설치를 확인하려면 `--hcrl …` 대신 `--example --jobs 10`을 사용합니다. [원래 알고리즘과의 대조](LIVE_FIDELITY.md) · [장비 설치](field/INSTALL.md)

## TCP 캐시와 DDS 멀티캐스트 비교

논문 6.6절의 본 비교는 서버 1대와 클라이언트 30개를 한 호스트에 구성하고, 원본 학습 기록 네 개를 재생합니다. [30개 클라이언트 실험 방법](THESIS30.md) · [6.6.3 성능표](results/thesis30/RESULTS.md)

5개 클라이언트 보조 실험에서는 동일한 학습 기록에서 TCP 직접 연결·TCP 릴레이·Fast DDS의 모델 전달 비용과 지연을 비교합니다. 저장소에 포함된 FedAvg·SCV-FL 입력으로 서버에서 실행할 수 있습니다. [조건표와 실행 명령](CACHE_COMPARISON.md) · [60회 실측 결과](results/cache-comparison/README.md)

## 기존 모델 배포 기록 재생

서버 1대와 유선 이더넷 보드 여러 대에서 **동일한 모델 배포 기록**을 Fast DDS UDPv4 유니캐스트와 멀티캐스트로 각각 재생합니다. 기본 예제는 클라이언트 5대입니다. 학습 데이터 없이 설치와 전달 경로를 시험할 수 있고, 실제 SCV-FL 학습에서 내보낸 배포 기록과 모델 가중치로 교체할 수 있습니다.

**현장에서 처음 실행할 때는 서버와 보드별 작업 순서 및 필요한 데이터 목록을 따르세요.** [보드 실측 가이드](BOARD_RUNBOOK.md)

각 요청은 한 클라이언트를 지정합니다. 유니캐스트에서는 해당 클라이언트만 모델을 받습니다. 멀티캐스트에서는 모든 보드가 고정 그룹을 구독하며 지정된 보드만 모델을 검증하고 사용 처리합니다. 나머지 보드는 수신 후 폐기를 기록합니다. 이를 통해 **예정된 모델의 전달 완료율**, **서버 송신 바이트**, **보드별 수신 바이트와 그 합계**를 함께 볼 수 있습니다. 이 재생기는 요청별 모델 다운링크를 측정합니다. 실제 학습 정확도와 Phase 1·2 판정은 위의 현장 학습 실행기에서 수집합니다.

## 1. 서버와 각 보드에서 빌드

Linux, IPv4 이더넷, CMake 3.16 이상, C++17 컴파일러, OpenSSL 개발 헤더, Python 3.8 이상이 필요합니다. 시험한 라이브러리 조합은 Fast DDS 3.6.2와 Fast CDR 2.4.0입니다. 서버와 각 보드에서 해당 아키텍처용 라이브러리를 설치하고 같은 소스를 빌드합니다. [Fast DDS 3.6.2 Linux 소스 설치 안내](https://fast-dds.docs.eprosima.com/en/v3.6.2/installation/sources/sources_linux.html)

```sh
git clone https://github.com/KingJeHyeok/SCV_FL_K-MOSA.git
cd SCV_FL_K-MOSA
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build --parallel 2
```

별도 설치 경로를 사용한다면 첫 CMake 호출에 예를 들어 `-DCMAKE_PREFIX_PATH=/opt/fastdds`를 추가합니다. 실행 시에도 해당 라이브러리가 로더 경로에 있어야 합니다. 메모리가 작은 보드는 `--parallel 1`로 빌드할 수 있습니다.

## 2. 동일한 입력 준비

```sh
python3 tools/prepare.py --example --clients 5 --output bundle-example
```

서버에서 한 번 생성하고 같은 디렉터리를 각 보드의 프로젝트 루트에 복사합니다. 예제는 모델당 13,712바이트, 버전 3개, 요청 15건의 결정적 합성 입력입니다. **클라이언트 5대, 버퍼 크기 5인 학습의 실측**을 하려면 해당 조건에서 실제로 생성한 기록과 버전별 모델을 사용합니다. 버퍼 크기는 학습 시 결정되며 이 재생기의 옵션이 아닙니다. [실제 기록 변환 및 파일 형식](FORMAT.md)

## 3. 스위치에 연결하고 한 회차 실행

서버와 보드를 같은 IPv4 서브넷의 스위치에 연결합니다. 각 장비에 서로 다른 IP를 설정하고 `ip -br -4 addr`과 `ip link show`로 데이터 인터페이스의 이름, 주소와 MTU를 확인합니다. DDS 탐색 트래픽 및 멀티캐스트 모드의 사용자 데이터 그룹 `239.255.77.1:7500/UDP`가 이 인터페이스와 스위치를 통해 전달되어야 합니다. 두 방식 모두 RELIABLE, VOLATILE, KEEP_ALL을 사용하며 UDP 전송의 최대 메시지 크기는 1,400바이트입니다. 공유 메모리와 프로세스 내 전달은 꺼져 있습니다.

보드마다 ID 하나를 고정합니다. 다음은 보드 0에서 실행하는 명령입니다. 다른 네 보드에서는 `--cid`를 각각 1, 2, 3, 4로 바꿉니다. 모든 명령은 프로젝트 루트에서 실행하며 `eth0`는 장비에서 확인한 이름으로 바꿉니다.

```sh
python3 tools/run_endpoint.py client --cid 0 --interface eth0 \
  --mode unicast --session uc-01 --domain 42 --bundle bundle-example --logs runs/uc-01
```

별도 터미널에서 서버를 실행합니다. 보드와 서버는 탐색 제한 시간(90초) 안에 함께 시작해야 합니다. 서버는 필요한 구독자가 모두 연결되면 기록의 요청 시각에 맞춰 모델을 전송합니다.

```sh
python3 tools/run_endpoint.py server --interface eth0 \
  --mode unicast --session uc-01 --domain 42 --bundle bundle-example --logs runs/uc-01
```

모든 프로세스가 종료되면 보드별 `client-N.log`와 `client-N.nic.json`을 서버의 같은 회차 디렉터리에 모읍니다. 예를 들어 SSH 호스트 별칭이 board0이고 프로젝트가 홈 디렉터리에 있다면 다음과 같이 가져옵니다. 보드 1–4도 같은 방법으로 복사합니다.

```sh
scp 'board0:SCV_FL_K-MOSA/runs/uc-01/client-0.*' runs/uc-01/
python3 tools/summarize.py --bundle bundle-example --mode unicast \
  --logs runs/uc-01 --output runs/uc-01/summary.json
```

두 번째 회차에서는 **모든 장비**의 `--mode`를 `multicast`로, 세션 이름과 디렉터리를 `mc-01`로 바꿉니다. 요약 명령에도 같은 모드와 경로를 사용합니다. 반복 실험 시 입력, 보드별 ID, 포트 배치, MTU를 고정하고 회차마다 새 디렉터리를 사용합니다. 혼합 기종도 같은 절차로 비교할 수 있습니다. 보드 모델, OS, 라이브러리 버전, 링크 속도 및 스위치의 멀티캐스트 설정을 함께 보관하면 결과를 해석하기 쉽습니다.

## 4. 결과 읽기

5대 예제의 정상 전달 시 예상되는 **응용 로그 건수**입니다. 바이트 수는 실행한 환경에서 측정합니다.

| 방식 | 서버 요청 | 지정 보드의 모델 검증 완료 | 전체 보드 수신 | 비지정 보드 폐기 |
|---|---:|---:|---:|---:|
| UDP 유니캐스트 | 15 | 15 | 15 | 0 |
| UDP 멀티캐스트 | 15 | 15 | 75 | 60 |

먼저 `delivery_valid`, `intended_verified` 및 `nic.status`를 확인합니다. 모델 검증에는 버전, 수신 대상과 모델 바이트의 SHA-256이 사용됩니다. 인터페이스 카운터에는 탐색과 제어 패킷 및 측정 중 같은 인터페이스를 사용한 다른 트래픽도 들어갑니다. SSH 로그 수집은 측정이 끝난 뒤에 합니다. 이 카운터만으로 재전송량이나 편도 수신 지연을 계산할 수는 없습니다. [지표 정의와 측정 범위](METRICS.md)

## 장비 없이 설치 확인

Linux에서 사용자·네트워크 네임스페이스와 iproute2, util-linux를 사용할 수 있으면 다음 명령으로 서버 1개와 보드 5개의 네트워크를 격리해 두 모드를 검사할 수 있습니다. 최초 빌드를 마친 상태에서 새 결과 디렉터리를 지정합니다. 실제 스위치나 보드에서의 성능은 장비를 연결한 회차에서 측정합니다.

```sh
bash tests/smoke_netns.sh runs-smoke-01
```

같은 경로로 실제 5대용 번들을 검증하려면 두 번째 인자에 준비한 디렉터리를 지정합니다.

```sh
bash tests/smoke_netns.sh runs-smoke-study bundle-study
```
