"""Run python scripts/g9.py [history count] against the linked CLI."""
import ast
import hashlib
import json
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


def ledger_id(kind: str, token: str) -> str:
    """Encode a ledger token without consulting the producer or its graph."""
    return f'{kind}:ledger:' + token.encode('utf-16-le').hex()


def mixed_graph(files: dict[str, str], slots: dict[str, list[str]], replacements: dict[str, str]):
    """Oracle for our Python subset. Use AST positions, lexical owners and unique global callees."""
    nodes, edges = Counter(), Counter()
    records, links = [], []
    targets, bodies = {}, {}
    for path, text in files.items():
        file_id = 'file:' + path
        nodes[file_id, 'file', path, path, 1, 0, text.count('\n') + 1, 0] += 1
        sha = hashlib.sha256(text.encode()).hexdigest()
        tokens = iter(slots[path])

        def visit(body, parent, method=False):
            """Bind the next ledger slot to the declaration in lexical order."""
            for stmt in body:
                if isinstance(stmt, ast.ImportFrom):
                    kind, name = 'import', stmt.module
                    # `from lib import work` binds work, not the lib namespace.
                    # The module specifier is a contained import declaration.
                    links.extend((file_id, alias.name, 'imports') for alias in stmt.names)
                elif isinstance(stmt, ast.ClassDef):
                    kind, name = 'class', stmt.name
                else:
                    assert isinstance(stmt, ast.FunctionDef)
                    kind, name = ('method' if method else 'function'), stmt.name
                token = next(tokens)
                key = ledger_id(kind, token)
                record = {'path': path, 'sha256': sha, 'kind': kind, 'name': name,
                          'startLine': stmt.lineno, 'startColumn': stmt.col_offset,
                          'identity': token, 'action': 'continue'}
                if token in replacements:
                    record.update(action='replace', previous=replacements[token])
                records.append(record)
                nodes[key, kind, name, path, stmt.lineno, stmt.col_offset,
                      stmt.end_lineno, stmt.end_col_offset] += 1
                edges[parent, key, 'contains'] += 1
                if isinstance(stmt, ast.ClassDef):
                    visit(stmt.body, key, True)
                elif isinstance(stmt, ast.FunctionDef):
                    # AST dumps omit spacing and coordinates, so movement cannot
                    # satisfy the minimum number of semantic body changes.
                    bodies[token] = (ast.dump(stmt), stmt.lineno, stmt.end_col_offset)
                    if not method:
                        targets.setdefault(name, []).append(key)
                    for call in ast.walk(stmt):
                        if isinstance(call, ast.Call):
                            assert isinstance(call.func, ast.Name)
                            links.append((key, call.func.id, 'calls'))

        visit(ast.parse(text).body, file_id)
        assert next(tokens, None) is None
    for source, name, kind in links:
        target, = targets[name]
        edges[source, target, kind] += 1
    return records, bodies, (nodes, edges)


