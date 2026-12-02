"""Read-only OpenD market-data adapters for the runner and the daily data freeze.

Hard guarantee
--------------
Everything here uses ``OpenQuoteContext`` only. This module never imports or
calls ``OpenSecTradeContext``, ``unlock_trade``, ``place_order`` or any other
broker mutation API; orders go only through :mod:`custody.broker`.

``futu-api`` is imported lazily so unit tests can run without it and so this
file can be inspected/source-scanned without side effects.
"""
from __future__ import annotations

from datetime import date, datetime, time as dtime, timedelta
import os
from pathlib import Path

from .dataset import parse_any_option_code, parse_option_code
from .marketdata import Bar, _day, _local_time, _num, normalize_bar_rows
from .models import (MARKETS, Contract, Quote, Session, market_code, market_spec, qualified_symbol,
                     symbol as normalize_symbol)

__all__ = ['DEFAULT_HOST', 'DEFAULT_PORT', 'OpenDMarket', 'OpenDContractResolver',
           'OpenDTradingCalendar', 'FORBIDDEN_TRADE_NAMES']


DEFAULT_HOST = '127.0.0.1'
DEFAULT_PORT = 11111

FORBIDDEN_TRADE_NAMES = (
    'OpenSecTradeContext',
    'place_order',
    'unlock_trade',
    'modify_order',
    'cancel_all_order',
)


def _futu():
    # Futu's logger indexes HOME even in systemd's minimal service environment.
    os.environ.setdefault('HOME', str(Path.home()))
    try:
        import futu  # noqa: WPS433 - intentionally lazy
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise RuntimeError('futu-api is required for OpenD commands; pip install futu-api') from exc
    return futu


def _records(frame):
    """Convert a futu/pandas DataFrame to a plain list of dicts without importing pandas."""
    if frame is None:
        return []
    if hasattr(frame, 'to_dict'):
        try:
            return list(frame.to_dict(orient='records'))
        except TypeError:  # pragma: no cover - defensive
            return list(frame.to_dict('records'))
    return list(frame)


