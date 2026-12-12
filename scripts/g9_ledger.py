"""Real CLI differential test for authoritative declaration identities."""
import hashlib
import json
import shutil
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path


def graph(root, command):
    subprocess.run([shutil.which('codegraph'), *command.split()], cwd=root, check=True,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, timeout=60)
    with closing(sqlite3.connect(root / '.codegraph/codegraph.db')) as db:
        rows = list(db.execute("SELECT name,id,start_line,end_line FROM nodes WHERE kind='function' ORDER BY name"))
        assert len(rows) == 3
        ids = {name: key for name, key, *_ in rows}
        edges = sorted(db.execute('SELECT source,target,kind FROM edges'))
        assert (ids['caller'], ids['handler'], 'calls') in edges
        assert (ids['handler'], ids['leaf'], 'calls') in edges
        return rows, edges


def check(root):
    live = root / 'live'
    live.mkdir()
    ledger = live / '.codegraph-identities'
    source = live / 'sample.py'
    states = []
    for step, (body, token) in enumerate([('leaf()', 'A'), ('leaf() + 99', 'A'),
                                          ('leaf() + 99', 'B'), ('leaf() + 99', None)]):
        text = f'def leaf():\n    return 1\n\ndef handler():\n    return {body}\n\ndef caller():\n    return handler()\n'
        if step < 2:
            source.write_bytes(text.encode())
        if step == 1:
            stale = subprocess.run([shutil.which('codegraph'), 'sync'], cwd=live,
                                   timeout=60, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            assert stale.returncode != 0 and b'Stale .codegraph-identities' in stale.stdout, stale.stdout
            with closing(sqlite3.connect(live / '.codegraph/codegraph.db')) as db:
                assert sorted(db.execute('SELECT source,target,kind FROM edges')) == states[0][1]
        if token:
            record = dict(path='sample.py', kind='function', name='handler', identity=token,
                          sha256=hashlib.sha256(text.encode()).hexdigest(), action='continue')
            if step == 2:
                record.update(action='replace', previous='A')
            ledger.write_text(json.dumps(dict(version=1, records=[record])), encoding='utf8')
        else:
            ledger.unlink()
        actual = graph(live, 'sync' if step else 'init -y')
        fresh = root / str(step)
        fresh.mkdir()
        shutil.copy(source, fresh)
        if token:
            shutil.copy(ledger, fresh)
        assert actual == graph(fresh, 'init -y') == graph(live, 'index'), step
        states.append(actual)
    assert states[0] == states[1]
    ids = [dict((name,key) for name,key,*_ in rows) for rows,_ in states]
    assert len({s['handler'] for s in ids}) == 3
    for state, token in zip(ids[:3], ['A', 'A', 'B'], strict=True):
        assert state['handler'] == 'function:ledger:' + token.encode('utf-16-le').hex()
    for name in ['leaf', 'caller']:
        assert len({s[name] for s in ids}) == 1
    print('PASS: body continuity, identical-source replacement, ledger removal, raw calls and fresh rebuilds')


def api_sync(project: Path) -> None:
    """Invoke the checkout's public API, without the CLI's migration path."""
    entry = Path(__file__).resolve().parents[1] / 'dist/index.js'
    program = '''
        const { CodeGraph } = require(process.argv[1]);
        (async () => {
          const graph = await CodeGraph.open(process.cwd());
          try { await graph.sync(); } finally { graph.destroy(); }
        })().catch(error => { console.error(error); process.exitCode = 1; });
    '''
    subprocess.run(['node', '-e', program, str(entry)], cwd=project, check=True, timeout=60)


def migration_snapshot(project: Path) -> tuple[int, list[tuple], list[tuple]]:
    """Compare the stamp, physical declarations with spans, and every edge."""
    with closing(sqlite3.connect(project / '.codegraph/codegraph.db')) as db:
        version, = db.execute("SELECT value FROM project_metadata WHERE key = "
                              "'indexed_with_extraction_version'").fetchone()
        nodes = sorted(db.execute('SELECT id,kind,name,qualified_name,file_path,start_line,'
                                  'start_column,end_line,end_column FROM nodes'))
        edges = sorted(db.execute('SELECT source,target,kind,line,col,metadata,provenance FROM edges'))
        return int(version), nodes, edges


def migrate(root, legacy_cli):
    """Pass a built legacy dist/bin/codegraph.js to test actual v26 storage."""
    live = root / 'legacy'
    fresh = root / 'reference'
    live.mkdir()
    fresh.mkdir()
    text = b'def leaf():\n    return 1\ndef handler():\n    return leaf()\ndef caller():\n    return handler()\n'
    for project in (live, fresh):
        (project / 'sample.py').write_bytes(text)
    (live / 'edited.py').write_bytes(b'class Edited:\n    pass\n')
    subprocess.run(['node', str(legacy_cli), 'init', '-y'], cwd=live, check=True,
                   stdout=subprocess.DEVNULL, stdin=subprocess.DEVNULL, timeout=60)
    with closing(sqlite3.connect(live / '.codegraph/codegraph.db')) as db:
        old = {i for i, in db.execute("SELECT id FROM nodes WHERE kind='function'")}
        assert len(old) == 3
        assert db.execute("SELECT count(*) FROM edges WHERE kind='calls'").fetchone() == (2,)
    before = migration_snapshot(live)
    assert before[0] == 26, 'expected a genuine extraction-version-26 index'
    api = root / 'api'
    shutil.copytree(live, api)
    assert migration_snapshot(api) == before
    # An ordinary incremental sync can refresh edited.py while leaving all
    # three functions in sample.py under their legacy physical IDs.
    for project in (api, live, fresh):
        (project / 'edited.py').write_bytes(b'class Updated:\n    pass\n')
    graph(fresh, 'init -y')
    expected = migration_snapshot(fresh)
    assert expected[0] > 26
    for project, label in [(live, 'CLI sync'), (api, 'CodeGraph.sync()')]:
        for attempt in (1, 2):
            if project == api:
                api_sync(project)
            else:
                graph(project, 'sync --quiet')
            actual = migration_snapshot(project)
            stale = old.intersection(row[0] for row in actual[1])
            assert not stale, f'{label} retained v26 IDs: {sorted(stale)}'
            assert actual == expected, (label, attempt, actual, expected)
        print(f'PASS: {label} v26 migration equals fresh graph on both syncs')


def cross_file(root):
    """A stable endpoint must beat an unrelated same-name method."""
    live = root / 'cross'
    live.mkdir()
    caller = b"import { A } from './classes';\nexport function use() { return A.work(); }\n"
    (live / 'caller.ts').write_bytes(caller)
    graphs = []
    for step, value in enumerate([7, 99]):
        text = (f'export class A {{ static work() {{ return {value}; }} }}\n'
                'export class B { static work() { return 42; } }\n')
        (live / 'classes.ts').write_bytes(text.encode())
        records = [dict(path='classes.ts', sha256=hashlib.sha256(text.encode()).hexdigest(),
                        name='work', kind='method', startLine=line, identity=token,
                        action='continue') for line, token in [(1, 'A'), (2, 'B')]]
        (live / '.codegraph-identities').write_text(json.dumps(dict(version=1, records=records)))
        subprocess.run([shutil.which('codegraph'), *(['sync'] if step else ['init', '-y'])],
                       cwd=live, check=True, timeout=60, stdout=subprocess.DEVNULL)
        with closing(sqlite3.connect(live / '.codegraph/codegraph.db')) as db:
            calls = list(db.execute("SELECT source,target FROM edges WHERE kind='calls' AND source IN "
                                    "(SELECT id FROM nodes WHERE file_path='caller.ts' AND name='use')"))
            assert len(calls) == 1 and calls[0][1] == 'method:ledger:4100', calls
            graphs.append(calls)
    assert graphs[0] == graphs[1]
    print('PASS: exact cross-file endpoint with same-name sibling')


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--legacy-cli', type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        check(Path(directory))
        cross_file(Path(directory))
        if args.legacy_cli:
            migrate(Path(directory), args.legacy_cli.resolve())
