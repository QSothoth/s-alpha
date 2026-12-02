"""Hong Kong stock options: manual smart buy / smart sell, HKT sessions, HKD caps. Synthetic only - no OpenD."""
import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from custody import ticket as tickets
from custody.broker import OpenDBroker, inspect_accounts, inspect_hk_accounts
from custody.controller import Controller
from custody.dataset import DatasetError, parse_any_option_code, parse_option_code
from custody.marketdata import Bar, normalize_bar_rows
from custody.models import (ET, HKT, MANUAL, Contract, JobRequest, Quote, Session, market_code, market_spec,
                            parse_ticket, qualified_symbol, symbol)
from custody.opend import OpenDContractResolver, OpenDMarket, OpenDTradingCalendar
from custody.registry import Registry
from custody.runner import SameDayHistorySource, bar_boundary, build_argument_parser, main, ticket_from_args
from custody.service import CustodyService
from custody.tests.test_broker import SIM, FakeTradeContext

DAY = '2026-11-25'
T = datetime(2026, 11, 25, 10, 30, tzinfo=HKT)
TCH = 'HK.TCH261230C350000'      # Tencent call, underlying HK.00700
TCH_PUT = 'HK.TCH261230P350000'
US_CALL = 'US.SPY261125C600000'


class Rows:
    def __init__(self, rows):
        self._rows = rows

    def to_dict(self, orient='records'):
        return list(self._rows)


def hk_row(code=TCH, **kw):
    row = {'code': code, 'stock_owner': 'HK.00700', 'option_type': 'PUT' if 'P3' in code else 'CALL',
           'option_strike_price': 350.0, 'strike_time': '2026-12-30', 'option_contract_multiplier': 100.0,
           'price_spread': 0.01, 'option_valid': True, 'sec_status': 'NORMAL', 'bid_price': 3.10, 'ask_price': 3.30,
           'update_time': '2026-11-25 10:21:00'}
    row.update(kw)
    return {k: v for k, v in row.items() if v is not None}


class HKQuoteContext:
    """OpenQuoteContext stand-in for HK: snapshot, order book, trading days and subscriptions."""

    def __init__(self, snapshot=None, book=None, trading_days=None):
        self.rows = snapshot if snapshot is not None else [hk_row(), {'code': 'HK.00700', 'last_price': 352.4}]
        self.book, self.trading, self.subscribed = book, trading_days or [], []
        self.snapshot_calls = 0

    def get_market_snapshot(self, codes):
        self.snapshot_calls += 1
        wanted = {str(c).upper() for c in codes}
        return 0, Rows([r for r in self.rows if r['code'] in wanted])

    def get_order_book(self, code, num=10):
        return (-1, 'no book') if self.book is None else (0, self.book)

    def request_trading_days(self, market=None, start=None, end=None):
        self.market_asked = market
        return 0, list(self.trading)

    def subscribe(self, codes, subtypes):
        self.subscribed.append((list(codes), list(subtypes)))
        return 0, 'ok'

    def unsubscribe_all(self):
        pass

    def close(self):
        pass


def book(bid=3.10, ask=3.30, bid_time='2026-11-25 10:30:04.512', ask_time='2026-11-25 10:29:58.100'):
    return {'code': TCH, 'svr_recv_time_bid': bid_time, 'svr_recv_time_ask': ask_time,
            'Bid': [(bid, 10, 1, {})] if bid is not None else [], 'Ask': [(ask, 5, 2, {})] if ask is not None else []}


class Catalog:
    """Resolves HK contracts as OpenD would (stock_owner, 100-share Tencent contract, 0.01 spread) and US ones."""

    def __init__(self, multiplier=100):
        self.multiplier = multiplier

    def resolve(self, code):
        if code.startswith('HK.'):
            return Contract(code, 'HK.00700', '2026-12-30', 'PUT' if 'P3' in code else 'CALL', 350.0,
                            self.multiplier, 1, 'HKD', True, 0.01)
        return Contract(code, 'SPY', DAY, 'CALL', 600.0)


class HKCalendar:
    def __init__(self, close_hour=16):
        self.close_hour = close_hour

    def session(self, day):
        d = datetime.fromisoformat(day)
        return Session(day, d.replace(hour=9, minute=30, tzinfo=HKT), d.replace(hour=self.close_hour, tzinfo=HKT))


class USCalendar:
    def session(self, day):
        d = datetime.fromisoformat(day)
        return Session(day, d.replace(hour=9, minute=30, tzinfo=ET), d.replace(hour=16, tzinfo=ET))


def smart(action='buy_only', contract=TCH, qty=1, premium=1000, cap=5000, symbol_='HK.00700', **kw):
    t = {'end_at': (T + timedelta(minutes=60)).isoformat(), **kw}
    body = {'strategy_id': MANUAL, 'symbol': symbol_, 'direction': 'LONG' if 'C' in contract[-8:] else 'SHORT',
            'contract': contract, 'max_qty': qty, 'trade_date': DAY, 'expiry_policy': 'any',
            'trade_action': action, 'ticket': t}
    if action == 'buy_only':
        body['max_entry_premium'] = premium
        t['daily_premium_cap_usd'] = cap
    return body


class HKContext(FakeTradeContext):
    def get_acc_list(self):
        return 0, [{'acc_id': SIM, 'trd_env': 'SIMULATE', 'acc_type': 'MARGIN', 'trdmarket_auth': ['HK']},
                   {'acc_id': 1001, 'trd_env': 'REAL', 'acc_type': 'MARGIN', 'trdmarket_auth': ['HK']},
                   {'acc_id': 2002, 'trd_env': 'REAL', 'acc_type': 'MARGIN', 'trdmarket_auth': ['US']}]


class HKMarket:
    def __init__(self):
        self.calls = []

    def underlying_code(self, contract):
        self.calls.append(('code', contract))
        return 'HK.00700'

    def underlying_mark(self, symbol, now=None):
        self.calls.append(('mark', symbol))
        return 352.4


