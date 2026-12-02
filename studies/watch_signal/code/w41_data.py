"""Offline W41 split gates, point-in-time inputs and forward labels (Hong Kong time)."""
from __future__ import annotations

from bisect import bisect_left
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from contextlib import contextmanager, ExitStack
from functools import lru_cache
import gzip
import hashlib
import io
import os
from zipfile import ZipFile
import json
import math
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[3] / 'data' / 'hk-options-universe-v1'
DAILY_WARMUP_START = '2024-01-02'
MINUTE_WARMUP_START = '2025-11-03'
FEATURES_WARMUP_START = '2025-05-02'
DISCOVERY_START = '2025-11-25'
DISCOVERY_SIGNAL_START = '2025-12-16'
DISCOVERY_END = '2026-05-13'
INTERNAL_PURGE_START, INTERNAL_PURGE_END = '2026-05-14', '2026-05-20'
INTERNAL_VAL_START, INTERNAL_VAL_END = '2026-05-21', '2026-08-10'
EXTERNAL_PURGE_START, EXTERNAL_PURGE_END = '2026-08-11', '2026-08-14'
SEALED_TEST_START = '2026-08-15'
BLOCKS = {'D1': (DISCOVERY_SIGNAL_START, '2026-02-04'),
          'D2': ('2026-02-05', '2026-03-25'), 'D3': ('2026-03-26', DISCOVERY_END),
          'V1': (INTERNAL_VAL_START, '2026-07-02'), 'V2': ('2026-07-03', INTERNAL_VAL_END)}
HK_COST_BP = 12.0
HKEX = tuple('otm_cv otm_cd otm_pv otm_pd s_otm_cv s_otm_cd s_otm_pv s_otm_pd dte1_cv dte1_pv has_1dte iv_c5 iv_p5 tot_vol spot tot_cv tot_pv tot_cd tot_pd tot_oi_c tot_oi_p'.split())
FEATURES = tuple('iv hv call_oi put_oi call_volume put_volume option_volume in_flow main_in_flow super_in_flow'.split())
BLOCKED = {'hkex_universe.json', 'hkex_audit.json', 'opend_audit.json'}


class SealedTestAccessError(ValueError):
    pass


class StageIsolationError(ValueError):
    pass


def _day(day: str) -> str:
    if day >= SEALED_TEST_START:
        raise SealedTestAccessError(day)
    if date.fromisoformat(day).isoformat() != day:
        raise ValueError(day)
    return day


def _timestamp(ts: str) -> None:
    _day(ts[:10])
    if len(ts) != 19 or datetime.fromisoformat(ts).isoformat(' ', timespec='seconds') != ts:
        raise ValueError(ts)


def limit(stage: str, max_date: str | None, price: bool, cut_ts: str | None) -> str:
    if max_date is not None:
        _day(max_date)
    if cut_ts is not None:
        _timestamp(cut_ts)
    if stage == 'prefix_replay':
        if cut_ts is None or cut_ts[:10] > INTERNAL_VAL_END:
            raise StageIsolationError('prefix_replay requires a training-period timestamp')
        cap = cut_ts[:10]
    elif cut_ts is None and stage == 'discovery':
        cap = INTERNAL_PURGE_END if price else DISCOVERY_END
    elif cut_ts is None and stage == 'internal_val':
        cap = EXTERNAL_PURGE_END if price else INTERNAL_VAL_END
    else:
        raise StageIsolationError(stage)
    if max_date and max_date > cap:
        raise StageIsolationError(f'{stage}: {max_date} exceeds {cap}')
    return max_date or cap


@lru_cache(maxsize=1)
def _release(path, inode, size, modified):
    # Authenticate the opaque compressed release once, before accessing any member.
    with Path(path).open('rb') as stream:
        digest = hashlib.file_digest(stream,'sha256').hexdigest()
    if digest!='bf62ad7cd4ff7713a9ad0a2be10dec2e66fd344adc8e212df08555dbd66f0736':
        raise StageIsolationError('Unexpected offline dataset release')
    return ZipFile(path)


