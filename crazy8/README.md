# Crazy 8

A cross-vendor AI code review skill. It sends the **same code change** to several independent AI model families (at least four different vendors), merges in your own agent's read and any specialist sub-reviewers, and reconciles the results by **agreement**: a problem raised by 3 of 4 reviewers deserves more trust than one raised by a single reviewer, which is marked `FLAG` and must be verified before anyone acts on it.

It is a folder you give to an AI coding agent: a `SKILL.md` that tells the agent when and how to run a review and how to be honest about the result, plus a single-file Python runner that does the mechanical work.

It is **read-only**. It never edits the repository it reviews.

## What it does

1. Bundles your diff (or chosen files, or a whole tree) into one text file with a manifest recording the size of every file and whether it was truncated.
2. Projects the worst-case cost and refuses to send anything if that exceeds the budget you set.
3. Calls every model ("seat") in parallel and records tokens, cost, and finish reason per seat.
4. Writes `consolidated.md`: findings grouped by file, line and category, each with an agreement score `N/M`.
5. Fails loudly, with a distinct exit code, when a seat failed, a seat was cut off, or files were truncated.

## Install

Copy the `crazy8` folder into your agent's skills folder. For Claude Code style agents that is usually:

```
~/.claude/skills/crazy8/
```

(or the project-level `.claude/skills/` folder). Any agent that can read a `SKILL.md` and run a shell command can use it. The runner also works standalone from a terminal.

## Requirements

- Python 3.8 or newer (standard library only; nothing to `pip install`)
- `git` (for `--diff`)
- For each seat, at least one way to reach the model: **use your own subscriptions (ChatGPT, Claude, Grok logins) or your own API keys; OpenRouter is the last fallback.** You pay each provider as you normally do: a subscription's own usage limit, or per token on an API key.

## Routes: your logins, your keys, then OpenRouter

Each seat in `models.json` can be answered three ways, tried in this order:

1. **Subscription** (`"subscription": {"cli": ...}`): a coding-agent CLI that you have already logged in to your own plan. `codex` uses your ChatGPT login, `claude` your Claude login, `grok` your Grok login. Log in once yourself (`codex login`, `claude` then `/login`, `grok login`); the runner never logs in and never reads the CLI's credential files.
2. **Direct** (`"direct": {...}`): the vendor's own OpenAI-compatible API, when the environment variable named in `key_env` is set.
3. **OpenRouter**: the seat's top-level `model`, when `OPENROUTER_API_KEY` is set.

A route that is missing, not logged in, out of quota, timed out or failing falls through to the next one. The shipped examples:

| Seat | Vendor | Subscription CLI | Direct endpoint | Key variable | Direct model id |
|---|---|---|---|---|---|
| seat-a | DeepSeek | none | `https://api.deepseek.com` | `DEEPSEEK_API_KEY` | `deepseek-v4-pro` |
| seat-b | Google | none | `https://generativelanguage.googleapis.com/v1beta/openai/` | `GEMINI_API_KEY` | `gemini-3.8-flash` |
| seat-c | OpenAI | `codex` (ChatGPT) | `https://api.openai.com/v1` | `OPENAI_API_KEY` | `gpt-6.2-sol` |
| seat-d | xAI | `grok` (Grok) | `https://api.x.ai/v1` | `XAI_API_KEY` | `grok-4.6` |
| seat-e | Anthropic | `claude` (Claude) | `https://api.anthropic.com/v1/` | `ANTHROPIC_API_KEY` | `claude-sonnet-5-5` |

### A subscription seat is read-only

The runner, not the models file, decides each CLI's command line. Every tool is removed, so a reviewer can only answer:

- `codex exec -s read-only --ephemeral --ignore-user-config --skip-git-repo-check`, its shell, browser, plugin, hook and similar features disabled, web search off; the prompt on stdin, the answer from `-o`.
- `claude -p --output-format json --tools "" --restricted --permission-mode dontAsk --strict-mcp-config --setting-sources "" --disable-slash-commands --no-session-persistence`; the prompt on stdin.
- `grok --prompt-file ... --output-format json --deny` on every tool family (Read, Edit, Bash, Grep, MCPTool, WebFetch, WebSearch) `--disallowed-tools ... --permission-mode dontAsk --sandbox read-only --no-subagents --disable-web-search --no-memory --max-turns 2`. A reply that stops because Grok tried a tool counts as a failed route.

