"""Check the preregistered extension gate against independent G1 books."""
from collections import Counter
import hashlib
import json
from pathlib import Path

import numpy as np

ROOT=Path(__file__).resolve().parents[5]
FLOW=ROOT/'studies/martin_luk/flow'
ROUND=FLOW/'rounds/R005'
BASE=FLOW/'rounds/R003/g1/S1/execution-2025-12-31/book.json'
CANDIDATE=ROUND/'g1/E1/execution-2025-12-31/book.json'
TRACE=ROUND/'g1/E1/execution-2025-12-31/stage-extension.npy'


def digest(path):
    with path.open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()


def main():
    original=json.loads(BASE.read_text()); filtered=json.loads(CANDIDATE.read_text())
    trace=np.load(TRACE,mmap_mode='r',allow_pickle=False)
    days=np.load(ROUND/'inputs/selection-panel/days.npy',mmap_mode='r',allow_pickle=False)
    if len(original)!=len(filtered) or len(original)!=len(days) or trace.shape[0]!=len(days):
        raise ValueError('book calendars differ')
    years={year:Counter() for year in ('2024','2025')}
    issues=[]
    for d,day in enumerate(days):
        year=str(day)[:4]
        if year not in years:continue
        before=[e for e in original[d] if e[2]>0]
        after=[e for e in filtered[d] if e[2]>0]
        key=lambda e:json.dumps(e,sort_keys=True,separators=(',',':'))
        expected=[]
        for order in before:
            x=float(trace[d,int(order[1])])
            if np.isfinite(x) and x<=1:expected.append(order)
        if Counter(map(key,expected))!=Counter(map(key,after)):
            issues.append(str(day))
        years[year].update({'long_before':len(before),'long_after':len(after),
                            'short_before':sum(e[2]<0 for e in original[d]),
                            'short_after':sum(e[2]<0 for e in filtered[d])})
    output={'ok':not issues,'different_days':issues,'years':years,
            'source_sha256':{'baseline_book':digest(BASE),'candidate_book':digest(CANDIDATE),'stage_trace':digest(TRACE)},
            'note':'仅比较候选选期独立 G1 订单簿，账户路径变化不归因于单笔。'}
    if issues:raise ValueError('extension gate book differs: '+str(issues[:5]))
    path=ROUND/'stage-gate-audit.json'
    with path.open('x',encoding='utf-8') as stream:
        json.dump(output,stream,ensure_ascii=False,indent=2);stream.write('\n')
    print(json.dumps({'ok':output['ok'],'years':output['years']},ensure_ascii=False))


if __name__=='__main__':main()
