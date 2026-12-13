#!/usr/bin/env node
// test.mjs - checks that the two scripts never say OK / found when they should not, and that they
// cannot be hurt by a hostile folder.
// Usage: node test.mjs
//        GUARD=path/to/other-guard.mjs SEARCH=path/to/other-search.mjs node test.mjs
// Exit 0 = every case behaved, 1 = at least one case failed.

import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const guard = process.env.GUARD || process.env.SCRIPT || path.join(here, 'memory-size-check.mjs');
const search = process.env.SEARCH || path.join(here, 'memory-search.mjs');
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'pm-test-'));

const GOOD = '# MEMORY\n\n## Rules that always apply\n\n1. Check the price list first.\n\n## WHERE EVERYTHING IS\n\n- [Quoting](notes/how-we-price-and-quote-jobs.md) - steps.\n';

function dirWith(name, content) {
  const d = path.join(tmp, name);
  fs.mkdirSync(d, { recursive: true });
  if (content !== null) fs.writeFileSync(path.join(d, 'MEMORY.md'), content);
  return d;
}
function notesWith(name, files) {
  const d = path.join(tmp, name);
  fs.mkdirSync(d, { recursive: true });
  for (const [f, body] of Object.entries(files)) fs.writeFileSync(path.join(d, f), body);
  return d;
}
function run(script, args, timeout = 20000) {
  const t0 = Date.now();
  const r = spawnSync(process.execPath, [script, ...args], { encoding: 'utf8', timeout });
  return { code: r.status, out: (r.stdout || '') + (r.stderr || ''), ms: Date.now() - t0, timedOut: r.error?.code === 'ETIMEDOUT' };
}

