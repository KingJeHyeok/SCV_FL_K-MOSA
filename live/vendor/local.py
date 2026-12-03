"""Selected SCV-FL training routines from revision 09d4e0d. See LIVE_FIDELITY.md."""
import torch
from . import model


def local_train(self, c, Xt=None, yt=None):
    """G4D_PREREG_20261030.md §1.1: `Xt`/`yt` default to the client's static (legacy)
    tensors (`c.Xt`/`c.yt`) when omitted -- the ONLY call site before this unit
    (`self.local_train(c)`, on_summary) is therefore byte-identical, every pre-existing
    call reads exactly the same two tensors it always did. The dynamic-data call site
    (same method, added below) passes the dispatch-fixed version's tensors explicitly.
    `n` is now derived from `Xt.shape[0]` rather than the separately-stored `c.n`, which is
    always equal to it in the legacy (static) path (c.n = len(idx) at the SAME shard
    `c.Xt` was built from) -- so this substitution changes nothing for enabled=False, and
    lets a versioned shard (whose row count can differ, e.g. under D-prior resampling)
    drive its own batch size correctly instead of silently reusing the v0 shard's count."""
    Xt = c.Xt if Xt is None else Xt
    yt = c.yt if yt is None else yt
    model.set_flat(self.net, self.w)
    lp = self.local
    opt = torch.optim.SGD(self.net.parameters(), lr=float(lp['lr']),
                          momentum=float(lp['momentum']))
    n = Xt.shape[0]
    cnt = torch.bincount(yt, minlength=self.C).float()
    wt = torch.where(cnt > 0, n / (self.C * cnt.clamp(min=1)), torch.zeros_like(cnt))
    bs = int(lp['batch_size'])
    g = torch.Generator(device='cpu'); g.manual_seed(int(self.rng.integers(0, 2 ** 31 - 1)))
    # F-3 (Phase 0.8): Alg.1 L587-589 reads
    #   for e = 0 to E-1:  sample mini-batch B subset D_i;  w <- w - eta grad F(w; B)
    # so `e` indexes MINI-BATCH STEPS, not epochs. One step = one mini-batch sampled
    # uniformly without replacement from D_i. SPEC 12/AMBIGUOUS-01 already adopted
    # "E = local steps"; the code (and placeholders.yaml) said epochs. See
    # SPEC_REVISIONS.md R-P08-3. The value of E is unchanged.
    for _ in range(int(lp['local_steps'])):
        if n <= bs:
            b = torch.arange(n, device=self.device)
        else:
            b = torch.randperm(n, generator=g)[:bs].to(self.device)
        opt.zero_grad(set_to_none=True)
        loss = torch.nn.functional.cross_entropy(self.net(Xt[b]), yt[b], weight=wt)
        loss.backward()
        opt.step()
    return model.get_flat(self.net).clone()
