"""The replicability gate over the whole inventory (skills/trader-replication, step 0) and the master gap matrix.

Read-only and offline: every studies/*/notes/TRADER_PROFILE.json loads through contract.profile, every inventoried
trader has a tier, dated eras and its active report, no Tier C trader is a registered system, no board configuration
names a ticker or a date, every US board system's manifest timing is clean, and the two board documents list the ids
systems.py registers.  Prints Markdown (default) or JSON; exit status 1 when a check fails.

    PY="nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 /opt/opend-us-options/.venv/bin/python -B"
    $PY -m studies.trader_replication.replicability [--format md|json|both] [--mode live|frozen]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from . import systems as SY
from .preference import safe_subpath
from .contract import profile

ROOT = Path(__file__).resolve().parents[2]
PERIOD = ('2024-01-02', '2026-11-20')
DOCS = ('skills/trader-screens/SKILL.md', 'studies/trader_replication/README.md')
FROM_LEDGER = ('names', 'his_roll', 'tickets', 'codes')     # configuration keys that feed a trader his own answers
TICKER = re.compile(r'(US|HK|SH|SZ)\.[A-Z0-9][A-Z0-9.]*')
DATE = re.compile(r'\d{4}-\d{2}-\d{2}')
PICKS = {'skip', 'exclude', 'only', 'whitelist', 'blacklist', 'symbols', 'tickers'}     # a word of such a key
BARE = re.compile(r'[A-Z][A-Z0-9]{0,5}([.-][A-Z]{1,2})?|\d{5,6}')          # under those keys a ticker needs no market


@dataclass(frozen=True)
class Trader:
    id: str
    wave: str
    master: str                 # his own benchmark, in a phrase
    gap: str                    # the layer that holds the largest remaining gap
    reference: str = ''         # documented outside studies/<id>: no profile or report of its own
    tier: str = ''              # only with a reference: the tier that document supports


INVENTORY = (
    Trader('martin_luk', 'A', '2024 +283%、2025 +970%', '选股与资金预留：形态候选多数分不到资金'),
    Trader('mark_minervini', 'A', '胜率 40%–50% 的趋势持有', '选股：很少买到他的票'),
    Trader('christian_flanders', 'A', '2024 +434%、2025 +168%', '选股与每晚预留；对单次加码敏感'),
    Trader('qullamaggie', 'A', 'EP 为主、胜率约 25%', '买点与选股：跑输同池随机'),
    Trader('oliver_kell', 'A', 'Cycle of Price Action', '买点与每晚预留名额'),
    Trader('clement_ang', 'A', '2024 +79%、2025 +140%', '窄止损在日 K 上的先后未知'),
    Trader('marios_stamatoudis', 'A', '约 500 笔 / 年、胜率 32%–34%', '选股与买点'),
    Trader('evan_medeiros', 'B', '2024 +20.45%、胜率 63.76%、持有 4 天', '池与波动区间不公开：HV 15–35 是倒推且脆弱'),
    Trader('dan_zanger', 'B', '≥ 104 笔 / 年、2–4 只、约 2:1', '数据期内无台账；上游形态宽度、盘中量能'),
    Trader('alfredo_holguin', 'B', '2025 周表 +56.0%、胜率约 92%', '票像钱不像：尾部周与估价；live 期权 IV 覆盖受限'),
    Trader('emanuela_elias', 'B', '2025 +259.9%、2026 至 9 月 +190.3%（期权）', '选股：手选小名单'),
    Trader('sean_ryan', 'B', '2024 +40.8%、2025 +88.8%', '盘中先后未知 + 看图选股 + 缺反向 ETF'),
    Trader('ark_invest', 'B', '公开每日成交披露', '输入层：期初持仓、披露时点（2025–26 留出未读）'),
    Trader('sam_miesse', 'C', '2024 约 +100%（日内做空）', '数据层：分钟触发、入场先后、券源 locate'),
    Trader('karl_domm', 'C', '2025 +321.4%', '规则未公开 + 没有历史期权链'),
    Trader('david_trullas', 'C', '纳指期货日内季度赛，2026 Q2 +2222.6%',
           '数据层：他看 5 秒 / 30 秒与订单流，日 K 不可观测（QQQ 1 分钟上逐笔命中也接近随机）',
           reference='skills/trader-replication/references/DAVID_TRULLAS_CN.md', tier='C'),
)


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def named(text, picks):
    return isinstance(text, str) and bool(TICKER.fullmatch(text) or DATE.fullmatch(text)
                                          or picks and BARE.fullmatch(text))


def hardcoded(value, where='', picks=False):
    """Places in a configuration that name a ticker or a date, as a value or as a key, or feed the trader's own
    list.  picks: inside a key that picks names (PICKS), where a bare ticker counts too."""
    out = []
    if isinstance(value, dict):
        for k, v in value.items():
            at = f'{where}.{k}' if where else str(k)
            if at == 'start' and v == SY.START:         # every account starts that day: not an exception
                continue
            if named(k, picks):
                out.append(f'{at}: key {k!r}')
            if k in FROM_LEDGER and v:
                out.append(f'{at} feeds his own list')
            out += hardcoded(v, at, picks or bool(PICKS & set(re.split('[^a-z]+', str(k).lower()))))
    elif isinstance(value, (list, tuple, set, frozenset)):
        for i, v in enumerate(value):
            out += hardcoded(v, f'{where}[{i}]', picks)
    elif named(value, picks):
        out.append(f'{where}={value!r}')
    return out


def scorecard(summary):
    """The five-column digest of a v5_twin_summary.json, whichever engine wrote it."""
    if not summary:
        return {}
    out = {}
    if 'accounts' in summary:                           # legacy Martin Luk lab summary
        fn = summary['funnel_2024_25']
        out['tickets'] = [fn['bought'], fn['measurable']]
        for mode in ('frozen', 'live'):
            out[mode] = summary['accounts'][mode]['by_year']
        return out
    m35 = summary.get('m35')
    if isinstance(m35, dict) and m35.get('winner') in (m35.get('candidates') or {}):
        row = m35['candidates'][m35['winner']]
        out['tickets'] = [row['his_bought'], row['his_testable']]
        out['win'] = row.get('win_rate')
        out['median_gross'] = row.get('exposure', {}).get('median')
        years = dict(row.get('years', {}))
        for mode in ('frozen', 'live'):
            fwd = summary.get('runner', {}).get(mode, {}).get('forward', {})
            out[mode] = dict(years, **({'2026': fwd['ret']} if 'ret' in fwd else {}))
        return out
    if 'ladder' in summary and 'L4b' in summary['ladder']:  # M2 unified-base ladder summary
        row = summary['ladder']['L4b']
        out['tickets'] = [row['his_bought'], row['his_testable']]
        out['win'] = row.get('win_rate')
        out['median_gross'] = row.get('exposure', {}).get('median')
        years = dict(row.get('years', {}))
        for mode in ('frozen', 'live'):
            fwd = summary.get('runner', {}).get(mode, {}).get('forward', {})
            out[mode] = dict(years, **({'2026': fwd['ret']} if 'ret' in fwd else {}))
        return out
    for mode in ('frozen', 'live'):
        row = summary.get(mode, {}).get('v5')
        if not row:
            continue
        m = row.get('metrics', row)
        out[mode] = m['by_year']
        if mode == 'live':
            continue
        out['win'] = m.get('win')
        out['median_gross'] = row.get('exposure', {}).get('median')
        capture = row.get('capture_diagnostic', row.get('capture_selection'))      # his whole fit period when kept
        if capture:
            out['tickets'] = [capture['bought'], capture['n']]
        elif '2025' in row.get('fidelity', {}):
            f = row['fidelity']['2025']
            out['tickets'] = [f['both'], f['his_positions']]
    return out


def timing_problems(system, mode='live', market='us'):
    try:
        return list(system.manifest(market, PERIOD, mode).timing.problems())
    except (OSError, ValueError, TypeError) as exc:
        return [f'manifest failed: {type(exc).__name__}: {exc}']


def profile_paths(root=ROOT):
    return sorted(root.glob('studies/*/notes/TRADER_PROFILE.json'))


def collect(mode='live', root=ROOT, inventory=INVENTORY, board=None, registered=None):
    """The whole check: {'ok', 'problems', 'profiles', 'board', 'traders'}."""
    board = SY.board('us') if board is None else board
    registered = SY.board(versions=True) if registered is None else registered
    problems, loaded = [], {}
    for path in profile_paths(root):
        name = path.parent.parent.name
        try:
            loaded[name] = profile.load(name, path)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            problems.append(f'{name}: profile does not load: {exc}')
    known = {t.id: t for t in inventory}
    problems += [f'{name}: a profile outside the inventory' for name in loaded if name not in known]

    tiers, rows = {}, []
    for t in inventory:
        studies = root / 'studies' / t.id
        row = dict(id=t.id, wave=t.wave, master=t.master, gap=t.gap, scorecard={}, report=None)
        if t.reference:
            row.update(tier=t.tier, eras=[], evidence=t.reference)
            if t.tier != 'C':
                problems.append(f'{t.id}: only a Tier C trader may be carried by reference')
        else:
            p = loaded.get(t.id)
            if p is None:
                problems.append(f'{t.id}: no valid TRADER_PROFILE.json')
            tier = (p or {}).get('replicability_tier', '')
            eras = [e.get('id') for e in (p or {}).get('eras', [])]
            row.update(tier=tier, eras=eras, evidence=f'studies/{t.id}/notes/TRADER_PROFILE.json')
            if p is not None:
                if tier not in profile.TIERS:
                    problems.append(f'{t.id}: replicability_tier is missing')
                if not eras:
                    problems.append(f'{t.id}: no dated eras')
                for m in profile.active(p):
                    problems += [f'{t.id}: active {m["id"]} {x}' for x in hardcoded(m.get('params', {}))]
                    problems += [f'{t.id}: active {m["id"]}/{market} {x}'
                                 for market, params in m.get('market_params', {}).items()
                                 for x in hardcoded(params)]
            chosen = studies / 'reports' / 'v5_chosen.json'
            spec = read(chosen) if chosen.is_file() else {}
            summary = studies / 'reports' / 'v5_twin_summary.json'
            report = f'studies/{t.id}/reports/V5_TWIN_CN.md'
            try:
                if 'selection_result' in spec:
                    selection = spec['selection_result']
                    report = selection['report']
                    row['scorecard'] = selection['scorecard']
                elif summary.exists():
                    row['scorecard'] = scorecard(read(summary))
                path = safe_subpath(root, report)
                if not path.is_file():
                    raise ValueError(f'no report file at {report}')
                row['report'] = path.relative_to(root.resolve()).as_posix()
            except (OSError, TypeError, KeyError, ValueError) as exc:
                problems.append(f'{t.id}: invalid active report: {exc}')
        if t.wave == 'C' and row['tier'] != 'C':
            problems.append(f'{t.id}: Wave C is the Tier C control group, graded {row["tier"]!r}')
        tiers[t.id] = row['tier']
        rows.append(row)

    for x in registered:
        trader = x.trader or x.id
        if tiers.get(trader) == 'C':
            problems.append(f'{x.id}: a Tier C trader is registered in systems.board()')
    systems = []
    for x in board:
        trader = x.trader or x.id
        markets = getattr(x, 'markets', ('us',))
        bad = [f'{market}: {p}' for market in markets for p in timing_problems(x, mode, market)]
        if trader not in known:
            problems.append(f'{x.id}: on the board and not in the inventory')
        elif x.replicability_tier != tiers.get(trader):
            problems.append(f'{x.id}: registered as tier {x.replicability_tier!r}, profile says {tiers.get(trader)!r}')
        problems += [f'{x.id}: timing: {p}' for p in bad]
        try:
            for market in markets:
                config = SY.effective_config(x, market)
                problems += [f'{x.id}/{market}: configuration {p}' for p in hardcoded(config)]
        except (OSError, ValueError, KeyError) as exc:
            problems.append(f'{x.id}: configuration does not load: {exc}')
        systems.append(dict(id=x.id, version=x.version, status=x.status, instrument=x.instrument,
                            tier=x.replicability_tier, era=x.era, timing_problems=bad))
    for doc in DOCS:
        path = root / doc
        text = path.read_text(encoding='utf-8') if path.exists() else ''
        problems += [f'{doc}: board id `{x.id}` is not listed' for x in board if f'`{x.id}`' not in text]

    on_board = {x.trader or x.id for x in board}
    in_versions = {x.trader or x.id for x in registered}
    for row in rows:
        row['board'] = ('board' if row['id'] in on_board else 'versions only' if row['id'] in in_versions
                        else 'off board')
    return dict(ok=not problems, problems=problems, mode=mode, period=list(PERIOD),
                profiles=dict(found=len(profile_paths(root)), loaded=len(loaded)),
                board=dict(systems=len(systems), timing_clean=sum(not s['timing_problems'] for s in systems),
                           rows=systems),
                tiers={k: sum(r['tier'] == k for r in rows) for k in profile.TIERS}, traders=rows)


def pct(x):
    return '—' if x is None else f'{x:+.1%}'


def markdown(result):
    b, p = result['board'], result['profiles']
    lines = [f"# {len(result['traders'])}-Trader Replicability & Master Gap Matrix", '',
             f"**{'PASS' if result['ok'] else 'FAIL'}**：档案 {p['loaded']}/{p['found']} 通过 contract.profile.load；"
             f"美股看板 {b['timing_clean']}/{b['systems']} 套 Timing.problems() == []（{result['mode']}，"
             f"{result['period'][0]}..{result['period'][1]}）；分级 "
             + '、'.join(f'{k} {v}' for k, v in result['tiers'].items())
             + '。Tier 只说明日 K 能够到哪一步，不代表已经复刻成功。', '',
             '| 交易员 | Wave | Tier | 看板 | 代际 | Master 基准 | 买到他的票 | v5 胜率 | v5 中位敞口 | 2024 | 2025 '
             '| 2026..10-16 | 2026..11-20 | 最大缺口 |',
             '|---|---|---|---|---|---|--:|--:|--:|--:|--:|--:|--:|---|']
    for r in result['traders']:
        s = r['scorecard']
        fz, lv, tk = s.get('frozen', {}), s.get('live', {}), s.get('tickets')
        lines.append('| ' + ' | '.join((
            f"`{r['id']}`", r['wave'], r['tier'] or '—', r['board'], '、'.join(r['eras']) or '—', r['master'],
            f'{tk[0]}/{tk[1]}' if tk else '—', f"{s['win']:.1%}" if s.get('win') is not None else '—',
            f"{s['median_gross']:.2f}x" if s.get('median_gross') is not None else '—',
            pct(fz.get('2024')), pct(fz.get('2025')), pct(fz.get('2026')), pct(lv.get('2026')), r['gap'])) + ' |')
    lines += ['', '## 看板时点契约', '', '| id | 版本 | 状态 | 工具 | Tier | Timing.problems() |', '|---|---|---|---|---|---|']
    lines += [f"| `{s['id']}` | {s['version']} | {s['status']} | {s['instrument']} | {s['tier']} | "
              f"{'; '.join(s['timing_problems']) or '[]'} |" for s in b['rows']]
    lines += ['', '## 问题', ''] + ([f'- {x}' for x in result['problems']] or ['- 无'])
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--format', choices=('md', 'json', 'both'), default='md')
    parser.add_argument('--mode', choices=('live', 'frozen'), default='live')
    args = parser.parse_args(argv)
    result = collect(args.mode)
    if args.format in ('md', 'both'):
        print(markdown(result))
    if args.format == 'both':
        print('\n```json')
    if args.format in ('json', 'both'):
        print(json.dumps(result, indent=1, ensure_ascii=False))
    if args.format == 'both':
        print('```')
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
