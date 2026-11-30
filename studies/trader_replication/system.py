"""Daily-bar portfolio of a replicated trader: close-confirmed entries, fixed-risk sizing, partials, EMA trail,
both sides, and a placebo that swaps every entry for a random name from the same list on the same day.

Entries are tuples (priority, column, side, fill, stop, kind[, day_exit[, size_risk[, max_position[, risk_mult]]]]) placed on
day d and filled at `fill` on day d (normally that day's close); management starts on day d + 1.  side is +1 (long)
or -1 (short).  An intraday entry that was already stopped later the same day carries its exit price as day_exit;
size_risk (a fraction of the fill) sizes the trade when it is wider than the stop distance (gap risk), and
max_position caps that trade below rules.max_position (small caps); risk_mult multiplies its risk (a sizing tier).
The placebo keeps all three.
Same-day ordering is conservative: when a day reaches both the stop and a partial level, the stop comes first
unless the open is already beyond the partial level; an open already beyond the breakeven level moves the stop to
the fill before the day's stop check.
Fill time: an entry of a kind in rules.intraday_kinds, or whose fill is not that day's close, was filled during the
day (at the open or a level).  Such entries are opened after the open's gap stops and before anything else of the
day, sized on the equity and gross valued at the open, with the open slots as of then (positions exited later that
day still count). Same-day stops of new intraday entries run only after all intraday entries have been admitted;
daily bars cannot establish the ordering of fills across different names. Close entries come after the day's
management, on the equity at the close. The placebo keeps each entry's fill time: an intraday
entry's random name is bought or sold at its open (stopped that day when its range reaches the stop), a close
entry's at its close.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields, replace
from collections import Counter, deque
from datetime import date

import numpy as np

from . import allocation, exposure as XP
from .execution import RestingOrder, notional_room, rank_before_fill, reserve_funded_prefix, winner_close


DAILY_EP_OPEN_KINDS = frozenset(('daily_ep_open', 'daily_ep_open_retry'))
DAILY_SIGNAL_OPEN_KINDS = frozenset(('daily_signal_open', 'daily_signal_open_retry'))
DAILY_LONG_OPEN_KINDS = DAILY_EP_OPEN_KINDS | DAILY_SIGNAL_OPEN_KINDS
DAILY_TIMED_SHORT = 'daily_timed_short'
FOCUS_PULLBACK = 'focus_pullback'
NOMINATED_PULLBACK = 'nominated_pullback'
FOCUS_KINDS = (FOCUS_PULLBACK, NOMINATED_PULLBACK)
PERSISTENT_WATCH = 'persistent_close_pdh'
HISTORICAL_ROSTER = 'roster_close_pdh'
LIFECYCLE_KINDS = (PERSISTENT_WATCH, HISTORICAL_ROSTER)


@dataclass(frozen=True)
class Rules:
    risk: float = .005              # equity fraction lost at the initial stop
    max_position: float = .30       # of equity, per name
    max_gross: float = 2.0          # long + short market value / equity
    trims: tuple = (3, 5)           # R multiples where trim_frac of the original size is taken off
    trim_frac: float = .15
    trail: str = 'e9'               # EMA name for the close trail ('' = none); armed after a close on the right side
    trail_next_open: bool = False   # execute a confirmed close-through trail at the next valid open
    arm_trail_on_entry: bool = False  # include the completed entry close when arming the EMA trail
    stop_ema_buffer: float = -1.0   # >= 0: after arming, the stop also trails the EMA minus/plus this fraction
    stop_ema_only: bool = False     # use the armed EMA stop without a separate close-through-EMA exit
    max_days: int = 0               # > 0: exit at the close after this many days
    max_days_next_open: bool = False  # confirm one session before max_days; exit at the deadline's open
    nft_days: int = 0               # > 0: exit at that day's close if the trade is still on the wrong side of its fill
                                    # -1: at the entry session's own close, for a position filled before that close
                                    # (no losing position is carried through its first night)
    feedback: int = 0               # > 0: risk_low per trade while the last `feedback` closed trades sum to < 0 R
    feedback_opened: bool = False   # use latest opened positions, marked at the previous session close
    feedback_prior_close: bool = False  # freeze closed-trade feedback before today's opening exits for early entries
    management_by_kind: dict = field(default_factory=dict)  # entry kind -> position management overrides
    max_open_by_kind: dict = field(default_factory=dict)    # entry kind -> at most this many open positions of
                                                            # that kind (inside max_open; absent kinds: no own cap)
    risk_low: float = .0025
    risk_high: float = 0.0          # > 0: risk per trade while the last `feedback` closed trades sum to > 0 R
    short_trims: tuple | None = None  # shorts' partial levels (None = same as longs)
    short_max_days: int = 0           # shorts' holding limit (0 = same as longs)
    short_targets: tuple = ()         # names of lines in `ema` a short covers at, in order, once the day's low reaches
    short_target_frac: float = 0.0    # the line's value at the previous close (at the open when it opens below):
                                      # short_target_frac of the original size at each but the last, which covers the
                                      # rest (0: the first covers all); a line not below the fill is not a target yet
    short_trim_day: int = 0           # > 0: at the close this many sessions after entry a short covers
    short_trim_day_frac: float = 0.0  # short_trim_day_frac of its original size, once, when that close is below the fill
    short_trim_next_open: bool = False  # defer that profitable, close-confirmed timed cover to the next open
    max_open: int = 0               # > 0: no new trade while this many are open
    max_new_long: int = 0           # > 0: count successful new long positions per trading session
    max_new_by_kind: dict = field(default_factory=dict)     # entry kind -> its own limit of successful new longs a
                                                            # session, not counted in max_new_long
    exit_signal: str = ''           # name of a boolean (days x codes) array in `ema`: longs exit at that close
    exit_signal_cancel_add: bool = False  # skip close adds when a previously known close exit is scheduled
    short_exit_signal: str = ''     # the same for shorts: they cover at that close ('' = none)
    trail_after_trim: str = ''      # EMA name the close trail switches to after the first partial ('' = keep)
    breakeven_r: float = 0.0        # > 0: once the day's best price reaches this R multiple, the stop moves to the fill
    trim_signal: str = ''           # boolean (days x codes) array in `ema`: longs sell trim_frac of the original size
                                    # at that close (at most once a day)
    trim_signal_frac: float = 0.0   # fraction for signal trims (0 = trim_frac)
    trim_signal_max: int = 0        # > 0: at most this many signal trims a position (0 = every day the array is true)
    unit_adr: str = ''              # (days x codes) ADR-percent array in `ema`: the trims' and breakeven's unit is
                                    # this many percent of the fill as of the session before entry instead of the
                                    # initial stop distance R (his "2 ADR"); stops and sizing still use R
    trim_signal2: str = ''          # a second boolean array in `ema`: a long sells trim_signal2_frac of its original
    trim_signal2_frac: float = 0.0  # size at the first close it is true, once per position (Kell: half off at the 10 EMA)
    add_r: float = 0.0              # > 0: once a long closes at least this R above its fill, buy add_frac of the original
    add_frac: float = 1.0           # size at that close (once) and move the whole stop to the original fill
    add_cap_mult: float = 0.0       # > 0: such an add may take the position up to this multiple of its own cap
    add_cap_limit: float = 1.0      # ... never above this share of equity (Kell: a 15% core doubled to 30%)
    add_stop: str = 'fill'          # 'cost': after such an add the whole stop goes to the position's average cost
                                    # instead (Marios' free-roll: the add risks only the open profit)
    add_levels: tuple = ()          # several R levels instead of add_r, one add at each; an add the position or gross
                                    # caps leave no room for still uses up its level (no breakeven then)
    add_next_open: bool = False     # queue a close-confirmed R add for the next valid qualifying open
    add_filter: str = ''            # optional boolean array: an R add also needs a fresh setup at confirmation
    add_after_entries: bool = False # at the close, give new entries priority over adds to surviving old positions
    risk_scale: str = ''            # 1-D (days) array in `ema`: risk per new trade is multiplied by its value that day;
                                    # row d must be known before session d opens (its producer lags it), since
                                    # entries at the open and during the day read it too
    trail_alt: str = ''             # EMA name the close trail uses instead while the conditions below hold
    trail_alt_dd: float = 0.0       # > 0: ... while equity (as of the previous close) is this far below its peak
    dd_risk: float = 0.0            # > 0: while equity (as of the previous close) is this far below its peak, the risk
    dd_risk_mult: float = .5        # of new trades is multiplied by dd_risk_mult (a drawdown brake)
    trail_alt_days: str = ''        # 1-D bool array in `ema`: ... on these days (both set: both must hold)
    trim_day: int = 0               # > 0: at the close this many sessions after entry a long sells trim_day_frac of
    trim_day_frac: float = 0.0      # its original size, once (only when that close is above the fill if
    trim_day_profit: bool = True    # trim_day_profit) ...
    trim_day_breakeven: bool = False  # ... and then has its stop moved to the fill
    add_signal: str = ''            # boolean (days x codes) array in `ema`: a held long buys add_signal_frac (0 =
    add_signal_frac: float = 0.0    # add_frac) of its original size at that close, at most add_signal_max times
    add_signal_max: int = 0         # (0 = no limit), not on its entry day; then the stop is kept ('keep'), moved to
    add_signal_stop: str = 'keep'   # the original fill ('fill') or raised to the add day's low ('low')
    add_signal_profit: bool = False  # signal adds only while that close is above the fill (winners only)
    month_loss_cap: float = 0.0     # > 0: no new trades for the rest of a calendar month once equity (as of the previous
    month_cap_ladder: tuple = ()    # close) is this far below the month's opening equity; after 1, 2, ... losing
                                    # months in a row the cap is month_cap_ladder[0], [1], ... (the last one repeats)
    month_cap_basis: str = 'equity'  # 'opened': measure the month by the trades opened in it (realized plus marked at
                                    # the previous close, as a fraction of the month's opening equity) instead
    buy_cost: float = .0005
    sell_cost: float = .0005
    margin_rate: float = .07        # yearly, on long value above equity
    borrow_rate: float = 0.0        # > 0: yearly stock-borrow fee on short market value, charged at each session's
                                    # start on the shorts held at the previous close (an overnight short pays one day)
    max_new_all: int = 0            # > 0: successful new positions a session, longs and shorts of every kind together
                                    # (max_new_long and max_new_by_kind still apply inside it)
    max_new_year: int = 0           # > 0: successful new positions a calendar year, both sides
    no_rebuy_day: bool = False      # a name sold or stopped (any exit, partial or whole) is not opened again that session
    gross_cost: bool = False        # the gross room of an entry or add includes its buying cost (no margin is drawn)
    strict_batch_gross: bool = False  # with gross_cost: an intraday entry's room also marks the batch's earlier fills
                                    # at their fill, not at the open, so no fill passes max_gross when it is made
    cap_adds_entry: bool = False    # adds stay inside the entry's own max_position (the tuple's), not only the policy's
    intraday_kinds: tuple = ()      # entry kinds filled during the day (open, limit or stop level), never at the close
    rotate_min_days: int = 0        # rotation only sells a long held at least this many sessions
    rotate_below: float = 0.0       # > 0: a close long entry with no slot or room sells the weakest long held since an
                                    # earlier day and up less than this fraction, at this close, then opens
    gross_close: bool = False       # at each close a gross above max_gross (shorts that rose, fees) is brought back to it:
                                    # shorts covered first (largest first), then longs sold, at that close ('gross')
    trail_strict: bool = False      # equality with the trail does not confirm a close-through exit
    entry_day_exit_signal: bool = False  # completed entry-session close may trigger the named exit signal
    close_stop_days: int = 0        # > 0: for this many sessions after entry a long's stop needs a close below it (exit
    hard_stop_mult: float = 2.0     # at that close); intraday and at the open only fill - hard_stop_mult * R runs
    stop_slip_r: float = 0.0        # intraday stop fills (not gaps) this many R worse, never beyond the day's range
    probe_hard_mult: float = 0.0    # > 0: size a long probe at this times its R; use that hard stop and a close below
                                    # stop0 until a profitable-close signal add actually confirms the position
    proof_risk: bool = False        # at confirmation target twice the initial K2 shares; each add's stop limits the
                                    # whole trade's cash loss (fees and realized trims included) to twice initial risk
    proof_confirm_signal: str = ''  # optional completed-close structural evidence before the first proof add
    proof_add_signal: str = ''      # later close adds, one initial K2 share block each, never on the confirmation day
    proof_add_max: int = 2
    probe_close_days: int = 0       # > 0: end the probe's close-stop window after this many sessions
    proof_stop: str = ''            # opt-in structural sizing: 'low', 'fill', or 'budget' at confirmation;
                                    # later adds use the day's low; risk caps shares instead of lowering this stop
    proof_target_mult: float = 0.0  # > 0: confirmation's total target in initial K2 share blocks (0 = legacy two)
    proof_trail: str = ''           # switch to this armed close EMA from the session after proof/conditions below
    proof_trail_adds: int = 0       # successful later adds or proof_trail_r reached (both zero: at confirmation)
    proof_trail_r: float = 0.0
    dd_risk_inclusive: bool = False # include equality with the drawdown threshold (legacy behavior is strict)
    make_room_kind: dict = field(default_factory=dict)  # close-entry kind -> the only kind it may evict at max_open
    make_room_confirmed: bool = False  # after unconfirmed probes, also allow confirmed positions of that kind
    rotate_score: str = ''          # opt-in completed-close score; replace a lower-score losing, unadded probe
    equity_ma_days: int = 0         # completed account closes; below this mean, halve new-entry risk
    confirm_trail: str = ''         # opt-in profitable-close confirmation: stop at fill, switch EMA next session
    confirm_close_r: float = 0.0    # confirmation also needs this many initial R at the completed close
    trail_confirm_days: int = 1     # consecutive completed closes through the armed EMA before exit
    reentry_days: int = 0           # opt-in one retry after an actual clean stop, on the first close above old fill
    reentry_adr: str = ''           # prior-session ADR percent, caps retry stop at min(5%, half ADR), floor 1%
    reentry_filter: str = ''        # optional completed-close permission for that retry
    max_new_risk: float = 0.0       # opt-in daily sum of initial stop risk / admission equity; exits do not refund
    rotate_actual_adds: bool = False  # protect successful adds instead of consumed add levels during scored rotation
    entry_familiar: str = ''        # opt-in prior-night familiar mask; actual account fills also teach the name
    entry_exception: str = ''       # completed-day event permission for an otherwise unfamiliar long
    entry_episode: str = ''         # causal episode IDs; successful long entries count within each name's episode
    entry_episode_max: int = 0
    entry_group_risk: bool = False  # px['entry_groups'][day]: column -> group; at most 3 new longs share one risk
    equity_state_days: int = 0      # opt-in absolute risk: above prior equity mean -> risk_high, drawdown -> risk_low
    equity_state_drawdown: float = .10
    maintenance: float | None = None  # close equity / gross threshold; None preserves legacy behavior
    deleverage: str = 'weakest_first'
    release: dict = field(default_factory=dict)     # P3B layer 3 (allocation.release_options): safe winners stop
                                    # filling the new-position room; {} keeps winner_only_leverage's 1x as it is
    rotate: dict = field(default_factory=dict)      # P3B layer 4 (allocation.rotate_options): sell a weak long for a
                                    # stronger incoming one at the close / the open, decided causally; {} = off


@dataclass(frozen=True)
class WorkflowRules(Rules):
    """Rules plus the opt-in mechanisms of the workflow rounds.  A registered configuration is serialized as
    the narrowest schema that holds its options (rules_with); simulate runs both in one loop."""
    winner_ema_stop: str = ''
    drawdown_aggressive: bool = False
    climax_exit: bool = False
    climax_next_open: bool = False
    climax_min_days: int = 0
    climax_min_r: float = 0.0
    position_trim: bool = False
    probe_ema_priority: bool = False  # opt-in: armed long EMA stops also protect unconfirmed probes
    trial_feedback: str = ''       # 'halve' or 'limit' after four early stops in five mature longs
    progressive_feedback: str = ''
    stage_accelerator: bool = False
    block_market_stage: bool = False
    block_peer_stage: bool = False
    tailwind_cap: bool = False
    drawdown_throttle: bool = False
    block_double_weak: bool = False
    pdh_entry: bool = False        # PDH entries close below their fill on the entry session
    probe_stop_1r: bool = False    # unconfirmed longs use their original stop intraday from the next session
    focus_pullback: bool = False  # repeat a leader pullback after a long fill in the prior 20 sessions
    nominated_pullback: bool = False  # also allow IE47 nominations in the prior 20 sessions
    persistent_watch: bool = False  # IE47 names persist 60 sessions after nomination or account execution
    historical_roster: bool = False  # historical explosive movers may trigger at the close
    reserve_native_slot: bool = False  # watch signals leave one max_open slot for native nominations
    stop_sizing_1r: bool = False  # initial longs size on stop0, independent of the probe hard stop
    winner_only_leverage: bool = False  # new positions use L1 capacity; extra gross is for profitable proof adds
    winner_margin: bool = False  # L1 trial room counts only unconfirmed positions; total gross still binds
    winner_target_weight: float = 0.0  # profitable proof targets this equity weight and raises its budget stop
    rotate_losers_only: bool = False  # close-time rotation may evict only a currently losing position
    yield_mature_winner: bool = False  # top pending close long may replace one 10-session, 10R winner per day
    fresh_ignition_order: bool = False  # close return/ADR minus prior-close EMA21 extension/ADR
    pool_breadth_min: int = 0      # minimum unique watch/roster triggers in the resolved close batch
    rotate_rmax_r: float = 0.0      # > 0: rotate only positions whose maximum completed-close R is below this value
    proof_risk_cap: float = 0.0     # > 0: also cap that long trade budget at this fraction of admission equity
    confirmed_close_stop: bool = False  # confirmed longs use the stop at close and the original hard stop intraday
    added_risk_1r: bool = False     # after long adds, raise the stop and intraday floor to cap cumulative loss at actual initial R
    joint_search: bool = False      # JS1 opt-in; disabled preserves the frozen execution path
    trial_pool_risk: float = 0.0    # initial-stop risk of unconfirmed or now-losing longs / equity
    joint_confirm_r: float = 1.0
    joint_confirm_days: int = 1
    joint_confirm_position: float = .5  # completed close's location inside its daily range
    joint_add_steps: int = 2        # successful close adds, including confirmation
    joint_add_spacing_r: float = 1.0
    joint_budget_mult: float = 2.0  # whole-trade loss budget / actual admitted initial risk


NEXT_OPEN_ACTIONS = ('entry', 'add', 'trim', 'exit')
PHASES_OF_A_KIND = ('open', 'intraday', 'close', 'resting')
RESTING = ('funded_prefix', 'all', 'overbook')


@dataclass(frozen=True)
class AccountRules(WorkflowRules):
    """The account mechanisms of the shared board engine, each off by default and JSON-serializable, so a
    configuration's rule_opts reach them through runner, board and live alike.  They manage longs.

    Entry-day stops are not here: they are the engine's (simulate entry_day_stop) and cannot be switched off."""
    trial_weight: float = 0.0       # > 0: a first position's after-fee weight cap, next to Rules.risk at its stop
    exposure: dict = field(default_factory=dict)    # exposure.ExposureEnvelope options: each session's entry / add
                                    # gross, names and new names from the prior close alone
    phase_by_kind: dict = field(default_factory=dict)   # entry kind -> 'open' | 'intraday' | 'close' | 'resting'
                                    # (the open when it fills there, else later that day): every kind is declared,
                                    # the open settles before any later touch and no phase is inferred from prices
    next_open_actions: tuple = ()   # of 'entry', 'add', 'trim', 'exit': confirmed at the close, filled at the next
                                    # valid open
    resting: str = ''               # px['resting_orders'][d], decided at the close of d - 1 and reserved on that
                                    # close's account: 'funded_prefix' until the gross room ends (an untriggered
                                    # order's money goes to no one), 'all' within the slots, 'overbook' as
                                    # funded_prefix with overbook x the room reserved (each fill still inside the
                                    # real room at its fill, in the night's rank order)
    overbook: float = 1.0           # 'overbook': the reserved notional's multiple of the night's room (>= 1)
    top_k: int = 0                  # > 0: at most this many resting orders reserved a night (best ranked first)
    min_order: float = .001         # of equity
    confirm_r: float = 0.0          # > 0: a close this many R over the fill and above confirm_line proves the trade
    confirm_line: str = 'e9'
    confirmed_stop: str = ''        # 'entry_low': once proven the stop rises to the entry session's low, from the
                                    # next session; it never falls
    proof_targets: tuple = ()       # weight after the 1st, 2nd ... add: a close stage x confirm_r R over the fill
                                    # and above confirm_line buys at the next open; the intraday stop keeps working
    proof_add_risk: float = 0.0     # > 0: such an add also keeps the whole trade's loss at its stop within this
    stale_days: int = 0             # > 0: out from this many sessions after entry while unproven and not in profit
    close_trail: str = ''           # out on any close under this line after the entry session (no arming)
    close_trail_wide: str = ''      # this line instead once a close was close_trail_wide_r R over the fill
    close_trail_wide_r: float = 2.0
    winner_trim_r: float = 3.0      # winner_trims: named close signals, each selling winner_trim_frac of the shares
    winner_trim_frac: float = .15   # held once per position, one a day, only at least winner_trim_r R over the fill
    winner_trims: tuple = ()
    defence_line: str = ''          # under exposure.DrawdownDefence: out on a close under this line, no new adds
    defence: dict = field(default_factory=dict)     # DrawdownDefence options

    def __post_init__(self):
        for name in ('next_open_actions', 'proof_targets', 'winner_trims'):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        if set(self.next_open_actions) - set(NEXT_OPEN_ACTIONS):
            raise ValueError(f'next_open_actions: of {NEXT_OPEN_ACTIONS}')
        if set(self.phase_by_kind.values()) - set(PHASES_OF_A_KIND):
            raise ValueError(f'phase_by_kind: of {PHASES_OF_A_KIND}')
        if self.resting and self.resting not in RESTING:
            raise ValueError(f'resting: one of {RESTING}')
        if isinstance(self.overbook, bool) or not (isinstance(self.overbook, (int, float))
                                                  and np.isfinite(self.overbook) and self.overbook >= 1):
            raise ValueError('overbook: a finite multiple >= 1')
        if self.overbook != 1 and self.resting != 'overbook':
            raise ValueError("overbook needs resting='overbook'")
        if not (isinstance(self.top_k, int) and not isinstance(self.top_k, bool) and self.top_k >= 0):
            raise ValueError('top_k: a nonnegative integer')
        if self.top_k and not self.resting:
            raise ValueError('top_k needs a resting book')
        if not 0 <= self.trial_weight <= 1 or not 0 < self.min_order < 1 or not 0 <= self.proof_add_risk < 1:
            raise ValueError('invalid account sizing')
        if self.confirm_r < 0 or self.stale_days < 0 or not 0 < self.winner_trim_frac <= 1:
            raise ValueError('invalid winner management')
        if self.confirmed_stop not in ('', 'entry_low'):
            raise ValueError("confirmed_stop: '' or 'entry_low'")
        if (self.confirmed_stop or self.proof_targets) and not self.confirm_r:
            raise ValueError('a confirmed stop or proof add needs confirm_r')
        if any(not 0 < w <= self.max_position for w in self.proof_targets):
            raise ValueError('proof targets are weights within max_position')
        if (self.close_trail or self.close_trail_wide) and self.trail:
            raise ValueError("close_trail replaces the armed trail: set trail=''")
        if self.close_trail_wide and not self.close_trail_wide_r > 0:
            raise ValueError('close_trail_wide needs a positive R')
        if self.proof_targets and (self.add_r or self.add_levels or self.add_signal or self.proof_risk):
            raise ValueError('proof adds replace the other add rules')
        if self.exposure:
            envelope = XP.ExposureEnvelope.from_options(self.exposure)
            if not (self.gross_cost and self.strict_batch_gross):
                raise ValueError('an exposure envelope needs gross_cost and strict_batch_gross')
            if self.confirm_r and envelope.confirm_r != self.confirm_r:
                raise ValueError('exposure and position confirmation must share confirm_r')
        if self.defence:
            XP.DrawdownDefence(**self.defence)

    @property
    def manages_close(self):
        return bool(self.confirm_r or self.stale_days or self.close_trail or self.close_trail_wide
                    or self.winner_trims or self.defence_line)

    @property
    def named_inputs(self):
        """The arrays simulate reads by name for these mechanisms."""
        names = {self.close_trail, self.close_trail_wide, self.defence_line, *self.winner_trims}
        if self.confirm_r:
            names.add(self.confirm_line)
        if self.exposure:
            envelope = XP.ExposureEnvelope.from_options(self.exposure)
            names |= {envelope.fast, envelope.gate, envelope.index}
        return names - {''}


