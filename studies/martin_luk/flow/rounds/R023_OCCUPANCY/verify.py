"""Check generated identities, snapshot membership and arithmetic against saved inputs."""
import json
import math
from pathlib import Path

from audit import HERE, ROOT, FLOW, POOL, STOPS, guard, read, sha, slot_admissible, write


def main():
    manifest = read(HERE/'manifest.json')
    state = read(FLOW/'state.json')
    inputs = (FLOW/state['rounds']['R023']['input_path']).resolve()
    guard(inputs)
    for path, expected in manifest['inputs'].items():
        assert sha(ROOT/path) == expected, path
    for path, expected in manifest['implementation_sha256'].items():
        assert sha(ROOT/path) == expected, path
    import numpy as np
    panel = {k:np.load(inputs/'selection-panel'/f'{k}.npy',mmap_mode='r') for k in ('days','codes','close')}
    di = {str(x):i for i,x in enumerate(panel['days'])}
    ci = {str(x):i for i,x in enumerate(panel['codes'])}
    assert max(di) == '2025-12-31'
    checks = {}
    for label in ('v5','L4','L1','D1'):
        source_label = 'L4' if label=='v5' else label
        source = read(FLOW/f'rounds/R023/work/selection-account-{source_label}.json')
        record = source['baseline' if label=='v5' else 'candidate']
        derived = read(HERE/f'audit-{label}.json')
        trades = {t['id']:t for t in derived['trades']}
        assert len(trades) == len(record['trades'])
        for i,saved in enumerate(record['trades']):
            t = trades[i]
            for key in ('code','kind','side','entry','exit','r','pnl','fill','stop','why','ret_invested','days'):
                assert t[key] == saved[key], (label,i,key)
            entry = next(e for e in saved['executions'] if e['action']=='entry')
            assert math.isclose(t['entry_amount'],entry['shares']*entry['price'])
        pool = [t for t in record['trades'] if t['kind'] in POOL]
        quality = derived['quality']
        assert sum(x['n'] for x in quality['monthly']) == len(pool)
        assert math.isclose(sum(x['sum_r'] for x in quality['monthly']),sum(t['r'] for t in pool),abs_tol=1e-9)
        snapshots = 0
        if label != 'D1':
            buckets = derived['occupancy']['buckets']
            assert sum(x['holding_days'] for x in buckets)==sum(t['days'] for t in record['trades'])
            for chain in derived['chains']:
                members=[trades[i] for i in chain['trades']]
                assert math.isclose(chain['sum_r'],sum(t['r'] for t in members),abs_tol=1e-9)
                for a,b in zip(members,members[1:]):
                    assert a['code']==b['code'] and a['why'] in STOPS and a['exit']<=b['entry']
            def check_snapshot(a):
                saved=record['attempts'][a['index']]
                for key in ('day','code','kind','reason','positions','held','new_longs','priority'):
                    assert a[key]==saved[key], (label,a['index'],key)
                actual=[]
                for h in a['holders']:
                    t=trades[h['trade_id']]
                    actual.append((t['code'],t['kind'],t['entry']))
                    price=float(panel['close'][di[a['day']],ci[t['code']]])
                    expected=t['side']*(price-t['fill'])/abs(t['fill']-t['stop'])
                    assert math.isclose(h['float_r'],expected,abs_tol=1e-9)
                assert actual==[(h['code'],h['kind'],h['entry']) for h in saved['held']]
            for s in derived['segments']:
                for a in s['first_attempts']+s['preceding_session_attempts']:
                    check_snapshot(a)
                    snapshots+=1
            blocked={a['index']:a for a in derived['blocked_timely']}
            rules=dict(max_open=11,max_new_long=4)
            for mechanism,witnesses in derived['bounds'].items():
                for w in witnesses:
                    a=blocked[w['index']]
                    assert a['missed_timely_fill'] and a['segment']==w['segment']
                    removed=set(w['removed_ids'])
                    assert slot_admissible(a,trades,removed,rules,reserve=mechanism!='c')
                    for i in removed:
                        t=trades[i]
                        if mechanism=='a':
                            assert i in {h['trade_id'] for h in a['holders']} and t['kind'] in POOL and not t['entry_active']
                        elif mechanism=='b':
                            assert i in {h['trade_id'] for h in a['holders']} and t['retry']
                        elif mechanism=='d':
                            assert not t['target_code'] and t['entry']==a['day']
                            assert any(k<a['index'] and x['reason']=='filled' and
                                (x['code'],x['kind'],x['day'])==(t['code'],t['kind'],t['entry'])
                                for k,x in enumerate(record['attempts']))
            if label=='L4':
                a=derived['segments'][0]['preceding_session_attempts'][0]
                assert a['day']=='2024-01-04' and a['reason']=='daily_long'
                assert {h['code'] for h in a['holders']}=={'US.ALT','US.KEEL','US.MARA','US.RIOT'}
                assert all(h['final_r']<0 for h in a['holders'])
        checks[label]=dict(trades=len(trades),pool_trades=len(pool),first_or_prior_snapshots=snapshots,status='passed')
        del source,record,derived,trades,pool
    report=(HERE/'REPORT_CN.md').read_text()
    for heading in ('Q1','Q2','Q3','Q4','Q5'):
        assert f'## {heading}' in report
    test_log=(HERE/'custody-tests.log').read_text()
    assert 'Ran 238 tests' in test_log and test_log.strip().endswith('OK')
    files=[p for p in HERE.iterdir() if p.suffix in ('.py','.json','.md') and p.name!='VERIFICATION.json']
    write('VERIFICATION.json',dict(status='passed',checks=checks,custody_tests=238,
        outputs_sha256={p.name:sha(p) for p in sorted(files)}))
    print(json.dumps(checks,ensure_ascii=False))


if __name__=='__main__':
    main()
