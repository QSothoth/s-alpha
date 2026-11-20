"""Seal the selected recipes and replay only their archived selection seed zero."""
from hashlib import sha256
from pathlib import Path
import os
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

import numpy as np

from studies.martin_luk.flow.rounds.CP1.run import guard_dates
from studies.martin_luk.flow.rounds.PFH1 import regression
from studies.martin_luk.flow.rounds.SL4 import cache, fit
from studies.martin_luk.flow.rounds.SL4.replay import assert_selection, ea, pfh, qo, sl2, vr
from studies.martin_luk.flow.rounds.WS1.inputs import resource_use
from studies.trader_replication.standard_indicators import ema

ROOT = regression.ROOT
JOBS = cache.OUT.parent
OUT = JOBS / 'fz1'
WORK = OUT / 'work'
FREEZE = OUT / 'FREEZE.json'
RANKS = OUT / 'selection-ranks.npz'
CACHE_SHA = '3d0cf8cc854b4d9ff6ade3189c94ab97997741d4bdf72af5dcd71f80144b0fde'
MODEL_FILES = {fit.BASE: 'sl3/fit.json', fit.SA: 'sl3/fit.json', fit.MC: 'sl4/fit-pooled.json'}
CASES = (
    (fit.BASE, 'L2.8', 'main', 'qo1', 'accounts.jsonl'),
    (fit.SA, 'L1', 'main', 'sl3', 'accounts.jsonl'),
    (fit.MC, 'L2.8', 'control', 'sl4', 'accounts-pooled.jsonl'),
    (fit.MC, 'L1', 'control', 'sl4', 'accounts-pooled.jsonl'),
)
PERIOD = list(ea.PERIOD)


def require_limits():
    limits = resource_use()
    quota, period = map(int, limits['cpu.max'].split())
    assert quota * 5 == period * 4 and os.sched_getaffinity(0) == {1}
    assert int(limits['memory.max']) <= 850 * 1024**2
    assert limits['memory.swap.max'] == '0' and limits['pids.max'] == '1'
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    sl2.sl1.disk()


def protect_inputs():
    """Reject the raw data trees before the upstream selection cache is opened."""
    denied = set()
    allowed_arrays = (cache.CACHE, WORK)

    def guard(event, args):
        if event != 'open' or isinstance(args[0], int):
            return
        path = Path(os.fsdecode(args[0])).resolve()
        write = args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        if write:
            assert path.is_relative_to(OUT), path
        elif (regression.excluded(path) and not any(path.is_relative_to(p) for p in allowed_arrays)
              or path.name == 'trades.csv' or path.name.startswith('2026.')):
            denied.add(str(path))
            raise PermissionError(f'Non-selection input: {path}')

    sys.addaudithook(guard)
    return denied


def checked_cache():
    assert cache.sha(cache.CACHE / 'MANIFEST.json') == CACHE_SHA
    return cache.validate(checksum=True)


def archives(job, account_file):
    folder = JOBS / job
    seal_name = {'qo1': 'manifest.json', 'sl3': 'replay.json', 'sl4': 'replay-pooled.json'}[job]
    seal = cache.read_json(folder / seal_name)
    tape_file = account_file.replace('accounts', 'ledgers').replace('.jsonl', '.jsonl.gz')
    hashes = {str(folder / name): seal['outputs'][name] for name in (account_file, tape_file)}
    for path, digest in hashes.items():
        assert cache.sha(Path(path)) == digest, path
    return hashes


def matching_rows(path, model, level):
    rows = []
    for row in ea.read_rows(path):
        if (row.get('model', row.get('sort')), row['leverage'], row.get('path', vr.MAIN)) != (
                model, level, vr.MAIN):
            continue
        assert row['manifest']['period'] == PERIOD
        rows.append(row)
    return sorted(rows, key=lambda row: row['seed'])