let total = 0;
let failed = 0;
function check(name, ok, detail = '') {
  total++;
  if (!ok) failed++;
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail ? '  (' + detail + ')' : ''}`);
}
function exitCase(name, script, args, want) {
  const r = run(script, args);
  check(name, r.code === want, `exit ${r.code}, wanted ${want}`);
}

try {
  // ---------------- the guard ----------------
  exitCase('guard: healthy index is OK', guard, ['--dir', dirWith('good', GOOD)], 0);
  exitCase('guard: shipped template is OK', guard, ['--dir', path.join(here, 'template')], 0);
  exitCase('guard: shipped example is OK', guard, ['--dir', path.join(here, 'example')], 0);
  exitCase('guard: missing folder is cannot-check', guard, ['--dir', path.join(tmp, 'nope')], 2);
  exitCase('guard: empty file is cannot-check', guard, ['--dir', dirWith('empty', '')], 2);
  exitCase('guard: no heading is cannot-check', guard, ['--dir', dirWith('nohead', '# MEMORY\n\n1. A rule.\n')], 2);
  exitCase('guard: comments-only index (the old blank template) is cannot-check', guard,
    ['--dir', dirWith('blank', '# MEMORY\n\n> note\n\n## Rules\n\n<!-- 1. example rule -->\n\n## WHERE EVERYTHING IS\n\n<!-- - [x](notes/x.md) -->\n')], 2);
  exitCase('guard: heading only is cannot-check', guard, ['--dir', dirWith('headonly', '## WHERE EVERYTHING IS\n')], 2);
  exitCase('guard: heading hidden in a code fence is cannot-check', guard,
    ['--dir', dirWith('fence', '# MEMORY\n\n1. A rule.\n\n```\n## WHERE EVERYTHING IS\n```\n')], 2);
  exitCase('guard: a 3-backtick example inside a 4-backtick block does not end the block', guard,
    ['--dir', dirWith('fence4', '# MEMORY\n\n1. A rule.\n\n````\n```\n## WHERE EVERYTHING IS\n```\n````\n')], 2);
  exitCase('guard: a tilde fence is not closed by backticks', guard,
    ['--dir', dirWith('fencet', '# MEMORY\n\n1. A rule.\n\n~~~\n```\n## WHERE EVERYTHING IS\n~~~\n')], 2);
  exitCase('guard: a heading after a properly closed fence is found', guard,
    ['--dir', dirWith('fenceok', '# MEMORY\n\n1. A rule.\n\n```\ncode\n```\n\n## WHERE EVERYTHING IS\n- [a](notes/a.md) - x.\n')], 0);
  exitCase('guard: a longer closing fence closes the block', guard,
    ['--dir', dirWith('fencelong', '# MEMORY\n\n1. A rule.\n\n```\ncode\n`````\n\n## WHERE EVERYTHING IS\n- [a](notes/a.md) - x.\n')], 0);
  exitCase('guard: heading hidden in a comment is cannot-check', guard,
    ['--dir', dirWith('comment', '# MEMORY\n\n1. A rule.\n\n<!-- ## WHERE EVERYTHING IS -->\n')], 2);
  exitCase('guard: heading twice is cannot-check', guard, ['--dir', dirWith('twice', GOOD + '\n## WHERE EVERYTHING IS\n- more\n')], 2);
  {
    // a rule that quotes the heading mid-sentence must not become the split point
    const d = dirWith('quoted', '# MEMORY\n\n1. Put notes under the heading ## WHERE EVERYTHING IS in this file.\n\n## WHERE EVERYTHING IS\n\n- [a](notes/a.md) - x.\n');
    const r = run(guard, ['--json', '--dir', d]);
    let j = {}; try { j = JSON.parse(r.out.trim()); } catch { /* leave empty */ }
    check('guard: a heading quoted mid-line is not the split point', r.code === 0 && j.protected_bytes > 40, `exit ${r.code}, protected_bytes ${j.protected_bytes}`);
  }
  exitCase('guard: typo option --limt is refused', guard, ['--dir', dirWith('typo', GOOD), '--limt', '10'], 2);
  exitCase('guard: unknown option --bogus is refused', guard, ['--dir', dirWith('bogus', GOOD), '--bogus'], 2);
  exitCase('guard: --limit banana is refused', guard, ['--dir', dirWith('banana', GOOD), '--limit', 'banana'], 2);
  exitCase('guard: --limit with no value is refused', guard, ['--dir', dirWith('novalue', GOOD), '--limit'], 2);
  exitCase('guard: --limit -5 is refused', guard, ['--dir', dirWith('neg', GOOD), '--limit', '-5'], 2);
  exitCase('guard: index over its budget is over', guard, ['--dir', dirWith('over', GOOD + 'x'.repeat(6000))], 1);
  exitCase('guard: a folder given as --file is refused', guard, ['--file', dirWith('asfile', GOOD)], 2);
  exitCase('guard: an index over 10 MB is refused', guard, ['--dir', dirWith('huge', GOOD + 'x'.repeat(10 * 1024 * 1024 + 10))], 2);
  exitCase('guard: --help works', guard, ['--help'], 0);
  exitCase('guard: an index past the 200-line limit is over', guard, ['--dir', dirWith('lines', GOOD + '- a\n'.repeat(300))], 1);
  exitCase('guard: a byte-order mark before the heading is fine', guard,
    ['--dir', dirWith('bom', '﻿## WHERE EVERYTHING IS\n- [a](notes/a.md) - x.\n')], 0);
  exitCase('guard: --max-lines raises the line limit', guard, ['--max-lines', '400', '--dir', dirWith('lines2', GOOD + '- a\n'.repeat(300))], 0);
  exitCase('guard: --max-lines banana is refused', guard, ['--max-lines', 'banana', '--dir', dirWith('ml1', GOOD)], 2);
  exitCase('guard: --max-lines 0 is refused', guard, ['--max-lines', '0', '--dir', dirWith('ml2', GOOD)], 2);
  exitCase('guard: --limit 0x10 is refused', guard, ['--limit', '0x10', '--dir', dirWith('hex', GOOD)], 2);
  exitCase('guard: --limit 5.5 is refused', guard, ['--limit', '5.5', '--dir', dirWith('dec', GOOD)], 2);
  exitCase('guard: --limit 1e3 is refused', guard, ['--limit', '1e3', '--dir', dirWith('exp', GOOD)], 2);
  exitCase('guard: an index of only dividers is cannot-check', guard,
    ['--dir', dirWith('hr', '# MEMORY\n\n---\n---\n\n## WHERE EVERYTHING IS\n\n---\n')], 2);
  exitCase('guard: the heading only quoted inside a rule is cannot-check', guard,
    ['--dir', dirWith('inline', '# MEMORY\n\n1. Put notes under ## WHERE EVERYTHING IS in this file.\n')], 2);
  exitCase('guard: a level-3 look-alike heading is cannot-check', guard,
    ['--dir', dirWith('h3', '# MEMORY\n\n1. A rule.\n\n### WHERE EVERYTHING IS\n- [a](a.md)\n')], 2);
  exitCase('guard: a longer look-alike heading is cannot-check', guard,
    ['--dir', dirWith('longer', '# MEMORY\n\n1. A rule.\n\n## WHERE EVERYTHING IS NOT HERE\n- [a](a.md)\n')], 2);
  exitCase('guard: Windows line endings and trailing spaces after the heading are fine', guard,
    ['--dir', dirWith('crlf', GOOD.replace('## WHERE EVERYTHING IS', '## WHERE EVERYTHING IS   ').replace(/\n/g, '\r\n'))], 0);
  {
    const j = run(guard, ['--json', '--dir', path.join(tmp, 'nope')]);
    let ok = false; try { ok = JSON.parse(j.out.trim()).status === 'cannot-check'; } catch { ok = false; }
    check('guard: --json error output is one parseable object', ok);
  }

  // ---------------- the search ----------------
  const notes = notesWith('notes', {
    'how-we-price-and-quote-jobs.md': '# How we price and quote jobs\n\nList parts, add labour, then quote the job.\n',
    'supplier-accounts.md': '# Supplier accounts\n\nSample Pipes: 30 days.\n',
  });
  exitCase('search: finds the right note', search, ['how do we quote a job', '--dir', notes], 0);
  exitCase('search: no match is exit 1, not an error', search, ['zebra spaceship', '--dir', notes], 1);
  exitCase('search: missing folder is exit 2', search, ['quote', '--dir', path.join(tmp, 'nope')], 2);
  exitCase('search: no question is exit 2', search, ['--dir', notes], 2);
  exitCase('search: unknown option is refused', search, ['quote', '--dir', notes, '--bogus'], 2);
  exitCase('search: the removed --body option is refused', search, ['quote', '--dir', notes, '--body'], 2);
  exitCase('search: --k abc is refused', search, ['quote', '--dir', notes, '--k', 'abc'], 2);
  exitCase('search: --help works', search, ['--help'], 0);
  {
    const human = run(search, ['quote', '--dir', notes, '--bogus']);
    check('search: errors are plain text for a person', /COULD-NOT-LOOK/.test(human.out) && !human.out.trim().startsWith('{'));
    const machine = run(search, ['quote', '--dir', notes, '--bogus', '--json']);
    let ok = false; try { ok = JSON.parse(machine.out.trim()).status === 'could-not-look'; } catch { ok = false; }
    check('search: --json errors are one parseable object', ok);
  }
  {
    const r = run(search, ['how do we quote a job', '--dir', notes]);
    check('search: top hit is the quoting note', /how-we-price-and-quote-jobs\.md/.test(r.out));
  }
  {
    // terminal escape characters in a note name or title must not reach the screen
    const d = notesWith('escapes', { 'quote-red.md': '# Quote \u001b[31m\u001b]0;pwned\u0007title\n\nquote the job\n' });
    try { fs.writeFileSync(path.join(d, 'quote-\u001b[31mname.md'), '# x\n\nquote\n'); } catch { /* some systems refuse such names; the title case still runs */ }
    const r = run(search, ['quote', '--dir', d]);
    check('search: escape characters in names and titles are stripped', r.code === 0 && !/[\u001b\u0007]/.test(r.out), `exit ${r.code}`);
  }
  {
    // a hostile note: frontmatter that never closes, with thousands of description lines
    const hostile = '---\n' + 'description: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n'.repeat(20000);
    const d = notesWith('redos', { 'quote-hostile.md': hostile, 'ok.md': '# ok\n\nquote\n' });
    const r = run(search, ['quote', '--dir', d], 15000);
    check('search: a hostile frontmatter note cannot hang it', !r.timedOut && r.ms < 5000, `${r.ms} ms, exit ${r.code}`);
  }
  {
    // the critic's reproduction: a description line that is mostly spaces then a stray quote. The old regular
    // expression needed 17 s for 3 000 spaces and never finished for 10 000.
    const evil = '---\ndescription: ' + ' '.repeat(50000) + 'x"y\n---\n# T\nquote job\n';
    const d = notesWith('redos2', { 'quote-evil.md': evil, 'ok.md': '# ok\n\nquote job\n' });
    const r = run(search, ['quote job', '--dir', d], 15000);
    check('search: a spaces-then-quote description cannot hang it', !r.timedOut && r.ms < 2000, `${r.ms} ms, exit ${r.code}`);
  }
  {
    // nothing matched, but a note was skipped: that is NOT "found nothing"
    const d = notesWith('skipmiss', { 'small.md': '# small\n\nunrelated\n', 'quote-job-huge.md': 'quote job '.repeat(130000) });
    const r = run(search, ['quote job', '--dir', d]);
    check('search: skipped notes are reported when nothing else matched, exit 2', r.code === 2 && /NOT searched/.test(r.out) && /quote-job-huge\.md/.test(r.out), `exit ${r.code}`);
    const rj = run(search, ['quote job', '--dir', d, '--json']);
    let j = {}; try { j = JSON.parse(rj.out.trim()); } catch { /* leave empty */ }
    check('search: the same, as JSON', rj.code === 2 && j.status === 'could-not-look', `exit ${rj.code}`);
  }
  {
    const d = notesWith('crlf-title', { 'how-we-quote.md': '# How we quote\r\n\r\nquote the job\r\n' });
    const r = run(search, ['quote', '--dir', d]);
    check('search: a Windows-line-ending title has no stray character', r.code === 0 && /How we quote\s*$/m.test(r.out) && !/How we quote\?/.test(r.out), `exit ${r.code}`);
    const d2 = notesWith('bom-note', { 'bom.md': '﻿# Bom Title\n\nquote\n' });
    const r2 = run(search, ['quote', '--dir', d2]);
    check('search: a note that starts with a byte-order mark keeps its title', r2.code === 0 && /Bom Title/.test(r2.out), `exit ${r2.code}`);
  }
  {
    // a note over 1 MB is refused and reported, never read
    const d = notesWith('bignote', { 'quote-big.md': 'quote '.repeat(300000), 'quote-small.md': '# small\n\nquote\n' });
    const r = run(search, ['quote', '--dir', d]);
    check('search: an over-1-MB note is reported as not searched', r.code === 0 && /COULD NOT BE READ/.test(r.out) && /quote-big\.md/.test(r.out), `exit ${r.code}`);
  }
  {
    // symlinks are not notes (skipped silently if this system will not let us make one)
    const d = notesWith('links', { 'quote-real.md': '# real\n\nquote\n' });
    const secret = path.join(tmp, 'outside-secret.md');
    fs.writeFileSync(secret, '# TOP-SECRET-TITLE\n\nquote\n');
    let made = true;
    try { fs.symlinkSync(secret, path.join(d, 'quote-link.md')); } catch { made = false; }
    if (made) {
      const r = run(search, ['quote', '--dir', d]);
      check('search: a symlinked note is not followed', r.code === 0 && !/TOP-SECRET-TITLE/.test(r.out), `exit ${r.code}`);
    } else {
      console.log('SKIP  search: a symlinked note is not followed  (this system could not create a symlink)');
    }
  }
} finally {
  fs.rmSync(tmp, { recursive: true, force: true });
}

console.log(failed === 0 ? `\nALL ${total} CASES PASS` : `\n${failed} OF ${total} CASE(S) FAILED`);
process.exit(failed === 0 ? 0 : 1);
