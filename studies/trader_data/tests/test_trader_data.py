"""The data interface on synthetic folders and a fake provider: panels, the frozen / live switch, and every path of
the live update (snapshot, corporate action from the previous close, history re-read, the checks that stop it)."""
import gzip
from itertools import groupby
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import numpy as np

import studies.trader_data as TD
from studies.trader_data import live as LV, panel as TP, providers as PV

CODES = ('US.A', 'US.B', 'US.C')
DAYS = ('2026-10-13', '2026-10-14', '2026-10-15', '2026-10-16')


def write_folder(root, market='us', days=DAYS, close=None, actions=()):
    sub = Path(root) / market
    sub.mkdir(parents=True)
    with gzip.open(sub / 'bars_raw.csv.gz', 'wt', encoding='utf-8') as f:
        f.write('code,date,open,high,low,close,volume,turnover\n')
        for j, c in enumerate(CODES):
            for i, d in enumerate(days):
                px = (close or {}).get((c, d), 10.0 + j + i)
                f.write(f'{c},{d},{px},{px * 1.01},{px * .99},{px},1000,{px * 1000}\n')
    with gzip.open(sub / 'actions.csv.gz', 'wt', encoding='utf-8') as f:
        f.write('code,ex_date,factor_a,factor_b\n')
        for a in actions:
            f.write(','.join(map(str, a)) + '\n')
    (sub / 'universe.json').write_text(json.dumps({'filter': {'min_price': 1.0}, 'window': [days[0], days[-1]],
                                                   'stocks': [{'code': c, 'name': c[3:]} for c in CODES]}))
    return TD.FolderDataset(root, market)


class Fake(PV.Provider):
    """Sessions Mon-Fri; a snapshot of `snap_day` built from `closes`; history rows from `hist`."""
    market = 'us'

    def __init__(self, sessions, snap=None, hist=None):
        self._s, self.snap, self.hist, self.calls = sessions, snap or {}, hist or {}, []
        self.anchor = {}                # code -> the stored close of the anchor day, served as a real provider does

    def sessions(self, start, end):
        if start > end:
            raise RuntimeError('invalid period')                # as OpenD request_trading_days
        return [d for d in self._s if start <= d <= end]

    def snapshot(self, codes):
        self.calls.append('snapshot')
        return {c: self.snap[c] for c in codes if c in self.snap}

    def history(self, codes, start, end):
        self.calls.append('history')
        for c in codes:
            rows = [r for r in self.hist.get(c, []) if start <= r[1] <= end]
            if rows and c in self.anchor and not any(r[1] == start for r in rows):
                x = self.anchor[c]
                rows = [(c, start, x, x, x, x, 1000, x * 1000)] + rows
            yield c, rows, []


def anchored(fake, base):
    """The fake serves the stored anchor-day bar (as OpenD's history does) where a test gives none."""
    if isinstance(fake, Fake) and not fake.anchor:
        p = base.panel()
        fake.anchor = {str(c): float(p['raw_close'][-1, j]) for j, c in enumerate(p['codes'])}
    return fake


def snap(close, prev, vol=1000):
    return dict(open=close, high=close * 1.01, low=close * .99, close=close, volume=vol, turnover=close * vol,
                prev_close=prev, trading=vol > 0)


def ny(day, hh, mm=0):
    return datetime.fromisoformat(f'{day}T{hh:02d}:{mm:02d}').replace(tzinfo=ZoneInfo('America/New_York'))


SESS = ('2026-10-16', '2026-10-19', '2026-10-20', '2026-10-21')


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cache = mock.patch.object(TP, 'CACHE', self.root / 'cache')
        self.cache.start()

    def tearDown(self):
        self.cache.stop()
        self.tmp.cleanup()

    def live(self, fake, **kw):
        base = write_folder(self.root / 'rel', **kw)
        return TD.LiveDataset(base, self.root / 'live', provider=lambda: anchored(fake, base))


class PanelTests(Base):
    def test_bad_bar_is_widened_and_digest_rebuilds(self):
        ds = write_folder(self.root / 'a', close={('US.A', DAYS[1]): 11.0})
        p = ds.panel()
        self.assertTrue(np.all(p['low'] <= p['close']) and np.all(p['close'] <= p['high']))
        raw = ds.sub / 'bars_raw.csv.gz'
        st = raw.stat()
        with gzip.open(raw, 'wt', encoding='utf-8') as f:
            f.write('code,date,open,high,low,close,volume,turnover\nUS.A,2026-10-13,5,5,5,5.5,1,1\n')
        os.utime(raw, (st.st_atime, st.st_mtime - 3600))            # older than the cache: still rebuilt
        q = ds.panel()
        self.assertNotEqual(p['digest'], q['digest'])
        self.assertEqual(float(q['high'][0, 0]), 5.5)               # close above the bar's high: high widened

    def test_symlink_and_real_path_share_one_cache(self):
        write_folder(self.root / 'a')
        (self.root / 'link').symlink_to(self.root / 'a')
        self.assertEqual(TP.cache_path(TD.FolderDataset(self.root / 'link', 'us')),
                         TP.cache_path(TD.FolderDataset(self.root / 'a', 'us')))

    def test_upto_cuts_rows(self):
        p = write_folder(self.root / 'a').panel(upto=DAYS[1])
        self.assertEqual(list(p['days']), list(DAYS[:2]))
        self.assertEqual(p['close'].shape, (2, 3))

    def test_bounded_source_reads_later_symbols_without_parsing_future_rows(self):
        ds = write_folder(self.root / 'a', days=DAYS[:2])
        bounded = TD.FolderDataset(ds.root, ds.market, end=DAYS[1])
        original = bounded.panel()
        raw = ds.sub / 'bars_raw.csv.gz'
        header, *rows = gzip.decompress(raw.read_bytes()).splitlines(keepends=True)
        with gzip.open(raw, 'wb') as stream:
            stream.write(header)
            for code, records in groupby(rows, key=lambda row: row.split(b',', 1)[0]):
                stream.writelines(records)
                stream.write(code + f',{DAYS[2]},'.encode() + b'\xff\n')
        with gzip.open(ds.sub / 'actions.csv.gz', 'ab') as stream:
            stream.write(f'US.A,{DAYS[2]},'.encode() + b'\xff\n')
        actual = bounded.panel()
        self.assertEqual(actual['days'].tolist(), list(DAYS[:2]))
        np.testing.assert_array_equal(actual['close'], original['close'])
        self.assertEqual(actual['digest'], original['digest'])
        self.assertEqual(bounded.actions(), {})
        self.assertFalse(TP.CACHE.exists())

    def test_bounded_panel_ignores_future_corporate_actions(self):
        ds = write_folder(self.root / 'a', days=DAYS[:3])
        before = TD.FolderDataset(ds.root, ds.market, end=DAYS[1]).panel()
        with gzip.open(ds.sub / 'actions.csv.gz', 'at', encoding='utf-8') as stream:
            stream.write(f'US.A,{DAYS[2]},0.5,0\n')
        after = TD.FolderDataset(ds.root, ds.market, end=DAYS[1]).panel()
        self.assertEqual(after['digest'], before['digest'])
        np.testing.assert_array_equal(after['close'], before['close'])
        np.testing.assert_array_equal(after['open'], before['open'])
        np.testing.assert_array_equal(after['volume'], before['volume'])