@contextmanager
def _release_member(archive,path):
    stat = os.stat(archive)
    release = _release(archive,stat.st_ino,stat.st_size,stat.st_mtime_ns)
    with ExitStack() as stack:
        raw = stack.enter_context(release.open((Path(ROOT.name)/path.relative_to(ROOT)).as_posix()))
        if path.suffix=='.gz':
            raw = stack.enter_context(gzip.GzipFile(fileobj=raw,mode='rb'))
        yield stack.enter_context(io.TextIOWrapper(raw,encoding='utf-8'))


def _open(path: Path):
    if path.name in BLOCKED or path.resolve().name in BLOCKED:
        raise StageIsolationError(path.name)
    archive = os.environ.get('W41_DATA_ARCHIVE')
    if archive and path.is_relative_to(ROOT):
        return _release_member(archive,path)
    opener = gzip.open if path.suffix == '.gz' else open
    return opener(path, 'rt', encoding='utf-8')


def manifest(root: Path = ROOT) -> tuple[list[str], list[str]]:
    with _open(root / 'manifest.json') as stream:
        metadata = stream.buffer.read(65537)
    if len(metadata) > 65536:
        raise ValueError('Unexpected manifest size')
    lists = {}
    for match in re.finditer(rb'"(universe_symbols|indices)"\s*:\s*(\[[^\[\]]*\])', metadata):
        lists[match[1]] = json.loads(match[2])
    return lists[b'universe_symbols'], lists[b'indices']


def _symbol(symbol: str) -> str:
    if not re.fullmatch(r'HK\.[0-9]{5,6}', symbol):
        raise ValueError(symbol)
    return symbol


@dataclass(frozen=True, slots=True)
class Bar:
    ts: str
    open: float
    high: float
    low: float
    close: float
    volume: float

    @property
    def data_ready_ts(self) -> str:
        return self.ts + ' 20:30:00' if len(self.ts) == 10 else self.ts


def bars(symbol: str, kind: str, *, stage: str, max_date: str | None = None,
         cut_ts: str | None = None, root: Path = ROOT, forward_prices: bool = False,
         min_date: str | None = None) -> Iterator[Bar]:
    fields = bar_fields(symbol, kind, stage=stage, max_date=max_date, cut_ts=cut_ts,
                        min_date=min_date, root=root, forward_prices=forward_prices)
    return (Bar(ts, *map(float, payload.split(b','))) for ts, payload in fields)


def bar_fields(symbol: str, kind: str, *, stage: str, max_date: str | None = None,
         cut_ts: str | None = None, root: Path = ROOT, forward_prices: bool = False,
         min_date: str | None = None) -> Iterator[tuple[str, bytes]]:
    """Purge prices require an explicit label-only request. Signals use the shorter cap."""
    return _csv_rows(symbol,kind,stage,max_date,cut_ts,root,forward_prices,min_date,False)


_PURGE_LO = INTERNAL_PURGE_START.encode('ascii')
_PURGE_HI = INTERNAL_PURGE_END.encode('ascii')
_EXTERNAL_LO = EXTERNAL_PURGE_START.encode('ascii')


def _purge(day: bytes) -> bool:
    return _PURGE_LO <= day <= _PURGE_HI or day >= _EXTERNAL_LO


def calendar_timestamps(kind: str, *, stage: str, cut_ts: str | None = None,
                        root: Path = ROOT, min_date: str | None = None) -> Iterator[str]:
    """Read only the time column of the exchange index, including silent sessions."""
    if kind not in ('index_daily','index_minute'):
        raise ValueError('Expected an exchange index calendar')
    rows = _csv_rows('HK.800000',kind,stage,None,cut_ts,root,True,min_date,True)
    return (ts for ts,_ in rows)


def calendar_sessions(*, stage: str, cut_ts: str | None = None, root: Path = ROOT) -> Iterator[str]:
    return calendar_timestamps('index_daily',stage=stage,cut_ts=cut_ts,root=root)


