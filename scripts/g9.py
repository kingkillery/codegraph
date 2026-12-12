"""Run python scripts/g9.py [history count] against the linked CLI."""
import ast
from collections import Counter
from contextlib import closing
from pathlib import Path
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile


def render(seed, stage):
    rng = random.Random(seed)
    parts = [f'def leaf_{seed}():\n    return 1',
             f'def handler_{seed}():\n    return leaf_{seed}()',
             f'def caller_{seed}():\n    return handler_{seed}()',
             'class A:\n    def same(self):\n        return 2',
             'class B:\n    def same(self):\n        return 3',
             'def twin():\n    return 4', 'def twin():\n    return 5',
             'def outer():\n    def inner():\n        return 6\n    return inner()',
             'def replace():\n    return 7']
    if stage in (1, 2):
        rng.shuffle(parts)
        if stage == 2:
            parts[parts.index('def replace():\n    return 7')] = 'def replace():\n    return 99'
            parts.reverse()
        parts = ['# spacer\n' * rng.randint(1, 5) + part for part in parts]
    return '\n\n'.join(parts) + '\n'


def snapshot(root, sources):
    with closing(sqlite3.connect(root / '.codegraph/codegraph.db')) as db:
        rows = list(db.execute("select file_path, name, start_line, end_line, id, kind from nodes where kind != 'file'"))
        edges = Counter(db.execute('select source,target,kind from edges'))
        ids = {i for i, in db.execute('select id from nodes')}
    assert all(a in ids and b in ids for a,b,_ in edges)
    spans = {(p,n,s,e): (i,k) for p,n,s,e,i,k in rows}
    result = {}
    # Collect call endpoints per file during the AST walk. Rescanning all
    # declarations per file costs 12 million visits per 1,000-file snapshot.
    for j, (p, text) in enumerate(sources.items()):
        names = {}
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef)):
                key = p,node.name,node.lineno,node.end_lineno
                i,k = spans[key]
                result[p,node.name,ast.get_source_segment(text,node)] = i,k
                names[node.name] = i
        for a,b in [('caller','handler'),('handler','leaf')]:
            assert edges[names[f'{a}_{j}'], names[f'{b}_{j}'], 'calls'] == 1
    assert len(result) == len(rows) == len(set(result.values()))
    return result, edges


def index(root, sources, command):
    root.mkdir(exist_ok=True)
    for p,text in sources.items():
        (root/p).write_bytes(text.encode())
    subprocess.run([shutil.which('codegraph'), *command.split()], cwd=root, check=True,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, timeout=120)
    return snapshot(root,sources)


def check(n):
    assert len({render(j,1).replace(str(j), 'X') for j in range(n)}) == n
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)/'live'
        changes = Counter()
        seen = {}
        prior, old_edges = {}, Counter()
        for stage in range(4):
            sources = {f'm{j}.py':render(j, stage) for j in range(n)}
            current, edges = index(root,sources,'sync' if stage else 'init -y')
            if stage:
                assert (current,edges) == index(root,sources,'index')
                assert (current,edges) == index(Path(td)/str(stage),sources,'init -y')
                shared = current.keys() & prior.keys()
                changes['stable opportunities'] += len(shared)
                changes['churn'] += sum(current[x]!=prior[x] for x in shared)
                expected = old_edges.copy()
                for entries, delta in [(prior, -1), (current, 1)]:
                    for key in entries.keys() - shared:
                        assert key[1] == 'replace'
                        expected['file:' + key[0], entries[key][0], 'contains'] += delta
                changes['edge delta'] += sum((expected-edges).values()) + sum((edges-expected).values())
            for x,key in current.items():
                changes['false reuse'] += seen.setdefault(key,x) != x
            prior,old_edges = current,edges
            print(stage,changes,flush=True)
        assert not (changes['churn'] or changes['false reuse'] or changes['edge delta'])


def transition_cover():
    """Compose measured edges, not independent runs of the entire history.

    Each of 100 layouts has 10 leading offsets and 10 inter-function gaps.
    Rotate through all 100 destinations per source. Check every resulting
    projected graph against fresh extraction, including absolute line spans.
    """
    from itertools import product

    def layout(j, state):
        lead, gap = divmod(state, 10)
        return ('\n' * lead + f'def leaf_{j}():\n    return 1\n' + '\n' * gap
                + f'def handler_{j}():\n    return leaf_{j}()\n'
                + f'def caller_{j}():\n    return handler_{j}()\n')

    states = range(100)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / 'live'
        def sources(offset):
            return {f'm{j}.py': layout(j, (j + offset) % 100) for j in states}

        reference = index(root, sources(0), 'init -y')
        transitions = set()
        offset = 0
        for step in range(100):
            dest = (offset + step) % 100
            files = sources(dest)
            actual = index(root, files, 'sync')
            assert actual == reference == index(Path(td) / str(step), files, 'init -y'), step
            transitions.update(((j + offset) % 100, (j + dest) % 100) for j in states)
            offset = dest
        assert transitions == set(product(states, repeat=2))
        histories = sum((a, b) in transitions and (b, c) in transitions
                        for a, b, c in product(states, repeat=3))
        assert histories == 1_000_000
        print('measured transitions:', len(transitions), 'composed layout triples:', histories)


