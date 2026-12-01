"""Build the official evaluator's full same-slot pool in independent date shards."""
from __future__ import annotations

import argparse
import hashlib
import json
import multiprocessing as mp
import pickle
from pathlib import Path

from . import sources, verify


def _prepare(args):
    root, path, start, end = args
    if not path.exists():
        panels, dates = sources.load_dev_panels(root, path.parent, start_date=start, end_date=end)
        universe = verify.VerifyUniverse(panels, dates)
        with path.with_suffix(".tmp").open("wb") as out:
            pickle.dump(universe, out, protocol=5)
        path.with_suffix(".tmp").replace(path)
    return path.name


def dataset_fingerprint(data_root: Path):
    marker = data_root / ".dev_truncated_v1.json"
    digest = hashlib.sha256()
    for src in (Path(sources.__file__), Path(verify.__file__), Path(__file__), Path(__file__).with_name("signal_spec.py"), marker, data_root / "manifest.json"):
        digest.update(src.name.encode())
        digest.update(src.read_bytes())
    # Bind the runtime cache to the actual immutable archive contents.
    for group in ("index", "bars_1m", "daily"):
        for src in sorted((data_root / group).glob("*.gz")):
            digest.update(str(src.relative_to(data_root)).encode())
            digest.update(str(src.stat().st_size).encode())
            with src.open("rb") as stream:
                for block in iter(lambda: stream.read(1 << 20), b""):
                    digest.update(block)
    return digest.hexdigest()

def prepare(data_root: Path, cache_dir: Path, workers: int):
    marker = data_root / ".dev_truncated_v1.json"
    if not marker.is_file() or json.loads(marker.read_text())["sealed_excluded_from"] != sources.SEALED_TEST_START:
        raise ValueError("Seed 2 requires the physically truncated development archive")
    cache = cache_dir / dataset_fingerprint(data_root)
    view = cache / "price_only"
    view.mkdir(parents=True, exist_ok=True)
    for name in ("manifest.json", marker.name, "index", "daily", "bars_1m"):
        dest = view / name
        if not dest.exists():
            dest.symlink_to((data_root / name).resolve())
    rows = sources._read_csv_gz(view / "index/HK.800000_daily.csv.gz")
    dates = sorted({r["time_key"][:10] for r in rows if sources.DEV_START <= r["time_key"][:10] <= sources.DEV_END})
    jobs = [(view, cache / f"{d}.pkl", d, dates[min(i+9, len(dates)-1)])
            for i, d in enumerate(dates) if i % 10 == 0]
    if not jobs:
        raise ValueError("Empty development calendar")
    missing = [job for job in jobs if not job[1].exists()]
    if missing:
        with mp.get_context("fork").Pool(min(workers, len(missing))) as pool:
            for name in pool.imap_unordered(_prepare, missing):
                print("Prepared", name, flush=True)
    return dates, [j[1] for j in jobs]


def load_universe(data_root: Path, cache_dir: Path, workers: int):
    dates, paths = prepare(data_root, cache_dir, workers)
    merged = verify.VerifyUniverse([], dates)
    merged.dataset_fingerprint = paths[0].parent.name
    for path in paths:
        with path.open("rb") as stream:
            shard = pickle.load(stream)
        merged.prepared.extend(shard.prepared)
        for key in ("pool_0m_matrix", "pool_0m_mean", "pool_2m_mean"):
            getattr(merged, key).update(getattr(shard, key))
    # Match monolithic loader's symbol-major, then chronological order including RNG draws.
    symbols = json.loads((data_root / "manifest.json").read_text())["universe_symbols"]
    order = {symbol: i for i, symbol in enumerate(symbols)}
    merged.prepared.sort(key=lambda p: (order[p.panel.symbol], p.panel.date))
    return merged


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data_root", type=Path)
    parser.add_argument("cache_dir", type=Path)
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    prepare(args.data_root, args.cache_dir, args.workers)