class OpenDMarket:
    """Thin read-only quote wrapper. Every method is observation only."""

    def __init__(self, host=None, port=None, quote_context=None):
        self.host = host or os.environ.get('FUTU_HOST', DEFAULT_HOST)
        self.port = int(port or os.environ.get('FUTU_PORT', DEFAULT_PORT))
        self._ctx = quote_context
        self._owns_ctx = quote_context is None
        self._owners = {}

    @property
    def context(self):
        if self._ctx is None:
            futu = _futu()
            self._ctx = futu.OpenQuoteContext(host=self.host, port=self.port)
        if type(self._ctx).__name__ in FORBIDDEN_TRADE_NAMES or 'Trade' in type(self._ctx).__name__:
            raise RuntimeError('read-only guarantee: trade context rejected')
        return self._ctx

    def close(self):
        if self._ctx is not None and self._owns_ctx:
            try:
                self._ctx.close()
            finally:
                self._ctx = None
        else:
            self._ctx = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def snapshot(self, codes):
        """Return ``{code: row}`` for the requested codes. Read-only."""
        codes = [str(c).upper() for c in codes]
        ret, data = self.context.get_market_snapshot(codes)
        if ret != 0:
            raise RuntimeError('get_market_snapshot failed: ' + str(data))
        return {str(row.get('code', '')).upper(): row for row in _records(data)}

    def quote(self, contract, now=None):
        """Return a provider-timestamped ``Quote``; unknown time is unavailable.

        HK: the snapshot ``update_time`` moves only on trades (often minutes stale), so the order book's
        per-side receive times come first; the older side dates the quote and ``now`` is never used as a time.
        """
        contract = str(contract).upper()
        spec = market_spec(contract)
        if spec.code == 'HK' and hasattr(self.context, 'get_order_book'):
            found = self._book_quote(contract, spec)
            if found is not None:
                return found
        row = self.snapshot([contract]).get(contract)
        if row is None:
            raise KeyError('contract not present in OpenD snapshot: ' + contract)
        bid, ask = _num(row.get('bid_price')), _num(row.get('ask_price'))
        if bid is None or ask is None or bid <= 0 or ask <= 0 or ask < bid:
            return None
        as_of = _local_time(row.get('update_time'), spec.tz)
        if as_of is None:
            return None
        return Quote(contract, bid, ask, as_of)

    def _book_quote(self, contract, spec):
        try:
            ret, book = self.context.get_order_book(contract, num=1)
        except Exception:  # noqa: BLE001 - the snapshot below is an independent source
            return None
        if ret != 0 or not hasattr(book, 'get'):
            return None
        bids, asks = book.get('Bid') or [], book.get('Ask') or []
        if not bids or not asks:
            return None
        bid, ask = _num(bids[0][0]), _num(asks[0][0])
        if bid is None or ask is None or bid <= 0 or ask < bid:
            return None
        t_bid, t_ask = (_local_time(book.get(k), spec.tz) for k in ('svr_recv_time_bid', 'svr_recv_time_ask'))
        if t_bid is None or t_ask is None:   # an undated side may be arbitrarily old
            return None
        return Quote(contract, bid, ask, min(t_bid, t_ask))

    def underlying_code(self, contract):
        """OpenD code of an option's underlying: US from the code, HK from the snapshot's ``stock_owner``."""
        contract = str(contract).strip().upper()
        if market_code(contract) == 'US':
            return 'US.' + parse_option_code(contract)[0]
        if contract not in self._owners:
            row = self.snapshot([contract]).get(contract) or {}
            owner = str(row.get('stock_owner') or '').strip().upper()
            if not owner.startswith('HK.'):
                raise ValueError('OpenD has no HK stock_owner for ' + contract)
            self._owners[contract] = normalize_symbol(owner)
        return self._owners[contract]

    def underlying_mark(self, symbol, now=None):
        """Return the underlying last price or ``None`` when unavailable."""
        code = qualified_symbol(str(symbol))
        row = self.snapshot([code]).get(code)
        if row is None:
            return None
        price = _num(row.get('last_price'))
        return price if price is not None and price > 0 else None

    def subscribe(self, codes, subtypes=None):
        """Subscribe for streaming quotes; returns the OpenD message."""
        futu = _futu()
        subs = subtypes or [futu.SubType.QUOTE, futu.SubType.K_1M]
        ret, msg = self.context.subscribe([str(c).upper() for c in codes], list(subs))
        if ret != 0:
            raise RuntimeError('subscribe failed: ' + str(msg))
        return msg

    def unsubscribe_all(self):
        try:
            self.context.unsubscribe_all()
        except Exception:  # noqa: BLE001 - best effort on shutdown
            pass

    def trading_days(self, start, end, market='US'):
        """OpenD exchange calendar (read-only)."""
        ret, data = self.context.request_trading_days(market=market, start=str(start), end=str(end))
        if ret != 0:
            raise RuntimeError('request_trading_days failed: ' + str(data))
        return _records(data)

    def option_chain(self, code, expiry, right=None):
        """List real option contracts for one underlying+expiry (read-only).

        Used by the daily freeze to pick the near-ATM contract instead of guessing
        strikes from text. Returns plain row dicts.
        """
        futu = _futu()
        if right == 'CALL':
            option_type = futu.OptionType.CALL
        elif right == 'PUT':
            option_type = futu.OptionType.PUT
        else:
            option_type = futu.OptionType.ALL
        ret, data = self.context.get_option_chain(
            code=str(code).upper(), start=str(expiry), end=str(expiry),
            option_type=option_type, option_cond_type=futu.OptionCondType.ALL,
        )
        if ret != 0:
            raise RuntimeError('get_option_chain failed for %s %s: %s' % (code, expiry, data))
        return _records(data)

    def request_kline(self, code, ktype, start, end, max_count=1000):
        """Page ``request_history_kline`` and return a list of row dicts."""
        futu = _futu()
        kl = getattr(futu.KLType, ktype)
        rows, page = [], None
        while True:
            ret, data, page = self.context.request_history_kline(
                str(code).upper(), start=str(start), end=str(end), ktype=kl,
                autype=futu.AuType.NONE, max_count=max_count, page_req_key=page,
            )
            if ret != 0:
                raise RuntimeError('request_history_kline failed for %s %s: %s' % (code, ktype, data))
            rows.extend(_records(data))
            if page is None:
                break
        return rows

    def current_kline(self, code, count, ktype):
        """Real-time K-line (requires a prior K-subscription); read-only."""
        futu = _futu()
        ret, data = self.context.get_cur_kline(str(code).upper(), int(count), getattr(futu.KLType, ktype))
        if ret != 0:
            raise RuntimeError('get_cur_kline failed for %s %s: %s' % (code, ktype, data))
        return _records(data)

    # --- normalized bars ---------------------------------------------------------
    def history_bars(self, code, ktype, start, end, boundary=None):
        """Normalized completed :class:`Bar`s from OpenD history (read-only)."""
        interval = '1m' if str(ktype).upper() in ('K_1M', 'K1M') else str(ktype).lower()
        rows = self.request_kline(code, ktype, start, end)
        return normalize_bar_rows(rows, code, interval=interval, boundary=boundary, source='opend_kline')

    def current_bars(self, code, count, ktype, boundary=None):
        """Normalized bars from the subscribed stream (read-only)."""
        interval = '1m' if str(ktype).upper() in ('K_1M', 'K1M') else str(ktype).lower()
        rows = self.current_kline(code, count, ktype)
        return normalize_bar_rows(rows, code, interval=interval, boundary=boundary, source='opend_stream')


