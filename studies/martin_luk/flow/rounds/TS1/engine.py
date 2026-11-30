"""Apply the TS1 trial state only to the pinned G1 simulator."""

from dataclasses import dataclass
import inspect
import linecache
from math import isfinite
from types import FunctionType
from unittest.mock import patch

from studies.martin_luk.flow.rounds.AD1.engine import substitute
from studies.martin_luk.flow.rounds.KN2 import run as kn2
from studies.trader_replication import system

ARMS = ('G1', 'TS-a', 'TS-b', 'TS-c')
NARROW = ('TS-a', 'TS-b')
WINDOW = 5
ADR_STAGES = (.5, 1.5)


@dataclass
class Trial:
    low: float | None
    adr: float | None
    proof: int | None = None
    progress: int | None = None
    narrow: int | None = None
    timeout: int | None = None


def price_or_none(value):
    value = float(value)
    return value if isfinite(value) and value > 0 else None


def instrument(simulate):
    lines, first = inspect.getsourcelines(simulate)
    source = '\n' * (first - 1) + ''.join(lines)
    source = substitute(source, '    daily_proofs = []', '''    daily_proofs = []
    ts_arm = px['ts1_arm']
    ts_adr = px['ts1_adr']
    ts_trials = track['ts1_trials'] = {}
    ts_t5_waiting = {}
    assert daily_long == 'ema' and daily_proof.targets == (.15, .30)
    assert daily_proof.second_stage_ema == 'e9' and not next_open and not preopen

    def ts_trial(q):
        key = (q.j, q.d0)
        if key not in ts_trials:
            low = price_or_none(l[q.d0, q.j])
            adr = price_or_none(ts_adr[q.d0 - 1, q.j]) if q.d0 else None
            ts_trials[key] = Trial(low, q.fill * adr / 100 if adr is not None else None)
        return ts_trials[key]
''')
    source = substitute(source, "            risk = q.size0 * (q.risk_unit or abs(q.fill - q.stop0))",
                        """            if q.side > 0:
                ts_trial(q)
            risk = q.size0 * (q.risk_unit or abs(q.fill - q.stop0))""")
    source = substitute(source, '        for j, price in day_stops:',
                        """        for j, price in day_stops:
            if ts_arm in NARROW and pos[j].side > 0:
                continue""")
    source = substitute(source, '            threshold = q.fill + multiple*(q.fill-q.stop0)',
                        '''            trial = ts_trial(q)
            threshold = q.fill + multiple*(q.fill-q.stop0)
            if ts_arm == 'TS-b' and stage <= len(ADR_STAGES):
                threshold = q.fill + ADR_STAGES[stage-1]*trial.adr if trial.adr is not None else np.inf''')
    source = substitute(source, """            else:
                atr = daily_atr(h, l, c, d, j)
                status = 'missing_atr'""", """            else:
                if trial.proof is None:
                    trial.proof = d
                atr = daily_atr(h, l, c, d, j)
                status = 'missing_atr'""")
    source = substitute(source, '                confirmed = c[d, j] < active',
                        '''                trial = ts_trial(q)
                trial_stop = ts_arm in NARROW and trial.proof is None
                if trial_stop and trial.low is not None:
                    active = trial.low
                confirmed = c[d, j] < active
                if confirmed and trial_stop and trial.low is not None:
                    trial.narrow = d''')
    source = substitute(source, '        if daily_proofs:\n            fill_daily_proofs(d)',
                        '''        for key, (victim, signal) in list(ts_t5_waiting.items()):
            trial = ts_trials[key]
            if pos.get(victim.j) is not victim or trial.proof is not None:
                del ts_t5_waiting[key]
            elif price_or_none(o[d, victim.j]) is not None:
                close_part(victim, victim.size, float(o[d, victim.j]), d,
                           'trial_rotation', 'open', 'close', signal)
                del ts_t5_waiting[key]
        if daily_proofs:
            fill_daily_proofs(d)''')
    source = substitute(source, '        curve.append(cash + value(d))', '''        for q in pos.values():
            if q.side < 0:
                continue
            trial = ts_trial(q)
            age = session[d] - session[q.d0]
            if (age < WINDOW and trial.progress is None and trial.adr is not None
                    and c[d, q.j] > q.fill + ADR_STAGES[0]*trial.adr):
                trial.progress = d
            if (ts_arm == 'G1' or age < WINDOW-1 or trial.proof is not None or q.trail_pending):
                continue
            if ts_arm == 'TS-c':
                ts_t5_waiting.setdefault((q.j, q.d0), (q, d))
                if trial.timeout is None:
                    trial.timeout = d
            elif trial.progress is None:
                trial.timeout = d
                q.time_pending = q.trail_pending = True
                q.trail_signal_day = d
        curve.append(cash + value(d))''')
    filename = f'{simulate.__code__.co_filename}:TS1'
    linecache.cache[filename] = (len(source), None, source.splitlines(keepends=True), filename)
    namespace = {}
    exec(compile(source, filename, 'exec'), dict(vars(system), Trial=Trial, price_or_none=price_or_none,
         WINDOW=WINDOW, ADR_STAGES=ADR_STAGES, NARROW=NARROW), namespace)
    return namespace['simulate']


def engine(pinned):
    size = kn2.r05.entry_engine

    def transform(arm):
        if arm != 'T15n':
            return size(arm)
        changed = instrument(system.simulate)
        with patch.object(system, 'simulate', changed):
            sized = size(arm)
        # KN2 recompiles against the system namespace rather than the source function's.
        rebound = FunctionType(sized.__code__, changed.__globals__, sized.__name__, sized.__defaults__)
        rebound.__kwdefaults__ = sized.__kwdefaults__
        return rebound

    with patch.object(kn2.r05, 'entry_engine', transform):
        return kn2.engines(pinned)['T15n']