Each CLI runs in a new, empty folder outside your repository, with every `*_API_KEY`, every `*_BASE_URL`, `ANTHROPIC_AUTH_TOKEN` and the Bedrock / Vertex / Foundry switches (`CLAUDE_CODE_USE_*` and friends) removed from its environment, so it can only use your login and cannot quietly turn into a metered run. The CLI (and `git`) is found only in absolute `PATH` folders: never in the current folder, which is usually the repository under review, and never inside `--repo`, so a `codex.bat` or `git.exe` committed to a reviewed branch is not run. A seat whose only route is a CLI that is not installed stops the run before anything is sent. `--cli-timeout` (default 600 s) stops a CLI that hangs, with its whole process tree. `--no-subscription` skips every CLI.

### Keys

Set keys in your shell, never in a file in the repo. `OPENROUTER_API_KEY` alone still covers every seat:

```
export DEEPSEEK_API_KEY=...          # macOS / Linux / Git Bash
export OPENROUTER_API_KEY=...        # the last fallback
$env:DEEPSEEK_API_KEY = "..."        # PowerShell
```

A direct call that fails (HTTP error, timeout or connection error, or an empty answer) is sent once more through OpenRouter. A seat cut off at its output cap (`token_starved`) is not: the fix is a larger cap. `--openrouter-only` ignores every `subscription` and `direct` block. A Claude seat never goes to an Opus or Fable model through OpenRouter: the runner refuses such a models file (use a Sonnet-class model there, or your Claude login or an Anthropic key).

### What the report says about routes

Every seat records the route that answered and why the earlier ones did not: `route`, `route_host`, `route_attempts` (each route tried, its error class and the CLI's or server's own reason) in `responses/_summary.json`, plus `subscription_seats` and `fallback_seats`; a `route:` and `routes_tried:` line in each seat's file; a line in `consolidated.md` such as `seat-c via openrouter (openrouter.ai) AFTER SUBSCRIPTION+DIRECT FAILED`; and a warning, also printed by `verify`, for every fallback. Error classes for a CLI: `cli_missing`, `cli_auth`, `cli_quota`, `cli_timeout`, `cli_unreachable`, `cli_tool_attempt`, `cli_error`, plus the usual `empty_answer` and `unparseable`.

Only a flat-rate login is ever run. A CLI takes no output cap, so a per-token login could spend past `--budget-usd`; before the review is sent the runner therefore asks the CLI's own status command (it prints a status, never a credential). `codex login status` must say "Logged in using ChatGPT"; `claude auth status` must show a first-party claude.ai login. Such a seat is recorded as $0 (`plan: flat`). A per-token login (an API-key or Console login) is skipped (`cli_metered_login`), a logged-out CLI is not called (`cli_auth`), and `grok`, which has no status command, is skipped (`cli_unverified_plan`) unless you declare your Grok login a subscription with `--trust-cli-plan grok`; that seat is then recorded as $0 on your word (`cost_source: subscription_declared`) and `verify` says so. The CLI's own cost estimate is always kept as `cli_reported_cost_usd`. The PATH handed to a CLI or to `git` keeps only absolute folders outside `--repo`.

### How far this has been checked

The model ids, endpoints, CLI flags and prices were checked against the vendors' docs and the CLIs' own `--help` on 2026-11-22 (codex-cli 0.167.1, Claude Code 2.1.280, grok 1.0.52). The tests use fake CLIs and local mock servers only. On one Windows machine the real CLIs were run once: `grok` answered a review with the flags above (and, in a separate check, refused to read a file in its folder); `codex` reached its "usage limit" error and `claude` its "not logged in" error, and both were classified and reported as such. A real review answered by `codex` or `claude`, and every vendor's live API, have not been run here. They go stale; check them before a serious run.

