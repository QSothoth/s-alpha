"""Shared nomination budgets and account admission; never changes signal ranking."""
from dataclasses import replace

import numpy as np

from .config import ALLOCATION_RULES
from .regime import NAMES


def nominations(picks, maximum=0, cooldown=10):
    """Ordered nights including empty ones; only emitted names start cooldown."""
    if not isinstance(maximum, int) or isinstance(maximum, bool) or maximum < 0:
        raise ValueError('maximum must be a nonnegative integer (0 = unlimited)')
    if not isinstance(cooldown, int) or isinstance(cooldown, bool) or cooldown < 0:
        raise ValueError('cooldown must be a nonnegative integer')
    out, last = {}, {}
    for night in sorted(picks):
        if isinstance(picks[night], (set, frozenset)):
            raise ValueError('nominations must be ordered')
        chosen = []
        for code in dict.fromkeys(picks[night]):
            if night-last.get(code, -cooldown-1) <= cooldown:
                continue
            chosen.append(code)
            last[code] = night
            if maximum and len(chosen) >= maximum:
                break
        out[night] = chosen
    return out


def offers(entries, maximum=0):
    """Historical offer cap: truncate priority order before account admission."""
    return [sorted(row, key=lambda e: e[0])[:maximum] for row in entries] if maximum else entries


def switch_entries(A, entries, controls):
    """The same sourced state controls apply to longs and optional appended shorts."""
    for control in controls:
        name, values = control['field'], control['values']
        daily = [values[NAMES[int(s)]] for s in A['regime']]
        if name in ('max_open', 'rotate'):
            A['allocation_'+name] = np.asarray(daily)
            continue
        kept = []
        for d, row in enumerate(entries):
            if name == 'sides':
                row = [e for e in row if e[2] in daily[d]]
            elif name == 'setups':
                row = [e for e in row if e[5] in daily[d]]
            else:
                row = [tuple(e[:9])+(None,)*max(0, 9-len(e))+
                       ((e[9] if len(e) > 9 and e[9] is not None else 1.)*daily[d],)+tuple(e[10:])
                       for e in row] if daily[d] > 0 else []
            kept.append(row)
        entries = kept
    return entries


def policy(rules, options):
    """Successful-fill caps, open slots and rotation all belong to allocate."""
    for key in ('max_new', 'max_open', 'max_new_long', 'max_new_all', 'max_new_year', 'rotate_min_days'):
        if key in options and (not isinstance(options[key], int) or isinstance(options[key], bool) or options[key] < 0):
            raise ValueError(key+' must be a nonnegative integer')
    changes = {k: v for k, v in options.items() if k in ALLOCATION_RULES}
    mode = options.get('daily_cap', 'fills')
    if mode not in ('fills', 'offers'):
        raise ValueError('daily_cap must be fills or offers')
    if mode == 'fills' and 'max_new' in options:
        changes['max_new_long'] = options['max_new']
    return replace(rules, **changes)


def daily_reason(rules, side, kind, by_kind, longs, total, year):
    own = side > 0 and kind in rules.max_new_by_kind
    if own and by_kind.get(kind, 0) >= rules.max_new_by_kind[kind]:
        return 'daily_kind'
    if side > 0 and not own and rules.max_new_long and longs >= rules.max_new_long:
        return 'daily_long'
    if rules.max_new_all and total >= rules.max_new_all:
        return 'daily_all'
    if rules.max_new_year and year >= rules.max_new_year:
        return 'year'
    return ''


def slots_full(limit, positions, day=0, limits=None):
    limit = int(limits[day]) if limits is not None else limit
    return bool(limit and len(positions) >= limit)


def rotation_victim(rules, positions, close, day):
    held = [q for q in positions.values() if q.side > 0 and day-q.d0 >= max(1, rules.rotate_min_days)
            and np.isfinite(close[day, q.j]) and close[day, q.j]/q.fill-1 < rules.rotate_below]
    return min(held, key=lambda q: close[day, q.j]/q.fill) if held else None


# ----- P3B: winner release (layer 3) and causal rotation (layer 4), every option a configuration value -----
RELEASE = dict(trial_gross=1.0, haircut=0.0, safe='r_ge', r=1.0, line='')
ROTATE = dict(mode='close', min_days=1, unconfirmed_only=False, no_adds_only=False, rmax_r=None, gain_max=None,
              below_line='', score='', score_gap=0.0, action='full', daily_max=1, cooldown=0, for_top=3)
ROTATE_MODES = ('close', 'next_open', 'open_gap')


def _number(name, value, low=None, high=None, integer=False):
    ok = isinstance(value, (int, float, np.integer, np.floating)) and not isinstance(value, bool) \
        and np.isfinite(value) and (not integer or float(value).is_integer())
    if not ok or (low is not None and value < low) or (high is not None and value > high):
        raise ValueError(f'{name}={value!r} is out of range')
    return int(value) if integer else float(value)


def score_floor(value):
    return None if value is None else _number('score_floor', value)


