"""Timing validation and post-fill notional limits for the shared stock account."""
from dataclasses import dataclass, field

from .contract.manifest import PHASES, Timing
from .contract.timing import Decision, Moment, check, same_bar_paths


def rank_before_fill(rank, fill):
    if PHASES.index(rank) >= PHASES.index(fill):
        raise ValueError(f'ranking read at {rank} cannot order fills at {fill}')


def prior_close_row(panel, day):
    if day <= 0:
        raise ValueError('ranking requires a completed prior session')
    row = panel[day - 1].view()
    row.flags.writeable = False
    return row


@dataclass
class ExecutionAudit:
    timing: Timing
    decisions: list[Decision] = field(default_factory=list, init=False)
    path_unknown: list[tuple[str, int]] = field(default_factory=list, init=False)

    def start(self):
        self.decisions.clear()
        self.path_unknown.clear()
        if problems := self.timing.problems():
            raise ValueError('; '.join(problems))

    def entry(self, code, day, phase, *, previous_close=False):
        scope = self.timing
        if scope.paths:
            scope = next((candidate for candidate in scope.paths if candidate.fill == phase), None)
            if scope is None:
                raise ValueError(f'No timing declared for {phase} entry')
        rank_before_fill('prior_close' if previous_close else scope.rank_inputs, phase)
        self.record(code, 'open', day, phase,
                    'close' if previous_close else 'prior_close' if phase != 'close' else scope.signal_inputs,
                    known_day=day - 1 if previous_close else None)

    def record(self, code, action, day, phase, known, *, known_day=None):
        signal = Moment(day if known_day is None else known_day, known)
        fill = Moment(day, phase)
        proxy = 'preclose' if signal == fill and phase == 'close' and self.timing.uses_preclose else ''
        self.decisions.append(Decision(code, action, signal, signal, fill, proxy))

    def stop(self, code, day, entry, phase, conservative_close):
        if same_bar_paths(entry, phase, [day]) or (day == entry and conservative_close):
            self.path_unknown.append((code, day))

    def validate(self):
        if violations := check(self.decisions):
            raise ValueError(f'Non-causal executions: {violations[:5]} ({len(violations)} total)')


def notional_room(weight, equity, held, cost):
    """Maximum extra notional when buying costs reduce the equity denominator."""
    return (weight * equity - held) / (1 + weight * cost)