class DomainTests(unittest.TestCase):
    def test_market_table_and_symbols(self):
        self.assertEqual((market_code(TCH), market_code(' hk.00700'), market_code('SPY'), market_code(US_CALL)),
                         ('HK', 'HK', 'US', 'US'))
        self.assertEqual((market_spec(TCH).currency, market_spec(TCH).tz, market_spec('SPY').tz), ('HKD', HKT, ET))
        for code in ('HK.00700', 'hk.02513', 'HK.00100', 'HK.00939'):
            self.assertEqual(symbol(code), code.upper())
            self.assertEqual(qualified_symbol(code), code.upper())
        for bad in ('HK.', 'HK.0070A', 'HK.1234567', 'HK.TCH'):
            with self.assertRaises(ValueError, msg=bad):
                symbol(bad)
        self.assertEqual((symbol('us.spy'), symbol('BRK.B'), qualified_symbol('SPY')), ('SPY', 'BRK.B', 'US.SPY'))

    def test_option_codes(self):
        self.assertEqual(parse_any_option_code(TCH), ('HK', 'TCH', '2026-12-30', 'CALL', 350.0))
        self.assertEqual(parse_any_option_code('HK.MNX261230C100000'), ('HK', 'MNX', '2026-12-30', 'CALL', 100.0))
        self.assertEqual(parse_any_option_code('HK.XCC261230P9500'), ('HK', 'XCC', '2026-12-30', 'PUT', 9.5))
        self.assertEqual(parse_any_option_code(US_CALL), ('US', 'SPY', DAY, 'CALL', 600.0))
        for code in (TCH, 'HK.XCC261230P9500'):
            with self.assertRaises(DatasetError):
                parse_option_code(code)
        with self.assertRaises(DatasetError):
            parse_any_option_code('HK.00700')

    def test_requests_use_hkt_and_contracts_are_hkd(self):
        late = datetime(2026, 11, 25, 23, 30, tzinfo=HKT)   # still 11-25 in HKT, 10:30 ET
        body = smart()
        body.pop('trade_date')
        request = JobRequest.parse(body, late)
        self.assertEqual(request.trade_date, DAY)
        self.assertTrue(request.ticket['end_at'].endswith('+08:00'))
        with self.assertRaises(ValueError):      # an end on another HKT day
            JobRequest.parse(smart(end_at='2026-11-25T23:00:00-05:00'), T)
        contract = Catalog().resolve(TCH)
        contract.validate(JobRequest.parse(smart(), T))
        with self.assertRaisesRegex(ValueError, 'HKD'):
            Contract(TCH, 'HK.00700', '2026-12-30', 'CALL', 350.0).validate(JobRequest.parse(smart(), T))
        for spread in (0.0, None):   # an HK contract never falls back to the US penny grid
            with self.subTest(spread=spread), self.assertRaisesRegex(ValueError, 'price_spread'):
                Contract(TCH, 'HK.00700', '2026-12-30', 'CALL', 350.0, 100, 1, 'HKD', True, spread).validate(
                    JobRequest.parse(smart(), T))
        Contract(TCH, 'HK.00700', '2026-12-30', 'CALL', 350.0, 1500.1936, 1, 'HKD', True, 0.01).validate(
            JobRequest.parse(smart(), T))
        for size in (0, -1.5, float('nan'), True, '100'):
            with self.subTest(size=size), self.assertRaisesRegex(ValueError, 'multiplier'):
                Contract(TCH, 'HK.00700', '2026-12-30', 'CALL', 350.0, size, 1, 'HKD', True, 0.01).validate(
                    JobRequest.parse(smart(), T))

    def test_us_timing_strategies_are_rejected_on_hk_contracts(self):
        request = JobRequest.parse({'strategy_id': Registry().default_id, 'symbol': 'HK.00700', 'direction': 'LONG',
                                    'contract': TCH, 'trade_date': DAY}, T)
        with self.assertRaisesRegex(ValueError, 'manual smart orders only'):
            Catalog().resolve(TCH).validate(request)
        with tempfile.TemporaryDirectory() as tmp:
            service = CustodyService(Path(tmp) / 'db.sqlite', 'test', Catalog(), HKCalendar(), mode='dryrun')
            with self.assertRaisesRegex(ValueError, 'manual smart orders only'):
                service.create_job({'strategy_id': Registry().default_id, 'symbol': 'HK.00700', 'direction': 'LONG',
                                    'contract': TCH, 'trade_date': DAY}, T)

    def test_sessions_accept_hkt(self):
        s = HKCalendar().session(DAY)
        self.assertEqual(s.opens.utcoffset(), timedelta(hours=8))
        with self.assertRaises(ValueError):
            Session(DAY, T.replace(hour=16), T.replace(hour=9))