class ProviderTests(unittest.TestCase):
    def test_snapshot_recovers_from_a_transient_page_timeout(self):
        from studies.trend_breakout import sources
        from urllib.parse import parse_qs, urlparse
        payload = json.dumps([dict(symbol='sh600000', open='10', high='10.4', low='9.9', trade='10.2',
                                   volume='1000', amount='10200', settlement='10')]).encode()
        calls = []

        def fetch(req, timeout):
            page = int(parse_qs(urlparse(req.full_url).query)['page'][0])
            calls.append(page)
            if page == 1 and calls.count(1) == 1:
                raise TimeoutError()
            return mock.Mock(read=mock.Mock(return_value=payload if page == 1 else b'[]'))

        with mock.patch.object(sources.urllib.request, 'urlopen', side_effect=fetch), \
                mock.patch.object(sources.time, 'sleep'):
            snap = PV.SinaProvider().snapshot(['SH.600000'])
        self.assertEqual(snap['SH.600000']['close'], 10.2)
        self.assertTrue(snap['SH.600000']['trading'])
        self.assertEqual(calls.count(1), 2)

    def test_opend_snapshot_isolates_unknown_stock_without_swallowing_other_errors(self):
        import types

        def fake_row(code):
            return types.SimpleNamespace(
                code=code, open_price=10.0, high_price=11.0, low_price=9.5, last_price=10.5,
                volume=1000.0, turnover=10500.0, prev_close_price=10.0,
                update_time='2026-11-24 16:00:00', suspension=False,
            )

        calls = []

        def fake_snapshot(batch):
            calls.append(list(batch))
            if 'HK.02922' in batch:
                return -1, '未知股票 02922'
            if 'HK.09999' in batch:
                return -1, 'unknown stock in request'
            return 0, types.SimpleNamespace(itertuples=lambda: [fake_row(c) for c in batch])

        prov = PV.OpenDProvider.__new__(PV.OpenDProvider)
        prov.market = 'hk'
        prov.ft = types.SimpleNamespace(RET_OK=0)
        prov.q = types.SimpleNamespace(get_market_snapshot=fake_snapshot)
        with mock.patch.object(PV.time, 'sleep'):
            out = prov.snapshot(['HK.00700', 'HK.02922', 'HK.09999', 'HK.00005'])
        self.assertEqual(sorted(out), ['HK.00005', 'HK.00700'])
        self.assertEqual(calls[0], ['HK.00700', 'HK.02922', 'HK.09999', 'HK.00005'])
        self.assertEqual(calls[1], ['HK.00700', 'HK.09999', 'HK.00005'])

        prov.q = types.SimpleNamespace(get_market_snapshot=lambda batch: (-1, 'rate limit exceeded'))
        with mock.patch.object(PV.time, 'sleep'), self.assertRaisesRegex(RuntimeError, 'rate limit exceeded'):
            prov.snapshot(['HK.00700'])


