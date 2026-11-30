"""Add the registered confirmation choice to the pinned T15n engine."""
from dataclasses import replace
import inspect
import linecache
from unittest.mock import patch

from studies.martin_luk.flow.rounds.KN2 import run as kn2
from studies.trader_replication import system


def substitute(source, old, new):
    assert source.count(old) == 1, old
    return source.replace(old, new)


def gated_engine(pinned_sha):
    size = kn2.r05.entry_engine

    def size_candidate(arm):
        if arm != 'T15n':
            return size(arm)
        lines, first = inspect.getsourcelines(system.simulate)
        source = '\n' * (first - 1) + ''.join(lines)
        source = substitute(source, '    daily_proofs = []',
                            '    daily_proofs = []\n    preference_paths = {}')
        source = substitute(source, 'for q, signal_day, ema_floor, frozen_stop in sorted(',
                            'for q, signal_day, ema_floor, frozen_stop, fast in sorted(')
        source = substitute(source, '                status, plan = daily_proof_plan(q, price, equity, gross_open(d), ema_floor, rules,',
                            '                policy = replace(daily_proof, targets=(.30,), r_multiples=()) if fast else daily_proof\n'
                            '                status, plan = daily_proof_plan(q, price, equity, gross_open(d), ema_floor, rules,')
        source = substitute(source, '                                               daily_proof, frozen_stop, trace=detail)',
                            '                                               policy, frozen_stop, trace=detail)')
        original = """            if stage > len(daily_proof.targets):
                status = 'stages_complete'
            elif not c[d, j] >= threshold:
                status = 'confirmation_r'
            elif not c[d, j] > ema[proof_ema][d, j]:
                status = 'confirmation_ema'
"""
        gated = """            ident = (q.j, q.d0)
            first_green = stage == 1 and ident not in preference_paths and c[d, j] > q.fill
            if first_green:
                code, day = str(px['codes'][j]), str(dates[d])
                decision = px['ad1_gate'](day, code)
                preference_paths[ident] = decision['allowed']
                if track is not None:
                    track.setdefault('ad1_decisions', []).append(
                        dict(decision, code=code, entry=str(dates[q.d0]), day=day))
            fast = preference_paths.get(ident, False)
            if fast:
                threshold = q.fill
            if (fast and not first_green) or stage > len(daily_proof.targets):
                status = 'stages_complete'
            elif not fast and not c[d, j] >= threshold:
                status = 'confirmation_r'
            elif not fast and not c[d, j] > ema[proof_ema][d, j]:
                status = 'confirmation_ema'
"""
        source = substitute(source, original, gated)
        source = substitute(source, 'daily_proofs.append((q, d, ema_floor, frozen_stop))',
                            'daily_proofs.append((q, d, ema_floor, frozen_stop, fast))')
        filename = f'{system.simulate.__code__.co_filename}:AD1'
        linecache.cache[filename] = (len(source), None, source.splitlines(keepends=True), filename)
        namespace = {}
        exec(compile(source, filename, 'exec'), vars(system), namespace)
        with patch.object(system, 'simulate', namespace['simulate']):
            return size(arm)

    with patch.object(kn2.r05, 'entry_engine', size_candidate):
        return kn2.engines(pinned_sha)['T15n']


def proof_audit(original, fast_keys):
    """Keep the existing independent risk/exit audit for both confirmation paths."""
    source = inspect.getsource(original)
    source = substitute(source, "                    near(e['target'], proof['targets'][stage])",
                        "                    fast = (t['code'], t['entry'], e['proof_day']) in fast_keys\n"
                        "                    near(e['target'], .30 if fast else proof['targets'][stage])")
    source = substitute(source, '                assert close >= fill + multiple * width and close > selected',
                        "                if (t['code'], t['entry'], day) in fast_keys:\n"
                        '                    assert stage == 0 and close > fill\n'
                        '                else:\n'
                        '                    assert close >= fill + multiple * width and close > selected')
    scope = dict(original.__globals__, fast_keys=fast_keys)
    exec(compile(source, __file__, 'exec'), scope)
    return scope[original.__name__]
