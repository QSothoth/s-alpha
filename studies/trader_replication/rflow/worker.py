"""Run one reviewed evaluator inside the frozen-data and single-process boundary."""
import importlib.util
import json
import os
from pathlib import Path
import sys

from . import profile
from .adopt import ROOT


def install_guard(cfg, work, phase, directory):
    from studies.trader_replication import funnel

    data_root = (ROOT/'data').resolve()
    allowed = [(ROOT/item['path']).resolve() for item in cfg['datasets']['items']]
    allowed += [(ROOT/item['path']).resolve() for item in cfg['datasets'].get('derived_caches', [])
                if item.get('producer', '').startswith('studies.trader_data')]
    artifacts = {(ROOT/item['path']).resolve() for item in cfg['datasets'].get('artifacts', [])}
    evaluation = {(ROOT/item['path']).resolve() for item in cfg['datasets'].get('evaluation', [])}
    holdout = str(cfg.get('holdout', {}).get('year', ''))
    holdout_card = (directory/'behaviour'/f'{holdout}.json').resolve() if holdout else None
    work = work.resolve()

    def guard(event, args):
        if event in ('socket.connect', 'socket.bind', 'socket.getaddrinfo', 'subprocess.Popen', 'os.system'):
            raise PermissionError('worker is offline and single process')
        if event != 'open' or isinstance(args[0], int):
            return
        path = Path(os.fsdecode(args[0])).resolve()
        flags = args[2]
        writing = flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        if writing and not path.is_relative_to(work):
            raise PermissionError('worker writes are limited to its work directory')
        if not writing and path.is_relative_to(data_root) and not any(path.is_relative_to(p) for p in allowed):
            raise PermissionError('data path is outside the approved whitelist')
        if (not writing and path.is_relative_to(ROOT/'studies') and 'reports' in path.parts
                and path.suffix in ('.json', '.npy', '.npz', '.csv', '.gz') and path not in artifacts):
            raise PermissionError('report artifact is outside the approved whitelist')
        if not writing and funnel._EXECUTING.get() and path in evaluation:
            raise PermissionError('evaluation input requested during strategy execution')
        if not writing and phase == 'selection' and path == holdout_card:
            raise PermissionError('holdout behaviour card is unavailable during selection')
    sys.addaudithook(guard)


def main():
    directory, worker_path, plan_path, candidate, phase, output = map(Path, sys.argv[1:])
    candidate, phase = str(candidate), str(phase)
    cfg = profile.load(directory)
    plan = profile.read(plan_path)
    work = output.parent
    sys.dont_write_bytecode = True
    install_guard(cfg, work, phase, directory)
    if phase == 'selection':
        years = set(map(str, cfg['selection_years']))
        cards = cfg['behaviour_card']
        cfg['behaviour_card'] = {k: v for k, v in cards.items() if k in years}
        if 'by_state' in cards:
            cfg['behaviour_card']['by_state'] = {k: v for k, v in cards['by_state'].items() if k in years}
        cfg.pop('holdout', None)
    spec = importlib.util.spec_from_file_location('rflow_reviewed_worker', worker_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    result = module.evaluate(plan, candidate, phase, cfg)
    with output.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, ensure_ascii=False, allow_nan=False)
        stream.write('\n')


if __name__ == '__main__':
    main()
