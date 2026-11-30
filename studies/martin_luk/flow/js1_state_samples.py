"""Report training market-day and combined-state stock-day counts for frozen JS1 cases."""
import os


def main():
    if os.environ.get('RFLOW_SELECTION_ONLY') != '1':
        raise RuntimeError('RFLOW_SELECTION_ONLY=1 required')
    import numpy as np
    from . import js1_system as J, js1_search as S, js_harness as H
    from .r041_search import windows
    Q = J.Q
    plan = Q.read(J.OUT/S.PLAN)
    assert S.source_pins() == plan['source_sha256']
    assert S.input_pins() == plan['input_sha256']
    results = Q.read(J.OUT/'results-regime.json')
    assert results['complete']
    H.ensure_cache()
    x = H.load_context()
    rows = {}
    for name, case in results['cases'].items():
        J.resources()
        spans = windows(case['selection']['fold'])
        mask = np.array([any(lo <= day <= hi for lo, hi in spans) for day in x['days']], bool)
        bound = x['regime_cache'].bind(case['theta'], mask)
        row = bound.summary()
        existing = case['profiles']['L2.8']['2']['regime_report']
        assert row['train_counts'] == existing['train_counts']
        assert row['shrinkage'] == existing['shrinkage']
        row.update(training_market_days=int(mask.sum()),
                   training_windows=spans, count_timing='Closing-state observations; execution uses previous-close state.')
        rows[name] = row
        del bound
        print('state samples', name, flush=True)
    Q.write('regime-samples.json', dict(rows=rows, complete=True,
            results_sha256=Q.sha(J.OUT/'results-regime.json'), source_sha256=Q.sha(__file__),
            note='Stock-day counts are correlated observations, not independent samples; shrinkage uses market-day counts.'))


if __name__ == '__main__':
    main()
