"""Summarize loss, net P/L and segment capture from the tagged KN3 trades."""
from collections import Counter, defaultdict
import csv
import json

from .diagnose import OUT, Q, kn3

DIMENSIONS = {
    'cell': ('source', 'stock', 'market'),
    'source': ('source',),
    'stock': ('stock',),
    'market': ('market',),
    'ema50_atr': ('ema50_atr',),
    'range20_position': ('range20_position',),
    'setup': ('setup',),
    'reason': ('reason',),
    'entry_year': ('entry_year',),
}


def tagged(path):
    with path.open(newline='') as stream:
        for entry in csv.DictReader(stream):
            for name in ('pnl', 'inside', 'outside'):
                entry[name] = float(entry[name])
            for name in ('in_segment', 'seed'):
                entry[name] = int(entry[name])
            yield entry


def bands(value, cuts, names):
    if value == '':
        return 'missing'
    return next((name for cut, name in zip(cuts, names) if float(value) < cut), names[-1])


def tally(entry):
    outside = entry['outside']
    inside_entry = entry['in_segment']
    return {
        'n': 1, 'inside_n': inside_entry, 'outside_n': 1 - inside_entry,
        'pnl': entry['pnl'], 'inside_mark': entry['inside'], 'outside_mark': outside,
        'outside_gain': max(0., outside), 'outside_loss': min(0., outside),
        'outside_mark_from_inside_entry': outside * inside_entry,
        'outside_mark_from_outside_entry': outside * (1 - inside_entry),
        'pnl_from_inside_entry': entry['pnl'] * inside_entry,
        'pnl_from_outside_entry': entry['pnl'] * (1 - inside_entry),
    }


def summarize(entries):
    groups = defaultdict(Counter)
    cells = defaultdict(Counter)
    codes = defaultdict(Counter)
    for entry in entries:
        group = f"{entry['leverage']}/{entry['arm']}"
        tags = dict(entry, entry_year=entry['entry'][:4])
        tags['ema50_atr'] = bands(tags['ema50_atr'], (0, 1, 3), ('<0', '0–1', '1–3', '≥3'))
        tags['range20_position'] = bands(tags['range20_position'], (.25, .75), ('<.25', '.25–.75', '≥.75'))
        values = tally(entry)
        groups[group, 'total', 'all'].update(values)
        for name, dimensions in DIMENSIONS.items():
            label = '/'.join(tags[d] or 'missing' for d in dimensions)
            groups[group, name, label].update(values)
            if name == 'cell':
                cells[group, label][entry['seed']] += entry['outside']
                codes[group, label][entry['code']] += entry['outside']
    n = len(kn3.dn.SEEDS)
    result = {}
    for (group, dimension, label), values in sorted(groups.items()):
        row = dict((k, v / n) for k, v in values.items())
        row['inside_share'] = values['inside_n'] / values['n']
        if dimension == 'cell':
            per_seed = cells[group, label]
            row['negative_seeds'] = sum(p < 0 for p in per_seed.values())
            row['unique_codes'] = len(codes[group, label])
            row['largest_drags'] = [(code, pnl / n) for code, pnl in
                                     sorted(codes[group, label].items(), key=lambda item: item[1])[:3]]
        result.setdefault(group, {}).setdefault(dimension, {})[label] = row
    return result


def main():
    folds = {}
    for fold in kn3.FOLDS:
        path = OUT / f'entries-{fold}.csv'
        folds[fold] = {'entries_sha256': Q.sha(path), 'groups': summarize(tagged(path))}
    with (OUT / 'diagnosis.json').open('x', encoding='utf-8') as stream:
        json.dump(folds, stream, ensure_ascii=False, allow_nan=False, indent=2)
        stream.write('\n')


if __name__ == '__main__':
    main()