def context_and_panel():
    warm = pfh.qo.vr.kn4
    harness = warm.kn1.H
    search = warm.js1_search
    manifest = harness.cache_manifest()
    assert manifest['files'] == cache.read_json(warm.kn1.dk2.OUT / 'results.json')['cache_files']
    paths = search.input_paths()
    retired = {str(p) for p in paths if not p.is_file() and p.is_relative_to(harness.J.CAPACITY)}
    assert retired <= manifest['signatures'].keys()
    manifest['signatures'] = {p: v for p, v in manifest['signatures'].items() if p not in retired}
    with (patch.object(search, 'input_paths', lambda: [p for p in paths if str(p) not in retired]),
          patch.object(harness, 'cache_manifest', return_value=manifest)):
        context = harness.load_context()
    ea.Q.OUT = OUT
    directory, snap = fit.PFH.selected_input()
    assert context['snap'] == snap
    guard_dates(context['days'], '2023-01-03')
    assert context['days'][-1] == PERIOD[-1]
    assert len(context['snap']['legs']) == 28
    for row in context['rows']:
        guard_dates(row[key] for key in ('entry_date', 'window_lo', 'window_hi') if row[key])
    panel = dict(context['A'])
    for name in ('volume', 'turnover'):
        path = Path(snap['panel']) / f'{name}.npy'
        assert cache.sha(path) == context['pins'][str(path.relative_to(directory))]
        panel[name] = np.load(path, mmap_mode='r', allow_pickle=False)
        assert panel[name].shape == panel['close'].shape
    return context, panel, manifest['files']


def load_features():
    with patch.object(fit.PFH, 'WORK', cache.CACHE.parent):
        return fit.PFH.Features(cache.CACHE.name)


def bind_guard():
    guard = ea.Q.guard

    def allow(directory, extra_arrays=()):
        guard(directory, (*extra_arrays, cache.CACHE, WORK, RANKS))

    return patch.object(ea.Q, 'guard', allow)


def code_files():
    sources = {}
    for module in tuple(sys.modules.values()):
        filename = getattr(module, '__file__', None)
        if filename:
            path = Path(filename).resolve()
            if path.suffix == '.py' and path.is_relative_to(ROOT) and 'holdout' not in path.name:
                sources[str(path.relative_to(ROOT))] = cache.sha(path)
    return dict(sorted(sources.items()))


def build_ranks(full, context, turnover, models):
    """Restore the frozen empirical rank references without estimating coefficients."""
    targets = fit.PFH.pooled_targets(context['snap']['legs'], context['rows'], full)
    ids, labels, dates = full.rows(targets)
    with TemporaryDirectory(dir=OUT) as folder:
        target = Path(folder) / RANKS.name
        with ZipFile(target, 'w') as archive:
            for name in (fit.BASE, fit.MC):
                model = models[name]
                keep = fit.sl1.turnover_rows(full, turnover)[ids] if model['floor'] else slice(None)
                assert int(labels[keep].sum()) == model['fit']['positive']
                market = ids[keep][~labels[keep]]
                assert len(market) == model['fit']['negative']
                assert [full.dates[d] for d in dates] == model['fit']['fit_sessions']
                columns = [cache.COLS.index(col) for col in model['fit']['columns'][:-3]]
                ranks, digest = fit.sl1.references(full.matrix, columns, market)
                assert digest == model['fit']['reference_sha256']
                for col, rank in zip(model['fit']['columns'][:-3], ranks, strict=True):
                    with archive.open(f'{name}/{col}.npy', 'w') as stream:
                        np.save(stream, rank, allow_pickle=False)
                del ranks
        target.replace(RANKS)


def selection_scoring(context):
    cfg = context['cfg']
    return dict(selection_years=cfg['selection_years'],
                user={'matching': cfg['user']['matching']},
                behaviour_card={year: cfg['behaviour_card'][year] for year in ea.YEARS})