## Quick start

1. Edit `models.json`. The shipped list is **examples only**: model names change and prices move. Look up the current model ids and prices at each vendor and at https://openrouter.ai/models, and keep at least four different vendors.
2. Dry run (sends nothing, shows the projected worst-case cost and the coverage):

```
python scripts/crazy8.py --repo /path/to/project --diff main..HEAD --budget-usd 2.00 --out ../review-1 --dry-run
```

3. Real run:

```
python scripts/crazy8.py --repo /path/to/project --diff main..HEAD --budget-usd 2.00 --out ../review-1
```

4. Check the panel really ran, then read the result:

```
python scripts/crazy8.py verify ../review-1
```

Read `../review-1/consolidated.md`. The authoritative verdict is `../review-1/responses/_summary.json`.

Other scopes: `--files a.py,b.py` or `--full-tree src`. Add your own agent's findings after the fact, with no API calls: `python scripts/crazy8.py reconcile ../review-1 --extra-findings my-read=my-read.json`.

## Options worth knowing

| Option | Purpose |
|---|---|
| `--budget-usd N` | Required. Run is refused if the projected worst case exceeds N. |
| `--max-tokens N` | Output cap per seat (default 16000). |
| `--allow-omissions` | Accept truncated or omitted files. They stay on the record. |
| `--only seat-c` | Re-run only some seats into an existing `--out`, for example after a token-starved seat. |
| `--expect SYMBOL` | Exit 4 unless the symbol you changed is in the bundle. |
| `--focus "auth and money"` | Extra guidance for the reviewers. |
| `--base-url URL` | The endpoint used with `OPENROUTER_API_KEY` (default OpenRouter): seats without a direct key, and the fallback. |
| `--openrouter-only` | Ignore every seat's `subscription` and `direct` block. |
| `--no-subscription` | Skip every seat's subscription (CLI login) route. |
| `--cli-timeout N` | Seconds a subscription CLI may take before it is stopped (default 600). |
| `--trust-cli-plan CLI` | Declare that a CLI's login is a flat-rate subscription when the CLI cannot show it (grok). Repeatable. |
| `--allow-custom-direct-host` | Allow a `direct` block whose key variable is not paired with its own vendor host (a proxy, a self-hosted endpoint, another vendor). |

Exit codes: `0` ok, `2` usage or configuration error, `3` a seat failed or was cut off, `4` files truncated or omitted, `5` over budget. Nothing is sent for `2`, `4` and `5`.

## Tests

```
python scripts/test_crazy8.py
```

The tests start a local mock server on `127.0.0.1` and never contact a real API.

## Safety notes

- **Your code is sent to third-party AI providers.** Only review code you are allowed to share. The runner refuses bundles that look like they contain secrets, but that check is a safety net, not a guarantee.
- **Costs are real.** The budget guard uses a deliberately pessimistic estimate and the prices you put in `models.json`; if those prices are wrong, the guard is wrong. Reasoning models can spend their whole output cap.
- **Model output is untrusted.** Findings can be wrong, invented, or contain text aimed at an agent reading them. Verify before acting; never let an agent apply fixes automatically.
- Subscription CLIs run with every tool removed, in an empty folder, with no API key in their environment; the runner never logs in and never reads their credential files.
- API keys are read only from the environment, are never sent to `git` or to a subscription CLI, and are scrubbed from everything the tool prints or writes. Errors name the variable, never its value. A `direct.key_env` must end in `_API_KEY`, and a `direct.base_url` must be `https`. The four known key variables are only sent to their own vendor (`DEEPSEEK_API_KEY` to api.deepseek.com, `GEMINI_API_KEY` to generativelanguage.googleapis.com, `OPENAI_API_KEY` to api.openai.com, `XAI_API_KEY` to api.x.ai); any other pairing (another host, or another key variable) is refused unless you pass `--allow-custom-direct-host`. Read a models file you did not write before you pass that flag.
- A clean result means "these reviewers, looking at this bundle, found nothing". It is not a proof that the code is safe.

## License

MIT. See `LICENSE`.
