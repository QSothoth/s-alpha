"""v5 twins on the shared stock engine that have no preference fit of their own (Wave B: Evan Medeiros, Dan Zanger,
Emanuela Elias' stock proxy, Sean Ryan's audit): the selection replay, the once-only 2026 review after the
configuration is frozen, the engineering gate and the same-panel causal prefix.  twin_kit's measures, without the
fit and the ticket funnel these traders have no ledger for.

A study keeps its spec in studies/<id>/reports/v5_chosen.json:

    {"trader", "chosen_config", "legacy_id" (the registered version it replaces) or "legacy": [report, key],
     "study": "replicate" (the module that has STUDY), "variants": {name: configuration}, "selection", "rounds"}

    PY="nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 /opt/opend-us-options/.venv/bin/python -B"
    $PY -m studies.trader_replication.twin_review select <id>       # the panel ends with the selection
    $PY -m studies.trader_replication.twin_review final <id> frozen|live|prefix      # in this order, once
    $PY -m studies.trader_replication.twin_review refresh <id> frozen|live|prefix    # the same spec, no new look
    $PY -m studies.trader_replication.twin_review audit <id>
    $PY -m studies.trader_replication.twin_review exposure <id>      # the ceiling at every single fill (no new look)

Every panel is read with update=False (nothing fetched) and one at a time.
"""
from __future__ import annotations

import json
import sys

import numpy as np

from . import system as Y, systems as SY, twin_kit as K

HOLDOUT = '2026-01-02'
LIVE_START = '2026-10-19'
DRAWS = 50
FILL_EPS = 1e-9             # float noise on a gross ratio: the only allowance at a fill
KEEP = ('total', 'by_year', 'maxdd', 'trades', 'per_year', 'win', 'payoff', 'avg_win', 'avg_loss', 'days_win',
        'days_loss', 'pnl_top10', 'stop_width', 'entry_weight', 'open_mean', 'candidates_day')


def study(trader, sp):
    st = SY.load_study(trader, sp.get('study', 'replicate'))
    wrap_flag = sp.get('wrap')
    if wrap_flag is None:
        try:
            wrap_flag = SY.get(trader).wrap
        except KeyError:
            wrap_flag = bool(sp.get('chosen_config', {}).get('short'))
    if wrap_flag:
        from .shorts import wrap
        return wrap(st)
    return st


def legacy(trader, sp):
    """(study, configuration) of the version this one replaces or is compared with."""
    if sp.get('legacy_id'):
        return K.legacy(sp)
    if isinstance(sp.get('legacy'), str):
        return K.legacy(dict(sp, legacy_id=sp['legacy']))
    report, key = sp['legacy']
    st = study(trader, dict(sp, study=sp.get('legacy_study', sp.get('study', 'replicate'))))
    return st, st.config(report, key)


def at_1x(cfg):
    """The L1 diagnostic control: 1.0x gross, no winner margin."""
    ro = dict(cfg['rule_opts'], max_gross=1.0)
    if 'winner_only_leverage' in ro:
        ro['winner_only_leverage'] = False
    return dict(cfg, rule_opts=ro)


def write(path, value):
    path.write_text(json.dumps(value, indent=1, default=float, ensure_ascii=False) + '\n', encoding='utf-8')


def pool_check(A, run):
    """twin_kit.pool_check; a study without kind pools draws every kind from the pool it returns."""
    if A.get('kind_pools'):
        return K.pool_check(A, run)
    kinds = {e[5] for lst in run['entries'] for e in lst}
    return K.pool_check(dict(A, kind_pools=dict.fromkeys(kinds, run['pool']), v5={}), run)


def replay(st, cfg, mode, upto=None, draws=0):
    """One configuration on a panel of its own, 2024-01-02 to the panel's last day."""
    A = K.panel('us', mode, upto)
    end = str(A['days'][-1])
    if upto and end > upto:
        raise AssertionError('the panel reaches past its cut')
    track = {}
    run = K.replay(st, cfg, A, K.START, end, track)
    m = K.metrics(A, run, K.START, end)
    days = [t['days'] for t in run['trades'] if t['why'] != 'end']
    gross = np.asarray(track['gross'], float)
    cap = run['rules'].max_gross
    row = dict(metrics=dict({k: m[k] for k in KEEP}, days_mean=float(np.mean(days)) if days else None,
                            days_max=max(days) if days else None),
               years={y: K.year_row(m, run['trades'], f'{y}-01-01', min(f'{y}-12-31', end), y)
                      for y in sorted(m['by_year'])},
               sides=K.by_side(run['trades']), exposure=K.exposure(track, run['dates'], cap, K.START, end),
               gross_by_year=K.gross_by_year(track, run['dates']), gross_ceiling=K.gross_ceiling(gross, cap),
               pools=pool_check(A, run))
    if draws:
        ema = st.ema_inputs(A, run['pool'], run['rules'])
        px = st.px(A)
        K.release(A)
        row['placebo'] = dict(Y.placebo_rank(px, ema, run['rules'], run['entries'], K.START, end, run['pool'],
                                             draws=draws, seed=1), draws=draws)
        del ema, px
    info = dict(last_day=end, data=A['digest'])
    del run, A
    K.release()
    return info, row


