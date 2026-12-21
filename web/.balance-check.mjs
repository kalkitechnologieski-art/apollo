import fs from 'node:fs';
import path from 'node:path';

const skip = new Set(['node_modules', '.next', '.git']);
function walk(dir) {
  const out = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    if (entry.isDirectory()) {
      if (!skip.has(entry.name)) out.push(...walk(path.join(dir, entry.name)));
    } else if (/\.(ts|tsx)$/.test(entry.name)) out.push(path.join(dir, entry.name));
  }
  return out;
}

// Crude-but-useful gate for a tree we cannot typecheck without dependencies:
// strip comments and literals, then require braces/parens/brackets to balance.
function strip(src) {
  return src
    .replace(/\/\*[\s\S]*?\*\//g, ' ')
    .replace(/(^|[^:])\/\/[^\n]*/g, '$1 ')
    .replace(/"(?:[^"\\\n]|\\.)*"/g, '""')
    .replace(/'(?:[^'\\\n]|\\.)*'/g, "''")
    .replace(/`(?:[^`\\]|\\.)*`/g, '``');
}

const count = (s, re) => (s.match(re) || []).length;
let bad = 0;
for (const file of walk('.')) {
  const t = strip(fs.readFileSync(file, 'utf8'));
  const d = {
    brace: count(t, /\{/g) - count(t, /\}/g),
    paren: count(t, /\(/g) - count(t, /\)/g),
    bracket: count(t, /\[/g) - count(t, /\]/g),
  };
  if (d.brace || d.paren || d.bracket) {
    bad += 1;
    console.log('IMBALANCE', file, JSON.stringify(d));
  }
}
console.log(bad ? `${bad} file(s) imbalanced` : `${walk('.').length} files, all balanced`);