class LiveTests(Base):
    def test_cn_snapshot_gap_is_filled_from_verified_history(self):
        codes = tuple(f'US.T{i:02}' for i in range(20))
        last = {c: 13.0 + j for j, c in enumerate(codes)}
        price = last[codes[-1]] + 1
        fake = Fake(SESS, snap={c: snap(last[c] + 1, last[c]) for c in codes[:-1]},
                    hist={codes[-1]: [(codes[-1], '2026-10-19', price, price, price, price, 1000., price * 1000)]})
        with mock.patch(__name__ + '.CODES', codes):
            ds = self.live(fake, market='cn')
        report = ds.update(datetime.fromisoformat('2026-10-19T17:00:00+08:00'))
        self.assertEqual(report['history_recovered'], [codes[-1]])
        self.assertEqual(report['session_coverage'], {'2026-10-19': [20, 20]})
        self.assertEqual(float(ds.panel()['raw_close'][-1, -1]), price)
        self.assertEqual(fake.calls, ['snapshot', 'history'])

    def test_cn_unverifiable_snapshot_gap_is_not_committed(self):
        codes = tuple(f'US.T{i:02}' for i in range(20))
        last = {c: 13.0 + j for j, c in enumerate(codes)}
        fake = Fake(SESS, snap={c: snap(last[c] + 1, last[c]) for c in codes[:-1]})
        with mock.patch(__name__ + '.CODES', codes):
            ds = self.live(fake, market='cn')
        with self.assertRaisesRegex(RuntimeError, 'history disagrees with stored bar'):
            ds.update(datetime.fromisoformat('2026-10-19T17:00:00+08:00'))
        self.assertFalse(ds.dir.exists())

    def test_cn_invalid_snapshot_is_replaced_without_its_false_action(self):
        codes = tuple(f'US.T{i:02}' for i in range(20))
        last = {c: 13.0 + j for j, c in enumerate(codes)}
        quotes = {c: snap(last[c] + 1, last[c]) for c in codes}
        quotes[codes[0]].update(low=100., prev_close=6.5)
        price = last[codes[0]] + 1
        fake = Fake(SESS, snap=quotes,
                    hist={codes[0]: [(codes[0], '2026-10-19', price, price, price, price, 1000., price * 1000)]})
        with mock.patch(__name__ + '.CODES', codes):
            ds = self.live(fake, market='cn')
        report = ds.update(datetime.fromisoformat('2026-10-19T17:00:00+08:00'))
        self.assertEqual(report['history_recovered'], [codes[0]])
        self.assertEqual(report['rejected_bars'], [])
        self.assertEqual(report['actions'], 0)
        self.assertEqual(float(ds.panel()['raw_close'][-1, 0]), price)

    def test_cn_suspension_verified_from_history_stays_missing(self):
        codes = tuple(f'US.T{i:02}' for i in range(20))
        last = {c: 13.0 + j for j, c in enumerate(codes)}
        c, price = codes[-1], last[codes[-1]]
        fake = Fake(SESS, snap={c: snap(last[c] + 1, last[c]) for c in codes[:-1]},
                    hist={c: [(c, '2026-10-16', price, price, price, price, 1000., price * 1000)]})
        with mock.patch(__name__ + '.CODES', codes):
            ds = self.live(fake, market='cn')
        report = ds.update(datetime.fromisoformat('2026-10-19T17:00:00+08:00'))
        self.assertEqual(report['history_no_bar'], [c])
        self.assertEqual(report['session_coverage'], {'2026-10-19': [19, 20]})
        self.assertTrue(np.isnan(ds.panel()['raw_close'][-1, -1]))

    def test_action_retraction_preserves_original_and_invalidates_panel_cache(self):
        ds = self.live(Fake(SESS))
        ds.dir.mkdir(parents=True)
        path = ds.dir / 'actions.csv.gz'
        LV.append(path, [('US.A', '2026-10-15', .5, 0.)], LV.ACTION_COLUMNS)
        original, before = path.read_bytes(), ds.digest()
        p = ds.panel()
        self.assertAlmostEqual(float(p['close'][0, 0]), 5.)
        record = dict(code='US.A', ex_date='2026-10-15', factor_a=.5, factor_b=0., reason='verified error')
        (ds.dir / 'retracted_actions.jsonl').write_text(json.dumps(record) + '\n')
        self.assertNotEqual(ds.digest(), before)
        self.assertEqual(path.read_bytes(), original)
        self.assertAlmostEqual(float(ds.panel()['close'][0, 0]), 10.)

    def test_one_missing_session_comes_from_one_snapshot(self):
        last = {c: 10.0 + j + 3 for j, c in enumerate(CODES)}
        fake = Fake(SESS, snap={c: snap(last[c] + 1, last[c]) for c in CODES})
        ds = self.live(fake)
        r = ds.update(ny('2026-10-19', 17))
        self.assertEqual((r['method'], r['days'], r['rows'], r['actions']), ('snapshot', ['2026-10-19'], 3, 0))
        self.assertEqual((r['expected_last_day'], r['last_day'], r['status']),
                         ('2026-10-19', '2026-10-19', 'updated'))
        p = ds.panel()
        self.assertEqual(str(p['days'][-1]), '2026-10-19')
        self.assertAlmostEqual(float(p['close'][-1, 0]), 14.0)
        self.assertEqual(ds.update(ny('2026-10-19', 18))['method'], None)          # nothing missing now
        self.assertEqual(ds.update(ny('2026-10-20', 8))['missing'], [])            # next session not yet traded
        self.assertEqual(fake.calls, ['snapshot'])

    def test_nothing_before_the_session_closes(self):
        fake = Fake(SESS)
        ds = self.live(fake)
        self.assertEqual(ds.update(ny('2026-10-19', 12))['missing'], [])

    def test_split_is_read_from_the_previous_close(self):
        last = {c: 10.0 + j + 3 for j, c in enumerate(CODES)}
        snaps = {c: snap(last[c], last[c]) for c in CODES}
        snaps['US.A'] = snap(6.6, last['US.A'] / 2)              # 2-for-1 split on 10-19
        ds = self.live(Fake(SESS, snap=snaps))
        with mock.patch.object(LV, 'SNAP_MATCH', .5):           # 3 names here; thousands in a real list
            r = ds.update(ny('2026-10-19', 17))
        self.assertEqual(r['actions'], 1)
        acts = ds.actions()['US.A']
        self.assertEqual(acts[0][0], '2026-10-19')
        self.assertAlmostEqual(acts[0][1], .5)
        p = ds.panel()
        self.assertAlmostEqual(float(p['close'][-2, 0]), 6.5)    # 13 before the split, halved: no fake gap
        self.assertAlmostEqual(float(p['raw_close'][-2, 0]), 13.0)

    def test_snapshot_of_another_session_is_refused(self):
        snaps = {c: snap(20.0, 19.0) for c in CODES}            # previous closes match nothing we hold
        ds = self.live(Fake(SESS, snap=snaps))
        with self.assertRaises(RuntimeError):
            ds.update(ny('2026-10-19', 17))
        self.assertFalse((ds.dir / 'bars_raw.csv.gz').exists())

    def test_several_missing_sessions_use_history_and_check_the_overlap(self):
        last = {c: 10.0 + j + 3 for j, c in enumerate(CODES)}
        hist = {c: [(c, d, x, x, x, x, 1000, x * 1000) for d, x in
                    (('2026-10-16', last[c]), ('2026-10-19', last[c] + 1), ('2026-10-20', last[c] + 2))]
                for c in CODES}
        fake = Fake(SESS, hist=hist)
        ds = self.live(fake)
        r = ds.update(ny('2026-10-20', 17))
        self.assertEqual((r['method'], r['rows'], r['overlap_checked']), ('history', 6, 3))
        self.assertEqual([str(d) for d in ds.panel()['days'][-2:]], ['2026-10-19', '2026-10-20'])

    def test_history_that_rewrites_our_last_day_is_refused(self):
        hist = {c: [(c, '2026-10-16', 99, 99, 99, 99, 1, 99), (c, '2026-10-19', 1, 1, 1, 1, 1, 1)] for c in CODES}
        ds = self.live(Fake(SESS, hist=hist))
        with self.assertRaises(RuntimeError):
            ds.update(ny('2026-10-20', 12))

    def test_while_today_trades_yesterday_comes_from_history(self):
        last = {c: 10.0 + j + 3 for j, c in enumerate(CODES)}
        hist = {c: [(c, '2026-10-16', last[c], last[c], last[c], last[c], 1, 1),
                    (c, '2026-10-19', 1, 1, 1, 1, 1, 1)] for c in CODES}
        fake = Fake(SESS, snap={c: snap(1, last[c]) for c in CODES}, hist=hist)
        ds = self.live(fake)
        self.assertEqual(ds.update(ny('2026-10-20', 11))['method'], 'history')    # a snapshot shows today now
        self.assertEqual(fake.calls, ['history'])

    def test_missing_latest_session_is_rejected_before_any_cache_write(self):
        hist = {c: [(c, '2026-10-19', 15, 15, 15, 15, 1000, 15000)] for c in CODES}
        latest_only = {c: [(c, '2026-10-20', 15, 15, 15, 15, 1000, 15000)] for c in CODES}
        for i, available in enumerate(({}, hist, latest_only)):
            with self.subTest(case=i):
                fake = Fake(SESS, hist=available)
                base = write_folder(self.root / f'rel-{i}')
                ds = TD.LiveDataset(base, self.root / f'live-{i}', provider=lambda: anchored(fake, base))
                before = ds.digest()
                with self.assertRaisesRegex(RuntimeError, 'no trading bars for completed sessions'):
                    ds.update(ny('2026-10-20', 17))
                self.assertEqual(ds.digest(), before)
                self.assertFalse(ds.dir.exists())
                self.assertEqual(ds.log(), [])

    def test_empty_calendar_is_not_mistaken_for_a_holiday(self):
        ds = self.live(Fake([]))
        with self.assertRaisesRegex(RuntimeError, 'calendar omits stored session'):
            ds.update(ny('2026-10-20', 17))
        self.assertFalse(ds.dir.exists())

    def test_weekends_and_calendar_holidays_keep_last_completed_session(self):
        fake = Fake(['2026-10-16'])
        ds = self.live(fake)
        for day in ('2026-10-17', '2026-10-18', '2026-10-19'):
            r = ds.update(ny(day, 17))
            self.assertEqual((r['expected_last_day'], r['last_day'], r['status']),
                             ('2026-10-16', '2026-10-16', 'current'))
        self.assertEqual(fake.calls, [])
        self.assertFalse(ds.dir.exists())

    def test_severely_incomplete_history_cannot_mark_session_current(self):
        hist = {'US.A': [('US.A', day, 15, 15, 15, 15, 1000, 15000)
                         for day in ('2026-10-19', '2026-10-20')]}
        ds = self.live(Fake(SESS, hist=hist))
        with self.assertRaisesRegex(RuntimeError, 'insufficient trading-name coverage'):
            ds.update(ny('2026-10-20', 17))
        self.assertFalse(ds.dir.exists())

    def test_coverage_allows_one_suspension_in_twenty_previous_trading_names(self):
        codes = tuple(f'US.T{i}' for i in range(20))
        hist = {c: [(c, day, 15, 15, 15, 15, 1000, 15000)
                    for day in ('2026-10-19', '2026-10-20')] for c in codes[:19]}
        with mock.patch(__name__ + '.CODES', codes):
            ds = self.live(Fake(SESS, hist=hist))
        report = ds.update(ny('2026-10-20', 17))
        self.assertEqual(report['session_rows'], {'2026-10-19': 19, '2026-10-20': 19})
        self.assertEqual(report['session_coverage'], {'2026-10-19': [19, 20], '2026-10-20': [19, 20]})
        self.assertEqual(report['n_failed'], 1)

    def test_coverage_rejects_two_missing_of_twenty_previous_trading_names(self):
        codes = tuple(f'US.T{i}' for i in range(20))
        hist = {c: [(c, day, 15, 15, 15, 15, 1000, 15000)
                    for day in ('2026-10-19', '2026-10-20')] for c in codes[:18]}
        with mock.patch(__name__ + '.CODES', codes):
            ds = self.live(Fake(SESS, hist=hist))
        with self.assertRaisesRegex(RuntimeError, 'insufficient trading-name coverage'):
            ds.update(ny('2026-10-20', 17))
        self.assertFalse(ds.dir.exists())

    def test_duplicate_bars_cannot_inflate_coverage(self):
        row = ('US.A', '2026-10-19', 15, 15, 15, 15, 1000, 15000)
        ds = self.live(Fake(SESS, hist={'US.A': [row] * 100}))
        with self.assertRaisesRegex(RuntimeError, 'duplicate provider bar'):
            ds.update(ny('2026-10-20', 11))
        self.assertFalse(ds.dir.exists())

    def test_coverage_baseline_excludes_previously_nontrading_names(self):
        codes = tuple(f'US.T{i}' for i in range(20))
        active = set(codes[:10])
        hist = {c: [(c, day, 15, 15, 15, 15, 1000, 15000)
                    for day in ('2026-10-19', '2026-10-20')] for c in active}
        with mock.patch(__name__ + '.CODES', codes):
            ds = self.live(Fake(SESS, hist=hist))
        previous = ds.panel()
        for j, c in enumerate(previous['codes']):
            if c not in active:
                previous['volume'][-1, j] = 0
        with mock.patch.object(ds, 'panel', return_value=previous):
            report = ds.update(ny('2026-10-20', 17))
        self.assertEqual(report['session_coverage'], {'2026-10-19': [10, 10], '2026-10-20': [10, 10]})

    def test_invalid_latest_bar_cannot_advance_last_day(self):
        ds = self.live(Fake(SESS, hist={'US.A': [('US.A', '2026-10-19', 15, 15, 15, float('nan'), 1, 15)]}))
        with self.assertRaisesRegex(RuntimeError, 'no trading bars'):
            ds.update(ny('2026-10-20', 11))
        self.assertFalse(ds.dir.exists())

    def test_invalid_snapshot_is_quarantined_without_price_or_action_fabrication(self):
        codes = tuple(f'US.T{i}' for i in range(20))
        cases = (dict(open=0., high=0., low=0.), dict(close=float('nan')),
                 dict(volume=-1.), dict(turnover=float('inf')), dict(low=100.), dict(close=None),
                 dict(prev_close=float('nan')), dict(prev_close=0.))
        for i, invalid in enumerate(cases):
            with self.subTest(invalid=invalid), mock.patch(__name__ + '.CODES', codes):
                base = write_folder(self.root / f'rel-{i}')
                snaps = {c: snap(14. + j, 13. + j) for j, c in enumerate(codes)}
                snaps[codes[0]].update(prev_close=6.5)
                snaps[codes[0]].update(invalid)
                ds = TD.LiveDataset(base, self.root / f'live-{i}',
                                    provider=lambda: Fake(SESS, snap=snaps))
                report = ds.update(ny('2026-10-19', 17))
                self.assertEqual(report['session_coverage'], {'2026-10-19': [19, 20]})
                self.assertEqual((report['rows'], report['actions']), (19, 0))
                rejected = report['rejected_bars']
                self.assertEqual([(r['code'], r['day']) for r in rejected], [(codes[0], '2026-10-19')])
                json.dumps(report, allow_nan=False)
                panel = ds.panel()
                self.assertTrue(np.isnan(panel['close'][-1, 0]))
                self.assertFalse(ds.actions())
                self.assertEqual(ds.update(ny('2026-10-19', 18))['rejected_bars'], rejected)

    def test_invalid_history_is_quarantined_and_still_counts_against_coverage(self):
        codes = tuple(f'US.T{i}' for i in range(20))
        hist = {c: [(c, '2026-10-19', 15., 15., 15., 15., 1000., 15000.)] for c in codes}
        hist[codes[0]] = [(codes[0], '2026-10-19', 0., 0., 0., 9.97, 6., 60.)]
        with mock.patch(__name__ + '.CODES', codes):
            ds = self.live(Fake(SESS, hist=hist))
        report = ds.update(ny('2026-10-20', 11))
        self.assertEqual(report['rows'], 19)
        self.assertEqual(len(report['rejected_bars']), 1)
        hist[codes[1]] = [(codes[1], '2026-10-19', 15., 15., 15., float('nan'), 1000., 15000.)]
        with mock.patch(__name__ + '.CODES', codes):
            base = write_folder(self.root / 'other')
        ds = TD.LiveDataset(base, self.root / 'other-live', provider=lambda: anchored(Fake(SESS, hist=hist), base))
        with self.assertRaisesRegex(RuntimeError, 'insufficient trading-name coverage'):
            ds.update(ny('2026-10-20', 11))
        self.assertFalse(ds.dir.exists())

    def test_malformed_provider_numbers_remain_invalid(self):
        for value in (None, '', 'bad'):
            self.assertTrue(np.isnan(PV.number(value)))
        self.assertEqual(PV.number('9.97'), 9.97)

    def test_old_invalid_cache_is_quarantined_and_checked_without_rewriting_source(self):
        codes = tuple(f'US.T{i}' for i in range(20))
        with mock.patch(__name__ + '.CODES', codes):
            ds = self.live(Fake(SESS))
        ds.dir.mkdir(parents=True)
        rows = [(c, '2026-10-19', 15., 15., 15., 15., 1000., 15000.) for c in codes]
        rows[0] = (codes[0], '2026-10-19', 0., 0., 0., 9.97, 6., 60.)
        LV.append(ds.dir / 'bars_raw.csv.gz', rows, LV.COLUMNS)
        original = (ds.dir / 'bars_raw.csv.gz').read_bytes()
        with self.assertRaisesRegex(RuntimeError, 'no completed update record'):
            ds.update(ny('2026-10-19', 18))
        (ds.dir / 'log.json').write_text(json.dumps([dict(days=['2026-10-19'])]))
        report = ds.update(ny('2026-10-19', 18))
        self.assertEqual(report['session_coverage'], {'2026-10-19': [19, 20]})
        self.assertEqual(report['rejected_bars'][0]['code'], codes[0])
        self.assertTrue(np.isnan(ds.panel()['close'][-1, 0]))
        self.assertEqual((ds.dir / 'bars_raw.csv.gz').read_bytes(), original)


