"""Build the PU1 previous-close inputs from the frozen selection panel."""
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import resource

import numpy as np

from studies.martin_luk.flow.rounds.PF0 import features as pf0
from studies.martin_luk.flow.rounds.PT1.samples import Q, load_panel, read_segments, write

JOBS = Path('/root/replication-jobs')
OUT = JOBS / 'pu1'
NAMES = ('adr20_pct', 'dollar_vol20_M', 'ext_ema9_adr', 'macd_hist_pct',
         'adx14', 'days_since_10pct_gap', *pf0.STAGES)
TECHNICAL = NAMES[:-len(pf0.STAGES)]
FOLDS = ('pooled', '2024', '2025')
LEGACY = ('adr20_pct', 'dollar_vol20_M', 'ext_ema9_adr', 'days_since_10pct_gap')


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def selection(days):
    first = days.index('2024-01-02')
    middle = days.index('2025-01-02')
    return {'pooled': slice(first, len(days)), '2024': slice(first, middle),
            '2025': slice(middle, len(days))}


def frozen():
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    snap, panel, codes = load_panel()
    days = snap['calendar']
    columns = {code: j for j, code in enumerate(codes)}
    legs = read_segments(snap, panel, columns)
    rows, ledger_sha = pf0.r036_benchmark.ledger()
    reference = read(JOBS / 'pf0/separability.json')
    assert ledger_sha == reference['ledger_sha256']
    known = sorted({g['code'] for g in legs.values()} | {
        code for r in rows if r['side'] == 'long' and (code := pf0.match(r['ticker'], columns))})
    active = defaultdict(set)
    for leg in legs.values():
        for d in range(leg['first'], (leg['first'] + leg['peak']) // 2 + 1):
            active[d].add(leg['code'])
    for row in rows:
        if row['side'] == 'long' and row['entry_date']:
            code = pf0.match(row['ticker'], columns)
            if code:
                active[days.index(row['entry_date'])].add(code)
    meta = dict(days=days, codes=codes, legs=legs, known=known,
                targets={str(d): sorted(v) for d, v in sorted(active.items())},
                panel_sha256=reference['input_sha256'], ledger_sha256=ledger_sha,
                index_hashes=reference['index_hashes'], orc1_sha256=Q.sha(JOBS / 'orc1/results.json'))
    assert len(days[selection(days)['pooled']]) == 502 and len(codes) == 3433
    return panel, meta


def technical(bars, qqq):
    si = pf0.si
    c, h, l = (np.asarray(bars[k], dtype=float) for k in ('c', 'h', 'l'))
    pc = si.lag(c)
    atr = si.rma(np.fmax(h - l, np.fmax(abs(h - pc), abs(l - pc))), 14)
    dh, dl = h - si.lag(h), si.lag(l) - l
    observed = np.isfinite(dh + dl)
    plus, minus = (100 * si.divide(si.rma(np.where(observed, np.where((a > b) & (a > 0), a, 0), np.nan), 14), atr)
                   for a, b in ((dh, dl), (dl, dh)))
    dx = 100 * si.divide(abs(plus - minus), plus + minus)
    dx[(plus == 0) & (minus == 0)] = 0
    macd = si.ema(c, 12) - si.ema(c, 26)
    result = si.per_stock(bars, qqq, names=LEGACY)
    result.update(adx14=si.rma(dx, 14), macd_hist_pct=100 * si.divide(macd - si.ema(macd, 9), c),
                  stock_stage=pf0.states(pf0.stage(c, h, l)[0]))
    return {name: np.where(np.isfinite(c) & np.isfinite(values), values, np.nan)
            for name, values in result.items()}


def context(benchmarks):
    etfs = np.column_stack([benchmarks[k]['close'] for k in pf0.ETF])
    etf_states = np.stack([pf0.states(pf0.stage(**benchmarks[k])[0]) for k in pf0.ETF])
    market = pf0.states(np.mean([pf0.stage(**benchmarks[k])[0] for k in ('QQQ', 'SPY')], axis=0))
    return etfs, etf_states, market


def build():
    pf0.dn.resources(OUT)
    panel, meta = frozen()
    days, codes = meta['days'], meta['codes']
    period = selection(days)['pooled']
    start = period.start
    benchmarks = {k: pf0.etf_bars(path, days) for k, path in pf0.INDEX_FILES.items()}
    assert {k: hashlib.sha256(np.stack(tuple(v.values())).tobytes()).hexdigest()
            for k, v in benchmarks.items()} == meta['index_hashes']
    etfs, etf_states, market = context(benchmarks)
    qqq = benchmarks['QQQ']['close'][:-1]
    shape = (len(days) - start, len(codes))
    pending = OUT / 'features.tmp'
    matrix = np.lib.format.open_memmap(pending, 'w+', np.float32, (*shape, len(NAMES)))
    old = read(JOBS / 'ad1/probabilities.json')
    old_grid = JOBS / 'ad1/logits.npy'
    assert (old['data'], old['rows_sha256'], old['columns_sha256'], old['logits_sha256']) == (
        meta['panel_sha256'], Q.digest(days), Q.digest(codes), Q.sha(old_grid))
    grid = np.load(old_grid, mmap_mode='r')[0, period]
    with np.errstate(all='ignore'):
        amount = pf0.rolling(panel['t'], 20, 'mean')
        eligible = np.stack([pf0.eligible(panel, d - 1, amount) for d in range(start, len(days))])
    del amount
    np.testing.assert_array_equal(eligible, np.isfinite(grid))
    assert eligible.sum() == 999421
    del grid
    checked = []
    audit = {codes.index(leg['code']): leg['first'] for leg in meta['legs'].values()}
    features = (*TECHNICAL, 'stock_stage')
    for j, code in enumerate(codes):
        bars = {k: v[:-1, j] for k, v in panel.items()}
        with np.errstate(all='ignore'):
            values = technical(bars, qqq)
            for name in features:
                matrix[:, j, NAMES.index(name)] = values[name][start - 1:]
            if j in audit:
                d = audit[j]
                short = {k: v[:d] for k, v in bars.items()} | {'days': days[:d]}
                exact = pf0.stock_values(short, qqq[:d])
                for name in features:
                    np.testing.assert_allclose(values[name][d - 1], exact[name][-1], rtol=1e-6,
                                               atol=1e-8, equal_nan=True, err_msg=f'{code} {name}')
                check_context = context({k: {name: v[:d] for name, v in b.items()}
                                         for k, b in benchmarks.items()})
                check_etf = pf0.etf_stage(panel['c'][:d, j:j + 1], *check_context[:2], d - 1)[0]
                np.testing.assert_allclose(check_etf, pf0.etf_stage(
                    panel['c'][:, j:j + 1], etfs, etf_states, d - 1)[0], equal_nan=True)
                np.testing.assert_allclose(check_context[2][-1], market[d - 1], equal_nan=True)
                checked.append(dict(code=code, day=days[d], prior=days[d - 1]))
        if j % 512 == 0:
            print(f'previous-close columns {j}/{len(codes)}', flush=True)
    for i, d in enumerate(range(start, len(days))):
        matrix[i, :, NAMES.index('market_stage')] = market[d - 1]
        matrix[i, :, NAMES.index('etf_stage')], _ = pf0.etf_stage(panel['c'], etfs, etf_states, d - 1)
    matrix.flush()
    del matrix
    pending.replace(OUT / 'features.npy')
    np.save(OUT / 'eligible.npy', eligible, allow_pickle=False)
    meta.update(feature_names=NAMES, prefix_checks=checked, ad1_logits_sha256=old['logits_sha256'],
                features_sha256=Q.sha(OUT / 'features.npy'),
                rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024)
    write(OUT / 'inputs.json', meta)
    print(f'{int(eligible.sum())} eligible stock-days, {len(checked)} prefix audits, RSS {meta["rss_mib"]:.1f} MiB',
          flush=True)


if __name__ == '__main__':
    build()
