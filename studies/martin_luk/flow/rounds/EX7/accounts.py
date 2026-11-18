"""Replay C1 with optional diagnostics at the existing account admission boundary."""
from dataclasses import replace
import math
import sys
from unittest.mock import patch

from studies.trader_replication import system
from studies.martin_luk.flow.rounds.DN1 import review as accounting
from studies.martin_luk.flow.rounds.EX5.review import verify_proofs
from studies.martin_luk.flow.rounds.EX6 import replay as ex6
from studies.trader_replication.contract import Manifest

from .signals import OUT, admission_filter

H, dk2, dn, ex1, ex2, ex3, ex5 = ex6.H, ex6.dk2, ex6.dn, ex6.ex1, ex6.ex2, ex6.ex3, ex6.ex5
Q = H.J.Q


def segment_days(context):
    return {(g['code'], str(context['days'][d])) for g in context['snap']['legs']
            for d in range(g['first'], g['peak'] + 1)}


def compare(candidate, reference):
    value = ex1.compare_row(candidate, reference)
    if value['kind'] != 'diagnostic':
        value = dict(value, kind='diagnostic', delta=None,
                     reasons=[*value['reasons'], 'EX7 frozen selection-period diagnostic only'])
    assert value['delta'] is None
    return value


class PoolObserver:
    """Read actual holdings at rejected admissions without changing the pinned engine."""
    def __init__(self, legs):
        self.legs = legs
        self.rejections = []

    def __call__(self, frame, event, returned):
        if event != 'return' or frame.f_code.co_name != 'open_pos' or returned is not None:
            return
        if frame.f_code.co_filename != system.simulate.__code__.co_filename:
            return
        local = frame.f_locals
        order = local['capital']
        if (not order or not order['day'].startswith('2025') or not order.get('rooms')
                or min(order['rooms'], key=order['rooms'].get) != 'trial_pool'):
            return
        assert local['victim'] is None
        panel, d = local['px'], local['d']
        price = local['at_open'] if local['early'] else local['last']
        holdings = []
        for position in local['pos'].values():
            if position.side < 0:
                continue
            code = str(panel['codes'][position.j])
            mark = float(price(position.j, d))
            liquidation = position.cash + position.size * mark * (1 - local['rules'].sell_cost)
            consumes = not position.confirmed or liquidation <= 0.
            holdings.append(dict(code=code, entry=str(panel['dates'][position.d0]), mark=mark,
                confirmed=position.confirmed, liquidation=float(liquidation),
                in_leg=(code, order['day']) in self.legs,
                risk=float(position.size * abs(position.fill - position.stop0)) if consumes else 0.))
        accounting.near(math.fsum(row['risk'] for row in holdings), order['trial_risk'])
        self.rejections.append(dict(order=order, holdings=holdings))


class Accounts:
    def __init__(self):
        self.context = dk2.open_selection()
        self.upstream = ex1.read(ex1.OUT/'results.json')
        assert self.context['pins'] == self.upstream['pins']
        assert self.context['snap']['end'] == '2025-12-31'
        self.theta = H.config(self.upstream['config'])
        self.l0_ref = ex3.seed_rows(ex1.OUT)
        self.c1 = ex3.seed_rows(ex5.OUT)
        self.frozen = ex1.frozen_rows()
        self.local = H.J.level_zero(self.context)
        self.local = dict(self.local, ci={str(code): j for j, code in enumerate(self.local['A']['codes'])})
        self.full = None

    def play(self, arm, pool, leverage, source, *, allows=None, observe=None, seed=0, mask=None):
        blocked = []
        original = dn.evaluator.simulate

        def simulate(panel, *args, **kwargs):
            if allows is not None:
                for key in ('day_book_filter', 'close_book_filter'):
                    kwargs[key] = admission_filter(kwargs[key], panel, allows, blocked)
            previous = sys.getprofile()
            if observe is not None:
                sys.setprofile(observe)
            try:
                return original(panel, *args, **kwargs)
            finally:
                if observe is not None:
                    sys.setprofile(previous)

        with patch.object(dn.evaluator, 'simulate', simulate):
            if pool == 'L0':
                ref = self.l0_ref[ex2.OLD, pool, leverage]
                row, ledger = ex6.replay(self.context, self.theta, ref, source, leverage, seed, mask)
            else:
                if self.full is None:
                    self.full = dk2.prepare(self.context, None, saved_bands=self.upstream['bands'])[:2]
                features, flags = self.full
                row, ledger = ex5.replay_with_rules(lambda: ex1.play(
                    self.context, self.theta, ex2.OLD, 2, seed, None, leverage, source,
                    features, flags, self.frozen[seed, leverage]), 'C1')
                manifest = Manifest.from_dict(row['manifest'])
                paths = manifest.timing.paths or (manifest.timing,)
                row['manifest'] = replace(manifest, timing=replace(manifest.timing, paths=(*paths, ex3.PROOF_PATH))).to_dict()

        row.update(arm=arm, scope='diagnostic')
        ledger.update(arm=arm, stage_blocks=blocked)
        manifest = replace(Manifest.from_dict(row['manifest']), code=source, tool='EX7')
        row['manifest'] = manifest.to_dict()
        row['stage_blocks'] = len(blocked)
        context = self.local if pool == 'L0' else self.context
        row['verification'] = verify_proofs(ledger, row, context, row['proof_policy'])
        row['cash_error'], row['cash_attribution'] = accounting.cash_audit(ledger, row, context)
        accounting.score_audit(ledger, row, context)
        assert Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
        if seed == 0 and arm == 'C1':
            for key in ('ledger_sha256', 'score', 'captures', 'annual', 'settings', 'capital'):
                assert Q.digest(row[key]) == Q.digest(self.c1[arm, pool, leverage][key]), (pool, leverage, key)
        print(arm, pool, leverage, seed, f'{row["score"]["score"]:.6f}',
              row['capture_count'], len(blocked), f'{ex5.resources(OUT):.1f} MiB', flush=True)
        return row, ledger
