"""Replay the registered systems on bounded sources for the Batch 2 checkpoint."""
from contextlib import ExitStack, contextmanager
import argparse
import csv
import hashlib
import io
import json
from pathlib import Path
from unittest.mock import patch

import numpy as np

from studies import trader_data as TD
from studies.trader_replication import compare, ledger, panels, runner, systems


END = '2025-12-31'
WINDOW = ('2024-01-02', END)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=float).encode()).hexdigest()


def dated_rows(path, field):
    """Decode rows of the local CSV exports only after filtering the date field."""
    with path.open('rb') as stream:
        header = next(csv.reader([stream.readline().decode()]))
        at = header.index(field)
        for raw in stream:
            columns = raw.split(b',', at + 1)
            if len(columns) > at and b'0001-01-01' <= columns[at][:10] <= END.encode():
                yield dict(zip(header, next(csv.reader([raw.decode()]))))


def exact_trades(path):
    if path.parent.parent.name == 'martin_luk':
        from studies.martin_luk.flow.r036_benchmark import ledger as selection_ledger
        rows, _ = selection_ledger()
    else:
        rows = dated_rows(path, 'entry_date')
    return [ledger.Trade(row['id'], row['ticker'].strip().upper(), row['side'], row['entry_date'], row['window_lo'],
                         row['window_hi'], row['precision'], row['setup'], row['trigger'], None, '', None, '', '')
            for row in rows if row['precision'] == 'exact' and WINDOW[0] <= row['entry_date'] <= END]


@contextmanager
def selection_market(market):
    ds = TD.FolderDataset(panels.DATASET, market, end=END)
    source = ds.panel()
    assert max(source['days']) == END

    def load(name, upto=None, mode=None):
        if name != market or TD.resolve_mode(mode) != 'frozen' or (upto is not None and upto > END):
            raise ValueError(f'Outside {market} selection panel: {name}, {upto}, {mode}')
        if upto is None:
            return dict(source)
        cut = int(np.searchsorted(source['days'], upto, side='right'))
        return {key: value[:cut] if key in (*TD.panel.FIELDS, 'days') else value for key, value in source.items()}

    def dataset(name, mode=None, version=None, provider=None):
        if name != market or TD.resolve_mode(mode) != 'frozen':
            raise ValueError(f'Outside selection dataset: {name}, {mode}')
        return ds

    def pin():
        return {'tag': panels.TAG, 'markets': {market: source['digest']}}

    with patch.object(panels, 'WINDOW', WINDOW), patch.object(panels, 'load', load), \
            patch.object(TD, 'dataset', dataset), patch.object(panels, 'pinned', pin), \
            patch.object(ledger, 'load', exact_trades):
        yield source['digest']


@contextmanager
def ie47_inputs(system):
    from studies.martin_luk import ie47_e1 as ie

    hashes = json.loads((system.study.reports / 'e1_selection.json').read_text())['sources']
    qqq_key = 'data/martin-luk-benchmarks-v1/US.QQQ.csv'
    qqq = {row['time_key'][:10]: float(row['close']) for row in dated_rows(ie.SP.ROOT / qqq_key, 'time_key')}
    sha = ie.SP.sha

    def benchmark(code, days, mode):
        assert code == 'US.QQQ' and mode == 'frozen'
        return np.array([qqq.get(day, np.nan) for day in days]), {qqq_key: hashes[qqq_key]}

    def source_sha(path):
        if path.is_relative_to(ie.SP.OPTIONS):
            return hashes[path.relative_to(ie.SP.ROOT).as_posix()]
        return sha(path)

    with patch.object(ie.SP, 'benchmark', benchmark), patch.object(ie.SP, 'sha', source_sha):
        yield


@contextmanager
def holguin_inputs():
    from studies.alfredo_holguin import replicate as holguin

    def names_ledger(path, **kwargs):
        assert path.name == 'trades_holguin.csv'
        records = iter(dated_rows(path, 'date_entered'))
        first = next(records)
        stream = io.StringIO()
        writer = csv.DictWriter(stream, fieldnames=first)
        writer.writeheader()
        writer.writerow(first)
        writer.writerows(records)
        stream.seek(0)
        return stream

    def earnings(codes):
        seen = {}
        for row in dated_rows(holguin.P.DATA / 'earnings.csv', 'earnings_date'):
            if row['security'] in codes:
                seen.setdefault(row['security'], set()).add((row['earnings_date'][:10], row['pub_type']))
        return {code: sorted(events) for code, events in seen.items()}

    with patch.object(holguin, 'open', names_ledger, create=True), patch.object(holguin.P, 'earnings', earnings), \
            patch.object(holguin.P, 'LIVE', holguin.P.DATA / '.batch2-no-live-overlay'):
        yield


