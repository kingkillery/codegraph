"""Run with z3-solver installed. Checks allocation BEFORE digest truncation.

Trusted boundary: JSON string anchors, JS Map semantics, safe integer counts.
No assumption of SHA injectivity, or that an anchor captures edit intent.
"""
from pathlib import Path
import re

import z3 as z


def prove(label, conclusion, *assumptions):
    solver = z.Solver()
    solver.add(*assumptions)
    if solver.check() != z.sat:
        raise ValueError(f'{label}: inconsistent premises')
    solver.add(z.Not(conclusion))
    if solver.check() != z.unsat:
        raise AssertionError(label)
    print('proved:', label)


source = (Path(__file__).resolve().parents[1] / 'src/extraction/tree-sitter-helpers.ts').read_text()
# Reject any allocator outside the tiny straight-line fragment translated below.
fragment = source.split('export class DeclarationIds {', 1)[1].split('\n}', 1)[0]
match = re.fullmatch(r'''private readonly counts = new Map<string, number>\(\); next\(path: string, kind: NodeKind, \.\.\.parts: \(string \| string\[\]\)\[\]\): string \{ const anchor = JSON.stringify\(\[path, kind, \.\.\.parts\]\); const ordinal = this.counts.get\(anchor\) \?\? (\d+); this.counts.set\(anchor, ordinal \+ (\d+)\); return generateNodeId\(path, kind, anchor, ordinal\); \}''', ' '.join(fragment.split()))
if not match:
    raise ValueError('unrecognized allocator; update symbolic translation')
initial, increment = map(int, match.groups())
key, query = z.Strings('key query')
counts = z.Array('counts', z.StringSort(), z.IntSort())
rank = z.Array('rank', z.StringSort(), z.IntSort())
ordinal = counts[key]
valid = [ordinal >= 0, ordinal < 2**53 - 1]
updated = z.Store(counts, key, ordinal + increment)
prove('base: empty prefix', z.K(z.StringSort(), z.IntVal(initial))[query] == 0)
prove('step: occurrence rank for every query',
      updated[query] == rank[query] + z.If(query == key, 1, 0),
      counts[query] == rank[query], *valid)
prove('fresh rank for repeated anchor', updated[key] > ordinal, *valid)
prove('unrelated insertion preserves rank', updated[query] == counts[query], query != key, *valid)
other = z.Array('other', z.StringSort(), z.IntSort())
# Restrict the digest translation to the actual producer encoding. Kind and
# file path are held fixed; no cross-kind injectivity assumption is needed.
body = source.split('export function generateNodeId(', 1)[1].split('\n}', 1)[0]
if ' '.join(body.split()) != (
    'filePath: string, kind: NodeKind, name: string, line: number ): string { '
    "const hash = crypto .createHash('sha256') "
    ".update(`${filePath}:${kind}:${name}:${line}`) .digest('hex') .substring(0, 32); "
    'return `${kind}:${hash}`;'
):
    raise ValueError('unrecognized physical key encoder')
# Treat the digest as an arbitrary deterministic function; stability needs no injectivity.
digest = z.Function('digest', z.StringSort(), z.IntSort(), z.BitVecSort(128))
prove('equal anchor ranks imply equal digest', digest(key, ordinal) == digest(key, other[key]),
      ordinal == other[key], *valid)

# Any assignment of distinct keys into the fixed-size suffix space must
# represent all live symbols of one kind. This is a capacity bound, not a
# claim that SHA-256 actually reaches it without earlier collisions.
live = z.Int('live')
prove('128-bit capacity cannot encode arbitrary populations',
      live > 16**32, live >= 2**128 + 1)

# Ledger encoding is a concatenation of fixed-width four-hex-digit blocks.
# Exhaustively check the block encoder has a left inverse; equal encodings
# therefore have equal lengths and equal code units at every position.
ledger = Path(__file__).resolve().parents[1] / 'src/extraction/identity-ledger.ts'
if "`${node.kind}:ledger:${Buffer.from(r.identity, 'utf16le').toString('hex')}`" not in ledger.read_text():
    raise ValueError('unrecognized ledger encoding')
unit = z.BitVec('unit', 16)
block = z.Concat(z.Extract(7, 0, unit), z.Extract(15, 8, unit))
prove('ledger block round trip', z.Concat(z.Extract(7, 0, block), z.Extract(15, 8, block)) == unit)

# Verify the exact pointwise translation, treating actual graph IDs as atoms.
rewrite = ledger.read_text().split('const key = (id: string) => ', 1)[1].split('\n  }', 1)[0]
if ' '.join(rewrite.split()) != (
    'mapping.get(id) ?? id; for (const n of result.nodes) n.id = key(n.id); '
    'for (const edge of result.edges) { edge.source = key(edge.source); '
    'edge.target = key(edge.target); } for (const ref of result.unresolvedReferences) '
    'ref.fromNodeId = key(ref.fromNodeId);'
):
    raise ValueError('unrecognized endpoint translation')
left, right, a, b = z.Ints('left right a b')
# Nonnegative atoms represent raw IDs; negative atoms are ledger tokens.
# An absent record is represented by zero. Distinct active tokens are required.
constraints = [left >= 0, right >= 0, a <= 0, b <= 0,
               z.Implies(left == right, a == b),
               z.Implies(z.And(a == b, a < 0), left == right)]
mapped_left = z.If(a == 0, left, a)
mapped_right = z.If(b == 0, right, b)
prove('edge incidence preserved and reflected',
      (left == right) == (mapped_left == mapped_right), *constraints)
prove('same ledger token across arbitrary revisions', mapped_left == mapped_right,
      left >= 0, right >= 0, a == b, a < 0)
prove('replacement changes identity even at identical source', mapped_left != mapped_right,
      left == right, a < 0, b < 0, a != b)

