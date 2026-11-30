"""Reconcile context summaries with the saved selection accounts and results."""
import argparse
import hashlib
import json
import math
from pathlib import Path

from studies.trader_replication.rflow import context

FLOW = Path(__file__).resolve().parent/'flow'


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream,'sha256').hexdigest()


def main(round_id):
    if not round_id.startswith('R') or not round_id[1:].isdigit():
        raise ValueError('expected a numbered round')
    folder=FLOW/'rounds'/round_id
    result=json.loads((folder/'result.json').read_text(encoding='utf-8'))
    plan=json.loads((folder/'plan.json').read_text(encoding='utf-8'))
    report=folder/'REPORT_CN.md'
    context.validate_report(report,plan)
    checks={}
    for name,item in result['candidates'].items():
        account=folder/'work'/f'selection-account-{name}.json'
        summary_path=folder/f'context-{name}.json'
        summary=json.loads(summary_path.read_text(encoding='utf-8'))
        if summary['sources']['account_sha256'] != digest(account):
            raise ValueError('context account SHA differs: '+name)
        rows={}
        for year in ('2024','2025'):
            expected=item['record']['annual'][year]
            n=sum(summary['groups'][f'{year}/year/{side}']['v4']['n'] for side in ('long','short'))
            monthly=[value for month,value in summary['monthly']['v4_equity_return'].items() if month.startswith(year)]
            factor=math.prod(1+value for value in monthly)
            ok=n==expected['trades'] and len(monthly)==12 and math.isclose(factor-1,expected['return'],rel_tol=1e-10,abs_tol=1e-10)
            rows[year]={'ok':ok,'trades':n,'annual_return':factor-1,'months':len(monthly)}
            if not ok:raise ValueError('context summary differs from result: '+name+' '+year)
        checks[name]={'account_sha256':digest(account),'summary_sha256':digest(summary_path),'annual':rows}
    out=folder/'context-audit.json'
    with out.open('x',encoding='utf-8') as stream:
        json.dump({'ok':True,'report_sha256':digest(report),'candidates':checks},
                  stream,ensure_ascii=False,indent=2,allow_nan=False);stream.write('\n')
    print('context audit passed:',', '.join(checks))


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('round')
    main(parser.parse_args().round)
