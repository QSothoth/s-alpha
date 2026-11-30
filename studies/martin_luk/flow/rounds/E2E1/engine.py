"""Use the shared cash ledger with a round-local completed-close management policy."""

import inspect
from math import isfinite

from studies.martin_luk.flow.rounds.AD1.engine import substitute
from studies.trader_replication import system


def engine():
    source = inspect.getsource(system.simulate)
    source = substitute(source, '    closing_sales, closing_adds, closing_entries = [], [], []',
                        '''    closing_sales, closing_adds, closing_entries = [], [], []
    manage = px['e2e1_manage']
    assert daily_long == 'ema' and daily_proof and not next_open
    assert not rules.trims and not rules.probe_hard_mult''')
    source = substitute(source, '        if next_open:\n            waiting, closing_sales = closing_sales, []',
                        '        if closing_sales:\n            waiting, closing_sales = closing_sales, []')
    source = substitute(source, '                    frozen_stop = float(max(q.stop, q.avg or q.fill, ema_floor)) if daily_proof.freeze_stop else None',
                        '                    frozen_stop = float(q.stop0)')
    source = substitute(source, '            if native_long:\n                line = float(ema',
                        '''            if native_long:
                if not any(sale[0] is q for sale in closing_sales) and np.isfinite(c[d, j]) and c[d, j] > 0:
                    decision = manage(q, d)
                    if decision is None:
                        try_adds(q, d)
                    else:
                        reason, fraction = decision
                        closing_sales.append((q, q.size*fraction, reason, d))
                continue
            if native_long:
                line = float(ema''')
    # Numpy scalar prices can otherwise downcast cash and quantities on booking.
    source = substitute(source, 'return float(c[k, j]) if rules.proof_stop else c[k, j]', 'return float(c[k, j])')
    source = substitute(source, 'if rules.proof_stop:\n            x = float(x)', 'x = float(x)')
    source = substitute(source, 'if rules.proof_stop:\n            price = float(price)\n        size = min',
                        'price = float(price)\n        size = min')
    source = substitute(source, "elif not c[d, j] >= threshold:", "elif float(c[d, j]) < threshold:")
    namespace = {}
    exec(compile(source, f'{system.__file__}:E2E1', 'exec'), vars(system), namespace)
    return namespace['simulate']


def manager(panel, features, trace):
    close, high, e9, e21 = (panel[key] for key in ('close', 'high', 'e9', 'e21'))

    def manage(position, d):
        j = position.j
        price, fast, slow = map(float, (close[d, j], e9[d, j], e21[d, j]))
        distance = position.fill - position.stop0
        gain = (price - position.fill) / distance
        position.daily_exit_ema21 |= gain >= 2
        position.ema_stop_confirmed |= gain >= 1 and price > fast
        line = slow if position.daily_exit_ema21 else fast
        reason, fraction = None, 1.
        if price < position.stop0:
            reason = 'signal_low'
        elif price < line:
            reason = 'ema21' if position.daily_exit_ema21 else 'ema9'
        elif d - position.d0 >= 5 and not position.ema_stop_confirmed and price <= position.fill:
            reason = 'stale'
        elif gain >= 3:
            if (not position.sig2_trimmed and panel['volume'][d, j] >= 3*features.v20[d-1, j]
                    and high[d, j] > features.high20[d-1, j] and features.cloc[d, j] <= .4):
                position.sig2_trimmed = True
                reason, fraction = 'climax_trim', .15
            elif not position.sig_trimmed and price >= fast*(1 + 3*features.adr[d, j]):
                position.sig_trimmed = True
                reason, fraction = 'extension_trim', .15
        if trace is not None:
            trace.append(dict(d=d, j=j, entry=position.d0, r=gain, line=line if isfinite(line) else None,
                              exit=reason, proof=bool(position.ema_stop_confirmed),
                              ema21=bool(position.daily_exit_ema21)))
        if reason is not None:
            return reason, fraction

    return manage
