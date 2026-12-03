"""Selected SCV-FL training routines from revision 09d4e0d. See LIVE_FIDELITY.md."""
import numpy as np
import torch

def synth_probe(summ, n_p, rng):
    """Eq.(6): x ~ N(mu_{i,c}, diag(v_i)), c ~ h_i (multinomial draw of labels)."""
    h = summ['hist']
    if h.sum() <= 0:
        h = np.ones_like(h) / len(h)
    c = rng.choice(len(h), size=n_p, p=h / h.sum())
    sd = np.sqrt(np.maximum(summ['var'], 0.0))
    x = summ['class_means'][c] + rng.standard_normal((n_p, summ['class_means'].shape[1])) * sd
    return x.astype(np.float32), c.astype(np.int64)


def probe_grad(model, w_g, X, y, C, device, weighting='class_weighted'):
    """grad of the probe loss at w_g; returns (flat grad tensor, scalar loss) (Eq.(7) uses
    -the grad).  L_PROBE_LOSS_PREREG.md T1 (`probe_loss_now` = Q_i(w^(t))): the loss value is
    the SAME tensor cross_entropy() already builds before .backward() -- reading it is free
    (no extra forward, no extra RNG draw) and does not change anything about the gradient this
    function returns, which is why this is an additive signature change, not a new computation.

    D-C (Phase 0.9, human decision; SPEC_REVISIONS.md R-P09-2, AMBIGUOUS-27): main.tex L1017-1018
    prescribes class-weighted cross-entropy for *model training*; it says nothing about the loss
    whose gradient enters Eq.(7). Both readings are implemented and both are run; neither is
    asserted to be correct by this code.
      class_weighted : same n/(C n_c) weights as training -> the Eq.(6) label draw c ~ h_i is
                       (approximately) cancelled again inside the gradient.
      uniform        : unweighted CE -> the histogram signal of Eq.(6) survives to the gradient.
    """
    from .model import set_flat
    set_flat(model, w_g)
    model.zero_grad(set_to_none=True)
    xb = torch.as_tensor(X, device=device)
    yb = torch.as_tensor(y, device=device)
    if weighting == 'class_weighted':
        cnt = torch.bincount(yb, minlength=C).float()
        wt = torch.where(cnt > 0, len(y) / (C * cnt.clamp(min=1)), torch.zeros_like(cnt))
    elif weighting == 'uniform':
        wt = None
    else:
        raise ValueError('probe_loss_weighting=%r' % (weighting,))
    loss = torch.nn.functional.cross_entropy(model(xb), yb, weight=wt)
    loss.backward()
    g = torch.cat([p.grad.detach().reshape(-1) for p in model.parameters()])
    loss_val = float(loss.detach().cpu())
    model.zero_grad(set_to_none=True)
    return g, loss_val


def probe_loss_only(model, w, X, y, C, device, weighting='class_weighted'):
    """L_PROBE_LOSS_PREREG.md T2/T3: Q(w) at an ARBITRARY weight vector `w`, forward-only (no
    backward -- unlike probe_grad, no gradient is needed by either T2 or T3), evaluated on the
    (X, y) probe the caller already drew.  Pure read: builds no autograd graph (torch.no_grad),
    consumes no RNG, and does not call model.zero_grad (nothing was accumulated into .grad).

    Side effect: like probe_grad, this calls set_flat(model, w) and so OVERWRITES the model's
    parameters in place.  The caller is responsible for restoring whatever weights the model
    held before this call (T2/T3 call sites in engine.py restore to self.w immediately after).
    """
    from .model import set_flat
    set_flat(model, w)
    with torch.no_grad():
        xb = torch.as_tensor(X, device=device)
        yb = torch.as_tensor(y, device=device)
        if weighting == 'class_weighted':
            cnt = torch.bincount(yb, minlength=C).float()
            wt = torch.where(cnt > 0, len(y) / (C * cnt.clamp(min=1)), torch.zeros_like(cnt))
        elif weighting == 'uniform':
            wt = None
        else:
            raise ValueError('probe_loss_weighting=%r' % (weighting,))
        loss = torch.nn.functional.cross_entropy(model(xb), yb, weight=wt)
    return float(loss.detach().cpu())


def kappa_threshold_quantile(hist, alpha_fp, med, mad, min_n=50, floor=None):
    """v2 rule (V2_FINDINGS F-9).  Eq.(15) gives the symbol `k` but never a value, and
    `med - k*MAD` is a dispersion statistic with no false-positive budget, so Phase-2's FPR
    floats uncalibrated.  Phase-1 already owns the device the paper needs here: Eq.(5) cuts
    the reference population at Q_{1-alpha_fp} from above.  The mirror cuts the observed
    kappa history at Q_{alpha_fp} from BELOW.  This introduces NO new free parameter -- it
    reuses the paper's own alpha_fp -- and it is causal: `hist` holds only kappa observed in
    the retention window BEFORE this aggregation, exactly as H^(t) does for Phase-1.

    `floor` (None = off) reinstates the published max{kappa_min, .} clamp, which keeps
    Theorem 2's descent condition reachable at the cost of the FPR budget; see
    CALIBRATION_PREREG.md appendix A. R2 (AUDIT_V3.md F-1 / REMEDIATION_PLAN.md, 2026-09-12):
    `floor=kappa_min` (engine.py's `p2_rule == 'quantile_floor'`) is now the CANONICAL wiring --
    `floor=None` (`p2_rule == 'quantile'`) let kappa_thr go negative in 99.99% of aggregations,
    which silently disables the paper's `kappa_min=0` constant (Eq.(8) is `max{kappa_min, .}`,
    never negative). `floor=None` remains selectable for audit contrast, not as the default.

    Returns (thr, med, mad).  Falls back to no rejection until the history is large enough to
    place an alpha_fp quantile at all (min_n); with alpha_fp = 0.02 that needs >= 50 samples.
    """
    if len(hist) < int(min_n):
        return float('-inf'), med, mad
    h = np.sort(np.asarray(hist, dtype=np.float64))
    q = float(h[int(float(alpha_fp) * len(h))])
    return (q if floor is None else max(float(floor), q)), med, mad
