"""Isolate each DK4 relaxation to its existing DK2-a order path."""
from dataclasses import dataclass
from functools import partial
from unittest.mock import patch

from studies.martin_luk.flow.rounds.DK2.orders import Orders as DK2Orders
from studies.martin_luk.flow.rounds.DN1 import run as dn


@dataclass(frozen=True)
class Policy:
    width_adr: float = 1.
    pending_fraction: float = .5


BASE = 'DK4-0'
POLICIES = {BASE: Policy(), 'DK4-a': Policy(width_adr=2.), 'DK4-b': Policy(pending_fraction=1.)}


class Orders(DK2Orders):
    def __init__(self, *args, policy, **kwargs):
        super().__init__(*args, **kwargs)
        self.policy = policy

    def morning(self, d, orders, positions, trades):
        if self.policy.pending_fraction == .5:
            return super().morning(d, orders, positions, trades)
        with patch.dict(self.gate.t, pending_fraction=self.policy.pending_fraction):
            return super().morning(d, orders, positions, trades)

    def close(self, d, orders, positions, trades):
        if self.policy.width_adr == 1.:
            return super().close(d, orders, positions, trades)
        with patch.object(dn, 'long_order', partial(dn.long_order, structure_adr_mult=self.policy.width_adr)):
            return super().close(d, orders, positions, trades)