def release_options(spec):
    """None (off) or the full winner-release options: a long is 'safe' once its prior completed close is r initial R
    over the fill (safe 'r_ge'; 'confirmed': any close since its entry was), and above `line` when given.  A new
    position or an add to an unsafe one keeps (risky + haircut x safe) / equity <= trial_gross; the account's
    max_gross still binds everything.  Every input is a price or the trade's own fill and stop."""
    if spec is None or spec is False or spec == {}:
        return None
    if not isinstance(spec, dict) or set(spec) - set(RELEASE):
        raise ValueError(f'release: keys of {sorted(RELEASE)}')
    o = dict(RELEASE, **spec)
    if o['safe'] not in ('r_ge', 'confirmed'):
        raise ValueError("release.safe: 'r_ge' or 'confirmed'")
    o['trial_gross'] = _number('release.trial_gross', o['trial_gross'], 1e-9)
    o['haircut'] = _number('release.haircut', o['haircut'], 0., 1.)
    o['r'] = _number('release.r', o['r'], 0.)
    if not isinstance(o['line'], str):
        raise ValueError('release.line: a named daily line or empty')
    return o


def rotate_options(spec):
    """None (off) or the full rotation options (mode: 'close' sells at the close for a close entry, 'open_gap' at the
    open for an entry filled at the open, 'next_open' at the open for a top-ranked resting order the prior close's
    reservation could not fund).  Victims: longs held min_days sessions or more, optionally unconfirmed / never added
    to / below rmax_r peak R / under gain_max / closed under below_line, scored below the incoming name by score_gap
    on a named daily score; the lowest current R goes first."""
    if spec is None or spec is False or spec == {}:
        return None
    if not isinstance(spec, dict) or set(spec) - set(ROTATE):
        raise ValueError(f'rotate: keys of {sorted(ROTATE)}')
    o = dict(ROTATE, **spec)
    if o['mode'] not in ROTATE_MODES:
        raise ValueError(f'rotate.mode: one of {ROTATE_MODES}')
    if o['action'] not in ('full', 'half'):
        raise ValueError("rotate.action: 'full' or 'half'")
    o['min_days'] = _number('rotate.min_days', o['min_days'], 1, integer=True)
    o['daily_max'] = _number('rotate.daily_max', o['daily_max'], 1, integer=True)
    o['cooldown'] = _number('rotate.cooldown', o['cooldown'], 0, integer=True)
    o['for_top'] = _number('rotate.for_top', o['for_top'], 1, integer=True)
    o['score_gap'] = _number('rotate.score_gap', o['score_gap'], 0.)
    for key in ('rmax_r', 'gain_max'):
        if o[key] is not None:
            o[key] = _number(f'rotate.{key}', o[key])
    for key in ('unconfirmed_only', 'no_adds_only'):
        if not isinstance(o[key], bool):
            raise ValueError(f'rotate.{key}: true or false')
    for key in ('below_line', 'score'):
        if not isinstance(o[key], str):
            raise ValueError(f'rotate.{key}: a named daily array or empty')
    return o


def safe_long(fill, stop0, d0, closes, line, k, opts):
    """Whether a long entered on row d0 at fill with initial stop stop0 is safe as of the completed close of row k
    (a decision for row k + 1 reads k): its close k (any close d0..k for 'confirmed') at least r initial R over the
    fill, and over the line there when one is given.  The entry row itself counts once it has closed."""
    width = fill - stop0
    if not (width > 0) or k < d0:
        return False
    rows = range(d0, k + 1) if opts['safe'] == 'confirmed' else (k,)
    for i in rows:
        price = closes[i]
        if np.isfinite(price) and (price - fill) / width >= opts['r'] - 1e-12 and (
                line is None or (np.isfinite(line[i]) and price > line[i])):
            return True
    return False


def rotation_victim_of(opts, positions, k, closes, session, codes, d, line=None, score=None, incoming=None):
    """The long to sell for an incoming name, every input read at the completed close of row k (k = d for a close
    entry, d - 1 for a decision at the open); None when no position qualifies."""
    out = []
    for q in positions:
        if q.side <= 0 or q.size <= 0 or session[d] - session[q.d0] < opts['min_days'] or q.d0 > k:
            continue
        width = q.fill - q.stop0
        mark = closes[k, q.j]
        if not (width > 0 and np.isfinite(mark)):
            continue
        r_now = (mark - q.fill) / width
        if opts['unconfirmed_only'] and q.confirmed:
            continue
        if opts['no_adds_only'] and (q.adds or q.sig_adds):
            continue
        if opts['gain_max'] is not None and mark / q.fill - 1 >= opts['gain_max']:
            continue
        if opts['rmax_r'] is not None and (float(np.nanmax(closes[q.d0:k + 1, q.j])) - q.fill) / width >= opts['rmax_r']:
            continue
        if line is not None and not (np.isfinite(line[k, q.j]) and mark < line[k, q.j]):
            continue
        if score is not None and incoming is not None:
            mine, theirs = score[k, q.j], score[k, incoming]
            if not np.isfinite(theirs) or (np.isfinite(mine) and theirs - mine < opts['score_gap']):
                continue
        out.append((r_now, q.d0, str(codes[q.j]), q))
    return min(out, key=lambda x: x[:3])[3] if out else None