def rules_with(base, **options):
    """base with options, in the narrowest schema that has every one of them."""
    if set(options) <= {f.name for f in fields(base)}:
        return replace(base, **options)
    schema = WorkflowRules if set(options) <= {f.name for f in fields(WorkflowRules)} else AccountRules
    return schema(**{**vars(base), **options})


@dataclass(frozen=True)
class DailyLongExit:
    trim: bool = True
    atr_buffer: float = .5
    ema21_after_r: float | None = None


@dataclass
class Pos:
    j: int
    side: int
    kind: str
    d0: int
    fill: float
    stop: float
    stop0: float
    size0: float                    # shares (positive)
    size: float
    trims: int = 0
    adds: int = 0
    sig_adds: int = 0
    day_trimmed: bool = False
    sig2_trimmed: bool = False
    sig_trimmed: int = 0            # signal trims taken (Rules.trim_signal_max)
    targets: int = 0
    armed: bool = False
    trail_pending: bool = False
    trail_signal_day: int = -1
    add_pending: float | None = None
    add_signal_day: int = -1
    short_trim_pending: bool = False
    time_pending: bool = False
    climax_pending: bool = False
    winner_wide: bool = False
    cash: float = 0.0               # signed cash flow of the trade so far
    exits: list = field(default_factory=list)
    invested: float = 0.0
    executions: list = field(default_factory=list)
    management: Rules | None = None
    state: dict | None = None       # audit: an open position's state at the last close ('end')
    cap: float = 0.0                # its own max_position (the policy's, or the entry's when lower)
    tier: float | None = None       # the entry's risk multiplier (sizing tier), when it carried one
    add_mult: float | None = None   # the entry's own add_cap_mult (its sizing tier's), overriding the rules'
    avg: float = 0.0                # average cost of the shares held once it has been added to (0 = the fill)
    risk_unit: float = 0.0          # planned per-share risk for a gap-through entry; otherwise use the actual fill
    confirmed: bool = False
    confirmed_day: int = -1
    proof_adds: int = 0
    risk_budget: float = 0.0
    k2_size: float = 0.0
    proof_trail_day: int = -1
    entry_priority: tuple = ()      # opt-in slot release: (age, originating pick index, nightly rank, code)
    trail_below: int = 0
    trail_last_day: int = -1
    reentry_clean: bool = True
    disaster_stop: float = 0.0
    high_since_entry: float = 0.0
    admission_weight: float = 0.0
    entry_phase: str = 'close'
    ema_stop_confirmed: bool = False
    daily_exit_stop: float | None = None
    daily_exit_ema21: bool = False
    proven: bool = False            # AccountRules.confirm_r
    wide_trail: bool = False        # AccountRules.close_trail_wide
    winner_trimmed: tuple = ()      # the AccountRules.winner_trims taken


@dataclass(frozen=True)
class Queued:
    """A close-confirmed entry waiting for a valid open, with the session it was confirmed on."""
    entry: tuple
    signal_day: int

    def __iter__(self):
        return iter((self.entry, self.signal_day))


def risk_limited_stop(cash, shares, budget, sell_cost=0.0):
    """Long liquidation price whose cumulative cash result is exactly -budget, including exit fees."""
    return (-budget - cash) / (shares * (1 - sell_cost))


def risk_limited_shares(cash, shares, price, stop, budget, buy_cost=0.0, sell_cost=0.0):
    """Maximum extra long shares whose liquidation at a fixed stop loses at most budget."""
    cash, shares, price, stop, budget, buy_cost, sell_cost = map(
        float, (cash, shares, price, stop, budget, buy_cost, sell_cost))
    return max(0., (budget + cash + shares * stop * (1 - sell_cost)) /
               (price * (1 + buy_cost) - stop * (1 - sell_cost)))


def resolve_focus(orders, d, recent):
    """Resolve at the close using fills strictly before this session, including adds."""
    active = {j: born for j, born in recent.items() if 0 < d-born <= 20}
    originals = {e[1] for e in orders if e[2] > 0 and e[5] not in FOCUS_KINDS}
    focus = {e[1] for e in orders if e[5] == FOCUS_PULLBACK and e[1] in active}
    result = []
    for e in orders:
        j, kind = e[1], e[5]
        if kind in FOCUS_KINDS and j in originals:
            continue
        if kind == FOCUS_PULLBACK:
            if j not in active:
                continue
            priority = (0, -active[j], str(j))
        elif kind == NOMINATED_PULLBACK:
            if j in focus:
                continue
            priority = (2, *e[0])
        else:
            priority = (1, *e[0])
        result.append((priority, *e[1:]))
    return result


def resolve_lifecycle(orders, d, recent):
    active = {j for j, born in recent.items() if 0 <= d-born <= 60}
    native = {e[1] for e in orders if e[2] > 0 and e[5] not in LIFECYCLE_KINDS}
    watch = {e[1] for e in orders if e[5] == PERSISTENT_WATCH and e[1] in active}
    result = []
    for e in orders:
        j, kind = e[1], e[5]
        if kind in LIFECYCLE_KINDS and j in native:
            continue
        if kind == PERSISTENT_WATCH and j not in active:
            continue
        if kind == HISTORICAL_ROSTER and j in watch:
            continue
        tier = 1 if kind == PERSISTENT_WATCH else 2 if kind == HISTORICAL_ROSTER else 0
        result.append(((tier, *e[0]), *e[1:]))
    return result


def daily_atr(high, low, close, d, j):
    """Mean of 14 completed true ranges, through session d inclusive."""
    if d < 14:
        return np.nan
    highs = high[d-13:d+1, j].astype(float)
    lows = low[d-13:d+1, j].astype(float)
    previous = close[d-14:d, j].astype(float)
    if not (np.all(highs >= lows) and np.all(lows > 0) and np.all(previous > 0)):
        return np.nan
    return np.mean(np.maximum(highs, previous) - np.minimum(lows, previous))


@dataclass(frozen=True)
class DailyProof:
    targets: tuple[float, ...] = (.15, .30)
    risk_fraction: float | None = .01  # None leaves sizing to the position and gross limits.
    freeze_stop: bool = False
    second_stage_ema: str = 'e9'
    r_multiples: tuple[float, ...] = ()

    def __post_init__(self):
        if self.r_multiples and (
            len(self.r_multiples) != len(self.targets)
            or any(not np.isfinite(r) or r <= 0 for r in self.r_multiples)
            or any(a >= b for a, b in zip(self.r_multiples, self.r_multiples[1:]))
        ):
            raise ValueError('Daily proof requires one increasing positive R multiple per target')


def daily_proof_plan(q, price, equity, gross, ema_floor, rules, policy=DailyProof(), frozen_stop=None, *, trace=None):
    """Size a next-open add and fix its post-add protection before booking it."""
    basis = q.avg or q.fill
    floor = max(q.stop, ema_floor) if frozen_stop is None else frozen_stop
    if trace is not None:
        trace.update(equity=equity, gross=gross, floor=floor, basis=basis, held=q.size * price)
    if price <= max(basis, floor):
        return 'open_below_protection', None
    cost, sell = rules.buy_cost, rules.sell_cost
    target = policy.targets[q.sig_adds]
    gross_cap = rules.max_gross
    if (rules.winner_only_leverage or rules.winner_margin) and q.cash + q.size*price*(1-sell) <= 0:
        gross_cap = min(1., gross_cap)
    target_room = notional_room(min(target, q.management.max_position, q.cap), equity, q.size*price, cost)
    gross_room = notional_room(gross_cap, equity, gross, cost)
    amount = min(target_room, gross_room)
    if amount <= .001*equity and trace is None:
        return ('target_full' if target_room <= gross_room else 'gross_full'), None

    risk_room = None
    if policy.risk_fraction is not None:
        budget = policy.risk_fraction * equity
        budget_fee = policy.risk_fraction * cost
        risk_room = ((budget + q.cash + q.size*floor*(1-sell)) /
                     (1 + cost - floor/price*(1-sell) + budget_fee))
        if frozen_stop is None:
            # Legacy proof also permits liquidation at the planned post-add average cost.
            cost_buffer = budget + q.cash + q.size*basis*(1-sell)
            fee = cost + sell + budget_fee
            cost_room = cost_buffer/fee if fee else np.inf if cost_buffer >= 0 else 0.
            risk_room = max(cost_room, risk_room)
    if trace is not None:
        trace['rooms'] = {
            'single_cap': notional_room(min(q.management.max_position, q.cap), equity, q.size*price, cost),
            'stage_target': notional_room(target, equity, q.size*price, cost),
            'gross': gross_room,
            'add_risk': risk_room,
        }
    if amount <= .001*equity:
        return ('target_full' if target_room <= gross_room else 'gross_full'), None
    if risk_room is not None:
        if risk_room <= .001*equity:
            return 'risk_full', None
        amount = min(amount, risk_room)
    shares = amount/price
    stop = floor
    if frozen_stop is None:
        stop = max(stop, (basis*q.size + amount)/(q.size + shares))
    return 'filled', dict(shares=shares, stop=stop, target=target, basis_before=basis,
                          held_before=q.size, trade_cash_before=q.cash, stop_before=q.stop,
                          equity_before=equity, gross_before=gross)


