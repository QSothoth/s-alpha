from datetime import date,timedelta
import gzip
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

CODE = Path(__file__).resolve().parents[1]/'code'
sys.path.insert(0,str(CODE))
import w41_data as w
import w41_r3 as r
import w41_signals as rules
import w41_system as system
import w41_validate as val
from signal_verify_v2 import lint_source_for_leakage


class ValidationTests(unittest.TestCase):
    def test_two_trial_append_only_budget(self):
        with TemporaryDirectory() as temp:
            ledger=Path(temp)/'ledger.jsonl'
            val.claim_trial(ledger,system.PIN)
            first=ledger.read_bytes()
            val.claim_trial(ledger,'2'*64,['BW'])
            both=ledger.read_bytes()
            self.assertTrue(both.startswith(first))
            self.assertEqual(len(both.splitlines()),val.MAX_VAL_TRIALS)
            val.claim_trial(ledger,'2'*64,['BW'])
            val.claim_trial(ledger,system.PIN)
            with self.assertRaisesRegex(w.StageIsolationError,'Validation trial budget exhausted: max_trials=2'):
                val.claim_trial(ledger,'3'*64)
            self.assertEqual(both,ledger.read_bytes())
            ledger.write_text('{}\n',encoding='utf-8')
            with self.assertRaisesRegex(w.StageIsolationError,'Invalid validation ledger'):
                val.claim_trial(ledger,system.PIN)

    def test_sealed_argument_precedes_io(self):
        with patch.object(system,'frozen',side_effect=AssertionError('premature IO')):
            with self.assertRaises(w.SealedTestAccessError):
                system.emit_signals_as_of(w.SEALED_TEST_START+' 14:31:00')

    def test_fingerprint_and_legend(self):
        self.assertEqual(system.frozen_r2()['config_sha256'],system.PIN)
        entries=system.legend(r.FAMILIES,{'families':r.configuration()})
        self.assertEqual(len(entries),10)
        for code,entry in entries.items():
            self.assertRegex(code,r'^[BS][WFX][12]$')
            self.assertEqual(entry['entry_rule'],system.entry_rule(entry['checkpoint']))
        if r.CONFIG.exists():
            spec=r.frozen()
            self.assertEqual(system.LEGEND,system.legend(system.final_families(),spec))

    def test_survival_boundaries(self):
        base = dict(hit=.60,mean_bp=30.)
        def gates(n,win,mean):
            return val.survival(dict(filled=n,hit=win,mean_bp=mean),base)
        self.assertEqual(gates(5,.5,31.),[True]*3)
        self.assertEqual(gates(4,.6,30.),[False,True,False])
        self.assertEqual(gates(5,.61,0.),[True,False,True])

    def test_r3_options_and_missingness(self):
        band={'otm_cv':(10,20),'otm_pv':(10,20),'s_otm_pv':(5,10)}
        old=dict(tot_oi_c=100,tot_oi_p=100,iv_c5=20,iv_p5=20,has_1dte=0)
        last=dict(old,tot_oi_c=110,tot_oi_p=150,tot_vol=100,otm_cv=31,otm_pv=15,
                  s_otm_pd=1,s_otm_pv=11,tot_pd=1,tot_cd=-1,has_1dte=1)
        def masks(iv,hv,**change):
            return r.options([old,old,old,last|change],dict(iv=iv,hv=hv),band)
        self.assertEqual(rules.grades(13,masks(18,20)[0]),2)
        self.assertEqual(rules.grades(5,masks(18,20)[1]),2)
        self.assertEqual(rules.grades(9,masks(20,20)[2]),2)  # SW wall with spot outflow
        self.assertEqual(rules.grades(6,masks(20,20,tot_oi_c=98)[2]),2)  # SW unwind
        self.assertEqual(rules.grades(5,masks(19,20,iv_c5=19)[3]),2)
        self.assertEqual(rules.grades(5,masks(21,20)[4]),2)  # SX range
        self.assertEqual(rules.grades(10,masks(21,20,otm_pv=48)[4]),2)  # SX down
        for invalid in (masks(None,20),masks(19,None),masks(19,0),masks(19,20,tot_vol=99),
                        r.options([None,old,old,last],dict(iv=19,hv=20),band),
                        r.options([old]*3+[last],dict(iv=19,hv=20),{})):
            self.assertEqual(invalid,(0,)*5)
        crossed=rules.grades(2,masks(21,20)[4])
        self.assertEqual(crossed,0)  # a donor range condition cannot admit a receiver down branch

    def test_r3_spot_regime_flow_and_session(self):
        prior,day='2026-01-05','2026-01-06'
        dates=[prior,day]
        from dataclasses import replace
        a=r.Spot(day,prior,100,95,10,6,True,True,None,None,'RANGE',.50)
        def vote(a,clock,px,vwap):
            return r.spot_masks(a,w.Bar(day+' '+clock,px,px,px,px,50),vwap,dates)
        am,pm=r.TIMES
        v=vote(a,am,101,100)
        self.assertEqual((v[0]&3,v[1]&3),(1,0))
        self.assertEqual(vote(replace(a,breadth=.49),am,101,100)[:2],(0,0))
        self.assertEqual(vote(replace(a,main=1,super_flow=1,pullback=5),am,101,100)[:2],(0,5))
        self.assertEqual(vote(a,am,103,100)[:2],(0,0))
        self.assertEqual(vote(a,pm,99,100)[2]&3,3)
        self.assertEqual(vote(replace(a,regime='UP'),pm,99,100)[2]&3,0)
        bear=replace(a,regime='DOWN',ma20=105,main=-1,super_flow=-2)
        self.assertTrue(vote(bear,am,99,100)[3]&1)
        self.assertEqual(vote(replace(bear,main=None),am,99,100)[3],0)
        self.assertEqual(vote(bear,am,99,100)[4]&3,2)
        self.assertEqual(vote(bear,pm,99,100)[4],0)
        self.assertEqual(a.main,None)

    def test_raw_prefix_pending_fill(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            for dirname in ('daily','index','features','bars_1m'):
                (root/dirname).mkdir()
            symbols = [f'HK.{i:05d}' for i in range(1,167)]
            indices = ['HK.800000','HK.800700']
            (root/'manifest.json').write_text(json.dumps(dict(universe_symbols=symbols,indices=indices)),encoding='utf-8')
            start = date(2025,10,1)
            days = [(start+timedelta(days=i)).isoformat() for i in range(160)
                    if (start+timedelta(days=i)).weekday()<5]
            today,prior = days[-1],days[-2]
            def csv(path,content):
                with gzip.open(path,'wt',encoding='utf-8') as out:
                    out.write(content)
            header = 'time_key,open,high,low,close,volume\n'
            daily = header+''.join(f'{d},{100+i},{105+i},{99+i},{101+i},100\n' for i,d in enumerate(days))
            for symbol in indices:
                csv(root/'index'/f'{symbol}_daily.csv.gz',daily)
            for col,symbol in enumerate(symbols):
                csv(root/'daily'/f'{symbol}.csv.gz',daily)
                features = {d:dict(iv=20 if d==prior else 30,hv=40) for d in days} if col==0 else {}
                (root/'features'/f'{symbol}_daily.json').write_text(json.dumps(features),encoding='utf-8')
            hk = {d:dict(otm_cv=30 if d==prior else 10,tot_oi_c=101 if d==prior else 100,
                         iv_c5=21,iv_p5=20,tot_vol=200,tot_oi_p=300 if d==prior else 100) for d in days if d>=w.DISCOVERY_START}
            csv(root/'hkex_otm_daily_all.json.gz',json.dumps({symbols[0]:hk}))
            previous = 101 + len(days)-2
            rows = []
            for m in [*range(571,721),*range(781,872)]:
                px = previous + int(m>=630)
                rows.append(f'{today} {rules.clock(m)},{px},{px},{px},{px},100\n')
            csv(root/'index'/'HK.800000_1m.csv.gz',header+''.join(rows))
            def minute_file(lines):
                csv(root/'bars_1m'/f'{symbols[0]}.csv.gz','code,'+header+''.join(symbols[0]+','+r for r in lines))
            minute_file(rows)
            def emit(t):
                with patch.object(system,'frozen',return_value={'families':r.configuration()}):
                    return system._emit_frozen_families_as_of(today+' '+t,families=['BW'],root=root)
            self.assertEqual(emit('10:29:00'),[])
            pending, = emit('10:30:00')
            self.assertEqual((pending.code,pending.entry_ts,pending.entry_open,pending.unfillable_reason),
                             ('BW2',None,None,None))
            filled, = emit('10:31:00')
            self.assertEqual(filled.entry_ts,today+' 10:31:00')
            self.assertEqual(filled.entry_open,previous+1)
            self.assertEqual(emit('14:30:00'),[filled])
            minute_file([row for row in rows if '10:31:00' not in row])
            missing, = emit('10:31:00')
            self.assertEqual(missing.unfillable_reason,'missing_minute')
            self.assertEqual(emit('10:30:00'),[pending])

            # A range expiry with an expensive call wall produces only an afternoon vote.
            for row in hk.values():
                row.update(has_1dte=1,otm_pv=5)
            csv(root/'hkex_otm_daily_all.json.gz',json.dumps({symbols[0]:hk}))
            (root/'features'/f'{symbols[0]}_daily.json').write_text(
                json.dumps({prior:dict(iv=50,hv=40)}),encoding='utf-8')
            minute_file([line if '14:30:00' not in line else
                         f'{today} 14:30:00,{previous-1},{previous-1},{previous-1},{previous-1},100\n'
                         for line in rows])
            with patch.object(system,'frozen',return_value={'families':r.configuration()}), patch.object(
                    w,'market_regime',return_value=type('Market',(),dict(label='RANGE',breadth=.52))()):
                def afternoon(t):
                    return system._emit_frozen_families_as_of(today+' '+t,families=['SX'],root=root)
                self.assertEqual(afternoon('14:29:00'),[])
                self.assertIsNone(afternoon('14:30:00')[0].entry_open)
                self.assertEqual(afternoon('14:31:00')[0].entry_open,previous+1)

    def test_purge_poison_does_not_change_public_signals_or_validation_inputs(self):
        start=date(2026,3,30)
        calendar=[(start+timedelta(days=i)).isoformat() for i in range(88)
                  if (start+timedelta(days=i)).weekday()<5]
        silent={d for d in calendar if w.INTERNAL_PURGE_START<=d<=w.INTERNAL_PURGE_END}
        checks=['2026-05-21','2026-06-03','2026-06-08']
        active=['2026-05-13',*checks]
        syms=[f'HK.{i:05d}' for i in range(1,167)]
        symbol=syms[0]
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            for folder in ('index','daily','features','bars_1m'):
                (root/folder).mkdir()
            indices=['HK.800000','HK.800700']
            (root/'manifest.json').write_text(json.dumps(dict(universe_symbols=syms,indices=indices)),encoding='utf-8')
            def gz(path,text):
                with gzip.open(path,'wt',encoding='utf-8') as out:
                    out.write(text)
            header='time_key,open,high,low,close,volume\n'
            mins=[]
            for d in active:
                price=100+calendar.index(d)
                for j in range(61):
                    px=price+int(j>=59)
                    mins.append(f'{d} {rules.clock(571+j)},{px},{px},{px},{px},10\n')
            gz(root/'index'/'HK.800000_1m.csv.gz',header+''.join(mins))
            gz(root/'bars_1m'/f'{symbol}.csv.gz','code,'+header+''.join(symbol+','+line for line in mins))
            for sym in syms[1:]:
                (root/'features'/f'{sym}_daily.json').write_text('{}',encoding='utf-8')
            def observe(poison):
                daily=header
                features,hk={},{}
                for i,d in enumerate(calendar):
                    px=poison if d in silent else 100+i
                    daily+=f'{d},{px},{px+6},{px-1},{px+1},999\n'
                    features[d]=dict(iv=poison if d in silent else 15,hv=35,main_in_flow=px)
                    hk[d]=dict(tot_vol=300,otm_cv=px,tot_oi_c=100,tot_oi_p=500 if d=='2026-05-12' else 100,
                               iv_c5=22,iv_p5=21)
                for idx in indices:
                    gz(root/'index'/f'{idx}_daily.csv.gz',daily)
                for sym in syms:
                    gz(root/'daily'/f'{sym}.csv.gz',daily)
                (root/'features'/f'{symbol}_daily.json').write_text(json.dumps(features),encoding='utf-8')
                gz(root/'hkex_otm_daily_all.json.gz',json.dumps({symbol:hk}))
                data=system.MarketInputs(root,'internal_val')
                self.assertTrue(silent<=set(data.calendar))
                hist=data.history[symbol]
                bars={b.ts:b for b in hist}
                feat=data.features(symbol)
                self.assertFalse(silent & (bars.keys()|feat.keys()|data.hk[symbol].keys()))
                for d in checks:
                    prior=calendar[calendar.index(d)-1]
                    self.assertIsNone(w.atr14(hist,d,data.calendar),'ATR spliced across silent sessions')
                    self.assertIsNone(w.above_ma20(hist,d,prior,data.calendar),'MA20 spliced across silent sessions')
                    self.assertIsNone(w.hkex_baselines(prior,data.calendar,data.hk[symbol])['otm_cv'])
                    opts,atr,spot=data.context(symbol,d,bars,feat)
                    self.assertEqual((opts,atr,spot),((0,)*5,None,None),'Invalid post-purge feature context')
                later=calendar[calendar.index('2026-05-21')+20]
                self.assertTrue(w.above_ma20(hist,later,calendar[calendar.index(later)-1],data.calendar))
                self.assertIsNotNone(w.atr14(hist,later,data.calendar))
                ledgers=[system.emit_signals_as_of(d+' 14:31:00',root=root) for d in checks]
                self.assertTrue(all(e.code in system.LEGEND for ledger in ledgers for e in ledger))
                self.assertTrue(all(e.signal_ts[:10]=='2026-05-13' for ledger in ledgers for e in ledger))
                if 'BW2' in system.LEGEND:
                    self.assertTrue(all(ledger for ledger in ledgers),'Missing Discovery positive control')
                return ledgers
            self.assertEqual(observe(7),observe(10**12),'Purge values changed the public prefix ledger')

    def test_public_entry_rejects_family_override(self):
        with self.assertRaises(TypeError,msg='Public entry point allowed a pruned family override'):
            system.emit_signals_as_of('2026-05-21 14:30:00',families=['BF'])
        with patch.object(system,'_emit_frozen_families_as_of',return_value=[]) as private:
            system.emit_signals_as_of('2026-05-21 14:30:00')
            self.assertEqual(private.call_args.kwargs['families'],system.final_families())

    def test_historical_archives(self):
        for filename,expected in (
            ('W41_R3_AUDIT_SOURCES.json','715b6aede8b73b901caa5b25123f663cbe3e3b4d7c76793e9b2041a90cec9e23'),
            ('W41_R3_PRE_PURGEFIX_SUMMARY.json','0da30ec88c26bbd84ce34314dc619cf699fcb6243f2db00711c06c0d860446c3'),
            ('W41_R3_PRE_PURGEFIX_VALIDATION.md','09abcd81c3978d3a9da7953354d7774ee1f114d0d65837917b3ff7aaa7d5a9df'),
            ('W41_PREREGISTRATION_CN.md','27ed4b2364b4a0e11835a4d0489d938d1aa1be443cd550af99fd17468a657bcc'),
            ('W41_DISCOVERY_PROTOTYPE.md','b8ca470c1c990fba327d3a431ccdd4a7b3bb4c86cb966b5b689ccc48e34750bc'),
            ('W41_DISCOVERY_PROTOTYPE_SUMMARY.json','3dc45130820e2ab5a475827710f79239f8b2d659c4b24131328e5ec12e34063c'),
            ('W41_PREREG_R2_CN.md','c36875ed67a2d54a8a5e0ee8689b4945a3762c0a412fa0a0e3de1570055b3869'),
            ('W41_DISCOVERY_R2.md','2a9a0e05375a4d91d7e51396e96285e2b4da441648535217831f452200912558'),
            ('W41_DISCOVERY_R2_SUMMARY.json','e29e765715feef885939b9f69bed8f49859e5b7b380cc88b290617ec1e35c2bd'),
            ('W41_FROZEN_DISCOVERY_CONFIG.json','5825ebd18c11ebc9564f26dca61dfb3fe6f53f5a6b38d2264ebfde17db5f791a'),
            ('W41_FROZEN_R3_CONFIG.json','b183295c7af0165cb57e8429aac8de607da57dcdd0a2c0e08c36bc2d7a20f380'),
            ('W41_DISCOVERY_R3_SUMMARY.json','3614d2f6604874ed1e84091ac95e741f5242a217db785f5fcd259b9d92ba3c71'),
            ('W41_VALIDATION_LEDGER.jsonl','43898d59b33548fd7c4ccc117941e43412ad0f1b74c1d6d98e77d077316f3f4b'),
            ('W41_R2_FINAL_SUMMARY.json','261397faea944385125ad18e521e0384c82a167d7e5367e257823826b54ef1ca'),
            ('W41_R2_INTERNAL_VALIDATION.md','5c606a5db6b92270db920ecc0c593e7dccf1cd0717e682e825c4e9484ac4fce1')):
            self.assertEqual(hashlib.sha256((system.NOTES/filename).read_bytes()).hexdigest(),expected)

    def test_published_trial_matches_freeze(self):
        final=json.loads(system.FINAL.read_text(encoding='utf-8'))
        if final.get('round')!='W41-R3':
            self.skipTest('R3 validation has not published the final ledger')
        spec=r.frozen()
        trials=[json.loads(line) for line in val.LEDGER.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(len(trials),2)
        self.assertEqual(trials[0],val.R2_TRIAL)
        self.assertEqual(trials[1]['config_sha256'],spec['config_sha256'])
        self.assertEqual(final['config_sha256'],spec['config_sha256'])
        expected={k for k,v in final['validation_decisions'].items() if all(v['gates'])}
        self.assertEqual(set(final['surviving_families']),expected)
        self.assertEqual(len({v['cut_ts'] for v in final['prefix_audit']}),20)
        self.assertEqual(set(v['block'] for v in final['prefix_audit']),set(w.BLOCKS))
        self.assertFalse(any(v['mismatches'] for v in final['prefix_audit']))
        self.assertEqual(set(final['legend']),set(system.LEGEND))
        self.assertTrue(set(final['legend'])<={ex['code'] for ex in final['examples']})
        self.assertEqual(final['permutation_draws'],1000)
        for period,days in zip(val.PERIODS,(97,55,152)):
            portfolio=final['periods'][period]['portfolio']
            self.assertEqual(portfolio['active_signal_days']+portfolio['zero_signal_days'],days)
            if portfolio['n']:
                self.assertLessEqual(portfolio['wilson_adj_lower'],portfolio['wilson95_lower'])
        self.assertLess(system.FINAL.stat().st_size,48000)
        self.assertLess(final['ru_maxrss_mb'],450)

    def test_published_prefix_clock_pairs(self):
        final=json.loads(system.FINAL.read_text(encoding='utf-8'))
        self.assertEqual(final.get('audit_revision'),'purgefix-1','Expected corrected raw-stream audit')
        cuts={row['cut_ts']:row['n'] for row in final['prefix_audit']}
        self.assertTrue(any(t.endswith('20:29:59') and t[:11]+'20:30:00' in cuts for t in cuts),
                        'Missing same-session pre/post daily-release pair')
        changes=[]
        for ts,n in cuts.items():
            if ts[11:] not in r.TIMES:
                continue
            before,after=ts[:14]+'29:00',ts[:14]+'31:00'
            if before in cuts and after in cuts and n>cuts[before]:
                changes.append(ts)
                self.assertEqual(n,cuts[after],'Fill resolution must not duplicate an existing signal')
        self.assertTrue(changes,'No real emission was covered by three consecutive prefix cuts')
        self.assertTrue(all(count==0 for count in (row['mismatches'] for row in final['prefix_audit'])))

    def test_w41_source_lint(self):
        for path in CODE.glob('w41_*.py'):
            self.assertEqual(lint_source_for_leakage(path.read_text(encoding='utf-8'),filename=path.name),[])
