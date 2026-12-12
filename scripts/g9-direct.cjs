// A long-lived caller of indexFiles must observe ledger-only edits without reopening.
const assert = require('node:assert/strict');
const {createHash} = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {DatabaseSync} = require('node:sqlite');
const {CodeGraph} = require('../dist/index');

async function check() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'g9-direct-'));
  let graph, db;
  try {
    const text = 'def f():\n    return 1\n';
    fs.writeFileSync(path.join(root, 'a.py'), text);
    graph = await CodeGraph.init(root);
    await graph.indexAll();
    db = new DatabaseSync(path.join(root, '.codegraph', 'codegraph.db'), {readOnly: true});
    const select = db.prepare("SELECT id FROM nodes WHERE name='f' AND kind='function'");
    const initial = select.get().id;
    const manifest = path.join(root, '.codegraph-identities');
    const record = {path: 'a.py', kind: 'function', name: 'f', identity: 'alpha', action: 'continue',
      sha256: createHash('sha256').update(text).digest('hex')};
    for (const token of ['alpha', 'beta']) {
      if (token === 'beta') Object.assign(record, {identity: token, action: 'replace', previous: 'alpha'});
      fs.writeFileSync(manifest, JSON.stringify({version: 1, records: [record]}));
      assert.deepEqual(graph.getChangedFiles().modified, ['a.py']);
      await graph.indexFiles(['a.py']);
      assert.equal(select.get().id, `function:ledger:${Buffer.from(token, 'utf16le').toString('hex')}`);
    }
    if (process.argv.includes('--require-native')) {
      const kernel = require('../dist/extraction/kernel');
      assert.ok(kernel.kernelRoutes('python'));
      assert.ok(kernel.tryKernelExtract('a.py', text, 'python')?.nodes.some(n => n.name === 'f'));
    }
    // A -> B -> A must not alias a prior incarnation when the ledger
    // retains A's retirement even after the previous replacement rolls off.
    const recycled = {...record, previous: 'beta', identity: 'alpha'};
    fs.writeFileSync(manifest, JSON.stringify({version: 1, retired: ['alpha'], records: [recycled]}));
    await assert.rejects(graph.indexFiles(['a.py']), /Retired identity reused/);
    assert.equal(select.get().id, 'function:ledger:6200650074006100');
    fs.unlinkSync(manifest);
    assert.deepEqual(graph.getChangedFiles().modified, ['a.py']);
    await graph.indexFiles(['a.py']);
    assert.deepEqual(graph.getChangedFiles().modified, []);
    assert.equal(select.get().id, initial);
    console.log('PASS: indexFiles observes addition, replacement and removal on one graph handle');
  } finally {
    db?.close();
    graph?.destroy();
    fs.rmSync(root, {recursive:true, force:true});
  }
}
check().catch(e => { console.error(e); process.exitCode = 1; });
