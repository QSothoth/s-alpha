"""Score saved historical accounts; never replay a strategy or read market prices."""
import gzip
import hashlib
import json
import math
from pathlib import Path
from statistics import mean

from studies.trader_replication.rflow import profile, rounds, runner, scoring, versions


ROOT = Path(__file__).resolve().parents[2]
FLOW = ROOT/'studies/martin_luk/flow'
OLD = ROOT/'studies/martin_luk/workflow'


def read(path):
    with (gzip.open(path, 'rt', encoding='utf-8') if path.suffix == '.gz'
          else path.open(encoding='utf-8')) as stream:
        return json.load(stream)


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def saved_ledger(trade_path, curve_path, cfg, pins):
    """Derive peak-eve shares and selection-cutoff behaviour from saved trades."""
    for path in (trade_path, curve_path):
        name = str(path.relative_to(ROOT))
        if pins.get(name) != sha(path):
            raise ValueError('saved account is not pinned: '+name)
    trades, curve = read(trade_path), read(curve_path)
    legs_path = ROOT/cfg['legs']['path']
    if sha(legs_path) != cfg['legs']['sha256']:
        raise ValueError('frozen segment SHA mismatch')
    legs = read(legs_path)['legs']
    calendar = curve['days']
    date_index = {day: index for index, day in enumerate(calendar)}
    cutoff = max(map(str, cfg['selection_years']))+'-12-31'
    annual, previous = {}, 1.
    for year in map(str, cfg['selection_years']):
        selected = [t for t in trades if t['entry'].startswith(year)]
        closed = [t for t in selected if t['why'] != 'end' and t['exit'] <= cutoff]
        wins = [t['ret'] for t in closed if t['ret'] > 0]
        losses = [t['ret'] for t in closed if t['ret'] <= 0]
        rows = [leg for leg in legs if leg['first_date'].startswith(year)]
        held = 0
        for leg in rows:
            peak = leg['key'].rsplit(':', 1)[-1]
            index = date_index.get(peak)
            if index is None or index == 0:
                raise ValueError('saved curve does not cover the frozen peak: '+leg['key'])
            eve = calendar[index-1]
            shares = sum(event['shares']*(1 if event['action'] in ('entry', 'add') else -1)
                         for trade in selected if trade['side'] > 0 and trade['code'] == leg['code']
                         for event in trade['executions'] if event['time'] <= eve and event['action'] != 'end')
            # Trades in a different entry year can still be held at a segment's peak.
            shares += sum(event['shares']*(1 if event['action'] in ('entry', 'add') else -1)
                          for trade in trades if not trade['entry'].startswith(year) and trade['side'] > 0
                          and trade['code'] == leg['code']
                          for event in trade['executions'] if event['time'] <= eve and event['action'] != 'end')
            held += shares > 1e-10
        if not selected or any(t['side'] not in (-1, 1) for t in selected):
            raise ValueError('saved trade sides missing: '+str(trade_path)+' '+year)
        equity = [value for day, value in zip(calendar, curve['equity']) if day.startswith(year)]
        if not equity:
            raise ValueError('saved curve misses year: '+year)
        annual[year] = {'return': equity[-1]/previous-1, 'peak_held': held, 'segments': len(rows),
                        'win': len(wins)/len(closed) if closed else None,
                        'payoff': mean(wins)/-mean(losses) if wins and losses and mean(losses) < 0 else None,
                        'trades': len(selected), 'closed': len(closed),
                        'short_share': sum(t['side'] == -1 for t in selected)/len(selected) if selected else None}
        previous = equity[-1]
    return {'annual': annual}, {str(p.relative_to(ROOT)): sha(p) for p in (trade_path, curve_path, legs_path)}


def saved_account(folder, cfg, pins):
    summary_path = folder/'summary.json'
    trade_path = next(folder/name for name in ('trades.json.gz', 'trades.json') if (folder/name).exists())
    curve_path = next(folder/name for name in ('curve.json.gz', 'curve.json') if (folder/name).exists())
    summary = read(summary_path)
    if summary['rules']['max_gross'] != cfg['capital']['profiles'][cfg['capital']['acceptance_profile']]['initial']:
        raise ValueError('saved account uses a different capital profile')
    result, evidence = saved_ledger(trade_path, curve_path, cfg, pins)
    for year, row in result['annual'].items():
        recorded = summary['holding_coverage']['annual'][year]
        if (row['segments'] != recorded['n'] or
                recorded.get('peak_held') is not None and row['peak_held'] != recorded['peak_held'] or
                row['trades'] != summary['annual'][year]['n'] or
                not math.isclose(row['return'], summary['annual'][year]['ret'], rel_tol=1e-12, abs_tol=1e-12)):
            raise ValueError('saved account summary differs: '+str(folder)+' '+year)
    evidence[str(summary_path.relative_to(ROOT))] = sha(summary_path)
    return result, evidence