def simulate(px, ema, rules, entries, start, end, placebo=None, pool=None, audit=False, track=None,
             preopen=False, preopen_gap_moc=False, preopen_fill_stop_pct_by_kind=None,
             preopen_fill_stop_hit=True, preopen_add_stop_gap=False, preopen_entry_close_add=False,
             daily_tolerance=None, entry_close_stops=False, close_book_filter=None,
             day_book_filter=None, conservative_close_day0=False, joint_policy=None,
             execution_audit=None, trial_weight=0.0, next_open=False, daily_long='', daily_proof=False,
             daily_trial=False, daily_exit=None, daily_structure_before_ema21=False, entry_day_stop=True):
    """Run between ISO dates; return (equity array, dates, trades).

    joint_policy(d, j, kind): optional JS1 pure callback returning complete Rules.
    j=None selects today's global sizing/limits; stock calls select management.
    The caller must freeze all state at d-1. Initial order stops remain fixed.
    Other execution modes and precomputed signals must remain unchanged.

    px: dict of (days x codes) 'open', 'high', 'low', 'close' and 'dates', 'codes';  ema: dict name -> array;
    entries: list over days of entry tuples;  placebo: numpy Generator -> each real entry becomes a random
    pool[d] name of the same side, with the same stop distance in percent and the same fill time (see the module
    docstring); px['kind_pools'] (optional, kind -> days x codes) replaces pool for entries of that kind.
    Optional px['session'] numbers trading days and px['daily_close'] marks their final bars. Stops/trims
    run every bar; daily management and financing retain their daily clocks. px['mark'] may contain
    forward-filled, already observed closes for valuation only; never use it as tradable OHLC.
    track: a dict that receives per-session lists 'gross' (long + short value / equity at the close), 'open'
    (positions held at the close), 'new' (positions opened) and the total 'margin' interest paid.  Keys already in
    it opt into more, none of which changes the account: 'phases' (when each execution happened inside its day),
    'budgets' (each session's ceilings, the next session's included), 'pending_orders' (AccountRules.resting
    orders reserved for the next session) and 'positions' (for each open position the stop in force next session
    and what waits for the next open).
    A 'capital_trace' list opts into proof decisions, next-open sizing and entry sizing details.
    preopen: opt into the research-only fixed-share opening-limit reservation model.
    preopen_gap_moc: defer gap-through entries to an assumed same-day market-on-close exit.
    preopen_fill_stop_pct_by_kind: set a protective stop after the opening fill for specified kinds.
    preopen_add_stop_gap: after an opening add, execute an already-breached raised stop at that open.
    preopen_entry_close_add: let a surviving new position confirm an R add at its completed entry close.
    daily_tolerance: opt-in close-managed longs with separate ADR disaster stops, probe-to-cap adds,
    weekly/long/theme limits and rolling stop retries. None preserves every legacy execution path.
    entry_close_stops: count an opening entry's session as the first close-stop session; ordinary
    day-zero management stays disabled except for its hard stop and close stop.
    close_book_filter: optional research admission filter using only this session's resolved
    orders, current positions and completed trades; the default preserves the original book.
    day_book_filter: optional daily research order resolver, called before intraday admission.
    conservative_close_day0: allow explicit worst-case day-zero exits even for close entries.
    execution_audit validates declared timing and receives each decision and same-bar stop.
    trial_weight opts into post-fee market-value sizing, with risk and gross as separate ceilings.
    next_open defers close-confirmed orders for the bounded sensitivity replay.
    daily_long opts close-entered longs into DN1 structure protection or completed-close EMA protection.
    daily_proof enables staged, next-open adds in the DN1 EMA account, with optional DailyProof settings.
    daily_trial applies the trial-weight cap to daily long entries as well as ordinary entries.
    daily_exit varies completed-close EMA protection and resting profit orders for daily longs.
    daily_structure_before_ema21 keeps the initial close stop until an opening proof add,
    then uses the prior session's low (floored at the initial stop) until the EMA21 switch.
    entry_day_stop: a position filled at the open or during the day is stopped that day when the day's range
    reaches its initial stop, whether or not the study supplied a day_exit (which still takes precedence).  After
    an intraday fill the order inside the bar is unknown: the stop is taken and the audit marks path_unknown.  A
    close entry is never stopped by the bar it was bought on.  False only reproduces accounts recorded before
    2026-11-22; it is not a Rules field, so no registered configuration can switch the stop off.
    """
    # Keep registered Rules' serialized configuration stable while using one execution loop.
    registered_rules = type(rules) is Rules
    if registered_rules:
        rules = WorkflowRules(**vars(rules))
    if next_open and (preopen or daily_tolerance is not None or joint_policy is not None or rules.proof_risk):
        raise ValueError('Next-open sensitivity requires ordinary daily admission and management')
    closing_sales, closing_adds, closing_entries = [], [], []
    account = rules if isinstance(rules, AccountRules) else None
    envelope = defence = resting = None
    phase_of, defer, managed = {}, frozenset(), False
    risk_clamp = .005                       # the research trial-weight replay's cap; Rules.risk alone for AccountRules
    if account is not None:
        if preopen or next_open or daily_long or daily_proof or daily_tolerance is not None or joint_policy is not None:
            raise ValueError('AccountRules replace the research execution modes; they do not combine')
        if account.trial_weight:
            if trial_weight:
                raise ValueError('trial_weight is given twice')
            trial_weight, risk_clamp = account.trial_weight, np.inf
        defer = frozenset(account.next_open_actions)
        if defer and (account.proof_risk or account.make_room_kind or account.rotate_below or account.rotate_rmax_r
                      or account.rotate_score or account.gross_close or account.position_trim or account.climax_exit
                      or account.yield_mature_winner):
            raise ValueError('next-open actions need ordinary admission and management')
        managed = account.manages_close
        if managed and px.get('daily_close') is not None:
            raise ValueError('close management reads daily bars')
        if missing := account.named_inputs - set(ema):
            raise ValueError(f'missing named inputs {sorted(missing)}')
        phase_of = dict(account.phase_by_kind)
        if account.resting:
            resting = px.get('resting_orders')
            if resting is None:
                raise ValueError("resting rules need px['resting_orders']")
        if account.exposure:
            envelope = XP.ExposureEnvelope.from_options(account.exposure)
            if (envelope.index_gross or envelope.index_daily) and not envelope.index:
                raise ValueError('an index ceiling needs the name of its tier array')
        if account.defence_line:
            defence = XP.DrawdownDefence(**account.defence)
    if next_open:
        defer = frozenset(NEXT_OPEN_ACTIONS)
    if not 0 <= trial_weight <= 1 or (trial_weight and preopen):
        raise ValueError('Invalid trial weight or incompatible pre-reserved account')
    if daily_long and (daily_long not in ('structure', 'ema') or not trial_weight or
                       'e9' not in ema or px.get('daily_close') is not None or
                       preopen or next_open or daily_tolerance is not None or joint_policy is not None):
        raise ValueError('Daily long protection requires an ordinary daily account with EMA9 and capped sizing')
    if daily_proof and (daily_long != 'ema' or rules.add_next_open):
        raise ValueError('Daily proof requires the ordinary DN1 EMA account')
    if daily_proof is True:
        daily_proof = DailyProof()
    if daily_proof and daily_proof.second_stage_ema not in ema:
        raise ValueError('Daily proof requires the selected second-stage EMA')
    if daily_trial and not daily_long:
        raise ValueError('Daily trial requires daily long protection')
    if daily_exit is not None and (daily_long != 'ema' or
            (daily_exit.ema21_after_r is not None and 'e21' not in ema)):
        raise ValueError('Daily exit variants require EMA protection and the selected EMA inputs')
    daily_exit = daily_exit or DailyLongExit()
    if daily_structure_before_ema21 and (daily_long != 'ema' or daily_exit.ema21_after_r is None):
        raise ValueError('early structure protection requires a daily EMA21 exit')
    if execution_audit is not None:
        execution_audit.start()
        if rules.fresh_ignition_order:
            rank_before_fill('close', 'close')
    o, h, l, c, dates = px['open'], px['high'], px['low'], px['close'], px['dates']
    rotation_days = px.get('allocation_rotate')
    session = px.get('session', np.arange(len(dates)))
    daily_close = px.get('daily_close')
    mark = px.get('mark')
    d0, d1 = int(np.searchsorted(dates, start)), int(np.searchsorted(dates, end, side='right'))
    if rules.winner_ema_stop not in ('', 'e9', 'e21'):
        raise ValueError('invalid winner EMA stop')
    if not 0 <= rules.proof_risk_cap < 1:
        raise ValueError('proof risk cap must be in [0, 1)')
    if rules.joint_search and (not 0 < rules.trial_pool_risk < 1 or
            not 1 <= rules.joint_add_steps <= 3 or rules.joint_confirm_days < 1 or
            rules.joint_confirm_r < 0 or rules.joint_add_spacing_r < 0 or
            not 0 <= rules.joint_confirm_position <= 1 or rules.joint_budget_mult <= 0):
        raise ValueError('invalid joint probe policy')
    if rules.strict_batch_gross and not rules.gross_cost:
        raise ValueError('strict batch gross requires gross_cost')
    if rules.deleverage not in ('weakest_first', 'pro_rata', 'largest_first'):
        raise ValueError('invalid deleverage method')
    if rules.maintenance is not None and not (np.isfinite(rules.maintenance) and 0 < rules.maintenance <= 1):
        raise ValueError('invalid maintenance threshold')
    if rules.maintenance is not None and rules.maintenance * rules.max_gross > 1:
        raise ValueError('maintenance threshold is below the initial limit')
    if rules.rotate_below > 0 and rules.rotate_rmax_r > 0:
        raise ValueError('rotation rules are mutually exclusive')
    trail = ema.get(rules.trail) if rules.trail else None
    sig_exit = ema[rules.exit_signal] if rules.exit_signal else None
    sig_exit_s = ema[rules.short_exit_signal] if rules.short_exit_signal else None
    trail2 = ema.get(rules.trail_after_trim) if rules.trail_after_trim else None
    sig_trim = ema[rules.trim_signal] if rules.trim_signal else None
    sig_trim2 = ema[rules.trim_signal2] if rules.trim_signal2 else None
    scale = ema[rules.risk_scale] if rules.risk_scale else None
    rotation_score = ema[rules.rotate_score] if rules.rotate_score else None
    release_opt = allocation.release_options(rules.release)
    rotate_opt = allocation.rotate_options(rules.rotate)
    allocator_on = bool(release_opt or rotate_opt or (account and (account.resting == 'overbook' or account.top_k)))
    for opt, key in ((release_opt, 'line'), (rotate_opt, 'below_line'), (rotate_opt, 'score')):
        if opt and opt[key] and opt[key] not in ema:
            raise ValueError(f'missing named input {opt[key]!r}')
    release_line = ema[release_opt['line']] if release_opt and release_opt['line'] else None
    rotate_line = ema[rotate_opt['below_line']] if rotate_opt and rotate_opt['below_line'] else None
    rotate_score = ema[rotate_opt['score']] if rotate_opt and rotate_opt['score'] else None
    if release_opt and not (rules.gross_cost and rules.strict_batch_gross):
        raise ValueError('release needs gross_cost and strict_batch_gross (each fill inside the room it is sized on)')
    if allocator_on and not (rules.gross_cost and rules.strict_batch_gross):
        raise ValueError('the capital allocator needs gross_cost and strict_batch_gross')
    if (release_opt or rotate_opt) and (preopen or next_open or daily_long or daily_proof or rules.proof_risk
                                        or daily_tolerance is not None or joint_policy is not None):
        raise ValueError('release / rotate run on the ordinary admission only')
    if rotate_opt and rotate_opt['mode'] == 'next_open' and not (account is not None and account.resting):
        raise ValueError("rotate.mode 'next_open' needs a resting book (AccountRules.resting)")
    if rotate_opt and (rules.rotate_below or rules.rotate_rmax_r or rules.rotate_score or rules.make_room_kind
                       or rules.yield_mature_winner or 'entry' in defer):
        raise ValueError('rotate requires ordinary admission without other rotation rules or deferred entries')
    rotated_out = {}                        # code -> session it was rotated out (rotate.cooldown)
    rotations_today = [None, 0]             # session, rotations made in it (rotate.daily_max)
    planned_rotation = None                 # next_open: the long the prior close chose to sell at this open
    trail3 = ema[rules.trail_alt] if rules.trail_alt else None
    alt_days = ema[rules.trail_alt_days] if rules.trail_alt_days else None
    if rules.add_next_open and (rules.add_signal or rules.add_after_entries):
        raise ValueError('next-open R adds do not support signal adds or close-entry priority')
    if not 0 <= rules.max_new_risk < 1 or (preopen and rules.max_new_risk):
        raise ValueError('daily new-entry risk requires a budget in [0, 1) and ordinary admission')
    if preopen and (placebo is not None or rules.feedback_opened or
                    (rules.feedback and not rules.feedback_prior_close) or rules.rotate_below or
                    rules.rotate_rmax_r or rules.gross_close):
        raise ValueError('unsupported preopen account configuration')
    if preopen_gap_moc and not preopen:
        raise ValueError('gap market-on-close requires preopen mode')
    if preopen_add_stop_gap and not preopen:
        raise ValueError('opening add stop gaps require preopen mode')
    if preopen_entry_close_add and not (preopen and rules.add_next_open):
        raise ValueError('entry-close R confirmation requires preopen next-open adds')
    if entry_close_stops and (not rules.close_stop_days or preopen or rules.probe_hard_mult):
        raise ValueError('entry close stops require ordinary close-stop management')
    fill_stop_pct = preopen_fill_stop_pct_by_kind or {}
    if fill_stop_pct and not preopen:
        raise ValueError('fill-relative stops require preopen mode')
    if any(not np.isfinite(p) or not 0 < p < 1 for p in fill_stop_pct.values()):
        raise ValueError('invalid fill-relative stop percentage')
    if preopen and not rules.add_next_open and (rules.add_r or rules.add_levels or
            any(v.get('add_r') or v.get('add_levels') for v in rules.management_by_kind.values())):
        raise ValueError('preopen adds require next-open confirmation')
    sig_add = ema[rules.add_signal] if rules.add_signal else None
    proof_add = ema[rules.proof_add_signal] if rules.proof_add_signal else None
    proof_confirm = ema[rules.proof_confirm_signal] if rules.proof_confirm_signal else None
    add_filter = ema[rules.add_filter] if rules.add_filter else None
    targets = [ema[k] for k in rules.short_targets]
    unit_adr = ema[rules.unit_adr] if rules.unit_adr else None
    kind_pools = px.get('kind_pools') or {}
    if rules.add_signal_stop not in ('keep', 'fill', 'low'):
        raise ValueError('add_signal_stop')
    peak = 1.0
    braked = False
    cash, pos, trades, curve = 1.0, {}, [], []
    margin_pending = None
    daily_proofs = []
    capital_trace = track.get('capital_trace') if track is not None else None
    month_trades = []
    sold_today = set()
    new_all, year_new, year_ = 0, 0, ''
    new_risk = 0.0
    defensive_new_longs = 0
    margin_paid = 0.0
    recent_positions = deque(maxlen=rules.feedback or 1)
    opened_feedback = None
    prior_closed_feedback = None
    trial_positions, trial_braked = [], False
    allowed_management = {'max_position', 'trims', 'trim_frac', 'trail', 'add_r', 'add_levels',
                          'arm_trail_on_entry', 'stop_ema_buffer', 'stop_ema_only', 'trail_strict'}
    for overrides in rules.management_by_kind.values():
        if set(overrides) - allowed_management:
            raise ValueError('unsupported position management override')
    management = {}
    for kind, overrides in rules.management_by_kind.items():
        base = replace(rules, close_trail='', close_trail_wide='') if account and kind.startswith('s_') else rules
        management[kind] = replace(base, **overrides)
    for policy in (rules, *management.values()):
        if policy.stop_ema_only and (not policy.trail or policy.trail not in ema or not 0 <= policy.stop_ema_buffer < 1):
            raise ValueError('EMA-stop-only mode requires an available trail and a buffer in [0, 1)')
    if rules.proof_stop not in ('', 'low', 'fill', 'budget', 'stop0'):
        raise ValueError('proof_stop')
    if rules.proof_trail and rules.proof_trail not in ema:
        raise ValueError('proof trail requires an available EMA')
    if rules.trail_confirm_days < 1 or rules.confirm_close_r < 0:
        raise ValueError('invalid close confirmation policy')
    if rules.confirm_trail and rules.confirm_trail not in ema:
        raise ValueError('confirmation requires an available EMA')
    if rules.reentry_days and (rules.reentry_days < 0 or rules.reentry_adr not in ema or 'e9' not in ema):
        raise ValueError('reentry requires ADR and EMA9')
    retries = {}
    familiar = ema[rules.entry_familiar] if rules.entry_familiar else None
    exception = ema[rules.entry_exception] if rules.entry_exception else None
    episodes = ema[rules.entry_episode] if rules.entry_episode else None
    groups = px.get('entry_groups') if rules.entry_group_risk else None
    if rules.entry_episode_max and (rules.entry_episode_max < 1 or episodes is None):
        raise ValueError('entry episode limit requires causal episode IDs')
    if rules.entry_group_risk and (groups is None or preopen or placebo is not None):
        raise ValueError('group risk requires ordinary real entries and explicit groups')
    if rules.equity_state_days and (rules.equity_state_days < 1 or not 0 < rules.equity_state_drawdown < 1):
        raise ValueError('invalid equity state policy')
    familiar_names, episode_counts = set(), {}
    state_risk = rules.risk
    tol_stops, tol_retries = {}, {}
    tol_closed, tol_braked, tol_week, tol_week_new = deque(maxlen=5), False, None, 0
    if daily_tolerance is not None:
        if preopen or placebo is not None or daily_close is not None:
            raise ValueError('daily tolerance requires ordinary daily close entries')
        if any(e[2] > 0 and (e[5] in rules.intraday_kinds or e[3] != c[d, e[1]])
               for d, row in enumerate(entries) for e in row):
            raise ValueError('daily tolerance longs must fill at the completed close')

    def tolerance_victim(j, d):
        if not daily_tolerance['probe']:
            return None
        cap = daily_tolerance['max_long']
        held = [q for q in pos.values() if q.side > 0]
        if not cap or len(held) < cap or j not in daily_tolerance['groups'][d]:
            return None
        probes = [q for q in held if not q.confirmed and q.d0 < d and np.isfinite(c[d, q.j])]
        def weakness(q):
            strength = daily_tolerance['strength'][d, q.j]
            return (float(strength) if np.isfinite(strength) else -np.inf,
                    c[d, q.j]/q.fill, q.d0, str(px['codes'][q.j]))
        return min(probes, key=weakness) if probes else None

    def tolerance_block(j, d):
        if j in pos:
            return ''
        if j in sold_today:
            return 'no_rebuy_day'
        if daily_tolerance['feedback'] and not daily_tolerance['breadth_ok'][d]:
            return 'leader_breadth'
        if daily_tolerance['weekly'] and tol_week_new >= daily_tolerance['weekly']:
            return 'weekly_long'
        victim = tolerance_victim(j, d)
        if daily_tolerance['max_long'] and sum(q.side > 0 for q in pos.values()) >= daily_tolerance['max_long'] \
                and victim is None:
            return 'long_slots'
        membership = daily_tolerance['groups'][d]
        group = membership.get(j)
        if group is not None and sum(q.side > 0 and q is not victim and membership.get(q.j) == group
                                     for q in pos.values()) >= 2:
            return 'theme_slots'
        stopped = tol_stops.get(j)
        if stopped is not None and 0 < session[d]-session[stopped] <= 10:
            if not daily_tolerance['retry']:
                return 'retry_disabled'
            if not daily_tolerance['forms'][d, j] & 3 or c[d, j] <= daily_tolerance['e50'][d, j]:
                return 'retry_shape_or_ema50'
            if sum(session[d]-session[t] < 10 for t in tol_retries.get(j, ())) >= 2:
                return 'retry_limit'
        return ''

    def entry_block(j, side, d, group):
        if side < 0:
            return ''
        if rules.block_market_stage and ema['market_stage'][d] < 0:
            return 'market_stage'
        if rules.block_peer_stage and ema['peer_stage'][d, j] < 0:
            return 'peer_stage'
        if daily_tolerance is not None:
            return tolerance_block(j, d)
        if familiar is not None and j not in familiar_names and not familiar[d, j] and \
                not (exception is not None and exception[d, j]) and group is None:
            return 'unfamiliar'
        if rules.entry_episode_max and episode_counts.get(j, (None, 0)) == \
                (int(episodes[d, j]), rules.entry_episode_max):
            return 'episode_limit'
        return ''

    def last(j, d):
        if mark is not None:
            return float(mark[d, j]) if rules.proof_stop else mark[d, j]
        k = d
        while k > 0 and np.isnan(c[k, j]):
            k -= 1
        return float(c[k, j]) if rules.proof_stop else c[k, j]

    def value(d):
        return sum(q.side * q.size * last(q.j, d) for q in pos.values())

    def gross(d):
        return sum(q.size * last(q.j, d) for q in pos.values())

    def at_open(j, d):                              # what a held name is worth at day d's open
        x = o[d, j]
        if rules.proof_stop:
            x = float(x)
        return x if np.isfinite(x) and (rules.maintenance is None or x > 0) else last(j, d - 1)

    def gross_open(d):
        return sum(q.size * at_open(q.j, d) for q in pos.values())

    def unit(q):
        """The trims' and breakeven's unit: R, or (unit_adr) the ADR percent of the fill as of the session before
        entry."""
        if unit_adr is not None and q.d0 > 0 and np.isfinite(unit_adr[q.d0 - 1, q.j]):
            return q.fill * unit_adr[q.d0 - 1, q.j] / 100
        return abs(q.fill - q.stop0)

    def slipped(q, price, d):
        if not rules.stop_slip_r:
            return price
        price -= q.side * rules.stop_slip_r * abs(q.fill - q.stop0)
        return max(price, l[d, q.j]) if q.side > 0 else min(price, h[d, q.j])

    def close_window(q, d):
        if rules.probe_stop_1r and q.side > 0 and not q.confirmed:
            return False
        if rules.probe_hard_mult and q.side > 0:
            age = session[d] - session[q.d0]
            if rules.confirmed_close_stop and q.confirmed:
                return age > 0
            return not q.confirmed and age > 0 and (not rules.probe_close_days or age <= rules.probe_close_days)
        age = session[d] - session[q.d0]
        within = 0 <= age < rules.close_stop_days if entry_close_stops else 0 < age <= rules.close_stop_days
        return bool(rules.close_stop_days) and q.side > 0 and within

    def live_stop(q, d):
        """The stop that runs at the open and intraday (close_stop_days: the hard stop inside the window)."""
        if daily_long and q.side > 0:
            return q.stop0 if daily_long == 'structure' else -np.inf
        if rules.probe_stop_1r and q.side > 0 and not q.confirmed:
            return q.stop0
        if daily_tolerance is not None and q.side > 0:
            return q.disaster_stop
        if q.side > 0 and q.confirmed and (q.management if joint_policy is not None else rules).winner_ema_stop:
            return q.stop
        if q.side > 0 and q.confirmed and rules.winner_target_weight:
            return q.stop
        if rules.probe_ema_priority and q.side > 0 and q.armed and q.management.stop_ema_only:
            return q.stop
        if close_window(q, d):
            if rules.probe_hard_mult:
                hard = q.fill - rules.probe_hard_mult * abs(q.fill - q.stop0)
                if rules.added_risk_1r and q.confirmed:
                    hard = max(hard, risk_limited_stop(q.cash, q.size,
                        q.size0 * abs(q.fill-q.stop0), rules.sell_cost))
                return hard
            return min(q.stop, q.fill - rules.hard_stop_mult * abs(q.fill - q.stop0))
        return q.stop

    def entry_phase(e, d):
        """The phase declared for the entry's kind (AccountRules.phase_by_kind), checked against its price."""
        j, side, fill, kind = e[1], e[2], float(e[3]), e[5]
        phase = phase_of.get(kind)
        if phase is None:
            raise ValueError(f'{kind}: no phase declared in phase_by_kind')
        if phase == 'resting':
            phase = 'open' if fill == o[d, j] else 'intraday'
        if phase == 'open':
            valid = fill == o[d, j]
        elif phase == 'close':
            valid = fill == c[d, j]
        else:
            valid = l[d, j] <= fill <= h[d, j]
        if not valid:
            raise ValueError(f'{dates[d]} {kind}: {fill} is not a {phase} fill of that bar')
        return phase

    def fill_phase(kind, fill, d, j, early):
        """When an entry fills inside its day: its declared phase, else the open when it fills at the open print."""
        if not early:
            return 'close'
        declared = phase_of.get(kind)
        if declared in ('open', 'intraday'):
            return declared
        return 'open' if fill == o[d, j] else 'intraday'

    def intraday(e, d):
        """Filled before the close: a kind declared intraday, or a fill that is not that day's close."""
        if phase_of:
            return entry_phase(e, d) != 'close'
        return (e[5] in rules.intraday_kinds or (daily_long == 'ema' and e[5] in DAILY_LONG_OPEN_KINDS)
                or e[5] == DAILY_TIMED_SHORT or not e[3] == c[d, e[1]])

    def session_budget(d, completed):
        """Session d's ceilings (exposure.Budget), from the close of d - 1 and the trades closed by then."""
        if d < 1:
            return XP.Budget('defence', 0., 0., max_new_all=0)
        closed = []
        for t in reversed(completed):
            if t['side'] > 0 and t['why'] != 'end':
                closed.append(t['pnl'])
                if len(closed) == envelope.window:
                    break
        status = XP.feedback_status(closed[::-1], envelope.window, envelope.window, envelope.min_win_rate)
        fast = ema[envelope.fast]
        confirmed = XP.confirmed_winners([(q.fill, q.stop0, c[d-1, q.j], fast[d-1, q.j])
                                          for q in pos.values() if q.side > 0], confirm_r=envelope.confirm_r)
        is_open = bool(ema[envelope.gate][d-1]) if envelope.gate else True
        tier = int(ema[envelope.index][d-1]) if envelope.index else None
        return envelope.budget(gate_open=is_open, confirmed=confirmed, feedback=status, index_tier=tier)

    def session_limits(budget):
        """The rules' count limits, tightened to the session's budget."""
        if budget is None:
            return rules
        tighter = {}
        for name, cap in (('max_open', budget.max_open), ('max_new_all', budget.max_new_all)):
            if cap:
                tighter[name] = min(getattr(rules, name), cap) if getattr(rules, name) else cap
        return replace(rules, **tighter) if tighter else rules

    def reserve(d, budget, limits, prior_equity, prior_gross, exclude=None, *, multiplier=None, trace=None):
        """The resting orders of session d with what each reserved on the account as of the close of d - 1
        (exclude: a long the prior close chose to sell at this open, rotate.mode 'next_open')."""
        if d >= len(resting):
            return []
        if budget is not None and (budget.max_new_all == 0 or budget.entry_gross <= 0):
            if trace is not None:
                trace.update({(row[1], row[5]): 'exposure' for row in resting[d]})
            return []
        cap = min(1., rules.max_gross) if rules.winner_only_leverage and not release_opt else rules.max_gross
        if budget is not None:
            cap = min(cap, budget.entry_gross)
        held, equity_, gross_ = pos, prior_equity, prior_gross
        fraction = .5 if exclude is not None and rotate_opt['action'] == 'half' else 1.
        if exclude is not None:
            value_ = fraction * exclude.size * last(exclude.j, d - 1)
            if fraction == 1.:
                held = {k: q for k, q in pos.items() if q is not exclude}
            equity_, gross_ = prior_equity - value_ * rules.sell_cost, prior_gross - value_
        extra = release_room(d, False, rules.buy_cost, exclude=exclude, prior=prior_equity,
                             fraction=fraction) if release_opt else None
        return reserve_funded_prefix(
            [RestingOrder(*row) for row in resting[d]], held, equity=equity_, gross=gross_, gross_cap=cap,
            max_open=limits.max_open, max_new=limits.max_new_all or None, weight=trial_weight, risk=rules.risk,
            position_cap=rules.max_position, buy_cost=rules.buy_cost, sell_cost=rules.sell_cost,
            min_order=account.min_order, funded=account.resting in ('funded_prefix', 'overbook'),
            overbook=account.overbook if multiplier is None else multiplier, top_k=account.top_k,
            extra_room=extra, trace=trace)

    def next_open_rotation(d, booked, budget, limits, prior_equity, trace=None):
        """rotate.mode 'next_open', at the close of d - 1: when one of the night's best for_top orders (by its
        prior-close rank) is left unreserved, the long rotation_pick chooses is sold at this open if that frees the
        order's reservation; (victim, incoming order, the reservation) or (None, None, booked)."""
        rows = sorted((RestingOrder(*row) for row in resting[d]), key=lambda x: x.priority)
        top, seen = [], set()
        for order in rows:
            if order.valid and order.side > 0 and order.j not in pos and order.j not in seen and not rotation_cooldown(d, order.j):
                seen.add(order.j)
                top.append(order)
            if len(top) >= rotate_opt['for_top']:
                break
        if account.top_k:
            top = top[:account.top_k]
        funded = {order.j for order, _ in booked}
        missing = [order for order in top if order.j not in funded]
        if not missing:
            return None, None, booked
        victim = rotation_pick(d, d - 1, missing[0].j)
        if victim is None:
            return None, None, booked
        trial = {} if trace is not None else None
        again = reserve(d, budget, limits, prior_equity, gross(d - 1), exclude=victim, trace=trial)
        if missing[0].j not in {order.j for order, _ in again}:
            return None, None, booked               # selling it would not fund the order: keep the position
        if trace is not None:
            trace.update(trial)
        return victim, missing[0], again

    def waiting(q):
        """An exit of this position already waits for the next open."""
        return q.trail_pending or q.climax_pending or any(
            p is q and (why in ('trail', 'trail_wide', 'defence', 'stale') or size >= p.size * (1 - 1e-12))
            for p, size, why, _ in closing_sales)

    def manage_winners(d):
        """AccountRules' management of longs at this close, after its stops and before it is marked."""
        nav = cash + value(d)
        defending = defence is not None and defence.active(day_names[:len(curve)], curve, nav, max(curve_peak, nav))
        for q in list(pos.values()):
            j = q.j
            price = float(c[d, j])
            if q.side < 0 or session[d] <= session[q.d0] or not (np.isfinite(price) and price > 0) or waiting(q):
                continue
            action, (q.proven, q.wide_trail, q.winner_trimmed) = winner_close(
                account, q, d, session[d] - session[q.d0], price, ema, defending)
            if q.proven and account.confirmed_stop == 'entry_low' and (action is None or action.fraction < 1):
                q.stop = max(q.stop, float(l[q.d0, j]))       # from the next session: today's bar is over
            if action is not None:
                close_part(q, q.size * action.fraction, price, d, action.why)
            elif not defending and q.sig_adds < len(account.proof_targets) \
                    and price >= q.fill + (q.sig_adds + 1) * account.confirm_r * (q.fill - q.stop0) \
                    and price > ema[account.confirm_line][d, j]:
                proof_queue.append((q, d))

    def fill_proofs(d):
        """The adds proven at the last close, at this open, inside the budget and with the stop left where it is."""
        policy = DailyProof(targets=account.proof_targets, risk_fraction=account.proof_add_risk or None)
        for q, signal_day in sorted(proof_queue, key=lambda e: (e[0].d0, str(px['codes'][e[0].j]))):
            price = float(o[d, q.j])
            if pos.get(q.j) is not q or margin_pending is not None or not (np.isfinite(price) and price > 0):
                continue
            nav = cash + sum(p.side * p.size * at_open(p.j, d) for p in pos.values())
            capped = rules if budget is None else replace(rules, max_gross=min(rules.max_gross, budget.add_gross))
            status, plan = daily_proof_plan(q, price, nav, gross_open(d), None, capped, policy, frozen_stop=q.stop)
            if plan is not None:
                q.add_signal_day = signal_day
                if not add_pos(q, price, d, signal=True, early=True, fixed_shares=plan['shares'],
                               stop_price=plan['stop']):
                    raise AssertionError('Sizing and booking disagree on a proof add')
                if audit:
                    q.executions[-1].update(proof_day=str(dates[signal_day]), stage=q.sig_adds)
            if track is not None and 'proof_adds' in track:
                track['proof_adds'].append(dict(day=str(dates[d]), code=str(px['codes'][q.j]),
                                                proof_day=str(dates[signal_day]), status=status))
        proof_queue.clear()

    def record_phase(action, q, d, price, shares, phase):
        if track is not None and 'phases' in track:
            track['phases'].append(dict(day=str(dates[d]), code=str(px['codes'][q.j]), entry=str(dates[q.d0]),
                                        action=action, phase=phase, price=float(price), shares=float(shares)))

    def own_day0(side):
        """Research modes that define the entry session's protection themselves."""
        return preopen or (side > 0 and (entry_close_stops or daily_tolerance is not None or bool(daily_long)))

    def trim_levels(q):
        if q.side > 0:
            return q.management.trims if daily_exit.trim else ()
        return q.management.trims if rules.short_trims is None else rules.short_trims

    def close_part(q, size, price, d, why, phase='close', known=None, known_day=None):
        if defer and phase == 'close' and why != 'end' and not (why == 'rotate' and rotate_opt) \
                and known not in ('open', 'prior_close') \
                and (next_open or ('exit' if size >= q.size * (1 - 1e-12) else 'trim') in defer):
            closing_sales.append((q, size, why, d))
            return
        if execution_audit is not None and why != 'end':
            code = str(px['codes'][q.j])
            if why in ('stop', 'gap_stop', 'stop_day0') and daily_close is None:
                execution_audit.stop(code, d, q.d0, q.entry_phase, conservative_close_day0)
            action = 'exit' if size >= q.size else 'reduce'
            execution_audit.record(code, action, d, phase, known or phase, known_day=known_day)
        nonlocal cash, tol_braked
        if rules.proof_stop:
            price = float(price)
        size = min(size, q.size)
        if size <= 0:
            return
        if audit and why == 'end':                  # a position still open: its state for the next session
            R, U = abs(q.fill - q.stop0), unit(q)
            pol = q.management
            levels = trim_levels(q)
            adds = pol.add_levels or ((pol.add_r,) if pol.add_r else ())
            q.state = dict(stop=float(q.stop), shares=float(q.size), shares0=float(q.size0), trims=q.trims,
                           armed=bool(q.armed), trail=pol.trail, stop_ema_only=pol.stop_ema_only,
                           next_trim=float(q.fill + q.side * levels[q.trims] * U) if q.trims < len(levels) else None,
                           trim_frac=pol.trim_frac,
                           next_add=float(q.fill + adds[q.adds] * R) if q.side > 0 and q.adds < len(adds) else None,
                           day_trim_pending=bool(rules.trim_day and not q.day_trimmed), trim_day=rules.trim_day,
                           trim_day_frac=rules.trim_day_frac, trim_day_profit=rules.trim_day_profit,
                           sig2_done=q.sig2_trimmed,
                           max_days=rules.max_days if q.side > 0 else (rules.short_max_days or rules.max_days),
                           short_trim_day_pending=bool(q.side < 0 and rules.short_trim_day and not q.day_trimmed),
                           short_trim_day=rules.short_trim_day, short_trim_day_frac=rules.short_trim_day_frac,
                           trim_signal=rules.trim_signal if q.side > 0 and rules.trim_signal
                           and (not rules.trim_signal_max or q.sig_trimmed < rules.trim_signal_max) else '',
                           trim_signal_frac=rules.trim_signal_frac or rules.trim_frac,
                           breakeven=float(q.fill + q.side * rules.breakeven_r * U)
                           if rules.breakeven_r and (q.stop - q.fill) * q.side < 0 else None,
                           next_target=float(targets[q.targets][d, q.j]) if q.side < 0 and q.targets < len(targets)
                           else None, target_name=rules.short_targets[q.targets]
                           if q.side < 0 and q.targets < len(targets) else '')
            if q.trail_pending:
                q.state['trail_pending'] = True
            if q.time_pending:
                q.state['time_pending'] = True
            if q.add_pending is not None:
                q.state['add_pending'] = {'level': float(q.add_pending), 'signal_day': str(dates[q.add_signal_day])}
            if daily_tolerance is not None and q.side > 0:
                q.state.update(disaster_stop=q.disaster_stop, high_since_entry=q.high_since_entry,
                               confirmed=q.confirmed, trail='e9' if q.sig_trimmed else '',
                               next_trim=None if q.sig_trimmed else q.fill+3*R, next_add=None)
        if q.side > 0:
            flow = size * price * (1 - rules.sell_cost)
        else:
            flow = -size * price * (1 + rules.buy_cost)
        cash += flow
        q.cash += flow
        q.size -= size
        q.exits.append((d, price, size, why))
        if why != 'end':
            record_phase(why, q, d, price, size, phase)
        if rules.persistent_watch and q.j in lifecycle_recent and why != 'end':
            lifecycle_recent[q.j] = d
        if why != 'end':
            sold_today.add(q.j)
        if audit:
            q.executions.append(dict(time=str(dates[d]), action=why, price=float(price), shares=float(size)))
            if why == 'margin_call':
                q.executions[-1]['why'] = why
        if q.size <= 1e-12 * q.size0:
            pos.pop(q.j, None)
            if daily_tolerance is not None and q.side > 0 and why != 'end':
                stopped = why in ('stop', 'gap_stop', 'close_stop')
                tol_closed.append(stopped)
                if daily_tolerance['feedback'] and len(tol_closed) == 5 and sum(tol_closed) >= 4:
                    tol_braked = True
                if stopped:
                    tol_stops[q.j] = d
            if rules.reentry_days and q.side > 0 and q.kind != 'reentry_close' and q.reentry_clean \
                    and not q.trims and not q.adds and not q.sig_adds \
                    and why in ('stop', 'gap_stop', 'close_stop'):
                retries[q.j] = (d, q.fill)
            risk = q.size0 * (q.risk_unit or abs(q.fill - q.stop0))
            gross0 = q.size0 * q.fill
            trades.append(dict(code=str(px['codes'][q.j]), side=q.side, kind=q.kind, entry=str(dates[q.d0]),
                               exit=str(dates[d]), days=int(session[d] - session[q.d0]), fill=q.fill, stop=q.stop0,
                               risk_pct=abs(q.fill - q.stop0) / q.fill, pnl=q.cash,
                               r=q.cash / risk if risk > 0 else 0.0, ret=q.cash / gross0,
                               ret_invested=q.cash / q.invested, why=why, add_tries=q.adds))
            if q.tier is not None:
                trades[-1]['tier'] = q.tier
            if rules.probe_hard_mult or rules.proof_risk:
                trades[-1].update(confirmed=q.confirmed,
                                 confirmed_day=str(dates[q.confirmed_day]) if q.confirmed else None,
                                 proof_adds=q.proof_adds, risk_budget=q.risk_budget, k2_shares=q.k2_size)
            if rules.proof_trail:
                trades[-1]['proof_trail_day'] = str(dates[q.proof_trail_day]) if q.proof_trail_day >= 0 else None
            if rules.confirm_trail:
                trades[-1].update(confirmed=q.confirmed,
                    confirmed_day=str(dates[q.confirmed_day]) if q.confirmed else None)
            if daily_tolerance is not None and q.side > 0:
                trades[-1].update(confirmed=q.confirmed,
                    confirmed_day=str(dates[q.confirmed_day]) if q.confirmed else None,
                    disaster_stop=q.disaster_stop, cap=q.cap, tolerance_trimmed=bool(q.sig_trimmed))
            if q.trail_signal_day >= 0:
                trades[-1]['trail_signal'] = str(dates[q.trail_signal_day])
            if audit:
                trades[-1]['executions'] = q.executions
                if why == 'end':
                    trades[-1]['state'] = q.state

    def execute_margin_call(d):
        nonlocal margin_pending
        opening_value = lambda: sum(q.side * q.size * at_open(q.j, d) for q in pos.values())
        excess = gross_open(d) - rules.max_gross * (cash + opening_value())
        if excess <= 1e-12 or not pos:
            margin_pending = None
            return
        available = [q for q in pos.values() if np.isfinite(o[d, q.j]) and o[d, q.j] > 0]
        if rules.deleverage == 'pro_rata' and len(available) != len(pos):
            return

        def sell(q, size):
            price = float(o[d, q.j])
            size = min(q.size, size)
            cost = rules.sell_cost if q.side > 0 else rules.buy_cost
            entry_cost = rules.buy_cost if q.side > 0 else rules.sell_cost
            basis = q.avg or q.fill
            pnl = (size * (price * (1 - cost) - basis * (1 + entry_cost)) if q.side > 0 else
                   size * (basis * (1 - entry_cost) - price * (1 + cost)))
            margin_pending['sales'].append(dict(day=str(dates[d]), code=str(px['codes'][q.j]),
                side=q.side, shares=float(size), price=price, value=float(size * price), pnl=float(pnl),
                why='margin_call'))
            close_part(q, size, price, d, 'margin_call', 'open')

        if rules.deleverage == 'pro_rata' and available:
            total = gross_open(d)
            fee = sum(q.size * float(o[d, q.j]) * (rules.sell_cost if q.side > 0 else rules.buy_cost)
                      for q in available)
            denominator = total - rules.max_gross * fee
            fraction = min(1., excess / denominator) if denominator > 0 else 1.
            for q in available:
                sell(q, q.size * fraction)
        else:
            if rules.deleverage == 'largest_first':
                key = lambda q: (-q.size * float(o[d, q.j]), str(px['codes'][q.j]))
            else:
                key = lambda q: (q.side * (float(o[d, q.j]) - (q.avg or q.fill)) /
                                 (q.risk_unit or abs(q.fill-q.stop0)),
                                 str(px['codes'][q.j]))
            for q in sorted(available, key=key):
                excess = gross_open(d) - rules.max_gross * (cash + opening_value())
                if excess <= 1e-12:
                    break
                cost = rules.sell_cost if q.side > 0 else rules.buy_cost
                denominator = 1 - rules.max_gross * cost
                sell(q, q.size if denominator <= 0 else excess / denominator / float(o[d, q.j]))
        if not pos or gross_open(d) - rules.max_gross * (cash + opening_value()) <= 1e-12:
            margin_pending = None

    yielded_days = set()

    def fill_mark(q, d, early, j=None, fill=None):
        if q.j == j:
            return fill
        return (q.fill if q.d0 == d else at_open(q.j, d)) if early else last(q.j, d)

    def trial_marks(d, early, j=None, fill=None):
        if early or j is not None:
            marks = [(q, fill_mark(q, d, early, j, fill)) for q in pos.values()]
            return cash + sum(q.side * q.size * price for q, price in marks), sum(q.size * price for q, price in marks)
        return cash + value(d), gross(d)

    def safe_now(q, d):
        """Layer 3: a long safe as of the completed close before session d (allocation.safe_long)."""
        return q.side > 0 and allocation.safe_long(q.fill, q.stop0, q.d0, c[:, q.j],
                                                   None if release_line is None else release_line[:, q.j], d - 1,
                                                   release_opt)

    def release_room(d, early, cost, exclude=None, prior=None, *, fraction=1., sale_value=None,
                     j=None, fill=None, weight=1.):
        """Layer 3: the notional a new (or unsafe) long may add with (risky + haircut x safe) / equity staying
        within release.trial_gross, on trial_marks' marks (prior: the prior close's equity, as the night's
        reservation reads the account; exclude: a long sold first, its fee paid)."""
        if prior is not None:
            eq, marks = prior, [(q, last(q.j, d - 1)) for q in pos.values()]
        else:
            eq, _ = trial_marks(d, early, j, fill)
            marks = [(q, fill_mark(q, d, early, j, fill)) for q in pos.values()]
        risky = safe = 0.
        for q, price in marks:
            value_ = q.size * price
            if q is exclude:
                sold = value_ * fraction if sale_value is None else sale_value
                eq -= sold * rules.sell_cost
                value_ -= sold
            if safe_now(q, d):
                safe += value_
            else:
                risky += value_
        cap, haircut = release_opt['trial_gross'], release_opt['haircut']
        room = cap * eq - (risky + haircut * safe)
        divisor = weight + cap * cost
        return room / divisor if divisor else float('inf') if room >= 0 else 0.

    def rotation_pick(d, k, incoming, held=None):
        """Layer 4: the long to sell for column `incoming`, read at the completed close of row k."""
        held = [q for q in (pos.values() if held is None else held)
                if not (q.trail_pending or q.climax_pending or waiting(q))]
        return allocation.rotation_victim_of(rotate_opt, held, k, c, session, px['codes'], d, rotate_line,
                                             rotate_score, incoming)

    def rotation_needed(d, early):
        """No slot, or under 5% of equity left for a new long (the room open_pos would size against)."""
        if allocation.slots_full(limits.max_open, pos, d, px.get('allocation_max_open')):
            return True
        eq, marked = trial_marks(d, early)
        cap = min(1., rules.max_gross) if rules.winner_only_leverage and not release_opt else rules.max_gross
        if budget is not None:
            cap = min(cap, budget.entry_gross)
        room = notional_room(cap, eq, marked, rules.buy_cost)
        if release_opt:
            room = min(room, release_room(d, early, rules.buy_cost))
        return room < .05 * eq

    def rotation_cooldown(d, j):
        return rotate_opt['cooldown'] and j in rotated_out and session[d] - rotated_out[j] <= rotate_opt['cooldown']

    def rotation_allowed(d, j):
        if rotations_today[0] != session[d]:
            rotations_today[:] = [session[d], 0]
        return rotations_today[1] < rotate_opt['daily_max'] and j not in pos and not rotation_cooldown(d, j)

    def rotate_out(q, d, price, phase, incoming, kind, mode):
        size = q.size if rotate_opt['action'] == 'full' else q.size * .5
        rotations_today[1] += 1
        rotated_out[q.j] = session[d]
        if track is not None:
            track.setdefault('rotations', []).append(dict(
                day=str(dates[d]), mode=mode, phase=phase, code=str(px['codes'][q.j]), entry=str(dates[q.d0]),
                price=float(price), fill=float(q.fill), r=float((price - q.fill) / (q.fill - q.stop0)),
                shares=float(size), action=rotate_opt['action'], incoming=str(px['codes'][incoming]),
                incoming_kind=kind))
        known = 'prior_close' if mode == 'next_open' else 'open' if mode == 'open_gap' else None
        close_part(q, size, float(price), d, 'rotate', phase, known)

    def record_fill(action, j, price, d, early, ceiling, phase=None):
        """track['fill_gross']: gross / equity right after a fill, its fee paid.  During the day a holding is at
        its fill when bought that day and at the open otherwise; at the close, at the close."""
        if track is None or 'fill_gross' not in track:
            return
        longs = shorts = 0.0
        safe = 0.
        for i, q in pos.items():
            mark = fill_mark(q, d, early, j, price)
            if q.side > 0:
                longs += q.size * float(mark)
                if release_opt and safe_now(q, d):
                    safe += q.size * float(mark)
            else:
                shorts += q.size * float(mark)
        equity = float(cash + longs - shorts)
        row = dict(day=str(dates[d]), code=str(px['codes'][j]), action=action,
            at=phase or (('open' if price == o[d, j] else 'intraday') if early else 'close'),
            gross=float((longs + shorts) / equity) if equity > 0 else float('inf'), ceiling=float(ceiling))
        if release_opt:
            row.update(risky_gross=float(longs + shorts - safe), safe_gross=float(safe))
        track['fill_gross'].append(row)

    def open_pos(j, side, fill, stop, kind, d, equity, size_risk=None, max_pos=None, mult=None, add_mult=None,
                 early=False, fixed=None, priority=(), allow_yield=False, capital=None, reserved=None,
                 replacement=None, reason=None):
        nonlocal cash, new_risk

        def rejected(why):
            if reason is not None:
                reason['reason'] = why

        daily_open = daily_long == 'ema' and kind in DAILY_LONG_OPEN_KINDS
        if joint_policy is not None and len(pos) >= min(15, rules.max_open or 15):
            return
        if margin_pending is not None:
            rejected('margin_pending')
            return
        if j in pos:
            rejected('same_code')
            return
        if not np.isfinite(fill) or fill <= 0:
            rejected('invalid_price')
            return
        if rules.no_rebuy_day and j in sold_today:
            rejected('no_rebuy_day')
            return
        if rotate_opt and side > 0 and rotation_cooldown(d, j):
            rejected('rotation_cooldown')
            return
        victim = replacement[0] if replacement else None
        scored_rotation = False
        mature_yield = False
        if daily_tolerance is not None and side > 0:
            victim = tolerance_victim(j, d)
        if rotation_score is not None and not early and side > 0 and (rotation_days is None or rotation_days[d]):
            tight = rules.max_gross * equity - gross(d) < .05 * equity
            tight |= bool(allocation.slots_full(rules.max_open, pos, d, px.get('allocation_max_open')))
            incoming = rotation_score[d, j]
            if tight and np.isfinite(incoming):
                candidates = [q for q in pos.values() if q.side > 0 and q.d0 < d
                    and not q.confirmed and not (q.avg if rules.rotate_actual_adds else q.adds or q.sig_adds)
                    and np.isfinite(c[d, q.j]) and 0 < c[d, q.j] <= q.fill
                    and (not rules.rotate_losers_only or c[d, q.j] < (q.avg or q.fill))
                    and (not np.isfinite(rotation_score[d, q.j]) or rotation_score[d, q.j] < incoming)]
                if candidates:
                    victim = min(candidates, key=lambda q: (
                        rotation_score[d, q.j] if np.isfinite(rotation_score[d, q.j]) else -np.inf,
                        c[d, q.j]/q.fill, q.d0, str(px['codes'][q.j])))
                    scored_rotation = True
        full = allocation.slots_full(limits.max_open, pos, d, px.get('allocation_max_open'))
        if victim is None and full and rules.make_room_kind.get(kind):
            target = rules.make_room_kind.get(kind)
            if early or side < 0 or not target or (rotation_days is not None and not rotation_days[d]):
                return
            candidates = [q for q in pos.values() if q.side > 0 and q.kind == target
                          and (not q.confirmed or rules.make_room_confirmed)
                          and np.isfinite(c[d, q.j]) and c[d, q.j] > 0]
            if any(len(q.entry_priority) < 3 for q in candidates):
                raise ValueError('slot release requires the originating pick index and nightly rank')
            victim = min(candidates, key=lambda q: (q.confirmed, q.entry_priority[1], q.entry_priority[2],
                                                     str(px['codes'][q.j]), q.d0)) if candidates else None
        if victim is None and full and allow_yield and not early and side > 0 and d not in yielded_days:
            candidates = [q for q in pos.values() if q.side > 0 and session[d]-session[q.d0] >= 10
                          and q.fill > q.stop0 and np.isfinite(c[d, q.j])
                          and (float(c[d, q.j])-q.fill)/(q.fill-q.stop0) >= 10
                          and np.isfinite(ema['e21'][d, q.j]) and ema['e21'][d, q.j] > 0
                          and np.isfinite(ema['adr'][d, q.j]) and ema['adr'][d, q.j] > 0]
            def extension(q):
                return (float(c[d, q.j])/float(ema['e21'][d, q.j])-1)*100/float(ema['adr'][d, q.j])
            victim = max(candidates, key=extension) if candidates else None
            mature_yield = victim is not None
        fraction = .5 if replacement and rotate_opt['action'] == 'half' else 1.
        if victim is None and full:
            rejected('max_open')
            return
        if full and fraction < 1:
            rejected('max_open')
            return
        if kind in rules.max_open_by_kind and \
                sum(q.kind == kind for q in pos.values()
                    if not (replacement and q is victim and fraction == 1)) >= rules.max_open_by_kind[kind]:
            rejected('max_open_kind')
            return
        risk = abs(fill - stop) / fill
        if fixed is None and (not (0 < risk < 1) or (stop - fill) * side >= 0):
            rejected('invalid_stop')
            return
        sale_value = 0.
        if victim is not None:
            sale_price = replacement[1] if replacement else float(c[d, victim.j])
            sale_value = fraction * victim.size * sale_price
            equity -= sale_value * rules.sell_cost
        frac = rules.risk
        if rules.feedback_opened:
            recent = opened_feedback
        elif early and rules.feedback_prior_close:
            recent = prior_closed_feedback
        else:
            recent = (sum(t['r'] for t in trades[-rules.feedback:])
                      if rules.feedback and len(trades) >= rules.feedback else None)
        if recent is not None:
            if recent < 0:
                frac = rules.risk_low
            elif recent > 0 and rules.risk_high > 0:
                frac = rules.risk_high
        if scale is not None and np.isfinite(scale[d]):
            frac *= scale[d]
        if braked:
            frac *= rules.dd_risk_mult
        if side > 0:
            if rules.progressive_feedback or rules.stage_accelerator:
                feedback = progressive_factor
                stage_factor = 2. if rules.stage_accelerator and ema['stage_accelerator'][d, j] else 1.
                frac *= min(3., feedback * stage_factor)
            if trial_braked and rules.trial_feedback == 'halve':
                frac *= .5
            elif trial_braked and rules.trial_feedback == 'limit':
                frac = .00125
            if rules.drawdown_throttle:
                frac *= .25 if equity_prior <= peak * .8 else .5 if equity_prior <= peak * .9 else 1.
        if rules.equity_ma_days and len(curve) >= rules.equity_ma_days and \
                equity < np.mean(curve[-rules.equity_ma_days:]):
            frac *= .5
        if rules.equity_state_days:
            frac = state_risk
        if mult is not None:
            frac *= mult
        if daily_tolerance is not None and side > 0:
            frac = .0075
            if daily_tolerance['feedback']:
                frac *= .5 if tol_braked else 1.
                frac *= .5 if not daily_tolerance['qqq_good'][d] else 1.
        policy = joint_policy(d, j, kind) if joint_policy is not None else management.get(kind, rules)
        if early and policy.stop_ema_only and policy.arm_trail_on_entry:   # would read the fill day's close EMA
            raise ValueError('EMA-stop-only arming on entry requires a close entry')
        cap = policy.max_position if max_pos is None else min(policy.max_position, max_pos)
        if (side > 0 and rules.tailwind_cap and progressive_factor == 2.
                and ema['market_stage'][d] > 0):
            cap = .5 if max_pos is None or max_pos == rules.max_position else min(.5, max_pos)
        width = risk if size_risk is None else max(risk, size_risk)
        if rules.probe_hard_mult and side > 0 and not rules.stop_sizing_1r:
            width = max(width, risk * rules.probe_hard_mult)
        marked_gross = gross_open(d) if early else gross(d)
        if victim is not None:
            marked_gross -= sale_value
        entry_gross = min(1., rules.max_gross) if rules.winner_only_leverage and not release_opt else rules.max_gross
        if budget is not None:
            entry_gross = min(entry_gross, budget.entry_gross)
        room = entry_gross * equity - marked_gross
        if rules.gross_cost or rules.winner_only_leverage or rules.winner_margin:
            current_value = sum(q.side * q.size * at_open(q.j, d) for q in pos.values()) if early else value(d)
            current_equity = cash + current_value
            if rules.strict_batch_gross and early:
                current_equity, marked_gross = trial_marks(d, True)
                if replacement:
                    marked_gross -= sale_value
            if victim is not None:
                current_equity -= sale_value * rules.sell_cost
            cost = rules.buy_cost if side > 0 else rules.sell_cost
            room = (entry_gross * current_equity - marked_gross) / (1 + entry_gross * cost)
            if rules.winner_margin and rules.max_gross > 1:
                trial_gross = sum(q.size * (at_open(q.j,d) if early else last(q.j,d))
                                  for q in pos.values() if not q.confirmed)
                if victim is not None and not victim.confirmed:
                    trial_gross -= sale_value
                room = min(room, (current_equity-trial_gross)/(1+cost))
        if release_opt:
            cost = rules.buy_cost if side > 0 else rules.sell_cost
            trial_room = release_room(d, early, cost, exclude=victim, sale_value=sale_value)
            room = min(room, trial_room)
        val = fixed['shares'] * fill if fixed is not None else min(frac * equity / width, cap * equity, room)
        if daily_tolerance is not None and side > 0:
            val = min(frac * equity / width, .10 * equity, cap * equity, room) \
                if daily_tolerance['probe'] else min(cap * equity, room)
        if rules.max_new_risk:
            val = min(val, max(0., rules.max_new_risk-new_risk) * equity / risk)
        if rules.joint_search and side > 0:
            trial_risk = sum(q.size * abs(q.fill-q.stop0) for q in pos.values()
                             if q.side > 0 and (not q.confirmed or q.cash + q.size *
                                (at_open(q.j, d) if early else last(q.j, d)) * (1-rules.sell_cost) <= 0)
                             and q is not victim)
            val = min(val, max(0., rules.trial_pool_risk * equity-trial_risk) / risk)
        if kind == DAILY_TIMED_SHORT:
            if side != -1 or not early or not fill < stop:
                raise ValueError('Timed short requires a valid open below the protective stop')
            equity, marked_gross = trial_marks(d, True)
            short_gross = sum(q.size * at_open(q.j, d) for q in pos.values() if q.side < 0)
            cost = rules.sell_cost
            stop_loss = stop * (1 + rules.buy_cost) - fill * (1 - cost)
            rooms = dict(entry_cap=notional_room(.20, equity, 0., cost),
                         short_cap=notional_room(.50, equity, short_gross, cost),
                         gross=notional_room(entry_gross, equity, marked_gross, cost),
                         entry_risk=.005 * equity * fill / stop_loss)
            val = min(rooms.values())
            if capital is not None:
                capital.update(equity=equity, gross=marked_gross, short_gross=short_gross, rooms=rooms,
                               amount=val if val > .001 * equity else 0.)
        elif trial_weight:
            cost = rules.buy_cost if side > 0 else rules.sell_cost
            if replacement:
                equity = current_equity
            elif early:
                equity, marked_gross = trial_marks(d, early)
            else:
                equity = cash + value(d)
                if victim is not None:
                    equity -= victim.size * float(c[d, victim.j]) * rules.sell_cost
            round_trip = fill * cost + stop * (rules.sell_cost if side > 0 else rules.buy_cost)
            native_long = bool(daily_long) and side > 0
            if native_long and early and not daily_open:
                raise ValueError('Daily long protection requires close entries')
            entry_cap = min(.30 if native_long and not daily_trial else trial_weight, cap)
            cap_room = notional_room(entry_cap, equity, 0, cost)
            gross_room = notional_room(entry_gross, equity, marked_gross, cost)
            if replacement:
                gross_room = min(gross_room, room)
            elif release_opt:
                gross_room = min(gross_room, trial_room)
            risk_room = (.005 if native_long else min(frac, risk_clamp)) * equity / (width + round_trip / fill)
            val = min(cap_room, gross_room, risk_room)
            if rules.max_new_risk:
                val = min(val, max(0., rules.max_new_risk-new_risk) * equity / risk)
            if rules.joint_search and side > 0:
                trial_room = max(0., rules.trial_pool_risk * equity-trial_risk) / risk
                val = min(val, trial_room)
            if capital is not None:
                capital.update(equity=equity, gross=marked_gross,
                               rooms=dict(entry_cap=cap_room, gross=gross_room, entry_risk=risk_room),
                               amount=val if val > .001 * equity else 0.)
                if rules.max_new_risk:
                    capital['rooms']['daily_risk'] = max(0., rules.max_new_risk-new_risk) * equity / risk
                if rules.joint_search and side > 0:
                    capital['rooms']['trial_pool'] = trial_room
                    capital['trial_risk'] = trial_risk
        if reserved is not None:
            val = min(val, reserved)
        if allocator_on:
            val = min(val, notional_room(cap, current_equity, 0., cost))
        if fixed is None:
            minimum = (.001 if account is None else account.min_order) * equity
            if val <= minimum:
                rejected('release_room' if release_opt and trial_room <= minimum else
                         'gross_room' if room <= minimum else 'reserved_amount' if reserved is not None and
                         reserved <= minimum else 'risk_budget' if frac * equity / width <= minimum else
                         'position_cap' if cap * equity <= minimum else 'minimum_order')
                return
        if replacement:
            rotate_out(victim, d, sale_price, 'open' if early else 'close', j, kind, rotate_opt['mode'])
        elif victim is not None:
            close_part(victim, victim.size, float(c[d, victim.j]), d,
                       'yield_mature' if mature_yield else 'make_room')
            if mature_yield:
                yielded_days.add(d)
                if track is not None:
                    track.setdefault('mature_yields', []).append(dict(day=str(dates[d]),
                        evicted=str(px['codes'][victim.j]), entry=str(dates[victim.d0]),
                        price=float(c[d, victim.j]), mark_r=(float(c[d, victim.j])-victim.fill)/(victim.fill-victim.stop0),
                        extension=extension(victim), incoming=str(px['codes'][j]), incoming_kind=kind,
                        incoming_price=float(fill)))
            elif track is not None and scored_rotation:
                track.setdefault('score_rotation', []).append(dict(day=str(dates[d]),
                    evicted=str(px['codes'][victim.j]), incoming=str(px['codes'][j]),
                    old_score=float(rotation_score[d, victim.j]), new_score=float(rotation_score[d, j])))
            elif track is not None and daily_tolerance is None:
                track.setdefault('make_room', []).append(dict(day=str(dates[d]),
                    evicted=str(px['codes'][victim.j]), entry=str(dates[victim.d0]),
                    confirmed=victim.confirmed, picked=str(dates[victim.entry_priority[1]]),
                    incoming=str(px['codes'][j]), incoming_kind=kind))
        size = val / fill
        flow = -val * (1 + rules.buy_cost) if side > 0 else val * (1 - rules.sell_cost)
        cash += flow
        pos[j] = Pos(j, side, kind, d, fill, stop, stop, size, size, cash=flow, invested=val, management=policy,
                     cap=cap, tier=mult, add_mult=add_mult,
                     risk_unit=fixed['risk_unit'] if fixed is not None and fill < stop else 0.0)
        if daily_tolerance is not None and side > 0:
            pos[j].disaster_stop = max(fill*.85, fill-daily_tolerance['disaster']*daily_tolerance['adr'][d, j])
            pos[j].high_since_entry = float(h[d, j])
            if track is not None:
                track.setdefault('tolerance_entries', []).append(dict(day=str(dates[d]), code=str(px['codes'][j]),
                    equity=float(equity), initial_fraction=float(val/equity), cap=float(cap),
                    risk_fraction=float(frac), disaster_stop=float(pos[j].disaster_stop),
                    group=daily_tolerance['groups'][d].get(j), kind=kind,
                    evicted=str(px['codes'][victim.j]) if victim is not None else None,
                    retry=j in tol_stops and 0 < session[d]-session[tol_stops[j]] <= 10))
        if rules.max_new_risk:
            new_risk += val * risk / equity
            if track is not None:
                track.setdefault('new_risk', []).append(dict(day=str(dates[d]), code=str(px['codes'][j]),
                    used=float(new_risk), budget=rules.max_new_risk))
        if rules.make_room_kind:
            pos[j].entry_priority = priority
        pos[j].entry_phase = fill_phase(kind, fill, d, j, early)
        if daily_open and kind in DAILY_EP_OPEN_KINDS and track is not None:
            track.setdefault('daily_ep_entries', []).append(dict(
                day=str(dates[d]), code=str(px['codes'][j]), equity=float(equity),
                shares=float(size), fill=float(fill), stop=float(stop)))
        if (rules.probe_hard_mult or rules.proof_risk) and side > 0:
            pos[j].risk_budget = 2 * frac * equity
            if rules.proof_risk_cap:
                pos[j].risk_budget = min(pos[j].risk_budget, rules.proof_risk_cap * equity)
            pos[j].k2_size = min(frac * equity / risk, .25 * equity, room) / fill
            if rules.joint_search:
                pos[j].risk_budget = rules.joint_budget_mult * size * abs(fill-stop)
                if rules.proof_risk_cap:
                    pos[j].risk_budget = min(pos[j].risk_budget, rules.proof_risk_cap * equity)
                pos[j].admission_weight = val / (equity - val * rules.buy_cost) if trial_weight else val / equity
            if trial_weight:
                pos[j].risk_budget = min(pos[j].risk_budget, risk_clamp * equity)
            if daily_long:
                pos[j].risk_budget = .005 * equity
        if side > 0 and (rules.trial_feedback or rules.progressive_feedback):
            trial_positions.append(pos[j])
        if track is not None and side > 0 and not registered_rules:
            item = dict(day=str(dates[d]), risk=float(val * risk / equity))
            if rules.progressive_feedback or rules.stage_accelerator:
                item.update(code=str(px['codes'][j]), feedback=float(progressive_factor),
                            stage=float(stage_factor), multiplier=float(min(3., progressive_factor*stage_factor)),
                            requested_risk=float(frac))
            track.setdefault('long_risks', []).append(item)
        month_trades.append(pos[j])
        if rules.feedback_opened:
            recent_positions.append(pos[j])
        initial_trail = trail3 if alt else ema.get(policy.trail)
        trail_day = d-1 if daily_open else d
        if policy.arm_trail_on_entry and initial_trail is not None and np.isfinite(initial_trail[trail_day,j]):
            pos[j].armed = (fill-initial_trail[trail_day,j])*side > 0
            if pos[j].armed and policy.stop_ema_only:
                level = initial_trail[trail_day, j] * (1 - side * policy.stop_ema_buffer)
                pos[j].stop = max(pos[j].stop, level) if side > 0 else min(pos[j].stop, level)
        if audit:
            pos[j].executions.append(dict(time=str(dates[d]), action='entry', price=float(fill), shares=float(size)))
        record_fill('entry', j, fill, d, early, entry_gross, pos[j].entry_phase)
        record_phase('entry', pos[j], d, fill, size, pos[j].entry_phase)
        return True

    def add_pos(q, price, d, frac=None, signal=False, early=False, fixed_shares=None, stop_price=None):
        nonlocal cash
        if margin_pending is not None:
            return
        if 'add' in defer and not early:
            closing_adds.append((q, frac, signal, fixed_shares, stop_price, d))
            return
        if stop_price is not None and price <= stop_price and 'add' in defer:
            return
        if rules.proof_stop:
            price = float(price)
        eq = cash + (sum(p.side * p.size * at_open(p.j, d) for p in pos.values()) if early else value(d))
        add_gross = rules.max_gross
        if budget is not None:
            add_gross = min(add_gross, budget.add_gross)
        if (rules.winner_only_leverage or rules.winner_margin) and q.cash + q.size * price * (1-rules.sell_cost) <= 0 \
                and not release_opt:
            add_gross = min(1., add_gross)
        room = add_gross * eq - (gross_open(d) if early else gross(d))
        if rules.gross_cost or rules.winner_only_leverage or rules.winner_margin:
            room /= 1 + add_gross * rules.buy_cost
        if allocator_on:
            eq, marked = trial_marks(d, early, q.j, price)
            room = notional_room(add_gross, eq, marked, rules.buy_cost)
            if release_opt:
                weight = release_opt['haircut'] if safe_now(q, d) else 1.
                room = min(room, release_room(d, early, rules.buy_cost, j=q.j, fill=price, weight=weight))
        cap = min(q.management.max_position, q.cap) if rules.cap_adds_entry else q.management.max_position
        mult = rules.add_cap_mult if q.add_mult is None else q.add_mult
        if mult > 0 and not signal:
            cap = min(cap * mult, rules.add_cap_limit)
        val = (fixed_shares * price if fixed_shares is not None else
               min((rules.add_frac if frac is None else frac) * q.size0 * price, cap * eq - q.size * price, room))
        if (rules.winner_only_leverage or rules.winner_margin) and rules.max_gross > 1:
            val = min(val, room)
            if val <= .001 * eq:
                return
        if trial_weight:
            val = min(val, notional_room(cap, eq, q.size * price, rules.buy_cost),
                      notional_room(add_gross, eq, gross_open(d) if early else gross(d), rules.buy_cost))
            if val <= .001 * eq:
                return
        if allocator_on:
            val = min(val, room, notional_room(cap, eq, q.size * price, rules.buy_cost))
            if val <= .001 * eq:
                return
        if track is not None and 'management_attempts' in track:
            track['management_attempts'].append(dict(day=str(dates[d]), code=str(px['codes'][q.j]),
                entry=str(dates[q.d0]), action='signal_add' if signal else 'R_add',
                desired=float((rules.add_frac if frac is None else frac)*q.size0*price),
                allowed=float(max(0., val)), equity=float(eq), gross_room=float(room),
                position_room=float(cap*eq-q.size*price),
                filled=bool(fixed_shares is not None or val > .001*eq)))
        if signal:
            q.sig_adds += 1
        else:
            q.adds += 1
        if fixed_shares is None and val <= .001 * eq:
            if signal and rules.probe_hard_mult:
                q.sig_adds -= 1
            return
        raised = stop_after_add(q, price, val, d, signal, early, stop_price)
        if early and not preopen and (price - raised) * q.side <= 0:
            # the open already trades at or through the stop this add would set: no add, the position keeps its
            # own stop (which the open's gap check has already applied)
            if signal and rules.probe_hard_mult:
                q.sig_adds -= 1
            return
        if execution_audit is not None:
            execution_audit.record(str(px['codes'][q.j]), 'add', d, 'open' if early else 'close',
                                   'close', known_day=q.add_signal_day if early else d)
        flow = -val * (1 + rules.buy_cost)
        cash += flow
        q.cash += flow
        q.avg = ((q.avg or q.fill) * q.size + val) / (q.size + val / price)
        q.size += val / price
        q.invested += val
        if q.side > 0:
            recent_longs[q.j] = int(session[d])
        if rules.persistent_watch and q.j in lifecycle_recent:
            lifecycle_recent[q.j] = d
        if audit:
            q.executions.append(dict(time=str(dates[d]), action='add', price=float(price), shares=float(val / price)))
        record_fill('add', q.j, price, d, early, add_gross)
        record_phase('add', q, d, price, val / price,
                     'close' if not early else 'open' if price == o[d, q.j] else 'intraday')
        q.stop = raised
        if rules.probe_hard_mult or rules.proof_risk:
            if not q.confirmed:
                q.confirmed, q.confirmed_day = True, d
            if audit:
                q.executions[-1].update(stop=float(q.stop), risk_budget=q.risk_budget,
                                       risk_at_stop=float(-(q.cash + q.size*q.stop*(1-rules.sell_cost))))
        return True

    def stop_after_add(q, price, val, d, signal, early, stop_price):
        """The position's stop once val more is bought at price (computed before the add is booked)."""
        avg = ((q.avg or q.fill) * q.size + val) / (q.size + val / price)
        stop = q.stop
        if stop_price is not None:
            stop = max(stop, stop_price)
        elif not signal:
            stop = max(stop, avg if rules.add_stop == 'cost' else q.fill)
        elif rules.add_signal_stop == 'fill':
            stop = max(stop, q.fill)
        elif rules.add_signal_stop == 'low':
            known = q.add_signal_day if early and q.add_signal_day >= 0 else d     # never the open's own bar
            if np.isfinite(l[known, q.j]):
                stop = max(stop, l[known, q.j])
        if rules.added_risk_1r and q.side > 0:
            stop = max(stop, risk_limited_stop(q.cash - val * (1 + rules.buy_cost), q.size + val / price,
                                               q.size0 * abs(q.fill-q.stop0), rules.sell_cost))
        return stop

    def try_proof(q, d):
        policy = q.management if rules.joint_search else rules
        price = float(c[d, q.j]) if rules.proof_stop else c[d, q.j]
        first = not q.confirmed
        if session[d] <= session[q.d0] or not np.isfinite(price):
            return
        if rules.joint_search:
            completed = q.proof_adds + int(q.confirmed)
            width = abs(q.fill-q.stop0)
            span = h[d, q.j]-l[d, q.j]
            location = (price-l[d, q.j])/span if span > 0 else 0.
            if (completed >= policy.joint_add_steps or d == q.confirmed_day or
                    session[d]-session[q.d0] < policy.joint_confirm_days or price <= q.fill or
                    price < q.fill+(policy.joint_confirm_r+completed*policy.joint_add_spacing_r)*width or
                    location < policy.joint_confirm_position):
                return
        if rules.joint_search:
            shares = 0.0  # the staged equity target below supplies the requested shares
        elif first:
            if price <= q.fill or (proof_confirm is not None and not proof_confirm[d, q.j]):
                return
            shares = (rules.proof_target_mult or 2) * q.k2_size - q.size
        else:
            if d == q.confirmed_day or q.proof_adds >= rules.proof_add_max:
                return
            if proof_add is not None:
                if not proof_add[d, q.j]:
                    return
            elif rules.proof_stop and q.management.add_levels:
                levels = q.management.add_levels
                if q.adds >= len(levels) or price < q.fill + levels[q.adds] * abs(q.fill-q.stop0):
                    return
                q.adds += 1
            elif proof_add is None or not proof_add[d, q.j]:
                return
            shares = q.k2_size
        eq = cash + value(d)
        if policy.winner_target_weight:
            if q.cash + q.size * price * (1-rules.sell_cost) <= 0:
                return
            shares = policy.winner_target_weight * eq / price - q.size
            if rules.joint_search:
                step = q.proof_adds + int(q.confirmed) + 1
                target = q.admission_weight + (policy.winner_target_weight-q.admission_weight) * step/policy.joint_add_steps
                shares = (notional_room(target, eq, q.size * price, rules.buy_cost) / price
                          if trial_weight else target * eq / price - q.size)
        add_gross = rules.max_gross
        if budget is not None:
            add_gross = min(add_gross, budget.add_gross)
        if (rules.winner_only_leverage or rules.winner_margin) and q.cash + q.size * price * (1-rules.sell_cost) <= 0:
            add_gross = min(1., add_gross)
        shares = min(shares, (q.management.max_position * eq - q.size * price) /
                     (price * (1 + q.management.max_position * rules.buy_cost)),
                     (add_gross * eq - gross(d)) / (price * (1 + add_gross * rules.buy_cost)))
        status, stop = 'budget_rejected', None
        if shares * price > .001 * eq:
            if daily_long:
                stop = q.stop
                if stop < price:
                    shares = min(shares, risk_limited_shares(q.cash, q.size, price, stop,
                                                           q.risk_budget, rules.buy_cost, rules.sell_cost))
            elif policy.winner_target_weight:
                after_cash = q.cash - shares * price * (1+rules.buy_cost)
                stop = max(q.stop0,q.stop,risk_limited_stop(after_cash,q.size+shares,
                                                          q.risk_budget,rules.sell_cost))
            elif rules.proof_stop and not (first and rules.proof_stop == 'budget'):
                floor = q.fill if first and rules.proof_stop in ('fill', 'stop0') else l[d, q.j]
                sizing_stop = float(max(q.stop0, q.stop, floor))
                stop = float(max(q.stop0, q.stop)) if first and rules.proof_stop == 'stop0' else sizing_stop
                if sizing_stop < price:
                    shares = min(shares, risk_limited_shares(q.cash, q.size, price, sizing_stop,
                                                           q.risk_budget, rules.buy_cost, rules.sell_cost))
                elif first and rules.proof_stop == 'stop0':
                    shares = 0.
            else:
                after_cash = q.cash - shares * price * (1 + rules.buy_cost)
                stop = max(q.stop0, q.stop, risk_limited_stop(after_cash, q.size + shares,
                                                            q.risk_budget, rules.sell_cost))
            status = 'risk_rejected'
            if stop < price and shares * price > .001 * eq:
                filled = add_pos(q, price, d, signal=True, fixed_shares=shares, stop_price=stop)
                if filled or not trial_weight:
                    if not first:
                        q.proof_adds += 1
                        if audit:
                            q.executions[-1]['phase'] = 'pyramid'
                    status = 'filled'
        if track is not None:
            track.setdefault('proof_orders', []).append(dict(code=str(px['codes'][q.j]),
                entry=str(dates[q.d0]), day=str(dates[d]), phase='confirm' if first else 'pyramid',
                status=status, shares=float(max(0, shares)), stop=float(stop) if stop is not None else None))

    def switch_proof_trail(q, d):
        if (q.management if joint_policy is not None else rules).winner_ema_stop == 'e21' and q.side > 0 and q.confirmed:
            q.winner_wide |= (q.proof_adds >= 1 or c[d, q.j] >= q.fill + 5 * abs(q.fill - q.stop0))
        if not rules.proof_trail or not q.confirmed or q.proof_trail_day >= 0:
            return
        if rules.proof_trail_adds or rules.proof_trail_r:
            added = rules.proof_trail_adds > 0 and q.proof_adds >= rules.proof_trail_adds
            profit = rules.proof_trail_r > 0 and c[d, q.j] >= q.fill + rules.proof_trail_r * abs(q.fill-q.stop0)
            if not (added or profit):
                return
        q.management = replace(q.management, trail=rules.proof_trail, stop_ema_only=False,
                               stop_ema_buffer=-1., trail_strict=True)
        q.armed, q.proof_trail_day = True, d

    def add_event(q, d, status, opening=None):
        if track is not None:
            track.setdefault('add_orders', []).append(dict(code=str(px['codes'][q.j]), kind=q.kind,
                entry_day=str(dates[q.d0]),
                signal_day=str(dates[q.add_signal_day]), day=str(dates[d]), status=status,
                level=float(q.add_pending), opening=float(opening) if opening is not None and np.isfinite(opening) else None))

    def fill_daily_proofs(d):
        for q, signal_day, ema_floor, frozen_stop in sorted(
                daily_proofs, key=lambda e: (e[0].d0, str(px['codes'][e[0].j]))):
            price = float(o[d, q.j])
            stage = q.sig_adds+1
            plan = None
            detail = {} if capital_trace is not None else None
            if pos.get(q.j) is not q or q.trail_pending:
                status = 'position_exit'
            elif margin_pending is not None:
                status = 'margin_call_pending'
            elif not np.isfinite(price) or price <= 0:
                status = 'missing_open'
            else:
                equity = cash + sum(p.side*p.size*at_open(p.j, d) for p in pos.values())
                status, plan = daily_proof_plan(q, price, equity, gross_open(d), ema_floor, rules,
                                               daily_proof, frozen_stop, trace=detail)
            if track is not None:
                attempt = dict(code=str(px['codes'][q.j]), entry=str(dates[q.d0]),
                               proof_day=str(dates[signal_day]), day=str(dates[d]), stage=stage, status=status)
                if frozen_stop is not None:
                    attempt['stop'] = frozen_stop
                if detail is not None:
                    attempt.update(detail, price=price if np.isfinite(price) else None,
                                   amount=plan['shares'] * price if plan is not None else 0.)
                track.setdefault('daily_proofs', []).append(attempt)
            if plan is None:
                continue
            q.add_signal_day = signal_day
            if not add_pos(q, price, d, signal=True, early=True, fixed_shares=plan['shares'], stop_price=plan['stop']):
                raise AssertionError('Sizing and booking disagree on daily proof add')
            if daily_structure_before_ema21 and not q.daily_exit_ema21:
                q.daily_exit_stop = max(q.stop0, float(l[d-1, q.j]))
            if not q.confirmed:
                q.confirmed, q.confirmed_day = True, d
            q.proof_adds = stage-1
            if audit:
                event = q.executions[-1]
                event.update({k: float(v) for k, v in plan.items() if k != 'shares'})
                equity_after = plan['equity_before'] - event['shares']*price*rules.buy_cost
                event.update(proof_day=str(dates[signal_day]), stage=stage, ema_floor=ema_floor,
                             equity_after=float(equity_after), weight_after=float(q.size*price/equity_after),
                             gross_after=float(gross_open(d)/equity_after),
                             risk_budget=None if daily_proof.risk_fraction is None else
                             float(daily_proof.risk_fraction * equity_after),
                             risk_at_stop=float(-(q.cash + q.size*q.stop*(1-rules.sell_cost))))
        daily_proofs.clear()

    def try_adds(q, d):
        j = q.j
        cancel = rules.exit_signal_cancel_add and sig_exit is not None and sig_exit[d, j]
        if q.side < 0 or cancel:
            return
        if daily_tolerance is not None:
            return
        if daily_proof:
            proof_ema = daily_proof.second_stage_ema if q.sig_adds == 1 else 'e9'
            stage = q.sig_adds + 1
            levels = daily_proof.r_multiples
            multiple = levels[q.sig_adds] if q.sig_adds < len(levels) else stage
            threshold = q.fill + multiple*(q.fill-q.stop0)
            if stage > len(daily_proof.targets):
                status = 'stages_complete'
            elif not c[d, j] >= threshold:
                status = 'confirmation_r'
            elif not c[d, j] > ema[proof_ema][d, j]:
                status = 'confirmation_ema'
            else:
                atr = daily_atr(h, l, c, d, j)
                status = 'missing_atr'
                if np.isfinite(atr):
                    ema_floor = float(ema['e9'][d, j] - .5*atr)
                    frozen_stop = float(max(q.stop, q.avg or q.fill, ema_floor)) if daily_proof.freeze_stop else None
                    daily_proofs.append((q, d, ema_floor, frozen_stop))
                    status = 'queued'
            if capital_trace is not None:
                capital_trace.append(dict(code=str(px['codes'][j]), entry=str(dates[q.d0]),
                    day=str(dates[d]), stage=stage, status=status, threshold=float(threshold),
                    close=float(c[d, j]), ema=float(ema[proof_ema][d, j])))
            return
        if rules.probe_hard_mult or rules.proof_risk:
            if (sig_exit is not None and sig_exit[d, j]) or \
                    (rules.nft_days and session[d]-session[q.d0] == rules.nft_days and c[d, j] < q.fill) or \
                    (rules.max_days and session[d]-session[q.d0] >= rules.max_days):
                return
            if rules.proof_risk:
                try_proof(q, d)
                return
        levels = q.management.add_levels or ((q.management.add_r,) if q.management.add_r else ())
        if q.adds < len(levels) and (add_filter is None or add_filter[d, j]) \
                and c[d, j] >= q.fill + levels[q.adds] * abs(q.fill - q.stop0):
            if rules.add_next_open:
                q.add_pending = float(q.fill + levels[q.adds] * abs(q.fill - q.stop0))
                q.add_signal_day = d
                add_event(q, d, 'confirmed')
            else:
                add_pos(q, c[d, j], d)
        if sig_add is not None and sig_add[d, j] and session[d] > session[q.d0] \
                and (not rules.add_signal_max or q.sig_adds < rules.add_signal_max) \
                and (not rules.add_signal_profit or c[d, j] > q.fill):
            add_pos(q, c[d, j], d, rules.add_signal_frac or rules.add_frac, signal=True)

    def cover_targets(q, d, reach):
        """A short's target lines the day reaches (reach = the open on a stop day, else the low), in order."""
        j = q.j
        while q.targets < len(targets) and j in pos and d > 0:
            lv = targets[q.targets][d - 1, j]
            if not (np.isfinite(lv) and lv < q.fill and reach <= lv):
                break
            last_ = q.targets == len(targets) - 1 or not rules.short_target_frac
            close_part(q, q.size if last_ else rules.short_target_frac * q.size0, min(o[d, j], lv), d, 'target',
                       'open' if o[d, j] <= lv else 'intraday', 'prior_close')
            q.targets = len(targets) if last_ else q.targets + 1


    def swap(tagged, d):
        """The placebo: every (intraday, entry) for a random name of its kind's pool, with its stop distance and
        fill time."""
        out = []
        for early_, e in tagged:
            pr, j, side, fill, stop, kind = e[:6]
            base = kind_pools.get(kind, pool)
            ok = base[d] & np.isfinite(c[d])
            if early_:
                ok = ok & np.isfinite(o[d])
            cand = np.flatnonzero(ok)
            if not len(cand):
                continue
            k = int(placebo.choice(cand))
            pct = abs(fill - stop) / fill
            kind_ = kind if kind in management or kind in rules.max_open_by_kind \
                or kind in rules.max_new_by_kind else 'placebo'
            if early_:                              # bought / sold at its open: stopped that day if reached
                f = float(o[d, k])
                st = f * (1 - side * pct)
                hit = (l[d, k] <= st) if side > 0 else (h[d, k] >= st)
                out.append((True, (pr, k, side, f, st, kind_, st if hit else None) + tuple(e[7:10])))
                if id(e) in reserved_today:         # what was reserved for the order buys its random name
                    reserved_today[id(out[-1][1])] = reserved_today[id(e)]
            else:
                out.append((False, (pr, k, side, c[d, k], c[d, k] * (1 - side * pct), kind_, None) + tuple(e[7:10])))
        return out

    recent_longs = {}
    lifecycle_picks = px.get('lifecycle_nominations', {})
    lifecycle_recent = {j: day for day in sorted(lifecycle_picks) if day < d0
                        for j in lifecycle_picks[day]} if rules.persistent_watch else {}
    preplanned = None
    gap_moc_exits = []

    def take(lst, d, eq_now, early, previous_close=False, held_stops=None):
        """Open the day's entries of one fill time, in priority order, under the day's caps.  held_stops: collect
        this batch's entry-day stops there instead of filling them, so a later batch of the same day cannot spend
        what a stop of unknown time frees."""
        nonlocal new_all, year_new, new_longs, tol_week_new, defensive_new_longs
        day_stops = []
        day_groups = groups[d] if groups is not None else {}
        group_sizes = Counter(day_groups[e[1]] for e in lst if e[2] > 0 and e[1] in day_groups
                              and e[1] not in pos and not entry_block(e[1], e[2], d, day_groups[e[1]]))
        group_fills = Counter()
        rank = px.get('entry_rank')
        limited = False
        if rank is not None:
            incoming = {e[1] for e in lst if e[2] > 0 and e[1] not in pos}
            daily = {e[1] for e in lst if e[2] > 0 and e[1] not in pos and e[5] not in rules.max_new_by_kind}
            limited = (rules.max_new_long > 0 and len(daily) > max(0, rules.max_new_long-new_longs))
            limited |= limits.max_open > 0 and len(incoming) > max(0, limits.max_open-len(pos))
        if rank is not None and limited:
            def order_key(e):
                row = d - int(previous_close or early)     # a close's rank cannot order fills before it
                value = rank[row, e[1]] if e[2] > 0 and row >= 0 else np.nan
                key = (e[2] < 0, not np.isfinite(value), float(value) if np.isfinite(value) else 0., e[0])
                return ((e[0][0], *key) if rules.persistent_watch or rules.historical_roster else key)
            ordered = sorted(lst, key=order_key)
        else:
            ordered = sorted(lst, key=lambda x: x[0])
        if rules.fresh_ignition_order and not early:
            def ignition(e):
                if d == 0:
                    return -np.inf
                j = e[1]
                values = (c[d, j], c[d-1, j], ema['e21'][d-1, j], ema['adr'][d, j], ema['adr'][d-1, j])
                if not np.isfinite(values).all() or min(values) <= 0:
                    return -np.inf
                return ((float(c[d, j])/float(c[d-1, j])-1)*100/float(ema['adr'][d, j])
                        - (float(c[d-1, j])/float(ema['e21'][d-1, j])-1)*100/float(ema['adr'][d-1, j]))
            longs = iter(sorted((e for e in ordered if e[2] > 0), key=ignition, reverse=True))
            ordered = [next(longs) if e[2] > 0 else e for e in ordered]
        top_long = next((e for e in ordered if e[2] > 0 and e[1] not in pos), None)
        pool_kinds = ('persistent_close_pdh', 'roster_close_pdh')
        pool_breadth = len({e[1] for e in lst if e[2] > 0 and e[5] in pool_kinds})
        for e in ordered:
            pr, j, side, fill, stop, kind = e[:6]
            daily_open = daily_long == 'ema' and kind in DAILY_LONG_OPEN_KINDS
            phase = fill_phase(kind, fill, d, j, early)
            if execution_audit is not None and not rotate_opt:
                execution_audit.entry(str(px['codes'][j]), d, phase, previous_close=previous_close or daily_open,
                                      known_day=confirmed_on.get(id(e)) if previous_close else None)
            group = day_groups.get(j) if side > 0 else None
            attempt = None
            if track is not None and 'entry_attempts' in track:
                attempt = dict(day=str(dates[d]), code=str(px['codes'][j]), kind=kind,
                    positions=len(pos), held=[dict(code=str(px['codes'][q.j]), kind=q.kind,
                    entry=str(dates[q.d0]), confirmed=q.confirmed) for q in pos.values()]
                    if not track.get('compact_attempts') else [],
                    new_longs=new_longs, new_all=new_all, same_code=j in pos,
                    priority=pr, reason='pending')
                track['entry_attempts'].append(attempt)
                if capital_trace is not None:
                    eq, exposure = trial_marks(d, early)
                    attempt.update(phase=phase,
                                   price=float(fill), stop=float(stop), side=side, equity=float(eq),
                                   gross=float(exposure), width=e[7] if len(e) > 7 else None,
                                   weight_cap=e[8] if len(e) > 8 else None)
            if side > 0 and kind in pool_kinds and rules.pool_breadth_min and pool_breadth < rules.pool_breadth_min:
                if attempt is not None:
                    attempt['reason'] = 'pool_breadth'
                continue
            if kind in ('focus_pullback', 'nominated_pullback', 'persistent_close_pdh', 'roster_close_pdh') and j in pos:
                if attempt is not None:
                    attempt['reason'] = 'same_code'
                continue
            if kind in ('persistent_close_pdh', 'roster_close_pdh') and rules.max_open > 0 \
                    and (rules.reserve_native_slot or rules.historical_roster) and len(pos) >= rules.max_open-1:
                if attempt is not None:
                    attempt['reason'] = 'native_reserve'
                continue
            blocked = entry_block(j, side, d, group)
            if group is not None and group_fills[group] >= 3:
                blocked = 'group_limit'
            if blocked:
                if attempt is not None:
                    attempt['reason'] = blocked
                continue
            if month_blocked:
                if attempt is not None:
                    attempt['reason'] = 'month'
                if rules.focus_pullback or rules.nominated_pullback or rotate_opt or release_opt or (
                        account is not None and account.resting == 'overbook'):
                    continue
                break
            if side > 0 and ((rules.block_double_weak and scale is not None and scale[d] <= .25)
                             or (trial_braked and rules.trial_feedback == 'limit' and defensive_new_longs >= 1)):
                if attempt is not None:
                    attempt['reason'] = 'risk_defense'
                continue
            own = side > 0 and kind in rules.max_new_by_kind
            if budget is not None and (budget.max_new_all == 0 or budget.entry_gross <= 0):
                reason = 'exposure'
            else:
                reason = allocation.daily_reason(limits, side, kind, new_by_kind, new_longs, new_all, year_new)
            if reason:
                if attempt is not None:
                    attempt['reason'] = reason
                continue
            fixed = preplanned['entries'].get((kind, j)) if preopen and early else None
            if preopen and early:
                if fixed is None:
                    continue
                rec = preplanned['entry_trace'][(kind, j)]
                if margin_pending is not None:
                    rec['execution'] = 'margin_call_pending'
                    continue
                if not np.isfinite(fill) or fill <= 0:
                    rec['execution'] = 'missing_open'
                    continue
                rec['opening'] = float(fill)
                pct = fill_stop_pct.get(kind)
                if np.float32(fill) == np.float32(fixed['limit']) or (
                        pct is None and np.float32(fill) == np.float32(stop)):
                    rec['execution'] = 'precision_unknown'
                    continue
                if fill > fixed['limit']:
                    rec['execution'] = 'limit_expired'
                    continue
                if pct is not None:
                    if not np.isfinite(l[d, j]) or l[d, j] <= 0:
                        raise ValueError('a filled opening has no valid same-day low')
                    stop = float(fill * (1 - pct))
                    unknown = np.float32(l[d, j]) == np.float32(stop)
                    touched = preopen_fill_stop_hit if unknown else l[d, j] <= stop
                    rec.update(fill_stop=float(stop), stop_precision_unknown=bool(unknown))
                    e = tuple(e[:4]) + (stop, kind, stop if touched else None) + tuple(e[7:])
                else:
                    if len(e) > 11 and not e[11] and not (preopen_gap_moc and fill < stop):
                        raise ValueError('a filled opening has no valid same-day low')
                    if fill < stop and (len(e) < 7 or e[6] is None):
                        raise ValueError('gap-through entry requires an observed stress exit')
                    if preopen_gap_moc and fill < stop and (not np.isfinite(c[d, j]) or c[d, j] <= 0 or
                                                             e[6] != c[d, j]):
                        raise ValueError('a gap market-on-close exit needs the valid same-day close')
            had = j in pos
            if len(e) > 6 and e[6] is not None and not early and not conservative_close_day0:
                raise ValueError('same-day stop requires a declared or identifiable intraday entry')
            if entry_close_stops and side > 0 and len(e) > 6 and e[6] is not None:
                raise ValueError('entry close stops must not carry a precomputed day-zero exit')
            replacement = None
            if rotate_opt and side > 0 and rotate_opt['mode'] in ('close', 'open_gap') and rotation_allowed(d, j) and (
                    (rotate_opt['mode'] == 'close' and not early)
                    or (rotate_opt['mode'] == 'open_gap' and phase == 'open')) and rotation_needed(d, early):
                q = rotation_pick(d, d if not early else d - 1, j)
                price = (c[d, q.j] if not early else o[d, q.j]) if q is not None else np.nan
                if q is not None and np.isfinite(price) and price > 0:
                    replacement = q, float(price)
            if joint_policy is None and (rules.rotate_below or rules.rotate_rmax_r) and side > 0 and not early and j not in pos and (rotation_days is None or rotation_days[d]):
                short_room = rules.max_gross * eq_now - gross(d) < .05 * eq_now
                if short_room or (allocation.slots_full(rules.max_open, pos, d, px.get('allocation_max_open'))):
                    if rules.rotate_rmax_r:
                        eligible = [q for q in pos.values() if q.side > 0
                                    and d - q.d0 >= max(1, rules.rotate_min_days)
                                    and q.fill > q.stop0 and np.isfinite(c[d, q.j])
                                    and (float(np.nanmax(c[q.d0:d+1, q.j])) - q.fill) /
                                        (q.fill - q.stop0) < rules.rotate_rmax_r]
                        if rules.rotate_losers_only:
                            eligible = [q for q in eligible if c[d, q.j] < (q.avg or q.fill)]
                        q = min(eligible, key=lambda q: ((float(c[d, q.j]) - q.fill) /
                                                         (q.fill - q.stop0), q.d0,
                                                         str(px['codes'][q.j]))) if eligible else None
                    else:
                        candidates = ({j: q for j, q in pos.items() if c[d, j] < (q.avg or q.fill)}
                                      if rules.rotate_losers_only else pos)
                        q = allocation.rotation_victim(rules, candidates, c, d)
                    if q is not None:
                        close_part(q, q.size, float(c[d, q.j]), d, 'rotate')
            mult = e[9] if len(e) > 9 else None
            if group is not None:
                mult = (mult if mult is not None else 1.)/min(3, max(1, group_sizes[group]))
            admission_equity = cash+value(d) if daily_tolerance is not None and side > 0 else eq_now
            opened = open_pos(j, side, fill, stop, kind, d, admission_equity, e[7] if len(e) > 7 else None,
                              e[8] if len(e) > 8 else None, mult,
                              e[10] if len(e) > 10 else None, early=early, fixed=fixed, priority=pr,
                              allow_yield=rules.yield_mature_winner and e is top_long,
                              capital=attempt if capital_trace is not None else None,
                              reserved=reserved_today.get(id(e)), replacement=replacement,
                              reason=attempt if allocator_on else None)
            if opened and rotate_opt and execution_audit is not None:
                execution_audit.entry(str(px['codes'][j]), d, phase, previous_close=previous_close or daily_open,
                                      known_day=confirmed_on.get(id(e)) if previous_close else None)
            if attempt is not None and attempt['reason'] == 'pending':
                attempt['reason'] = ('filled' if opened else 'same_code' if had else
                    'no_rebuy_day' if rules.no_rebuy_day and j in sold_today else
                    'max_open' if allocation.slots_full(limits.max_open, pos, d, px.get('allocation_max_open')) else
                    'max_open_kind' if kind in rules.max_open_by_kind and
                    sum(q.kind == kind for q in pos.values()) >= rules.max_open_by_kind[kind] else 'risk_or_gross')
            if preopen and early:
                if not opened:
                    raise AssertionError('a reserved valid opening was unexpectedly rejected')
                opening_equity = cash + sum(q.side * q.size * at_open(q.j, d) for q in pos.values())
                rec.update(execution=('gap_moc' if preopen_gap_moc else 'gap_stress') if fill < stop else 'filled',
                           opening=float(fill),
                           cash_after=float(cash), positions_after=len(pos),
                           gross_after=float(gross_open(d) / opening_equity) if opening_equity > 0 else None)
            if opened:
                if rules.persistent_watch and j in lifecycle_recent:
                    lifecycle_recent[j] = d
                if side > 0:
                    recent_longs[j] = int(session[d])
                new_all += 1
                year_new += 1
                if daily_tolerance is not None and side > 0:
                    tol_week_new += 1
                    stopped = tol_stops.get(j)
                    if stopped is not None and 0 < session[d]-session[stopped] <= 10:
                        history = tol_retries.setdefault(j, deque())
                        while history and session[d]-session[history[0]] >= 10:
                            history.popleft()
                        history.append(d)
                if familiar is not None:
                    familiar_names.add(j)
                if side > 0 and rules.entry_episode_max:
                    episode = int(episodes[d, j])
                    old_episode, count = episode_counts.get(j, (None, 0))
                    episode_counts[j] = (episode, count+1 if old_episode == episode else 1)
                if group is not None:
                    group_fills[group] += 1
                if track is not None and (familiar is not None or episodes is not None or
                                           groups is not None or rules.equity_state_days):
                    track.setdefault('habit_entries', []).append(dict(day=str(dates[d]), code=str(px['codes'][j]),
                        group=group, side=side, equity=float(eq_now), shares=float(pos[j].size0),
                        notional_fraction=float(pos[j].size0*fill/eq_now),
                        stop_risk_fraction=float(pos[j].size0*abs(fill-stop)/eq_now),
                        state_risk=state_risk if rules.equity_state_days else None,
                        episode=int(episodes[d, j]) if side > 0 and episodes is not None else None))
            if opened and side > 0:
                defensive_new_longs += 1
            if opened and own:
                new_by_kind[kind] = new_by_kind.get(kind, 0) + 1
            elif opened and side > 0:
                new_longs += 1
            if kind == DAILY_TIMED_SHORT and opened and h[d, j] >= stop:
                day_stops.append((j, stop))
            elif daily_open and kind in DAILY_EP_OPEN_KINDS and opened and l[d, j] <= stop:
                day_stops.append((j, stop))
            elif len(e) > 6 and e[6] is not None and j in pos and not had:
                if preopen_gap_moc and fixed is not None and fill < stop:
                    gap_moc_exits.append((j, e[6]))
                else:
                    day_stops.append((j, e[6]))
            elif opened and early and entry_day_stop and not own_day0(side) \
                    and ((l[d, j] if side > 0 else h[d, j]) - stop) * side <= 0:
                day_stops.append((j, stop))
        if held_stops is not None:
            held_stops.extend(day_stops)
        else:
            stop_entry_day(day_stops, d)

    def stop_entry_day(day_stops, d):
        for j, price in day_stops:
            q = pos[j]
            if q.kind != DAILY_TIMED_SHORT:
                price = slipped(q, price, d)
            close_part(q, q.size, price, d, 'stop_day0', 'close' if q.entry_phase == 'close' else 'intraday', q.entry_phase)

    month_open, month_losses, month_cap, month_blocked = 1.0, 0, rules.month_loss_cap, False
    if rules.month_cap_basis not in ('equity', 'opened'):
        raise ValueError('month_cap_basis')

    def month_pnl(d):
        """Profit of the trades opened this month, marked at the previous close."""
        return sum(q.cash + (q.side * q.size * last(q.j, d - 1) if q.size > 0 else 0.0) for q in month_trades)

    def tolerance_manage(q, d):
        nonlocal tol_braked
        j, price = q.j, float(c[d, q.j])
        if not np.isfinite(price):
            return
        R = q.fill-q.stop0
        if daily_tolerance['distribution'][d, j]:
            close_part(q, q.size, price, d, 'distribution')
            return
        if price < q.stop:
            close_part(q, q.size, price, d, 'close_stop')
            return
        if q.sig_trimmed and price < ema['e9'][d, j]:
            close_part(q, q.size, price, d, 'trail')
            return
        proof = price >= q.fill+R or price > q.high_since_entry
        if daily_tolerance['probe'] and q.adds < 2 and proof:
            eq = cash+value(d)
            amount = min((q.cap*eq-q.size*price)/(1+q.cap*rules.buy_cost),
                         (rules.max_gross*eq-gross(d))/(1+rules.max_gross*rules.buy_cost))
            filled = amount > .001*eq and add_pos(q, price, d, fixed_shares=amount/price,
                                                 stop_price=max(q.stop, q.fill))
            if filled:
                if not q.confirmed:
                    q.confirmed, q.confirmed_day = True, d
                tol_braked = False
            if track is not None:
                track.setdefault('tolerance_adds', []).append(dict(day=str(dates[d]), code=str(px['codes'][j]),
                    entry=str(dates[q.d0]), filled=bool(filled), amount=float(max(0., amount)),
                    cap=q.cap, equity=float(eq), proof_R=price >= q.fill+R,
                    proof_high=price > q.high_since_entry, stop=float(q.stop)))
        if not q.sig_trimmed and (price >= q.fill+3*R or daily_tolerance['stretch'][d, j]):
            q.sig_trimmed = 1
            close_part(q, .15*q.size, price, d, 'signal_trim')
        q.high_since_entry = max(q.high_since_entry, float(h[d, j]))

    def report_next_session():
        """track: what stands for the session after the last one, read from bars through the last one alone."""
        nonlocal session
        last_day, following = d1 - 1, d1
        nav = float(curve[-1])
        ahead = session_budget(following, trades) if envelope is not None else None
        if ahead is not None and 'budgets' in track:
            track['budgets'].append(dict(asdict(ahead), day=''))
        seen = session
        session = np.append(seen[:d1], seen[last_day] + 1) if d1 == len(seen) else seen
        if resting is not None and 'pending_orders' in track:
            if following < len(resting):
                limits_ = session_limits(ahead)
                booked_ = reserve(following, ahead, limits_, nav, gross(last_day))
                if rotate_opt and rotate_opt['mode'] == 'next_open':
                    victim_, order_, booked_ = next_open_rotation(following, booked_, ahead, limits_, nav)
                    if victim_ is not None:
                        track['pending_rotation'] = dict(code=str(px['codes'][victim_.j]),
                            incoming=str(px['codes'][order_.j]), action=rotate_opt['action'], at='next_open')
            else:
                booked_ = []
            for order, amount in booked_:
                track['pending_orders'].append(dict(
                    code=str(px['codes'][order.j]), side=order.side, setup=order.kind, type='stop',
                    price=float(order.trigger), stop=float(order.stop), status='reserved', amount=float(amount),
                    weight_max=float(amount / nav) if nav > 0 else None))
        if 'positions' not in track:
            session = seen
            return
        session = np.append(seen[:d1], seen[last_day] + 1)          # live_stop reads the holding's age
        for q in pos.values():
            stop = live_stop(q, following)
            policy = q.management if joint_policy is not None else rules
            if q.side > 0 and q.confirmed and policy.winner_ema_stop:
                line = 'e21' if policy.winner_ema_stop == 'e21' and q.winner_wide else 'e9'
                level = ema[line][last_day, q.j] * .99
                if np.isfinite(level):
                    stop = max(stop, level)
            exits = []
            if q.trail_pending or q.climax_pending:
                exits.append(dict(why='climax' if q.climax_pending else 'time' if q.time_pending else 'trail',
                                  fraction=1., at='next_open'))
            for p, size, why, _ in closing_sales:
                if p is q:
                    exits.append(dict(why=why, fraction=float(min(1., size / q.size)), at='next_open'))
            if q.short_trim_pending:
                exits.append(dict(why='day_trim', at='next_open',
                                  fraction=float(min(1., rules.short_trim_day_frac * q.size0 / q.size))))
            if q.kind == DAILY_TIMED_SHORT:
                exits.append(dict(why='short_time_open', at='next_open',
                                  fraction=1. if session[following] - session[q.d0] >= 2 else .5))
            hold = rules.max_days if q.side > 0 else (rules.short_max_days or rules.max_days)
            if hold and not rules.max_days_next_open and session[following] - session[q.d0] >= hold:
                exits.append(dict(why='time', fraction=1., at='close'))
            track['positions'].append(dict(
                code=str(px['codes'][q.j]), entry=str(dates[q.d0]),
                stop_in_force=float(stop) if np.isfinite(stop) else None,
                close_stop=float(q.stop) if close_window(q, following) else None, exit_pending=exits,
                close_line=(account.close_trail_wide if q.wide_trail else account.close_trail) if account else '',
                add_pending=bool(q.add_pending is not None or any(a[0] is q for a in proof_queue)
                                 or any(a[0] is q for a in closing_adds) or any(a[0] is q for a in daily_proofs)),
                confirmed=bool(q.confirmed or q.proven)))
        session = seen

    proof_queue = []
    budget, limits, reserved_today = None, rules, {}
    day_names = [str(x) for x in dates[d0:d1]] if defence is not None else []
    curve_peak = 1.0
    for d in range(d0, d1):
        if joint_policy is not None:
            rules = joint_policy(d, None, None)
            for q in pos.values():
                q.management = joint_policy(d, q.j, q.kind)
            limits = rules
        if rules.persistent_watch:
            lifecycle_recent.update({j: d-1 for j in lifecycle_picks.get(d-1, ())})
        focus_recent = dict(recent_longs) if rules.focus_pullback else {}
        if daily_tolerance is not None:
            week = date.fromisoformat(str(dates[d])).isocalendar()[:2]
            if week != tol_week:
                tol_week, tol_week_new = week, 0
        gap_moc_exits = []
        equity = cash + value(d - 1) if d > d0 else 1.0
        if envelope is not None:
            budget = session_budget(d, trades)
            limits = session_limits(budget)
            if track is not None and 'budgets' in track:
                track['budgets'].append(dict(asdict(budget), day=str(dates[d])))
        resting_fills, reserved_today = [], {}
        if resting is not None:         # before the open's exits and interest: the account of the night before
            allocation_trace = {} if track is not None and 'allocation_orders' in track and (
                account.overbook != 1 or account.top_k or release_opt or rotate_opt) else None
            previous_gross = gross(d - 1) if d > d0 else 0.
            booked = reserve(d, budget, limits, equity, previous_gross, trace=allocation_trace)
            booked_normal = booked
            trace_normal = allocation_trace.copy() if allocation_trace is not None else None
            planned_rotation = None
            if rotate_opt and rotate_opt['mode'] == 'next_open' and d > d0 and rotation_allowed(d, -1):
                victim_, order_, booked = next_open_rotation(d, booked, budget, limits, equity, allocation_trace)
                planned_rotation = None if victim_ is None else (victim_, order_)
            base_reservations = set()
            if allocation_trace is not None and account.overbook != 1:
                base_reservations = {(order.j, order.kind) for order, _ in reserve(
                    d, budget, limits, equity, previous_gross, exclude=victim_ if planned_rotation else None,
                    multiplier=1.)}
        if rules.month_loss_cap > 0:
            if d > d0 and str(dates[d])[:7] != str(dates[d - 1])[:7]:     # a new month opens at the previous close
                lost = month_pnl(d) < 0 if rules.month_cap_basis == 'opened' else equity < month_open
                month_losses = month_losses + 1 if lost else 0
                month_trades.clear()
                ladder = rules.month_cap_ladder
                month_cap = ladder[min(month_losses, len(ladder)) - 1] if month_losses and ladder \
                    else rules.month_loss_cap
                month_open, month_blocked = equity, False
            now = month_open + month_pnl(d) if rules.month_cap_basis == 'opened' else equity
            month_blocked = month_blocked or now <= month_open * (1 - month_cap)
        equity_prior = equity
        peak = max(peak, equity)
        aggressive = bool(rules.drawdown_aggressive and ema['idx_run60'][d] and equity <= peak * .9)
        progressive_factor = 1.
        if rules.trial_feedback or rules.progressive_feedback:
            mature = []
            winners = []
            for q in trial_positions:
                closed = q.size <= 1e-12 * q.size0
                if closed or session[d] - session[q.d0] > 2:
                    stopped = any(why in ('stop', 'gap_stop', 'close_stop', 'stop_day0', 'add_stop_open') and
                                  session[x] - session[q.d0] <= 2 for x, _, _, why in q.exits)
                    mature.append(stopped)
                    close = c[d-1, q.j] if d > 0 else np.nan
                    winners.append(q.cash > 0 if closed else bool(np.isfinite(close) and
                                   close >= q.fill + abs(q.fill-q.stop0)))
            if len(mature) >= 5:
                count = sum(mature[-5:])
                trial_braked = count >= 4 if not trial_braked else count > 2
            wins = sum(winners[-5:])
            if rules.progressive_feedback == 'A1' and wins >= 2:
                progressive_factor = 2.
            elif rules.progressive_feedback in ('A2', 'B2'):
                progressive_factor = (3. if wins >= 3 and rules.progressive_feedback == 'A2' else
                                      2. if wins >= 2 else .5 if sum(mature[-5:]) >= 4 else 1.)
        if track is not None and not registered_rules:
            defense = (trial_braked or (rules.drawdown_throttle and equity_prior <= peak * .9) or
                       (rules.block_double_weak and scale is not None and scale[d] <= .25))
            track.setdefault('risk_defense', []).append(dict(day=str(dates[d]), active=bool(defense)))
            if rules.progressive_feedback or rules.stage_accelerator:
                track.setdefault('progressive_tier', []).append(dict(day=str(dates[d]), feedback=progressive_factor))
        if rules.equity_state_days:
            state_risk = rules.risk
            if equity < peak*(1-rules.equity_state_drawdown):
                state_risk = rules.risk_low
            elif len(curve) >= rules.equity_state_days and equity > np.mean(curve[-rules.equity_state_days:]):
                state_risk = rules.risk_high
        braked = rules.dd_risk > 0 and (equity <= peak * (1 - rules.dd_risk) if rules.dd_risk_inclusive
                                      else equity < peak * (1 - rules.dd_risk))
        alt = trail3 is not None and (rules.trail_alt_dd > 0 or alt_days is not None) \
            and (rules.trail_alt_dd <= 0 or equity < peak * (1 - rules.trail_alt_dd)) \
            and (alt_days is None or bool(alt_days[d]))
        if d == d0 or session[d] != session[d - 1]:
            new_longs = 0
            defensive_new_longs = 0
            new_risk = 0.0
            new_by_kind = {}
            new_all = 0
            sold_today.clear()
            if str(dates[d])[:4] != year_:
                year_, year_new = str(dates[d])[:4], 0
            if rules.feedback_prior_close and not rules.feedback_opened:
                prior_closed_feedback = (sum(t['r'] for t in trades[-rules.feedback:])
                                         if rules.feedback and len(trades) >= rules.feedback else None)
            if rules.feedback_opened and rules.feedback and len(recent_positions) >= rules.feedback:
                opened_feedback = sum(
                    (q.cash + (q.side * q.size * last(q.j, d - 1) if q.size > 0 else 0))
                    / (q.size0 * abs(q.fill - q.stop0)) for q in recent_positions)
                if abs(opened_feedback) < 1e-10:
                    opened_feedback = 0.0
            longs = sum(q.size * last(q.j, d - 1) for q in pos.values() if q.side > 0)
            cash -= rules.margin_rate / 252 * max(0.0, longs - equity)
            margin_paid += rules.margin_rate / 252 * max(0.0, longs - equity)
            if track is not None and 'daily_margin' in track:
                track['daily_margin'].append(rules.margin_rate / 252 * max(0.0, longs - equity))
            if rules.borrow_rate:                       # each short carries its fee in its own result too
                for q in pos.values():
                    if q.side < 0:
                        fee = rules.borrow_rate / 252 * q.size * last(q.j, d - 1)
                        cash -= fee
                        q.cash -= fee
            if margin_pending is not None:
                execute_margin_call(d)
        if preopen:
            from .preopen import plan
            if d > d0 and session[d] == session[d - 1]:
                raise ValueError('preopen requires one bar per session')
            rows = entries[d] if d < len(entries) and not month_blocked else []
            if any(e[5] not in rules.intraday_kinds for e in rows):
                raise ValueError('preopen orders must be explicitly opening kinds')
            candidates = [(e[0], e[1], e[2], e[4], e[5],
                           e[7] if len(e) > 7 else None, e[8] if len(e) > 8 else None,
                           e[9] if len(e) > 9 else None, e[10] if len(e) > 10 else None) for e in rows]
            holding = [dict(j=q.j, code=str(px['codes'][q.j]), kind=q.kind, side=q.side,
                            shares=q.size, shares0=q.size0, mark=float(last(q.j, d - 1)),
                            pending=q.add_pending, trail_pending=q.trail_pending, entry_index=q.d0,
                            management=q.management, cap=q.cap, add_mult=q.add_mult) for q in pos.values()]
            fraction = rules.risk
            if prior_closed_feedback is not None:
                if prior_closed_feedback < 0:
                    fraction = rules.risk_low
                elif prior_closed_feedback > 0 and rules.risk_high > 0:
                    fraction = rules.risk_high
            if scale is not None and np.isfinite(scale[d]):
                fraction *= scale[d]
            if braked:
                fraction *= rules.dd_risk_mult
            previous_close = c[d - 1] if d > 0 else np.full(c.shape[1], np.nan)
            preplanned = plan(candidates, holding, previous_close, equity, cash, rules, fraction, year_new,
                              fill_stop_pct_by_kind=fill_stop_pct)
            preplanned['entry_trace'] = {(r['kind'], r['j']): r for r in preplanned['trace']
                                         if r['type'] == 'entry'}
            preplanned['add_trace'] = {r['j']: r for r in preplanned['trace'] if r['type'] == 'add'}
            if track is not None:
                track.setdefault('preopen_plans', []).append(dict(day=str(dates[d]), equity=float(equity),
                    cash=float(cash), fraction=float(fraction), orders=preplanned['trace'],
                    unreserved_gross=float(preplanned['unreserved_gross']),
                    unreserved_cash=preplanned['unreserved_cash']))
        if defer:
            queued, closing_sales = closing_sales, []
            for q, size, reason, signal_day in queued:
                if pos.get(q.j) is not q:
                    continue
                opening = o[d, q.j]
                if np.isfinite(opening) and opening > 0:
                    close_part(q, min(size, q.size), opening, d, reason, 'open', 'close', signal_day)
                else:
                    closing_sales.append((q, size, reason, signal_day))
        if planned_rotation is not None:            # rotate.mode 'next_open': decided at the prior close
            victim_, order_ = planned_rotation
            planned_rotation = None
            if pos.get(victim_.j) is victim_ and np.isfinite(o[d, victim_.j]) and o[d, victim_.j] > 0:
                rotate_out(victim_, d, float(o[d, victim_.j]), 'open', order_.j, order_.kind, 'next_open')
            else:
                booked = booked_normal
                allocation_trace = trace_normal
        for q in list(pos.values()):                # the open: a gap through the stop covers there
            if q.side > 0 and q.confirmed and (q.management if joint_policy is not None else rules).winner_ema_stop and d > 0:
                line = 'e21' if (q.management if joint_policy is not None else rules).winner_ema_stop == 'e21' and q.winner_wide and not aggressive else 'e9'
                level = ema[line][d-1, q.j] * .99
                if np.isfinite(level):
                    q.stop = max(q.stop, level)
            opening = o[d, q.j]
            if (q.trail_pending or q.climax_pending or q.add_pending is not None) and (not np.isfinite(opening) or opening <= 0):
                continue
            if q.climax_pending:
                close_part(q, q.size, opening, d, 'climax', 'open', 'prior_close')
            elif not (daily_long and q.side > 0 and q.trail_pending) and np.isfinite(opening) and ((opening - live_stop(q, d)) * q.side < 0 if
                    q.side > 0 and q.confirmed and (q.management if joint_policy is not None else rules).winner_ema_stop else
                    (opening - live_stop(q, d)) * q.side <= 0):
                if q.add_pending is not None:
                    add_event(q, d, 'position_exit', opening)
                    if preopen and q.j in preplanned['add_trace']:
                        preplanned['add_trace'][q.j]['execution'] = 'position_exit'
                close_part(q, q.size, opening, d, 'gap_stop', 'open', 'prior_close')
            elif q.trail_pending:
                if q.add_pending is not None:
                    add_event(q, d, 'position_exit', opening)
                    if preopen and q.j in preplanned['add_trace']:
                        preplanned['add_trace'][q.j]['execution'] = 'position_exit'
                reason = ('time_open' if q.time_pending else
                          'close_stop' if daily_long == 'ema' and q.side > 0 else 'trail_open')
                close_part(q, q.size, opening, d, reason, 'open',
                           'close', q.trail_signal_day if q.trail_signal_day >= 0 else d - 1)
        for q in list(pos.values()):
            opening = o[d, q.j]
            if q.kind == DAILY_TIMED_SHORT and np.isfinite(opening) and opening > 0:
                age = session[d] - session[q.d0]
                if age >= 2:
                    close_part(q, q.size, opening, d, 'short_time_open', 'open', 'prior_close')
                elif age == 1:
                    close_part(q, q.size0 / 2, opening, d, 'short_half_open', 'open', 'prior_close')
            if q.short_trim_pending and np.isfinite(opening) and opening > 0:
                q.short_trim_pending = False
                close_part(q, rules.short_trim_day_frac * q.size0, opening, d, 'day_trim_open', 'open', 'prior_close')
        if daily_proofs:
            fill_daily_proofs(d)
        if proof_queue:
            fill_proofs(d)
        if rules.add_next_open:
            for q in sorted(pos.values(), key=lambda p: (p.d0, str(px['codes'][p.j]))):
                if q.add_pending is None:
                    continue
                opening = o[d, q.j]
                if preopen:
                    rec = preplanned['add_trace'][q.j]
                    fixed = preplanned['adds'].get(q.j)
                    if fixed is None:
                        status = 'preopen_not_submitted'
                    elif margin_pending is not None:
                        status = 'margin_call_pending'
                    elif not np.isfinite(opening) or opening <= 0:
                        status = 'missing_open'
                    elif np.float32(opening) == np.float32(fixed['limit']):
                        status = 'precision_unknown'
                    elif opening > fixed['limit']:
                        status = 'preopen_limit_expired'
                    else:
                        if not add_pos(q, opening, d, early=True, fixed_shares=fixed['shares']):
                            raise AssertionError('reserved add was unexpectedly rejected')
                        status = 'preopen_filled'
                    rec['execution'] = status
                    if np.isfinite(opening):
                        rec.update(opening=float(opening), cash_after=float(cash))
                    if status == 'preopen_filled':
                        opening_equity = cash + sum(p.side * p.size * at_open(p.j, d) for p in pos.values())
                        rec.update(positions_after=len(pos),
                                   gross_after=float(gross_open(d) / opening_equity) if opening_equity > 0 else None)
                    add_event(q, d, status, opening)
                    q.add_pending = None
                    if (preopen_add_stop_gap and status == 'preopen_filled'
                            and (opening - q.stop) * q.side <= 0):
                        close_part(q, q.size, opening, d, 'add_stop_open', 'open')
                    continue
                if not np.isfinite(opening) or opening <= 0:
                    add_event(q, d, 'missing_open', opening)
                    continue
                if np.float32(opening) == np.float32(q.add_pending):
                    add_event(q, d, 'precision_unknown', opening)
                elif opening <= q.add_pending:
                    add_event(q, d, 'open_below_level', opening)
                else:
                    filled = add_pos(q, opening, d, early=True)
                    add_event(q, d, 'filled' if filled else 'budget_rejected', opening)
                q.add_pending = None
        day0_stops = [] if phase_of or resting is not None else None
        confirmed_on = {}
        if defer:
            queued, closing_adds = closing_adds, []
            for item in queued:
                q, fraction, signal, shares, stop, signal_day = item
                opening = o[d, q.j]
                if pos.get(q.j) is not q:
                    continue
                if not (np.isfinite(opening) and opening > 0):
                    closing_adds.append(item)       # no opening print: the next valid open
                    continue
                q.add_signal_day = signal_day
                add_pos(q, opening, d, frac=fraction, signal=signal, early=True, fixed_shares=shares, stop_price=stop)
            opening_orders = []
            queued, closing_entries = closing_entries, []
            for item in queued:
                e, signal_day = item if isinstance(item, Queued) else (item, d - 1)
                priority, j, side, _, stop, kind = e[:6]
                opening = float(o[d, j])
                if not (np.isfinite(opening) and opening > 0):
                    closing_entries.append(Queued(e, signal_day))     # no opening print: the next valid open
                elif (opening - stop) * side > 0:
                    touched = l[d, j] <= stop if side > 0 else h[d, j] >= stop
                    opening_orders.append((priority, j, side, opening, stop, kind,
                                           stop if touched else None, *e[7:]))
                    confirmed_on[id(opening_orders[-1])] = signal_day
            if opening_orders:
                take(opening_orders, d, cash + sum(q.side*q.size*at_open(q.j, d) for q in pos.values()),
                     True, previous_close=True, held_stops=day0_stops)
        day_orders = entries[d] if d < len(entries) else []
        if day_book_filter is not None:
            day_orders = day_book_filter(d, day_orders, pos, trades)
        tagged = [(intraday(e, d), e) for e in day_orders]
        if resting is not None:     # ahead of the placebo, which swaps them like any other entry
            for order, amount in booked:
                opening, high, low = (float(x[d, order.j]) for x in (o, h, l))
                fill = order.fill(opening, high, low)
                if allocation_trace is not None:
                    allocation_trace[order.j, order.kind] = 'touched' if fill is not None else order.unfilled_reason(
                        opening, high, low)
                if fill is not None:
                    e = order.entry(fill)
                    if rank_mode := px.get('resting_rank_mode'):
                        group = 2 if rank_mode == 'open_first' and fill != o[d, order.j] else 0
                        e = ((group, e[0]), *e[1:])
                    resting_fills.append(e)
                    if account.resting in ('funded_prefix', 'overbook'):
                        reserved_today[id(e)] = amount
            tagged += [(True, e) for e in resting_fills]
            if allocation_trace is not None:
                reserved = {(order.j, order.kind) for order, _ in booked}
                track['allocation_orders'].extend(
                    (d, j, kind, why, (j, kind) in reserved,
                     account.overbook != 1 and (j, kind) in reserved and (j, kind) not in base_reservations)
                    for (j, kind), why in allocation_trace.items())
        if placebo is not None:
            tagged = swap(tagged, d)
        early = [e for f, e in tagged if f]
        late = [e for f, e in tagged if not f]
        if daily_long == 'ema':
            signal_openings = [e for e in early if e[5] in DAILY_SIGNAL_OPEN_KINDS]
            if signal_openings:
                take(signal_openings, d, cash + sum(q.side*q.size*at_open(q.j, d) for q in pos.values()),
                     True, previous_close=True)
                early = [e for e in early if e[5] not in DAILY_SIGNAL_OPEN_KINDS]
        timed_shorts = [e for e in early if e[5] == DAILY_TIMED_SHORT]
        if timed_shorts:
            take(timed_shorts, d, trial_marks(d, True)[0], True, previous_close=True)
            early = [e for e in early if e[5] != DAILY_TIMED_SHORT]
        if early and day0_stops is not None:        # explicit phases: the open settles first, then the touches
            ours = {id(e) for e in resting_fills}
            at_the_open = [e[3] == o[d, e[1]] if placebo is not None or not phase_of or id(e) in ours
                           else entry_phase(e, d) == 'open' for e in early]
            for wanted in (True, False):
                batch = [e for e, flag in zip(early, at_the_open) if flag == wanted]
                if batch:
                    take(batch, d, cash + sum(q.side * q.size * at_open(q.j, d) for q in pos.values()), True,
                         held_stops=day0_stops)
        elif early:                                 # filled during the day: the account as of the open
            take(early, d, cash + sum(q.side * q.size * at_open(q.j, d) for q in pos.values()), True)
        if resting is not None and account.resting == 'overbook' and track is not None:
            for e in resting_fills:                 # triggered, but the real room was gone when its turn came
                if not (e[1] in pos and pos[e[1]].d0 == d):
                    track.setdefault('overbook_unfilled', []).append(dict(day=str(dates[d]), code=str(px['codes'][e[1]]),
                                                                       kind=e[5], price=float(e[3])))
        if day0_stops:
            stop_entry_day(day0_stops, d)
        deferred_adds = []
        for q in list(pos.values()):
            j, s = q.j, q.side
            if q.kind == DAILY_TIMED_SHORT:
                if h[d, j] >= q.stop:
                    close_part(q, q.size, q.stop, d, 'stop', 'intraday', 'prior_close')
                continue
            if preopen_entry_close_add and q.d0 == d:
                try_adds(q, d)
            if q.d0 == d and rules.pdh_entry and q.kind == 'ie47_pdh':
                if c[d, j] < q.fill:
                    close_part(q, q.size, float(c[d, j]), d, 'pdh_close_failure')
                continue
            if q.d0 == d and entry_close_stops and s > 0:
                hard = live_stop(q, d)
                if l[d, j] <= hard:
                    close_part(q, q.size, hard, d, 'stop_day0', 'intraday', q.entry_phase)
                elif c[d, j] < q.stop:
                    close_part(q, q.size, c[d, j], d, 'close_stop')
                continue
            if q.d0 == d and rules.entry_day_exit_signal:
                signal = sig_exit if s > 0 else sig_exit_s
                if signal is not None and signal[d, j] \
                        and (daily_close is None or daily_close[d]):
                    close_part(q, q.size, c[d, j], d, 'signal')
                continue
            if q.d0 == d and rules.nft_days < 0 and q.entry_phase != 'close':
                if (c[d, j] - q.fill) * s < 0:          # a loser is not held overnight (preclose proxy, like the trail)
                    close_part(q, q.size, c[d, j], d, 'no_follow')
                continue
            if ((q.d0 == d and q.kind not in DAILY_SIGNAL_OPEN_KINDS)
                    or q.trail_pending or q.add_pending is not None or np.isnan(o[d, j])):
                continue
            if daily_tolerance is not None and s > 0:
                if l[d, j] <= q.disaster_stop:
                    close_part(q, q.size, q.disaster_stop, d, 'stop', 'intraday', 'prior_close')
                else:
                    tolerance_manage(q, d)
                continue
            policy = q.management
            R = abs(q.fill - q.stop0)
            U = unit(q)
            if rules.breakeven_r and (o[d, j] - (q.fill + s * rules.breakeven_r * U)) * s >= 0:
                q.stop = max(q.stop, q.fill) if s > 0 else min(q.stop, q.fill)    # already beyond at the open
            trims = trim_levels(q)
            levels = [q.fill + s * k * U for k in trims[q.trims:]]
            worst, best = (l[d, j], h[d, j]) if s > 0 else (h[d, j], l[d, j])
            stop_now = live_stop(q, d)
            if (worst - stop_now) * s <= 0:
                while levels and (o[d, j] - levels[0]) * s >= 0:
                    close_part(q, (.30 if aggressive and s > 0 and trims[q.trims] in (3, 5) else policy.trim_frac) * q.size0, o[d, j], d, 'trim', 'open', 'prior_close')
                    q.trims += 1
                    levels.pop(0)
                if targets and s < 0:
                    cover_targets(q, d, o[d, j])
                if j in pos:
                    close_part(q, q.size, stop_now if s > 0 and q.confirmed and (q.management if joint_policy is not None else rules).winner_ema_stop else slipped(q, stop_now, d), d, 'stop', 'intraday', 'prior_close')
                continue
            while levels and (best - levels[0]) * s >= 0 and j in pos:
                px_ = max(o[d, j], levels[0]) if s > 0 else min(o[d, j], levels[0])
                close_part(q, (.30 if aggressive and s > 0 and trims[q.trims] in (3, 5) else policy.trim_frac) * q.size0, px_, d, 'trim', 'open' if px_ == o[d, j] else 'intraday', 'prior_close')
                q.trims += 1
                levels.pop(0)
            if targets and s < 0 and j in pos:
                cover_targets(q, d, l[d, j])
            if j not in pos:
                continue
            if rules.breakeven_r and (best - (q.fill + s * rules.breakeven_r * U)) * s >= 0:
                q.stop = max(q.stop, q.fill) if s > 0 else min(q.stop, q.fill)
            if daily_close is not None and not daily_close[d]:
                continue
            native_long = bool(daily_long) and s > 0
            if native_long:
                line = float(ema['e9'][d, j])
                ema21_after = daily_exit.ema21_after_r
                if ema21_after is not None and c[d, j] >= q.fill + ema21_after * R:
                    q.daily_exit_ema21 = True
                close_floor = q.stop0 if daily_structure_before_ema21 else q.stop
                active = (line if daily_long == 'structure' else
                          float(ema['e21'][d, j]) if q.daily_exit_ema21 else
                          q.daily_exit_stop if q.daily_exit_stop is not None else close_floor)
                confirmed = c[d, j] < active
                if confirmed:
                    q.trail_pending, q.trail_signal_day = True, d
                elif daily_long == 'ema':
                    q.ema_stop_confirmed |= bool(c[d, j] >= q.fill + R)
                    if q.ema_stop_confirmed:
                        atr = daily_atr(h, l, c, d, j)
                        if np.isfinite(line) and np.isfinite(atr):
                            # The alternate exit floor must not change the add-risk calculation.
                            if daily_exit.atr_buffer != .5 and not daily_structure_before_ema21:
                                q.daily_exit_stop = max(active, line - daily_exit.atr_buffer * atr)
                            q.stop = max(q.stop, line - .5 * atr)
                if track is not None and 'daily_long_stops' in track:
                    next_stop = None if q.daily_exit_ema21 else (
                        q.daily_exit_stop if q.daily_exit_stop is not None else
                        q.stop0 if daily_structure_before_ema21 else q.stop)
                    track['daily_long_stops'].append(dict(code=str(px['codes'][j]), entry=str(dates[q.d0]),
                        day=str(dates[d]), active=float(active) if np.isfinite(active) else None,
                        next=float(next_stop) if next_stop is not None else None, signal=bool(confirmed)))
                if confirmed:
                    continue
            else:
                close_stop = (q.stop if rules.confirmed_close_stop and q.confirmed
                              else q.stop0 if rules.probe_hard_mult else q.stop)
                if not (s > 0 and q.confirmed and (q.management if joint_policy is not None else rules).winner_ema_stop) and close_window(q, d) and c[d, j] < close_stop:
                    close_part(q, q.size, c[d, j], d, 'close_stop')
                    continue
            deadline = rules.max_days if s > 0 else (rules.short_max_days or rules.max_days)
            if rules.max_days_next_open and deadline and session[d] - session[q.d0] >= deadline - 1:
                q.trail_pending = True
                q.trail_signal_day = d
                q.time_pending = True
                continue
            tr_ = trail3 if alt else (trail2 if trail2 is not None and q.trims else ema.get(policy.trail))
            if not native_long and tr_ is not None and np.isfinite(tr_[d, j]) and not (s > 0 and q.confirmed and (q.management if joint_policy is not None else rules).winner_ema_stop):
                consecutive = q.trail_last_day == session[d]-1
                q.trail_last_day = session[d]
                if (c[d, j] - tr_[d, j]) * s > 0:
                    q.armed = True
                    q.trail_below = 0
                elif q.armed and not policy.stop_ema_only and (not policy.trail_strict or (c[d, j]-tr_[d, j])*s < 0):
                    q.trail_below = q.trail_below+1 if consecutive else 1
                    if q.trail_below >= policy.trail_confirm_days:
                        if policy.trail_next_open:
                            q.trail_pending = True
                            q.trail_signal_day = d
                        else:
                            close_part(q, q.size, c[d, j], d, 'trail')
                        continue
                else:
                    q.trail_below = 0
                if q.armed and policy.stop_ema_buffer >= 0:
                    level = tr_[d, j] * (1 - s * policy.stop_ema_buffer)
                    q.stop = max(q.stop, level) if s > 0 else min(q.stop, level)
            if sig_trim is not None and s > 0 and sig_trim[d, j] \
                    and (not rules.trim_signal_max or q.sig_trimmed < rules.trim_signal_max):
                q.sig_trimmed += 1
                close_part(q, (rules.trim_signal_frac or rules.trim_frac) * q.size0, c[d, j], d, 'signal_trim')
                if j not in pos:
                    continue
            if sig_trim2 is not None and s > 0 and not q.sig2_trimmed and sig_trim2[d, j]:
                q.sig2_trimmed = True
                close_part(q, rules.trim_signal2_frac * q.size0, c[d, j], d, 'signal_trim2')
                if j not in pos:
                    continue
            if rules.trim_day and s > 0 and not q.day_trimmed and session[d] - session[q.d0] == rules.trim_day:
                q.day_trimmed = True
                if not rules.trim_day_profit or c[d, j] > q.fill:
                    close_part(q, rules.trim_day_frac * q.size0, c[d, j], d, 'day_trim',
                               known=None if rules.trim_day_profit else 'prior_close')
                    if j not in pos:
                        continue
                    if rules.trim_day_breakeven:
                        q.stop = max(q.stop, q.fill)
            if rules.short_trim_day and s < 0 and not q.day_trimmed                     and session[d] - session[q.d0] == rules.short_trim_day:
                q.day_trimmed = True
                if c[d, j] < q.fill:
                    if rules.short_trim_next_open:
                        q.short_trim_pending = True
                    else:
                        close_part(q, rules.short_trim_day_frac * q.size0, c[d, j], d, 'day_trim')
                    if j not in pos:
                        continue
            if rules.add_after_entries:
                deferred_adds.append(q)
            else:
                try_adds(q, d)
                switch_proof_trail(q, d)
            if rules.confirm_trail and s > 0 and not q.confirmed and c[d, j] > q.fill \
                    and c[d, j] >= q.fill+rules.confirm_close_r*R:
                q.confirmed, q.confirmed_day = True, d
                q.stop = max(q.stop, q.fill)
                q.management = replace(q.management, trail=rules.confirm_trail)
                q.armed, q.trail_below = True, 0
            if rules.reentry_days and s > 0 and (c[d, j] < ema['e9'][d, j] or h[d, j] >= q.fill+3*R):
                q.reentry_clean = False
            if sig_exit is not None and s > 0 and sig_exit[d, j]:
                close_part(q, q.size, c[d, j], d, 'signal')
                continue
            if sig_exit_s is not None and s < 0 and sig_exit_s[d, j]:
                close_part(q, q.size, c[d, j], d, 'signal')
                continue
            if rules.nft_days and session[d] - session[q.d0] == rules.nft_days and (c[d, j] - q.fill) * s < 0:
                close_part(q, q.size, c[d, j], d, 'no_follow')
                continue
            hold = rules.max_days if s > 0 else (rules.short_max_days or rules.max_days)
            if hold and session[d] - session[q.d0] >= hold:
                close_part(q, q.size, c[d, j], d, 'time', known='prior_close')
        if (rules.climax_exit or joint_policy is not None) and (daily_close is None or daily_close[d]) and d >= 252:
            turnover = px['turnover']
            for q in list(pos.values()):
                j = q.j
                policy = q.management if joint_policy is not None else rules
                if not policy.climax_exit:
                    continue
                history = turnover[d-252:d, j]
                if (q.side > 0 and (policy.climax_min_days <= 0 or session[d] - session[q.d0] >= policy.climax_min_days)
                        and (policy.climax_min_r <= 0 or c[d, j] >= q.fill + policy.climax_min_r * abs(q.fill-q.stop0))
                        and np.isfinite(history).all() and np.isfinite(turnover[d, j])
                        and turnover[d, j] > np.max(history) and c[d, j] >= 1.5 * c[d-10, j]):
                    if policy.climax_next_open:
                        q.climax_pending = True
                    else:
                        close_part(q, q.size, c[d, j], d, 'climax')
        if daily_tolerance is not None:
            membership = daily_tolerance['groups'][d]
            held_groups = {membership[q.j] for q in pos.values() if q.side > 0 and q.j in membership}
            for group in sorted(held_groups):
                held = [q for q in pos.values() if q.side > 0 and membership.get(q.j) == group]
                def weakness(q):
                    strength = daily_tolerance['strength'][d, q.j]
                    return (q.confirmed, float(strength) if np.isfinite(strength) else -np.inf,
                            c[d, q.j]/q.fill, q.d0, str(px['codes'][q.j]))
                for q in sorted(held, key=weakness)[:-2]:
                    close_part(q, q.size, float(c[d, q.j]), d, 'theme_cap')
        if rules.focus_pullback or rules.nominated_pullback:
            late = resolve_focus(late, int(session[d]), focus_recent)
            if track is not None:
                track.setdefault('focus_book', {})[d] = late
        if rules.persistent_watch or rules.historical_roster:
            late = resolve_lifecycle(late, d, lifecycle_recent)
            if track is not None:
                track.setdefault('lifecycle_book', {})[d] = late
        if close_book_filter is not None:
            late = close_book_filter(d, late, pos, trades)
        if 'entry' in defer:
            closing_entries.extend(late)
        elif late:
            take(late, d, cash + value(d), False)
        if rules.reentry_days:
            retry_entries = []
            for j, (stopped, old_fill) in list(retries.items()):
                age = session[d]-session[stopped]
                if age > rules.reentry_days or j in pos:
                    del retries[j]
                    continue
                fill = c[d, j]
                if age <= 0 or not np.isfinite(fill) or fill <= old_fill:
                    continue
                # Consume the first reclaim even when the filter, stop or account rejects it (E10 convention).
                del retries[j]
                if rules.reentry_filter and not ema[rules.reentry_filter][d, j]:
                    continue
                adr = ema[rules.reentry_adr][d-1, j]
                if not np.isfinite(adr) or not np.isfinite(l[d, j]):
                    continue
                cap = min(.05, float(adr)/200.)
                if cap < .01:
                    continue
                stop = float(min(l[d, j], fill*.99))
                if (fill-stop)/fill > cap+1e-12:
                    stop = fill*(1-cap)
                retry_entries.append(((0,), j, 1, float(fill), float(stop), 'reentry_close', None))
            if 'entry' in defer:
                closing_entries.extend(retry_entries)
            elif retry_entries:
                take(retry_entries, d, cash + value(d), False)
        for q in deferred_adds:
            if pos.get(q.j) is q:
                try_adds(q, d)
                switch_proof_trail(q, d)
        for j, price in gap_moc_exits:
            if j not in pos:
                raise AssertionError('gap position vanished before the close')
            close_part(pos[j], pos[j].size, price, d, 'gap_moc', 'close', 'open')
        if rules.gross_close and rules.maintenance is None and (daily_close is None or daily_close[d]):
            for side_ in (-1, 1):
                for q in sorted([q for q in pos.values() if q.side == side_ and np.isfinite(c[d, q.j])],
                                key=lambda q: -q.size * c[d, q.j]):
                    eq_c = cash + value(d)
                    excess = gross(d) - rules.max_gross * eq_c
                    if excess <= 1e-12:
                        break
                    cost = rules.buy_cost if side_ < 0 else rules.sell_cost
                    x = excess / (1 - rules.max_gross * cost) * (1 + 1e-9)    # value to take off at this close
                    close_part(q, min(q.size, x / c[d, q.j]), c[d, q.j], d, 'gross')
        if rules.position_trim and (daily_close is None or daily_close[d]):
            for q in list(pos.values()):
                price = c[d, q.j]
                equity_close = cash + value(d)
                if q.side > 0 and np.isfinite(price) and equity_close > 0 and q.size * price > .4 * equity_close:
                    shares = (q.size * price - .3 * equity_close) / (price * (1 - .3 * rules.sell_cost))
                    close_part(q, shares, price, d, 'cap_trim')
        if managed:
            manage_winners(d)
        curve.append(cash + value(d))
        curve_peak = max(curve_peak, curve[-1])
        if (rules.maintenance is not None and margin_pending is None and pos and
                (daily_close is None or daily_close[d]) and gross(d) * rules.maintenance > curve[-1]):
            margin_pending = dict(signal_day=str(dates[d]), sales=[])
            if track is not None:
                track.setdefault('margin_calls', []).append(margin_pending)
        if track is not None:
            if daily_tolerance is not None:
                track.setdefault('tolerance_holdings', []).append(dict(day=str(dates[d]),
                    equity=float(curve[-1]), weekly_new=tol_week_new, feedback_braked=tol_braked,
                    holdings=[dict(code=str(px['codes'][q.j]), entry=str(dates[q.d0]), kind=q.kind,
                        confirmed=q.confirmed, adds=q.adds, trimmed=bool(q.sig_trimmed), stop=float(q.stop),
                        cap=q.cap, value=float(q.size*last(q.j, d)),
                        group=daily_tolerance['groups'][d].get(q.j)) for q in pos.values() if q.side > 0]))
            track.setdefault('gross', []).append(gross(d) / curve[-1] if curve[-1] > 0 else float('inf'))
            track.setdefault('open', []).append(len(pos))
            track.setdefault('new', []).append(new_all if (d + 1 >= d1 or session[d + 1] != session[d]) else None)
    if track is not None:
        track['new'] = [x for x in track.get('new', []) if x is not None]
        track['margin'] = margin_paid
        if d1 > d0:
            report_next_session()
    for q in list(pos.values()):                                    # mark open trades at the last close
        close_part(q, q.size, last(q.j, d1 - 1), d1 - 1, 'end')
    if execution_audit is not None:
        execution_audit.validate()
    return np.array(curve), dates[d0:d1], trades


