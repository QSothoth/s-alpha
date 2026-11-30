"""RG1 limits and PF0 peer stages evaluated on completed daily bars."""
from dataclasses import replace

import numpy as np

from studies.martin_luk.flow.rounds.E2E2.gate import Gate as IndexGate
from studies.martin_luk.flow.rounds.PF0 import features as pf0
from studies.trader_replication.standard_indicators import ema

ARMS = ('G-2', 'G-3', 'G-3s')
BASE = 'QO1'
COLORS = ('red', 'yellow', 'green')


def breadth(close):
    above = np.zeros(len(close), dtype=int)
    valid = np.zeros(len(close), dtype=int)
    for series in close.T:
        above += series > ema(series, 50)
        valid += np.isfinite(series) & (series > 0)
    return np.divide(above, valid, out=np.full(len(close), np.nan), where=valid > 0)


def color(index_below, participation):
    if index_below == 2 and participation < .40:
        return 'red'
    if index_below == 0 and participation >= .60:
        return 'green'
    return 'yellow'


def limits(arm, light, count, gross):
    if arm == BASE or light == 'green':
        return count, gross
    if light == 'red':
        return 0, gross / 2
    return (count if arm == 'G-3s' else count // 2), gross / 2


def peer_tags(close, columns, etfs, states, previous):
    window = slice(previous - 60, previous + 1)
    assert previous >= 60 and len(etfs[window]) == 61
    return pf0.etf_stage(close[window, columns], etfs[window], states[:, window], 60)


def market_rows(days, close, below, dates):
    participation = breadth(close)
    for d in dates:
        p = d - 1
        flags = [int(series[p]) for series in below.values()]
        width = float(participation[p])
        assert np.isfinite(width)
        yield d, dict(day=days[d], cutoff=days[p], index_below=sum(flags), breadth=width,
                      light=color(sum(flags), width))


def peer_book(days, close, book, etf_bars):
    benchmark = [etf_bars(pf0.INDEX_FILES[name], days) for name in pf0.ETF]
    etfs = np.column_stack([row['close'] for row in benchmark])
    states = np.stack([pf0.states(pf0.stage(**row)[0]) for row in benchmark])
    tags = {}
    for d, orders in book.items():
        columns = list(orders)
        phases, peers = peer_tags(close, columns, etfs, states, d - 1)
        tags[d] = {j: (pf0.ETF[peer], int(phase))
                   for j, peer, phase in zip(columns, peers, phases, strict=True) if peer >= 0}
    return tags


class Gate(IndexGate):
    def __init__(self, arm, days, below, market):
        super().__init__('R-idx', days, below)
        self.variant = arm
        self.market = market

    def start(self, d, trades, rules):
        base = super().start(d, trades, rules)
        data = self.market[d]
        trace = self.trace[d]
        assert data['cutoff'] == trace['cutoff'] and data['index_below'] == trace['index_below']
        count, gross = limits(self.variant, data['light'], base.max_new_all, base.max_gross)
        trace.update(**data, max_new=count, max_gross=gross,
                     tight=count < rules.max_new_all or gross < rules.max_gross)
        return replace(base, max_new_long=count, max_new_all=count, max_gross=gross)
