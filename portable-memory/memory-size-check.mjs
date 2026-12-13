#!/usr/bin/env node
// memory-size-check.mjs - is the always-loaded index file about to silently lose content?
//
// WHY THIS EXISTS
//   The index file is loaded into every conversation. Past a size limit some assistants silently
//   truncate it: no error, the end simply stops arriving. The assistant quietly stops knowing the
//   last things you told it. A human remembering to check is not a reliable answer, so a program
//   checks, and it says so out loud when it cannot.
//
// DESIGN RULES
//   1. Zero dependencies, one file. A check that needs an install is a check that will not be run.
//   2. Measure, never reconstruct. The total is the OS byte count and the floor is a byte offset
//      into the same buffer, so line endings cannot make two sums disagree.
//   3. Three states, never two: ok / over / cannot-check. "Could not look" must never read as healthy.
//   4. Non-zero exit on anything but ok, so an automated caller cannot ignore it by accident.
//   5. No hardcoded paths. Take the folder as an argument or an environment variable.
//   6. Refuse what it does not understand. An unknown option, a bad number, an index with no rules
//      and no notes, or a heading it cannot find are all cannot-check, never a quiet default.
//
// USAGE
//   node memory-size-check.mjs [--dir <memory folder>] [--file <index file>] [--json]
//                              [--limit N] [--cliff N] [--max-lines N] [--hooks-heading "<heading>"] [--help]
//   environment: MEMORY_DIR
//   exit 0 = ok, 1 = over budget, 2 = could not check (NOT a pass)
//
// The budget is derived, not a constant: the floor (the part you are not allowed to cut) plus a fixed
// allowance for the part you are. A hardcoded target goes stale as the floor grows, so the number is
// recomputed on every run. The 24576-byte cliff and the 200-line limit are the documented limits of one
// host (Claude Code loads the first 200 lines or 25 KB of its memory index); change them with --cliff and --max-lines.

import fs from 'node:fs';
import path from 'node:path';

const argv = process.argv.slice(2);
const JSON_OUT = argv.includes('--json');

// Print one result and exit. Used for every outcome, including bad arguments, so output is consistent.
function emit(status, detail) {
  const code = status === 'ok' ? 0 : status === 'over' ? 1 : 2;
  if (JSON_OUT) {
    console.log(JSON.stringify({ status, ...detail }));
  } else {
    console.log(`memory-size-check: ${status.toUpperCase()}`);
    for (const [k, v] of Object.entries(detail)) console.log(`  ${k}: ${String(v).replace(/[\u0000-\u001f\u007f-\u009f]/g, '?')}`);
    if (status === 'over') {
      console.log('  ACTION: move something out of the cuttable section into a separate file.');
      console.log('  Do NOT reword to save bytes and do NOT cut anything from the protected part.');
    }
    if (status === 'cannot-check') {
      console.log('  This is NOT a pass. The size is UNKNOWN. Fix the cause and run again.');
    }
  }
  process.exit(code);
}

const HELP = [
  'memory-size-check: checks that your always-loaded index file is not about to be silently cut off.',
  '  --dir <folder>             folder holding MEMORY.md (default: MEMORY_DIR or the current folder)',
  '  --file <path>              index file path (default: <dir>/MEMORY.md)',
  '  --limit <bytes>            allowance for the cuttable part (default 5632)',
  '  --cliff <bytes>            size at which your assistant truncates (default 24576)',
  '  --max-lines <n>            line count at which your assistant truncates (default 200)',
  '  --hooks-heading "<text>"   heading that starts the cuttable part (default "## WHERE EVERYTHING IS")',
  '  --json                     machine-readable output',
  '  exit 0 ok, 1 over budget, 2 could not check (not a pass)',
].join('\n');

// ---- strict argument parsing: anything not listed is refused ----
const VALUED = new Set(['--dir', '--file', '--limit', '--cliff', '--max-lines', '--hooks-heading']);
const BOOLEAN = new Set(['--json', '--help']);
const opts = {};
for (let i = 0; i < argv.length; i++) {
  const a = argv[i];
  if (BOOLEAN.has(a)) { opts[a] = true; continue; }
  if (VALUED.has(a)) {
    const v = argv[i + 1];
    if (v === undefined || VALUED.has(v) || BOOLEAN.has(v)) {
      emit('cannot-check', { why: `${a} needs a value`, got: v === undefined ? '(nothing)' : v });
    }
    opts[a] = v; i++; continue;
  }
  emit('cannot-check', { why: `unknown option ${a}`, hint: 'run with --help to see the options' });
}
if (opts['--help']) { console.log(HELP); process.exit(0); }

// A number that is not a number is a could-not-check, never a default and never an ok.
const num = (flag, dflt) => {
  if (opts[flag] === undefined) return dflt;
  const n = Number(opts[flag]);
  if (!/^[0-9]+$/.test(opts[flag].trim()) || !Number.isSafeInteger(n) || n <= 0) {
    emit('cannot-check', { why: `${flag} must be a positive whole number`, got: String(opts[flag]) });
  }
  return n;
};

const CLIFF = num('--cliff', 24576);
const ALLOWANCE = num('--limit', 5632);
const MAX_LINES = num('--max-lines', 200);
const HOOK_HEADING = opts['--hooks-heading'] ?? '## WHERE EVERYTHING IS';
const dir = opts['--dir'] ?? process.env.MEMORY_DIR ?? '.';
const file = opts['--file'] ?? path.join(dir, 'MEMORY.md');

