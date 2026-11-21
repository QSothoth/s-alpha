"""A per-symbol entry cooldown based on settled losing stops."""

STOP_EXITS = frozenset(('stop', 'gap_stop', 'stop_day0', 'entry_day_prior_low'))
WINDOW, COOLDOWN = 20, 10


def losing_stop(trade):
    return trade['why'] in STOP_EXITS and trade['pnl'] < 0


class Cooldown:
    def __init__(self):
        self.processed = 0
        self.previous_stop = {}
        self.until = {}

    def start(self, session, trades, day_index):
        triggered = []
        while self.processed < len(trades):
            trade = trades[self.processed]
            exited = day_index[trade['exit']]
            if exited >= session:
                break
            self.processed += 1
            code = trade['code']
            previous = self.previous_stop.pop(code, None)
            if not losing_stop(trade):
                continue
            if previous is None or exited - previous >= WINDOW:
                self.previous_stop[code] = exited
                continue
            self.until[code] = exited + COOLDOWN
            triggered.append(code)
        self.until = {code: end for code, end in self.until.items() if end >= session}
        return sorted(triggered)
