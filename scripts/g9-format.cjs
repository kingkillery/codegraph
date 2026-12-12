const assert = require('node:assert/strict');
const grammars = require('../dist/extraction/grammars');
const { extractFromSource } = require('../dist/extraction/tree-sitter');

const examples = {
  php: ['php', '<?php\nfunction f() { return 7; }'],
  python: ['py', 'def f():\n    return 7'],
  javascript: ['js', 'function f() { return 7; }'],
  typescript: ['ts', 'function f(): number { return 7; }'],
  go: ['go', 'package p\nfunc f() int { return 7 }'],
  java: ['java', 'class C { int f() { return 7; } }'],
  c: ['c', 'int f() { return 7; }'],
  cpp: ['cpp', 'int f() { return 7; }'],
  rust: ['rs', 'fn f() -> i32 { return 7; }'],
  tsx: ['tsx', 'function f(): number { return 7; }'],
  jsx: ['jsx', 'function f() { return 7; }'],
  csharp: ['cs', 'class C { int f() { return 7; } }'],
  ruby: ['rb', 'def f\n  return 7\nend'],
  swift: ['swift', 'func f() -> Int { return 7 }'],
  kotlin: ['kt', 'fun f(): Int { return 7 }'],
  scala: ['scala', 'object C { def f(): Int = { return 7 } }'],
  lua: ['lua', 'function f() return 7 end'],
  luau: ['luau', 'function f() return 7 end'],
  solidity: ['sol', 'contract C { function f() public pure returns(uint) { return 7; } }'],
  cfscript: ['cfs', 'function f() { return 7; }'],
  arkts: ['ets', 'function f(): number { return 7; }'],
};