// ---- read ----
const MAX_INDEX_BYTES = 10 * 1024 * 1024;
let raw;
try {
  const st = fs.statSync(file);
  if (!st.isFile()) emit('cannot-check', { why: 'the index path is not a regular file', file });
  if (st.size > MAX_INDEX_BYTES) emit('cannot-check', { why: 'the index file is over 10 MB, which no assistant loads', file, bytes: st.size });
  raw = fs.readFileSync(file);
} catch (e) {
  emit('cannot-check', { why: 'index file could not be read', file, error: e.message });
}
if (raw.length === 0) emit('cannot-check', { why: 'index file is empty: that is a fault, not a small file', file });

// ---- mask HTML comments and fenced code, keeping every byte offset ----
// Headings and "content" are looked for only in the masked copy, so a heading shown inside a code
// example or a comment cannot become the split point, and comment-only text does not count as content.
function mask(buf) {
  const out = Buffer.from(buf);
  const text = buf.toString('latin1');            // 1 char = 1 byte, so offsets line up
  const blank = (from, to) => { for (let i = from; i < to; i++) if (out[i] !== 10 && out[i] !== 13) out[i] = 32; };
  for (const m of text.matchAll(/<!--[\s\S]*?(?:-->|$)/g)) blank(m.index, m.index + m[0].length);
  // A code fence is closed only by a fence of the SAME character and AT LEAST the same length, with nothing
  // after it but spaces (CommonMark). So a three-backtick example inside a four-backtick block does not end it.
  let open = null, fenceStart = 0, pos = 0;
  for (const line of text.split('\n')) {
    if (!open) {
      const m = /^ {0,3}(`{3,}|~{3,})/.exec(line);
      if (m) { open = { ch: m[1][0], len: m[1].length }; fenceStart = pos; }
    } else {
      const m = /^ {0,3}(`{3,}|~{3,})[ \t\r]*$/.exec(line);
      if (m && m[1][0] === open.ch && m[1].length >= open.len) { blank(fenceStart, pos + line.length); open = null; }
    }
    pos += line.length + 1;
  }
  if (open) blank(fenceStart, buf.length);
  return out;
}
const masked = mask(raw);

// The heading only counts as a WHOLE LINE: it must start the line and nothing but spaces may follow it.
// So a rule that quotes it mid-sentence, '### WHERE EVERYTHING IS' and '## WHERE EVERYTHING IS NOT HERE'
// cannot become the split point.
function isWholeLine(buf, i, len) {
  let j = i + len;
  while (j < buf.length && (buf[j] === 32 || buf[j] === 9 || buf[j] === 13)) j++;
  return j >= buf.length || buf[j] === 10;
}
const BOM = raw[0] === 0xEF && raw[1] === 0xBB && raw[2] === 0xBF ? 3 : 0;   // PowerShell 5 writes one
function findHeading(buf, marker, from = 0) {
  let i = buf.indexOf(marker, from);
  while (i >= 0 && !((i === 0 || i === BOM || buf[i - 1] === 10) && isWholeLine(buf, i, marker.length))) i = buf.indexOf(marker, i + 1);
  return i;
}

// ---- measure, do not reconstruct ----
const total = raw.length;
const marker = Buffer.from(HOOK_HEADING, 'utf8');
const floor = findHeading(masked, marker);

if (floor < 0) {
  emit('cannot-check', {
    why: 'could not find the heading that separates the protected part from the cuttable part',
    looked_for: HOOK_HEADING, file, total_bytes: total,
    hint: 'pass --hooks-heading "<your heading>" if this document uses different wording (headings inside code blocks and comments are ignored)',
  });
}
const second = findHeading(masked, marker, floor + marker.length);
if (second >= 0) {
  emit('cannot-check', {
    why: 'the separating heading appears more than once, so the protected part is ambiguous',
    looked_for: HOOK_HEADING, file, first_at_byte: floor, again_at_byte: second,
  });
}

// ---- does the index say anything at all? ----
// Real content = lines that are not blank, not headings, not quoted instructions, not comments.
const realLines = (buf) => buf.toString('utf8').split('\n')
  .filter((l) => l.trim() && !/^\s*#/.test(l) && !/^\s*>/.test(l) && !/^\s*([-*_])(\s*\1){2,}\s*$/.test(l)).length;
const rules = realLines(masked.subarray(0, floor));
const notes = realLines(masked.subarray(floor + marker.length));
if (rules === 0 && notes === 0) {
  emit('cannot-check', {
    why: 'the index has no rules and no notes (headings, quoted instructions and comments do not count)',
    file, total_bytes: total,
    hint: 'write at least one rule above the separating heading, or one note line below it',
  });
}

const cuttable = total - floor;
const budget = floor + ALLOWANCE;
const headroom = budget - total;
const toCliff = CLIFF - total;

// A structural problem: the protected part alone is so large that even a full budget reaches the cliff.
// Trimming cannot fix this and must not be attempted.
if (budget >= CLIFF) {
  emit('cannot-check', {
    why: 'STRUCTURAL: the protected part plus its allowance already reaches the truncation point',
    protected_bytes: floor, budget, cliff: CLIFF,
    action: 'This cannot be solved by trimming. It needs a human decision about what the protected part contains.',
  });
}

const totalLines = raw.toString('utf8').split('\n').length - (raw[raw.length - 1] === 10 ? 1 : 0);

const detail = {
  file, total_bytes: total, total_lines: totalLines, max_lines: MAX_LINES, protected_bytes: floor, cuttable_bytes: cuttable,
  rule_lines: rules, note_lines: notes,
  allowance: ALLOWANCE, derived_budget: budget, headroom, cliff: CLIFF, bytes_to_cliff: toCliff,
};

if (totalLines > MAX_LINES) {
  emit('over', { ...detail, why: `lines ${MAX_LINES + 1} to ${totalLines} fall past the ${MAX_LINES}-line limit, so your assistant would not load them` });
}
if (total > budget) emit('over', detail);
emit('ok', detail);
