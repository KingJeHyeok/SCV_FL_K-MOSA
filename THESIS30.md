# 학위논문 6.6절의 30개 클라이언트 TCP 캐시·릴레이 실험

한 Linux 호스트에서 서버와 30개 클라이언트를 별도 네트워크 네임스페이스로 실행한다. 각 세션은 깨끗한 브리지, veth, TCP 연결, 캐시에서 시작한다. 원래 6.6절에서 사용한 HCRL 학습 기록의 모델 바이트, 버전, 시각, 수신자를 그대로 재생한다. 이번 실험의 범위는 고정된 기록에서의 모델 배포다. [성능표와 측정 기록](results/thesis30/RESULTS.md)

|입력|시드|세션당 예정 작업·수신|모델 공표|
|---|---|---:|---:|
|SCV-FL, HONEST, 오염률 0%, 버퍼 5|11, 23, 37|승인 작업 900건 × 1개 클라이언트|각 181회|
|FedAvg, 오염률 0%|11|배포 31회 × 30개 클라이언트 = 930건|31회|

FedAvg의 31회에는 마지막 집계 후 공표가 들어간다. 원래 기록의 학습 작업 900건과 배포 수신 930건을 구분한다. SCV-FL의 공표는 학습 승인을 뜻하지 않는다. 승인된 클라이언트만 해당 작업을 시작할 수 있다.

실행 호스트는 Ubuntu 20.04.6 LTS, Linux 5.15.0-139-generic, Intel Core i9-10980XE(18코어/36스레드)다. 전송 엔드포인트와 캡처 바이너리의 해시를 함께 기록했다. [실측 환경](results/thesis30/environment.json)

## TCP 세 조건

|방식|모델 본문이 이동하는 경로|작업 승인|
|---|---|---|
|요청 캐시|같은 클라이언트가 처음 요청한 버전만 서버에서 전송하고 세션 동안 저장|원본의 수신자에게 직접 알림|
|새 버전 개별 배포|초기 모델과 새 버전마다 서버가 30개 클라이언트에 직접 전송|동일|
|릴레이|서버가 클라이언트 0에 한 사본을 보내면 0이 검증하고 나머지 29개 클라이언트의 장기 TCP 연결로 전달|동일|

릴레이의 전달 연결마다 송신 작업자가 하나씩 있다. 어느 클라이언트가 마지막으로 받을지는 실행 중에 결정된다. 모든 방식에서 수신자는 지정 모델의 길이와 SHA-256을 확인한다. 모델과 승인이 다른 순서로 도착해도 둘 다 갖춰야 작업 준비가 완료된다. 새 TCP 실험은 메모리 캐시를 사용한다. 이전 DDS 사전 배포 실험은 클라이언트별 파일 캐시를 사용했다.

## 실행

전용 Linux 호스트에 Python 3.8 이상, C 컴파일러, libpcap, iproute2, ethtool, ping, util-linux, procps가 필요하다. 사용자 네임스페이스와 그 안에서의 네트워크 네임스페이스·캡처 생성이 가능해야 한다. 공개 입력에는 학습이 끝난 모델과 배포 시각이 들어 있으므로 재생에 HCRL 원자료나 학습용 GPU는 필요하지 않다.

```sh
mkdir -p build
cc -O2 cachebench/thesis_tools/pcapcap.c -Wl,-l:libpcap.so.0.8 -o build/thesis_pcapcap
python3 -m cachebench.thesis_run runs/thesis30
python3 -m cachebench.thesis_report --runs runs/thesis30 --historical results/thesis30/historical.csv --out runs/thesis30-report
python3 -m cachebench.thesis_evidence --runs runs/thesis30 --out runs/thesis30-report
```

네 기록에 세 TCP 조건을 각각 세 번 적용한다. 기록의 원래 시간 간격을 유지한다. FedAvg 한 세션의 기록 길이는 약 338초다. 실행 시간 비교를 위해 세션을 순차 실행한다. 실패한 시도도 전용 디렉터리에 남기고 캡처 기준에 미달한 세션은 같은 조건으로 보강한다. 같은 출력 경로로 다시 실행하면 이미 통과한 반복을 건너뛴다. 원래 연구 저장소를 보관한 경우 입력 재구성도 가능하다.

```sh
python3 -m cachebench.thesis_inputs --source /path/to/SDA-FL --output /tmp/rebuilt-thesis30
diff -qr data/thesis30 /tmp/rebuilt-thesis30
```

## 검증과 해석

- 31개 인터페이스에서 연결 전부터 종료 후까지 원래 Ethernet 프레임 길이를 수집한다. 브리지·양 끝 veth 모두 MTU 1500을 사용하고 분할·병합 오프로딩은 끈다. 개별 인터페이스의 캡처 수신 수, 저장 수, 실제 파일의 레코드 수, 드롭 및 송수신 프레임 대조 결과를 보존한다.
- 서버 송신·릴레이 송신·클라이언트 전체 수신은 서로 다른 측정점이다. 종전 6.6절의 수신량 지표는 서버 MAC에서 출발한 프레임만 포함한다. 릴레이를 경유한 트래픽까지 포함하는 새 지표도 기록한다.
- 작업 지연은 예정 요청부터 클라이언트에서 모델과 승인이 결합되고 해시가 확인된 시각까지다. 별도로 각 버전의 예정 공표부터 30곳 중 마지막 클라이언트의 모델 해시 검증까지의 시간, 최초와 최종 검증 시각 차이를 기록한다. 단일 호스트에서 일치하는 Linux 단조 시계와 시간 오프셋을 확인한다.
- TCP 릴레이의 모델 본문과 NIC 총송신량은 별도로 계수한다. 세션당 릴레이 본문은 성공한 송신과 상대측 수신 기록으로 확인한다. NIC 총량에는 헤더·제어·재전송이 포함된다. 기존 §6.6 대조군과 새 TCP의 응용 메시지 형식과 캐시 구현이 다르므로, 표의 차이 전체를 전송 프로토콜 하나의 효과로 해석할 수는 없다.

## 검증 기록

시드별 압축 파일에는 시도별 캡처 검사, 31개 프로세스의 결과, 요청·해시 검증 시각, 전체 pcap의 SHA-256 목록이 들어 있다. 각 세션의 원본 pcap은 실측 호스트의 출력 디렉터리에 보존한다. [SCV-FL 시드 11](results/thesis30/evidence-scvfl-s11.zip) · [SCV-FL 시드 23](results/thesis30/evidence-scvfl-s23.zip) · [SCV-FL 시드 37](results/thesis30/evidence-scvfl-s37.zip) · [FedAvg 시드 11](results/thesis30/evidence-fedavg-s11.zip)