class OpenDHKTests(unittest.TestCase):
    def test_resolver_reads_stock_owner_multiplier_and_spread_and_caches(self):
        cases = [(hk_row(), 100, 0.01),
                 (hk_row('HK.MNX261230C100000', stock_owner='HK.01398', option_contract_multiplier=None,
                         option_contract_size=1000.0, price_spread=0.001), 1000, 0.001),
                 (hk_row('HK.XCC261230P9500', stock_owner='HK.00939', option_contract_multiplier=20.0,
                         price_spread=0.005), 20, 0.005),
                (hk_row('HK.BYD261230C300000', stock_owner='HK.01211', option_contract_multiplier=1500.1936),
                 1500.1936, 0.01)]   # corporate-action adjusted contract size
        for row, multiplier, spread in cases:
            with self.subTest(code=row['code']):
                context = HKQuoteContext(snapshot=[row])
                resolver = OpenDContractResolver(OpenDMarket(quote_context=context))
                c = resolver.resolve(row['code'])
                self.assertEqual((c.underlying, c.multiplier, c.price_spread, c.currency, c.lot_size, c.tradable,
                                  c.expiry), (row['stock_owner'], multiplier, spread, 'HKD', 1, True, '2026-12-30'))
                self.assertIs(resolver.resolve(row['code'].lower()), c)
                self.assertEqual(context.snapshot_calls, 1)

    def test_resolver_fails_loudly_on_missing_owner_size_or_spread(self):
        for bad in ({'stock_owner': None}, {'stock_owner': 'US.TCEHY'}, {'option_contract_multiplier': None},
                    {'option_contract_multiplier': 0.0}, {'option_contract_multiplier': -20.0},
                    {'option_contract_multiplier': float('nan')}, {'option_contract_multiplier': float('inf')},
                    {'price_spread': 0.0}, {'price_spread': 'x'}, {'price_spread': None},
                    {'price_spread': float('nan')}, {'stock_owner': 'HK.800000'}, {'index_option_type': 'NORMAL'}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                OpenDContractResolver(OpenDMarket(quote_context=HKQuoteContext(snapshot=[hk_row(**bad)]))).resolve(TCH)

    def test_us_resolver_is_unchanged(self):
        row = {'code': US_CALL, 'option_type': 'CALL', 'option_strike_price': 600.0, 'strike_time': DAY,
               'option_valid': True, 'sec_status': 'NORMAL'}
        c = OpenDContractResolver(OpenDMarket(quote_context=HKQuoteContext(snapshot=[row]))).resolve(US_CALL)
        self.assertEqual((c.underlying, c.multiplier, c.currency, c.price_spread), ('SPY', 100, 'USD', None))

    def test_quote_prefers_the_order_book_and_dates_it_by_the_older_side(self):
        market = OpenDMarket(quote_context=HKQuoteContext(book=book()))
        q = market.quote(TCH, T)
        self.assertEqual((q.bid, q.ask, q.as_of), (3.10, 3.30, datetime(2026, 11, 25, 10, 29, 58, tzinfo=HKT)))
        stale = datetime(2026, 11, 25, 10, 21, tzinfo=HKT)
        for undated in (None, '', 'NaT'):   # a fresh bid never dates an undated ask: the snapshot answers instead
            with self.subTest(ask_time=undated):
                q = OpenDMarket(quote_context=HKQuoteContext(book=book(ask_time=undated))).quote(TCH, T)
                self.assertEqual(q.as_of, stale)
                q = OpenDMarket(quote_context=HKQuoteContext(book=book(bid_time=undated))).quote(TCH, T)
                self.assertEqual(q.as_of, stale)
        self.assertEqual(market.underlying_mark('HK.00700'), 352.4)
        self.assertEqual(market.underlying_code(TCH), 'HK.00700')
        self.assertEqual(market.underlying_code(US_CALL), 'US.SPY')

    def test_quote_falls_back_to_the_hkt_snapshot_and_never_uses_now(self):
        stale = datetime(2026, 11, 25, 10, 21, tzinfo=HKT)
        for b in (None, book(bid=None), book(bid=3.4, ask=3.3), book(bid_time=None, ask_time='NaT')):
            with self.subTest(book=b):
                q = OpenDMarket(quote_context=HKQuoteContext(book=b)).quote(TCH, T)
                self.assertEqual((q.bid, q.ask, q.as_of), (3.10, 3.30, stale))
        undated = HKQuoteContext(snapshot=[hk_row(update_time=None)], book=book(bid_time=None, ask_time=None))
        self.assertIsNone(OpenDMarket(quote_context=undated).quote(TCH, T))

    def test_calendar_whole_day_and_morning_half_day(self):
        days = [{'time': DAY, 'trade_date_type': 'WHOLE'}, {'time': '2026-12-24', 'trade_date_type': 'MORNING'}]
        context = HKQuoteContext(trading_days=days)
        calendar = OpenDTradingCalendar(OpenDMarket(quote_context=context), 'HK')
        whole = calendar.session(DAY)
        self.assertEqual((whole.opens, whole.closes), (T.replace(hour=9, minute=30), T.replace(hour=16, minute=0)))
        self.assertEqual(context.market_asked, 'HK')
        half = calendar.session('2026-12-24')
        self.assertEqual((half.closes.strftime('%H:%M'), half.closes.tzinfo), ('12:00', HKT))
        with self.assertRaises(ValueError):
            OpenDTradingCalendar(OpenDMarket(quote_context=context), 'JP')

    def test_hk_bars_are_parsed_in_hkt(self):
        bars = normalize_bar_rows([{'time_key': '2026-11-25 10:31:00', 'open': 1, 'high': 1, 'low': 1, 'close': 1,
                                    'volume': 1}], 'HK.00700')
        self.assertEqual(bars[0].close_time, datetime(2026, 11, 25, 10, 31, tzinfo=HKT))


class LunchTests(unittest.TestCase):
    def test_bar_boundary_skips_the_lunch_break(self):
        at = lambda h, m: datetime(2026, 11, 25, h, m, 20, tzinfo=HKT)
        self.assertEqual(bar_boundary(at(11, 59), 'HK'), at(11, 59).replace(second=0))
        self.assertEqual(bar_boundary(at(12, 0), 'HK'), at(12, 0).replace(second=0))
        for h, m in ((12, 1), (12, 30), (13, 0), (9, 30), (16, 1)):
            self.assertIsNone(bar_boundary(at(h, m), 'HK'), (h, m))
        self.assertEqual(bar_boundary(at(13, 1), 'HK'), at(13, 1).replace(second=0))
        us = datetime(2026, 11, 25, 12, 30, 5, tzinfo=ET)
        self.assertEqual(bar_boundary(us), us.replace(second=0))

    def test_same_day_history_expects_no_lunch_bars(self):
        s = HKCalendar().session(DAY)
        minutes = [m for m in range(1, 391) if not 150 < m <= 210]   # 12:01..13:00 never trade

        class Market:
            def current_bars(self, code, count, ktype, boundary=None):
                return [Bar(code, s.opens + timedelta(minutes=m), 350, 351, 349, 350, 10) for m in minutes
                        if s.opens + timedelta(minutes=m) <= boundary]

            def history_bars(self, *a, **k):
                raise AssertionError('no history needed')

        source = SameDayHistorySource(Market(), HKCalendar(), 'HK.00700')
        self.assertEqual(source.symbol, 'HK.00700')
        session, bars = source.collect(T.replace(hour=13, minute=5))
        self.assertEqual(len(bars), 150 + 5)
        self.assertEqual((bars[149].close_time.strftime('%H:%M'), bars[150].close_time.strftime('%H:%M')),
                         ('12:00', '13:01'))


class PricingTests(unittest.TestCase):
    def test_limit_price_uses_the_contract_spread(self):
        t = parse_ticket({'end_at': (T + timedelta(hours=1)).isoformat(), 'daily_premium_cap_usd': 100},
                         DAY, 'buy_only', tz=HKT)
        self.assertEqual(tickets.limit_price(t, 'BUY_OPEN', 3.10, 3.35, 0, tick=0.01), 3.22)
        self.assertEqual(tickets.limit_price(t, 'BUY_OPEN', 3.10, 3.35, 0), 3.20)        # US 0.05 grid
        self.assertEqual(tickets.limit_price(t, 'SELL_CLOSE', 3.10, 3.35, 0, tick=0.01), 3.23)
        self.assertEqual(tickets.limit_price(t, 'BUY_OPEN', 0.065, 0.071, 0, tick=0.001), 0.068)
        self.assertEqual(tickets.limit_price(t, 'BUY_OPEN', 0.060, 0.075, 0, tick=0.001), 0.067)
        self.assertEqual(tickets.limit_price(t, 'SELL_CLOSE', 0.060, 0.075, 0, tick=0.001), 0.068)
        for side in ('BUY_OPEN', 'SELL_CLOSE'):
            self.assertEqual(tickets.limit_price(t, side, 0.003, 0.005, 0, tick=0.001), 0.004)
        # a coarser tick than the quote still never prices outside the spread
        self.assertEqual(tickets.limit_price(t, 'BUY_OPEN', 0.003, 0.005, 0, tick=0.01), 0.003)
        self.assertEqual(tickets.limit_price(t, 'SELL_CLOSE', 0.003, 0.005, 0, tick=0.01), 0.005)


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'jobs.sqlite'

    def tearDown(self):
        self.tmp.cleanup()

    def test_dryrun_smart_buy_then_smart_sell(self):
        service = CustodyService(self.path, 'test', Catalog(), HKCalendar(), mode='dryrun')
        job = service.create_job(smart(premium=400, cap=1000), T)
        self.assertEqual((job['contract']['currency'], job['contract']['price_spread'], job['closes'][11:]),
                         ('HKD', 0.01, '16:00:00+08:00'))
        state = service.heartbeat(job['id'], T, Quote(TCH, 3.10, 3.35, T))
        order = state['orders'][0]
        self.assertEqual((order['side'], order['limit_price']), ('BUY_OPEN', 3.22))   # HKD 0.01 grid
        from custody.runner import Runner
        runner = Runner(service, None, job['id'], simulate_fills=True, logger=lambda *a, **k: None)
        state = runner._simulate_fills(state, T, 352.4, Quote(TCH, 3.10, 3.22, T))
        self.assertEqual(state['position_qty'], 1)
        sell = service.create_job(smart('sell_only'), T + timedelta(minutes=5))
        self.assertEqual((sell['state'], sell['position_qty']), ('IN', 1))
        with self.assertRaisesRegex(ValueError, 'HKD'):    # 3.22 x 100 spent + 800 > 1000 HKD
            service.create_job(smart(contract=TCH_PUT, premium=800, cap=1000), T)

    def test_paper_hk_broker_lifecycle(self):
        ctx, market = HKContext(), HKMarket()
        broker = OpenDBroker(ctx, market, 'paper', SIM, trd_market='HK')
        service = CustodyService(self.path, str(SIM), Catalog(), HKCalendar(), mode='paper')
        controller = Controller(service, broker)
        job = service.create_job(smart(premium=400, cap=1000), T)
        state = controller.step(job['id'], T, Quote(TCH, 3.10, 3.35, T), None)
        placed = ctx.placed[0]
        self.assertNotIn('fill_outside_rth', placed)
        self.assertEqual({k: placed[k] for k in ('code', 'trd_side', 'order_type', 'qty', 'price', 'time_in_force',
                                                 'trd_env', 'acc_id')},
                         {'code': TCH, 'trd_side': 'BUY', 'order_type': 'NORMAL', 'qty': 1, 'price': 3.22,
                          'time_in_force': 'DAY', 'trd_env': 'SIMULATE', 'acc_id': SIM})
        ctx.fill(0, 1, 3.22)
        state = controller.step(job['id'], T + timedelta(seconds=5), Quote(TCH, 3.10, 3.35, T + timedelta(seconds=5)),
                                None)
        self.assertEqual((state['state'], state['position_qty'], state['entry_underlying']), ('HELD', 1, 352.4))
        self.assertEqual(market.calls, [('code', TCH), ('mark', 'HK.00700')])
        ctx.positions[TCH] = 1
        at = T + timedelta(minutes=10)
        sell = service.create_job(smart('sell_only'), at, position=lambda: broker.position_snapshot(TCH, at))
        state = controller.step(sell['id'], at, Quote(TCH, 3.40, 3.60, at), None)
        self.assertEqual([p['trd_side'] for p in ctx.placed], ['BUY', 'SELL'])
        self.assertEqual(ctx.placed[1]['price'], 3.50)
        self.assertNotIn('fill_outside_rth', ctx.placed[1])
        ctx.fill(1, 1, 3.50)
        state = controller.step(sell['id'], at + timedelta(seconds=5), Quote(TCH, 3.40, 3.60, at), None)
        self.assertEqual((state['state'], state['position_qty']), ('DONE', 0))

    def test_broker_checks_hk_market_and_auth(self):
        self.assertEqual(OpenDBroker(HKContext(), HKMarket(), 'live', 1001, 'HK').trd_market, 'HK')
        with self.assertRaises(ValueError):    # a US-only account cannot trade HK
            OpenDBroker(HKContext(), HKMarket(), 'live', 2002, 'HK')
        with self.assertRaises(ValueError):
            OpenDBroker(HKContext(), HKMarket(), 'paper', SIM, 'JP')
        us = OpenDBroker(FakeTradeContext(), HKMarket(), 'paper', SIM)
        us.submit({'client_order_id': 'k', 'side': 'BUY_OPEN', 'contract': US_CALL, 'quantity': 1,
                   'limit_price': 1.0, 'created_at': T.isoformat(), 'status': 'DISPATCHING'}, T)
        self.assertIs(us.ctx.placed[0]['fill_outside_rth'], False)

    def test_connect_opens_an_hk_trade_context(self):
        sdk = SimpleNamespace(TrdMarket=SimpleNamespace(US='US', HK='HK'), OpenSecTradeContext=mock.Mock())
        sdk.OpenSecTradeContext.return_value = HKContext()
        with mock.patch('custody.broker._futu', return_value=sdk):
            broker = OpenDBroker.connect(SimpleNamespace(host='h', port=1), 'paper', SIM, trd_market='HK')
        sdk.OpenSecTradeContext.assert_called_once_with(filter_trdmarket='HK', host='h', port=1,
                                                        security_firm='FUTUSECURITIES')
        self.assertEqual(broker.trd_market, 'HK')

    def test_daily_caps_never_mix_hkd_and_usd(self):
        hk = CustodyService(self.path, 'test', Catalog(), HKCalendar(), mode='dryrun')
        us = CustodyService(self.path, 'test', Catalog(), USCalendar(), mode='dryrun')
        hk.create_job(smart(premium=900, cap=1000), T)                       # open HKD reservation
        us_t = datetime(2026, 11, 25, 10, 0, tzinfo=ET)                     # same trade date, later instant
        us_body = {'strategy_id': MANUAL, 'symbol': 'SPY', 'direction': 'LONG', 'contract': US_CALL,
                   'trade_date': DAY, 'expiry_policy': 'any', 'trade_action': 'buy_only', 'max_entry_premium': 900,
                   'ticket': {'end_at': (us_t + timedelta(hours=1)).isoformat(), 'daily_premium_cap_usd': 1000}}
        self.assertEqual(us.create_job(us_body, us_t)['contract']['currency'], 'USD')
        with self.assertRaisesRegex(ValueError, 'USD'):
            us.create_job({**us_body, 'max_entry_premium': 200, 'ticket': {**us_body['ticket'], 'name': 'b'}}, us_t)
        with self.assertRaisesRegex(ValueError, 'HKD'):     # the HKD reservation still counts in HKD
            hk.create_job(smart(premium=200, cap=1000, name='b'), T)

    def test_trade_date_guard_uses_hkt(self):
        hk = CustodyService(self.path, 'test', Catalog(), HKCalendar(), mode='dryrun')
        with self.assertRaisesRegex(ValueError, 'today in HKT'):
            hk.create_job(smart(), datetime(2026, 11, 26, 9, 45, tzinfo=HKT))


class InspectTests(unittest.TestCase):
    def test_hk_inspection_reads_hkd_and_never_unlocks_or_submits(self):
        sdk = mock.Mock()
        sdk.TrdMarket = SimpleNamespace(US='US', HK='HK')
        context = sdk.OpenSecTradeContext.return_value
        context.get_acc_list.return_value = (0, [
            {'acc_id': 1, 'trd_env': 'SIMULATE', 'trdmarket_auth': ['HK']},
            {'acc_id': 2, 'trd_env': 'REAL', 'trdmarket_auth': ['HK']},
            {'acc_id': 3, 'trd_env': 'REAL', 'trdmarket_auth': ['US']}])
        context.accinfo_query.return_value = (0, [{'cash': 3000.0}])
        context.position_list_query.return_value = (0, [])
        context.order_list_query.return_value = (0, [])
        market = SimpleNamespace(host='127.0.0.1', port=11111)
        for call in (lambda: inspect_hk_accounts(market), lambda: inspect_accounts(market, 'HK')):
            context.accinfo_query.reset_mock()
            with mock.patch('custody.broker._futu', return_value=sdk):
                result = call()
            self.assertEqual([r['account']['acc_id'] for r in result], [2])
            context.accinfo_query.assert_called_once_with(currency='HKD', trd_env='REAL', acc_id=2, refresh_cache=True)
        self.assertEqual({c.kwargs['filter_trdmarket'] for c in sdk.OpenSecTradeContext.call_args_list}, {'HK'})
        context.unlock_trade.assert_not_called()
        context.place_order.assert_not_called()
        context.modify_order.assert_not_called()


class CLITests(unittest.TestCase):
    def test_alias_and_hkt_ticket_times(self):
        args = build_argument_parser('run').parse_args(
            ['--mode', 'paper', '--acc-id', '1', '--manual', '--contract', TCH, '--trade-action', 'buy_only',
             '--start-at', '10:30', '--end-at', '11:30', '--daily-premium-cap', '5000'])
        self.assertEqual(args.daily_premium_cap_usd, 5000.0)
        self.assertEqual(ticket_from_args(args, T, HKT), {'start_at': '2026-11-25T10:30:00+08:00',
                                                          'end_at': '2026-11-25T11:30:00+08:00',
                                                          'daily_premium_cap_usd': 5000.0})

    def test_strategy_jobs_on_hk_contracts_stop_before_connecting(self):
        with mock.patch('custody.runner.OpenDMarket') as market, contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit):
            main('run', ['--mode', 'live', '--acc-id', '1', '--contract', TCH, '--symbol', 'HK.00700',
                         '--direction', 'LONG'])
        market.assert_not_called()

    def test_dryrun_manual_hk_end_to_end(self):
        context = HKQuoteContext(book=book(bid=3.10, ask=3.22), trading_days=[{'time': DAY, 'trade_date_type': 'WHOLE'}])
        market = OpenDMarket(quote_context=context)
        sdk = SimpleNamespace(SubType=SimpleNamespace(QUOTE='QUOTE', K_1M='K_1M', ORDER_BOOK='ORDER_BOOK'))

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return T.astimezone(tz)

        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, mock.patch('custody.runner.OpenDMarket', return_value=market), \
                mock.patch('custody.opend._futu', return_value=sdk), mock.patch('custody.runner.datetime', Clock), \
                contextlib.redirect_stdout(out):
            code = main('dryrun', ['--manual', '--contract', TCH, '--trade-action', 'buy_only', '--once',
                                   '--max-entry-premium', '400', '--daily-premium-cap', '1000', '--end-at', '11:30',
                                   '--start-price', 'ask', '--db', str(Path(tmp) / 'd.sqlite')])
        self.assertEqual(code, 0)
        events = [json.loads(line) for line in out.getvalue().splitlines()]
        start = next(e for e in events if e['event'] == 'start')
        self.assertEqual((start['symbol'], start['direction'], start['ticket']['end_at'], start['currency']),
                         ('HK.00700', 'LONG', '2026-11-25T11:30:00+08:00', 'HKD'))
        self.assertEqual(context.subscribed, [(['HK.00700'], ['QUOTE', 'K_1M']),
                                              ([TCH], ['QUOTE', 'K_1M', 'ORDER_BOOK'])])
        fill = next(e for e in events if e['event'] == 'simulated_fill')
        self.assertEqual((fill['price'], fill['underlying_mark']), (3.22, 352.4))