class OpenDContractResolver:
    """Resolve exact broker option metadata from OpenD; never guesses."""

    def __init__(self, market):
        self.market = market
        self._cache = {}

    def nearest_expiry(self, underlying, day):
        ret, data = self.market.context.get_option_expiration_date(qualified_symbol(underlying))
        if ret != 0:
            raise RuntimeError('get_option_expiration_date failed: ' + str(data))
        dates = sorted({_day(row.get('strike_time')) for row in _records(data)} - {None, ''})
        return next((expiry for expiry in dates if expiry >= day), None)

    def resolve(self, code):
        code = str(code).strip().upper()
        if code not in self._cache:
            self._cache[code] = self._resolve(code)
        return self._cache[code]

    def _resolve(self, code):
        market, underlying, expiry, right_from_code, strike_from_code = parse_any_option_code(code)
        spec = market_spec(code)
        row = self.market.snapshot([code]).get(code)
        if row is None:
            raise ValueError('contract not found in OpenD: ' + code)
        raw_right = str(row.get('option_type', '')).strip().upper()
        right = raw_right if raw_right in ('CALL', 'PUT') else right_from_code
        expiry = _day(row.get('strike_time')) or expiry
        strike = _num(row.get('option_strike_price'))
        if strike is None:
            strike = strike_from_code
        status = str(row.get('sec_status', 'NORMAL')).strip().upper()
        tradable = bool(row.get('option_valid')) and status in ('', 'NORMAL')
        # ``lot_size`` in the snapshot is the contract size (100 shares), not the
        # orderable lot; options are orderable in single-contract units.
        if market == 'US':
            multiplier = int(_num(row.get('option_contract_multiplier')) or 100)
            return Contract(code, underlying, expiry, right, strike, multiplier, 1, 'USD', tradable)
        # HK: the code root (TCH) is an option class; the underlying and the contract size (20 to 2500
        # shares) come only from OpenD - a wrong multiplier would misstate every premium cap.
        # Index options (HSI, HHI) clear as futures, not through the securities account.
        if str(row.get('index_option_type') or 'N/A').strip().upper() not in ('', 'N/A', 'NONE'):
            raise ValueError('HK index options are not supported; stock options only: ' + code)
        owner = str(row.get('stock_owner') or '').strip().upper()
        if not owner.startswith('HK.'):
            raise ValueError('OpenD snapshot has no HK stock_owner for ' + code)
        owner = normalize_symbol(owner)
        size = _num(row.get('option_contract_multiplier'))
        if size is None:
            size = _num(row.get('option_contract_size'))
        if size is None or size <= 0:
            raise ValueError('OpenD snapshot has no valid HK contract multiplier for ' + code)
        size = int(size) if size == int(size) else float(size)   # corporate-action adjusted sizes are fractional
        spread = _num(row.get('price_spread'))
        if spread is None or spread <= 0:
            raise ValueError('OpenD snapshot has no valid price_spread for ' + code)
        owners = getattr(self.market, '_owners', None)
        if isinstance(owners, dict):   # later fills need no extra snapshot to find the underlying
            owners[code] = owner
        return Contract(code, owner, expiry, right, strike, size, 1, spec.currency, tradable, spread)


class OpenDTradingCalendar:
    """Real OpenD trading calendar. A day OpenD does not mark WHOLE closes early (US 13:00 ET, HK 12:00 HKT)."""

    def __init__(self, market, market_code='US'):
        if market_code not in MARKETS:
            raise ValueError('unknown market: %r' % (market_code,))
        self.market = market
        self.market_code = market_code
        self._cache = {}

    def session(self, day):
        day = date.fromisoformat(day).isoformat()
        rows = self._cache.get(day)
        if rows is None:
            rows = self.market.trading_days(day, day, self.market_code)
            self._cache[day] = rows
        row = next((r for r in rows if str(r.get('time'))[:10] == day), None)
        if row is None:
            raise ValueError('not a %s trading day per OpenD: %s' % (self.market_code, day))
        early = str(row.get('trade_date_type', 'WHOLE')).strip().upper() != 'WHOLE'
        d, spec = date.fromisoformat(day), MARKETS[self.market_code]
        return Session(day, datetime.combine(d, spec.open_time, tzinfo=spec.tz),
                       datetime.combine(d, spec.early_close if early else spec.close_time, tzinfo=spec.tz))