def _csv_rows(symbol,kind,stage,max_date,cut_ts,root,forward_prices,min_date,clock_only):
    end = limit(stage, max_date, forward_prices, cut_ts)
    _symbol(symbol)
    paths = {'daily': f'daily/{symbol}.csv.gz', 'minute': f'bars_1m/{symbol}.csv.gz',
             'index_daily': f'index/{symbol}_daily.csv.gz', 'index_minute': f'index/{symbol}_1m.csv.gz'}
    minute = kind in ('minute', 'index_minute')
    start = MINUTE_WARMUP_START if minute else DAILY_WARMUP_START
    if min_date is not None:
        limit(stage, min_date, forward_prices, cut_ts)
        start = max(start, min_date)
    start_bytes = start.encode('ascii')
    path = root / paths[kind]
    end_bytes = end.encode('ascii')

    def rows():
        with _open(path) as stream:
            raw = stream.buffer
            header = next(raw).strip().split(b',')
            offset = header.index(b'time_key')
            for line in raw:
                pos = line.index(b',') + 1 if offset else 0
                day_bytes = line[pos:pos + 10]
                if day_bytes > end_bytes:
                    break
                if day_bytes < start_bytes or (not forward_prices and _purge(day_bytes)):
                    continue
                ts = line[pos:pos + (19 if minute else 10)].decode('ascii')
                if cut_ts and (ts if minute else ts + ' 20:30:00') > cut_ts:
                    break
                yield ts, b'' if clock_only else line[pos+len(ts)+1:].rstrip()
    return rows()


# Split on the flat record's closing delimiter. Never feed a rejected payload
# to a text or JSON decoder. The outer HKEX symbol survives chunk boundaries.
_ENTRY = re.compile(rb'(?:"(HK\.\d{5})"\s*:\s*\{\s*)?"(\d{4}-\d\d-\d\d)"\s*:\s*(\{)')


def records(kind: str, *, stage: str, symbol: str | None = None, max_date: str | None = None,
            cut_ts: str | None = None, root: Path = ROOT) -> Iterator[tuple[str, str, dict]]:
    end = limit(stage, max_date, False, cut_ts)
    if kind == 'features':
        path = root / 'features' / f'{_symbol(symbol or "")}_daily.json'
        fields, start = FEATURES, FEATURES_WARMUP_START
    elif kind == 'hkex':
        path = root / 'hkex_otm_daily_all.json.gz'
        fields, start = HKEX, DISCOVERY_START
    else:
        raise StageIsolationError(kind)

    start_bytes, end_bytes = start.encode('ascii'), end.encode('ascii')

    def rows():
        current = symbol
        tail = b''
        with _open(path) as stream:
            while chunk := stream.buffer.read(65536):
                pieces = (tail + chunk).split(b'}')
                tail = pieces.pop()
                for piece in pieces:
                    match = _ENTRY.search(piece)
                    if match is None:
                        if piece.strip(b' \t\r\n,{'):
                            raise ValueError('Malformed flat record header')
                        continue
                    if match[1]:
                        current = match[1].decode('ascii')
                    if kind=='features' and match[2]>end_bytes:
                        return
                    if not start_bytes <= match[2] <= end_bytes or _purge(match[2]):
                        continue
                    day = match[2].decode('ascii')
                    if cut_ts and day + ' 20:30:00' > cut_ts:
                        continue
                    if symbol is None or current == symbol:
                        data = json.loads(piece[match.start(3):] + b'}')
                        yield current, day, {key: data.get(key) for key in fields}
                if kind == 'features':
                    pending = _ENTRY.search(tail)
                    if pending and pending[2]>end_bytes:
                        return
            if tail.strip():
                raise ValueError('Truncated JSON')
    return rows()


def data_ready_ts(day: str) -> str:
    return _day(day) + ' 20:30:00'


