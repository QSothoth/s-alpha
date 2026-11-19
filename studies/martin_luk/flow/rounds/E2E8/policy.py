"""E2E5 management with account thresholds scaled by nominal leverage."""

from studies.martin_luk.flow.rounds.E2E1 import run as ea
from studies.martin_luk.flow.rounds.E2E5.execution import Policy
from studies.martin_luk.flow.rounds.E2E5.signals import Drawdown


class ScaledDrawdown(Drawdown):
    def __init__(self, days, level):
        super().__init__(days)
        scale = float(level[1:]) / 2.8
        self.drawdown = .15 * scale
        self.trailing = .50 * scale

    def close(self, curve):
        fixed, drawdown, trailing = super().close(curve)
        if self.drawdown == .15:
            return fixed, drawdown, trailing
        reference = self.references[len(curve)-1]
        active = (trailing is not None and curve[-1] <= (1-self.drawdown)*self.peak
                  and curve[-2] >= (1+self.trailing)*curve[reference])
        return bool(active), drawdown, trailing


class ScaledPolicy(Policy):
    def __init__(self, context, flags, level):
        super().__init__('T-D', context, flags)
        days = context['days'][context['di'][ea.PERIOD[0]]:]
        self.defence = ScaledDrawdown(days, level)
