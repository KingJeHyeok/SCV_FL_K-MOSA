"""Selected SCV-FL training routines from revision 09d4e0d. See LIVE_FIDELITY.md."""
from collections import defaultdict, deque
import numpy as np
from sklearn.ensemble import IsolationForest

_EMPTY_MAT = np.zeros((0, 1))

class _State:
    # `refscores` (Phase 0.35) is pure INSTRUMENTATION: the Phi scores of the reference
    # population that this fit took its Eq.(5) quantile from.  It is read only by the
    # generalization-test tracer, never by the admission rule, and is written unconditionally
    # so that a traced run and an untraced run execute the SAME code path (no RNG draw, no
    # branch, no arithmetic depends on it).  Needed because GENERALIZATION_PLAN.md sec.4
    # pre-registers "point density near the alpha_fp threshold" and "the forest's mean
    # path-length distribution" as required diagnostics, and both are functions of exactly
    # this array (path length = -log2(Phi) * c(psi)).
    __slots__ = ('mode', 'forest', 'med', 'mad', 'thr', 'n', 'refscores')

    def __init__(self, mode, forest, med, mad, thr, n, refscores=None):
        self.mode, self.forest, self.med, self.mad, self.thr, self.n = mode, forest, med, mad, thr, n
        self.refscores = refscores


class Phase1:
    def __init__(self, const, ph, rng):
        self.alpha_fp = const['alpha_fp']
        self.n_trees = const['n_trees']
        self.theta = const['theta']
        self.h_min = const['h_fallback_min']
        self.ref = ph['reference']
        self.fb = ph['fallback']
        self.rng = rng
        self.excl = bool(self.ref.get('exclude_own_cid_when_scoring', False))
        self.H_vec, self.H_tau, self.H_cid = [], [], []
        self._empty = _State('empty', None, None, None, np.inf, 0)
        self._snap = (_EMPTY_MAT, np.zeros(0, np.int64), set())   # H^(t) snapshot at last refit
        self._cache = {}        # cid -> _State, valid for the current snapshot
        self._full = None       # _State over the whole snapshot (clients absent from H)
        self._refit_state = self._empty      # legacy (excl=False) model
        self._st = self._empty               # last state actually used (for logging)
        self.n_fits = 0
        self.n_cache_hits = 0
        # DIRECTIVE §3.2 bullet 2: a THIRD, explicitly-named provenance store,
        # independent of H_vec/H_cid ("p1_admitted" -- population reference
        # entries, unconditional, pre-existing above) and of the per-attempt
        # trace the engine keeps ("submitted" -- every eligible attempt, see
        # engine.py Engine.rows_history_p1). This dict holds ONLY summaries
        # whose arriving update was ACCEPTED by Phase 2 ("p2_accepted"). None of
        # the three is "oracle-clean" (DIRECTIVE §3.2 bullet 2): a previously
        # accepted attack can poison this store exactly as it can poison H_vec.
        # Empty/unused for every run that never calls add_p2_accepted (every
        # pre-existing config, and every history_guard.enabled=False config) --
        # DIRECTIVE §2 default-OFF bit identity.
        self._p2_accepted_history = defaultdict(deque)   # cid -> deque[(t, record)]

    # ---- reference population ----
    def add(self, vec, t, cid):
        self.H_vec.append(vec); self.H_tau.append(t); self.H_cid.append(cid)

    def evict(self, t):
        if not self.ref['evict_by_theta'] or not self.H_vec:
            return
        keep = [i for i, tau in enumerate(self.H_tau) if t - tau <= self.theta]
        if len(keep) != len(self.H_vec):
            self.H_vec = [self.H_vec[i] for i in keep]
            self.H_tau = [self.H_tau[i] for i in keep]
            self.H_cid = [self.H_cid[i] for i in keep]

    def size(self):
        return len(self.H_vec)

    # ---- fit / score ----
    def _build(self, Hm):
        """Fit the reference model on Hm and take the Eq.(5) quantile of its own scores."""
        n = len(Hm)
        if n == 0:
            return self._empty
        self.n_fits += 1
        if n < self.h_min:
            med = np.median(Hm, axis=0)
            mad = np.median(np.abs(Hm - med), axis=0)
            s = self._z(Hm, med, mad)
            return _State('fallback', None, med, mad,
                          float(np.quantile(s, 1.0 - self.alpha_fp)), n,
                          np.asarray(s, dtype=np.float32))
        f = IsolationForest(
            n_estimators=self.n_trees,
            max_samples=min(int(self.ref['if_max_samples']), n),
            contamination='auto',      # NOT a contamination prior: only affects sklearn's own
                                       # offset_, which we never use
            random_state=int(self.rng.integers(0, 2 ** 31 - 1)), n_jobs=1)
        f.fit(Hm)
        s = -f.score_samples(Hm)       # Phi: larger = more anomalous
        return _State('forest', f, None, None,
                      float(np.quantile(s, 1.0 - self.alpha_fp)), n,
                      np.asarray(s, dtype=np.float32))

    def _z(self, V, med, mad):
        z = np.abs(V - med) / (float(self.fb['mad_scale']) * mad + float(self.fb['eps']))
        return z.max(axis=1)

    def refit(self, t):
        """AMBIGUOUS-07 refit_every=1: snapshot H^(t) once per aggregation."""
        self.evict(t)
        Hm = np.asarray(self.H_vec) if self.H_vec else _EMPTY_MAT
        cid = np.asarray(self.H_cid, dtype=np.int64) if self.H_cid else np.zeros(0, np.int64)
        self._snap = (Hm, cid, set(self.H_cid))
        self._cache = {}
        self._full = None
        if not self.excl:
            self._refit_state = self._build(Hm)
            self._st = self._refit_state

    def _state_for(self, cid):
        if not self.excl:
            return self._refit_state
        st = self._cache.get(cid)
        if st is not None:
            self.n_cache_hits += 1
            return st
        Hm, Hcid, cs = self._snap
        if cid not in cs:
            if self._full is None:
                self._full = self._build(Hm)
            st = self._full
        else:
            st = self._build(Hm[Hcid != cid])
        self._cache[cid] = st
        return st

    def score_for(self, cid, vec):
        """Return (Phi(sigma), eta, mode) for an arrival declared by client `cid`."""
        st = self._state_for(cid)
        self._st = st
        V = np.asarray(vec)[None, :]
        if st.mode == 'forest':
            phi = float(-st.forest.score_samples(V)[0])
        elif st.mode == 'fallback':
            phi = float(self._z(V, st.med, st.mad)[0])
        else:
            phi = -np.inf
        return phi, st.thr, st.mode

    def score(self, vec):          # compat: score against the legacy/full model
        return self.score_for(-1, vec)[0]

    @property
    def threshold(self):
        return self._st.thr

    @property
    def mode(self):
        return self._st.mode

    @property
    def ref_n(self):
        return self._st.n
