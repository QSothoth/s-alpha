"""The registered E8-c capacity and underwater probe variants."""

from math import isfinite
from unittest.mock import patch

from studies.martin_luk.flow.rounds.E2E2 import gate
from studies.martin_luk.flow.rounds.E2E5 import execution
from studies.martin_luk.flow.rounds.E2E8.policy import ScaledPolicy

BASE = 'E8-c'
RULES = {BASE: (15, 5, None), 'H-a': (8, 4, 3), 'H-b': (8, 4, 2), 'H-c': (6, 4, 3)}
EXIT = 'underwater_probe'


def due(age, target, proved, close, cost):
    return age == target and not proved and isfinite(close) and 0 < close <= cost


class Budget(gate.Gate):
    def __init__(self, days, below, arm):
        super().__init__('R-idx', days, below)
        self.slots, self.entries, _ = RULES[arm]


class Policy(ScaledPolicy):
    def __init__(self, context, flags, level, arm):
        super().__init__(context, flags, level)
        self.target = RULES[arm][2]

    def binding(self, simulate, panel, features):
        manage = execution.manager(panel, features, None, self)

        def manage_probe(position, day):
            result = manage(position, day)
            if result is None and due(day-position.d0+1, self.target, position.ema_stop_confirmed,
                                      float(panel['close'][day, position.j]), position.avg or position.fill):
                return EXIT, 1.
            return result

        def run(market, *args, **kwargs):
            return simulate(dict(market, e2e1_manage=manage_probe, e2e5_policy=self), *args, **kwargs)

        return run


def replay_functions():
    adapt = gate.adapt

    def with_budget(function, changes, **bindings):
        if function is execution.ea.orders:
            changes = [*changes, ('15-len(positions)', 'gate.slots-len(positions)')]
        elif function is execution.ea.run_case:
            changes = [*changes, ('max_open=15, max_new_long=5, max_new_all=5',
                                  'max_open=gate.slots, max_new_long=gate.entries, max_new_all=gate.entries')]
        return adapt(function, changes, **bindings)

    with patch.object(gate, 'transform', execution.transform), patch.object(gate, 'adapt', with_budget):
        return gate.replay_functions()
