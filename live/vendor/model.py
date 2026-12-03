"""Selected SCV-FL training routines from revision 09d4e0d. See LIVE_FIDELITY.md."""
import torch
from torch import nn


class MLP(nn.Module):
    def __init__(self, n_features, n_classes, h1=64, h2=32, activation='relu',
                 ln_before_activation=True):
        super().__init__()
        act = {'relu': nn.ReLU, 'gelu': nn.GELU, 'tanh': nn.Tanh}[activation]
        l1, l2 = nn.Linear(n_features, h1, bias=True), nn.Linear(h1, h2, bias=True)
        n1, n2 = nn.LayerNorm(h1, elementwise_affine=True), nn.LayerNorm(h2, elementwise_affine=True)
        out = nn.Linear(h2, n_classes, bias=True)
        if ln_before_activation:
            self.net = nn.Sequential(l1, n1, act(), l2, n2, act(), out)
        else:
            self.net = nn.Sequential(l1, act(), n1, l2, act(), n2, out)

    def forward(self, x):
        return self.net(x)


def get_flat(m):
    return torch.cat([p.detach().reshape(-1) for p in m.parameters()])


def set_flat(m, v):
    i = 0
    with torch.no_grad():
        for p in m.parameters():
            n = p.numel()
            p.copy_(v[i:i + n].view_as(p))
            i += n
    assert i == v.numel()
