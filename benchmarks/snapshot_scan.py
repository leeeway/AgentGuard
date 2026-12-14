"""Compare full and incremental session captures in an isolated, warm object store."""
import argparse
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
import uuid

from agentguard import core
from agentguard.snapshots import SessionSnapshots


def measure(root, paths, changed, incremental):
    record = {'id': '0' * 20 + '-' + uuid.uuid4().hex}
    snapshots = SessionSnapshots(root, {}, incremental)
    start = perf_counter()
    snapshots.save_phase(record, 'before')
    before = perf_counter() - start
    for path in paths[:changed]:
        with path.open('r+b') as stream:
            stream.write(b'!')
    start = perf_counter()
    snapshots.save_phase(record, 'after')
    after = perf_counter() - start
    for path in paths[:changed]:
        with path.open('r+b') as stream:
            stream.write(b'.')
    saved = core.load_session_manifest(root, record['id'])
    return (before, after), saved


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--files', type=int, default=1024)
    parser.add_argument('--kib', type=int, default=64)
    parser.add_argument('--changed', type=int, default=10)
    parser.add_argument('--rounds', type=int, default=3)
    args = parser.parse_args()
    if min(args.files, args.kib, args.rounds) < 1 or not 0 <= args.changed <= args.files:
        parser.error('Use positive sizes and rounds, with 0 <= changed <= files.')

    with TemporaryDirectory() as directory:
        root = Path(directory)
        core.initialize(root)
        paths = [root / f'{i:08d}' for i in range(args.files)]
        for path in paths:
            path.write_bytes(('.' + path.name).encode().ljust(args.kib * 1024, b'x'))
        _, reference = measure(root, paths, args.changed, False)
        samples = {False: [], True: []}
        reused = []
        for i in range(args.rounds):
            for incremental in ((False, True) if i % 2 == 0 else (True, False)):
                times, saved = measure(root, paths, args.changed, incremental)
                if any(identity(saved[field]) != identity(reference[field]) for field in ('before', 'after')):
                    raise RuntimeError('Snapshot contents differ between runs')
                samples[incremental].append(times)
                if incremental:
                    reused.append(saved['incremental_scans']['after']['reused_files'])
        print(f'{args.files} files x {args.kib} KiB, {args.changed} changed, {args.rounds} rounds')
        for incremental, runs in samples.items():
            before, after = map(median, zip(*runs))
            total = median(a + b for a, b in runs)
            mode = 'incremental' if incremental else 'full'
            print(f'{mode} median: before={before:.3f}s after={after:.3f}s total={total:.3f}s')
        print(f'Median files reused in final scan: {median(reused)}')


def identity(manifest):
    return {key: (entry['mode'], entry['object']) for key, entry in manifest.items()}


if __name__ == '__main__':
    main()