def measure_mixed(project: Path, files, manifest, expected, command: str):
    """Check all persisted nodes, spans and edges, including file and import nodes."""
    project.mkdir(exist_ok=True)
    for path, text in files.items():
        (project / path).write_bytes(text.encode())
    (project / '.codegraph-identities').write_text(json.dumps(manifest), encoding='utf8')
    subprocess.run([shutil.which('codegraph'), *command.split()], cwd=project, check=True,
                   timeout=180, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    with closing(sqlite3.connect(project / '.codegraph/codegraph.db')) as db:
        nodes = Counter(db.execute('SELECT id,kind,name,file_path,start_line,start_column,'
                                   'end_line,end_column FROM nodes'))
        edges = Counter(db.execute('SELECT source,target,kind FROM edges'))
    ids = {row[0] for row in nodes}
    assert len(ids) == nodes.total() == expected[0].total(), 'mixed: missing or colliding declarations'
    assert all(a in ids and b in ids for a, b, _ in edges), 'mixed: dangling endpoint'
    for label, actual, want in [('declarations/spans', nodes, expected[0]), ('edges', edges, expected[1])]:
        assert actual == want, (f'mixed {command} {label}', 'missing', (want - actual).most_common(3),
                                'extra', (actual - want).most_common(3))
    return nodes, edges


def mixed_fixture() -> None:
    """Only the ledger replaces work; the unchanged caller must follow its new endpoint."""
    with tempfile.TemporaryDirectory() as td:
        for stage in range(2):
            files = {'lib.py': 'class A:\n    def same(self):\n        return 1\n'
                               'class B:\n    def same(self):\n        return 2\n'
                               'def twin():\n    return 3\ndef twin():\n    return 3\n'
                               f'def keep():\n    return {stage}\ndef work():\n    return 4\n',
                     'user.py': 'from lib import work\ndef use():\n    return work()\n'}
            slots = {'lib.py': ['A', 'A.same', 'B', 'B.same', 't1', 't2', 'keep', f'work{stage}'],
                     'user.py': ['lib', 'use']}
            records, _, expected = mixed_graph(files, slots, {'work1': 'work0'} if stage else {})
            manifest = {'version': 1, 'records': records}
            actual = measure_mixed(Path(td) / 'live', files, manifest, expected, 'sync' if stage else 'init -y')
            assert actual == measure_mixed(Path(td) / str(stage), files, manifest, expected, 'init -y')
    print('PASS: mixed fixture with scoped siblings, twins, continuation, replacement and cross-file call')


def mixed_sources(start: int, stop: int, stage: int):
    """Pack ten declarations per family; import and file nodes are additional."""
    files, slots, replacements, retired = {}, {}, {}, []
    for offset in range(start, stop, 100):
        module = f'providers{offset}'
        library, client = module + '.py', f'clients{offset}.py'
        blocks, users, imports = [], [], []
        for seed in range(offset, min(offset + 100, stop), 10):
            # A short last family is useful when bisecting a failing range.
            if seed + 10 > stop:
                for j in range(seed, stop):
                    blocks.append(([f'tail{j}'], f'def tail{j}():\n    return {stage}'))
                break
            name = f'work{seed}'
            token = f'{name}@{stage}'
            if stage:
                replacements[token] = f'{name}@{stage - 1}'
                retired.extend(f'{name}@{old}' for old in range(stage - 1))
            # work is replaced even at identical body; keep changes its callee.
            callee = name if (seed // 10 + stage) % 2 else f'alt{seed}'
            blocks.extend([
                ([token], f'def {name}():\n    return {seed}'),
                ([f'keep{seed}'], f'def keep{seed}():\n    return {callee}()'),
                ([f'alt{seed}'], f'def alt{seed}():\n    return {seed} + {stage}'),
            ])
            for scope in ('A', 'B'):
                owner = scope + str(seed)
                value = seed + (stage if scope == 'A' else 7)
                blocks.append(([owner, owner + '.same'],
                               f'class {owner}:\n    def same{seed}(self):\n        return {value}'))
                blocks.append(([owner + '.twin'], f'def twin{seed}():\n    return 3'))
            imports.append(name)
            users.append(([f'use{seed}'], f'def use{seed}():\n    return {name}()'))

        # Layout uses its own stream, never the edit/replacement decisions.
        # Half the clients stay byte-identical while their targets are replaced.
        for path, parts in [(library, blocks), (client, users)]:
            if not parts:
                continue
            frozen = path == client and (offset // 100) % 2 == 0
            rng = random.Random(f'{path}:{0 if frozen else stage}')
            rng.shuffle(parts)
            files[path], slots[path] = '', []
            if path == client:
                files[path] = f'from {module} import {", ".join(imports)}\n'
                slots[path].append(module)
            for identities, text in parts:
                spaces = ' ' * rng.randrange(1, 6)
                files[path] += '\n' * rng.randrange(1, 5) + text.replace('return ', 'return' + spaces) + '\n'
                slots[path].extend(identities)
    return files, slots, replacements, retired


def mixed_batch(start: int, stop: int) -> None:
    """Compare real updates and independent fresh projects to an AST oracle on every save."""
    previous, prior_bodies, history = {}, {}, set()
    with tempfile.TemporaryDirectory() as td:
        for stage in range(3):
            files, slots, replacements, retired = mixed_sources(start, stop, stage)
            records, bodies, expected = mixed_graph(files, slots, replacements)
            manifest = {'version': 1, 'records': records, 'retired': retired}
            by_selector = {(r['path'], r['startLine'], r['startColumn']): r['identity'] for r in records}
            assert len(by_selector) == len(records)
            active = {r['identity'] for r in records if r['kind'] != 'import'}
            assert len(active) == stop - start
            groups = (stop - start) // 10
            methods = Counter((r['path'], r['name']) for r in records if r['kind'] == 'method')
            assert sum(n == 2 for n in methods.values()) == groups
            duplicates = Counter((r['path'], r['name']) for r in records if r['kind'] == 'function')
            assert sum(n == 2 for n in duplicates.values()) == groups
            paths = {row[0]: row[3] for row in expected[0]}
            cross = sum(n for (a, b, k), n in expected[1].items() if k == 'calls' and paths[a] != paths[b])
            assert cross == groups
            common = bodies.keys() & prior_bodies.keys()
            edits = {t for t in common if bodies[t][0] != prior_bodies[t][0]}
            if stage:
                assert 5 * len(edits) >= len(active), 'mixed: too few body edits'
                if groups >= 10:
                    assert any(bodies[t][1] != prior_bodies[t][1] for t in common - edits)
                    assert any(bodies[t][2] != prior_bodies[t][2] for t in common - edits)
            prior_bodies = bodies

            actual = measure_mixed(Path(td) / 'live', files, manifest, expected, 'sync' if stage else 'init -y')
            assert actual == measure_mixed(Path(td) / str(stage), files, manifest, expected, 'init -y')
            current = {by_selector[path, line, col]: key
                       for key, kind, _, path, line, col, *_ in actual[0] if kind not in ('file', 'import')}
            assert current.keys() == active
            if stage:
                assert len(replacements) == groups
                assert previous.keys() - active == set(replacements.values())
                assert active - previous.keys() == replacements.keys()
                assert all(current[t] == previous[t] for t in active & previous.keys()), 'mixed: churn'
                assert not history.intersection(current[t] for t in replacements), 'mixed: false continuity'
            previous = current
            history.update(current.values())
            print(f'mixed [{start},{stop}) stage={stage} symbols={len(active)} replacements={len(replacements)} '
                  f'body edits={len(edits)} cross-file calls={cross} edges={actual[1].total()}', flush=True)
    print('PASS: churn=0 false continuity=0 collisions=0 dangling=0 span errors=0 edge drift=0')


def packed_histories(start, stop, *, ledger=False, crossover=False, mixed=False):
    """Exercise actual three-save histories in bounded, disjoint batches.

    A symbol's three layouts encode its seed in base 100. Each layout has
    independent leading gap and return-token spacing. No history is inferred
    from another. A shared file tests interference between adjacent edits.
    """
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
        if mixed:
            mixed_batch(offset, min(offset + 10000, stop))
            continue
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
    elif sys.argv[1:] == ['--mixed-fixture']:
        mixed_fixture()
    elif sys.argv[1:2] == ['--mixed']:
        packed_histories(*map(int, sys.argv[2:]), mixed=True)
    elif sys.argv[1:2] == ['--packed']:
        packed_histories(*map(int, sys.argv[2:]))
    elif sys.argv[1:2] == ['--ledger']:
        packed_histories(*map(int, sys.argv[2:]), ledger=True)
    elif sys.argv[1:2] == ['--crossover']:
        packed_histories(*map(int, sys.argv[2:]), ledger=True, crossover=True)
    else:
        check(int(sys.argv[1]) if len(sys.argv)>1 else 1000)
