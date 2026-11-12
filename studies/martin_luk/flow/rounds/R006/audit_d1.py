"""Reconcile the original daily-turnover control with D3's breadth ablation."""
import hashlib
import json
from pathlib import Path


ROUND = Path(__file__).resolve().parent
OLD = ROUND.parent/'R005/work'
NEW = ROUND/'work'


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def main():
    paths = {'d1_picks': OLD/'selection-picks-D1.json',
             'ablation_picks': NEW/'selection-picks-D3__ablation_2.json',
             'd1_account': OLD/'selection-account-D1.json',
             'ablation_account': NEW/'selection-account-D3__ablation_2.json'}
    data = {key: json.loads(path.read_text()) for key, path in paths.items()}
    checks = {key: data['d1_picks'][key] == data['ablation_picks'][key]
              for key in ('picks', 'counts', 'upstream_order')}
    prior, current = data['d1_account']['candidate'], data['ablation_account']['candidate']
    checks['account'] = prior == current
    if not all(checks.values()):
        raise ValueError('D1 and the breadth ablation differ')
    result = {'selection_end': '2025-12-31', 'checks': checks, 'trades': len(prior['trades']),
              'source_sha256': {key: digest(path) for key, path in paths.items()}}
    with (ROUND/'d1-reconciliation.json').open('x', encoding='utf-8') as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