def seal():
    cache_manifest = checked_cache()
    source_hashes = {}
    models = {}
    with bind_guard():
        context, panel, context_files = context_and_panel()
    full = load_features()
    assert full.dates == context['days'] and full.codes == list(context['codes'])
    assert full.meta['pins'] == context['pins'] and full.meta['ledger_sha256'] == context['ledger_sha']
    for name, relative in MODEL_FILES.items():
        path = JOBS / relative
        bundle = cache.read_json(path)
        assert bundle['training'] == list(fit.sl1.YEARS) and bundle['period'] == PERIOD
        assert bundle['pins'] == full.meta['pins'] and bundle['index_hashes'] == full.meta['index_hashes']
        assert bundle['ledger_sha'] == context['ledger_sha']
        expected = (cache.read_json(JOBS / 'ws1/inputs.json')['fit_sha256'] if name != fit.MC else
                    cache.read_json(JOBS / 'sl4/replay-pooled.json')['hashes'][str(path)])
        assert cache.sha(path) == expected
        models[name] = dict(
            source=str(path), sha256=expected, fit=bundle['arms'][name],
            floor=50_000_000 if name == fit.MC else None,
            interactions=name != fit.MC, rank_group=fit.MC if name == fit.MC else fit.BASE,
        )
    assert len(models[fit.BASE]['fit']['columns']) == 108
    assert len(models[fit.SA]['fit']['columns']) == 94
    assert len(models[fit.MC]['fit']['columns']) == 37
    removed = sorted(set(models[fit.BASE]['fit']['columns']) - set(models[fit.SA]['fit']['columns']))
    assert removed == sorted(fit.PFH.FAMILIES['volatility'])
    build_ranks(full, context, panel['turnover'], models)

    limits_path = JOBS / 'e2e2/manifest.json'
    original = cache.read_json(limits_path)
    assert original['pins'] == context['pins']
    source_hashes[str(limits_path)] = cache.sha(limits_path)
    candidates = []
    for model, level, status, job, filename in CASES:
        source_hashes.update(archives(job, filename))
        path = JOBS / job / filename
        rows = matching_rows(path, model, level)
        expected_seeds = list(range(3 if status == 'control' else 11))
        assert [r['seed'] for r in rows] == expected_seeds
        row = rows[0]
        assert all(r['settings'] == row['settings'] for r in rows)
        assert row.get('execution', row.get('arm')) == 'C-50'
        candidates.append(dict(model=model, leverage=level, role=status, settings=row['settings'],
                               original_manifest=row['manifest'], accounts=str(path),
                               historical_seeds=expected_seeds, seed_zero_mask_sha256=row['mask_sha256'],
                               seed_zero=dict(summary=row['summary'], ledger_sha256=row['ledger_sha256'])))

    source = code_files()
    tracked = set((OUT / 'tracked-python.txt').read_text().splitlines())
    extra = sorted(source.keys() - tracked)
    if extra:
        bundle = OUT / 'working-tree-source.zip'
        with ZipFile(bundle, 'w') as archive:
            for path in extra:
                archive.write(ROOT / path, path)
        snapshot = dict(path=str(bundle), sha256=cache.sha(bundle), files=extra)
    else:
        snapshot = None
    payload = dict(
        version=1,
        rule_2026='2026 运行时只能读这份清单作为配置，不得改任何参数。仅加载清单锁定的模型资产及另经授权的评估数据。',
        period=PERIOD, warmup=cache_manifest['warmup_from'], seeds_to_replay=[0],
        source_revision=os.environ['FZ1_SOURCE_REVISION'],
        originating_commits={
            'QO1': '11aff20912e6459596b62c856e80b9e6b96792fa',
            'SL3': 'b88362e417bdb3348ed383e1e7bbc490a778f208',
            'SL4': 'df5d7d50c45b17f4b15107a71197bc5d006bdb36',
        },
        code_sha256=source, working_tree_source=snapshot, python=sys.version.split()[0], numpy=np.__version__,
        cache=dict(path=str(cache.CACHE), manifest_sha256=CACHE_SHA, manifest=cache_manifest),
        inputs=dict(pins=context['pins'], context_files=context_files, selection_ledger_sha256=context['ledger_sha'],
                    feature_index_sha256=full.meta['index_hashes'], archived_files=source_hashes),
        pool=dict(id='trader-data-v1/us', kind='hindsight', codes=full.codes, stocks=len(full.codes),
                  hints=False, direction='long', limits=original['limits'], min_watch_turnover=30_000_000,
                  selection_cash_floor_window=20),
        execution=dict(entry='K-pre', exit='C-50', engine='QO1.funded_prefix', gate='R-idx', management='T-D',
                       prior_ema9_distance_adr=[-.8, .6], setup_window=5, ep_enabled=False,
                       trigger='strict prior high; max(open, prior high)', risk_anchor='prior low',
                       entry_day_stop=False, resting_stop_from='next session at entry-day low',
                       weak_close_cloc=.50, weak_close_fill='next open', credit_unfilled_to_queue=False,
                       reserve_basis='previous close equity and gross, with buy fees',
                       reserve_reject_below_equity_fraction=.001,
                       open_then_intraday=True, initial_equity=1., initial_positions=[],
                       trial_weight=.15, proof_targets=[.25], proof_r=1, freeze_proof_stop=True,
                       entry_day_proof=False, leverage_caps=[2.8, 1.8, 1.0], daily_caps=[5, 5, 2],
                       gate_indexes=['QQQ', 'IWM'], gate_ema=50, drawdown_scale_base=2.8,
                       drawdown_threshold_at_base=.15, prior_3_month_gain_at_base=.50,
                       mask={'seed_zero': 'none', 'algorithm': 'numpy default_rng PCG64',
                             'seed_offset': 1000, 'drop_probability': .02,
                             'order': 'by trading session then frozen stock column'}),
        scoring=dict(key='v4', selection_profile=selection_scoring(context)),
        models=models, s_a_removed_volatility_columns=removed,
        rank_file=dict(path=str(RANKS), sha256=cache.sha(RANKS)),
        candidates=candidates,
        future_evaluation=dict(status='requires explicit authorization',
                               historical_2026_only=True, seeds=list(range(11)),
                               main=[['PF1', 'L2.8'], ['S-a', 'L1']],
                               reference=[['M-c', 'L2.8'], ['M-c', 'L1']],
                               account_start='flat with equity 1 on first session of evaluation',
                               date_match=dict(exact=0, tolerance_trading_days=2,
                                               key='full stock code and confirmed public long entry date'),
                               proposed_screen=dict(positive_net_return_seeds=8,
                                                    min_entries_full_year=52, max_win_rate=.35,
                                                    max_active_weight=.30, max_positions=15,
                                                    max_daily_entries=5, max_drawdown_mean=.45,
                                                    near_date_hit_rate_mean=.30,
                                                    min_single_year_spirit=4, target_v4_if_available=80)),
    )
    cache.write_json(FREEZE, payload)