async function check() {
  const fs = require('node:fs');
  const os = require('node:os');
  const paths = require('node:path');
  const { createHash } = require('node:crypto');
  const { IdentityLedger, LEDGER } = require('../dist/extraction/identity-ledger');
  function bind(path, text, graph, token = (_, index) => `decl-${index}`) {
    const root = fs.mkdtempSync(paths.join(os.tmpdir(), 'ledger-'));
    try {
      const sha256 = createHash('sha256').update(text).digest('hex');
      const records = graph.nodes.filter(n => n.kind !== 'file').map((n, index) => ({
        name: n.name, kind: n.kind, path, sha256, startLine: n.startLine,
        startColumn: n.startColumn, identity: token(n, index), action: 'continue',
      }));
      const save = entries => fs.writeFileSync(paths.join(root, LEDGER), JSON.stringify({version: 1, records: entries}));
      save(records);
      const ledger = new IdentityLedger(root);
      assert.throws(() => ledger.apply(path, text + ' ', graph), /Stale/);
      save([...records, records[0]]);
      assert.throws(() => new IdentityLedger(root), /duplicate/);
      const before = graph.nodes.map(n => n.id);
      const edges = graph.edges.map(e => [e.source, e.target, e.kind]);
      const refs = graph.unresolvedReferences.map(r => r.fromNodeId);
      ledger.apply(path, text, graph);
      const mapping = new Map(graph.nodes.map((n, i) => [before[i], n.id]));
      assert.deepEqual(graph.edges.map(e => [e.source, e.target, e.kind]),
        edges.map(([s, t, k]) => [mapping.get(s) ?? s, mapping.get(t) ?? t, k]));
      assert.deepEqual(graph.unresolvedReferences.map(r => r.fromNodeId), refs.map(id => mapping.get(id) ?? id));
      const ids = graph.nodes.filter(n => n.kind !== 'file').map(n => n.id);
      assert.equal(new Set(ids).size, records.length);
      assert.ok(ids.every(id => id.includes(':ledger:')));
      return ids;
    } finally {
      fs.rmSync(root, {recursive: true, force: true});
    }
  }
  await grammars.initGrammars();
  await grammars.loadGrammarsForLanguages(Object.keys(examples));
  await grammars.loadGrammarsForLanguages(['cfml', 'cfscript', 'cfquery', 'csharp']);
  const embedded = ['', '\n'].map(prefix => {
    const text = prefix + '<cfcomponent><cffunction name="lookup"><cfquery name="q">SELECT #getId()#</cfquery></cffunction></cfcomponent>';
    const graph = extractFromSource('Lookup.cfc', text);
    bind('Lookup.cfc', text, graph);
    const method = graph.nodes.find(n => n.name === 'lookup');
    assert.ok(method);
    const ref = graph.unresolvedReferences.find(r => r.referenceName === 'getId');
    assert.ok(ref);
    assert.equal(ref.line, 1 + prefix.length);
    assert.equal(ref.fromNodeId, method.id);
    return method.id;
  });
  assert.equal(embedded[0], embedded[1]);
  const dialects = {
    dart: ['dart', 'int f() { return 7; }'],
    pascal: ['pas', 'unit U;\ninterface\nimplementation\nfunction F: Integer;\nbegin Result := 7; end;\nend.'],
    r: ['r', 'f <- function() { 7 }'],
    objc: ['m', '@implementation C\n- (int)f { return 7; }\n@end'],
    cobol: ['cbl', '       IDENTIFICATION DIVISION.\n       PROGRAM-ID. TEST.\n       PROCEDURE DIVISION.\n       MAIN.\n           DISPLAY 7.\n           STOP RUN.'],
    vbnet: ['vb', 'Public Class C\nPublic Function F() As Integer\nReturn 7\nEnd Function\nEnd Class'],
    erlang: ['erl', '-module(sample).\nf() -> 7.'],
    terraform: ['tf', 'variable "sample" { default = 7 }'],
    nix: ['nix', '{ f = x: x + 7; }'],
  };
  await grammars.loadGrammarsForLanguages(Object.keys(dialects));
  const missing = [];
  for (const [language, [ext, source]] of Object.entries(dialects)) {
    const path = `fixture.${ext}`;
    const graph = extractFromSource(path, source, language);
    if (!graph.nodes.some(n => n.kind !== 'file')) {
      missing.push([language, graph.errors]);
      continue;
    }
    const changed = '\n' + source.replace('7', '99');
    assert.deepEqual(bind(path, source, graph), bind(path, changed,
      extractFromSource(path, changed, language)), language);
  }
  assert.deepEqual(missing, []);
  console.log('dialects:', Object.keys(dialects).length, 'native kernel:',
    !!require('../dist/extraction/kernel/loader').getKernel());
  for (const [path, source, minimum] of [
    ['a.liquid', "{% render 'x' %}{% render 'x' %}", 4],
    ['a.xml', '<mapper namespace="N"><select id="x">1</select></mapper>', 1],
    ['a.dfm', 'object A: TForm\n  object B: TButton\n  end\nend', 2],
    ['a.cfc', '<cfcomponent><cffunction name="f"></cffunction></cfcomponent>', 2],
    ['A.vue', '<script>function f() { return 7; }</script>', 2],
    ['A.svelte', '<script>function f() { return 7; }</script>', 2],
    ['A.astro', '---\nfunction f() { return 7; }\n---\n<div/>', 2],
    ['A.razor', '<div/>\n@code { void F() {} }', 1],
  ]) {
    const graphs = ['', '\n'].map(prefix => {
      const {nodes, edges} = extractFromSource(path, prefix + source);
      const ids = nodes.filter(n => n.kind !== 'file').map(n => n.id);
      assert.ok(ids.length >= minimum, `${path}: ${ids.length}`);
      assert.equal(new Set(ids).size, ids.length, path);
      return [ids, edges.map(e => [e.source, e.target, e.kind])];
    });
    assert.deepEqual(graphs[0], graphs[1], path);
    assert.deepEqual(bind(path, source, extractFromSource(path, source)),
      bind(path, '\n' + source, extractFromSource(path, '\n' + source)));
  }
  for (const [file, language, framework, source] of [
    ['sample.routing.yml', 'yaml', 'drupal', 'sample.view:\n  path: /sample\n  defaults:\n    _controller: sample.view'],
    ['application.properties', 'properties', 'spring', 'server.port=8080'],
    ['application.yml', 'yaml', 'spring', 'server:\n  port: 8080'],
  ]) {
    const pair = ['', '\n'].map(prefix => {
      const graph = extractFromSource(file, prefix + source, language, [framework]);
      const ids = graph.nodes.map(n => n.id);
      assert.ok(ids.length, file);
      const registered = bind(file, prefix + source, graph);
      return {ids, registered};
    });
    assert.deepEqual(pair[0], pair[1], file);
  }
  // A shared path must not leak into a different router's lookup table.
  const { reactRouterTable } = require('../dist/resolution/frameworks/react-router');
  const { tanstackTable } = require('../dist/resolution/frameworks/tanstack-router');
  const { vueRouteTable, vueRouterResolver } = require('../dist/resolution/frameworks/vue-router');
  const registeredRoutes = new Set();
  for (const [framework, code, owner] of [
    ['react', 'const X = <Route path="/x" element={<Page/>}/>;', reactRouterTable],
    ['tanstack-router', "const Route = createFileRoute('/x')({ component: Page })", tanstackTable],
    ['vue-router', "createRouter({ routes: [{ path: '/x', component: Page }] })", vueRouteTable],
  ]) {
    const file = framework === 'vue-router' ? 'src/App.ts' : 'src/App.tsx';
    const pair = ['', '\n'].map(prefix => {
      const graph = extractFromSource(file, prefix + code, file.endsWith('.tsx') ? 'tsx' : 'typescript', [framework]);
      const routes = graph.nodes.filter(n => n.kind === 'route');
      assert.equal(routes.length, 1, framework);
      function checkOwner() {
        const context = { getNodesByKind: () => routes, readFile: () => prefix + code };
        assert.equal(owner(context).byRoot.get('')?.exact.get('/x')?.id, routes[0].id, framework);
        for (const other of [reactRouterTable, tanstackTable, vueRouteTable]) {
          if (other !== owner) assert.equal(other(context).byRoot.size, 0, framework);
        }
        if (owner === vueRouteTable) {
          const ref = graph.unresolvedReferences.find(r => r.fromNodeId === routes[0].id && r.referenceName === 'Page');
          assert.ok(ref, 'Vue route must reference Page');
          const getNodesByName = () => [{ id: 'page', kind: 'component', filePath: 'src/Page.vue' }];
          assert.equal(vueRouterResolver.resolve(ref, { ...context, getNodesByName })?.targetNodeId, 'page');
        }
        return routes[0].id;
      }
      const raw = checkOwner();
      bind(file, prefix + code, graph, (n, i) => n.kind === 'route' ? 'screen' : `decl-${i}`);
      return [raw, checkOwner()];
    });
    assert.deepEqual(pair[0], pair[1], framework);
    registeredRoutes.add(pair[0][1]);
  }
  assert.equal(registeredRoutes.size, 1, 'changing router must not change a registered route ID');
  // Two named handlers for the same route on one line share a local handle.
  // Include an unambiguous route first to catch a partial merge as well.
  const { expressResolver } = require('../dist/resolution/frameworks');
  const path = 'routes.js';
  const routes = "function keep() {}\napp.get('/ok', keep);\napp.get('/x', first); app.get('/x', second);";
  const handle = `route:${path}:3:GET:/x`;
  const local = expressResolver.extract(path, routes);
  assert.equal(local.nodes.filter(n => n.id === handle).length, 2);
  assert.deepEqual(local.references.filter(r => r.fromNodeId === handle).map(r => r.referenceName),
    ['first', 'second']);
  const collision = extractFromSource(path, routes, 'javascript', ['express']);
  const owners = collision.nodes.filter(n => n.name === 'GET /x').map(n => n.id);
  const bindings = collision.unresolvedReferences.filter(r => owners.includes(r.fromNodeId))
    .map(r => [r.referenceName, owners.indexOf(r.fromNodeId)]);
  assert.ok(collision.errors.some(e => e.message.includes(`Ambiguous framework node id in express: ${handle}`)),
    `Express collision silently merged; handler to route index: ${JSON.stringify(bindings)}`);
  const syntax = extractFromSource(path, routes, 'javascript');
  assert.ok(syntax.nodes.some(n => n.name === 'keep' && n.kind === 'function'));
  assert.deepEqual(collision.nodes.map(n => n.id), syntax.nodes.map(n => n.id));
  assert.deepEqual(collision.unresolvedReferences, syntax.unresolvedReferences);
  const separate = routes.replace('; app.get', ';\napp.get');
  const unique = extractFromSource(path, separate, 'javascript', ['express']);
  const routesByLine = unique.nodes.filter(n => n.kind === 'route');
  assert.equal(new Set(routesByLine.map(n => n.id)).size, 3);
  assert.deepEqual(routesByLine.map(n => [n.startLine,
    unique.unresolvedReferences.filter(r => r.fromNodeId === n.id).map(r => r.referenceName)]),
    [[2, ['keep']], [3, ['first']], [4, ['second']]]);
  console.log('PASS: ambiguous Express handles reject the whole merge; unique handles preserve endpoints');
  assert.deepEqual(extractFromSource('template.twig', '{{ sample }}', 'twig').nodes, []);
  const hooks = ['', '\n'].map(gap => {
    const source = `<?php\n${gap}function sample_form_alter() { return 7; }`;
    const result = extractFromSource('sample.module', source, 'php', ['drupal']);
    const fn = result.nodes.find(n => n.name === 'sample_form_alter');
    assert.ok(fn);
    assert.ok(result.unresolvedReferences.some(r =>
      r.referenceName === 'hook_form_alter' && r.fromNodeId === fn.id));
    return fn.id;
  });
  assert.equal(hooks[0], hooks[1]);
  const churn = [];
  for (const [language, [ext, source]] of Object.entries(examples)) {
    function key(text) {
      const result = extractFromSource(`fixture.${ext}`, text, language);
      const matches = result.nodes.filter(n => n.name === 'f');
      assert.equal(matches.length, 1, language);
      return matches[0].id;
    }
    const original = key(source);
    assert.equal(original, key('\n' + source), language);
    assert.notEqual(original, key(source.replace('7', '99')), language);
    const path = `fixture.${ext}`;
    const changed = source.replace('7', '99');
    assert.deepEqual(bind(path, source, extractFromSource(path, source, language)),
      bind(path, changed, extractFromSource(path, changed, language)));
    if (original !== key(source.replace('return 7', 'return   7'))) churn.push(language);
  }
  console.log('languages:', Object.keys(examples).length, 'churn:', churn);
  assert.deepEqual(churn, []);
}
check().catch(error => { console.error(error); process.exitCode = 1; });
