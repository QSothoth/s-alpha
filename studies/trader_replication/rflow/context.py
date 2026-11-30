"""Check that a profile, plan and round report cover the current factor list."""
import hashlib
from pathlib import Path
import re

from .adopt import ROOT

CHECKLIST = ROOT/'skills/trader-replication/references/CONTEXT_FACTORS_CN.md'
DECISIONS = {'本轮使用', '不使用', '证据不足'}


def factor_ids():
    names = re.findall(r'^\|\s*(F\d+)\s*\|', CHECKLIST.read_text(encoding='utf-8'), re.MULTILINE)
    if not names or len(names) != len(set(names)):
        raise ValueError('context factor checklist is empty or contains duplicates')
    return names


def validate_factors(factors):
    if not isinstance(factors, dict):
        raise ValueError('context_factors must cover the checklist')
    for name in factor_ids():
        row = factors.get(name)
        if (not isinstance(row, dict) or row.get('decision') not in DECISIONS or
                not isinstance(row.get('basis'), str) or not row['basis'].strip()):
            raise ValueError('context_factors missing decision or basis: '+name)


def reference(state):
    """Identify the account and frozen components described by a profile."""
    return {'version': state.get('current_version'),
            'components': {name: value['version'] for name, value in state.get('components', {}).items()}}


def validate_profile(directory, cfg, state=None):
    section = cfg.get('stage')
    if not isinstance(section, dict):
        raise ValueError('context profile is missing; run rflow profile')
    quotes = section.get('quotes')
    sourced = (isinstance(quotes, list) and bool(quotes) and
               all(isinstance(row, dict) and all(isinstance(row.get(key), str) and row[key].strip()
                                                  for key in ('text', 'source')) for row in quotes))
    missing = (isinstance(quotes, dict) and quotes.get('status') == '证据不足' and
               isinstance(quotes.get('basis'), str) and quotes['basis'].strip())
    if not (sourced or missing):
        raise ValueError('context profile needs sourced quotes or an explicit evidence gap')
    if not isinstance(section.get('distribution'), dict) or not section['distribution']:
        raise ValueError('context profile missing distribution')
    mapping = section.get('mapping')
    if not isinstance(mapping, dict) or not isinstance(mapping.get('basis'), str) or not mapping['basis'].strip():
        raise ValueError('context profile mapping needs a basis')
    if state is not None and section.get('reference') != reference(state):
        raise ValueError('context profile does not describe the current version and components; run rflow profile')
    if state is not None and section.get('identity') is not None:
        from . import profile
        adapter = profile.adapter(directory)
        if not hasattr(adapter, 'context_identity') or section['identity'] != adapter.context_identity(directory, state):
            raise ValueError('context profile data or code changed; run rflow profile')
    validate_factors(section.get('factors'))
    name, expected = section.get('report'), section.get('sha256')
    if not isinstance(name, str) or not isinstance(expected, str):
        raise ValueError('context profile has no pinned report')
    root = Path(directory).resolve()
    path = (root/name).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError('context profile report is missing or outside the flow directory')
    with path.open('rb') as stream:
        actual = hashlib.file_digest(stream, 'sha256').hexdigest()
    if actual != expected:
        raise ValueError('context profile report changed; regenerate it')
    distribution = section['distribution']
    if isinstance(distribution, dict) and 'summary' in distribution:
        if not isinstance(distribution['summary'], str) or not isinstance(distribution.get('sha256'), str):
            raise ValueError('context profile has no pinned summary')
        summary = (root/distribution['summary']).resolve()
        if not summary.is_relative_to(root) or not summary.is_file():
            raise ValueError('context profile summary is missing or outside the flow directory')
        with summary.open('rb') as stream:
            actual = hashlib.file_digest(stream, 'sha256').hexdigest()
        if actual != distribution.get('sha256'):
            raise ValueError('context profile summary changed; regenerate it')
    return path


def validate_report(path, plan):
    path = Path(path)
    if not path.is_file():
        raise ValueError('round report is missing context comparisons')
    lines = path.read_text(encoding='utf-8').splitlines()
    for i, line in enumerate(lines):
        if not line.startswith('|') or not line.endswith('|'):
            continue
        header = [cell.strip() for cell in line.strip('|').split('|')]
        if not header or header[0] != '因素':
            continue
        version = re.compile(r'(?<![A-Za-z0-9_])'+re.escape(plan['compare'])+r'(?![A-Za-z0-9_])')
        if not any(version.search(cell) for cell in header):
            continue
        if any(not any(name == cell for cell in header) for name in plan['candidates']):
            continue
        rows = {}
        for line in lines[i+1:]:
            if not line.startswith('|') or not line.endswith('|'):
                break
            row = [cell.strip() for cell in line.strip('|').split('|')]
            if row:
                rows[row[0]] = row
        for name in factor_ids():
            row = rows.get(name, [])
            if len(row) != len(header) or any(not cell.strip() for cell in row):
                raise ValueError('round report missing context comparison: '+name)
        return
    raise ValueError('round report requires a factor table for the current version and every candidate')
