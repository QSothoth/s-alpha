"""Martin-specific frozen comparisons for the replication workflow."""
import hashlib
import json
from studies.martin_luk.workflow import adapter as D, frozen_cache as F
from studies.trader_replication import funnel, mainleg, regime


def fingerprint_paths(cfg):
    return [D.HOME/name for name in ('notes/RULES_CN.md', 'rflow_evaluator.py', 'wf03_trading.py',
                                     'wf03_engine.py', 'wf05_joint.py', 'wf05_engine.py')]


def validate_plan(plan, cfg):
    from studies.martin_luk import rflow_evaluator

    return rflow_evaluator.validate_plan(plan, cfg)


def frozen(cfg, line, version):
    pinned = {k: v for k, v in cfg['datasets'].items() if k != 'approved_by_user'}
    encoded = json.dumps(pinned, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    if hashlib.sha256(encoded).hexdigest() != F.identity()[1]:
        raise ValueError('dataset lock differs from the frozen cache identity')
    return F.load(line, version)


def prepare(state, cfg, work, phase):
    """Materialize only the requested period from pinned, already-computed inputs."""
    import numpy as np

    components = state['components']
    selection = frozen(cfg, 'selection', components['selection']['version'])['inputs.json']
    regime_cache = frozen(cfg, 'regime', components['regime']['version'])['states.json']
    trading = frozen(cfg, 'trading', components['trading']['version'])
    merge = frozen(cfg, 'merge', components['merge']['version'])
    calendar = selection['calendar']
    if regime_cache['calendar'] != calendar or trading['inputs.json']['calendar'] != calendar:
        raise ValueError('frozen input calendars differ')
    if phase == 'selection':
        end = max(map(str, cfg['selection_years']))+'-12-31'
    elif phase == 'holdout':
        year = str(cfg['holdout']['year'])
        days = [day for day in calendar if day.startswith(year)]
        if not days:
            raise ValueError('frozen calendar does not cover the holdout')
        end = days[-1]
    else:
        raise ValueError('unknown evaluation phase')
    stop = sum(day <= end for day in calendar)
    source = D.REPORTS/'e1_work/selection.npz'
    name = str(source.relative_to(D.ROOT))
    pins = {item['path']: item['sha256'] for item in cfg['datasets']['artifacts']}
    if name not in pins or D.sha(source) != pins[name]:
        raise ValueError('selection pool source is not pinned by the dataset lock')
    with np.load(source) as data:
        counts = np.bincount(data['row_t'], minlength=stop)[:stop].tolist()
    def clipped(items):
        return {key: value for key, value in items.items() if int(key) < stop-1}
    snapshot = {'end': end, 'calendar': calendar[:stop], 'counts': counts,
                'picks': clipped(selection['source_picks']),
                'upstream_order': clipped(selection['upstream_order']),
                'states': regime_cache['label'][:stop],
                'combined': clipped(trading['inputs.json']['combined']),
                'bench_prices': {kind: {code: {index: price for index, price in values.items()
                                               if int(index) < stop}
                                        for code, values in groups.items()}
                                 for kind, groups in trading['prices.json'].items()},
                'trading_rules': trading['account.json']['rules'],
                'merge_rules': merge['account.json']['rules'],
                'source_sha256': pins[name]}
    path = work/f'{phase}-inputs.json'
    with path.open('x', encoding='utf-8') as stream:
        json.dump(snapshot, stream, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        stream.write('\n')
    return path


def trading_reference(state, cfg):
    import numpy as np

    components = state['components']
    version = components['trading']['version']
    files = frozen(cfg, 'trading', version)
    inputs, account = files['inputs.json'], files['account.json']
    years = list(map(str, cfg['selection_years']))
    if inputs['selection_version'] != components['selection']['version'] or years != inputs['selection_years']:
        raise ValueError('frozen trading cache has a different selection or cutoff')
    states = frozen(cfg, 'regime', components['regime']['version'])['states.json']
    calendar, legs = inputs['calendar'], inputs['legs']
    if states['calendar'] != calendar:
        raise ValueError('frozen cache calendars differ')
    A = F.array_inputs(calendar, legs, files['prices.json'])
    manifest = D.read(F.FROZEN/'trading'/version/'manifest.json')
    record, rules = account['record'], F.bench_rules(manifest, account['rules'])
    coverage = funnel.holding_coverage(A, record, rules, legs)
    index = {day: i for i, day in enumerate(calendar)}
    assigned = []
    for trade in record['trades']:
        leg = mainleg.leg_at(trade['code'], index[trade['entry']], legs, trade['fill']) if trade['side'] > 0 else None
        assigned.append(dict(trade, leg=leg['key'] if leg else None,
                             anchor_year=calendar[leg['first']][:4] if leg else None))
    end = inputs['selection_end']
    training = [trade for trade in assigned if trade['exit'] <= end]
    for trade in sorted((trade for trade in assigned if trade['entry'] <= end < trade['exit']),
                        key=lambda trade: trade['entry']):
        cash, shares = 0., 0.
        for event in trade['executions']:
            if event['time'] > end:
                break
            quantity, price = event['shares'], event['price']
            if event['action'] in ('entry', 'add'):
                shares += quantity
                cash -= quantity*price*(1+rules.buy_cost)
            else:
                shares -= quantity
                cash += quantity*price*(1-rules.sell_cost)
        cash += shares*inputs['selection_end_marks'][trade['code']]*(1-rules.sell_cost)
        training.append(dict(trade, why='end', pnl=cash))
    annual = {}
    for year in years:
        part = [row for row in coverage if row['year'] == year]
        annual[year] = dict(peak_held=sum(row['peak_held'] is True and row['peak_eve'] <= end for row in part),
            peak_unknown=sum(row['peak_eve'] > end for row in part), by_state={
                name: dict(n=sum(row['year'] == year and states['label'][leg['first']] == name
                                 for leg, row in zip(legs, coverage)),
                    peak_held=sum(row['year'] == year and states['label'][leg['first']] == name and
                                  row['peak_held'] is True and row['peak_eve'] <= end
                                  for leg, row in zip(legs, coverage)),
                    peak_unknown=sum(row['year'] == year and states['label'][leg['first']] == name and
                                     row['peak_eve'] > end for leg, row in zip(legs, coverage)))
                for name in regime.NAMES})
    his = [trade for trade in training if trade['anchor_year'] in years and trade['why'] != 'end']
    selection = dict(his_mean_r=float(np.mean([trade['r'] for trade in his])) if his else None,
        control_pnl=sum(trade['pnl'] for trade in training if trade['leg'] is None),
        behaviour_within=sum(funnel.behaviour_gap(
            funnel.trade_stats([trade for trade in training if trade['entry'].startswith(year)]),
            cfg['behaviour_card'][year], cfg['hard_lines']['behaviour_tolerance'])['within'] for year in years))
    return D.clean(dict(annual=annual, selection=selection))


def reference(state, cfg, line):
    if line == 'regime':
        return None
    components = state['components']
    years = list(map(str, cfg['selection_years']))
    if line == 'selection':
        old = D.read(D.FLOW/'state.json')['components']
        if any(components[name]['version'] != old[name]['version'] for name in ('selection', 'regime')):
            raise ValueError('selection cache has no compatible score')
        frozen(cfg, 'selection', components['selection']['version'])
        result = F.selection_score()
        return {'annual': {year: result['annual'][year] for year in years}}
    if line == 'trading':
        return trading_reference(state, cfg)
    measured = frozen(cfg, 'merge', components['merge']['version'])['funnel.json']
    end = max(years)+'-12-31'
    rows = [row for row in measured['per_leg'] if row['year'] in years and row['coverage']['peak_eve'] <= end]
    weights = [row['coverage']['peak_weight'] for row in rows if row['coverage']['peak_held'] is True]
    import numpy as np
    return {'annual': {year: {
                'peak_held': sum(row['year'] == year and row['coverage']['peak_held'] is True for row in rows),
                'return': measured['annual'][year]['account']['return']} for year in years},
            'selection': {'behaviour_within': sum(funnel.behaviour_gap(
                measured['annual'][year]['account'], cfg['behaviour_card'][year],
                cfg['hard_lines']['behaviour_tolerance'])['within'] for year in years),
                          'peak_weight_median': float(np.median(weights)) if weights else None},
            'uses_bar_turnover_selection': False}