def show(trader, where, name, row):
    m, x = row['metrics'], row['exposure']
    print(trader, where, name, f"total {m['total']:+.3f}", {y: round(v, 3) for y, v in m['by_year'].items()},
          f"dd {m['maxdd']:.3f} n {m['trades']} /yr {m['per_year']} win {m['win']} payoff {m['payoff']}",
          f"avg {m['avg_win']} / {m['avg_loss']} days {m['days_mean']} open {m['open_mean']}",
          f"gross {x.get('median')} / {x.get('p90')} / {x.get('max')} zero {x.get('zero_days_frac')}",
          f">1x {x.get('above_1x_frac')} over {row['gross_ceiling']['days_above']}",
          'placebo', row.get('placebo'), 'pools', row['pools']['ok'], f'rss {K.rss_mib():.0f}MiB', flush=True)


def candidates(trader, sp):
    st = study(trader, sp)
    named = sp.get('variants') or {'v5': sp['chosen_config']}
    return {name: (st, cfg) for name, cfg in named.items()}


def select(trader):
    sp = K.spec(trader)
    end = sp['selection'][1]
    out = dict(end=end)
    for name, (st, cfg) in {'legacy': legacy(trader, sp), **candidates(trader, sp)}.items():
        _, row = replay(st, cfg, 'frozen', end, 0 if name == 'legacy' else DRAWS)
        out[name] = dict(row, config_digest=K.digest(cfg))
        show(trader, 'select', name, row)
    path = study(trader, sp).reports / 'v5_selection.json'
    write(path, out)
    return out


def reviewed(sp):
    """The configurations the 2026 review runs: the chosen one, every era, the replaced version, the L1 control."""
    out = {'v5': (study(sp['trader'], sp), sp['chosen_config'])}
    for name, cfg in sp.get('eras', {}).items():
        out[name] = (study(sp['trader'], sp), cfg)
    out['legacy'] = legacy(sp['trader'], sp)
    out['L1'] = (out['v5'][0], at_1x(sp['chosen_config']))
    return out


def final(trader, stage, record=True):
    sp = K.spec(trader)
    cfg = sp['chosen_config']
    cdig = K.digest(cfg)
    st = study(trader, sp)
    registered = None
    if sp.get('registered', True):
        from . import systems as SY
        registered = SY.get(trader)
        if K.digest(registered.config) != cdig:
            raise AssertionError('systems.py does not run v5_chosen.json')
    reports_dir = st.reports
    pdig, pinfo = K.pref_meta(reports_dir, cfg)
    era_cfgs = {k: K.digest(c) for k, c in sp.get('eras', {}).items() if isinstance(c, dict)}
    era_digs = {k: K.pref_meta(reports_dir, c)[0] for k, c in sp.get('eras', {}).items()
                if isinstance(c, dict) and c.get('pref_model')}
    from . import preference as P
    path = P.resolve_pref_path(reports_dir, 'v5_twin_summary.json')
    if stage == 'frozen':
        out = dict(trader=trader, version=sp['version'], registered=registered is not None, config_digest=cdig,
                   pref_digest=pdig, spec_rounds=sp.get('rounds', []))
        if pinfo is not None:
            out['preference'] = pinfo
        if era_cfgs:
            out['era_config_digests'] = era_cfgs
        if era_digs:
            out['era_pref_digests'] = era_digs
    else:
        out = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
        if not K.summary_matches(out, reports_dir, sp) or any(s not in out for s in K.STAGES[:K.STAGES.index(stage)]):
            raise SystemExit('the earlier stages of this configuration have not run')
    if stage == 'prefix':
        out['prefix'] = K.prefix(st, cfg, 'live', K.CUTS)
        if registered is not None:
            period = (K.START, out['live']['last_day'])
            out['timing_problems'] = registered.manifest('us', period, 'live').timing.problems()
        elif sp.get('timing'):                          # an audit kept off the board declares its own
            from .contract import Timing
            out['timing_problems'] = Timing(**sp['timing']).problems()
        print(trader, 'prefix', out['prefix'], 'timing', out.get('timing_problems'), flush=True)
    else:
        if record:
            look = dict(sp, legacy_id=sp.get('legacy_id') or ' '.join(sp['legacy']))
            if stage == 'frozen':
                K.log_look(trader, look, sp['version'], cdig, HOLDOUT, K.FROZEN_END, 'trader-data-v1', pdig=pdig)
            else:
                A = K.panel('us', 'live')
                last = str(A['days'][-1])
                del A
                K.release()
                K.log_look(trader, look, sp['version'], cdig, LIVE_START, last, 'trader-data-v1+live', pdig=pdig)
        rows = {}
        for name, (stx, c) in reviewed(sp).items():
            info, row = replay(stx, c, stage, draws=DRAWS if stage == 'frozen' and name != 'L1' else 0)
            rows[name] = dict(row, config_digest=K.digest(c))
            show(trader, stage, name, row)
        out[stage] = dict(info, **rows)
    out['rss_mib'] = max(out.get('rss_mib', 0.0), K.rss_mib())
    write(path, out)
    return out


