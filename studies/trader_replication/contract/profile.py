"""A trader's versioned profile: sources, behaviour targets, scoring, and every mechanism with its evidence.

One file per trader, studies/<trader>/notes/TRADER_PROFILE.json.  It keeps apart what the trader said, what his
ledger shows, what the user directed and what we assume to execute on daily bars, so a rule invented by the
researcher cannot pass as his.  A mechanism with no evidence may only run on an exploration branch; an execution
assumption must state the proxy it uses and its expected impact.  docs/TRADER_PROTOCOL_CN.md section 10.
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ('quote', 'ledger_stat', 'aggregate', 'user_directive', 'exec_assumption')
STATUS = ('active', 'exploration', 'retired')
LAYERS = ('pool', 'selection', 'ranking', 'entry', 'stop', 'sizing', 'add', 'exit', 'regime', 'short', 'execution')
INSTRUMENTS = ('stock', 'option', 'stock_proxy')
REQUIRED = ('trader', 'version', 'updated', 'instrument', 'sources', 'versions', 'scoring', 'targets', 'mechanisms')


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
    ids = set()
    for m in profile['mechanisms']:
        mid = m.get('id')
        if not mid or mid in ids:
            out.append(f'mechanism id {mid!r} missing or repeated')
        ids.add(mid)
        if m.get('layer') not in LAYERS:
            out.append(f'{mid}: layer {m.get("layer")!r} not in {LAYERS}')
        if m.get('status') not in STATUS:
            out.append(f'{mid}: status {m.get("status")!r} not in {STATUS}')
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
