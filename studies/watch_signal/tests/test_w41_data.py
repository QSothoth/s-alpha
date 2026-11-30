from dataclasses import replace
import gzip
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

CODE = Path(__file__).resolve().parents[1] / 'code'
sys.path.insert(0, str(CODE))
import w41_data as w
from signal_verify_v2 import lint_source_for_leakage


class W41Tests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.symbol = 'HK.00001'

    def test_date_errors_precede_file_access(self):
        for stage in ('discovery', 'internal_val', 'prefix_replay'):
            for fn, args in [(w.bars, (self.symbol, 'minute')), (w.records, ('hkex',))]:
                with self.assertRaises(w.SealedTestAccessError):
                    fn(*args, stage=stage, max_date=w.SEALED_TEST_START, root=self.root)
        for fn, args, day in [(w.records, ('hkex',), w.INTERNAL_PURGE_START),
                              (w.bars, (self.symbol, 'daily'), w.INTERNAL_VAL_START)]:
            with self.assertRaises(w.StageIsolationError):
                fn(*args, stage='discovery', max_date=day)
        with self.assertRaises(w.StageIsolationError):
            w.records('hkex', stage='internal_val', max_date=w.EXTERNAL_PURGE_START)
        with self.assertRaises(w.StageIsolationError):
            w.bars(self.symbol, 'minute', stage='prefix_replay')
        with self.assertRaises(w.SealedTestAccessError):
            w.records('hkex', stage='prefix_replay', cut_ts='2026-08-15 09:30:00')

    def test_blacklist(self):
        for name in ('hkex_universe.json', 'hkex_audit.json', 'opend_audit.json'):
            with self.assertRaises(w.StageIsolationError):
                w._open(self.root / name)

    def test_manifest_only_decodes_two_arrays(self):
        data = '{"irrelevant":{INVALID},"indices":["HK.800000"],"universe_symbols":["HK.00001"]}'
        (self.root / 'manifest.json').write_text(data, encoding='utf-8')
        self.assertEqual(w.manifest(self.root), ([self.symbol], ['HK.800000']))

    def test_purge_prices_are_explicit(self):
        for stage, start, end in [('discovery', w.INTERNAL_PURGE_START, w.INTERNAL_PURGE_END),
                                  ('internal_val', w.EXTERNAL_PURGE_START, w.EXTERNAL_PURGE_END)]:
            with self.assertRaises(w.StageIsolationError):
                w.bars(self.symbol, 'daily', stage=stage, max_date=start, root=self.root)
            it = w.bars(self.symbol, 'daily', stage=stage, max_date=end, root=self.root, forward_prices=True)
            self.assertIs(iter(it), it)
        with self.assertRaises(w.StageIsolationError):
            w.bars(self.symbol, 'minute', stage='discovery', max_date=w.INTERNAL_VAL_START, forward_prices=True)

    def test_scanner(self):
        body = '{"2026-05-12":{"iv":2},"2026-05-13":{},"2026-05-21":{INVALID},"2026-08-15":{INVALID}}'
        path = self.root / 'features'
        path.mkdir()
        (path / (self.symbol + '_daily.json')).write_text(body, encoding='utf-8')
        combined = '{"HK.00001":' + body + ',' + ' ' * 65500 + '"HK.00002":' + body + '}'
        with gzip.open(self.root / 'hkex_otm_daily_all.json.gz', 'wt', encoding='utf-8') as f:
            f.write(combined)
        with patch.object(w.json, 'loads', wraps=w.json.loads) as decoder:
            rows = list(w.records('features', symbol=self.symbol, root=self.root, stage='discovery'))
            self.assertIsNone(rows[1][2]['iv'])
            self.assertIsNone(rows[0][2]['in_flow'])
            hk = list(w.records('hkex', root=self.root, stage='discovery'))
            self.assertEqual([r[0] for r in hk], [self.symbol] * 2 + ['HK.00002'] * 2)
            self.assertEqual(decoder.call_count, 6)
        sealed = body.replace('"2026-05-21":{INVALID},', '')
        (path / (self.symbol + '_daily.json')).write_text(sealed, encoding='utf-8')
        self.assertEqual(len(list(w.records('features', symbol=self.symbol, root=self.root,
                                            stage='internal_val', max_date=w.INTERNAL_VAL_END))), 2)
        for time, n in [('20:29:59', 1), ('20:30:00', 2)]:
            rows = list(w.records('features', symbol=self.symbol, root=self.root, stage='prefix_replay',
                                  cut_ts='2026-05-13 ' + time))
            self.assertEqual(n, len(rows))

    def test_csv_cut(self):
        for folder, file, header in [('bars_1m', self.symbol, 'code,'), ('index', self.symbol + '_1m', ''),
                                     ('daily', self.symbol, '')]:
            path = self.root / folder
            path.mkdir()
            minute = folder != 'daily'
            stamps = ['2026-05-12 16:00:00', '2026-05-13 09:45:00', '2026-05-13 09:46:00'] if minute else ['2026-05-12', '2026-05-13']
            with gzip.open(path / (file + '.csv.gz'), 'wt', encoding='utf-8') as f:
                f.write(header + 'time_key,open,high,low,close,volume\n')
                prefix = self.symbol + ',' if header else ''
                for ts in stamps:
                    f.write(prefix + ts + ',1,1,1,1,1\n')
                f.write(prefix + '2026-08-15,INVALID\n')
            kind = {'daily': 'daily', 'index': 'index_minute', 'bars_1m': 'minute'}[folder]
            def read(**kw):
                return list(w.bars(self.symbol, kind, root=self.root, **kw))
            self.assertEqual(len(read(stage='discovery')), len(stamps))
            prefix = read(stage='prefix_replay', cut_ts='2026-05-13 09:45:00')
            self.assertEqual(prefix[-1].ts, stamps[-2])
            self.assertEqual(len(read(stage='prefix_replay', cut_ts='2026-05-13 20:30:00')), len(stamps))

    def test_purge_rejected_before_decoding_but_calendar_and_closures_survive(self):
        import json
        days=['2026-05-13','2026-05-14','2026-05-15','2026-05-18','2026-05-19','2026-05-20','2026-05-21']
        forbidden=set(days[1:-1])
        obj='{'+','.join(json.dumps(d)+':'+('{INVALID}' if d in forbidden else '{"iv":3}') for d in days)+'}'
        (self.root/'features').mkdir()
        (self.root/'features'/f'{self.symbol}_daily.json').write_text(obj,encoding='utf-8')
        with gzip.open(self.root/'hkex_otm_daily_all.json.gz','wt',encoding='utf-8') as out:
            out.write('{"HK.00001":'+obj+'}')
        (self.root/'index').mkdir()
        for kind in ('daily','1m'):
            with gzip.open(self.root/'index'/f'HK.800000_{kind}.csv.gz','wt',encoding='utf-8') as out:
                out.write('time_key,open,high,low,close,volume\n')
                for day in days+['2026-08-11','2026-08-14']:
                    stamp=day+(' 10:30:00' if kind=='1m' else '')
                    out.write(stamp+(',1,2,1,2,10\n' if day not in forbidden else ',999,999,999,999,999\n'))
        for stage,cut in [('internal_val',None),('prefix_replay',days[-1]+' 20:30:00')]:
            kw=dict(stage=stage,cut_ts=cut,root=self.root)
            for kind,symbol in [('hkex',None),('features',self.symbol)]:
                self.assertEqual([d for _,d,_ in w.records(kind,symbol=symbol,**kw)],[days[0],days[-1]],
                                 'Purge option records must be skipped before JSON decoding')
            for kind in ('index_daily','index_minute'):
                bars=list(w.bars('HK.800000',kind,**kw))
                self.assertEqual([b.ts[:10] for b in bars],[days[0],days[-1]],'Signal price input contains purge')
            self.assertTrue(forbidden<=set(w.calendar_sessions(**kw)),'Silent exchange sessions disappeared')
        for stage,expected_end in [('discovery','2026-05-20'),('internal_val','2026-08-14')]:
            bars=list(w.bars('HK.800000','index_daily',stage=stage,forward_prices=True,root=self.root))
            self.assertEqual(bars[-1].ts,expected_end,'Price closure stopped at a feature boundary')
            self.assertEqual(sum(b.close==999 for b in bars),5)

    def test_ordered_features_stop_reading_later_chunks(self):
        import io
        payload=b'{"2026-05-13":{"iv":3},"2026-05-14":{INVALID},'
        class Chunks(io.BytesIO):
            def read(self,n=-1):
                if self.tell():
                    raise AssertionError('Read another block after the first date beyond the cap')
                return super().read(n)
        for data in (payload,payload.split(b'INVALID')[0]+b'x'*65536):
            with patch.object(w,'_open',return_value=io.TextIOWrapper(Chunks(data),encoding='utf-8')):
                self.assertEqual(len(list(w.records('features',symbol=self.symbol,stage='discovery'))),1)

    def test_nonfinite_execution_is_unfillable(self):
        a=w.Bar('2026-05-13 10:30:00',1,1,1,1,100)
        b=replace(a,ts='2026-05-13 10:31:00')
        for v in (float('nan'),float('inf'),-float('inf')):
            for field in ('open','high','low','close','volume'):
                self.assertEqual(w.next_open(a,replace(b,**{field:v}),1),w.Fill(None,'invalid_bar'),
                                 f'Nonfinite fill {field} passed execution')
            self.assertEqual(w.next_open(replace(a,close=v),b,1),w.Fill(None,'invalid_bar'))

    def test_ready(self):
        cal = ['2026-05-12', '2026-05-13']
        for ts in ['2026-05-12 20:30:00', '2026-05-13 09:29:59', '2026-05-16 09:31:00']:
            with self.assertRaises(w.StageIsolationError):
                w.require_available(cal[0], ts, cal)
        w.require_available(cal[0], cal[1] + ' 09:30:00', cal)

    def test_execution(self):
        b = w.Bar('2026-05-12 09:45:00', 10, 11, 9, 10, 100)
        for clock, nxt in [('09:30', '09:31'), ('12:00', '13:01'), ('16:00', '09:30')]:
            a = replace(b, ts='2026-05-12 ' + clock + ':00')
            d = '2026-05-13' if clock == '16:00' else '2026-05-12'
            self.assertTrue(w.next_open(a, replace(b, ts=d + ' ' + nxt + ':00'), 1).unfillable)
        nxt = replace(b, ts='2026-05-12 09:46:00')
        self.assertEqual(w.next_open(b, nxt, 1).bar, nxt)
        self.assertFalse(w.next_open(b, replace(nxt, open=10.8), 1).unfillable)
        for following, reason in [(None, 'missing_minute'), (replace(nxt, volume=0), 'zero_volume'),
                                  (replace(nxt, open=11), 'gap'), (replace(nxt, open=9), 'gap')]:
            self.assertEqual(w.next_open(b, following, 1).reason, reason)

    def test_labels_and_indicators(self):
        days = ['2026-05-04', '2026-05-05', '2026-05-06', '2026-05-07', '2026-05-08']
        bars = [w.Bar(day + ' 09:46:00', 10, 11 + i, 9, 10 + i, 1) for i, day in enumerate(days)]
        minutes = {d: [b] for d, b in zip(days, bars)}
        expected = {d: {b.ts} for d, b in zip(days, bars)}
        def label(direction):
            return w.forward_path(bars[0], direction, 2, days, minutes, dict(zip(days, range(10, 15))),
                                  {days[-1]: 32}, 30, stage='discovery', expected_minutes=expected)
        self.assertAlmostEqual(label(1).ret_4d, .4)
        self.assertEqual((label(1).mfe_atr, label(1).mae_before_mfe_atr, label(1).delta_iv), (2.5, .5, 2))
        self.assertEqual(label(-1).mae_before_mfe_atr, .5)
        minutes[days[2]] = []
        self.assertIsNone(label(1).mfe_atr)
        hist = [w.Bar(f'2026-04-{i:02}', 10, 12, 9, 10, 1) for i in range(1, 21)]
        hist.append(replace(hist[-1], ts=days[0], high=999, close=999))
        self.assertEqual(w.atr14(hist, days[0], [b.ts for b in hist]), 3)
        self.assertFalse(w.above_ma20(hist, days[0], hist[-2].ts, [b.ts for b in hist]))
        self.assertEqual(w.regime([True, True], .6), 'UP')
        self.assertEqual(w.regime([False, False], .4), 'DOWN')

    def test_market_and_hkex_are_prefix_invariant(self):
        cal = [f'2026-04-{i:02d}' for i in range(1, 24)]
        daily = [w.Bar(d, i + 1, i + 2, i, i + 1, 30) for i, d in enumerate(cal)]
        features = {d: {'otm_cv': i} for i, d in enumerate(cal)}
        day = cal[20]
        indices = {k: daily for k in ('HK.800000', 'HK.800700')}
        universe = {f'HK.{i:05d}': daily for i in range(166)}
        state = w.market_regime(day, cal, indices, universe)
        self.assertEqual((state.label, state.breadth, state.coverage), ('UP', 1, 166))
        baseline = w.hkex_baselines(day, cal, features)
        self.assertEqual(baseline['otm_cv'], (12, 15.5))
        self.assertIsNone(baseline['iv_c5'])
        daily[20:] = [replace(b, close=0) for b in daily[20:]]
        features[day]['otm_cv'] = 999
        self.assertEqual(w.hkex_baselines(day, cal, features), baseline)
        self.assertEqual(w.market_regime(day, cal, indices, universe), state)

    def test_last_discovery_path_uses_only_purge_prices(self):
        days = ['2026-05-13', '2026-05-14', '2026-05-15', '2026-05-18', '2026-05-19']
        bars = {d: [w.Bar(d + ' 09:46:00', 10, 11, 9, 10, 2)] for d in days}
        expected = {d: {rows[0].ts} for d, rows in bars.items()}
        class ForbiddenIV(dict):
            def get(self, key, default=None):
                raise AssertionError('Purge IV lookup')
        label = w.forward_path(bars[days[0]][0], 1, 1, days, bars, {d: 10 for d in days},
                               ForbiddenIV(), 10, stage='discovery', expected_minutes=expected)
        self.assertEqual((label.ret_4d, label.delta_iv), (0, None))
        gap = days[:1] + days[2:] + [w.INTERNAL_PURGE_END]
        with self.assertRaises(ValueError):
            w.forward_path(bars[days[0]][0], 1, 1, gap, bars, {}, {}, None,
                           stage='discovery', expected_minutes=expected)

    def test_lint(self):
        for path in CODE.glob('w41_*.py'):
            self.assertEqual(lint_source_for_leakage(path.read_text(encoding='utf-8'), filename=path.name), [])