def audit(trader):
    """The engineering gate of the frozen spec on the frozen release: fills, look-ahead, win rate, pools."""
    from . import gate as G
    sp = K.spec(trader)
    st, cfg = study(trader, sp), sp['chosen_config']
    from . import preference as P
    path = P.resolve_pref_path(st.reports, 'v5_twin_summary.json')
    out = json.loads(path.read_text(encoding='utf-8'))
    if not K.summary_matches(out, st.reports, sp):
        raise SystemExit('the spec changed since its final run')
    A = K.panel('us', 'frozen')
    run = K.replay(st, cfg, A, K.START, K.FROZEN_END, {})
    gate = dict(fills=G.check_fills(A, run['trades']), pools=pool_check(A, run),
                win_rate=G.check_win(run['trades'], G.max_win_for(trader)))
    gate['fills']['bad'] = gate['fills']['bad'][:3]
    del run, A
    K.release()
    cuts = [K.lookahead(st, cfg, cut) for cut in G.CUTS]
    gate['lookahead'] = dict(ok=all(c['ok'] for c in cuts), cuts=cuts)
    out['gate'] = gate
    out['audit_rss_mib'] = K.rss_mib()
    write(path, out)
    print(trader, 'gate', {k: v['ok'] for k, v in gate.items()}, gate['win_rate'], f'rss {K.rss_mib():.0f}MiB',
          flush=True)
    return out


def fill_audit(st, cfg, mode):
    """One configuration on one panel: every entry and add against its ceiling as the engine recorded it right
    after the fill (system.simulate's track['fill_gross']: cash after that fill's fee, every holding marked), and
    apart from that the closes above the ceiling, where what is held has drifted."""
    A = K.panel('us', mode)
    track = dict(fill_gross=[])
    run = K.replay(st, cfg, A, K.START, str(A['days'][-1]), track)
    fills = track['fill_gross']
    executed = sum(e['action'] in ('entry', 'add') for t in run['trades'] for e in t['executions'])
    if len(fills) != executed:
        raise AssertionError(f'{len(fills)} fills measured of {executed} executed')
    close = np.asarray(track['gross'], float)
    cap = run['rules'].max_gross
    above = [dict(day=run['dates'][i], gross=float(close[i])) for i in np.flatnonzero(close > cap + FILL_EPS)]
    row = dict(max_gross=cap, fills=len(fills), sessions_with_fills=len({x['day'] for x in fills}),
               max_at_fill=max(fills, key=lambda x: x['gross'], default=None),
               fills_above=[x for x in fills if x['gross'] > x['ceiling'] + FILL_EPS],
               closes_above=dict(n=len(above), max=max((x['gross'] for x in above), default=None), days=above))
    del A, run
    K.release()
    return row


def exposure_audit(trader):
    """reports/v5_exposure_audit.json: the frozen spec and each of its eras on both panels, fill by fill (no
    allowance beyond float noise).  A close above the ceiling from drift is disclosed and is not a breach
    (skills/trader-replication v5.3)."""
    sp = K.spec(trader)
    st = study(trader, sp)
    out = dict(config_digest=K.digest(sp['chosen_config']), tolerance=FILL_EPS,
               basis='every fill: gross / equity right after it, the fee paid; closes apart (passive drift)', eras={})
    for name, cfg in [('v5', sp['chosen_config']), *sp.get('eras', {}).items()]:
        rows = {mode: fill_audit(st, cfg, mode) for mode in ('frozen', 'live')}
        for mode, row in rows.items():
            print(trader, name, mode, 'fills', row['fills'], 'above', len(row['fills_above']), 'top',
                  row['max_at_fill'], 'closes above', row['closes_above']['n'], flush=True)
        if name == 'v5':
            out.update(rows)
        else:
            out['eras'][name] = dict(rows, config_digest=K.digest(cfg))
    write(st.reports / 'v5_exposure_audit.json', out)
    return out


def main(argv):
    cmd, trader = argv[1], argv[2]
    K.tune_malloc()
    if cmd == 'select':
        select(trader)
    elif cmd in ('final', 'refresh'):
        if argv[3] not in K.STAGES:
            raise SystemExit(f'stage {argv[3]!r}: one of {K.STAGES}')
        if cmd == 'refresh':
            sp = K.spec(trader)
            st = study(trader, sp)
            from . import preference as P
            done = json.loads(P.resolve_pref_path(st.reports, 'v5_twin_summary.json').read_text(encoding='utf-8'))
            if not K.summary_matches(done, st.reports, sp):
                raise SystemExit('the spec changed since its final run: that is a new look, not a refresh')
        final(trader, argv[3], record=cmd == 'final')
    elif cmd == 'audit':
        audit(trader)
    elif cmd == 'exposure':
        exposure_audit(trader)
    else:
        raise SystemExit(f'unknown command {cmd}')


if __name__ == '__main__':
    main(sys.argv)