def checked_manifest():
    manifest = cache.read_json(FREEZE)
    assert manifest['period'] == PERIOD and manifest['seeds_to_replay'] == [0]
    assert manifest['cache']['manifest_sha256'] == CACHE_SHA
    snapshot = manifest['working_tree_source']
    if snapshot:
        assert cache.sha(Path(snapshot['path'])) == snapshot['sha256']
    assert [(c['model'], c['leverage'], c['role']) for c in manifest['candidates']] == [
        case[:3] for case in CASES]
    for path, digest in manifest['code_sha256'].items():
        assert cache.sha(ROOT / path) == digest, path
    for path, digest in manifest['inputs']['archived_files'].items():
        assert cache.sha(Path(path)) == digest, path
    return manifest


def score(manifest):
    assert checked_cache() == manifest['cache']['manifest']
    assert cache.sha(RANKS) == manifest['rank_file']['sha256']
    full = load_features()
    assert full.codes == manifest['pool']['codes']
    assert full.dates[-1] == PERIOD[-1]
    directory, snap = fit.PFH.selected_input()
    with bind_guard():
        ea.Q.OUT = OUT
        ea.Q.guard(directory)
    path = Path(snap['panel']) / 'turnover.npy'
    assert path.is_relative_to(directory)
    assert cache.sha(path) == manifest['inputs']['pins']['selection-panel/turnover.npy']
    turnover = np.load(path, mmap_mode='r', allow_pickle=False)
    with np.load(RANKS, allow_pickle=False) as rank_file:
        for name, model in manifest['models'].items():
            trained = model['fit']
            columns = np.array([cache.COLS.index(col) for col in trained['columns']])
            tech = trained['columns'][:-3]
            ranks = [rank_file[f'{model["rank_group"]}/{col}'] for col in tech]
            digest = sha256()
            for row in ranks:
                digest.update(len(row).to_bytes(8, 'little'))
                digest.update(row.tobytes())
            assert digest.hexdigest() == trained['reference_sha256'], name
            keep = fit.sl1.turnover_rows(full, turnover) if model['floor'] else None
            grid = np.lib.format.open_memmap(WORK / f'{name}.npy', mode='w+', dtype=np.float32,
                                             shape=(len(full.dates), len(full.codes)))
            grid[:] = np.nan
            with patch.object(fit.sl1, 'basis', fit.basis):
                scores = fit.sl1.score_days(full, full.sessions, columns, ranks, np.asarray(trained['params']),
                                            model['interactions'], keep, grid)
            cut, _ = fit.PFH.capacity_cut(np.concatenate(scores, dtype=np.float64), 10 * len(full.sessions))
            assert cut == trained['cut'], name
            grid.flush()
            del grid, ranks, scores
            print(f'{name}: {len(tech)} technical columns, frozen rank and cutoff match', flush=True)


