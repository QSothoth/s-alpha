"""Route restoration orders through the existing E8-c ledger and execution audit."""

from unittest.mock import patch

from studies.martin_luk.flow.rounds.AD1.engine import substitute
from studies.martin_luk.flow.rounds.E2E2 import gate
from studies.martin_luk.flow.rounds.E2E5 import execution
from studies.martin_luk.flow.rounds.E2E8.measure import ea

from .policy import EXIT_REASONS, REUP


def transform(source):
    source = execution.transform(source)
    source = substitute(source, "    top_exit = px['e2e5_policy']",
        "    top_exit = px['e2e5_policy']\n    reup = px['e2e15_reentry']")
    source = substitute(source,
        "                    close_part(q, min(size, q.size), opening, d, reason, 'open', 'close', signal_day)",
        """                    if reason in reup_exit_reasons and size >= q.size and q.ema_stop_confirmed:
                        reup.sold(q, d, float(opening), trial_marks(d, True)[0], reason)
                    close_part(q, min(size, q.size), opening, d, reason, 'open', 'close', signal_day)""")
    source = substitute(source, '        day_orders = entries[d] if d < len(entries) else []',
        '''        restoration = reup.orders(d)
        if restoration:
            take(restoration, d, trial_marks(d, True)[0], True, previous_close=True)
        day_orders = entries[d] if d < len(entries) else []''')
    source = substitute(source, '        if close_book_filter is not None:\n',
        '        reup.at_close(d, pos)\n        if close_book_filter is not None:\n')
    source = substitute(source, '            val = min(cap_room, gross_room, risk_room)',
        '''            if kind == reup_kind:
                cap_room = notional_room(cap, equity, 0., cost)
                val = min(cap_room, gross_room)
            else:
                val = min(cap_room, gross_room, risk_room)''')
    return substitute(source, "            if opened:\n                if rules.persistent_watch",
        """            if kind == reup_kind:
                if opened:
                    reup.filled(d, j, attempt)
                else:
                    reup.counts[attempt['reason']] += 1
            if opened:
                if rules.persistent_watch""")


def replay_functions():
    with patch.object(gate, 'transform', transform):
        simulate, _ = gate.replay_functions()
    simulate.__globals__.update(reup_exit_reasons=EXIT_REASONS, reup_kind=REUP)

    orders = gate.adapt(ea.orders, [
        ('supply, details):', 'supply, details, *, gate, reup):'),
        ('        for j, channel in signals.items():',
         '''        for j, channel in signals.items():
            if (not delayed and j in reup.queued) or (d, j) in reup.fills:
                continue'''),
        ('        open_room = min(5, 15-len(positions))',
         '''        restored = sum(q.kind == reup_kind and q.d0 == d for q in positions.values())
        open_room = min(gate.daily_limit(d)-restored, 15-len(positions))'''),
    ], reup_kind=REUP)
    check = gate.adapt(ea.check_ledger, [
        ("        i = d - int(case['delayed'])",
         """        restored = t['kind'] == reup_kind
        i = d - int(case['delayed'] or restored)"""),
        ("'open' if case['delayed'] else 'close'", "'open' if case['delayed'] or restored else 'close'"),
        ('        assert risk <= .005*attempt[\'equity\'] + 1e-10',
         "        if not restored:\n            assert risk <= .005*attempt['equity'] + 1e-10"),
    ], reup_kind=REUP)
    run = gate.adapt(ea.run_case, [
        ('case, mask, fingerprint):', 'case, mask, fingerprint, *, gate, reup):'),
        ('mask, supplied, details)', 'mask, supplied, details, gate=gate, reup=reup)'),
        ("'e2e1_manage': manager(panel, features, trace)}",
         "'e2e1_manage': manager(panel, features, trace), 'e2e2_gate': gate, 'e2e15_reentry': reup}"),
        ('        signal, channel = supplied[d][j]',
         "        signal, channel = (d-1, 'reup') if (d, j) in reup.fills else supplied[d][j]"),
        ('    digest = Q.digest([trades, curve])',
         "    gate.audit(ledger, track, rules, context['di'])\n    digest = Q.digest([trades, curve])"),
        ('        assert weight <= .15+1e-10',
         "        assert weight <= (.30 if a['kind'] == reup_kind else .15)+1e-10"),
    ], orders=orders, check_ledger=check, reup_kind=REUP)
    return simulate, run