class ReviewBoundaryTests(unittest.TestCase):
    """2026-10-25 strategy review R07: no relabelled snapshot, no agreement claimed on nothing compared."""

    def test_snapshot_dated_another_session_is_rejected(self):
        class Snap:
            @staticmethod
            def snapshot(codes):
                return {'US.A': dict(open=10, high=10, low=10, close=10, volume=1, turnover=10, prev_close=10,
                                     trading=True, time='2026-10-15 16:00:00'),
                        'US.B': dict(open=11, high=11, low=11, close=11, volume=1, turnover=11, prev_close=11,
                                     trading=True, time='2026-10-19 16:00:00')}
        rows, _, check = LV.LiveDataset.from_snapshot(Snap, ['US.A', 'US.B'], '2026-10-19',
                                                      {'US.A': ('2026-10-16', 10), 'US.B': ('2026-10-16', 11)})
        self.assertEqual([r[0] for r in rows], ['US.B'])
        self.assertEqual(check['rejected_bars'][0]['reason'], 'quote dated 2026-10-15')

    def test_previous_close_after_gap_cannot_be_fabricated_as_a_split(self):
        class Snap:
            @staticmethod
            def snapshot(codes):
                return {'US.A': snap(12., 11.), 'US.B': snap(10., 10.)}
        rows, actions, check = LV.LiveDataset.from_snapshot(
            Snap, ['US.A', 'US.B'], '2026-10-20',
            {'US.A': ('2026-10-16', 10.), 'US.B': ('2026-10-19', 10.)}, previous_day='2026-10-19')
        self.assertEqual([r[0] for r in rows], ['US.B'])
        self.assertEqual(actions, [])
        self.assertEqual(check['rejected_bars'][0]['code'], 'US.A')

    def test_history_without_the_anchor_day_is_refused(self):
        class NoOverlap:
            @staticmethod
            def history(codes, start, end):
                yield 'US.A', [('US.A', '2026-10-19', 10, 10, 10, 10, 1, 10)], []
        with self.assertRaisesRegex(RuntimeError, 'no bar on 2026-10-16'):
            LV.LiveDataset.from_history(NoOverlap, ['US.A'], '2026-10-16', ['2026-10-19'], {'US.A': 10})


