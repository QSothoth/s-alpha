"""Display metadata and folder helpers for skills/trader-screens (all market bars come from studies.trader_data)."""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCANS = ROOT / 'data' / 'trader-screens'
TREND = ROOT / 'data' / 'trend-scan'
CACHE = SCANS / 'cache'
NAMES = {'us': '美股', 'hk': '港股', 'cn': 'A 股'}
PANEL_VERSION = 2                     # = studies.trader_data.panel.VERSION


UNIVERSE = {                          # each market's list rule (universe.json 'filter'), research and board alike
    'us': {'min_price': 1.0, 'min_avg_turnover_20d': 2000000.0},
    'hk': {'min_price': None, 'min_avg_turnover_20d': 20000000.0},
    'cn': {'min_mktcap_cny': 10000000000.0, 'exclude': 'Beijing exchange'},
}
DATASET = ROOT / 'data' / 'trader-data-v1'  # the published common data layer (docs/TRADER_PROTOCOL_CN.md)


def folder_ok(folder, market):
    """The folder holds <market>/universe.json built with the market's list rule."""
    path = Path(folder) / market / 'universe.json'
    return path.exists() and json.loads(path.read_text(encoding='utf-8')).get('filter') == UNIVERSE[market]


def latest_folder(market):
    """Newest dataset with the market's list rule: data/trader-screens/<date>, data/trend-scan/<date> or the common
    data layer (dated by the end of its window); a folder built with another list rule is never used."""
    roots = [(p.name, p.parent == SCANS, p) for base in (SCANS, TREND) for p in base.glob('????-??-??')]
    if (DATASET / market / 'universe.json').exists():
        end = json.loads((DATASET / market / 'universe.json').read_text(encoding='utf-8'))['window'][1]
        roots.append((end, False, DATASET))
    roots = [r for r in roots if folder_ok(r[2], market)]
    return max(roots, key=lambda r: r[:2])[2] if roots else None


def cache_path(folder, market):
    from studies.trader_data import FolderDataset, panel as TP
    return TP.cache_path(FolderDataset(folder, market))


def source_digest(folder, market):
    """SHA-256 of what a panel is built from (raw bars, actions, list) and the builder's version."""
    from studies.trader_data import FolderDataset
    return FolderDataset(folder, market).digest()


def panel(folder, market):
    """The panel of one fetch-layout folder, built by the one panel builder (studies.trader_data.panel)."""
    from studies.trader_data import FolderDataset
    return FolderDataset(folder, market).panel()


def names(folder, market):
    stocks = json.loads((Path(folder) / market / 'universe.json').read_text(encoding='utf-8'))['stocks']
    return {s['code']: s.get('name', '') for s in stocks}


def industries(codes, market, fetch=False):
    """OpenD INDUSTRY plate per code (get_owner_plate, no quota), cached per market under data/trader-screens/cache/.
    Without fetch, codes not in the cache get ''."""
    path = CACHE / f'industry_{market}.json'
    have = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    todo = [c for c in codes if c not in have]
    if fetch and todo:
        import time
        import futu as ft
        q = ft.OpenQuoteContext(host='127.0.0.1', port=11111)
        try:
            for k in range(0, len(todo), 200):
                batch = todo[k:k + 200]
                ret, df = q.get_owner_plate(batch)
                if ret != ft.RET_OK:
                    raise RuntimeError(str(df))
                ind = df[df.plate_type == 'INDUSTRY']
                for c in batch:
                    got = ind[ind.code == c].plate_name.tolist()
                    have[c] = got[0] if got else ''
                time.sleep(3.5)                                  # 10 requests / 30 s
        finally:
            q.close()
    if fetch:
        CACHE.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(have, ensure_ascii=False, indent=0), encoding='utf-8')
    return {c: have.get(c, '') for c in codes}
