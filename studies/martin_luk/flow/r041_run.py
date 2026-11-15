"""R041 offline ladder, bounded live retry memory and compact diagnostics."""
from collections import Counter
from dataclasses import asdict, replace
import argparse
import gc
import math
import resource
import statistics
import time

import numpy as np

from studies.martin_luk.flow import r040_fit as F, r041_orders as O

Q, P, R, L = F.Q, F.P, F.R, F.L
OUT = P.FLOW/'rounds/R041'
DEFAULT = dict(asdict(O.OrderPolicy(enabled=True)), source='union', list_size=5,
               retry_days=20, retry_max=0, trail='e9', trim_frac=.15, proof_add_max=1)
POLICY_KEYS = set(asdict(O.OrderPolicy()))


def setup():
    Q.OUT = OUT
    return F.prepare(Q.setup())


def shortlist(context, d, theta, retries=()):
    """Prior-night nominations, without using today's signal success or prices."""
    if d < 1:
        return []
    day = str(context['A']['days'][d-1])
    native = context['sources']['v5'][3].get(day, [])
    likelihood = context['ranked'].get(day, [])
    choices = {'native': native, 'likelihood': likelihood,
               'union': native+likelihood, 'retry': []}
    primary = list(dict.fromkeys(choices[theta['source']]))[:theta['list_size']]
    return list(dict.fromkeys(primary+list(retries)))


class DayOrders:
    def __init__(self, context, rules, theta, level, window=None, targets=None, metadata=None):
        self.context, self.A, self.rules = context, context['A'], rules
        self.theta, self.level, self.window, self.targets = theta, level, window, targets
        self.policy = O.OrderPolicy(**{k: theta[k] for k in POLICY_KEYS})
        self.metadata = metadata if metadata is not None else {}
        self.days = list(map(str, self.A['days']))
        self.ci = {str(c): j for j,c in enumerate(self.A['codes'])}
        self.di = {s: i for i,s in enumerate(self.days)}
        self.watched, self.counts, self.resolved, self.stats = {}, Counter(), {}, Counter()
        self.seen = 0

    def __call__(self, d, orders, positions, trades):
        if self.window and not self.window[0] <= self.days[d] <= self.window[1]:
            self.seen = len(trades)
            self.watched.clear()
            self.counts.clear()
            return []
        # Opening exits already appear in trades: defer them to the next night.
        while self.seen < len(trades) and trades[self.seen]['exit'] < self.days[d]:
            t = trades[self.seen]
            self.seen += 1
            if t['side'] < 0:
                continue
            code = t['code']
            self.watched.pop(code, None)
            self.counts[code] = self.counts[code]+1 if t['kind'].startswith('r041_retry_') else 0
            if t['why'] in L.STOPS | {'stop_day0'}:
                self.watched[code] = self.di[t['exit']]
        retries = []
        for code, stopped in list(self.watched.items()):
            j = self.ci[code]
            if (d-stopped > self.theta['retry_days'] or
                    not self.A['e9'][d-1,j] > self.A['e21'][d-1,j]):
                del self.watched[code]
                self.counts.pop(code, None)
            elif (d > stopped and (not self.theta['retry_max'] or
                                  self.counts[code] < self.theta['retry_max'])):
                retries.append(code)
        names = (list(self.targets.get(d, [])) if self.targets is not None else
                 shortlist(self.context, d, self.theta))
        primary = set(names)
        names = list(dict.fromkeys(names+sorted(retries)))
        if self.level == 1:
            names = [c for c in names if c in self.context['names']]
        result = [e for e in orders if e[2] < 0 and (self.level != 1 or
                  str(self.A['codes'][e[1]]) in self.context['names'])]
        for rank, code in enumerate(names):
            if code not in self.ci:
                continue
            plan = O.pending(self.A,d,self.ci[code],self.policy)
            self.stats['planned'] += 1
            if plan is None:
                self.stats['missing_prior'] += 1
                continue
            order, reason = O.resolve(self.A,d,plan,self.policy,self.rules,rank)
            self.stats[reason] += 1
            if order is not None:
                if code not in primary:
                    order = (*order[:5], order[5].replace('r041_', 'r041_retry_'), *order[6:])
                result.append(order)
                self.metadata[code,self.days[d]] = dict(origin=self.days[d-1],observed=self.days[d-1],attempt=1)
        self.resolved[d] = result
        return result