class ApiTests(Base):
    def test_mode_switch_and_provisional_bars_are_not_stored(self):
        write_folder(self.root / 'data' / 'trader-data-v1')
        last = {c: 10.0 + j + 3 for j, c in enumerate(CODES)}
        fake = Fake(SESS, snap={c: snap(last[c] + 5, last[c]) for c in CODES})
        with mock.patch.object(TD, 'ROOT', self.root), mock.patch.object(TD, 'LIVE_ROOT', self.root / 'live'), \
                mock.patch.object(PV, 'get', lambda m: fake):
            with mock.patch.dict(os.environ, {'TRADER_DATA_MODE': 'frozen'}):
                self.assertIsInstance(TD.dataset('us'), TD.FolderDataset)
                self.assertEqual(str(TD.load('us')['days'][-1]), DAYS[-1])
            with mock.patch.dict(os.environ, {'TRADER_DATA_MODE': 'live'}):
                self.assertIsInstance(TD.dataset('us'), TD.LiveDataset)
                p = TD.load('us', update=False, provisional=True, now=ny('2026-10-19', 15))
                self.assertEqual(str(p['days'][-1]), '2026-10-19')
                self.assertFalse((self.root / 'live' / 'trader-data-v1' / 'us' / 'bars_raw.csv.gz').exists())
            with self.assertRaises(ValueError):
                TD.resolve_mode('paper')



class BenchmarkOverlayTests(unittest.TestCase):
    """supplemental.benchmark / benchmark_ohlc: frozen mode reads only the release; live mode fills the days the
    release lacks from LIVE_BENCHMARKS and never lets a live row replace a frozen one."""

    def setUp(self):
        from studies.trader_data import supplemental as S
        self.S = S
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / 'frozen').mkdir()
        (root / 'live').mkdir()
        (root / 'frozen' / 'US.SYN.csv').write_text(
            'time_key,open,high,low,close,volume,turnover\n'
            '2026-10-15 00:00:00,1,11,9,10,0,0\n2026-10-16 00:00:00,1,12,10,11,0,0\n', encoding='utf-8')
        (root / 'live' / 'US.SYN.csv').write_text(
            'time_key,open,high,low,close\n2026-10-16,1,99,98,98.5\n2026-10-19,1,13,11,12\n', encoding='utf-8')
        (root / 'live' / 'US.ONLY.csv').write_text('time_key,open,high,low,close\n2026-10-19,1,3,1,2\n',
                                                   encoding='utf-8')
        self.patch = mock.patch.multiple(S, ROOT=root, BENCHMARKS=root / 'frozen', LIVE_BENCHMARKS=root / 'live')
        self.patch.start()
        self.days = ['2026-10-15', '2026-10-16', '2026-10-19', '2026-10-20']

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_frozen_mode_is_the_release_only(self):
        values, sources = self.S.benchmark('US.SYN', self.days)
        np.testing.assert_array_equal(values, [10, 11, np.nan, np.nan])
        self.assertEqual(list(sources), ['frozen/US.SYN.csv'])
        bars, _ = self.S.benchmark_ohlc('US.SYN', self.days, 'frozen')
        np.testing.assert_array_equal(bars['high'], [11, 12, np.nan, np.nan])
        with self.assertRaises(FileNotFoundError):
            self.S.benchmark('US.ONLY', self.days)

    def test_live_mode_overlays_missing_days_with_frozen_precedence(self):
        values, sources = self.S.benchmark('US.SYN', self.days, 'live')
        np.testing.assert_array_equal(values, [10, 11, 12, np.nan])     # 2026-10-16 stays frozen (11, not 98.5)
        self.assertEqual(sorted(sources), ['frozen/US.SYN.csv', 'live/US.SYN.csv'])
        bars, _ = self.S.benchmark_ohlc('US.SYN', self.days, 'live')
        np.testing.assert_array_equal(bars['close'], [10, 11, 12, np.nan])
        np.testing.assert_array_equal(bars['high'], [11, 12, 13, np.nan])
        np.testing.assert_array_equal(bars['low'], [9, 10, 11, np.nan])
        only, _ = self.S.benchmark('US.ONLY', self.days, 'live')
        np.testing.assert_array_equal(only, [np.nan, np.nan, 2, np.nan])

    def test_mode_is_validated(self):
        with self.assertRaises(ValueError):
            self.S.benchmark_ohlc('US.SYN', self.days, 'paper')



