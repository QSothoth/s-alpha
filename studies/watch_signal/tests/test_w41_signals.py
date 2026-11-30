from dataclasses import replace
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import numpy as np

CODE = Path(__file__).resolve().parents[1] / 'code'
sys.path.insert(0, str(CODE))
import w41_data as w
import w41_signals as s
import w41_discovery_proto as proto
from signal_verify_v2 import lint_source_for_leakage


class W41SignalTests(unittest.TestCase):
    prior, day = '2026-03-03', '2026-03-04'
    calendar = {prior, day}

    def setUp(self):
        self.row = dict(has_1dte=1, otm_cv=20, otm_pv=10, otm_cd=2, otm_pd=1,
                        s_otm_cv=8, s_otm_pv=7, s_otm_pd=1, tot_oi_c=100, tot_oi_p=80,
                        iv_c5=22, iv_p5=20)
        self.prev = dict(tot_oi_c=95, tot_oi_p=77, iv_c5=21, iv_p5=20)
        self.features = dict(iv=20, hv=24, main_in_flow=100, super_in_flow=100)
        self.band = {k:(4, 5) for k in w.HKEX}
        self.spot = s.SpotDay(self.day, self.prior, 10, 10.5, 9.5, 1, 11, True, True,
                              True, 100, 100, 'RANGE', .50)

    def options(self, row=None, features=None, rank=.25):
        return s.option_masks(self.row if row is None else row, self.prev, self.prev,
                              self.features if features is None else features, self.band, rank)

    def masks(self, spot=None, side=1):
        bar = w.Bar(self.day+' 09:45:00', 10, 12, 8, 10+2*side, 10)
        return np.array(s.spot_masks(spot or self.spot, bar, 11, 9, 10, 100, self.calendar))

    def test_contract_and_hypotheses(self):
        self.assertEqual({s.signal_code(f,g) for f in s.FAMILIES for g in (1,2)},
                         set('BX1 BX2 SX1 SX2 BV1 BV2 BW1 BW2 SW1 SW2'.split()))
        with self.assertRaises(ValueError):
            s.signal_code('H1', 3)
        options = self.options()
        self.assertEqual(s.grades(self.masks(), options).tolist(), [2, 0, 0, 2, 0])
        h3 = self.options(dict(self.row, has_1dte=0))
        self.assertEqual(s.grades(self.masks(), h3)[2], 2)
        self.assertEqual(s.grades(self.masks(), self.options(rank=.85))[0], 0)
        bearish = replace(self.spot, main=-100, super_flow=-100, regime='DOWN')
        row = dict(self.row, otm_pv=40, iv_c5=20, otm_cd=10000)
        opts = self.options(row, dict(iv=25, hv=22))
        self.assertEqual(s.grades(self.masks(bearish,-1), opts).tolist(), [0, 2, 0, 0, 2])
        # Reported call OI change cannot replace a falling actual OI stock.
        no_growth = self.options(dict(row, tot_oi_c=50, tot_oi_p=50))
        self.assertEqual(s.grades(self.masks(bearish,-1), no_growth)[4], 0)
        # Branch A cannot borrow a price gate from B, or vice versa.
        only_a = self.options(dict(row, tot_oi_p=0), dict(iv=25,hv=22))
        self.assertEqual(s.grades(self.masks(replace(bearish, near_high=False),-1), only_a)[4], 0)

    def test_missingness_and_ablation(self):
        missing = dict(iv=None, hv=None, main_in_flow=None, super_in_flow=None)
        opt = self.options({}, missing, None)
        self.assertEqual(opt, (0,)*5)
        self.assertEqual(missing, dict.fromkeys(missing))
        masks = self.masks()
        for alternate in (opt, self.options(), (15,)*5):
            self.assertEqual(s.grades(masks, alternate, ablate_options=True).tolist(), [1,0,1,1,0])
        no_flow = replace(self.spot, main=None, super_flow=None, near_high=False, regime='DOWN')
        self.assertEqual(s.grades(self.masks(no_flow,-1), (15,)*5, True)[4], 0)
        with self.assertRaises(w.StageIsolationError):
            self.masks(replace(self.spot, prior=self.day))

    def test_checkpoint_prefix_and_clocks(self):
        bars = []
        for i in range(1, 46):
            close = 10 if i <= 5 else 15 if i == 6 else 12 if i >= 15 else 10
            bars.append(w.Bar(self.day+' '+s.clock(570+i), close,close,close,close,10))
        output = list(s.checkpoints(self.spot, bars, self.calendar))
        prefix = list(s.checkpoints(self.spot, bars[:15], self.calendar))
        self.assertEqual(output[:len(prefix)], prefix)
        self.assertTrue(prefix[0][2][0])
        self.assertEqual(prefix[0][0], (0,))
        self.assertEqual(prefix[1][0], (1,2))
        self.assertFalse(prefix[1][2][0])  # Ten-minute opening high includes 09:36.
        self.assertEqual(list(s.checkpoints(self.spot, bars[1:], self.calendar)), [])
        self.assertEqual(len(s.AM), 8)
        self.assertEqual(s.CHECKPOINTS[-1], '15:30:00')
        self.assertNotIn('13:00:00', s.CHECKPOINTS)

    def test_cooldown_replay_and_priority(self):
        shape = (1, 10, 1, 5, 2)
        masks = np.zeros(shape, np.uint8)
        clocks = np.zeros(shape,np.uint8)
        ids = np.ones(shape,np.int32)
        options = np.full((10,1,5),15,np.uint8)
        masks[:,:,:,0,0] = 1
        masks[:,2:, :,0,0] = 5
        masks[:,2,:,1,0] = 5  # Same checkpoint and grade, H1 precedes H2.
        masks[:,4,:,1,0] = 1  # Opposite side is available during long cooldown.
        p = proto.Panel(masks, clocks, ids, options, None, None, None, None)
        out = [(d, int(f.item()), int(g.item()))
               for d,(ids,f,g,_) in enumerate(s.replay(p,0,[0,1])) if ids.item()]
        self.assertEqual(out, [(0,0,1), (2,0,2), (4,1,1), (8,0,2)])
        # A later grade 2 may upgrade during cooldown, never displace an eligible earlier print.
        masks[:,1,:,0,1] = 5
        clocks[:,1,:,0,1] = 2
        rows = list(s.replay(p,0,[0]))
        self.assertEqual(rows[1][2].item(), 2)
        self.assertEqual(rows[2][2].item(), 0)
        rows = list(s.replay(p,0,[0], ablated=[0]))
        self.assertEqual([d for d,r in enumerate(rows) if r[0].item()], [0,6])

    def test_stops_and_gaps(self):
        prices = np.array([[100,101,95,94,93],[104,105,98,96,120],[99,98,93,92,90]], float)
        ends = [1,2,3,4,5]
        labels = s.stop_paths(100,1,1,prices,0,ends,[102,103,97,95,115],[21,22,23,24,25],20)
        self.assertAlmostEqual(labels[0,4,0],1488)
        self.assertAlmostEqual(labels[1,4,0],-512)  # Next continuous open gaps through 97.5.
        self.assertAlmostEqual(labels[2,4,0],-112)  # Fill minute touches 99.
        self.assertEqual(labels[1,4,1],5)
        self.assertEqual(labels[1,4,2],3)
        short = s.stop_paths(100,-1,1,prices,0,ends,[102]*5,[21]*5,20)
        self.assertAlmostEqual(short[1,0,0],-262)
        prices[:,1] = np.nan
        broken = s.stop_paths(100,1,1,prices,0,ends,[102]*5,[21]*5,20)
        self.assertTrue(np.isnan(broken[1,2,0]))
        self.assertAlmostEqual(broken[2,2,0],-112)
        self.assertAlmostEqual(broken[0,2,0],188)
        for ts,nxt in [('2026-03-03 12:00:00','2026-03-03 13:01:00'),
                       ('2026-03-03 16:00:00','2026-03-04 09:30:00')]:
            b = w.Bar(ts,100,101,99,100,1)
            self.assertTrue(w.next_open(b,replace(b,ts=nxt),1).unfillable)

    def test_only_continuous_minutes_enter_stop_walk(self):
        clocks = [self.day+' '+t for t in ('12:00:00','13:01:00','16:00:00')]
        clocks += ['2026-03-05 09:31:00','2026-03-06 09:31:00','2026-03-09 09:31:00',
                   '2026-03-10 09:31:00']
        ticks = {ts:i for i,ts in enumerate(clocks)}
        rows = [(clocks[0], b'100,101,99,100,1'), (self.day+' 13:00:00', b'50,50,50,50,1'),
                (clocks[1], b'96,98,95,97,1'), (clocks[2], b'98,99,96,97,1'),
                ('2026-03-05 09:30:00', b'30,30,30,30,1')]
        rows.extend((ts, b'100,101,99,100,1') for ts in clocks[3:])
        with patch.object(w, 'bar_fields', return_value=rows) as loader:
            matrix = proto.minute_matrix('HK.00001', ticks, self.day)
        loader.assert_called_once_with('HK.00001','minute',stage='discovery',forward_prices=True,
                                       min_date=self.day)
        result = s.stop_paths(100,1,10,matrix[:,:3].T,0,[3,4,5,6,7],[97]*5,[21]*5,20)
        self.assertAlmostEqual(result[1,4,0], -412)  # 13:01 opening gap.
        self.assertAlmostEqual(result[2,4,0], -312)  # Neither non-continuous quote stops this path.

    def test_same_day_permutation_matches_independent_replay(self):
        # Distinct checkpoint prices stay with receivers; all option clauses travel together.
        rng = np.random.default_rng(41)
        nd, ns = 8, 4
        shape = (1, nd, ns, 5, 2)
        p = s.CheckpointPanel(rng.integers(0, 16, shape, dtype=np.uint8),
                              rng.integers(0, 10, shape, dtype=np.uint8),
                              np.arange(1, 1+np.prod(shape)).reshape(shape).astype(np.int32),
                              rng.integers(0, 16, (nd,ns,5), dtype=np.uint8))
        perm = rng.permuted(np.broadcast_to(np.arange(ns), (3, nd, ns)), axis=2)
        batch = list(s.replay(p, 0, range(5), permutations=perm))
        for draw in range(len(perm)):
            manual = replace(p, options=p.options[np.arange(nd)[:,None], perm[draw]])
            for batched, single in zip(batch, s.replay(manual, 0, range(5))):
                for many, one in zip(batched, single):
                    np.testing.assert_array_equal(many[draw], one[0])
        alternate = replace(p, options=15-p.options)
        before = list(s.replay(p, 0, range(5), ablated=range(5)))
        after = list(s.replay(alternate, 0, range(5), ablated=range(5)))
        for a,b in zip(before,after):
            for x,y in zip(a,b):
                np.testing.assert_array_equal(x,y)

    def test_grade_collapse_and_gates(self):
        baseline = dict(n=10, mean_bp=5, hit=.50)
        m = dict(n=10, filled=10, mean_bp=25, hit=.52, unfillable=.15, payoff=1.35,
                 burst=.20, blocks={'D1':(5,20), 'D2':(2,100), 'D3':(3,-10)})
        self.assertEqual(proto.admission(2,m,baseline), [True]*4)
        self.assertFalse(proto.admission(0,m,baseline)[1])
        self.assertFalse(proto.admission(2,dict(m,filled=86),baseline)[0])
        self.assertTrue(proto.collapse(m,dict(m,n=4)))
        self.assertTrue(proto.collapse(m,dict(m,hit=.51,burst=.19)))
        self.assertFalse(proto.collapse(m,dict(m,hit=.51,burst=.20)))

    def test_lint(self):
        for file in CODE.glob('w41_*.py'):
            self.assertEqual(lint_source_for_leakage(file.read_text(encoding='utf-8'),filename=file.name), [])


