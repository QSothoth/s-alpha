"""Prior-night daily orders. No trader labels or current-session prices in plans."""
from dataclasses import dataclass
import math


@dataclass(frozen=True)
class OrderPolicy:
    enabled: bool = False
    kind: str = 'breakout'
    n: int = 1
    epsilon: float = 0.
    gap_adr: float = 1.
    delta: float = 0.
    gap: float = .10
    volume_ratio: float = 1.
    stop_mode: str = 'percent'
    stop_pct: float = .025
    stop_adr: float = .25
    reclaim: bool = False


@dataclass(frozen=True)
class Pending:
    j: int
    kind: str
    level: float
    previous_low: float
    adr: float
    volume_ok: bool


INTRADAY = tuple(prefix+kind for prefix in ('r041_', 'r041_retry_')
                 for kind in ('breakout', 'ema9', 'ema21', 'ep'))


def pending(A, d, j, policy):
    """Read only rows strictly before d, including the monetary ADR conversion."""
    if not policy.enabled or d < max(21, policy.n):
        return None
    previous, low, adr = (float(A[k][d-1, j]) for k in ('close', 'low', 'adr'))
    if not all(math.isfinite(v) and v > 0 for v in (previous, low, adr)):
        return None
    if policy.kind == 'breakout':
        highs = [float(v) for v in A['high'][d-policy.n:d, j]]
        if not all(math.isfinite(v) and v > 0 for v in highs):
            return None
        level = max(highs)*(1+policy.epsilon)
    elif policy.kind in ('ema9', 'ema21'):
        level = float(A['e9' if policy.kind == 'ema9' else 'e21'][d-1, j])*(1+policy.delta)
    elif policy.kind == 'ep':
        level = previous*(1+policy.gap)
    else:
        raise ValueError('Unknown order kind')
    volumes = [float(v) for v in A['_stage_panel']['volume'][d-21:d-1, j]]
    volume = float(A['_stage_panel']['volume'][d-1, j])
    volume_ok = (all(math.isfinite(v) and v >= 0 for v in volumes) and
                 math.isfinite(volume) and sum(volumes) > 0 and
                 volume >= policy.volume_ratio*sum(volumes)/len(volumes))
    if not math.isfinite(level) or level <= 0:
        return None
    return Pending(j, policy.kind, level, low, previous*adr/100, volume_ok)


def resolve(A, d, plan, policy, rules, rank=0):
    """OHLC is used here only to resolve a previously specified day order."""
    j, level = plan.j, plan.level
    opening, high, low = (float(A[k][d, j]) for k in ('open', 'high', 'low'))
    if not all(math.isfinite(v) and v > 0 for v in (opening, high, low)):
        return None, 'missing_ohlc'
    if plan.kind == 'breakout':
        if opening > level+policy.gap_adr*plan.adr:
            return None, 'gap_limit'
        if high < level:
            return None, 'untriggered'
        fill = max(opening, level)
    elif plan.kind == 'ep':
        if opening < level or not plan.volume_ok:
            return None, 'untriggered'
        fill = opening
    else:
        if opening > level and low > level:
            return None, 'untriggered'
        fill = min(opening, level)
        if policy.reclaim:
            close = float(A['close'][d, j])
            if not math.isfinite(close) or close < level:
                return None, 'no_reclaim'
            fill = close
    stop = (max(plan.previous_low, fill*(1-policy.stop_pct)) if policy.stop_mode == 'percent'
            else fill-policy.stop_adr*plan.adr)
    if not 0 < stop < fill:
        return None, 'invalid_protective_stop'
    close_entry = plan.kind in ('ema9', 'ema21') and policy.reclaim
    kind = 'r041_reclaim' if close_entry else 'r041_'+plan.kind
    # D25 requests 25% initial notional. Cancel the existing known-day E8 multiplier.
    mult = .25*(fill-stop)/fill/rules.risk/float(A['e8_scale'][d])
    result = ((0, (rank, d, str(A['codes'][j]))), j, 1, fill, stop, kind,
              stop if low <= stop else None, None, .30, mult)
    return result, 'triggered'