def run_account(context, theta=None, lev='L2.8', level=2, window=None):
    if theta is not None and not theta['enabled']:
        theta = None
    if theta is None and level != 0:
        ac,rules,book,elapsed = F.run_account(context,lev=lev,level=level,window=window)
        return ac,rules,book,elapsed,context['A'],{}
    A,snap,cfg = (context[k] for k in ('A','snap','cfg'))
    source,meta,base,picks = context['sources']['U']
    rules = R.capital.candidate_rules(L.X.policy(base,'PE'),cfg['capital'],lev)
    if level == 0:
        A = P.with_etf(A)
        rules = P.close_short_rules(rules)
        native = context['sources']['H4'][0]
        source,meta = P.full_book(A,snap,native,context['sources']['H4'][1],context['rows'])
        A['_focus_picks'] = context['sources']['H4'][3]
    if theta is None:
        source = L.E.retry_book(A,source,snap['legs'],'PE')
        book = P.execution_book(A,source,rules,'D25')
        gate = L.E.RetryFilter(A,snap['legs'],'PE')
        tick = time.perf_counter()
        ac,_ = R.E.simulate(A,book,rules,meta,snap['end'],close_book_filter=gate)
    else:
        A = {k:v for k,v in A.items() if k != '_entry_rank'}
        meta = dict(meta)
        rules = replace(rules,intraday_kinds=tuple(set(rules.intraday_kinds)|set(O.INTRADAY)),
                        trail=theta['trail'],trim_frac=theta['trim_frac'],proof_add_max=theta['proof_add_max'])
        # Existing short supply/management is frozen. Long orders are resolved live.
        book = [[e for e in row if e[2]<0] for row in source]
        targets = None
        if level == 0:
            targets = {}
            for g in snap['legs']:
                targets.setdefault(g['first'], []).append(g['code'])
            for row in context['rows']:
                if row['entry_date'] and row['side']=='long':
                    targets.setdefault(list(map(str,A['days'])).index(row['entry_date']), []).append('US.'+row['ticker'])
        local = dict(context,A=A)
        gate = DayOrders(local,rules,theta,level,window,targets,meta)
        tick = time.perf_counter()
        ac,_ = R.E.simulate(A,book,rules,meta,window[1] if window else snap['end'],
                           day_book_filter=gate,conservative_close_day0=True)
    elapsed = time.perf_counter()-tick
    resolved = [gate.resolved.get(d,[]) for d in range(len(book))]
    return ac,rules,resolved,elapsed,A,dict(getattr(gate,'stats',{}))


def widths(ac, year):
    values = sorted((t['fill']-t['stop'])/t['fill'] for t in ac['trades']
                    if t['side']>0 and t['entry'].startswith(year))
    return dict(n=len(values), quantiles=dict(zip(('min','p10','p25','p50','p75','p90','max'),
        map(float,np.quantile(values,[0,.1,.25,.5,.75,.9,1]))))) if values else dict(n=0,quantiles={})


def detailed(context, theta, lev, level, save=None):
    ac,rules,book,elapsed,A,stats = run_account(context,theta,lev,level)
    A['_focus_picks'] = context['sources']['H4' if level==0 else 'U'][3]
    row = F.detailed(A,context['snap'],context['cfg'],ac,rules,book)
    row.update(seconds=elapsed,order_counts=stats,
               stop_widths={y:widths(ac,y) for y in Q.YEARS})
    if save:
        Q.write('work/'+save+'.json',dict(account=ac,rules=asdict(rules)))
    del ac,book
    gc.collect()
    return row


def diagnosis():
    context = setup()
    result = {}
    for lev in ('L1','L2','L2.8'):
        for name,theta in [('close',None)]+[(k,dict(DEFAULT,kind=k)) for k in ('breakout','ema9','ema21','ep')]:
            levels = {}
            for level in (0,1,2):
                row = detailed(context,theta,lev,level, f'{name}-{lev}-{level}' if lev=='L2.8' else None)
                if name == 'close':
                    expected = Q.read(P.FLOW/'rounds/R039/execution.json')['RU'][lev][str(level)]
                    for key in ('score','measured'):
                        diffs = list(P.D.D.D.Q.differences(row[key],expected[key]))
                        assert not diffs,(lev,level,key,diffs[:5])
                    if level == 2:
                        reference = Q.read('/root/replication-jobs/r039-audit/independent/B_RU-'+lev+'-2_account.json')
                        reference = reference.get('account',reference)
                        import json
                        reference = json.loads(json.dumps(reference).replace('"audit_watch_retry"','"r039_retry"'))
                        assert row['account_sha256']==Q.digest(reference),lev
                levels[str(level)] = row
                print(name,lev,level,row['score']['score'],row['layers']['annual']['all']['counts']['capture'],flush=True)
            result.setdefault(name,{})[lev] = levels
            Q.write('diagnosis.json',result)
    Q.write('diagnosis_checks.json',dict(frozen_inputs=context['pins'],ledger_sha256=context['ledger_sha'],
        default=DEFAULT,rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024,
        disabled_matches_R039=True,g1={},holdout=None))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action',choices=('diagnosis',))
    globals()[parser.parse_args().action]()