def gate_inputs(tape, context, full):
    """Restore R-idx index flags from its pinned selection trace and QQQ prefix."""
    days, di = context['days'], context['di']
    qqq = np.array(context['snap']['qqq_ohlcv']['c'], dtype=np.float64)
    bars = context['snap']['qqq_ohlcv']
    index_hash = sha256(np.stack([np.array(bars[k], dtype=np.float64) for k in ('c', 'h', 'l')]).tobytes())
    assert index_hash.hexdigest() == full.meta['index_hashes']['QQQ']
    qqq_below = qqq < ema(qqq, 50)
    iwm_below = np.zeros(len(days), dtype=bool)
    market = np.full(len(days), np.nan)
    feature = cache.COLS.index('market_stage')
    assert [record['day'] for record in tape['gate']] == days[di[PERIOD[0]]:]
    for d, record in zip(full.sessions, tape['gate'], strict=True):
        p = d - 1
        assert days[p] == record['cutoff']
        other = record['index_below'] - int(qqq_below[p])
        assert other in (0, 1)
        iwm_below[p] = other
        row = full.matrix[feature, full.sessions[d]]
        assert row.size and np.all(row == row[0])
        market[p] = row[0]
    return SimpleNamespace(market=market), dict(QQQ=qqq_below, IWM=iwm_below)


