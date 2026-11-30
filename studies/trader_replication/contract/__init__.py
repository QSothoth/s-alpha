"""The rules every replication result passes before it is compared, reported, promoted or put on the board.

    manifest   what a result ran on (pool, hints, data, period, timing, costs, seeds); compare() is the only
               source of a promotable score difference
    holdout    per-trader ledger of the dates already looked at; a final test opens once on unseen dates
    timing     per-decision known / order / fill moments and the same-bar path flag
    profile    the trader's versioned profile: targets and mechanisms bound to evidence

docs/TRADER_PROTOCOL_CN.md sections 7-10.
"""
from . import holdout, manifest, profile, timing
from .manifest import Manifest, Timing, compare

__all__ = ['Manifest', 'Timing', 'compare', 'holdout', 'manifest', 'profile', 'timing']
