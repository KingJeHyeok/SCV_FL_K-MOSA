"""Package section 6.6 replay receipts and packet-capture manifests for offline review."""

import argparse
import hashlib
import json
from pathlib import Path
import zipfile


def file_digest(path):
    with path.open("rb") as stream:
        sha = hashlib.sha256()
        for block in iter(lambda: stream.read(1024*1024), b""):
            sha.update(block)
        return sha.hexdigest()


def publish(runs, output):
    output.mkdir(parents=True, exist_ok=True)
    trials = sorted(p for p in runs.iterdir() if p.is_dir())
    valid = set()
    for trial in trials:
        s = json.loads((trial/"status.json").read_text())
        if s["valid"]:
            cell = s["trace"], s["arm"], s["rep"]
            if cell in valid:
                raise ValueError("duplicate valid repetition")
            valid.add(cell)
    if len(valid) != 36:
        raise ValueError("36 unique completed repetitions required")
    # Publish receipts and per-port validation records. The full Ethernet payload
    # captures stay in runs/ with SHA-256 fingerprints for byte-level reanalysis.
    for trace in sorted(set(k[0] for k in valid)):
        dst = output/f"evidence-{trace}.zip"
        temp = dst.with_suffix(".tmp")
        with zipfile.ZipFile(temp, "w", zipfile.ZIP_DEFLATED) as archive:
            for trial in (d for d in trials if d.name.startswith(trace+"-")):
                files = [*trial.glob("*.json"), *trial.glob("*.csv"),
                         *trial.glob("*/local_*.csv"), *trial.glob("srv/*.csv"),
                         *trial.glob("pcap/*.stats"), *trial.glob("pcap/*.json"),
                         *trial.glob("logs/setup_readback.json"), *trial.glob("pcap/mdb_*.txt")]
                for f in sorted(files):
                    archive.write(f, str(f.relative_to(runs)))
                for f in sorted(trial.glob("*/summary.json")):
                    data = json.loads(f.read_text())
                    data.pop("host", None)
                    clock = data.get("local_clock")
                    if clock:
                        clock.pop("boot_id", None)
                    archive.writestr(str(f.relative_to(runs)), json.dumps(data, indent=2)+"\n")
                pcaps = sorted(trial.glob("pcap/*.pcap"))
                if json.loads((trial/"status.json").read_text())["valid"] and len(pcaps) != 31:
                    raise ValueError(f"missing original capture in {trial.name}")
                hashes = "".join(f"{file_digest(p)}  pcap/{p.name}\n" for p in pcaps)
                archive.writestr(trial.name+"/pcap-sha256.txt", hashes)
        with zipfile.ZipFile(temp) as archive:
            if archive.testzip() is not None:
                raise ValueError(f"failed ZIP validation for {trace}")
        temp.replace(dst)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--runs", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    publish(args.runs, args.out)
