"""Score annual account evidence and judge selection-period candidates."""
import math


MATCHING_STANDARD = 'v4'
WIN_TARGET = 0.30


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _ratio(actual, target):
    if not (_number(actual) and _number(target)) or actual < 0 or target < 0:
        return None
    if actual == target:
        return 1.0
    if not actual or not target:
        return 0.0
    return min(actual / target, target / actual)


def match_score(record, cfg, years=None, *, standard=MATCHING_STANDARD):
    """Use only sourced targets; missing required account evidence makes a year unscorable."""
    if standard not in ('v1', 'v2', 'v3', 'v4'):
        raise ValueError('unknown matching standard')
    rules = cfg['user']['matching']
    weights = rules['weights']
    scale = sum(weights.values())
    years = list(map(str, years if years is not None else cfg['selection_years']))
    annual = {}
    for year in years:
        row = record.get('annual', {}).get(year, {})
        card = cfg['behaviour_card'].get(year, {})
        sources = card.get('sources', {})
        side = card.get('side', {})
        side_values = side.get('value')
        side_sourced = (side.get('source') and isinstance(side_values, dict)
                        and side.get('sample_n', 0) >= rules['min_side_sample'])
        values = {
            'return': (row.get('return'), card.get('return'), bool(sources.get('return'))),
            'coverage': ((row.get('effective_coverage') if type(row.get('segments')) is int and
                          row['segments'] > 0 else None, 1, True)
                         if standard == 'v4'
                         else (row.get('peak_held'), row.get('segments'), True)),
            'payoff': (row.get('payoff_invested' if standard == 'v4' else 'payoff'),
                       card.get('payoff'), bool(sources.get('payoff'))),
            'win': (row.get('win'), card.get('win'), bool(sources.get('win'))),
            'short': (row.get('short_share'),
                      side_values.get('short', {}).get('fraction', 0) if side_sourced else None,
                      bool(side_sourced)),
        }
        parts, missing, included = {}, [], 0
        for name, (actual, target, sourced) in values.items():
            reason = None
            if not sourced or target is None:
                reason = 'no_sourced_target'
            elif name == 'short' and actual is None:
                reason = 'no_own_short_evidence'
            else:
                if name == 'return':
                    ratio = _ratio(actual + 1, target + 1) if _number(actual) and _number(target) else None
                    if ratio is not None and standard in ('v3', 'v4') and actual >= target:
                        ratio = 1.0
                elif name == 'coverage':
                    ratio = (actual / target if _number(actual) and _number(target)
                             and 0 <= actual <= target and target > 0 else None)
                else:
                    ratio = _ratio(actual, target)
                    if name in ('win', 'short') and (
                            not _number(actual) or actual > 1 or not _number(target) or target > 1):
                        ratio = None
                    if ratio is not None and standard in ('v2', 'v3', 'v4'):
                        if name == 'payoff' and actual >= target:
                            ratio = 1.0
                        elif name == 'win':
                            target = WIN_TARGET
                            ratio = 1.0 if actual <= target else _ratio(actual, target)
                if ratio is None:
                    missing.append(name)
                    reason = 'missing_or_invalid_account_evidence'
                else:
                    included += weights[name]
            parts[name] = {'actual': actual, 'target': target,
                           'score': None if reason else ratio * scale,
                           'weight': weights[name], 'excluded': reason}
        total = None
        if included and not missing:
            total = sum(part['score'] * part['weight'] for part in parts.values()
                        if part['score'] is not None) / included
        annual[year] = {'score': total, 'parts': parts, 'missing': missing,
                        'included_weight': included}
    complete = bool(annual) and all(row['score'] is not None for row in annual.values())
    average = sum(row['score'] for row in annual.values()) / len(annual) if complete else None
    worst = min(annual, key=lambda y: annual[y]['score']) if complete else None
    return {'score': average, 'worst_year': worst, 'annual': annual}


def accept_by_score(candidate, reference, cfg, *, g1=None, standard=MATCHING_STANDARD):
    """A score-qualified candidate remains provisional until its independent G1 passes."""
    rules = cfg['user']['matching']
    candidate_score = match_score(candidate, cfg, standard=standard)
    reference_score = match_score(reference, cfg, standard=standard)
    checks = []
    selected_rows = []
    for year in map(str, cfg['selection_years']):
        row = candidate.get('annual', {}).get(year, {})
        base = reference.get('annual', {}).get(year, {})
        ids, base_ids = row.get('segment_ids'), base.get('segment_ids')
        def valid_segments(value, annual):
            return (isinstance(value, list) and all(isinstance(key, str) and key for key in value)
                    and len(value) == len(set(value)) == annual.get('segments')
                    and isinstance(annual.get('peak_pending'), int)
                    and not isinstance(annual['peak_pending'], bool) and annual['peak_pending'] >= 0)
        same_segments = (valid_segments(ids, row) and valid_segments(base_ids, base)
                         and set(ids) == set(base_ids) and row['peak_pending'] == base['peak_pending'])
        checks.append({'rule': 'segment_set', 'year': year, 'ok': bool(same_segments)})
        selected_rows.append(row)
        for key, field in (('annual_return', 'return'), ('entries', 'trades')):
            value, threshold = row.get(field), rules['hard_lines'][key]
            ok = _number(value) and value >= threshold
            checks.append({'rule': key, 'year': year, 'value': value, 'threshold': threshold, 'ok': bool(ok)})
    valid = all(_number(row.get('closed')) and _number(row.get('trades')) and
                0 <= row['closed'] <= row['trades'] and
                (row['closed'] == 0 or _number(row.get('win')) and 0 <= row['win'] <= 1)
                for row in selected_rows)
    closed = sum(row['closed'] for row in selected_rows) if valid else 0
    win = (sum(row['win']*row['closed'] for row in selected_rows if row['closed'])/closed
           if closed else None)
    limit = rules['hard_lines']['win_rate']
    checks.append({'rule': 'win_rate', 'year': None, 'value': win, 'closed': closed,
                   'threshold': limit, 'ok': win is not None and win <= limit + 1e-12})
    if 'credibility' in candidate:
        from studies.martin_luk.rflow_credibility import check
        checks.extend(check(candidate['credibility'], cfg))
    a, b = candidate_score['score'], reference_score['score']
    comparable = all(check['ok'] for check in checks if check['rule'] == 'segment_set')
    gain = a - b if comparable and a is not None and b is not None else None
    qualified = gain is not None and gain >= rules['min_gain'] - 1e-12 and all(c['ok'] for c in checks)
    return {**({'standard': standard} if standard != 'v1' else {}),
            'status': ('accepted' if g1 is True else 'eligible' if g1 is None else 'branch')
            if qualified else 'branch', 'candidate': candidate_score, 'reference': reference_score,
            'gain': gain, 'min_gain': rules['min_gain'], 'checks': checks, 'g1': g1,
            'holdout_used_for_selection': False}


def succeeded(score, cfg):
    rules = cfg['user']['matching']
    return (score['score'] is not None and score['score'] >= rules['success_score'] and
            all(row['parts']['return']['score'] is not None and
                row['parts']['return']['score'] >= rules['success_return_score']
                for row in score['annual'].values()))