def replay(manifest):
    with bind_guard():
        context, panel, context_files = context_and_panel()
    assert context_files == manifest['inputs']['context_files']
    assert selection_scoring(context) == manifest['scoring']['selection_profile']
    assert context['pins'] == manifest['inputs']['pins']
    assert context['ledger_sha'] == manifest['inputs']['selection_ledger_sha256']
    assert list(context['codes']) == manifest['pool']['codes']
    first = manifest['candidates'][0]
    tape_path = Path(first['accounts']).with_name('ledgers.jsonl.gz')
    original = next(t for t in ea.read_rows(tape_path) if (t['leverage'], t['seed']) == ('L2.8', 0))
    assert_selection({'manifest': {'period': PERIOD}, 'timing': {'unknown': 0},
                      'ledger_sha256': first['seed_zero']['ledger_sha256']}, original)
    stages, below = gate_inputs(original, context, load_features())
    features = ea.Features(panel)
    # E2E8 preparation computes these flags before binding the original T-D policy.
    from studies.martin_luk.flow.rounds.E2E5.signals import price_signals
    flags = price_signals(panel, features.atr, context['di'][PERIOD[0]])
    limits = manifest['pool']['limits']
    _, _, (book, counts) = vr.base.supply(context, stages, panel, features, {'limits': limits})
    floor = sl2.sl1.eligible_prior(panel['turnover'])
    restricted, restricted_counts = sl2.sl1.restricted(book, panel, floor)
    results = []
    with (patch.multiple(pfh, SEED=0, EXECUTION=manifest['execution']['exit']),
          patch.object(ea, 'SALE_REASONS', ea.SALE_REASONS | vr.e21.SALE_REASONS | {vr.e20.WEAK})):
        engine = qo.replay_engine()
        for case in manifest['candidates']:
            model, level = case['model'], case['leverage']
            gated = manifest['models'][model]['floor'] is not None
            grid = np.load(WORK / f'{model}.npy', mmap_mode='r', allow_pickle=False)
            ref = dict(settings=case['settings'], mask_sha256=case['seed_zero_mask_sha256'],
                       manifest=case['original_manifest'])
            row, tape = pfh.replay(engine, ref, 'pooled', level, context, panel, features, flags,
                                   restricted if gated else book, restricted_counts if gated else counts,
                                   grid, ea.mask_for(panel['close'].shape, 0), below, cache.sha(FREEZE))
            assert_selection(row, tape)
            expected = case['seed_zero']
            assert row['summary'] == expected['summary'], (model, level, row['summary'], expected['summary'])
            if row['ledger_sha256'] != expected['ledger_sha256']:
                archive = Path(case['accounts'])
                ledger = archive.with_name(archive.name.replace('accounts', 'ledgers').replace('.jsonl', '.jsonl.gz'))
                archived = next(record for record in ea.read_rows(ledger)
                                if record['sha256'] == expected['ledger_sha256'])
                for actual, previous in zip(tape['trades'], archived['trades'], strict=True):
                    if ea.Q.digest(actual) != ea.Q.digest(previous):
                        print('First trade difference:', {
                            key: (actual.get(key), previous.get(key))
                            for key in actual.keys() | previous.keys()
                            if ea.Q.digest(actual.get(key)) != ea.Q.digest(previous.get(key))
                        }, flush=True)
                        break
                assert row['ledger_sha256'] == expected['ledger_sha256'], (model, level, row['ledger_sha256'])
            assert all(g['index_below'] == old['index_below'] and g['cutoff'] == old['cutoff']
                       for g, old in zip(tape['gate'], original['gate'], strict=True))
            if gated:
                assert all(floor[context['di'][t['entry']], context['ci'][t['code']]] for t in tape['trades'])
            results.append(dict(model=model, leverage=level, seed=0, ledger_sha256=row['ledger_sha256'],
                                v4=row['summary']['v4'], v4_difference=0., unknown=row['timing']['unknown'],
                                trades=len(tape['trades']), annual=row['summary']['annual']))
            print(f'{model} {level}: seed 0 v4={row["summary"]["v4"]:.15f}, delta=0, trade and curve SHA match',
                  flush=True)
    cache.write_json(OUT / 'replay.json', dict(freeze_sha256=cache.sha(FREEZE), period=PERIOD,
                                             resources=resource_use(), results=results,
                                             grids={name: cache.sha(WORK / f'{name}.npy')
                                                    for name in manifest['models']}))


def main(stage):
    require_limits()
    denied = protect_inputs()
    if stage == 'seal':
        seal()
    elif stage == 'score':
        score(checked_manifest())
    elif stage == 'replay':
        replay(checked_manifest())
    else:
        raise ValueError(stage)
    assert not denied
    print('Selection-only audit: zero denied opens.', resource_use(), flush=True)


if __name__ == '__main__':
    main(*sys.argv[1:])
