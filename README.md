# Seidr Labs AI Tools

Two standalone tools from Seidr Labs. Start with the README in the folder you're using; each tool can run without the other.

| Tool | What it does | Try it first |
| --- | --- | --- |
| [Crazy 8](crazy8/README.md) | Compares independent AI reviews of a code change and records which reviewers actually answered. | Use the mock test suite or the documented dry run before sending any code. |
| [Portable Memory](portable-memory/README.md) | Keeps handover notes in plain text. A guard checks that the index still fits, and a search script shows why a note matched. | Run the index guard and search on the fictional example. No API or account is needed. |

## Run the tests locally

From the repository root, with Python 3 and Node.js installed:

```sh
python3 -B crazy8/scripts/test_crazy8.py
node portable-memory/test.mjs
node portable-memory/memory-size-check.mjs --dir portable-memory/example
```

Crazy 8's tests use fake reviewers and a local mock server. A live review uses the providers and accounts you configure, may send scoped code to external providers, and can incur charges. Read the output of `--dry-run` first. Only review code you are allowed to share. Keep raw review output and local memory notes out of public issues.

These are the standalone editions. The repository does not contain studio Git history, customer code, live memory content, or provider credentials. The memory fixtures are fictional.

## Feedback

Use GitHub Issues for a reproducible bug or feature request. Include the tool, version, platform, and a minimal synthetic example. Use the [Seidr Labs contact page](https://seidrlabs.online/contact.html) to ask for a private channel when a report is sensitive; do not paste secrets or customer data into the form.

[MIT licence](LICENSE) · [Seidr Labs](https://seidrlabs.online/ai.html)
