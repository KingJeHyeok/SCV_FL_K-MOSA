"""Selected SCV-FL training routines from revision 09d4e0d. See LIVE_FIDELITY.md."""
import numpy as np

AV3_MIN_N = 50

def av3_peer_threshold(hist, alpha_fp, min_n=AV3_MIN_N):
    """AV3_DESIGN_20261102.md 개정 1 §A: mirrors phase2.kappa_threshold_quantile's
    quantile-cut contract (reuses alpha_fp/min_n, `hist` = retention-window-BEFORE-
    this-aggregation values only, same causal contract) but cuts the UPPER tail --
    probe_loss_peer is bad when HIGH (the opposite of kappa, which is bad when LOW) --
    so tau_peer_t = Q_{1-alpha_fp}(hist) instead of kappa's Q_{alpha_fp}. Falls back to
    +inf (no rejection -- `peer_i <= +inf` is always True) when len(hist) < min_n, the
    exact mirror of kappa_threshold_quantile's -inf-when-thin fallback (`kappa_i >=
    -inf` is always True there). Deliberately placed in engine.py, NOT phase2.py --
    AV3_DESIGN_20261102.md §5 "무접촉: phase1.py·phase2.py" still holds; this is a
    net-new function, not an edit to the file it mirrors."""
    if len(hist) < int(min_n):
        return float('inf')
    h = np.sort(np.asarray(hist, dtype=np.float64))
    idx = len(h) - 1 - int(float(alpha_fp) * len(h))
    idx = max(0, min(idx, len(h) - 1))
    return float(h[idx])


def dirichlet_partition(y, n_clients, alpha, C, rng):
    idx_by_c = [np.flatnonzero(y == c) for c in range(C)]
    for a in idx_by_c:
        rng.shuffle(a)
    parts = [[] for _ in range(n_clients)]
    for c in range(C):
        p = rng.dirichlet([alpha] * n_clients)
        cuts = (np.cumsum(p) * len(idx_by_c[c])).astype(int)[:-1]
        for k, chunk in enumerate(np.split(idx_by_c[c], cuts)):
            parts[k].extend(chunk.tolist())
    out = []
    for k in range(n_clients):
        a = np.array(sorted(parts[k]), dtype=np.int64)
        out.append(a)
    return out


def per_class_f1(y, p, C):
    """사람 결정 1 (G4D_IMPL_20261030.md §5 보고에 대한 응답, 2026-10-31): `macro_f1` 이
    내부에서 만들고 버리던 클래스별 F1 리스트를 그대로 반환한다. `macro_f1` 의 반환 계약
    (단일 float)은 바꾸지 않는다 -- 호출부 3 곳(`evaluate`/`_budget_snapshot`/
    `_time_checkpoint_snapshot`, 전부 동결 파일) 은 전혀 손대지 않아도 되고, `macro_f1` 은
    이 함수의 평균을 내는 것으로 재정의되어 **반환값이 비트 동일**하다(같은 `np.mean` 입력,
    같은 부동소수 연산 순서)."""
    f = []
    for c in range(C):
        tp = float(((p == c) & (y == c)).sum())
        fp = float(((p == c) & (y != c)).sum())
        fn = float(((p != c) & (y == c)).sum())
        d = 2 * tp + fp + fn
        f.append(0.0 if d == 0 else 2 * tp / d)
    return f

def make_summary(X, y, C):
    n, F = X.shape
    overall = X.mean(axis=0)
    means = np.repeat(overall[None, :], C, axis=0)   # empty class -> shard mean (L412-413)
    counts = np.zeros(C, dtype=np.float64)
    for c in range(C):
        m = (y == c)
        counts[c] = m.sum()
        if counts[c] > 0:
            means[c] = X[m].mean(axis=0)
    var = X.var(axis=0)                              # class-agnostic (L411)
    hist = counts / max(1.0, counts.sum())
    return dict(class_means=means, var=var, hist=hist,
                vec=np.concatenate([means.reshape(-1), var, hist]).astype(np.float64))
