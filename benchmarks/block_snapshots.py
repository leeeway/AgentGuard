"""Compare whole-file and block storage for repeated one-byte edits."""
import argparse
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from agentguard import core, objects
from agentguard.snapshots import SessionSnapshots


def measure(mib, edits, use_blocks):
    with TemporaryDirectory() as directory:
        root = Path(directory)
        core.initialize(root)
        asset = root / 'asset'
        with asset.open('wb') as stream:
            for i in range(mib):
                stream.write(i.to_bytes(8, 'big').ljust(1024 * 1024, b'x'))
        settings = {'snapshots': {'block_dedup': use_blocks}}
        times = []
        identities = []
        for index in range(edits):
            session = SessionSnapshots(root, settings, True)
            record = {'id': f'{index:020d}-' + 'a' * 32}
            start = perf_counter()
            session.save_phase(record, 'before')
            before = perf_counter() - start
            with asset.open('r+b') as stream:
                stream.seek((index % mib) * 1024 * 1024 + 64)
                stream.write(bytes([(index // mib) % 100]))
            start = perf_counter()
            session.save_phase(record, 'after')
            times.append((before, perf_counter() - start))
            identities.append(tuple(record[k]['asset']['object'] for k in ('before', 'after')))
        usage = objects.storage_usage(root)
        # Check the final snapshot against the workspace outside of the timing window.
        if objects.file_bytes(root, record['after']['asset']) != asset.read_bytes():
            raise RuntimeError('Final snapshot differs from the workspace')
        return identities, times, usage['total_bytes']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mib', type=int, default=64)
    parser.add_argument('--edits', type=int, default=5)
    args = parser.parse_args()
    if args.mib < 2 or args.edits < 1:
        parser.error('Use at least 2 MiB and one edit.')
    reference = None
    for name, use_blocks in [('whole', False), ('blocks', True)]:
        identities, times, size = measure(args.mib, args.edits, use_blocks)
        if reference is not None and identities != reference:
            raise RuntimeError('Content digests differ between storage modes')
        reference = identities
        end = median(t[1] for t in times)
        total = sum(a + b for a, b in times)
        print(f'{name}: first capture={times[0][0]:.3f}s final median={end:.3f}s '
              f'total={total:.3f}s storage={size / 1024**2:.2f} MiB')


if __name__ == '__main__':
    main()
