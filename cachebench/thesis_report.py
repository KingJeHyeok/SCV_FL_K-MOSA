"""Reduce all retained 30-client attempts into a publication table and auditable CSVs."""

import argparse
from collections import defaultdict
import csv
import json
from pathlib import Path
import re
from statistics import mean
import tempfile

ROOT = Path(__file__).resolve().parents[1]
TRACE_SEEDS = {"fedavg": (11,), "scvfl": (11, 23, 37)}
ARMS = {"lazy": ("tcp", "lazy"), "publish": ("tcp", "publish"), "relay": ("tcp-relay", "publish")}
NEW = "thesis30-tcp"
BYTE_COLS = (
    "server_tx_B",
    "server_rx_B",
    "boards_rx_B",
    "boards_tx_B",
    "board0_tx_B",
    "board0_rx_B",
    "server_originated_boards_rx_B",
    "relay_originated_boards_rx_B",
    "wire_B",
)
SERIES = {"thesis6.6": "§6.6 원 실측", "paired-dds-mc": "DDS 정책 짝 실측", NEW: "TCP 보완 실측"}
TRANSPORT = {"tcp": "TCP UC", "dds-uc": "DDS UC", "dds-mc": "DDS MC", "tcp-relay": "TCP 릴레이"}
POLICY = {"pull": "요청별 전송", "lazy": "요청 시 캐시", "publish": "공표 후 캐시"}
NAME = re.compile(r"(fedavg|scvfl)-s(11|23|37)-(lazy|publish|relay)-r([1-3])-a([1-9][0-9]*)$")


def check(ok, message):
    if not ok:
        raise ValueError(message)