def packed_histories(start, stop, *, ledger=False, crossover=False):
    """Exercise actual three-save histories in bounded, disjoint batches.

    A symbol's three layouts encode its seed in base 100. Each layout has
    independent leading gap and return-token spacing. No history is inferred
    from another. A shared file tests interference between adjacent edits.
    """
    import hashlib
    import json
    import os

    if crossover:
        # Reject a missing or incompatible binary rather than comparing two
        # fallback runs. The actual release binary is provided by the caller.
        assert os.environ.get('CODEGRAPH_KERNEL_PATH')
        assert os.environ.get('CODEGRAPH_KERNEL') == '1'
        subprocess.run(['node', str(Path(__file__).with_name('g9-direct.cjs')), '--require-native'],
                       check=True, timeout=60)

    assert 0 <= start < stop <= 1_000_000
    for offset in range(start, stop, 10000):
        with tempfile.TemporaryDirectory() as td:
            live = Path(td) / 'live'
            reference = None
            for stage in range(3):
                expected = {}
                files = {}
                for seed in range(offset, min(offset + 10000, stop)):
                    name = f'f{seed}'
                    path = f'p{seed // 100}.py'
                    gap, spaces = divmod(seed // (100 ** stage) % 100, 10)
                    text = files.get(path, '') + '\n' * gap
                    line = text.count('\n') + 1
                    value = str(stage * 100 + 10 * gap + spaces) if ledger else '7'
                    files[path] = text + f'def {name}():\n    return {" " * spaces}{value}\n'
                    expected[name] = path, line, line + 1, 11 + spaces + len(value)

                def measure(project, command):
                    project.mkdir(exist_ok=True)
                    for path, text in files.items():
                        (project / path).write_bytes(text.encode())
                    if ledger:
                        hashes = {p: hashlib.sha256(t.encode()).hexdigest() for p,t in files.items()}
                        records = [dict(path=span[0], sha256=hashes[span[0]], name=n,
                                        kind='function', identity=n, action='continue')
                                   for n,span in expected.items()]
                        (project / '.codegraph-identities').write_text(
                            json.dumps(dict(version=1, records=records)), encoding='utf8')
                    environment = os.environ.copy()
                    if crossover:
                        environment['CODEGRAPH_KERNEL'] = '1' if project == live else '0'
                    subprocess.run([shutil.which('codegraph'), *command.split()], cwd=project,
                                   check=True, timeout=180, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, env=environment)
                    with closing(sqlite3.connect(project / '.codegraph/codegraph.db')) as db:
                        rows = list(db.execute('SELECT name,id,file_path,start_line,end_line,end_column '
                                               "FROM nodes WHERE kind='function'"))
                        ids = {name:key for name,key,*_ in rows}
                        assert len(rows) == len(set(ids.values())) == len(expected)
                        if ledger:
                            assert ids == {n:'function:ledger:' + n.encode('utf-16-le').hex()
                                           for n in expected}
                        assert {name:tuple(span) for name,_,*span in rows} == expected
                        edges = Counter(db.execute('SELECT source,target,kind FROM edges'))
                        assert edges == Counter(('file:' + expected[n][0], key, 'contains')
                                                for n,key in ids.items())
                        assert set(db.execute("SELECT id FROM nodes WHERE kind='file'")) == {
                            ('file:' + path,) for path in files}
                        return ids, edges

                current = measure(live, 'sync' if stage else 'init -y')
                if stage:
                    assert current == reference == measure(Path(td) / str(stage), 'init -y')
                reference = current
            print('verified through', min(offset + 10000, stop), flush=True)


if __name__ == '__main__':
    if not __debug__:
        raise RuntimeError('G9 requires enabled assertions')
    if sys.argv[1:] == ['--transition-cover']:
        transition_cover()
    elif sys.argv[1:2] == ['--packed']:
        packed_histories(*map(int, sys.argv[2:]))
    elif sys.argv[1:2] == ['--ledger']:
        packed_histories(*map(int, sys.argv[2:]), ledger=True)
    elif sys.argv[1:2] == ['--crossover']:
        packed_histories(*map(int, sys.argv[2:]), ledger=True, crossover=True)
    else:
        check(int(sys.argv[1]) if len(sys.argv)>1 else 1000)
