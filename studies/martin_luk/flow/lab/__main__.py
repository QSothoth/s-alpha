"""Build selection-period caches and run frozen-panel experiments."""
import argparse
from pathlib import Path

from .guard import JOBS, L1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('cache-l1', 'cache-l2', 'fit', 'replay', 'run', 'report', 'verify-parity', 'test'):
        command = commands.add_parser(name)
        command.add_argument('--out', type=Path, default=JOBS / 'infra-v1')
        if name == 'cache-l1':
            command.add_argument('--cache-dir', type=Path, default=L1)
        if name in ('fit', 'replay', 'run'):
            command.add_argument('--spec', type=Path, required=True)
        if name in ('replay', 'run'):
            command.add_argument('--track', choices=('fast', 'full'), default='fast')
        if name == 'test':
            command.add_argument('--tier', choices=('fast', 'full'), required=True)
    args = parser.parse_args()
    args.out = args.out.resolve()
    if args.command == 'test':
        from .test_runner import test
        return test(args.out, args.tier)
    if args.command == 'report':
        from .guard import read_json
        from .report import finalize_parity, report
        checks = args.out / 'account-checks.json'
        if checks.is_file():
            finalize_parity(args.out, read_json(checks))
        else:
            report(args.out)
        return 0
    from .cache import build_l1_cache, build_l2_cache, write_json

    if args.command == 'cache-l1':
        manifest = build_l1_cache(args.out, args.cache_dir)
        print(f'L1 validated through {manifest["max_date"]}: {manifest["shape"]}', flush=True)
    elif args.command == 'cache-l2':
        manifest = build_l2_cache(args.out)
        write_json(args.out / 'v2.json', dict(
            folds=list(manifest['folds']), models=len(manifest['sha256']),
            l1_manifest_sha256=manifest['l1_manifest_sha256'], verified_ad1=['pooled', 'forward']))
        print(f'L2 validated through {manifest["max_date"]}: {len(manifest["sha256"])} grids', flush=True)
    elif args.command == 'verify-parity':
        from .report import finalize_parity
        from .verify_parity import run_parity
        data = finalize_parity(args.out, run_parity(args.out))
        return int(data['matched'] != data['expected'])
    else:
        from .fit import fit_candidates
        from .replay import batch
        from .report import render_experiment
        from .spec import load_spec

        experiment = load_spec(args.spec)
        guard = fit_candidates(args.out, experiment) if args.command in ('fit', 'run') else None
        if args.command in ('replay', 'run'):
            result = batch(args.out, experiment, args.track, guard)
            render_experiment(args.out, result)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
