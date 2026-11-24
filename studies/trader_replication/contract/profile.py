"""A trader's versioned profile: sources, behaviour targets, scoring, and every mechanism with its evidence.

One file per trader, studies/<trader>/notes/TRADER_PROFILE.json.  It keeps apart what the trader said, what his
ledger shows, what the user directed and what we assume to execute on daily bars, so a rule invented by the
researcher cannot pass as his.  A mechanism with no evidence may only run on an exploration branch; an execution
assumption must state the proxy it uses and its expected impact.  docs/TRADER_PROTOCOL_CN.md section 10.
"""
from __future__ import annotations

from datetime import date
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ('quote', 'ledger_stat', 'aggregate', 'user_directive', 'exec_assumption')
STATUS = ('active', 'exploration', 'retired')
LAYERS = ('pool', 'selection', 'ranking', 'entry', 'stop', 'sizing', 'add', 'exit', 'regime', 'short', 'execution')
INSTRUMENTS = ('stock', 'option', 'stock_proxy')
REQUIRED = ('trader', 'version', 'updated', 'instrument', 'sources', 'versions', 'scoring', 'targets', 'mechanisms')
# Optional (v5): how far daily bars can reach him -- A (his own rules on daily bars), B-proxy (a daily proxy of an
# intraday rule), B-rule (the rule set itself is our reading), C (no dated evidence) -- and his eras, each with its
# period, a summary and its evidence; a profile without them still loads.
TIERS = ('A', 'B-proxy', 'B-rule', 'C')
ERA_KEYS = ('id', 'period', 'summary', 'evidence')


def path_for(trader):
    return ROOT / 'studies' / trader / 'notes' / 'TRADER_PROFILE.json'


def evidence_problems(where, items):
    out = []
    if not isinstance(items, list):
        return [f'{where}: evidence must be a list']
    for i, ev in enumerate(items):
        at = f'{where}.evidence[{i}]'
        kind = ev.get('kind')
        if kind not in EVIDENCE:
            out.append(f'{at}: kind {kind!r} not in {EVIDENCE}')
            continue
        if not ev.get('ref'):
            out.append(f'{at}: ref (file, quote location or directive date) is required')
        if kind in ('ledger_stat', 'aggregate') and not (isinstance(ev.get('n'), int) and ev['n'] > 0):
            out.append(f'{at}: {kind} needs its sample size n')
        if kind == 'exec_assumption' and not (ev.get('proxy') and ev.get('impact')):
            out.append(f'{at}: exec_assumption needs proxy and impact')
    return out


def period_problems(where, period):
    """An era's period: [first, last] as ISO dates YYYY-MM-DD with first <= last."""
    if not period:
        return []                                       # reported as a missing key
    if not isinstance(period, (list, tuple)) or len(period) != 2:
        return [f'{where}.period: a [first, last] pair of ISO dates']
    days = []
    for value in period:
        try:
            if not isinstance(value, str):
                raise ValueError
            parsed = date.fromisoformat(value)
            if parsed.isoformat() != value:
                raise ValueError
            days.append(parsed)
        except ValueError:
            return [f'{where}.period: {value!r} is not an ISO date YYYY-MM-DD']
    if days[0] > days[1]:
        return [f'{where}.period: {period[0]} is after {period[1]}']
    return []


def problems(profile):
    out = [f'missing {k}' for k in REQUIRED if k not in profile]
    if out:
        return out
    inst = profile['instrument']
    if inst.get('own') not in INSTRUMENTS or inst.get('replicated_as') not in INSTRUMENTS:
        out.append(f'instrument.own / replicated_as must be in {INSTRUMENTS}')
    if inst.get('own') != inst.get('replicated_as') and inst.get('replicated_as') != 'stock_proxy':
        out.append('replicating another instrument than his own must be labelled stock_proxy')
    for name, target in profile['targets'].items():
        if target.get('value') is None:
            if not target.get('unknown'):
                out.append(f'targets.{name}: value or unknown=true')
            continue
        out += evidence_problems(f'targets.{name}', target.get('evidence', []))
        if not target.get('evidence'):
            out.append(f'targets.{name}: a target needs evidence')
    if 'replicability_tier' in profile and profile['replicability_tier'] not in TIERS:
        out.append(f"replicability_tier {profile['replicability_tier']!r} not in {TIERS}")
    if 'eras' in profile:
        eras = profile['eras']
        if not isinstance(eras, list) or not eras:
            out.append('eras: a non-empty list of eras')
            eras = []
        seen = set()
        for i, era in enumerate(eras):
            if not isinstance(era, dict):
                out.append(f'eras[{i}]: an era is a dict with {ERA_KEYS}')
                continue
            missing = [k for k in ERA_KEYS if not era.get(k)]
            if missing:
                out.append(f'eras[{i}]: missing {missing}')
            if era.get('id') in seen:
                out.append(f"eras[{i}]: id {era.get('id')!r} repeated")
            seen.add(era.get('id'))
            out += period_problems(f"eras.{era.get('id', i)}", era.get('period'))
            if era.get('evidence'):
                out += evidence_problems(f"eras.{era.get('id', i)}", era['evidence'])
    ids = set()
    for m in profile['mechanisms']:
        mid = m.get('id')
        if not mid or mid in ids:
            out.append(f'mechanism id {mid!r} missing or repeated')
        ids.add(mid)
        if m.get('layer') not in LAYERS:
            out.append(f'{mid}: layer {m.get("layer")!r} not in {LAYERS}')
        regime_waiver = (m.get('status') == 'waived' and m.get('layer') == 'regime' and m.get('quote')
                         and any(e.get('kind') == 'quote' for e in m.get('evidence', []) if isinstance(e, dict)))
        if m.get('status') not in STATUS and not regime_waiver:
            out.append(f'{mid}: status {m.get("status")!r} not in {STATUS}')
        market_params = m.get('market_params', {})
        if not isinstance(market_params, dict) or any(
            market not in ('hk', 'cn') or not isinstance(params, dict) for market, params in market_params.items()
        ):
            out.append(f'{mid}: market_params must map hk or cn to mechanism parameters')
        ev = m.get('evidence', [])
        out += evidence_problems(mid, ev)
        if m.get('status') == 'active':
            kinds = {e.get('kind') for e in ev}
            if not kinds:
                out.append(f'{mid}: active without evidence -- move it to an exploration branch')
            elif kinds == {'exec_assumption'} and m.get('layer') != 'execution':
                out.append(f'{mid}: a trading rule backed only by an execution assumption is exploration')
    return out


def load(trader, path=None):
    p = Path(path) if path else path_for(trader)
    profile = json.loads(p.read_text(encoding='utf-8'))
    if profile.get('trader') != trader:
        raise ValueError(f'{p}: profile of {profile.get("trader")!r}, expected {trader!r}')
    bad = problems(profile)
    if bad:
        raise ValueError(f'{p}:\n  ' + '\n  '.join(bad))
    return profile


def active(profile, layer=None):
    return [m for m in profile['mechanisms'] if m['status'] == 'active' and (layer is None or m['layer'] == layer)]


def provenance_table(profile):
    """Rows for a task brief: mechanism, layer, status, evidence kinds -- every brief starts from this table."""
    return [(m['id'], m['layer'], m['status'], ','.join(sorted({e['kind'] for e in m.get('evidence', [])})) or '-')
            for m in profile['mechanisms']]