def require_available(day: str, trade_ts: str, calendar: Collection[str]) -> None:
    _day(day)
    _timestamp(trade_ts)
    if (day not in calendar or trade_ts[:10] not in calendar or day >= trade_ts[:10]
            or trade_ts[11:] < '09:30:00' or trade_ts < data_ready_ts(day)):
        raise StageIsolationError(f'{day} unavailable at {trade_ts}')


def hkex_baselines(day: str, calendar: Sequence[str], observations: Mapping[str, dict]
                   ) -> dict[str, tuple[float, float] | None]:
    """Median and P75 for each field over exactly 15 prior exchange sessions."""
    end = bisect_left(calendar, _day(day))
    if end == len(calendar) or calendar[end] != day:
        raise ValueError('Expected an exchange session')
    window = [observations.get(d, {}) for d in calendar[max(0, end - 15):end]]
    result = {}
    for key in HKEX:
        values = [row.get(key) for row in window]
        if len(values) < 15 or None in values:
            result[key] = None
        else:
            values.sort()
            result[key] = (values[7], (values[10] + values[11]) / 2)
    return result


def _prior_window(history: Sequence[Bar], day: str, calendar: Sequence[str], n: int) -> Sequence[Bar]:
    pos = bisect_left(calendar, _day(day))
    if pos < n or pos >= len(calendar) or calendar[pos] != day:
        return ()
    end = bisect_left(history, day, key=lambda b: b.ts)
    window = history[max(0,end-n):end]
    if [b.ts for b in window] != list(calendar[pos-n:pos]):
        return ()
    return window


def atr14(history: Sequence[Bar], day: str, calendar: Sequence[str]) -> float | None:
    window = _prior_window(history,day,calendar,15)
    if not window:
        return None
    return sum(max(b.high,a.close)-min(b.low,a.close) for a,b in zip(window,window[1:]))/14


def above_ma20(history: Sequence[Bar], day: str, prior_session: str, calendar: Sequence[str]) -> bool | None:
    window = _prior_window(history,day,calendar,20)
    if not window or window[-1].ts != prior_session:
        return None
    return window[-1].close > sum(b.close for b in window)/20


def regime(index_votes: Sequence[bool | None], breadth: float) -> str:
    if len(index_votes) != 2 or None in index_votes or not 0 <= breadth <= 1:
        raise ValueError('Missing market input')
    if all(index_votes) and breadth >= 0.6:
        return 'UP'
    if not any(index_votes) and breadth <= 0.4:
        return 'DOWN'
    return 'RANGE'


@dataclass(frozen=True, slots=True)
class MarketRegime:
    label: str | None
    breadth: float | None
    coverage: int


def market_regime(day: str, calendar: Sequence[str], indices: Mapping[str, Sequence[Bar]],
                  universe: Mapping[str, Sequence[Bar]]) -> MarketRegime:
    """Use the previous exchange session and the manifest's 166-stock universe."""
    i = bisect_left(calendar, _day(day))
    if i == 0 or i == len(calendar) or calendar[i] != day:
        raise ValueError('Missing prior exchange session')
    if set(indices) != {'HK.800000', 'HK.800700'} or len(universe) != 166:
        raise ValueError('Unexpected W41 market universe')
    prior = calendar[i - 1]
    require_available(prior, day + ' 09:30:00', calendar)
    votes = [above_ma20(history, day, prior, calendar) for history in universe.values()]
    coverage = len(universe) - votes.count(None)
    if not coverage:
        return MarketRegime(None,None,0)
    breadth = votes.count(True) / coverage
    index_votes = [above_ma20(history, day, prior, calendar) for history in indices.values()]
    return MarketRegime(None if None in index_votes else regime(index_votes,breadth),breadth,coverage)


def session(ts: str) -> str | None:
    clock = ts[11:]
    if clock == '09:30:00':
        return 'auction'
    if len(clock) == 8 and clock.endswith(':00'):
        if '09:31:00' <= clock <= '12:00:00':
            return 'am'
        if '13:01:00' <= clock <= '16:00:00':
            return 'pm'
    return None


