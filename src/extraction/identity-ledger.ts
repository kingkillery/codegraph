import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import type { ExtractionResult } from '../types';

// Repository-root .codegraph-identities is JSON, separate from the disposable
// DB. The current manifest selects one revision per file. Keep its history in
// version control alongside source. SHA-256 covers the text read by CodeGraph.
// {"version":1,"records":[{"path":"a.py","sha256":"...","kind":"function",
// "name":"f","action":"continue","identity":"f-v1"}]}
// Reuse the token for continuity. For replacement supply a fresh token and
// previous:<retired token>. startLine/startColumn disambiguate siblings only.
// `retired` is part of the authoritative history, not optional metadata.
// The current replacement carries its predecessor in `previous`. Once
// superseded, every replacement predecessor remains in `retired` forever.
// A clean rebuild cannot detect an omitted retirement record. Continuity
// guarantees depend on the manifest retaining that complete set.
interface RecordEntry {
  path: string;
  sha256: string;
  kind: string;
  name: string;
  startLine?: number;
  startColumn?: number;
  action: 'continue' | 'replace';
  identity: string;
  previous?: string;
}

function digest(text: string): string {
  return createHash('sha256').update(text).digest('hex');
}

export const LEDGER = '.codegraph-identities';

export class IdentityLedger {
  private readonly files = new Map<string, RecordEntry[]>();

  constructor(root: string) {
    let text: string;
    try {
      text = readFileSync(join(root, LEDGER), 'utf8');
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === 'ENOENT') return;
      throw error;
    }
    const manifest = JSON.parse(text.replace(/^\uFEFF/, ''));
    if (manifest?.version !== 1 || !Array.isArray(manifest.records)) {
      throw new Error(`Invalid ${LEDGER}: expected version 1 and records`);
    }
    const active = new Set<string>();
    const retired = new Set<string>();
    if (manifest.retired !== undefined) {
      if (!Array.isArray(manifest.retired)) throw new Error(`Invalid retirement list in ${LEDGER}`);
      for (const token of manifest.retired) {
        if (typeof token !== 'string' || !token.trim() || retired.has(token)) {
          throw new Error(`Invalid or duplicate retired identity in ${LEDGER}`);
        }
        retired.add(token);
      }
    }
    for (const r of manifest.records as RecordEntry[]) {
      if (!r || ![r.path, r.kind, r.name, r.identity, r.sha256].every(x => typeof x === 'string' && x.trim()) ||
          !/^[a-f0-9]{64}$/.test(r.sha256) || r.kind === 'file' || /(^|\/)\.{0,2}(\/|$)|\\/.test(r.path) ||
          (r.startLine !== undefined && (!Number.isSafeInteger(r.startLine) || r.startLine < 1)) ||
          (r.startColumn !== undefined && (!Number.isSafeInteger(r.startColumn) || r.startColumn < 0)) ||
          (r.action !== 'continue' && r.action !== 'replace') || active.has(r.identity)) {
        throw new Error(`Invalid or duplicate identity in ${LEDGER}`);
      }
      if (r.action === 'replace') {
        if (typeof r.previous !== 'string' || !r.previous.trim() || retired.has(r.previous)) {
          throw new Error(`Replacement requires a unique previous identity in ${LEDGER}`);
        }
        retired.add(r.previous);
      } else if (r.previous !== undefined) throw new Error(`Unexpected previous identity in ${LEDGER}`);
      active.add(r.identity);
      const group = this.files.get(r.path) ?? [];
      if (group.length && group[0]!.sha256 !== r.sha256) throw new Error(`Mixed revisions for ${r.path}`);
      group.push(r);
      this.files.set(r.path, group);
    }
    for (const id of retired) if (active.has(id)) throw new Error(`Retired identity reused in ${LEDGER}`);
  }

  get enabled(): boolean { return this.files.size > 0; }
  has(path: string): boolean { return this.files.has(path); }

  hash(path: string, sourceHash: string): string {
    const records = this.files.get(path);
    return records ? 'g9:v2:' + digest(JSON.stringify([sourceHash, records])) : sourceHash;
  }

  apply(path: string, text: string, result: ExtractionResult): void {
    const records = this.files.get(path);
    if (!records) return;
    if (digest(text) !== records[0]!.sha256) throw new Error(`Stale ${LEDGER} revision for ${path}`);
    const mapping = new Map<string, string>();
    if (new Set(result.nodes.map(n => n.id)).size !== result.nodes.length) {
      throw new Error(`Non-unique source IDs for ${path}`);
    }
    for (const r of records) {
      const matches = result.nodes.filter(n => n.kind === r.kind && n.name === r.name &&
        (r.startLine === undefined || r.startLine === n.startLine) &&
        (r.startColumn === undefined || r.startColumn === n.startColumn));
      const node = matches[0];
      if (matches.length !== 1 || !node || mapping.has(node.id)) {
        throw new Error(`Missing, ambiguous or repeated selector for ${path}:${r.name}`);
      }
      // Distinct namespace: never overwrite an unregistered source-derived key.
      // UTF-16LE preserves every JS code unit, including unpaired surrogates.
      // Unlike a truncated digest this token has an exact inverse.
      const id = `${node.kind}:ledger:${Buffer.from(r.identity, 'utf16le').toString('hex')}`;
      // Callback synthesis distinguishes these nodes from plain syntax.
      const marker = node.id.match(/^(expo-module|fabric-component):/)?.[0] ?? '';
      mapping.set(node.id, marker + id);
    }
    const key = (id: string) => mapping.get(id) ?? id;
    for (const n of result.nodes) n.id = key(n.id);
    for (const edge of result.edges) {
      edge.source = key(edge.source);
      edge.target = key(edge.target);
    }
    for (const ref of result.unresolvedReferences) ref.fromNodeId = key(ref.fromNodeId);
  }
}