class HKPlaybookTests(unittest.TestCase):
    def test_playbook_replays_across_the_lunch_break(self):
        from custody.playbook import PLAYBOOK_ID
        from custody.runner import PlaybookFrameSource
        s = HKCalendar().session(DAY)
        minutes = [m for m in range(1, 391) if not 150 < m <= 210]

        class History:
            def collect(self, boundary):
                return s, [Bar('HK.00700', s.opens + timedelta(minutes=m), 350, 350.2, 349.8, 350, 10)
                           for m in minutes if s.opens + timedelta(minutes=m) <= boundary]

        class Market:
            def current_bars(self, code, count, ktype, boundary=None):
                return []

        with tempfile.TemporaryDirectory() as tmp:
            service = CustodyService(Path(tmp) / 'jobs.sqlite', 'test', Catalog(), HKCalendar(), mode='dryrun')
            noon = T.replace(hour=11, minute=50)
            job = service.create_job(smart(start_at=T.replace(hour=12, minute=10).isoformat(),
                                           end_at=T.replace(hour=14).isoformat(), playbook='v2'), noon)
            source = PlaybookFrameSource(History(), Market())
            self.assertIsNone(source.frame(job, T.replace(hour=12, minute=30, second=3)))   # lunch: no bar
            frame = source.frame(job, T.replace(hour=13, minute=1, second=3))
            self.assertEqual((frame.action, frame.strategy_hash, frame.bar_close),
                             ('ENTER', PLAYBOOK_ID, T.replace(hour=13, minute=1)))   # first bar after lunch