# Check both persistence projections. The trusted storage model is a successful
# SQLite write with primary-key replacement, valid source rows and live endpoints.
# Bind columns by SQL order, not by assuming the row order matches the schema.
queries = (ledger.parents[1] / 'db/queries.ts').read_text()
store = (ledger.parent / 'index.ts').read_text()
projection = re.search(r'rows.push\(\[\s*node.id,(.*?)\]\);.*?INSERT OR REPLACE INTO nodes \((.*?)\) VALUES',
                       queries, re.S)
if not projection:
    raise ValueError('unrecognized node projection')
columns = [c.strip() for c in projection[2].split(',')]
expressions = ['node.id'] + [s.strip() for s in projection[1].split(',')]
fields = {'id': 'id', 'start_line': 'startLine', 'end_line': 'endLine',
          'start_column': 'startColumn', 'end_column': 'endColumn'}
row = {field: z.Int(field) for field in fields.values()}
for column, field in fields.items():
    expr = expressions[columns.index(column)].removesuffix(' ?? 0')
    if not expr.startswith('node.'):
        raise ValueError(expr)
    prove(f'persisted {column} equals extracted {field}', row[expr[5:]] == row[field])
if len(re.findall(r'rows.push\(\[\s*edge.source,\s*edge.target,\s*edge.kind,', queries)) < 2:
    raise ValueError('unrecognized bundle or chunk edge projection')
if queries.count('INSERT OR IGNORE INTO edges (source, target, kind,') != 3:
    raise ValueError('unrecognized target columns')
if 'const newTargetId = surviving.has(e.target) ? e.target :' not in ' '.join(store.split()):
    raise ValueError('unrecognized incoming edge translation')
old_db = z.Array('old_db', z.IntSort(), z.IntSort())
span, other_span = z.Ints('span other_span')
new_db = z.Store(z.Store(old_db, mapped_left, span), mapped_right, other_span)
prove('subsequent distinct row cannot overwrite a recorded span', new_db[mapped_left] == span,
      *constraints, left != right)
survivors = z.Array('survivors', z.IntSort(), z.BoolSort())
after_insert = z.Store(z.Store(survivors, mapped_left, True), mapped_right, True)
prove('retained endpoint survives arbitrary competing candidate',
      z.If(after_insert[mapped_left], mapped_left, mapped_right) == mapped_left,
      *constraints, left != right)

# Induction on the number of successful same-kind revisions. Assume that
# the manifest is authoritative: every continuation retains its token and
# a replacement receives a token never used by an earlier incarnation.
# Unregistered declarations cannot use this invariant. Source identities may
# differ arbitrarily between sync and a fresh graph, even on the first step.
prior_key, token, next_token, sync_raw, fresh_raw = z.Ints(
    'prior_key token next_token sync_raw fresh_raw')
sync_key = z.If(next_token == 0, sync_raw, next_token)
fresh_key = z.If(next_token == 0, fresh_raw, next_token)
used = z.Array('used', z.IntSort(), z.BoolSort())
history = [prior_key == token, token < 0, used[token], next_token < 0,
           sync_raw >= 0, fresh_raw >= 0]
prove('history base: arbitrary registered birth agrees on both paths',
      z.And(sync_key == next_token, fresh_key == next_token),
      next_token < 0, sync_raw >= 0, fresh_raw >= 0)
prove('history step: continuation preserves prior key on both paths',
      z.And(sync_key == prior_key, fresh_key == prior_key), *history, next_token == token)
prove('history step: replacement never aliases a historical key',
      z.And(sync_key == fresh_key, sync_key != prior_key, z.Not(used[sync_key])),
      *history, z.Not(used[next_token]))
past = z.Int('past')
prove('history step: extend the set of used keys monotonically',
      z.Store(used, sync_key, True)[past], *history, used[past])

# A replacement carries its immediate predecessor in `previous`; the manifest
# supplies the other retired tokens. The set is authoritative, not inferred.
guards = ' '.join(ledger.read_text().split())
for required in ('for (const token of manifest.retired)', 'retired.add(token);',
                 'retired.add(r.previous);', 'active.add(r.identity);',
                 'for (const id of retired) if (active.has(id)) throw'):
    if required not in guards:
        raise ValueError(f'unrecognized retirement guard: {required}')
retired = z.Array('retired', z.IntSort(), z.BoolSort())
blocked = z.Store(retired, token, True)
prove('accepted replacement excludes predecessor and all recorded retirements',
      z.And(sync_key != token, sync_key != past, fresh_key == sync_key),
      *history, z.Not(blocked[next_token]), retired[past])

# Pin the executable prefix of the public method, not the CLI or a model of it.
# indexAll takes the same mutex: a guard inside withLock would deadlock.
facade = (ledger.parents[1] / 'index.ts').read_text(encoding='utf8')
signature = 'async sync(options: IndexOptions = {}): Promise<SyncResult> {'
sync_body = facade.split(signature, 1)[1].split('\n  }', 1)[0]
sync_code = ' '.join(re.sub(r'^\s*//.*$', '', sync_body, flags=re.M).split())
prefix = ("if (this.isIndexStale()) { const migrated = await this.indexAll(); "
          "if (migrated.success !== true || migrated.filesErrored !== 0 || this.isIndexStale()) { "
          "throw new Error('Index migration incomplete; run codegraph index'); } } "
          "return this.indexMutex.withLock(async () => {")
call = 'const result = await this.orchestrator.sync(options.onProgress, options.paths, backpressure);'
if not sync_code.startswith(prefix) or call not in sync_code[len(prefix):]:
    raise ValueError('unrecognized public sync migration or ordering')
print('checked: CodeGraph.sync migrates stale indexes before orchestrator sync')