@dataclass(frozen=True, slots=True)
class Fill:
    bar: Bar | None
    reason: str | None

    @property
    def unfillable(self) -> bool:
        return self.bar is None


def next_open(signal: Bar, following: Bar | None, atr: float) -> Fill:
    period = session(signal.ts)
    if period not in ('am', 'pm') or signal.ts[11:] in ('12:00:00', '16:00:00'):
        return Fill(None, 'session_boundary')
    expected = (datetime.fromisoformat(signal.ts) + timedelta(minutes=1)).isoformat(' ')
    if following is None or following.ts != expected or session(following.ts) != period:
        return Fill(None, 'missing_minute')
    if not all(map(math.isfinite,(signal.close,following.open,following.high,following.low,following.close,following.volume))):
        return Fill(None,'invalid_bar')
    if following.volume <= 0:
        return Fill(None, 'zero_volume')
    if not math.isfinite(atr) or atr <= 0:
        return Fill(None, 'missing_atr')
    gap, cap = abs(following.open - signal.close), 0.8 * atr
    if gap > cap and not math.isclose(gap, cap, rel_tol=1e-12):
        return Fill(None, 'gap')
    return Fill(following, None)


@dataclass(frozen=True, slots=True)
class PathLabel:
    ret_close: float | None
    ret_1d: float | None
    ret_2d: float | None
    ret_3d: float | None
    ret_4d: float | None
    mfe_atr: float | None
    mae_before_mfe_atr: float | None
    delta_iv: float | None
    excursions: tuple[tuple[float, float] | None, ...]


def forward_path(entry: Bar, direction: int, atr: float, days: Sequence[str],
                 minutes: Mapping[str, Sequence[Bar]], closes: Mapping[str, float],
                 iv: Mapping[str, float | None], initial_iv: float | None, *,
                 stage: str, expected_minutes: Mapping[str, Collection[str]]) -> PathLabel:
    """days contains five consecutive exchange sessions starting on the fill date.
    Minute extremes include the fill candle. Same-candle adverse extreme goes first.
    Reject incomplete minute paths independently of available official closes.
    """
    if len(days) != 5 or list(days) != sorted(set(days)) or entry.ts[:10] != days[0]:
        raise ValueError('Expected five ordered exchange sessions from fill')
    limit(stage, days[-1], True, None)
    lo, hi = (DISCOVERY_SIGNAL_START, DISCOVERY_END) if stage == 'discovery' else (INTERNAL_VAL_START, INTERNAL_VAL_END)
    if not lo <= days[0] <= hi:
        raise StageIsolationError(days[0])
    if direction not in (-1, 1) or atr <= 0 or entry.open <= 0:
        raise ValueError('Invalid label inputs')
    exchange_days = sorted(d for d in expected_minutes if days[0] <= d <= days[-1])
    if list(days) != exchange_days:
        raise ValueError('Path skips an exchange session')
    returns = [direction * (closes[d] / entry.open - 1) if d in closes else None for d in days]
    best = worst = prior_mae = 0.
    excursions = []
    complete = True
    for d in days:
        expected = expected_minutes[d]
        observed = 0
        last_ts = ""
        for b in minutes.get(d, ()):
            if b.ts < entry.ts or b.ts not in expected:
                continue
            if b.ts <= last_ts:
                raise ValueError("Unsorted or duplicate minute")
            last_ts = b.ts
            observed += 1
            high, low = ((b.high, b.low) if direction == 1 else (b.low, b.high))
            worst = max(worst, direction * (entry.open - low))
            reward = direction * (high - entry.open)
            if reward > best:
                best, prior_mae = reward, worst
        complete &= observed == sum(t >= entry.ts for t in expected) and observed > 0
        excursions.append((best / atr, prior_mae / atr) if complete else None)
    final_iv = iv.get(days[-1]) if days[-1] <= hi else None
    delta = final_iv - initial_iv if final_iv is not None and initial_iv is not None else None
    return PathLabel(*returns, best / atr if complete else None, prior_mae / atr if complete else None, delta, tuple(excursions))