def stats(curve, dates, trades):
    curve = np.asarray(curve)
    if not len(curve):
        return {}
    years = max(len(curve) / 252, 1e-9)
    peak = np.maximum.accumulate(curve)
    r = np.array([t['r'] for t in trades]) if trades else np.zeros(0)
    ret = np.array([t['ret'] for t in trades]) if trades else np.zeros(0)
    win = ret > 0
    by_year = {}
    for y in sorted({str(d)[:4] for d in dates}):
        idx = np.flatnonzero(np.char.startswith(dates.astype(str), y))
        base = curve[idx[0] - 1] if idx[0] > 0 else 1.0
        by_year[y] = float(curve[idx[-1]] / base - 1)
    return dict(total=float(curve[-1] - 1), cagr=float(curve[-1] ** (1 / years) - 1),
                maxdd=float(np.max(1 - curve / peak)), trades=len(trades), per_year=len(trades) / years,
                win=float(win.mean()) if len(ret) else float('nan'),
                avg_win=float(ret[win].mean()) if win.any() else float('nan'),
                avg_loss=float(ret[~win].mean()) if (~win).any() else float('nan'),
                exp_r=float(r.mean()) if len(r) else float('nan'),
                days_win=float(np.mean([t['days'] for t in trades if t['ret'] > 0])) if win.any() else float('nan'),
                days_loss=float(np.mean([t['days'] for t in trades if t['ret'] <= 0])) if (~win).any() else float('nan'),
                by_year=by_year)


def placebo_rank(px, ema, rules, entries, start, end, pool, draws=100, seed=1):
    """Real total return vs the same entry stream with random names from `pool` on the same days."""
    real = simulate(px, ema, rules, entries, start, end)[0]
    rng = np.random.default_rng(seed)
    pl = np.array([simulate(px, ema, rules, entries, start, end, placebo=rng, pool=pool)[0][-1] - 1
                   for _ in range(draws)])
    tot = float(real[-1] - 1)
    return dict(real=tot, median=float(np.median(pl)), p90=float(np.percentile(pl, 90)),
                rank=float((pl < tot).mean()))
