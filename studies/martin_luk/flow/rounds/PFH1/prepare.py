"""Read the pinned QO1 inputs and export their selection-only evaluation labels."""
from unittest.mock import patch

from studies.martin_luk.flow.rounds.CP1.run import guard_dates
from studies.martin_luk.flow.rounds.QO1 import run as qo

from .build import OUT, PREREG, WORK

vr, ea = qo.vr, qo.ea


def execution_inputs():
    qo.require_limits()
    assert PREREG.read_bytes() == (OUT / PREREG.name).read_bytes()
    guard = ea.Q.guard

    def allow_work(directory, extra_arrays=()):
        guard(directory, (*extra_arrays, WORK.resolve()))

    with patch.object(ea.Q, 'guard', allow_work):
        result = vr.prepare()
    ea.Q.OUT = OUT
    context = result[0]
    guard_dates(context['days'], '2023-01-01')
    for row in context['rows']:
        guard_dates([row[k] for k in ('entry_date', 'window_lo', 'window_hi') if row[k]], '2024-01-01')
    return result


def main():
    context, *_ = execution_inputs()
    fields = ('days', 'codes', 'rows', 'ledger_sha', 'pins')
    labels = {field: context[field] for field in fields}
    labels['legs'] = context['snap']['legs']
    with (WORK / 'labels.json').open('x', encoding='utf-8') as stream:
        ea.dn.write_row(stream, labels)
    print('Selection ledger:', len(labels['rows']), 'entries and', len(labels['legs']), 'legs', flush=True)


if __name__ == '__main__':
    main()