def read(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def obj(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, rows):
    check(rows, f"empty report output {path}")
    columns = list(dict.fromkeys(k for r in rows for k in r))
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def rank_ms(values, p):
    check(values and min(values) >= 0, "latency observations must be nonempty and nonnegative")
    return sorted(values)[(len(values) * p + 99) // 100 - 1] / 1e6


def nonnegative(value):
    integer = int(value)
    check(integer >= 0 and str(integer) == str(value), f"expected whole nonnegative bytes/count, got {value}")
    return integer


def boolean(value):
    if value in (True, "True", "true", "1"):
        return True
    if value in (False, "False", "false", "0"):
        return False
    raise ValueError(f"bad Boolean value {value!r}")


def byte_counts(capture):
    by = capture["by_nic"]
    check(set(by) == {"vs"} | {f"vc{i}" for i in range(30)}, "capture must have all 31 NICs")
    ports = [by[f"vc{i}"] for i in range(30)]
    client_tx = sum(nonnegative(p["tx_bytes"]) for p in ports)
    client_rx = sum(nonnegative(p["rx_bytes"]) for p in ports)
    ret = dict(
        server_tx_B=nonnegative(by["vs"]["tx_bytes"]),
        server_rx_B=nonnegative(by["vs"]["rx_bytes"]),
        boards_tx_B=client_tx,
        boards_rx_B=client_rx,
        board0_tx_B=nonnegative(ports[0]["tx_bytes"]),
        board0_rx_B=nonnegative(ports[0]["rx_bytes"]),
        server_originated_boards_rx_B=nonnegative(capture["D_rx"]),
        relay_originated_boards_rx_B=nonnegative(capture["D_rx_relay"]),
        wire_B=nonnegative(capture["W"]),
    )
    check(
        ret["server_tx_B"] == capture["D_srv"]
        and client_rx == capture["D_rx_all"]
        and ret["server_originated_boards_rx_B"] + ret["relay_originated_boards_rx_B"] <= client_rx
        and sum((ret["server_tx_B"], ret["server_rx_B"], client_tx, client_rx)) == ret["wire_B"],
        "capture totals disagree with its interfaces",
    )
    return ret


def historical_data(histfile, pooledfile):
    attempts = []
    valid = []
    pool = {}
    for r in read(histfile):
        row = dict(r)
        row["seed"] = int(row["seed"])
        row["measurement_valid"] = boolean(row["measurement_valid"])
        if row.get("delivery_complete") != "":
            row["delivery_complete"] = boolean(row["delivery_complete"])
        if row["measurement_valid"]:
            check(
                row["delivery_complete"] and int(row["completed"]) == int(row["required"]),
                "historical valid row must have complete delivery",
            )
            for col in BYTE_COLS:
                if row.get(col) not in ("", None):
                    row[col] = nonnegative(row[col])
            valid.append(row)
        attempts.append(row)
    for r in read(pooledfile):
        k = (r["algorithm"], r["seed"], r["source_series"], r["transport"], r["policy"])
        check(k not in pool, "duplicate historical pooled latency group")
        pool[k] = r
    check(valid and pool, "missing historical comparisons")
    return attempts, valid, pool


def read_runs(roots):
    attempts = []
    valid = []
    ready = {}
    last = []
    plans = {}
    selected = set()
    seen = set()
    for root in roots:
        check(root.is_dir(), f"missing run directory: {root}")
        for run in sorted(root.iterdir()):
            match = NAME.fullmatch(run.name)
            if not match or not run.is_dir():
                continue
            algo, seed, arm, rep, attempt = match.groups()
            seed, rep, attempt = int(seed), int(rep), int(attempt)
            check(seed in TRACE_SEEDS[algo], f"unplanned trace {run.name}")
            check(run.name not in seen, f"duplicate attempt name {run.name}")
            seen.add(run.name)
            trace = f"{algo}-s{seed}"
            status_path = run / "status.json"
            status = obj(status_path) if status_path.exists() else None
            if status is not None:
                check(
                    (status["trace"], status["arm"], status["rep"], status["attempt"])
                    == (trace, arm, rep, attempt),
                    f"wrong attempt identity in {status_path}",
                )
            ok = bool(status and status["valid"] is True)
            capture = obj(run / "capture.json") if (run / "capture.json").is_file() else {}
            delivery = obj(run / "delivery.json") if (run / "delivery.json").is_file() else {}
            if trace not in plans:
                plans[trace] = obj(ROOT / "data/thesis30" / trace / "plan.json")
            plan = plans[trace]
            jobs = {(e["event_id"], c) for e in plan["events"] for c in e["recipients"]}
            versions = {p["version"] for p in plan["publications"]}
            transport, policy = ARMS[arm]
            row = dict(
                algorithm=algo,
                seed=seed,
                transport=transport,
                policy=policy,
                source_series=NEW,
                attempt=run.name,
                rep=rep,
                measurement_valid=ok,
                delivery_complete=True if delivery else "",
                required=len(jobs),
                completed=delivery.get("jobs", ""),
                returncode=status["returncode"] if status else "",
                bundle_id=delivery.get("bundle_id", ""),
            )
            if delivery:
                check(
                    delivery["jobs"] == len(jobs) and delivery["bundle_id"] == plan["bundle_id"],
                    f"delivery/trace mismatch for {run.name}",
                )
            stats = list(capture.get("capture_stats", {}).values())
            for key, source in (("capture_ps_drop", "ps_drop"), ("capture_ps_ifdrop", "ps_ifdrop")):
                if stats and all(source in item for item in stats):
                    row[key] = sum(item[source] for item in stats)
            if stats and all("ps_recv" in item and "saved_records" in item for item in stats):
                row["received_minus_saved"] = sum(item["ps_recv"] - item["saved_records"] for item in stats)
            if capture:
                row["conservation_mismatches"] = capture["conservation_mismatches"]
            attempts.append(row)
            if not ok:
                reasons = []
                if status is None:
                    reasons.append("status.json 미작성")
                if not delivery:
                    reasons.append("전달 검증 기록 없음")
                if not capture:
                    reasons.append("캡처 결과 없음")
                else:
                    reasons += capture.get("capture_errors", [])
                    if capture.get("capture_invalid_nics"):
                        reasons.append("캡처 통계 무효 NIC " + ",".join(capture["capture_invalid_nics"]))
                    if capture.get("conservation_mismatches"):
                        reasons.append("프레임 보존 대조 불일치 " + str(capture["conservation_mismatches"]))
                row["invalid_reason"] = " · ".join(reasons) or "세션 프로세스 실패"
                continue
            key = algo, seed, arm, rep
            check(
                key not in selected
                and delivery
                and capture.get("capture_valid") is True
                and status["returncode"] == 0,
                f"duplicate/incomplete valid session {run.name}",
            )
            selected.add(key)
            unused_versions = len(versions) - len({e["version"] for e in plan["events"]})
            copies = len(versions) * 29 if arm == "relay" else 0
            model_receipts = (
                len({(c, e["version"]) for e in plan["events"] for c in e["recipients"]})
                if arm == "lazy"
                else len(versions) * 30
            )
            check(
                delivery["publications"] == len(versions)
                and delivery["model_receipts"] == model_receipts
                and delivery["relay_copies"] == copies
                and delivery["relay_model_bytes"] == copies * 13712,
                f"unexpected model count or relay fanout for {run.name}",
            )
            rows = read(run / "client_ready.csv")
            check(
                len(rows) == len(jobs) and {(int(r["event_id"]), int(r["cid"])) for r in rows} == jobs,
                f"missing/duplicate grant latency observations in {run.name}",
            )
            ns = [nonnegative(r["due_to_ready_ns"]) for r in rows]
            ready[run.name] = ns
            row.update(
                byte_counts(capture),
                model_receipts=model_receipts,
                publications=len(versions),
                unused_versions=unused_versions,
                relay_copies=copies,
                relay_model_bytes=copies * 13712,
                p50_ms=rank_ms(ns, 50),
                p95_ms=rank_ms(ns, 95),
                max_ms=max(ns) / 1e6,
            )
            valid.append(row)
            if arm != "lazy":
                last_rows = read(run / "last_clients.csv")
                check(
                    len(last_rows) == len(versions) and {int(x["version"]) for x in last_rows} == versions,
                    f"incomplete publication distribution for {run.name}",
                )
                for x in last_rows:
                    lag = nonnegative(x["publication_due_to_last_verified_ns"])
                    span = nonnegative(x["first_to_last_ns"])
                    check(span <= lag and int(x["last_cid"]) in range(30), "bad publication-time observation")
                    last.append(
                        dict(
                            attempt=run.name,
                            source_series=NEW,
                            algorithm=algo,
                            seed=seed,
                            rep=rep,
                            transport=transport,
                            policy=policy,
                            version=int(x["version"]),
                            last_cid=int(x["last_cid"]),
                            publication_due_to_last_verified_ns=lag,
                            first_to_last_ns=span,
                        )
                    )
    wanted = {
        (a, s, arm, r) for a, seeds in TRACE_SEEDS.items() for s in seeds for arm in ARMS for r in (1, 2, 3)
    }
    check(selected == wanted, f"missing valid repetitions: {sorted(wanted - selected)}")
    return attempts, valid, ready, last


def historical_last(path, sessions):
    expected = {
        str(r["attempt"]): r
        for r in sessions
        if r["source_series"] == "paired-dds-mc" and r["policy"] == "publish"
    }
    check(len(expected) == 9, "expected nine valid matched DDS MC publication sessions")
    seen = set()
    obs = []
    for r in read(path):
        name = r["attempt"]
        check(name in expected, "unexpected historical publication session")
        session = expected[name]
        seed, rep, version, cid = map(int, (r["seed"], r["rep"], r["version"], r["last_cid"]))
        lag = nonnegative(r["publication_due_to_last_verified_ns"])
        span = nonnegative(r["first_to_last_ns"])
        key = (name, version)
        check(
            int(r["verified_clients"]) == 30
            and (seed, rep) == (session["seed"], int(session["rep"]))
            and key not in seen
            and cid in range(30)
            and version in range(181)
            and span <= lag,
            f"invalid historical publication {key}",
        )
        seen.add(key)
        obs.append(
            dict(
                r,
                source_series="paired-dds-mc",
                algorithm="scvfl",
                transport="dds-mc",
                policy="publish",
                rep=rep,
                seed=seed,
                version=version,
                last_cid=cid,
                publication_due_to_last_verified_ns=lag,
                first_to_last_ns=span,
            )
        )
    check(len(seen) == 9 * 181, "missing historical signed-off publication")
    return obs


def reduce_cells(valid, pool, ready, last):
    groups = defaultdict(list)
    last_by_session = defaultdict(list)
    for item in last:
        last_by_session[item["attempt"]].append(item)
    for row in valid:
        for group in [str(row["seed"])] + (["all"] if row["algorithm"] == "scvfl" else []):
            groups[row["algorithm"], group, row["source_series"], row["transport"], row["policy"]].append(row)
    expected = {
        (a, s, "thesis6.6", t, "pull")
        for a in TRACE_SEEDS
        for s in list(map(str, TRACE_SEEDS[a])) + (["all"] if a == "scvfl" else [])
        for t in ("tcp", "dds-uc", "dds-mc")
    }
    expected.update(
        ("scvfl", s, "paired-dds-mc", "dds-mc", p)
        for s in ("11", "23", "37", "all")
        for p in ("pull", "publish")
    )
    check(expected == {key for key in groups if key[2] != NEW}, "unexpected or missing historical groups")
    out = []
    for (algo, seed, src, t, policy), rows in groups.items():
        n = len(rows)
        check(
            n == (9 if seed == "all" else 3)
            and all(
                len({int(r["rep"]) for r in rows if r["seed"] == s}) == 3 for s in {r["seed"] for r in rows}
            ),
            f"unexpected repetition count for {(algo, seed, src, t, policy)}",
        )
        total = sum(int(r["completed"]) for r in rows)
        rec = dict(
            algorithm=algo,
            seed=seed,
            source_series=src,
            transport=t,
            policy=policy,
            sessions=n,
            samples=total,
        )
        for col in BYTE_COLS:
            vals = [r[col] for r in rows if r.get(col) not in (None, "")]
            rec[col] = mean(vals) if len(vals) == n else ""
        if src == NEW:
            ns = [v for r in rows for v in ready[r["attempt"]]]
            rec.update(p50_ms=rank_ms(ns, 50), p95_ms=rank_ms(ns, 95), max_ms=max(ns) / 1e6)
        else:
            old = pool[algo, seed, src, t, policy]
            check(
                int(old["sessions"]) == n and int(old["samples"]) == total,
                "historical latency denominator mismatch",
            )
            rec.update({k: float(old[k]) for k in ("p50_ms", "p95_ms", "max_ms")})
        latest = [item for r in rows for item in last_by_session[r["attempt"]]]
        if latest:
            lag = [v["publication_due_to_last_verified_ns"] for v in latest]
            span = [v["first_to_last_ns"] for v in latest]
            rec.update(
                publication_observations=len(lag),
                last_p50_ms=rank_ms(lag, 50),
                last_p95_ms=rank_ms(lag, 95),
                last_max_ms=max(lag) / 1e6,
                spread_p50_ms=rank_ms(span, 50),
                spread_p95_ms=rank_ms(span, 95),
                spread_max_ms=max(span) / 1e6,
            )
        out.append(rec)
    ordering = {"thesis6.6": 0, "paired-dds-mc": 1, NEW: 2}
    return sorted(
        out,
        key=lambda r: (
            r["algorithm"],
            int(r["seed"]) if r["seed"] != "all" else 0,
            ordering[r["source_series"]],
            list(TRANSPORT).index(r["transport"]),
            list(POLICY).index(r["policy"]),
        ),
    )


def korean_report(cells, attempts, last):
    def mb(row, field):
        return "—" if row.get(field) in (None, "") else f"{row[field] / 1e6:.3f}"

    def select(alg, seed, src, transport, policy):
        return next(
            r
            for r in cells
            if (r["algorithm"], r["seed"], r["source_series"], r["transport"], r["policy"])
            == (alg, seed, src, transport, policy)
        )

    direct = select("scvfl", "all", NEW, "tcp", "publish")
    relay = select("scvfl", "all", NEW, "tcp-relay", "publish")
    mcast = select("scvfl", "all", "paired-dds-mc", "dds-mc", "publish")
    attempts_new = [r for r in attempts if r["source_series"] == NEW]
    attempts_old = [r for r in attempts if r["source_series"] != NEW]
    good = sum(r["measurement_valid"] for r in attempts_new)
    lines = [
        "# HCRL 30클라이언트 모델 배포 성능",
        "",
        f"SCV-FL의 같은 세 학습 기록에서 버전을 공표했을 때, 세션당 서버 송신량은 직접 TCP "
        f"{mb(direct, 'server_tx_B')} MB, C0를 경유한 TCP {mb(relay, 'server_tx_B')} MB였다. "
        f"C0 자체의 송신량은 각각 {mb(direct, 'board0_tx_B')} MB와 {mb(relay, 'board0_tx_B')} MB였다. "
        f"같은 기록을 사용한 기존 DDS 멀티캐스트 공표 실측에서 서버 송신량은 {mb(mcast, 'server_tx_B')} MB였다.",
        "",
        f"세 시드의 승인 작업을 합친 준비 지연 P95는 직접 TCP 공표 {direct['p95_ms']:.3f} ms, "
        f"TCP 릴레이 공표 {relay['p95_ms']:.3f} ms였다. 전체 30대가 한 버전의 검증을 끝낼 때까지 "
        f"걸린 시간의 P95는 각각 {direct['last_p95_ms']:.3f} ms와 {relay['last_p95_ms']:.3f} ms였다. "
        f"작업 준비 지연은 해당 작업을 요청받은 한 클라이언트에서, 버전 전체 전달 지연은 해당 버전의 마지막 수신자에서 잰다.",
        "",
        "## 성능표",
        "",
        "바이트 열은 유효 세션당 평균이며 1 MB는 1,000,000 B이다. 준비 P50·P95의 단위는 ms이다. "
        "각 시드는 같은 기록의 3반복, ‘통합’은 SCV-FL 시드 11·23·37의 9반복을 나타낸다. "
        "통합 바이트에는 시드별 같은 가중치를 적용했고, 지연은 개별 작업의 관측값을 모두 합친 뒤 "
        "최근접 순위(정렬한 표본의 ⌈p × n⌉번째 값)로 구했다. 각 행의 시도 수·관측 수·반올림 전 값은 [조건별 집계](by_seed.csv)에 있다.",
        "",
        "| 학습 기록 | 시드 | 실측 차수 | 전송·정책 | 서버 TX (MB) | 서버발 클라이언트 RX (MB) | 전체 출처 클라이언트 RX (MB) | C0 TX (MB) | 31개 NIC 합 W (MB) | 준비 P50 (ms) | 준비 P95 (ms) |",
        "|---|---:|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in cells:
        label = "SCV-FL" if r["algorithm"] == "scvfl" else "FedAvg"
        seed = "통합" if r["seed"] == "all" else r["seed"]
        lines.append(
            f"| {label} | {seed} | {SERIES[r['source_series']]} | {TRANSPORT[r['transport']]} · {POLICY[r['policy']]} | "
            f"{mb(r, 'server_tx_B')} | {mb(r, 'server_originated_boards_rx_B')} | {mb(r, 'boards_rx_B')} | "
            f"{mb(r, 'board0_tx_B')} | {mb(r, 'wire_B')} | {r['p50_ms']:.3f} | {r['p95_ms']:.3f} |"
        )
    total_jobs = sum(r["completed"] for r in attempts_new if r["measurement_valid"])
    lines += [
        "",
        "## 공표한 버전의 마지막 수신자",
        "",
        "공표 예정 시각부터 30대 중 마지막 클라이언트가 모델 길이와 SHA-256을 검증한 시각까지를 버전별로 측정했다. "
        "첫 수신자와 마지막 수신자 간격은 같은 버전의 가장 이른 검증과 가장 늦은 검증의 차이다. "
        "작업 요청을 받지 않은 클라이언트와 마지막 공표 버전도 포함한다. "
        "요청 캐시는 실제 요청자가 있는 버전만 필요할 때 전송하므로 30대 전체 완료율을 정의하지 않는다.",
        "",
    ]
    lines += [
        "| 학습 기록 | 전송 방식 | 버전×반복 관측 수 | 마지막 검증 P50 (ms) | P95 (ms) | 최대 (ms) | 최대를 기록한 시드 / 반복 / 버전 / 수신자 | 첫→마지막 간격 P95 (ms) | 간격 최대 (ms) |",
        "|---|---|---:|---:|---:|---:|---|---:|---:|",
    ]
    for alg, seed, prefix in (("scvfl", "all", "SCV-FL 세 시드"), ("fedavg", "11", "FedAvg 시드 11")):
        for t in ("dds-mc", "tcp", "tcp-relay"):
            subset = [x for x in last if x["algorithm"] == alg and x["transport"] == t]
            if not subset:
                continue
            series = "paired-dds-mc" if t == "dds-mc" else NEW
            r = select(alg, seed, series, t, "publish")
            peak = max(subset, key=lambda x: x["publication_due_to_last_verified_ns"])
            lines.append(
                f"| {prefix} | {TRANSPORT[t]} | {r['publication_observations']:,} | {r['last_p50_ms']:.3f} | "
                f"{r['last_p95_ms']:.3f} | {r['last_max_ms']:.3f} | {peak['seed']} / {peak['rep']} / v{peak['version']} / C{peak['last_cid']} | "
                f"{r['spread_p95_ms']:.3f} | {r['spread_max_ms']:.3f} |"
            )
    lines += [
        "",
        "버전·반복별 마지막 수신자 ID와 시간은 [버전별 관측 CSV](last_clients.csv)에 있다. 마지막 완료 시각이 같은 수신자가 여럿이면 기록된 대표 ID를 표시한다. 기존 DDS 행은 원 수신 로그의 SHA-256 검증 완료 시각(E6, µs 해상도)을 사용한다. 해당 실험의 파일 캐시 쓰기와 공개는 검증 뒤에 이루어졌다.",
        "",
        "## 측정 방법과 해석 범위",
        "",
        "- 원고 §6.6과 동일한 HCRL 기록을 사용했다. 등록 클라이언트는 30대, 비잔틴 비율은 0%, 선언은 HONEST다. "
        "FedAvg 시드 11은 회차별 30명에게 같은 버전을 제공하는 배포 31회와 수신자 쌍 930건이다. "
        "FedAvg에는 마지막 버전까지 31회 모두 전체 수신자가 포함된다. SCV-FL은 시드마다 Phase 1에서 승인된 단일 대상 작업 900건, 버전 181개다. 같은 작업의 예정 시각·대상·버전·모델 내용은 고정했다.",
        "- ‘요청별 전송’은 각 배포 이벤트가 일어날 때 모델 본문을 보낸다. ‘요청 시 캐시’는 대상 클라이언트의 첫 버전 요청에서만 본문을 보내고 이후 같은 버전은 저장본을 확인한다. "
        "‘공표 후 캐시’는 시간표에 기록된 각 버전을 30대에 배포하고, 승인 시 해당 작업에 지정된 버전을 확인한다. 공표에는 아직 어떤 작업도 요청하지 않은 버전도 포함한다.",
        "- 서버 TX는 서버 인터페이스에서 나가는 모든 프레임의 길이 합이다. ‘서버발 클라이언트 RX’는 송신 MAC이 서버인 프레임을 30개 수신 인터페이스에서 합한 기존 D_rx다. "
        "‘전체 출처 클라이언트 RX’에는 C0가 전달한 프레임과 다른 노드의 트래픽도 포함한다. W는 서버와 클라이언트 31개 인터페이스에서 관측한 TX와 RX의 합으로, 같은 프레임의 여러 관측을 포함한다.",
        "- 직접 TCP 공표에서는 서버가 각 클라이언트로 사본을 보낸다. 릴레이 공표에서는 서버가 C0에 하나를 보내고 C0가 나머지 29대에 개별 TCP 연결로 전달한다. "
        "피어별 작업 스레드가 동시에 전송할 수 있다. C0 TX에는 모델 본문 외에도 제어 트래픽이 들어간다. 모델당 13,712 B이며 버전별 릴레이 본문은 29 × 13,712 B이다.",
        "- 지연의 시작은 작업의 예정 요청 시각이다. §6.6 요청별 전송의 끝점은 의도된 수신자의 모델 검증 완료이며, DDS 정책 짝 실측의 공표 조건은 승인과 파일 캐시의 모델을 결합해 제공한 시각이다. "
        "이번 TCP 보완은 같은 Linux 호스트의 네트워크 네임스페이스에서 검증한 메모리 사본을 작업에 제공할 수 있게 된 시각을 단조 시계로 기록했다. 이 시각은 서버가 ACK를 수신하기 전이다. "
        "TCP 수신기는 대상별 전송 순서를 지키므로 앞선 릴레이 모델을 기다리는 동안 직접 도착한 승인의 응용 전달도 늦어질 수 있다.",
        "- TCP 보완의 정책들에는 동일한 승인·해시 ACK가 있고 캡처에는 연결·제어·재전송 프레임도 포함된다. 기존 요청별 전송은 모델 메시지에 수신 대상을 표시했으며 DDS 정책 짝 실측의 공표는 별도의 TCP 승인 채널과 파일 캐시를 사용했다. "
        "차수 간 지연과 바이트 차이에는 이런 구현 차이도 들어간다. FedAvg의 기존 DDS 자료는 시드 11의 요청별 전송 조건에 한정된다. 표는 고정된 다운링크 기록을 재생한 결과이며 학습 정확도·상향링크 절감·실제 보드의 완료 시간을 측정하지 않았다.",
        f"- 추가 TCP 실험은 총 {len(attempts_new)}시도에서 셀별 유효 3반복, 총 {good}세션을 확보했다. 유효 세션의 예정 수신자 작업 {total_jobs:,}건은 모두 지정된 모델을 검증했다. "
        f"함께 제시한 기존 두 차수의 시도는 {len(attempts_old)}회이며, 이 중 {sum(r['measurement_valid'] for r in attempts_old)}회를 바이트·지연 표에 사용했다. 무효 시도의 전달 여부와 배제 이유도 시도 기록에 보존했다. [전체 시도](attempts.csv) · [유효 세션 원수치](sessions.csv) · [기존 원자료 출처와 해시](historical.csv)",
        "- 이전 5클라이언트 실험에서는 버전당 C0의 전달 대상이 4대였고 이번 실험에서는 29대다. 이전 실험은 시드 53·오염률 20%의 다른 기록과 서버 ACK 지연을 사용했다. 두 실험의 성능 비율로 클라이언트 수만의 효과를 추정할 수 없다. [5클라이언트 보충 실험](../cache-comparison/README.md)",
        "",
    ]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--runs",
        action="append",
        type=Path,
        required=True,
        help="series output containing attempt directories; repeat for distinct runs",
    )
    ap.add_argument("--out", type=Path, default=ROOT / "results/thesis30")
    ap.add_argument(
        "--historical", type=Path, help="historical.csv from thesis_history; default OUT/historical.csv"
    )
    ap.add_argument(
        "--historical-pooled", type=Path, help="historical_pooled.csv; default alongside historical.csv"
    )
    ap.add_argument(
        "--historical-last",
        type=Path,
        help="historical per-version receipt evidence; default alongside historical.csv",
    )
    args = ap.parse_args()
    hist = args.historical or args.out / "historical.csv"
    histpool = args.historical_pooled or hist.with_name("historical_pooled.csv")
    old, valid_old, pool = historical_data(hist, histpool)
    new, valid_new, ready, last = read_runs(args.runs)
    lastfile = args.historical_last or hist.with_name("historical_last.csv")
    last.extend(historical_last(lastfile, valid_old))
    valid = valid_old + valid_new
    attempts = old + new
    cells = reduce_cells(valid, pool, ready, last)
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.out, prefix=".report-") as stage:
        stage = Path(stage)
        write(stage / "attempts.csv", attempts)
        write(stage / "sessions.csv", valid)
        write(stage / "last_clients.csv", last)
        write(stage / "by_seed.csv", cells)
        if hist.resolve() != (args.out / "historical.csv").resolve():
            (stage / "historical.csv").write_bytes(hist.read_bytes())
        if histpool.resolve() != (args.out / "historical_pooled.csv").resolve():
            (stage / "historical_pooled.csv").write_bytes(histpool.read_bytes())
        (stage / "RESULTS.md").write_text(korean_report(cells, attempts, last), encoding="utf-8")
        for file in sorted(stage.iterdir(), key=lambda p: p.suffix == ".md"):
            file.replace(args.out / file.name)
    print(args.out / "RESULTS.md")


if __name__ == "__main__":
    main()