def compare_row(system, market):
    result = compare.one(system.id, system.study, system.config, market, system.label)
    run = result.pop('run')
    yearly = result['by_year']
    return dict(sha256=digest(result), by_year=yearly, trades=result['trades'], maxdd=result['maxdd'],
                total=result['total'], gate={key: row['ok'] for key, row in result['gate'].items()
                                             if isinstance(row, dict)}, config_sha256=run['config_digest'])


def board_row(system, market, previous_rank=False, next_open=False, check_timing=False):
    from studies.alfredo_holguin.replicate import Holguin
    from studies.trader_replication import system as engine

    captured = {}
    target = Holguin if system.id == 'alfredo_holguin' else engine
    original = target.simulate

    def simulate(*args, **kwargs):
        if previous_rank:
            study, cfg, *span = args
            assert cfg['priority'] == 'yield'
            args = (study, {**cfg, 'priority': 'iv30'}, *span)
        if next_open and target is engine:
            kwargs['next_open'] = True
        if check_timing:
            from studies.trader_replication.contract import Timing
            from studies.trader_replication.execution import ExecutionAudit
            timing = ExecutionAudit(Timing(**systems.CLOSE))
            kwargs['execution_audit'] = timing
        curve, dates, trades = original(*args, **kwargs)
        if check_timing:
            from studies.trader_replication.contract.timing import check
            assert not check(timing.decisions)
            captured['timing'] = dict(decisions=len(timing.decisions), path_unknown=len(timing.path_unknown),
                                      proxy=sum(d.proxy == 'preclose' for d in timing.decisions))
        if target is engine and check_timing:
            rules = args[2]
            captured['costs'] = systems.stock_costs(rules.buy_cost, rules.sell_cost, rules.margin_rate, rules.borrow_rate)
        captured['by_year'] = runner.years_until(curve, dates, END)
        captured['account_sha256'] = digest((curve.tolist(), dates.tolist(), trades))
        return curve, dates, trades

    with patch.object(target, 'simulate', simulate):
        result = runner.run(system, market, 'frozen', days=500)
    for key in ('check', 'forward'):
        result.pop(key)
    return dict(sha256=digest(result), **captured, **result['account'])


@contextmanager
def previous_rvol(system):
    from studies.trader_screens.screens import lag

    base = system.study.base
    original = base.priority

    def priority(arrays, config):
        assert config['priority'] == 'rvol'
        return lag(original(arrays, config))

    with patch.object(base, 'priority', priority):
        yield


def main():
    import os
    import shutil

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--markets', nargs='+', choices=('us', 'hk'), default=('us', 'hk'))
    parser.add_argument('--system', nargs='+')
    parser.add_argument('--prior-rank', action='store_true', help='probe Dan Zanger or Holguin without editing their registration')
    parser.add_argument('--next-open', action='store_true')
    parser.add_argument('--check-timing', action='store_true')
    args = parser.parse_args()
    if os.environ.get('RFLOW_SELECTION_ONLY') != '1':
        parser.error('RFLOW_SELECTION_ONLY=1 is mandatory')
    if args.prior_rank and (not args.system or set(args.system) - {'dan_zanger', 'alfredo_holguin'}):
        parser.error('--prior-rank requires --system dan_zanger and/or alfredo_holguin')
    if args.check_timing and args.system != ['martin_luk']:
        parser.error('--check-timing currently supports R74 + S7')
    registered = systems.all_(versions=True)
    styles = systems.new_styles()
    with args.output.open('x', encoding='utf-8') as out:
        for market in args.markets:
            with selection_market(market) as panel_digest:
                for system in registered + styles:
                    if market not in system.markets or (args.system and system.id not in args.system):
                        continue
                    if shutil.disk_usage(args.output.parent).free < 2 * 1024**3:
                        raise RuntimeError('Disk below 2 GiB; stop')
                    print(f'{market}: {system.id}', flush=True)
                    with ExitStack() as scopes:
                        if system.id == 'martin_luk_ie47':
                            scopes.enter_context(ie47_inputs(system))
                        elif system.id == 'alfredo_holguin':
                            scopes.enter_context(holguin_inputs())
                        elif args.prior_rank:
                            scopes.enter_context(previous_rvol(system))
                        row = (compare_row(system, market)
                               if system in registered and not args.next_open and not args.check_timing else
                               board_row(system, market, previous_rank=args.prior_rank,
                                         next_open=args.next_open, check_timing=args.check_timing))
                    out.write(json.dumps(dict(system=system.id, market=market, panel_sha256=panel_digest,
                                               **row), sort_keys=True, default=float) + '\n')
                    out.flush()


if __name__ == '__main__':
    main()
