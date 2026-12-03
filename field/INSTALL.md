# 서버·보드 설치

서버와 각 보드에서 동일한 저장소 리비전을 사용합니다. 설치 스크립트는 64비트 Linux의 x86_64와 aarch64(ARM64), CPython 3.8–3.11을 지원합니다. 5대의 ARM 보드와 x86_64 서버를 섞어 쓸 수 있습니다. 각 호스트에서 그 호스트용 바이너리를 직접 빌드합니다.

## 한 번 설치하기

Ubuntu 22.04 또는 Debian 12에서 관리자가 다음 시스템 패키지를 준비합니다. 다른 Python을 선택하면 해당 버전의 venv 패키지도 설치합니다.

```sh
sudo apt-get update
sudo apt-get install -y build-essential git ca-certificates pkg-config \
    libssl-dev libtinyxml2-dev python3 python3-venv iproute2
```

이후 저장소 루트에서 일반 사용자로 실행합니다.

```sh
bash field/setup.sh
```

스크립트는 다음 경로에 설치합니다.

| 경로 | 내용 |
|---|---|
| `.venv/` | CPU용 PyTorch 2.4.1, NumPy 1.24.4, SciPy 1.10.1, scikit-learn 1.3.2, CMake 3.31.6 |
| `.local/dds-sources/` | 고정된 DDS 소스와 다시 사용할 빌드 캐시 |
| `.local/fastdds-3.6.2/` | Fast DDS 3.6.2, Fast CDR 2.4.0, foonathan_memory_vendor 1.4.1 |
| `build/live_bridge` | 실제 학습의 DDS 제어·모델·업데이트 송수신 |
| `build/board_node` | 기존 배포 기록의 재생 실험 |

첫 설치에는 GitHub와 Python 패키지 저장소에 연결할 수 있어야 합니다. Fast DDS는 CPU에서 소스 빌드하므로 저사양 보드에서는 시간이 걸립니다. 메모리가 부족한 보드는 `BUILD_JOBS=1 bash field/setup.sh`로 순차 빌드합니다. 기본 병렬 작업 수는 2입니다. x86_64는 공식 CPU 휠의 SHA-256을 확인하며, aarch64는 PyPI에서 제공하는 해당 CPU 아키텍처의 휠을 설치합니다. [PyTorch 2.4.1 공식 패키지](https://pypi.org/project/torch/2.4.1/) · [PyTorch CPU 휠 목록](https://download.pytorch.org/whl/cpu/torch/) · [Fast DDS 소스 빌드 안내](https://fast-dds.docs.eprosima.com/en/v3.6.2/installation/sources/sources_linux.html)

## 기존 DDS 사용하기

Fast DDS 3.6.2와 Fast CDR 2.4.0이 같은 prefix에 이미 설치돼 있다면 해당 경로를 지정합니다. 이 경우 DDS 소스 다운로드와 설치를 건너뜁니다. Python 3.12가 기본인 시스템에서는 설치되어 있는 3.8–3.11 인터프리터를 지정합니다.

```sh
FASTDDS_PREFIX=/opt/fastdds-3.6.2 PYTHON=python3.11 bash field/setup.sh
```

`FASTDDS_PREFIX`는 바이너리의 상위 설치 디렉터리입니다. 이 경로 아래에서 두 라이브러리의 CMake 패키지 설정과 버전을 확인합니다. 같은 명령은 기존 가상 환경과 빌드 디렉터리를 재사용합니다. 가상 환경을 만든 뒤에는 같은 Python 버전으로 다시 실행합니다.

## 설치 확인

```sh
.venv/bin/python -c 'import numpy, scipy, sklearn, torch; print(numpy.__version__, scipy.__version__, sklearn.__version__, torch.__version__)'
ldd build/live_bridge | grep -E 'libfastdds|libfastcdr'
```

예상 버전은 각각 1.24.4, 1.10.1, 1.3.2, 2.4.1입니다. x86_64 CPU 전용 휠은 `2.4.1+cpu`로 표시됩니다. 두 공유 라이브러리 경로가 해당 호스트의 설치 prefix를 가리키는지 확인합니다.