class BenchmarkRefreshTests(unittest.TestCase):
    def test_splice_appends_only_after_a_matching_anchor(self):
        from studies.trader_data import benchmarks_live as BL
        rows = {'2026-11-19': dict(close='10.0'), '2026-11-20': dict(close='11.0')}
        fetched = [('US.X', '2026-11-19', 1, 2, 0.5, 10.0), ('US.X', '2026-11-20', 1, 12, 10, 11.0),
                   ('US.X', '2026-11-23', 11, 13, 10.5, 12.5)]
        add = BL.splice(rows, fetched)
        self.assertEqual(list(add), ['2026-11-23'])
        self.assertEqual(float(add['2026-11-23']['close']), 12.5)
        self.assertEqual(float(add['2026-11-23']['high']), 13.0)
        moved = [(c, d, o, h, l, x * 0.99) for c, d, o, h, l, x in fetched]       # vendor re-adjusted history
        with self.assertRaises(ValueError):
            BL.splice(rows, moved)
        with self.assertRaises(ValueError):
            BL.splice(rows, fetched[2:])                                          # no anchor session

    def test_partial_failure_then_retry_keeps_metadata_in_step_with_the_files(self):
        import tempfile
        from datetime import datetime
        from pathlib import Path
        from studies.trader_data import benchmarks_live as BL
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {}
            for name in ('US.A.csv', 'US.B.csv'):
                (root / name).write_text('time_key,open,high,low,close\n2026-11-20,1.0,2.0,0.5,10.0\n',
                                         encoding='utf-8')
                files[name] = dict(rows=1, first='2026-11-20', last='2026-11-20', kind='qfq',
                                   sha256=BL.sha(root / name))
            (root / 'metadata.json').write_text(json.dumps(dict(files=files)), encoding='utf-8')
            bars = {code: [(code, '2026-11-20', 1, 2, .5, 10.), (code, '2026-11-23', 10, 11, 9, 10.5),
                           (code, '2026-11-24', 10, 12, 9, 11.)] for code in ('US.A', 'US.B')}

            class Source:
                def __init__(self, broken):
                    self.broken = broken

                def bars(self, codes, start, end):
                    for code in codes:
                        if code in self.broken:
                            yield code, None, [r for r in bars[code] if r[1] != '2026-11-20']   # no anchor
                        else:
                            yield code, None, [r for r in bars[code] if r[1] <= end]
            before_close = datetime(2026, 11, 24, 15, 0, tzinfo=BL.NEW_YORK)     # 11-24 not finished yet
            with mock.patch.object(BL, 'LIVE_BENCHMARKS', root):
                with self.assertRaises(ValueError):
                    BL.refresh(Source({'US.B'}), now=before_close)
                meta = json.loads((root / 'metadata.json').read_text(encoding='utf-8'))
                self.assertEqual((meta['files']['US.A.csv']['last'], meta['files']['US.A.csv']['rows']),
                                 ('2026-11-23', 2))                    # A appended before B failed: recorded
                self.assertEqual(meta['files']['US.A.csv']['sha256'], BL.sha(root / 'US.A.csv'))
                self.assertEqual(BL.refresh(Source(set()), now=before_close), {'US.A.csv': 0, 'US.B.csv': 1})
                meta = json.loads((root / 'metadata.json').read_text(encoding='utf-8'))
                for name in files:
                    info = meta['files'][name]
                    self.assertEqual((info['last'], info['rows'], info['sha256']),
                                     ('2026-11-23', 2, BL.sha(root / name)))
                self.assertEqual(BL.status(), {'US.A.csv': '2026-11-23', 'US.B.csv': '2026-11-23'})


