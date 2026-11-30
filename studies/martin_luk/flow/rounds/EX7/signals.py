"""Previous-close measurements and a final long-order admission filter."""
from pathlib import Path

import numpy as np

from studies.martin_luk.flow.rounds.PF0 import features as pf0
from studies.trader_replication import standard_indicators as si

OUT = Path('/root/replication-jobs/ex7')
RETRY = 'daily_signal_open_retry'
STAGES = ('qqq_stage', 'spy_stage', 'market_stage', 'etf_stage', 'stock_stage')
CONTINUOUS = ('ema50_atr', 'ema200_atr', 'high20_age')
HIGHS = ('new_high20', 'new_high50')
NAMES = (*STAGES, *CONTINUOUS, *HIGHS)


def stock_features(close, high, low):
    close, high, low = (np.asarray(a, dtype=float) for a in (close, high, low))
    previous = si.lag(close)
    tr = np.fmax(high - low, np.fmax(abs(high - previous), abs(low - previous)))
    atr = si.rma(tr, 14)
    result = {}
    for n in (50, 200):
        enough = si.roll(close, n)
        result[f'ema{n}_atr'] = np.where(np.isfinite(enough), si.divide(close - si.ema(close, n), atr), np.nan)
    for n in (20, 50):
        prior_high = si.roll(si.lag(high), n, 'max')
        result[f'new_high{n}'] = np.where(np.isfinite(close + prior_high), close >= prior_high, np.nan)
    prior_high20 = si.roll(si.lag(high), 20, 'max')
    result['high20_age'] = np.where(np.isfinite(close + prior_high20),
                                     si.age(high >= prior_high20), np.nan)
    return result


class Measurements:
    def __init__(self, days, benchmark):
        self.days = days
        self.benchmark = benchmark
        scores = [pf0.stage(**benchmark[key])[0] for key in ('QQQ', 'SPY')]
        self.market = dict(zip(STAGES[:3], (pf0.states(v) for v in (*scores, np.mean(scores, axis=0))),
                               strict=True))
        self.etfs = np.column_stack([benchmark[k]['close'] for k in pf0.ETF])
        self.etf_states = np.stack([pf0.states(pf0.stage(**benchmark[k])[0]) for k in pf0.ETF])

    def stock(self, close, high, low):
        result = stock_features(close, high, low)
        result['stock_stage'] = pf0.states(pf0.stage(close, high, low)[0])
        return result

    def sector(self, close, prior):
        return pf0.etf_stage(close, self.etfs, self.etf_states, prior)


def admission_filter(resolve, panel, allows, blocked):
    """Apply permissions after resolving orders without changing their priority."""
    def filtered(d, orders, positions, trades):
        result = []
        for order in resolve(d, orders, positions, trades):
            _, j, side, _, _, kind = order[:6]
            code = str(panel['codes'][j])
            if side < 0 or d < 1 or allows(d - 1, code, kind):
                result.append(order)
            else:
                blocked.append(dict(day=str(panel['days'][d]), cutoff=str(panel['days'][d - 1]),
                                    code=code, kind=kind))
        return result
    return filtered