def at(h, m, sec=0):
    return T.replace(hour=h, minute=m, second=sec)


class AdvancingClock:
    """``datetime`` stand-in for the runner: every ``now()`` is 100 ms later; ``jump`` models a slow RPC."""

    def __init__(self, start=T):
        self.t = start
        outer = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                outer.t += timedelta(milliseconds=100)
                return outer.t.astimezone(tz)
        self.datetime = Clock

    def jump(self, seconds):
        self.t += timedelta(seconds=seconds)


def hk_cli(argv, market, broker=None, clock=None):
    """Run ``main`` against fakes; returns (exit code, events, OpenDBroker.connect mock)."""
    sdk = SimpleNamespace(SubType=SimpleNamespace(QUOTE='QUOTE', K_1M='K_1M', ORDER_BOOK='ORDER_BOOK'))
    clock = clock or AdvancingClock()
    out = io.StringIO()
    with mock.patch('custody.runner.OpenDMarket', return_value=market), \
            mock.patch('custody.opend._futu', return_value=sdk), \
            mock.patch('custody.runner.datetime', clock.datetime), \
            mock.patch('custody.broker.OpenDBroker.connect', return_value=broker) as connect, \
            contextlib.redirect_stdout(out):
        code = main(argv[0], argv[1:])
    return code, [json.loads(line) for line in out.getvalue().splitlines()], connect


class SellOnlyCLITests(unittest.TestCase):
    """The broker snapshot is stamped before its RPC and the job clock read after it (item 1)."""

    def run_sell(self, slow_seconds=0):
        clock = AdvancingClock()

        class Slow(HKContext):
            def position_list_query(self, *a, **k):
                clock.jump(slow_seconds)
                return super().position_list_query(*a, **k)

        ctx = Slow()
        ctx.positions[TCH] = 2
        market = OpenDMarket(quote_context=HKQuoteContext(
            book=book(), trading_days=[{'time': DAY, 'trade_date_type': 'WHOLE'}]))
        broker = OpenDBroker(ctx, market, 'paper', SIM, trd_market='HK')
        with tempfile.TemporaryDirectory() as tmp:
            result = hk_cli(['run', '--mode', 'paper', '--acc-id', str(SIM), '--manual', '--contract', TCH,
                             '--trade-action', 'sell_only', '--max-qty', '2', '--end-at', '11:30', '--once',
                             '--db', str(Path(tmp) / 'p.sqlite')], market, broker, clock)
        return result, ctx

    def test_paper_smart_sell_is_created_with_a_real_clock(self):
        (code, events, _), ctx = self.run_sell()
        self.assertEqual(code, 0)
        start = next(e for e in events if e['event'] == 'start')
        self.assertEqual((start['state'], start['currency']), ('IN', 'HKD'))
        self.assertEqual([(p['trd_side'], p['qty']) for p in ctx.placed], [('SELL', 2)])

    def test_a_broker_read_slower_than_30s_is_stale(self):
        with self.assertRaisesRegex(ValueError, 'fresh broker position verification'):
            self.run_sell(slow_seconds=31)


class LunchBreakTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'jobs.sqlite'

    def tearDown(self):
        self.tmp.cleanup()

    def test_market_spec_lunch_helpers(self):
        hk, us = market_spec(TCH), market_spec(US_CALL)
        self.assertEqual([hk.in_lunch_at(at(*hm)) for hm in ((11, 59, 59), (12, 0), (12, 59, 59), (13, 0))],
                         [False, True, True, False])
        self.assertEqual([hk.in_lunch_bar(at(*hm)) for hm in ((12, 0), (12, 1), (13, 0), (13, 1))],
                         [False, True, True, False])
        self.assertFalse(us.in_lunch_at(datetime(2026, 11, 25, 12, 30, tzinfo=ET)))
        self.assertFalse(us.in_lunch_bar(datetime(2026, 11, 25, 12, 30, tzinfo=ET)))
        self.assertTrue(hk.in_lunch_at(datetime(2026, 11, 24, 23, 30, tzinfo=ET)))   # = 12:30 HKT

    def test_end_at_cannot_fall_in_the_lunch_break(self):
        service = CustodyService(self.path, 'test', Catalog(), HKCalendar(), mode='dryrun')
        for end in (at(12, 0, 1), at(12, 30), at(13, 0)):
            with self.subTest(end=end), self.assertRaisesRegex(ValueError, 'lunch'):
                service.create_job(smart(end_at=end.isoformat()), T)
        for end in (at(12, 0), at(13, 1)):
            self.assertEqual(service.create_job(smart(end_at=end.isoformat(), premium=100), T)['state'], 'IDLE')
        half = CustodyService(Path(self.tmp.name) / 'half.sqlite', 'test', Catalog(), HKCalendar(12), mode='dryrun')
        with self.assertRaisesRegex(ValueError, 'at or before 2026-11-25T11:58'):
            half.create_job(smart(end_at=at(13, 30).isoformat()), T)

    def test_no_limit_order_is_created_or_sent_in_lunch_but_cancels_are(self):
        ctx = HKContext()
        broker = OpenDBroker(ctx, HKMarket(), 'paper', SIM, trd_market='HK')
        service = CustodyService(self.path, str(SIM), Catalog(), HKCalendar(), mode='paper')
        controller = Controller(service, broker)
        q = lambda when: Quote(TCH, 3.10, 3.35, when)
        job = service.create_job(smart(premium=400, cap=1000, end_at=at(14, 0).isoformat()), at(11, 59, 30))
        controller.step(job['id'], at(11, 59, 30), q(at(11, 59, 30)))
        self.assertEqual(len(ctx.placed), 1)
        state = controller.step(job['id'], at(12, 0, 5), q(at(12, 0, 4)))   # reprice due: the cancel still goes
        self.assertEqual([c[0] for c in ctx.cancelled], ['CANCEL'])
        ctx.orders[0]['order_status'] = 'CANCELLED_ALL'
        state = controller.step(job['id'], at(12, 0, 10), q(at(12, 0, 9)))
        self.assertEqual((len(ctx.placed), state['state'], state['attention']), (1, 'WATCH', 'LUNCH_BREAK'))
        self.assertFalse([o for o in state['orders'] if o['kind'] == 'LIMIT' and o['status'] == 'CREATED'])
        state = controller.step(job['id'], at(12, 40), q(at(12, 40)))
        self.assertEqual(len(ctx.placed), 1)
        state = controller.step(job['id'], at(13, 0), q(at(13, 0)))         # the afternoon opens: buy again
        self.assertEqual((len(ctx.placed), ctx.placed[1]['trd_side'], state['attention']), (2, 'BUY', None))

    def test_a_smart_sell_waits_out_lunch(self):
        from custody.runner import Runner
        service = CustodyService(self.path, 'test', Catalog(), HKCalendar(), mode='dryrun')
        buy = service.create_job(smart(premium=400, cap=1000, start_price='ask'), T)
        state = service.heartbeat(buy['id'], T, Quote(TCH, 3.10, 3.22, T))
        runner = Runner(service, None, buy['id'], simulate_fills=True, logger=lambda *a, **k: None)
        self.assertEqual(runner._simulate_fills(state, T, 352.4, Quote(TCH, 3.10, 3.22, T))['position_qty'], 1)
        sell = service.create_job(smart('sell_only', end_at=at(14, 0).isoformat()), at(11, 59, 59))
        sells = lambda s: [o for o in s['orders'] if o['side'] == 'SELL_CLOSE']
        state = service.heartbeat(sell['id'], at(12, 0, 5), Quote(TCH, 3.40, 3.60, at(12, 0, 4)))
        self.assertEqual((sells(state), state['state'], state['attention']), ([], 'EXIT', 'LUNCH_BREAK'))
        state = service.heartbeat(sell['id'], at(13, 0), Quote(TCH, 3.40, 3.60, at(13, 0)))
        self.assertEqual(([o['status'] for o in sells(state)], state['attention']), (['CREATED'], None))

    def test_dispatch_holds_an_unsent_limit_through_lunch(self):
        ctx = HKContext()
        broker = OpenDBroker(ctx, HKMarket(), 'paper', SIM, trd_market='HK')
        service = CustodyService(self.path, str(SIM), Catalog(), HKCalendar(), mode='paper')
        job = service.create_job(smart(premium=400, cap=1000, end_at=at(14, 0).isoformat()), at(11, 59, 50))
        service.heartbeat(job['id'], at(11, 59, 59), Quote(TCH, 3.10, 3.35, at(11, 59, 58)))
        self.assertIsNone(service.dispatch_next(broker, at(12, 0, 5)))
        self.assertEqual((ctx.placed, service.get_job(job['id'])['orders'][0]['status']), ([], 'CREATED'))
        self.assertEqual(service.dispatch_next(broker, at(13, 0)), {'not_sent': job['id'] + ':BUY_1'})   # old quote
        self.assertEqual(ctx.placed, [])

    def test_dryrun_never_fills_in_lunch(self):
        from custody.runner import Runner
        service = CustodyService(self.path, 'test', Catalog(), HKCalendar(), mode='dryrun')
        job = service.create_job(smart(premium=400, cap=1000, end_at=at(14, 0).isoformat(), start_price='ask'),
                                 at(11, 59, 50))
        state = service.heartbeat(job['id'], at(11, 59, 59), Quote(TCH, 3.10, 3.22, at(11, 59, 58)))
        runner = Runner(service, None, job['id'], simulate_fills=True, logger=lambda *a, **k: None)
        state = runner._simulate_fills(state, at(12, 0, 5), 352.4, Quote(TCH, 3.10, 3.22, at(12, 0, 4)))
        self.assertEqual(state['position_qty'], 0)

    def test_lunch_frames_are_rejected(self):
        from custody.models import Frame
        from custody.playbook import PLAYBOOK_ID
        service = CustodyService(self.path, 'test', Catalog(), HKCalendar(), mode='dryrun')
        job = service.create_job(smart(end_at=at(14, 0).isoformat(), playbook='v2'), at(11, 50))
        frame = lambda bar: Frame('HK.00700', PLAYBOOK_ID, bar, 350.0, 'WAIT')
        service.on_frame(job['id'], frame(at(12, 0)), at(12, 0, 3))
        for bar in (at(12, 20), at(13, 0)):
            with self.subTest(bar=bar), self.assertRaisesRegex(ValueError, 'regular-session'):
                service.on_frame(job['id'], frame(bar), bar + timedelta(seconds=3))
        service.on_frame(job['id'], frame(at(13, 1)), at(13, 1, 3))

    def test_half_day_sources_produce_no_afternoon_frames(self):
        from custody.runner import PlaybookFrameSource, StrategyFrameSource

        class History:
            def collect(self, boundary):
                raise AssertionError('no bars after a half-day close')

        service = CustodyService(self.path, 'test', Catalog(), HKCalendar(12), mode='dryrun')
        job = service.create_job(smart(end_at=at(11, 50).isoformat(), playbook='v2'), T)
        self.assertEqual(job['closes'][11:16], '12:00')
        for source in (PlaybookFrameSource(History(), None), StrategyFrameSource(History())):
            self.assertIsNone(source.frame(job, at(13, 1, 3)))
            self.assertIsNone(source.frame(job, at(15, 30, 3)))


