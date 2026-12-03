#!/usr/bin/env bash
# Install the project-local CPU runtime and build the native DDS endpoints.
set -euo pipefail
cd "$(dirname "$0")/.."
repo=$PWD
py=${PYTHON:-python3}
jobs=${BUILD_JOBS:-2}
[[ $jobs =~ ^[1-9][0-9]*$ ]] || { echo "BUILD_JOBS must be a positive integer" >&2; exit 2; }
architecture=$(uname -m)
[[ $(uname -s) == Linux && ( $architecture == x86_64 || $architecture == aarch64 ) ]] ||
    { echo "Use 64-bit Linux on x86_64 or aarch64" >&2; exit 2; }
if [[ $# != 0 ]]; then
    echo "Usage: [PYTHON=python3.11] [FASTDDS_PREFIX=/existing/prefix] [BUILD_JOBS=2] bash field/setup.sh" >&2
    exit 2
fi

"$py" - <<'PY'
import struct, sys
if not ((3, 8) <= sys.version_info[:2] <= (3, 11) and struct.calcsize("P") == 8):
    sys.exit("Select a 64-bit Python 3.8 to 3.11 interpreter with PYTHON=...")
PY
if [[ ! -x .venv/bin/python ]]; then
    "$py" -m venv .venv
fi
python="$repo/.venv/bin/python"
expected=$("$py" -c 'import sys; print(sys.version_info[:2])')
actual=$("$python" -c 'import sys; print(sys.version_info[:2])')
[[ $expected == "$actual" ]] || { echo "Existing .venv uses Python $actual; selected interpreter uses $expected" >&2; exit 2; }
export PIP_DISABLE_PIP_VERSION_CHECK=1
"$python" -m pip install --only-binary=:all: 'pip==24.3.1' 'cmake==3.31.6'

if [[ $architecture == x86_64 ]]; then
    # The default Linux x86_64 PyPI build installs CUDA dependencies. Select
    # PyTorch's official CPU wheel; resolve its Python dependencies on PyPI.
    if ! "$python" -c 'from importlib.metadata import version; assert version("torch") == "2.4.1+cpu"' 2>/dev/null; then
        abi=$("$python" -c 'import sys; print("cp%d%d" % sys.version_info[:2])')
        case "$abi" in
            cp38)  hash=0c0a7cc4f7c74ff024d5a5e21230a01289b65346b27a626f6c815d94b4b8c955 ;;
            cp39)  hash=3c99506980a2fb4b634008ccb758f42dd82f93ae2830c1e41f64536e310bf562 ;;
            cp310) hash=833490a28ac156762ed6adaa7c695879564fa2fd0dc51bcf3fdb2c7b47dc55e6 ;;
            cp311) hash=2b03e20f37557d211d14e3fb3f71709325336402db132a1e0dd8b47392185baf ;;
        esac
        wheel="https://download.pytorch.org/whl/cpu/torch-2.4.1%2Bcpu-$abi-$abi-linux_x86_64.whl#sha256=$hash"
        "$python" -m pip install --only-binary=:all: "$wheel"
    fi
fi
# PyPI distributes the pinned aarch64 torch wheel with CPU support.
"$python" -m pip install --only-binary=:all: -r field/requirements.txt
"$python" -m pip check
"$python" - <<'PY'
import numpy as np
import scipy, sklearn, torch
assert (np.__version__, scipy.__version__, sklearn.__version__, torch.__version__.split("+")[0]) == (
    "1.24.4", "1.10.1", "1.3.2", "2.4.1")
assert torch.from_numpy(np.arange(4, dtype=np.float32)).sum().item() == 6
PY

cmake="$repo/.venv/bin/cmake"
cache="$repo/.local/dds-sources"
prefix=${FASTDDS_PREFIX:-"$repo/.local/fastdds-3.6.2"}
prefix=$(realpath -m "$prefix")
checkout() {
    local name=$1 project=$2 tag=$3 sha=$4 path="$cache/$1"
    if [[ ! -d "$path/.git" ]]; then
        git clone --depth 1 --branch "$tag" "https://github.com/eProsima/$project.git" "$path"
    fi
    [[ $(git -C "$path" rev-parse HEAD) == "$sha" ]] ||
        { echo "Expected $project $tag ($sha) in $path" >&2; return 1; }
}

build_library() {
    local name=$1
    shift
    "$cmake" -S "$cache/$name" -B "$cache/build-$name" -DCMAKE_BUILD_TYPE=Release \
        "-DCMAKE_INSTALL_PREFIX=$prefix" "-DCMAKE_PREFIX_PATH=$prefix" \
        "-DCMAKE_INSTALL_RPATH=$prefix/lib;$prefix/lib64" "$@"
    "$cmake" --build "$cache/build-$name" --parallel "$jobs"
    "$cmake" --install "$cache/build-$name"
}

if [[ -z ${FASTDDS_PREFIX:-} ]]; then
    mkdir -p "$cache" "$prefix"
    checkout foonathan foonathan_memory_vendor v1.4.1 347cb67581e51273a612780eb256a3c134c10bae
    checkout fastcdr Fast-CDR v2.4.0 d5906d720193175e898df569c8531b095648e668
    checkout fastdds Fast-DDS v3.6.2 39303846fb8534ef69fa65f9fa4bcc9e6a7c995a
    # Ubuntu releases ship different Asio versions. Build against the header
    # revision recorded by the Fast DDS v3.6.2 git tree.
    git -C "$cache/fastdds" submodule update --init --depth 1 thirdparty/asio
    build_library foonathan -DFOONATHAN_MEMORY_FORCE_VENDORED_BUILD=ON
    build_library fastcdr -DBUILD_TESTING=OFF
    build_library fastdds -DFASTDDS_STATISTICS=OFF -DCOMPILE_EXAMPLES=OFF -DBUILD_TESTING=OFF \
        "-DAsio_INCLUDE_DIR=$cache/fastdds/thirdparty/asio/asio/include"
fi

package_dir() {
    local name=$1 version_pattern=$2 config
    config=$(find "$prefix" -type f -name "$name-config.cmake" -print -quit)
    [[ -n $config ]] || { echo "Missing $name in $prefix" >&2; return 1; }
    local directory
    directory=$(dirname "$config")
    grep -Eq "^set\\(PACKAGE_VERSION \"$version_pattern\"\\)" "$directory/$name-config-version.cmake" ||
        { echo "Unexpected $name release in $directory" >&2; return 1; }
    printf '%s\n' "$directory"
}
dds_config=$(package_dir fastdds '3\.6\.2(\.0)?')
cdr_config=$(package_dir fastcdr '2\.4\.0')
"$cmake" -S . -B build -DCMAKE_BUILD_TYPE=Release "-DCMAKE_PREFIX_PATH=$prefix" \
    -Ufoonathan_memory_DIR "-Dfastdds_DIR=$dds_config" "-Dfastcdr_DIR=$cdr_config"
"$cmake" --build build --parallel "$jobs"
printf 'Ready: %s\n       %s\n' "$python" "$repo/build/live_bridge"
