"""Operations run on a single Linux board by the field controller."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import signal
import subprocess
import sys
import tarfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from run_endpoint import interface_ipv4


def command(*args):
    return subprocess.check_output(args, text=True).strip()


def read(path):
    try:
        return Path(path).read_text().replace("\x00", "").strip()
    except OSError:
        return None


def probe(iface):
    import numpy, scipy, sklearn, torch

    binary = Path("build/live_bridge")
    if not os.access(str(binary), os.X_OK):
        raise ValueError("build/live_bridge missing; run setup first")
    linked = command("ldd", str(binary))
    if "not found" in linked:
        raise ValueError(linked)
    diff = subprocess.check_output(
        ["git", "diff", "HEAD", "--", "CMakeLists.txt", "field", "cachebench", "src", "live", "tools/nic_window.py"]
    )
    code_diff_sha256 = hashlib.sha256(diff).hexdigest() if diff else None
    mid = read("/etc/machine-id")
    if not mid:
        raise ValueError("missing /etc/machine-id")
    nic = Path("/sys/class/net") / iface
    mac = read(nic / "address")
    if not mac:
        raise ValueError("missing MAC address of " + iface)
    return dict(
        commit=command("git", "rev-parse", "HEAD"),
        code_diff_sha256=code_diff_sha256,
        hostname=platform.node(),
        machine_id_hash=hashlib.sha256(mid.encode()).hexdigest(),
        nic_mac_hash=hashlib.sha256(mac.encode()).hexdigest(),
        os_release=read("/etc/os-release"),
        kernel=platform.release(),
        arch=platform.machine(),
        board=read("/proc/device-tree/model"),
        cpu=platform.processor(),
        python=platform.python_version(),
        torch=torch.__version__,
        numpy=numpy.__version__,
        sklearn=sklearn.__version__,
        scipy=scipy.__version__,
        linked_libraries=linked,
        iface=iface,
        ip=interface_ipv4(iface),
        mtu=read(nic / "mtu"),
        speed_mbps=read(nic / "speed"),
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["probe", "stage", "run", "collect"])
    p.add_argument("--iface", required=True)
    p.add_argument("--study", required=True)
    p.add_argument("--cid", type=int, required=True)
    p.add_argument("--trial")
    p.add_argument("--algorithm", choices=["scvfl", "fedavg"])
    p.add_argument("--mode", choices=["unicast", "multicast"])
    p.add_argument("--jobs", type=int, default=150)
    p.add_argument("--clients", type=int, choices=(1, 4, 5), default=5)
    p.add_argument("--domain", type=int, default=42)
    p.add_argument("--minutes", type=int, default=60)
    p.add_argument("--digest")
    p.add_argument("--server-data", type=Path)
    p.add_argument("--export-workload", type=Path)
    a = p.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", a.study) or a.cid not in range(-1, a.clients):
        p.error("invalid study or board ID")
    base = Path("runs") / "endpoints" / a.study / ("server" if a.cid == -1 else "board" + str(a.cid))
    if a.action == "probe":
        print(json.dumps(probe(a.iface)))
        return
    if a.action == "stage":
        if a.cid < 0:
            p.error("only boards receive shards")
        data = sys.stdin.buffer.read(32 * 1024 * 1024 + 1)
        if len(data) > 32 * 1024 * 1024 or hashlib.sha256(data).hexdigest() != a.digest:
            raise ValueError("incorrect shard length or SHA-256")
        dest = base / "data"
        dest.mkdir(parents=True, exist_ok=False)
        (dest / ("client_%d.npz" % a.cid)).write_bytes(data)
        return
    if not a.trial or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", a.trial):
        p.error("invalid trial")
    trial = base / a.trial
    if a.action == "collect":
        # Flat, non-executable evidence files. Never transfer input data.
        with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as archive:
            for name in ("console.log", "nic.json", "summary.json", "events.jsonl", "bridge.log"):
                path = trial / name if name in ("console.log", "nic.json") else trial / "logs" / name
                if path.is_file():
                    archive.add(str(path), arcname=name, recursive=False)
        return
    role = "server" if a.cid == -1 else "client"
    trial.mkdir(parents=True, exist_ok=False)
    data_dir = a.server_data if a.cid == -1 else base / "data"
    if data_dir is None or not a.algorithm or not a.mode:
        p.error("missing session arguments")
    cmd = [
        sys.executable,
        "live/session.py",
        role,
        "--algorithm",
        a.algorithm,
        "--clients",
        str(a.clients),
        "--jobs",
        str(a.jobs),
        "--buffer-size",
        "5",
        "--seed",
        "53",
        "--data",
        str(data_dir),
        "--out",
        str(trial / "logs"),
        "--mode",
        a.mode,
        "--ip",
        interface_ipv4(a.iface),
        "--iface",
        a.iface,
        "--domain",
        str(a.domain),
        "--session",
        a.trial,
        "--bridge",
        "build/live_bridge",
        "--ready-timeout",
        "300",
        "--timeout",
        "300",
    ]
    if a.export_workload:
        if role != "server":
            p.error("only a server can export a training workload")
        cmd.extend(["--export-workload", str(a.export_workload)])
    if a.cid >= 0:
        cmd.extend(["--cid", str(a.cid)])
    wrapped = [sys.executable, "tools/nic_window.py", a.iface, str(trial / "nic.json"), "--"] + cmd
    env = dict(
        os.environ,
        OMP_NUM_THREADS="1",
        MKL_NUM_THREADS="1",
        OPENBLAS_NUM_THREADS="1",
        NUMEXPR_NUM_THREADS="1",
        PYTHONUNBUFFERED="1",
    )
    with (trial / "console.log").open("x") as log:
        process = subprocess.Popen(
            wrapped, stdout=log, stderr=subprocess.STDOUT, env=env, start_new_session=True
        )
        try:
            rc = process.wait(timeout=a.minutes * 60)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
    if rc:
        tail = (trial / "console.log").read_text(errors="replace")[-1500:]
        sys.exit("endpoint failed (%s)\n%s" % (rc, tail))


if __name__ == "__main__":
    main()