class SharedAccountTests(unittest.TestCase):
    def test_a_us_worker_never_dispatches_an_hk_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'shared.sqlite'
            hk = CustodyService(path, str(SIM), Catalog(), HKCalendar(), mode='paper')
            us = CustodyService(path, str(SIM), Catalog(), USCalendar(), mode='paper')
            job = hk.create_job(smart(premium=400, cap=1000), T)
            hk.heartbeat(job['id'], T, Quote(TCH, 3.10, 3.35, T))
            us_ctx, hk_ctx = FakeTradeContext(), HKContext()
            us_broker = OpenDBroker(us_ctx, HKMarket(), 'paper', SIM)
            hk_broker = OpenDBroker(hk_ctx, HKMarket(), 'paper', SIM, trd_market='HK')
            self.assertIsNone(us.dispatch_next(us_broker, T))
            self.assertIsNone(hk.dispatch_next(hk_broker, T, job_id='another-job'))
            self.assertEqual((us_ctx.placed, hk_ctx.placed), ([], []))
            order = hk.get_job(job['id'])['orders'][0]
            with self.assertRaisesRegex(ValueError, 'broker market mismatch'):
                us_broker.submit({**order, 'status': 'DISPATCHING'}, T)
            self.assertEqual(us_ctx.placed, [])
            self.assertEqual(hk.dispatch_next(hk_broker, T, job_id=job['id']), {'submitted': order['client_order_id']})
            self.assertEqual([p['code'] for p in hk_ctx.placed], [TCH])

    def test_a_worker_sends_only_its_own_tickets_orders(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = HKContext()
            service = CustodyService(Path(tmp) / 'db.sqlite', str(SIM), Catalog(), HKCalendar(), mode='paper')
            controller = Controller(service, OpenDBroker(ctx, HKMarket(), 'paper', SIM, trd_market='HK'))
            a = service.create_job(smart(premium=400, cap=1000, name='a'), T)
            b = service.create_job(smart(contract=TCH_PUT, premium=400, cap=1000, name='b'), T)
            service.heartbeat(a['id'], T, Quote(TCH, 3.10, 3.35, T))
            controller.step(b['id'], T, Quote(TCH_PUT, 3.10, 3.35, T))
            self.assertEqual([p['code'] for p in ctx.placed], [TCH_PUT])
            self.assertEqual(service.get_job(a['id'])['orders'][0]['status'], 'CREATED')


class QuoteOutageTests(unittest.TestCase):
    def test_a_confirmed_hk_buy_fill_survives_a_quote_outage(self):
        class Down(HKMarket):
            def underlying_code(self, contract):
                raise RuntimeError('get_market_snapshot failed: disconnected')

        class NoMark(HKMarket):
            def underlying_mark(self, symbol, now=None):
                return None

        for market in (Down(), NoMark()):
            with self.subTest(market=type(market).__name__), tempfile.TemporaryDirectory() as tmp:
                ctx = HKContext()
                broker = OpenDBroker(ctx, market, 'paper', SIM, trd_market='HK')
                service = CustodyService(Path(tmp) / 'db.sqlite', str(SIM), Catalog(), HKCalendar(), mode='paper')
                controller = Controller(service, broker)
                job = service.create_job(smart(premium=400, cap=1000), T)
                controller.step(job['id'], T, Quote(TCH, 3.10, 3.35, T))
                ctx.fill(0, 1, 3.22)
                state = controller.step(job['id'], T + timedelta(seconds=5), None)
                self.assertEqual((state['state'], state['position_qty'], state['entry_underlying']), ('HELD', 1, None))
                self.assertEqual(state['orders'][0]['status'], 'FILLED')

    def test_resolver_caches_the_owner_for_fills(self):
        context = HKQuoteContext()
        market = OpenDMarket(quote_context=context)
        OpenDContractResolver(market).resolve(TCH)
        self.assertEqual((market.underlying_code(TCH), context.snapshot_calls), ('HK.00700', 1))

    def test_restarting_a_ticket_during_a_quote_outage_resumes_its_job(self):
        days = [{'time': DAY, 'trade_date_type': 'WHOLE'}]

        class Down(HKQuoteContext):
            def get_market_snapshot(self, codes):
                return -1, 'disconnected'

        argv = ['dryrun', '--manual', '--contract', TCH, '--trade-action', 'buy_only', '--once', '--intent-only',
                '--max-entry-premium', '400', '--daily-premium-cap', '1000', '--end-at', '11:30']
        with tempfile.TemporaryDirectory() as tmp:
            db = ['--db', str(Path(tmp) / 'd.sqlite')]
            first = hk_cli(argv + db, OpenDMarket(quote_context=HKQuoteContext(book=book(), trading_days=days)))[1]
            down = lambda: OpenDMarket(quote_context=Down(book=book(), trading_days=days))   # main closes it
            code, again, _ = hk_cli(argv + db, down())
            self.assertEqual(code, 0)
            start = lambda events: next(e for e in events if e['event'] == 'start')
            self.assertEqual((start(again)['job_id'], start(again)['symbol']), (start(first)['job_id'], 'HK.00700'))
            with self.assertRaisesRegex(RuntimeError, 'get_market_snapshot'):   # no job to resume: fail loudly
                hk_cli(argv + ['--db', str(Path(tmp) / 'new.sqlite')], down())


class FractionalSizeTests(unittest.TestCase):
    """HKEX adjusts contract sizes on corporate actions (e.g. 1500.1936 shares)."""

    def test_premium_caps_and_smart_sell_use_the_exact_size(self):
        from custody.runner import Runner
        with tempfile.TemporaryDirectory() as tmp:
            service = CustodyService(Path(tmp) / 'db.sqlite', 'test', Catalog(1500.1936), HKCalendar(), mode='dryrun')
            q = Quote(TCH, 0.10, 0.10, T)
            tight = service.create_job(smart(premium=150.01, cap=300, name='tight'), T)   # 150.019 > 150.01
            state = service.heartbeat(tight['id'], T, q)
            self.assertEqual((state['contract']['multiplier'], state['attention'], state['orders']),
                             (1500.1936, 'ENTRY_PREMIUM_LIMIT', []))
            service.stop_job(tight['id'], T)
            job = service.create_job(smart(premium=151, cap=300), T)
            state = service.heartbeat(job['id'], T, q)
            runner = Runner(service, None, job['id'], simulate_fills=True, logger=lambda *a, **k: None)
            self.assertEqual(runner._simulate_fills(state, T, 352.4, q)['position_qty'], 1)
            with self.assertRaisesRegex(ValueError, 'daily premium cap'):   # 150.019 spent + 149.99 > 300
                service.create_job(smart(contract=TCH_PUT, premium=149.99, cap=300), T)
            sell = service.create_job(smart('sell_only'), T + timedelta(minutes=1))
            at_ = T + timedelta(minutes=1)
            state = service.heartbeat(sell['id'], at_, Quote(TCH, 0.12, 0.12, at_))
            runner = Runner(service, None, sell['id'], simulate_fills=True, logger=lambda *a, **k: None)
            state = runner._simulate_fills(state, at_, 352.4, Quote(TCH, 0.12, 0.12, at_))
            self.assertEqual((state['state'], state['position_qty']), ('DONE', 0))


class IndexOptionTests(unittest.TestCase):
    def test_hk_index_options_stop_before_the_broker_connects(self):
        argv = ['run', '--mode', 'paper', '--acc-id', str(SIM), '--manual', '--contract', TCH, '--symbol', 'HK.00700',
                '--trade-action', 'buy_only', '--max-entry-premium', '400', '--daily-premium-cap', '1000',
                '--end-at', '11:30', '--once']
        for row, message in ((hk_row(index_option_type='NORMAL'), 'index options are not supported'),
                             (hk_row(stock_owner='HK.800000'), 'invalid underlying symbol')):
            with self.subTest(row=row), tempfile.TemporaryDirectory() as tmp, \
                    mock.patch('custody.runner.OpenDMarket',
                               return_value=OpenDMarket(quote_context=HKQuoteContext(snapshot=[row]))), \
                    mock.patch('custody.broker.OpenDBroker.connect') as connect, \
                    self.assertRaisesRegex(ValueError, message):
                main(argv[0], argv[1:] + ['--db', str(Path(tmp) / 'x.sqlite')])
            connect.assert_not_called()


class Round2GuardTests(unittest.TestCase):
    def test_paper_smart_sell_uses_local_fills_when_broker_average_cost_is_na(self):
        class PaperNA(HKContext):
            def position_list_query(self, code, trd_env, acc_id, refresh_cache=False):
                held = self.positions.get(code, 0)
                return 0, [{'code': code, 'position_side': 'LONG', 'can_sell_qty': float(held),
                            'average_cost': 'N/A'}] if held else []

        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / 'p.sqlite')
            ctx = PaperNA()
            broker = OpenDBroker(ctx, HKMarket(), 'paper', SIM, trd_market='HK')
            service = CustodyService(db, str(SIM), Catalog(), HKCalendar(), mode='paper')
            controller = Controller(service, broker)
            buy = service.create_job(smart(premium=400, cap=1000), T)
            controller.step(buy['id'], T, Quote(TCH, 3.10, 3.35, T))
            ctx.fill(0, 1, 3.22)
            ctx.positions[TCH] = 1
            self.assertEqual(controller.step(buy['id'], T + timedelta(seconds=5))['state'], 'HELD')
            # Local buy fills supply the cost even though paper broker reports average_cost='N/A'.
            market = OpenDMarket(quote_context=HKQuoteContext(
                book=book(), trading_days=[{'time': DAY, 'trade_date_type': 'WHOLE'}]))
            code, events, _ = hk_cli(['run', '--mode', 'paper', '--acc-id', str(SIM), '--manual', '--contract', TCH,
                                      '--trade-action', 'sell_only', '--end-at', '11:30', '--once', '--db', db],
                                     market, broker, AdvancingClock(T + timedelta(seconds=10)))
            self.assertEqual(code, 0)
            self.assertEqual(next(e for e in events if e['event'] == 'start')['state'], 'IN')
            # External position without local fills still requires a positive broker average_cost.
            ctx.positions[TCH_PUT] = 1
            with self.assertRaisesRegex(ValueError, 'broker average_cost'):
                service.create_job(smart('sell_only', contract=TCH_PUT, name='ext'), T + timedelta(seconds=20),
                                   position=broker.position_snapshot(TCH_PUT, T + timedelta(seconds=20)))

    def test_zero_underlying_price_does_not_strand_confirmed_manual_buy_fill(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = HKContext()
            market = OpenDMarket(quote_context=HKQuoteContext(
                snapshot=[hk_row(), {'code': 'HK.00700', 'last_price': 0.0}]))
            service = CustodyService(Path(tmp) / 'db.sqlite', str(SIM), OpenDContractResolver(market),
                                     HKCalendar(), mode='paper')
            controller = Controller(service, OpenDBroker(ctx, market, 'paper', SIM, trd_market='HK'))
            job = service.create_job(smart(premium=400, cap=1000), T)
            controller.step(job['id'], T, Quote(TCH, 3.10, 3.35, T))
            ctx.fill(0, 1, 3.22)
            state = controller.step(job['id'], T + timedelta(seconds=5))
            self.assertEqual((state['state'], state['position_qty'], state['entry_underlying']), ('HELD', 1, None))

    def test_half_day_hk_session_blocks_post_close_sells_and_simulated_fills(self):
        from custody.models import OrderUpdate
        from custody.runner import Runner

        class HalfDay:
            def session(self, day):
                d = datetime.fromisoformat(day)
                return Session(day, d.replace(hour=9, minute=30, tzinfo=HKT), d.replace(hour=12, minute=0, tzinfo=HKT))

        with tempfile.TemporaryDirectory() as tmp:
            ctx = HKContext()
            ctx.positions[TCH] = 1
            broker = OpenDBroker(ctx, HKMarket(), 'paper', SIM, trd_market='HK')
            service = CustodyService(Path(tmp) / 'h.sqlite', str(SIM), Catalog(), HalfDay(), mode='paper')
            sell = service.create_job(smart('sell_only', end_at=at(11, 55).isoformat()), at(11, 40),
                                      position=broker.position_snapshot(TCH, at(11, 40)))
            after = at(13, 0, 1)
            q_after = Quote(TCH, 3.10, 3.20, after)
            state = service.heartbeat(sell['id'], after, q_after)
            self.assertEqual((state['attention'], state['orders']), ('SESSION_CLOSED', []))
            # Even an order created just before noon is canceled rather than simulated/dispatched after 12:00 close.
            dry = CustodyService(Path(tmp) / 'd.sqlite', 'test', Catalog(), HalfDay(), mode='dryrun')
            buy = dry.create_job(smart(premium=400, cap=1000, end_at=at(11, 55).isoformat()), at(11, 40))
            state = dry.heartbeat(buy['id'], at(11, 40), Quote(TCH, 3.10, 3.20, at(11, 40)))
            dry.apply_update(OrderUpdate(state['orders'][0]['client_order_id'], 1, 'FILLED', 1, at(11, 40),
                                         352.4, 3.20, at(11, 40)), at(11, 40))
            dsell = dry.create_job(smart('sell_only', end_at=at(11, 55).isoformat()), at(11, 50))
            state = dry.heartbeat(dsell['id'], at(11, 59, 55), Quote(TCH, 3.10, 3.20, at(11, 59, 55)))
            runner = Runner(dry, None, dsell['id'], simulate_fills=True, logger=lambda *a, **k: None)
            after_close = at(12, 0, 2)
            state = runner._simulate_fills(state, after_close, 352.4, Quote(TCH, 3.10, 3.20, after_close))
            self.assertEqual(state['position_qty'], 1)

    def test_restart_does_not_bypass_index_rejection_and_missing_hk_tick_raises(self):
        import sqlite3
        days = [{'time': DAY, 'trade_date_type': 'WHOLE'}]
        argv = ['dryrun', '--manual', '--contract', TCH, '--trade-action', 'buy_only', '--once', '--intent-only',
                '--max-entry-premium', '400', '--daily-premium-cap', '1000', '--end-at', '11:30']
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'd.sqlite'
            hk_cli(argv + ['--db', str(db_path)],
                   OpenDMarket(quote_context=HKQuoteContext(book=book(), trading_days=days)))
            # Explicit index-option rejection must not fall back to the saved DB row.
            with self.assertRaisesRegex(ValueError, 'index options are not supported'):
                hk_cli(argv + ['--db', str(db_path)],
                       OpenDMarket(quote_context=HKQuoteContext(snapshot=[hk_row(index_option_type='NORMAL')],
                                                                book=book(), trading_days=days)))
            # A legacy persisted HK job missing price_spread must fail rather than use the US tick grid.
            with sqlite3.connect(db_path) as conn:
                row_id, raw = conn.execute('SELECT id, body FROM jobs').fetchone()
                body = json.loads(raw)
                body['contract']['price_spread'] = None
                conn.execute('UPDATE jobs SET body=? WHERE id=?', (json.dumps(body), row_id))
            service = CustodyService(db_path, 'opend-dryrun', Catalog(), HKCalendar(), mode='dryrun')
            later = T + timedelta(seconds=35)
            with self.assertRaisesRegex(ValueError, 'missing price_spread'):
                service.heartbeat(row_id, later, Quote(TCH, 0.004, 0.005, later))


if __name__ == '__main__':
    unittest.main()
