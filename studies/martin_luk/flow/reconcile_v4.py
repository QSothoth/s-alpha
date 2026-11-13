from pathlib import Path
import json
from studies.martin_luk import rflow_evaluator as E, rflow_shorts, wf02_joint, wf05_engine
from studies.martin_luk.flow.rounds.R003.reconciliation.recalculate import compare
from studies.martin_luk.workflow import capital
from studies.trader_replication.rflow import profile, rounds
F = Path('studies/martin_luk/flow').resolve()
s = rounds.state(F)
snap = profile.read(rounds.input_path(F, s['rounds']['R020'])/'selection-inputs.json')
assert snap['end'] == '2025-12-31' and max(snap['calendar']) <= snap['end']
cfg = profile.load(F, selection_only=True)
A = E.market(snap)
picks = {snap['calendar'][int(k)]: v for k,v in snap['picks'].items()}
rules = wf05_engine.Rules(**profile.read(F/'frozen/merge/R020_M2.json')['rules'])
rules = capital.candidate_rules(rules, cfg['capital'], cfg['capital']['acceptance_profile'])
longs, _, rules, metadata = wf02_joint.build(A, picks, rules)
longs = E.watch_book(A, longs, picks, snap.get('merge_watch_retry'))
longs, traces = E.rflow_daily.entry_overlays(A, longs, snap.get('merge_entry_overlay', {}), snap)
if 'entry-extension' in traces:
    A['_entry_rank'] = traces['entry-extension']
book, rules = rflow_shorts.build(A, snap['panel'], longs, rules, snap['short_mode'], max_daily=snap.get('short_daily_limit', 1))
actual, _ = E.simulate(A, book, rules, metadata, snap['end'])
saved = profile.read(F/'rounds/R020/work/selection-account-M2.json')['candidate']
overview = profile.read(F/'overview-account-v5.json')['account']
full = compare(saved, actual)
def project(template, value):
    if isinstance(template, dict): return {k: project(v, value[k]) for k,v in template.items()}
    if isinstance(template, list):
        if all(isinstance(x,dict) and x.get('action') == 'entry' for x in template):
            value = [v for v in value if v.get('action') == 'entry']
        return [project(x,y) for x,y in zip(template,value)] if len(template) == len(value) else value
    return value
summary = compare(overview, project(overview, actual))
print(json.dumps({'account':{k:v for k,v in full.items() if k != 'differences'},
                  'overview':{k:v for k,v in summary.items() if k != 'differences'},
                  'differences':(full['differences']+summary['differences'])[:5]},ensure_ascii=False),flush=True)
if not full['matched'] or not summary['matched']: raise SystemExit(1)