def build():
    cfg = profile.load(FLOW)
    state = rounds.state(FLOW)
    pinned = {item['path']: item['sha256'] for item in cfg['datasets']['artifacts']}
    by_name = {row['version']: row for row in state['versions']}
    ledger = {row['version']: row for row in read(OLD/'versions.json')}
    for name in ('v0', 'v1', 'v2'):
        if by_name[name]['scorecard'] != ledger[name]['scorecard']:
            raise ValueError('event version differs from the historical ledger: '+name)
    candidates = {}
    for label, version in (('P4/X3_UNION', 'v0'), ('E15/C062', 'v1'), ('WF05/J3', 'v2')):
        record = versions.account(by_name[version], cfg, FLOW)
        candidates[label] = {'match': scoring.match_score(record, cfg), 'source': 'versions.json '+version}
    sources = {}
    for label, relative in (
            ('P4/X1_OPEN', 'p4_work/accounts/X1_OPEN'),
            ('P5/S1_NOBLOCK', 'p5_work/accounts/S1_NOBLOCK'),
            ('P5/S2_CLOSESTOP', 'p5_work/accounts/S2_CLOSESTOP'),
            ('P5/S3_BOTH', 'p5_work/accounts/S3_BOTH')):
        record, evidence = saved_account(ROOT/'studies/martin_luk/reports'/relative, cfg, pinned)
        candidates[label] = {'match': scoring.match_score(record, cfg), 'source': relative}
        sources.update(evidence)
    base = ROOT/'studies/martin_luk/reports'
    accounts = (
        ('M3/M3B', base/'m3_work/validation/continuous/trades.json',
         base/'m3_work/validation/continuous/curve.json'),
        ('E10/K2', base/'e15_work/full/K2_2024_trades.json', base/'e15_work/full/K2_2024_curve.json'),
    )
    m3_rules = base/'m3_work/validation/continuous/rules.json'
    if (pinned.get(str(m3_rules.relative_to(ROOT))) != sha(m3_rules) or
            read(m3_rules)['max_gross'] != cfg['capital']['profiles'][cfg['capital']['acceptance_profile']]['initial']):
        raise ValueError('M3B capital rules differ from the pinned acceptance profile')
    sources[str(m3_rules.relative_to(ROOT))] = sha(m3_rules)
    for label, trade_path, curve_path in accounts:
        record, evidence = saved_ledger(trade_path, curve_path, cfg, pinned)
        candidates[label] = {'match': scoring.match_score(record, cfg),
                             'source': str(trade_path.relative_to(ROOT))}
        sources.update(evidence)
    attempts = [json.loads(line) for line in (OLD/'attempts.jsonl').read_text(encoding='utf-8').splitlines() if line]
    selected = {'P4': 'P4/X3_UNION', 'P5': 'P5/S3_BOTH', 'E10': 'E10/K2', 'E15': 'E15/C062',
                'M3': 'M3/M3B', 'WF05': 'WF05/J3'}
    history = {row['id']: {'match_score': candidates[selected[row['id']]]['match']['score'],
                            'candidate': selected[row['id']]} if row['id'] in selected
               else {'match_score': None, 'candidate': None} for row in attempts}
    if len(history) != len(attempts):
        raise ValueError('duplicate attempt identifiers')
    return {'attempts_sha256': sha(OLD/'attempts.jsonl'), 'versions_sha256': sha(OLD/'versions.json'),
            'sources': sources, 'rounds': history, 'candidates': candidates}


def rehearsal():
    cfg = profile.load(FLOW)
    state = rounds.state(FLOW)
    by_name = {row['version']: row for row in state['versions']}
    reference = versions.account(by_name['v1'], cfg, FLOW)
    candidates = {}
    for name in ('J1', 'J2', 'J3'):
        path = OLD/'rounds/WF05/work'/(name+'.json')
        saved = read(path)
        annual = {}
        for year in map(str, cfg['selection_years']):
            row = saved['annual'][year]['common']
            trades = [trade for trade in saved['record']['trades'] if trade['entry'].startswith(year)]
            if len(trades) != row['account']['n'] or any(t['side'] not in (-1, 1) for t in trades):
                raise ValueError('candidate trade evidence differs: '+name+' '+year)
            full = by_name['v2']['scorecard'][cfg['capital']['acceptance_profile']][year]['segments']
            annual[year] = {'return': row['return'], 'peak_held': row['peak_held'], 'segments': full,
                            'win': row['account']['win'], 'payoff': row['account']['payoff'],
                            'trades': row['account']['n'], 'closed': row['account']['closed'],
                            'short_share': sum(t['side'] == -1 for t in trades)/len(trades),
                            'peak_pending': full-row['segments']}
        if name == 'J3':
            complete = versions.account(by_name['v2'], cfg, FLOW)
            decision = scoring.accept_by_score(complete, reference, cfg,
                        g1=runner.g1_passed(state['g1']['v2']['checks']))
            bounds = None
        else:
            low, high = deepcopy_annual(annual), deepcopy_annual(annual)
            for year in annual:
                high[year]['peak_held'] += high[year]['peak_pending']
                annual[year]['peak_held'] = None if annual[year]['peak_pending'] else annual[year]['peak_held']
            decision = scoring.accept_by_score({'annual': annual}, reference, cfg)
            bounds = [scoring.accept_by_score({'annual': values}, reference, cfg)['candidate']['score']
                      for values in (low, high)]
        candidates[name] = {'source': str(path.relative_to(ROOT)), 'sha256': sha(path),
                            'selection_evidence': annual, 'decision': decision, 'score_bounds': bounds}
    return {'reference': 'v1', 'candidates': candidates,
            'note': 'J1/J2 lack completed cross-year segments and independent G1; bounds are not scores.'}


def deepcopy_annual(annual):
    return {year: dict(row) for year, row in annual.items()}


def main():
    output = build()
    profile.write(FLOW/'history_scores.json', output)
    profile.write(FLOW/'replays/WF05_SCORE.json', rehearsal())
    print(f"{len(output['rounds'])} rounds, {len(output['candidates'])} saved candidates")


if __name__ == '__main__':
    main()
