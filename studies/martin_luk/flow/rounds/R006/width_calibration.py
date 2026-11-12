"""Choose the preregistered turnover gate using 2024 pool width only."""
import json
from pathlib import Path
import resource
import tempfile

import numpy as np

from studies import trader_data
from studies.martin_luk import ie47_e1 as IE, rflow_daily
from studies.trader_replication import ie_factor_library as lib
from studies.trader_replication.rflow import rounds


FLOW = Path(__file__).resolve().parents[2]
SOURCE = FLOW/'rounds/R005'
OUTPUT = Path(__file__).with_name('width-calibration.json')


def main():
    resource.setrlimit(resource.RLIMIT_AS, (850*1024*1024, 850*1024*1024))
    inputs = SOURCE/'inputs'
    state = rounds.state(FLOW)
    pins = state['rounds']['R005']['input_sha256']
    names = ['selection-inputs.json', 'daily/us/bars_raw.csv.gz', 'daily/us/actions.csv.gz']
    names += [f'selection-panel/{name}.npy' for name in
              ('days', 'codes', 'open', 'high', 'low', 'close', 'volume', 'raw_close', 'turnover')]
    if any(rounds.digest(inputs/name) != pins[name] for name in names):
        raise ValueError('recorded selection input changed')
    snapshot = json.loads((inputs/'selection-inputs.json').read_text())
    end = sum(day <= '2024-12-31' for day in snapshot['calendar'])
    days = snapshot['calendar'][:end]
    panel = {name: np.load(inputs/'selection-panel'/f'{name}.npy', mmap_mode='r', allow_pickle=False)
             for name in ('days', 'codes', 'open', 'high', 'low', 'close', 'volume', 'raw_close', 'turnover')}
    panel = {key: value if key == 'codes' else value[:end] for key, value in panel.items()}
    if list(map(str, panel['days'])) != days:
        raise ValueError('panel calendar differs')
    with tempfile.TemporaryDirectory(prefix='r006-width-') as tmp:
        rflow_daily.cut_support(inputs/'daily', Path(tmp)/'daily', '2024-12-31')
        ds = trader_data.FolderDataset(Path(tmp)/'daily', 'us')
        history = IE.history_panel(panel, ds)
        shape = panel['close'].shape
        adr, low20 = (np.full(shape, np.nan, np.float32) for _ in range(2))
        for j in range(shape[1]):
            c, h, low = (panel[key][:, j].astype(float) for key in ('close', 'high', 'low'))
            valid = np.flatnonzero(np.isfinite(c) & (c > 0))
            scale = 100/c[valid[0]] if len(valid) else 1.
            c, h, low = c*scale, h*scale, low*scale
            adr[:, j] = lib.roll(lib.divide(h, low)-1, 20)
            low20[:, j] = lib.divide(c, lib.roll(c, 20, 'min'))-1
        widths = {cut: [] for cut in (50, 60, 70, 80)}
        with rflow_daily.daily_inputs(panel, snapshot['qqq'][:end]):
            turnover, _ = IE.SP.option_volume(panel['codes'], days, 'frozen')
            for t, day in enumerate(days):
                if not day.startswith('2024'):
                    continue
                a, b = IE.completed_week(days, t)
                if day < snapshot['selection_profile']['first_signal'] or b is None or b < 21:
                    for values in widths.values():
                        values.append(0)
                    continue
                with np.errstate(all='ignore'):
                    dollar = panel['close'][b].astype(float)*panel['volume'][a:b+1].astype(float).sum(0)
                    gain = panel['close'][b].astype(float)/panel['close'][b-21].astype(float)-1
                scope = np.flatnonzero((dollar > 3e8) & np.isfinite(gain) & np.isfinite(panel['close'][t])
                                       & (panel['close'][t] > 0))
                raw = np.column_stack([x[t, scope] for x in (history, adr, turnover, low20)])
                _, pct = IE.filter_night(raw)
                other = ((~np.isfinite(pct[:, 0]) | (pct[:, 0] >= .6)) &
                         (pct[:, 1] >= .7) & (pct[:, 3] >= .5))
                for cut, values in widths.items():
                    values.append(int(np.sum(other & (pct[:, 2] >= cut/100))))
    indices = [i for i, day in enumerate(days) if day.startswith('2024')]
    d1 = json.loads((SOURCE/'work/selection-picks-D1.json').read_text())
    if widths[80] != [d1['counts'][i] for i in indices]:
        raise ValueError('2024 reconstructed 80th percentile differs from D1')
    base = float(np.median([snapshot['counts'][i] for i in indices]))
    medians = {str(cut): float(np.median(widths[cut])) for cut in (50, 60, 70)}
    chosen = min((50, 60, 70), key=lambda cut: abs(medians[str(cut)]-base))
    result = {'year': 2024, 'days': len(indices), 'v4_median': base, 'candidate_medians': medians,
              'chosen_percentile': chosen, 'tie_rule': 'lower percentile first',
              'd1_80_daily_counts_match': True,
              'source_round': 'R005', 'source_input_sha256': {name: pins[name] for name in names}}
    with OUTPUT.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