class RoundTwoTests(unittest.TestCase):
    def setUp(self):
        self.day, self.prior = '2026-04-10', '2026-04-09'
        self.calendar = {self.day,self.prior}
        self.band = {'otm_cv':(10,20), 'otm_pv':(10,20)}
        self.previous = dict(tot_oi_c=100, tot_oi_p=60, iv_c5=20, iv_p5=20)
        self.older = dict(tot_oi_c=70)
        self.row = dict(tot_oi_c=110, tot_oi_p=80, iv_c5=21, iv_p5=20, otm_cv=25, otm_pv=12,
                        has_1dte=1, dte1_cv=100, dte1_pv=50, otm_cd=1)
        self.spot = s.R2Spot(self.day,self.prior,100,True,True,True,True,2,1,'RANGE',.50)

    def options(self, row=None, iv=20, hv=30, rank=.35):
        return np.array(s.r2_options(self.row if row is None else row, self.previous, self.older,
                                     dict(iv=iv,hv=hv),self.band,rank))

    def votes(self, px, vwap, **kwargs):
        spot = replace(self.spot, **kwargs)
        return np.array(s.r2_spot_masks(spot,w.Bar(self.day+' 10:30:00',px,px,px,px,5),vwap,self.calendar))

    def test_r2_encoding_and_longs(self):
        self.assertEqual([s.signal_code(f,2) for f in s.R2_FAMILIES], ['BV2','BF2','BX2','SX2','SW2'])
        opts = self.options()
        self.assertEqual(s.grades(self.votes(102,101),opts).tolist(),[2,2,2,0,0])
        self.assertEqual(s.grades(self.votes(103,101,main=None),opts).tolist(),[1,0,2,0,0])
        self.assertEqual(s.grades(self.votes(103.01,101),opts).sum(),0)
        self.assertEqual(s.grades(self.votes(99,98),opts).tolist(),[0,2,0,0,0])
        self.assertEqual(s.grades(self.votes(102,101),self.options(rank=None))[0],0)
        self.assertEqual(s.grades(self.votes(102,101),self.options(dict(self.row,dte1_cv=50)))[2],0)
        self.assertEqual(s.grades(self.votes(102,101,breadth=.49),opts)[2],0)
        self.assertEqual(s.grades(self.votes(102,101),self.options(iv=None,hv=None,rank=None)).tolist(),
                         [0,0,2,0,0])  # Positive skew and observed main flow still suffice for BX.
        for alternate in (opts,self.options({}),np.full(5,31)):
            self.assertEqual(s.grades(self.votes(102,101),alternate,True).tolist(),[1,1,1,0,0])

    def test_r2_prior_session_and_rolling_endpoints(self):
        from datetime import date, timedelta
        calendar = [(date(2025, 12, 1) + timedelta(days=j)).isoformat() for j in range(65)]
        i = 62
        day, prior = calendar[i], calendar[i-1]
        bars = {d: w.Bar(d, 99, 102, 97, 99, 10) for d in calendar}
        bars[prior] = replace(bars[prior], close=100)
        opts = {d: dict(self.previous, otm_cv=10, otm_pv=5) for d in calendar}
        opts[prior] = self.row
        # Exactly 12 of the previous 60 IV observations are <= the donor day's IV.
        features = {d:{'iv':22, 'hv':30} for d in calendar}
        for d in calendar[i-61:i-49]:
            features[d]['iv'] = 19
        features[prior]['iv'] = 20
        market = w.MarketRegime('RANGE', .50, 166)
        def snapshot():
            spot = s.r2_prepare_spot(day, calendar, i, bars, 1, features[prior], market)
            masks = s.prior_options(day, i, calendar, opts, features, predicates=s.r2_options)
            return spot, masks
        initial = snapshot()
        self.assertTrue(initial[0].above_ma and initial[0].pullback and initial[0].rally)
        self.assertTrue(initial[1][0] & 4)  # Deep volatility discount exactly at the 20% boundary.
        features[day] = {'iv':0, 'hv':0}
        opts[day] = {}
        bars[day] = replace(bars[day], close=99999)
        self.assertEqual(snapshot(), initial)
        features[calendar[i-49]]['iv'] = 19
        self.assertFalse(snapshot()[1][0] & 4)

    def test_r2_short_branches(self):
        row = dict(self.row, tot_oi_c=98, otm_pv=15, iv_c5=20)
        opts = self.options(row,iv=30,hv=20)
        self.assertEqual(s.grades(self.votes(99,100),opts).tolist(),[0,0,0,2,2])
        self.assertEqual(s.grades(self.votes(99,100,near_high=False),opts)[4],1)
        self.assertEqual(s.grades(self.votes(99,100,near_high=False,main=-1),opts)[4],2)
        self.assertEqual(s.grades(self.votes(99,100,rally=False),opts)[4],1)
        self.assertEqual(s.grades(self.votes(99,100,near_high=False),
                                  self.options(dict(row,tot_oi_c=99)))[4],0)
        self.assertEqual(s.grades(self.votes(101,102),opts)[3],1)
        self.assertEqual(s.grades(self.votes(99,100,near_high=False),self.options(dict(row,otm_pv=21)))[4],2)

    def test_r2_clock_prefix_and_tie(self):
        minute_ids = [*range(571,721),*range(781,961)]
        stamps = [self.day+' '+s.clock(m) for m in minute_ids]
        bars = np.ones((len(stamps),5))*100
        bars[[14,59],:4] = 102
        bars[239,:4] = 98
        all_votes = list(s.r2_checkpoint_arrays(self.spot,stamps,bars,self.calendar))
        prefix = list(s.r2_checkpoint_arrays(self.spot,stamps[:60],bars[:60],self.calendar))
        self.assertEqual(all_votes[:len(prefix)],prefix)
        split = [(b.ts[-8:],v) for modes,b,v in all_votes if modes == (0,)]
        self.assertEqual([t for t,_ in split],['10:30:00','14:30:00'])
        self.assertEqual(split[0][1][3:],(0,0))
        self.assertEqual(split[1][1][:3],(0,0,0))
        sh = (1,1,1,5,1)
        p = s.CheckpointPanel(np.ones(sh,'B'),np.zeros(sh,'B'),np.ones(sh,'i'),np.ones((1,1,5),'B'))
        def picked():
            return next(s.replay(p,0,range(5),sides=s.R2_SIDES,priority=s.R2_PRIORITY))[1].item()
        self.assertEqual(picked(),3)
        p.clocks[:,:,:,3:] = 2
        self.assertEqual(picked(),0)

    def test_r2_stop_percentage_and_gates(self):
        import w41_discovery_r2 as r2
        prices = np.array([[100]*5,[101]*5,[98.9,98.9,98.9,98.9,98.7]])
        labels = s.stop_paths(100,1,1,prices,0,[1,2,3,4,5],[101]*5,[20]*5,20,round_two=True)
        self.assertAlmostEqual(labels[2,0,0],-112)
        self.assertAlmostEqual(labels[3,0,0],88)
        self.assertAlmostEqual(labels[3,4,0],-132)
        self.assertAlmostEqual(labels[3,4,3],1)
        m = dict(filled=15, hit=.55, mean_bp=40., unfillable=.15, burst=.1,burst2=.2,
                 blocks={'D1':(5,80.),'D2':(5,70.),'D3':(5,-30.)})
        b = dict(m,mean_bp=10.,hit=.54)
        perm = dict(p_mean=.05,p_hit=.4)
        self.assertEqual(r2.evaluate(m,b,perm,True,[m,m])['gates'],[True]*5)
        self.assertFalse(r2.evaluate(m,b,dict(p_mean=.051,p_hit=.051),True,[m,m])['gates'][2])
        self.assertFalse(r2.keep_grades(m,m))
        self.assertTrue(r2.keep_grades(m,dict(m,burst2=.21)))
