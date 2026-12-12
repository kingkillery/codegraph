"""Executable G9 counterexample and real CLI probe. Run without -O."""
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile


BEFORE = 'def replace():\n    return 7\n'
AFTER = BEFORE.replace('7', '99')


def proof():
    # Same snapshots, including the same old DB, before and after one save.
    edit = (BEFORE, BEFORE.replace('7', '99'))
    recreate = (BEFORE, ''.join(['def replace():\n', '    return 99\n']))
    assert edit == recreate
    # Equality of any two physical keys has exactly these two outcomes.
    # Exhaust all functions from this singleton observation to that Boolean.
    worlds = [(edit, True), (recreate, False)]
    for answer in (False, True):
        policy = {edit: answer}
        assert sum(policy[obs] != required for obs, required in worlds) == 1
    # A single authoritative continuity bit is sufficient for this pair only.
    refinement = {(edit, 0): True, (recreate, 1): False}
    assert all(refinement[obs, bit] == want for bit, (obs, want) in enumerate(worlds))
    print('snapshot-only policies: 0/2 correct in both worlds; minimum extra bits: 1')

    # For m prior and n current indistinguishable declarations, any partial
    # bijection may be the intended continuity relation. New births are not
    # assigned durable keys here: this counts correspondence information only.
    from itertools import product
    from math import comb, factorial

    for m, n in product(range(6), repeat=2):
        worlds = set()
        for links in product(range(-1, m), repeat=n):
            survivors = [i for i in links if i >= 0]
            if len(set(survivors)) == len(survivors):
                worlds.add(links)
        count = sum(comb(m, k) * comb(n, k) * factorial(k)
                    for k in range(min(m, n) + 1))
        assert len(worlds) == count
        bits = (count - 1).bit_length()
        assert count <= 2 ** bits and (not bits or 2 ** (bits - 1) < count)
        # Enumerative coding reaches the lower bound for this observable pair.
        decoder = sorted(worlds)
        encoder = {world: index for index, world in enumerate(decoder)}
        assert all(decoder[encoder[w]] == w for w in worlds)
    print('5-to-5 correspondence worlds:', count, 'minimum fixed-width bits:', bits)


def probe(root, command, text):
    root.mkdir(exist_ok=True)
    (root / 'sample.py').write_bytes(text.encode())
    subprocess.run([shutil.which('codegraph'), *command.split()], cwd=root,
                   check=True, timeout=60, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    with closing(sqlite3.connect(root / '.codegraph/codegraph.db')) as db:
        (row,) = db.execute("SELECT id,start_line,end_line FROM nodes WHERE kind='function'")
        assert row[1:] == (1, len(text.splitlines()))
        (edge,) = db.execute('SELECT source,target,kind FROM edges')
        assert edge == ('file:sample.py', row[0], 'contains')
        return row[0]


if __name__ == '__main__':
    proof()
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory)
        live = base / 'live'
        original = probe(live, 'init -y', BEFORE)
        stable = []
        for label, text in [('spaces', BEFORE.replace('return ', 'return   ')),
                            ('blank', BEFORE.replace(':', ':\n')),
                            ('body', AFTER)]:
            current = probe(live, 'sync', text)
            assert current == probe(base / label, 'init -y', text)
            print(label, 'stable:', current == original)
            stable.append(current == original)
        assert stable == [True, True, False]