class UnifiedBenchmarksTests(unittest.TestCase):
    """Official unified daily-K benchmark ETF API (`studies.trader_data.benchmarks`): frozen/live separation,
    strict causal `end=` truncation on both values and digest, NaN on missing/provisional sessions, and input checks."""

    def setUp(self):
        from studies.trader_data import benchmarks as B
        self.B = B
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / 'frozen').mkdir()
        (self.root / 'live').mkdir()
        (self.root / 'frozen' / 'US.QQQ.csv').write_text(
            'time_key,open,high,low,close,volume,turnover\n'
            '2026-10-15 00:00:00,499,502,498,500,1000,5e5\n'
            '2026-10-16 00:00:00,500,505,499,504,1000,5e5\n', encoding='utf-8')
        (self.root / 'frozen' / 'actions.csv').write_text('code,ex_date,factor_a,factor_b\n', encoding='utf-8')
        (self.root / 'live' / 'US.QQQ.csv').write_text(
            'time_key,open,high,low,close\n'
            '2026-10-16,1,999,998,998.5\n'
            '2026-10-19,505,510,504,508\n'
            '2026-10-20,509,515,507,512\n', encoding='utf-8')
        (self.root / 'live' / 'actions.csv').write_text('code,ex_date,factor_a,factor_b\n', encoding='utf-8')
        self.patch = mock.patch.multiple(
            B, ROOT=self.root, BENCHMARKS=self.root / 'frozen', LIVE_BENCHMARKS=self.root / 'live'
        )
        self.patch.start()
        self.days = ['2026-10-15', '2026-10-16', '2026-10-19', '2026-10-20', '2026-10-21']

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_frozen_never_reads_live_and_normalizes_symbol(self):
        vals, src = self.B.benchmark('QQQ', self.days, mode='frozen')
        np.testing.assert_array_equal(vals, [500.0, 504.0, np.nan, np.nan, np.nan])
        self.assertEqual(list(src), ['frozen/US.QQQ.csv'])
        self.assertEqual(self.B.available('frozen'), ('US.QQQ',))

    def test_live_overlay_frozen_precedence_and_provisional_nan(self):
        ohlc, src = self.B.benchmark_ohlc('US.QQQ', self.days, mode='live')
        np.testing.assert_array_equal(ohlc['close'], [500.0, 504.0, 508.0, 512.0, np.nan])
        np.testing.assert_array_equal(ohlc['high'], [502.0, 505.0, 510.0, 515.0, np.nan])
        self.assertEqual(sorted(src), ['frozen/US.QQQ.csv', 'live/US.QQQ.csv'])

    def test_causal_end_truncation_isolates_future_rows_and_digest(self):
        days_cut = ['2026-10-15', '2026-10-16', '2026-10-19']
        bars_before, dig_before = self.B.benchmarks(days_cut, symbols=('US.QQQ',), mode='live', end='2026-10-19')
        # Appending future live bars strictly after 2026-10-19 MUST NOT alter values or causal digest!
        with (self.root / 'live' / 'US.QQQ.csv').open('a', encoding='utf-8') as fh:
            fh.write('2026-10-22,520,530,519,528\n2026-10-23,530,540,528,535\n')
        bars_after, dig_after = self.B.benchmarks(days_cut, symbols=('US.QQQ',), mode='live', end='2026-10-19')
        self.assertEqual(dig_before, dig_after)
        for k in ('open', 'high', 'low', 'close'):
            np.testing.assert_array_equal(bars_before['US.QQQ'][k], bars_after['US.QQQ'][k])
        # Cutoff <= 2026-10-16 excludes live file even in live mode (zero rows <= end from live).
        _, src_cut = self.B.benchmark('US.QQQ', ['2026-10-15', '2026-10-16'], mode='live', end='2026-10-16')
        self.assertEqual(list(src_cut), ['frozen/US.QQQ.csv'])

    def test_rejects_bad_code_end_and_mode(self):
        for bad_code in ('', '../US.QQQ', 'US/QQQ', 'US.QQQ;rm'):
            with self.assertRaises(ValueError):
                self.B.normalize_code(bad_code)
        with self.assertRaises(ValueError):
            self.B.benchmark('US.QQQ', self.days, end='20261016')
        with self.assertRaises(ValueError):
            self.B.benchmark('US.QQQ', self.days, mode='paper')

    def test_pre_adjustment_truncation_ignores_post_cutoff_dividends_and_splits(self):
        # Raw bars through 2026-10-16 + an in-window dividend on 2025-12-22; then add post-cutoff 2026 cash dividend
        # & split into actions.csv — with end='2025-12-31', bars AND causal digest MUST remain bit-for-bit identical.
        (self.root / 'frozen' / 'US.QQQ.csv').write_text(
            'time_key,open,high,low,close,volume,turnover\n'
            '2025-12-19,500,505,498,502,1000,5e5\n'
            '2025-12-22,501,506,499,504,1000,5e5\n'
            '2025-12-31,510,515,508,512,1000,5e5\n'
            '2026-03-23,250,255,248,252,2000,5e5\n', encoding='utf-8')
        (self.root / 'frozen' / 'actions.csv').write_text(
            'code,ex_date,factor_a,factor_b\n'
            'US.QQQ,2025-12-22,0.998,0.0\n', encoding='utf-8')
        days_cut = ['2025-12-19', '2025-12-22', '2025-12-31']
        bars_before, dig_before = self.B.benchmarks(days_cut, symbols=('US.QQQ',), mode='frozen', end='2025-12-31')
        # 2025-12-19 is adjusted by 0.998, while 2025-12-22 and 2025-12-31 are unscaled (=1.0)
        self.assertAlmostEqual(bars_before['US.QQQ']['close'][0], 502.0 * 0.998, places=9)
        self.assertAlmostEqual(bars_before['US.QQQ']['close'][1], 504.0, places=9)
        # Append a 2026 cash dividend and a 2:1 split strictly after 2025-12-31
        with (self.root / 'frozen' / 'actions.csv').open('a', encoding='utf-8') as fh:
            fh.write('US.QQQ,2026-03-23,0.5,0.0\nUS.QQQ,2026-06-22,0.995,-1.25\n')
        bars_after, dig_after = self.B.benchmarks(days_cut, symbols=('US.QQQ',), mode='frozen', end='2025-12-31')
        self.assertEqual(dig_before, dig_after)
        for k in ('open', 'high', 'low', 'close'):
            np.testing.assert_array_equal(bars_before['US.QQQ'][k], bars_after['US.QQQ'][k])
        # Full window including 2026-03-23 DOES apply the 0.5 split to pre-2026-03-23 bars
        full, _ = self.B.benchmarks(days_cut + ['2026-03-23'], symbols=('US.QQQ',), mode='frozen', end='2026-03-23')
        self.assertAlmostEqual(full['US.QQQ']['close'][2], 512.0 * 0.5, places=9)

    def test_live_refresh_syncs_finished_split_actions_and_adjusts_benchmark_tier(self):
        from datetime import datetime
        from studies.trader_data import benchmarks_live as BL
        from studies.trader_replication import regime as RG
        # Frozen ends 2026-11-19..20 (raw closes 98, 100); live appends a 2:1 split on 2026-11-23 (raw 50)
        # AND source advertises an unfinished future action on 2026-11-24 that MUST NOT be written yet!
        (self.root / 'frozen' / 'US.QQQ.csv').write_text(
            'time_key,open,high,low,close,volume,turnover\n'
            '2026-11-19,97,99,96,98,1000,1e5\n'
            '2026-11-20,99,101,98,100,1000,1e5\n', encoding='utf-8')
        (self.root / 'frozen' / 'actions.csv').write_text('code,ex_date,factor_a,factor_b\n', encoding='utf-8')
        live_csv = self.root / 'live' / 'US.QQQ.csv'
        live_csv.write_text('time_key,open,high,low,close\n2026-11-20,99,101,98,100\n', encoding='utf-8')
        (self.root / 'live' / 'actions.csv').write_text('code,ex_date,factor_a,factor_b\n', encoding='utf-8')
        (self.root / 'live' / 'metadata.json').write_text(json.dumps({
            'anchor': '2026-11-20',
            'basis': 'raw_plus_actions',
            'files': {'US.QQQ.csv': {'rows': 1, 'first': '2026-11-20', 'last': '2026-11-20',
                                     'anchor': '2026-11-20', 'kind': 'raw', 'sha256': BL.sha(live_csv)}},
        }), encoding='utf-8')

        class SplitSource:
            def bars(self, codes, start, end):
                raw = [('US.QQQ', '2026-11-20', 99, 101, 98, 100), ('US.QQQ', '2026-11-23', 50, 51, 49, 50)]
                qfq = [('US.QQQ', '2026-11-20', 49.5, 50.5, 49, 50), ('US.QQQ', '2026-11-23', 50, 51, 49, 50)]
                yield 'US.QQQ', raw, qfq

            def actions(self, code, raw=None, qfq=None):
                return [('US.QQQ', '2026-11-23', 0.5, 0.0), ('US.QQQ', '2026-11-24', 0.99, 0.0)]

        after_close_23 = datetime(2026, 11, 23, 17, 0, tzinfo=BL.NEW_YORK)
        with mock.patch.object(BL, 'LIVE_BENCHMARKS', self.root / 'live'):
            added = BL.refresh(SplitSource(), now=after_close_23)
        self.assertEqual(added, {'US.QQQ.csv': 1})
        meta = json.loads((self.root / 'live' / 'metadata.json').read_text(encoding='utf-8'))
        self.assertEqual(meta['actions_rows'], 1)  # 11-24 unfinished action excluded!
        days = ['2026-11-19', '2026-11-20', '2026-11-23']
        closes, _ = self.B.benchmark('US.QQQ', days, mode='live')
        np.testing.assert_allclose(closes, [49.0, 50.0, 50.0], rtol=1e-12)
        # Properly split-adjusted [49, 50, 50] is ABOVE its 50 EMA -> single-index tier is 0 (not false weak 1!)
        tier = RG.benchmark_tier(dict(days=days, benchmarks={'US.QQQ': {'close': closes}}), symbols=('qqq',))
        self.assertEqual(int(tier[-1]), 0)
        # Also verify fallback ratio inference when a source has no .actions() method
        inferred = BL.infer_actions_from_bars(
            'US.QQQ',
            [('US.QQQ', '2026-11-20', 99, 101, 98, 100), ('US.QQQ', '2026-11-23', 50, 51, 49, 50)],
            [('US.QQQ', '2026-11-20', 49.5, 50.5, 49, 50), ('US.QQQ', '2026-11-23', 50, 51, 49, 50)],
        )
        self.assertEqual(len(inferred), 1)
        self.assertEqual(inferred[0][:2], ('US.QQQ', '2026-11-23'))
        self.assertAlmostEqual(inferred[0][2], 0.5, places=9)

    def test_live_refresh_aborts_before_publishing_bar_on_action_error_and_replaces_inferred_dividend(self):
        from datetime import datetime
        from studies.trader_data import benchmarks_live as BL
        (self.root / 'frozen' / 'US.QQQ.csv').write_text(
            'time_key,open,high,low,close,volume,turnover\n'
            '2026-11-19,97,99,96,98,1000,1e5\n'
            '2026-11-20,99,101,98,100,1000,1e5\n', encoding='utf-8')
        (self.root / 'frozen' / 'actions.csv').write_text('code,ex_date,factor_a,factor_b\n', encoding='utf-8')
        live_csv = self.root / 'live' / 'US.QQQ.csv'
        live_csv.write_text('time_key,open,high,low,close\n2026-11-20,99,101,98,100\n', encoding='utf-8')
        (self.root / 'live' / 'actions.csv').write_text('code,ex_date,factor_a,factor_b\n', encoding='utf-8')
        (self.root / 'live' / 'metadata.json').write_text(json.dumps({
            'anchor': '2026-11-20',
            'basis': 'raw_plus_actions',
            'files': {'US.QQQ.csv': {'rows': 1, 'first': '2026-11-20', 'last': '2026-11-20',
                                     'anchor': '2026-11-20', 'kind': 'raw', 'sha256': BL.sha(live_csv)}},
        }), encoding='utf-8')
        after_close_23 = datetime(2026, 11, 23, 17, 0, tzinfo=BL.NEW_YORK)

        # 1) Transient get_rehab failure MUST NOT append the split bar or advance metadata.last!
        class FailingActionsSource:
            def bars(self, codes, start, end):
                yield 'US.QQQ', [('US.QQQ', '2026-11-20', 99, 101, 98, 100),
                                 ('US.QQQ', '2026-11-23', 50, 51, 49, 50)], None

            def actions(self, code, raw=None, qfq=None):
                raise RuntimeError('transient get_rehab error')

        with mock.patch.object(BL, 'LIVE_BENCHMARKS', self.root / 'live'):
            with self.assertRaises(RuntimeError):
                BL.refresh(FailingActionsSource(), now=after_close_23)
            self.assertEqual(BL.status()['US.QQQ.csv'], '2026-11-20')
            closes, _ = self.B.benchmark('US.QQQ', ['2026-11-19', '2026-11-20', '2026-11-23'], mode='live')
            np.testing.assert_allclose(closes[:2], [98.0, 100.0])
            self.assertTrue(np.isnan(closes[2]))

        # 2) Fallback ratio inference for $0.75 dividend followed by official additive factor_b=-0.75
        # MUST replace (not stack) the same (code, ex_date) so prior close is 99.25, never double-adjusted 98.505625!
        class FallbackDivSource:
            def bars(self, codes, start, end):
                raw = [('US.QQQ', '2026-11-20', 99, 101, 98, 100.0), ('US.QQQ', '2026-11-23', 99, 100, 98.5, 99.25)]
                qfq = [('US.QQQ', '2026-11-20', 98.2575, 100.2425, 97.265, 99.25),
                       ('US.QQQ', '2026-11-23', 99, 100, 98.5, 99.25)]
                yield 'US.QQQ', raw, qfq

        class OfficialDivSource(FallbackDivSource):
            def actions(self, code, raw=None, qfq=None):
                return [('US.QQQ', '2026-11-23', 1.0, -0.75)]

        with mock.patch.object(BL, 'LIVE_BENCHMARKS', self.root / 'live'):
            BL.refresh(FallbackDivSource(), now=after_close_23)
            BL.refresh(OfficialDivSource(), now=after_close_23)
            meta = json.loads((self.root / 'live' / 'metadata.json').read_text(encoding='utf-8'))
            self.assertEqual(meta['actions_rows'], 1)
            closes2, _ = self.B.benchmark('US.QQQ', ['2026-11-20', '2026-11-23'], mode='live')
            np.testing.assert_allclose(closes2, [99.25, 99.25], rtol=1e-12)

    def test_raw_only_fallback_refresh_without_qfq_and_missing_actions_file_both_fail_closed(self):
        from datetime import datetime
        from studies.trader_data import benchmarks_live as BL
        # 1) Missing actions.csv in frozen (or live) directory MUST raise FileNotFoundError (never silent unadjusted)!
        (self.root / 'frozen' / 'actions.csv').unlink()
        with self.assertRaises(FileNotFoundError):
            self.B.benchmark('US.QQQ', ['2026-10-15', '2026-10-16'], mode='frozen')
        (self.root / 'frozen' / 'actions.csv').write_text('code,ex_date,factor_a,factor_b\n', encoding='utf-8')
        (self.root / 'live' / 'actions.csv').unlink()
        with self.assertRaises(FileNotFoundError):
            self.B.benchmark('US.QQQ', ['2026-10-15', '2026-10-19'], mode='live')
        (self.root / 'live' / 'actions.csv').write_text('code,ex_date,factor_a,factor_b\n', encoding='utf-8')

        # 2) Raw-only fallback source lacking both .actions() and paired qfq MUST refuse to publish split bars!
        live_csv = self.root / 'live' / 'US.QQQ.csv'
        live_csv.write_text('time_key,open,high,low,close\n2026-11-20,99,101,98,100\n', encoding='utf-8')
        (self.root / 'live' / 'metadata.json').write_text(json.dumps({
            'anchor': '2026-11-20',
            'basis': 'raw_plus_actions',
            'files': {'US.QQQ.csv': {'rows': 1, 'first': '2026-11-20', 'last': '2026-11-20',
                                     'anchor': '2026-11-20', 'kind': 'raw', 'sha256': BL.sha(live_csv)}},
        }), encoding='utf-8')

        class RawOnlySource:
            def bars(self, codes, start, end):
                yield 'US.QQQ', [('US.QQQ', '2026-11-20', 99, 101, 98, 100),
                                 ('US.QQQ', '2026-11-23', 50, 51, 49, 50)], None

        after_close_23 = datetime(2026, 11, 23, 17, 0, tzinfo=BL.NEW_YORK)
        with mock.patch.object(BL, 'LIVE_BENCHMARKS', self.root / 'live'):
            with self.assertRaises(ValueError):
                BL.refresh(RawOnlySource(), now=after_close_23)
            self.assertEqual(BL.status()['US.QQQ.csv'], '2026-11-20')

        # 3) If live/actions.csv is missing when raw live files exist (e.g. IWM already has a historical split),
        # refresh() MUST fail closed BEFORE creating a partial/empty actions.csv that would unblock unadjusted reads!
        iwm_csv = self.root / 'live' / 'US.IWM.csv'
        iwm_csv.write_text(
            'time_key,open,high,low,close\n'
            '2026-11-19,99,101,98,100\n'
            '2026-11-20,50,51,49,50\n', encoding='utf-8')
        (self.root / 'live' / 'metadata.json').write_text(json.dumps({
            'anchor': '2026-11-19',
            'basis': 'raw_plus_actions',
            'files': {
                'US.QQQ.csv': {'rows': 1, 'first': '2026-11-20', 'last': '2026-11-20',
                               'anchor': '2026-11-19', 'kind': 'raw', 'sha256': BL.sha(live_csv)},
                'US.IWM.csv': {'rows': 2, 'first': '2026-11-19', 'last': '2026-11-20',
                               'anchor': '2026-11-19', 'kind': 'raw', 'sha256': BL.sha(iwm_csv)},
            },
        }), encoding='utf-8')
        (self.root / 'live' / 'actions.csv').unlink()

        class PartialMultiSource:
            def bars(self, codes, start, end):
                yield 'US.QQQ', [('US.QQQ', '2026-11-20', 99, 101, 98, 100),
                                 ('US.QQQ', '2026-11-23', 100, 102, 99, 101)], [
                                 ('US.QQQ', '2026-11-20', 99, 101, 98, 100),
                                 ('US.QQQ', '2026-11-23', 100, 102, 99, 101)]
                yield 'US.IWM', [('US.IWM', '2026-11-20', 50, 51, 49, 50),
                                 ('US.IWM', '2026-11-23', 50, 52, 49, 51)], [
                                 ('US.IWM', '2026-11-20', 50, 51, 49, 50),
                                 ('US.IWM', '2026-11-23', 50, 52, 49, 51)]

            def actions(self, code, raw=None, qfq=None):
                if code == 'US.IWM':
                    raise RuntimeError('transient IWM get_rehab failure')
                return []

        with mock.patch.object(BL, 'LIVE_BENCHMARKS', self.root / 'live'):
            with self.assertRaises(FileNotFoundError):
                BL.refresh(PartialMultiSource(), now=after_close_23)
            self.assertFalse((self.root / 'live' / 'actions.csv').exists())
            self.assertEqual(BL.status()['US.QQQ.csv'], '2026-11-20')
            self.assertEqual(BL.status()['US.IWM.csv'], '2026-11-20')
            with self.assertRaises(FileNotFoundError):
                self.B.benchmark('US.IWM', ['2026-11-19', '2026-11-20'], mode='live')


if __name__ == '__main__':
    unittest.main()
