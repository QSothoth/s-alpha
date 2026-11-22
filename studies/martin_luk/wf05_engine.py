"""Frozen workflow rule schema and compatibility imports for the shared stock engine."""
from dataclasses import dataclass, field

from studies.trader_replication.system import (
    Pos, placebo_rank, risk_limited_shares, risk_limited_stop, simulate, stats,
)

@dataclass(frozen=True)
class Rules:
    risk: float = .005              # equity fraction lost at the initial stop
    max_position: float = .30       # of equity, per name
    max_gross: float = 2.0          # long + short market value / equity
    trims: tuple = (3, 5)           # R multiples where trim_frac of the original size is taken off
    trim_frac: float = .15
    winner_ema_stop: str = ''
    drawdown_aggressive: bool = False
    climax_exit: bool = False
    climax_next_open: bool = False
    climax_min_days: int = 0
    climax_min_r: float = 0.0
    position_trim: bool = False
    trail: str = 'e9'               # EMA name for the close trail ('' = none); armed after a close on the right side
    trail_next_open: bool = False   # execute a confirmed close-through trail at the next valid open
    arm_trail_on_entry: bool = False  # include the completed entry close when arming the EMA trail
    stop_ema_buffer: float = -1.0   # >= 0: after arming, the stop also trails the EMA minus/plus this fraction
    stop_ema_only: bool = False     # use the armed EMA stop without a separate close-through-EMA exit
    probe_ema_priority: bool = False  # opt-in: armed long EMA stops also protect unconfirmed probes
    max_days: int = 0               # > 0: exit at the close after this many days
    max_days_next_open: bool = False  # confirm one session before max_days; exit at the deadline's open
    nft_days: int = 0               # > 0: exit at that day's close if the trade is still on the wrong side of its fill
    trial_feedback: str = ''       # 'halve' or 'limit' after four early stops in five mature longs
    progressive_feedback: str = ''
    stage_accelerator: bool = False
    block_market_stage: bool = False
    block_peer_stage: bool = False
    tailwind_cap: bool = False
    drawdown_throttle: bool = False
    block_double_weak: bool = False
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
    risk_scale: str = ''            # 1-D (days) array in `ema`: risk per new trade is multiplied by its value that day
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
    rotate_min_days: int = 0        # rotation only sells a long held at least this many sessions
    rotate_below: float = 0.0       # > 0: a close long entry with no slot or room sells the weakest long held since an
                                    # earlier day and up less than this fraction, at this close, then opens
    rotate_rmax_r: float = 0.0      # > 0: rotate only positions whose maximum completed-close R is below this value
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
    proof_risk_cap: float = 0.0     # > 0: also cap that long trade budget at this fraction of admission equity
    proof_confirm_signal: str = ''  # optional completed-close structural evidence before the first proof add
    proof_add_signal: str = ''      # later close adds, one initial K2 share block each, never on the confirmation day
    proof_add_max: int = 2
    probe_close_days: int = 0       # > 0: end the probe's close-stop window after this many sessions
    proof_stop: str = ''            # opt-in structural sizing: 'low', 'fill', 'budget', or WF03 'stop0';
                                    # later adds use the day's low; risk caps shares instead of lowering this stop
    confirmed_close_stop: bool = False  # confirmed longs use the stop at close and the original hard stop intraday
    added_risk_1r: bool = False     # after long adds, raise the stop and intraday floor to cap cumulative loss at actual initial R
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
    joint_search: bool = False      # JS1 opt-in; disabled preserves the frozen execution path
    trial_pool_risk: float = 0.0    # initial-stop risk of unconfirmed or now-losing longs / equity
    joint_confirm_r: float = 1.0
    joint_confirm_days: int = 1
    joint_confirm_position: float = .5  # completed close's location inside its daily range
    joint_add_steps: int = 2        # successful close adds, including confirmation
    joint_add_spacing_r: float = 1.0
    joint_budget_mult: float = 2.0  # whole-trade loss budget / actual admitted initial risk
