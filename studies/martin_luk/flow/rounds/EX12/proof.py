"""Load the EX12 confirmation condition in the existing C1 simulator only for this replay."""
import inspect

from studies.trader_replication import system


def proof_engine(require_ema):
    lines, first = inspect.getsourcelines(system.simulate)
    source = '\n' * (first - 1) + ''.join(lines)
    original = '''            if stage > len(daily_proof.targets):
                status = 'stages_complete'
            elif not c[d, j] >= threshold:
                status = 'confirmation_r'
            elif not c[d, j] > ema[proof_ema][d, j]:
                status = 'confirmation_ema'
            else:
                atr = daily_atr(h, l, c, d, j)
'''
    replacement = '''            threshold = q.fill
            if q.add_signal_day >= 0:
                status = 'stages_complete'
            elif not c[d, j] > threshold:
                status = 'confirmation_price'
            elif require_ema and not c[d, j] > ema[proof_ema][d, j]:
                status = 'confirmation_ema'
            else:
                q.add_signal_day = d
                atr = daily_atr(h, l, c, d, j)
'''
    assert source.count(original) == 1
    namespace = {**vars(system), 'require_ema': require_ema}
    exec(compile(source.replace(original, replacement), system.__file__, 'exec'), namespace)
    return namespace['simulate']
