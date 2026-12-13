# portable-memory

A memory for an AI assistant that you can read, back up and carry anywhere: **a folder of plain-text notes, one small index that is loaded into every conversation, and a guard script that tells you when that index is about to be cut off.**

No server, no database, no account, no install beyond Node.js. MIT licence.

## The problem it solves

Many assistants load one "memory" file into every conversation and stop loading it at a size limit. Claude Code, for one, loads only the first 200 lines or 25 KB of its memory index (its documentation says so). What lies past the limit is not loaded, so the assistant does not know the last things it was told, and unless someone checks, nobody notices. This pack makes that visible: the guard tells you when the index is too long or too big, and when it cannot tell.

## What is in the folder

| file | what it does |
|---|---|
| `template/MEMORY.md` | the always-loaded index, split into **rules that always apply** (never cut) and **where everything is** (one line per note) |
| `memory-size-check.mjs` | the guard. Re-derives the size budget every run and checks bytes and lines. Exit 0 ok, 1 over, **2 cannot check (this is not a pass)** |
| `memory-search.mjs` | plain word search over your notes. Shows why each note matched and warns on near-ties |
| `test.mjs` | 59 test cases for both scripts (one is skipped where symlinks cannot be made): the guard must refuse a blank index, a mistyped option, a hidden heading; the search must survive a hostile note |
| `SKILL.md` | the full explanation, written so an AI assistant can read and follow it |
| `example/` | a tiny made-up business (Acme Plumbing) so you can try everything in a minute |

## Try it in 60 seconds

You need Node.js. We tested on version 24 (Windows) and version 22 (Linux); other versions and macOS are untested.

```bash
# 1. a healthy memory: should say OK and exit 0
node memory-size-check.mjs --dir example

# 2. find a note, and see WHY it matched
node memory-search.mjs "how do we quote a job" --dir example/notes

# 3. the important one: break it on purpose. An index with no rules and no notes must NOT pass.
mkdir broken
echo "" > broken/MEMORY.md
node memory-size-check.mjs --dir broken      # must say CANNOT-CHECK, exit 2

# 4. check the scripts themselves: 59 cases, all must pass (one needs symlinks and may be skipped on Windows)
node test.mjs
```

Run these from inside the unzipped `portable-memory` folder. They work in bash and PowerShell. In cmd.exe, skip the lines that start with `#`.

If step 3 ever says "ok", something is wrong. A guard that cannot see must say so.

## Set it up for yourself

1. Copy `memory-size-check.mjs`, `memory-search.mjs` and `template/MEMORY.md` into a new folder. Make an empty `notes/` beside it.
2. Write your always-true rules in the first section. Nothing else goes there.
3. One line per note in the second section, each pointing at a file in `notes/`.
4. Run the check at the start of every working session.
5. Point your assistant at the folder and tell it: *read the note before you change anything you have touched before, and write a note when you learn something.*

Copy no one else's notes. Notes are somebody's data.

## Honest limits

- **Search is plain word matching, not AI search.** It works well when you name notes after the words people will search for (`how-we-price-and-quote-jobs.md`, not `quoting.md`). It fails on paraphrase, and it can fail confidently. That is why it prints the reason for every match and flags near-ties as LOW CONFIDENCE. See the measured table in `SKILL.md`.
- It does not make an assistant read the notes. It makes the habit cheap and refuses to hide a full index. That is all.
- Tested on our own notes and on the example folder. Not yet tested on every operating system or assistant.
- Not a vector database or a knowledge graph. At the size of one business (tens to a few hundred notes) a disciplined folder beats a graph, and a person can read it when the AI is wrong.

## Where it comes from

Built and used by [Seidr Labs](https://seidrlabs.online/) to keep our own AI assistants from forgetting things. More free tools: https://seidrlabs.online/ai.html
