"""Match a ticker from a trader's ledger to a code of the data set by its full code only.

Ledger tickers are bare ('U') or full ('US.U').  Matching on the part after the last dot confused 'US.U' with
'US.PORT.U' (and a preferred share such as 'US.MTB.PRL' with its common stock); here a bare ticker becomes
'<MARKET>.<ticker>' and must equal a code exactly.
"""
from __future__ import annotations

PREFIX = {'us': 'US', 'hk': 'HK', 'cn': ('SH', 'SZ')}


def full_code(ticker, market):
    t = ticker.strip().upper()
    prefixes = PREFIX[market] if isinstance(PREFIX[market], tuple) else (PREFIX[market],)
    if t.split('.', 1)[0] in prefixes:
        return t
    if market == 'cn':
        raise ValueError(f'A-share ticker {ticker!r} needs its SH. / SZ. prefix')
    if market == 'hk' and t.isdigit():
        t = t.zfill(5)              # HK.00700
    return f'{prefixes[0]}.{t}'


def match(ticker, codes, market='us'):
    """The code of `codes` equal to the full code of `ticker`, else None."""
    code = full_code(ticker, market)
    return code if code in set(codes) else None
