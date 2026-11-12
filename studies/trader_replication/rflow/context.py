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


def validate_profile(directory, cfg):
    section = cfg.get('stage')
    if not isinstance(section, dict):
        raise ValueError('context profile is missing; run rflow profile')
    for key in ('quotes', 'distribution', 'mapping'):
        if not section.get(key):
            raise ValueError('context profile missing '+key)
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
    return path


def validate_report(path, plan):
    path = Path(path)
    if not path.is_file():
        raise ValueError('round report is missing context comparisons')
    tables = []
    for line in path.read_text(encoding='utf-8').splitlines():
        if line.startswith('|') and line.endswith('|'):
            tables.append([cell.strip() for cell in line.strip('|').split('|')])
    for i, header in enumerate(tables):
        if not header or header[0] != '因素':
            continue
        if not any(plan['compare'] in cell for cell in header):
            continue
        if any(not any(name == cell for cell in header) for name in plan['candidates']):
            continue
        rows = {row[0]: row for row in tables[i+1:] if row}
        for name in factor_ids():
            row = rows.get(name, [])
            if len(row) != len(header) or any(not cell.strip() for cell in row):
                raise ValueError('round report missing context comparison: '+name)
        return
    raise ValueError('round report requires a factor table for the current version and every candidate')
