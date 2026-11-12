"""Describe how the daily-turnover selection changes the existing breadth input."""
import hashlib
import json
from pathlib import Path

import numpy as np

from studies.martin_luk import ie47_e1 as IE

ROUND=Path(__file__).resolve().parent


def digest(path):
    with path.open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()


def main():
    baseline=ROUND/'inputs/selection-inputs.json'
    replacement=ROUND/'work/selection-picks-D1.json'
    a=json.loads(baseline.read_text());b=json.loads(replacement.read_text())
    days=a['calendar']
    if len(a['counts'])!=len(days) or len(b['counts'])!=len(days):
        raise ValueError('pool counts differ from the selection calendar')
    prior=IE.regime_scale(a['qqq'],a['counts'],IE.E8['E8c'])
    revised=IE.regime_scale(a['qqq'],b['counts'],IE.E8['E8c'])
    rows={}
    for year in ('2024','2025'):
        ix=[i for i,day in enumerate(days) if day.startswith(year)]
        rows[year]={'days':len(ix),
                    'picks_changed':sum(a['picks'].get(str(i),[])!=b['picks'].get(str(i),[]) for i in ix),
                    'breadth_risk_scale_changed':sum(not np.isclose(prior[i],revised[i]) for i in ix),
                    'baseline_pool_median':float(np.median([a['counts'][i] for i in ix])),
                    'daily_pool_median':float(np.median([b['counts'][i] for i in ix]))}
    result={'ok':True,'years':rows,'source_sha256':{'baseline':digest(baseline),'daily_selection':digest(replacement)},
            'note':'E8 的公式未变；改选股后过滤池只数及其风险输入可能改变。'}
    out=ROUND/'daily-gate-audit.json'
    with out.open('x',encoding='utf-8') as stream:
        json.dump(result,stream,ensure_ascii=False,indent=2);stream.write('\n')
    print(json.dumps(result['years'],ensure_ascii=False))


if __name__=='__main__':main()
