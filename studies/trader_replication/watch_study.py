"""A watch-list study on the shared stock base: its Bars cached on the panel, the JS1 (stock, theme) stage scores,
the two-index market tier (official QQQ / IWM daily K, or the panel's two indexes) and the bounded preference fit of
the watch list against his dated longs.  Moved unchanged from studies/martin_luk (P5 batch E); a subclass gives its
constants as class attributes (fit_window, fit_features, fit_extended_features, fit_stage_features, watch_universe)
and its own features() / ranking.
"""
from __future__ import annotations

import json

import numpy as np

from . import bars as BR, ledger as L, mainleg, preference as P, regime as RG, stage as SG, study


class WatchlistStudy(study.Study):
    fit_window = {}                  # dict(start=, end=): the preference fit's dated longs (end <= selection end)
    fit_features = ()                # the default unimodal columns
    fit_extended_features = ()       # the rank-logistic columns
    fit_stage_features = ()          # the stage columns among them
    watch_universe = {}              # the watch list's floors (the fit's reference rows)

    # ----- what every decision reads, each cached on the panel's dict
    def bars(self, A):
        if '_watch_bars' not in A:
            A['_watch_bars'] = BR.Bars(A)
        return A['_watch_bars']

    def stages(self, A):
        """(stock, theme) stage scores as of each close (JS1, from the panel alone)."""
        if '_stage_pair' not in A:
            F = A['F']
            panel = dict(days=A['days'], codes=A['codes'], **{k: np.asarray(x, np.float32) for k, x in (
                ('open', F.o), ('high', F.h), ('low', F.l), ('close', F.c), ('volume', F.v),
                ('turnover', F.turnover), ('raw_close', F.raw))})
            got = SG.panel_stages(panel)
            A['_stage_pair'] = got.stock, got.theme
        return A['_stage_pair']

    def index_tier(self, A, cfg=None):
        """How many of the two daily-K market indexes closed under their 50-day EMA at each close.

        `index_source='benchmark'` (default): requires official `studies.trader_data` daily-K QQQ and IWM attached to
        `A['benchmarks']` and raises `FileNotFoundError` if unavailable (never silently falls back to panel indexes).
        `index_source='panel'`: explicitly uses the two panel indexes (equal-weight and turnover-weighted).
        """
        source = (cfg or {}).get('index_source', 'benchmark')
        if source not in ('benchmark', 'panel'):
            raise ValueError(f'unknown index_source {source!r}: expected benchmark or panel')
        if source == 'benchmark':
            if '_index_tier_bench' not in A:
                bench = RG.benchmark_tier(A)
                if bench is None:
                    where = A.get('benchmarks_missing') or "A['benchmarks']"
                    raise FileNotFoundError(
                        f'official daily-K benchmarks (US.QQQ, US.IWM) missing from {where}; '
                        'set index_source="panel" explicitly to use panel indexes'
                    )
                A['_index_tier_bench'] = bench
            return A['_index_tier_bench']
        if '_index_tier_panel' not in A:
            F = A['F']
            spec = RG.spec()
            base = dict(days=A['days'], close=F.c, high=F.h, low=F.l, raw=F.raw, to20=F.to20)
            tier = np.zeros(len(F.c), np.int8)
            with np.errstate(invalid='ignore'):
                for index in (RG.index_prices(base, spec)[0], RG.weighted_index(base, spec)):
                    tier += (index < RG.ema(index, 50)).astype(np.int8)
            A['_index_tier_panel'] = tier
        return A['_index_tier_panel']

    # ----- the preference fit (selection period only)
    def fit(self, write=True, unimodal=None, path=None, *, mode=None, features=None, mainleg_expand=None,
            penalty=None, n_knots=None, stage_columns=None, stage_interactions=None, nb_features=None,
            nb_unimodal=None, universe=None):
        """Fit UnimodalPreference or RankLogisticPreference strictly on the bounded dataset cut at FIT['end']
        before forward adjustment. When `mainleg_expand=True`, uncensored main-leg setup days (`horizon=60, big=0.30`,
        strictly `anchor + 60 < len(days_upto_end)`) are added alongside dated longs — zero bars after FIT['end']."""
        from bisect import bisect_left
        FIT, FEATURES, EXTENDED_FEATURES = self.fit_window, self.fit_features, self.fit_extended_features
        STAGE_FEATURES, UNIVERSE = self.fit_stage_features, self.watch_universe
        spec = json.loads((self.root / 'reports' / 'v5_chosen.json').read_text(encoding='utf-8'))
        sel = spec.get('selection')
        if isinstance(sel, list) and len(sel) == 2 and FIT['end'] > sel[1]:
            raise ValueError(f'{self.id}: fit end ({FIT["end"]}) extends past selection end ({sel[1]})')
        cfg = spec['chosen_config']
        fit_cfg = spec.get('fit', {})
        fit_mode = mode if mode is not None else fit_cfg.get('mode', 'unimodal')
        feat_names = tuple(features) if features is not None else tuple(
            fit_cfg.get('features', EXTENDED_FEATURES if fit_mode == 'rank_logistic' else FEATURES)
        )
        use_mainleg = bool(fit_cfg.get('mainleg_expand', False) if mainleg_expand is None else mainleg_expand)
        target = P.resolve_pref_path(self.root / 'reports', str(path) if path is not None else cfg['pref_model']) if write else None
        A = self.arrays('us', upto=FIT['end'], mode='frozen', bounded=True)
        if str(A['days'][-1]) > FIT['end']:
            raise AssertionError('the fit panel reaches past FIT end')
        if cfg.get('index_source', 'benchmark') != 'panel':
            self.index_tier(A, cfg)
            if not A.get('benchmarks_digest'):
                raise FileNotFoundError(
                    f'{self.id}.fit requires official benchmarks_digest when index_source="benchmark"'
                )
        b = self.bars(A)
        days = [str(x) for x in A['days']]
        anchor = self.root.parent.parent if self.root.parent.name == 'studies' else self.root
        ledger_path = P.ensure_no_symlink_under(anchor, self.ledger)
        all_longs = [t for t in L.load(ledger_path) if t.side == 'long']
        trades = [t for t in all_longs if t.dated and FIT['start'] <= t.entry_date <= FIT['end']]
        col = {str(c): j for j, c in enumerate(A['codes'])}
        o = dict(UNIVERSE, **(cfg.get('universe', {}) if universe is None else universe))   # the reference pool
        stock, theme = self.stages(A)
        positives, used = {}, set()
        for t in trades:
            j = col.get('US.' + t.ticker)
            if j is None or t.entry_date not in days:
                continue
            d = days.index(t.entry_date)
            if d >= 1:
                positives.setdefault(d, set()).add(j)
                used.add(t.id)
        mainleg_meta = None
        if use_mainleg:
            horizon = int(fit_cfg.get('mainleg_horizon', 60))
            big = float(fit_cfg.get('mainleg_big', 0.30))
            anchors, prices, censored_ids = [], {}, []
            for t in trades:
                anchor_day = t.entry_date
                code = 'US.' + t.ticker
                j = col.get(code)
                if j is None or anchor_day not in days:
                    continue
                idx = bisect_left(days, anchor_day)
                if idx >= len(days):
                    continue
                if idx + horizon >= len(days):
                    censored_ids.append(t.id)
                    continue
                anchors.append((code, idx, t.id))
                if code not in prices:
                    prices[code] = {'h': A['high'][:, j], 'c': A['close'][:, j]}
            segs = mainleg.legs(sorted(anchors, key=lambda r: (r[1], r[0])), prices, horizon=horizon, big=big)
            added_days = 0
            for seg in segs:
                if seg['censored']:
                    continue
                first, peak = seg['entries'][0]['index'], seg['peak']
                j = col[seg['code']]
                for e in seg['entries']:
                    used.add(e['label'])
                for d in range(max(1, first), (first + peak) // 2 + 1):
                    if j not in positives.get(d, ()):
                        positives.setdefault(d, set()).add(j)
                        added_days += 1
            mainleg_meta = dict(horizon=horizon, big=big, legs=len(segs), added_stock_days=added_days,
                                censored_anchors=len(censored_ids))
        values = self.features(A, columns=feat_names, cfg=cfg)
        X, pos, rows = [], [], []
        for d in sorted(positives):
            p = d - 1
            if p < 126:
                continue
            with np.errstate(all='ignore'):
                adr, v20 = b.adr[p], b.v20[p]
                active = (b.v5[p] >= o['volume_pickup'] * v20) & (v20 > 0) & ((stock[p] >= o['weak'])
                                                                              | (theme[p] >= o['weak']))
                watch = ((b.tv20[p] >= o['turnover']) & (adr >= o['adr_low']) & (adr <= o['adr_high'])
                         & (active | b.strong(p, o['strength'])) & b.liquid(d, o['liquidity']))
            js = np.flatnonzero(watch | np.isin(np.arange(len(watch)), list(positives[d])))
            X.append(np.stack([values[n][p, js] for n in feat_names], axis=1))
            pos.append(np.isin(js, list(positives[d])))
            rows.append(d)
        X, pos = np.concatenate(X), np.concatenate(pos)
        liq = ('dollar_vol20_M', o['liquidity'] / 1e6)
        if fit_mode == 'rank_logistic':
            st_cols = tuple(stage_columns) if stage_columns is not None else tuple(
                fit_cfg.get('stage_columns', [c for c in STAGE_FEATURES if c in feat_names])
            )
            nb_cols = tuple(nb_features) if nb_features is not None else tuple(fit_cfg.get('nb_features', ()))
            st_inter = bool(fit_cfg.get('stage_interactions', False) if stage_interactions is None else stage_interactions)
            nb_uni = bool(fit_cfg.get('nb_unimodal', True) if nb_unimodal is None else nb_unimodal)
            pen = float(fit_cfg.get('penalty', 0.05) if penalty is None else penalty)
            nk = int(fit_cfg.get('n_knots', 41) if n_knots is None else n_knots)
            model = P.RankLogisticPreference(
                penalty=pen, n_knots=nk, stage_columns=st_cols, stage_interactions=st_inter,
                nb_features=nb_cols, nb_unimodal=nb_uni, liquidity=liq,
            ).fit(X, pos, list(feat_names))
        else:
            unimodal = cfg.get('unimodal', True) if unimodal is None else unimodal
            model = P.UnimodalPreference(liquidity=liq, unimodal=unimodal).fit(X, pos, list(feat_names))
        fit_meta = dict(start=FIT['start'], end=FIT['end'], panel_last_day=days[-1], data=A['digest'],
                        bounded=True, trades=sorted(used), sessions=len(rows))
        if A.get('benchmarks_digest'):
            fit_meta['benchmarks_digest'] = A['benchmarks_digest']
        if mainleg_meta is not None:
            fit_meta['mainleg'] = mainleg_meta
        if universe is not None:
            fit_meta['universe'] = {k: list(v) if isinstance(v, tuple) else v for k, v in o.items()}
        if fit_mode != 'rank_logistic':
            fit_meta['unimodal'] = bool(unimodal)
        model['fit'] = fit_meta
        if write:
            target.write_text(json.dumps(model, indent=1, sort_keys=True) + '\n', encoding='utf-8')
            print('wrote', target, target.stat().st_size, 'bytes; positives', model['positives'], 'reference rows',
                  model['reference_rows'])
        return model
