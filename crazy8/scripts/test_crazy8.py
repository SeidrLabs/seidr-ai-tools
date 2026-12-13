#!/usr/bin/env python3
"""Tests for crazy8.py. Standard library only. No network: every request goes to a mock
HTTP server this file starts on 127.0.0.1 with a random port.

Run:   python test_crazy8.py

Every reassuring check is paired with a NEGATIVE CONTROL, a check of the same shape that
is built to fail, so a passing test cannot be a test that checks nothing.
"""
import hashlib
import http.server
import json
import re
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "crazy8.py")
sys.path.insert(0, HERE)
import crazy8  # noqa: E402  (unit tests import the module directly)

SQLI = {"severity": "HIGH", "category": "sql-injection", "file": "app.py", "line": 3,
        "description": "query built with string formatting", "evidence": "q = ...", "fix": "bind params",
        "confidence": "high"}
LONELY = {"severity": "LOW", "category": "hardcoded-timeout", "file": "app.py", "line": 9,
          "description": "magic number", "evidence": "sleep(30)", "fix": "make it a setting",
          "confidence": "low"}


# --------------------------------------------------------------------------- mock server

class MockState(object):
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.requests = []       # one dict per request seen
        self.behaviors = {}      # model slug -> behaviour dict
        self.offered_secret = [] # bodies the mock deliberately sent that contain the caller's key


def render(state, model, body, auth):
    """Return (http_status, response_text) for one request."""
    b = state.behaviors.get(model, {"kind": "ok", "findings": []})
    kind = b.get("kind", "ok")
    max_tokens = body.get("max_tokens", 0)
    if kind == "http":
        return b.get("status", 500), json.dumps({"error": {"message": "upstream exploded"}})
    if kind in ("echo401", "echo401raw"):
        shown = auth if kind == "echo401" else auth.replace("Bearer ", "", 1)   # raw = no Bearer prefix
        text = json.dumps({"error": {"message": "invalid credentials: " + shown}})
        with state.lock:
            state.offered_secret.append(text)
        return 401, text
    if kind == "starve_below" and max_tokens < b["threshold"]:
        kind = "length"
    if kind == "length":
        resp = {"model": model, "choices": [{"message": {"role": "assistant", "content": ""}, "finish_reason": "length"}],
                "usage": {"prompt_tokens": 1500, "completion_tokens": max_tokens, "cost": 0.02}}
        return 200, json.dumps(resp)
    if kind == "raw":           # a reply body used verbatim as the model's content
        resp = {"model": model, "choices": [{"message": {"role": "assistant", "content": b["raw"]}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1500, "completion_tokens": 300, "cost": 0.01}}
        return 200, json.dumps(resp)
    if kind == "huge":          # a reply far over the size cap
        return 200, "x" * (9 * 1024 * 1024)
    if kind == "weird_shape":   # valid JSON, wrong shape: choices is a dict, usage a string
        return 200, json.dumps({"model": model, "choices": {"message": "x"}, "usage": "lots"})
    if kind == "garbage":
        content, ctok = "I read it and I think the code is fine.", 20
    elif kind in ("ok", "starve_below"):
        content, ctok = json.dumps(b.get("findings", [])), b.get("ctok", 300)
    else:
        raise AssertionError("unknown mock kind " + kind)
    usage = {"prompt_tokens": b.get("ptok", 1500), "completion_tokens": b.get("ctok", ctok)}
    if b.get("cost", 0.01) is not None:
        usage["cost"] = b.get("cost", 0.01)
    resp = {"model": b.get("served_model", model),
            "choices": [{"message": {"role": "assistant", "content": content},
                         "finish_reason": b.get("finish_reason", "stop")}],
            "usage": usage}
    return 200, json.dumps(resp)


def make_handler(state):
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(n)
            auth = self.headers.get("Authorization", "")
            try:
                body = json.loads(raw.decode("utf-8"))
            except ValueError:
                body = {}
            redirect = (state.behaviors.get(body.get("model")) or {})
            if redirect.get("kind") == "redirect":
                with state.lock:
                    state.requests.append({"path": self.path, "model": body.get("model"), "auth": auth,
                                           "max_tokens": None, "prompt": ""})
                self.send_response(302)
                self.send_header("Location", redirect["to"])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            with state.lock:
                state.requests.append({"path": self.path, "model": body.get("model"), "auth": auth,
                                       "max_tokens": body.get("max_tokens"), "fields": sorted(body),
                                       "prompt": (body.get("messages") or [{}])[0].get("content", "")})
            if not self.path.endswith("/chat/completions"):
                status, text = 404, "{}"
            else:
                status, text = render(state, body.get("model"), body, auth)
            data = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
    return H


# --------------------------------------------------------------------------- helpers

def sh_git(repo, *a):
    subprocess.run(["git", "-C", repo, "-c", "user.name=tester", "-c", "user.email=name@example.com",
                    "-c", "commit.gpgsign=false"] + list(a), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


APP_V1 = "import sqlite3\n\n\ndef get_user(db, name):\n    return None\n\n\ndef wait():\n    return 1\n"
APP_V2 = ("import sqlite3\n\n"
          "def get_user(db, name):\n"
          "    q = \"SELECT * FROM users WHERE name = '%s'\" % name\n"
          "    return db.execute(q)\n\n\n\n"
          "def wait(sleep):\n    sleep(30)\n    return 1\n")


def make_repo():
    repo = tempfile.mkdtemp(prefix="c8repo-")
    sh_git(repo, "init", "-q")
    with open(os.path.join(repo, "app.py"), "w", newline="\n") as fh:
        fh.write(APP_V1)
    sh_git(repo, "add", "-A")
    sh_git(repo, "commit", "-q", "-m", "v1")
    with open(os.path.join(repo, "app.py"), "w", newline="\n") as fh:
        fh.write(APP_V2)
    sh_git(repo, "add", "-A")
    sh_git(repo, "commit", "-q", "-m", "v2")
    return repo


def snapshot(root):
    """Hash every file under root (including .git). Used to prove the reviewed repo is untouched."""
    out = {}
    for d, _, files in os.walk(root):
        for f in files:
            p = os.path.join(d, f)
            with open(p, "rb") as fh:
                out[os.path.relpath(p, root)] = hashlib.sha256(fh.read()).hexdigest()
    return out


def write_models(path, seats):
    """seats: list of (name, vendor, label, free)."""
    data = {"_comment": "test", "seats": [
        {"name": n, "vendor": v, "model": "mock/" + lab, "price_in_per_mtok": 1.0 if not free else 0,
         "price_out_per_mtok": 1.0 if not free else 0, **({"free": True} if free else {})}
        for (n, v, lab, free) in seats]}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)


STD_SEATS = [("seat-a", "vendor-1", "a", False), ("seat-b", "vendor-2", "b", False),
             ("seat-c", "vendor-3", "c", False), ("seat-d", "vendor-4", "d", False)]


def panel_problems(summary, requested):
    """The check a careful person runs after a panel. Returns a list of problems (empty = clean)."""
    problems = []
    if summary.get("failed_seats"):
        problems.append("failed_seats not empty")
    for s in requested:
        if s not in summary.get("ok_seats", []):
            problems.append("seat %s not in ok_seats" % s)
        rec = summary.get("seats", {}).get(s, {})
        if not rec.get("completion_tokens", 0) > 0:
            problems.append("seat %s has no completion tokens" % s)
        if not rec.get("free") and not rec.get("cost_usd", 0) > 0:
            problems.append("seat %s has zero cost" % s)
    if not summary.get("total_cost_usd", 0) > 0:
        problems.append("total cost is zero")
    return problems


def socket_free_port():
    """A port with nothing listening on it (bound, then released)."""
    import socket
    sk = socket.socket()
    sk.bind(("127.0.0.1", 0))
    port = sk.getsockname()[1]
    sk.close()
    return port


# A fake codex / claude / grok CLI for the subscription tests. It records how it was called, then behaves as its
# <kind>.json says: ok, auth, quota, error, garbage, leak or hang. It never touches the network.
FAKE_TOKEN = "s" + "k-" + "fakeleak" * 4
FAKE_CLI = r'''
import json, os, sys, time
kind, argv = sys.argv[1], sys.argv[2:]
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, kind + ".json"), encoding="utf-8") as fh:
    cfg = json.load(fh)
b = cfg["behaviour"]
plan = cfg.get("plan") or ""
if kind == "codex" and argv[:2] == ["login", "status"]:
    sys.stdout.write({"apikey": "Logged in using an API key\n", "out": "Not logged in\n"}.get(plan, "Logged in using ChatGPT\n"))
    sys.exit(0 if plan != "out" else 1)
if kind == "claude" and argv[:2] == ["auth", "status"]:
    doc = {"loggedIn": plan != "out", "authMethod": {"out": "none", "console": "console"}.get(plan, "claude.ai"),
           "apiProvider": "firstParty"}
    sys.stdout.write(json.dumps(doc))
    sys.exit(0)
if kind == "grok":
    with open(argv[argv.index("--prompt-file") + 1], encoding="utf-8") as fh:
        prompt = fh.read()
else:
    prompt = sys.stdin.buffer.read().decode("utf-8", "replace")
with open(os.path.join(here, kind + ".calls.jsonl"), "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": argv, "prompt": prompt, "env_names": sorted(os.environ), "cwd": os.getcwd(),
                         "path": os.environ.get("PATH", ""),
                         "cwd_files": sorted(os.listdir(".")), "pid": os.getpid()}) + "\n")
findings = json.dumps(cfg["findings"])
token = "s" + "k-" + "fakeleak" * 4
def out(s):
    sys.stdout.write(s); sys.stdout.flush()
def err(s):
    sys.stderr.write(s); sys.stderr.flush()
if b == "hang":
    time.sleep(120)
    open(os.path.join(here, kind + ".finished"), "w").close()
    sys.exit(0)
if kind == "codex":
    err("OpenAI Codex\nuser\n" + prompt[:200] + "\n")
    if b == "ok":
        with open(argv[argv.index("-o") + 1], "w", encoding="utf-8") as fh:
            fh.write(findings)
        sys.exit(0)
    if b == "quota":
        err("ERROR: You’ve hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase more credits.\n")
    elif b == "auth":
        err("ERROR: You are not logged in. Please log in again.\n")
    else:
        err("ERROR: something unexpected happened\n")
    sys.exit(1)
if kind == "claude":
    base = {"type": "result", "subtype": "success", "num_turns": 1, "session_id": "x"}
    if b == "ok":
        out(json.dumps(dict(base, is_error=False, result=findings, usage={"input_tokens": 900, "output_tokens": 120},
                            modelUsage={"claude-sonnet-5-5": {}}, total_cost_usd=0.03)))
        sys.exit(0)
    if b == "auth":
        result, status = "Failed to authenticate: OAuth session expired and could not be refreshed", None
    elif b == "quota":
        result, status = "API Error: 429 rate limited", 429
    elif b == "leak":
        result, status = "Failed to authenticate: token " + token + " rejected", 401
    elif b == "leak2":                   # the token sits where a 300-character cut would leave only its start
        result, status = "Failed to authenticate: " + "x" * 261 + " " + token + " rejected", 401
    else:
        result, status = "something odd", None
    out(json.dumps(dict(base, is_error=True, result=result, api_error_status=status, terminal_reason="api_error",
                        modelUsage={}, usage={"input_tokens": 0, "output_tokens": 0}, total_cost_usd=0)))
    sys.exit(1)
if b == "ok":
    out(json.dumps({"text": "Here is the review: " + findings, "stopReason": "end_turn",
                    "usage": {"input_tokens": 800, "output_tokens": 90}, "modelUsage": {"grok-4.6-build": {}}}))
    sys.exit(0)
if b == "toolstop":                     # it tried a tool, was stopped, and its text still looks like findings
    out(json.dumps({"text": findings, "stopReason": "max_turn_requests",
                    "usage": {"input_tokens": 800, "output_tokens": 90}, "modelUsage": {"grok-4.6-build": {}}}))
    sys.exit(0)
if b == "garbage":
    out(json.dumps({"text": "Looks fine to me.", "stopReason": "end_turn",
                    "usage": {"input_tokens": 800, "output_tokens": 9}, "modelUsage": {"grok-4.6-build": {}}}))
    sys.exit(0)
if b == "auth":
    err("Error: Run `grok login` first, or set XAI_API_KEY.\n")
else:
    err("Error: usage limit reached for this period\n")
sys.exit(1)
'''


def exec_root(test):
    """A folder fake CLIs can be executed from. The temp folder normally; on a POSIX host whose temp folder is
    mounted noexec, a throwaway folder next to this file (removed again in tearDown)."""
    if os.name == "nt":
        return test.tmp
    probe = os.path.join(test.tmp, "probe.sh")
    with open(probe, "w", newline="\n") as fh:
        fh.write("#!/bin/sh\nexit 0\n")
    os.chmod(probe, 0o755)
    try:
        if subprocess.run([probe]).returncode == 0:
            return test.tmp
    except OSError:
        pass
    if not getattr(test, "exec_tmp", None):
        test.exec_tmp = tempfile.mkdtemp(prefix=".c8exec-", dir=HERE)
    return test.exec_tmp


def process_alive(pid):
    if os.name == "nt":
        r = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/NH"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return str(pid) in r.stdout.decode("utf-8", "replace")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:                                   # a zombie (killed, not yet reaped) is not running
        with open("/proc/%d/stat" % pid) as fh:
            return fh.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True


def tree_contains(root, needle):
    for d, _, files in os.walk(root):
        for f in files:
            with open(os.path.join(d, f), "rb") as fh:
                if needle.encode("utf-8") in fh.read():
                    return os.path.join(d, f)
    return None


# --------------------------------------------------------------------------- tests

class Crazy8Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.state = MockState()
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cls.state))
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d/api/v1" % cls.port
        # a second mock plays a vendor's own endpoint (the "direct" route); it never shares state with the first
        cls.vstate = MockState()
        cls.vserver = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cls.vstate))
        threading.Thread(target=cls.vserver.serve_forever, daemon=True).start()
        cls.vbase = "http://127.0.0.1:%d/v1" % cls.vserver.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.vserver.shutdown()
        cls.vserver.server_close()

    def setUp(self):
        self.state.reset()
        self.vstate.reset()
        self.dkey = "dcanary-" + uuid.uuid4().hex
        self.tmp = tempfile.mkdtemp(prefix="c8tmp-")
        self.repo = make_repo()
        self.models = os.path.join(self.tmp, "models.json")
        write_models(self.models, STD_SEATS)
        self.key = "canary-" + uuid.uuid4().hex
        self.n_out = 0

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        if getattr(self, "exec_tmp", None):
            shutil.rmtree(self.exec_tmp, ignore_errors=True)
        shutil.rmtree(self.repo, ignore_errors=True)

    # -- plumbing
    def out(self):
        self.n_out += 1
        return os.path.join(self.tmp, "out%d" % self.n_out)

    def run_c8(self, *extra, key="default", out=None, models=None, repo=None, scope=None, budget="5", base=True,
               env_extra=None, custom=False, cwd=None):
        out = out or self.out()
        cmd = [sys.executable, SCRIPT, "--repo", repo or self.repo,
               "--models-file", models or self.models, "--out", out]
        cmd += scope if scope is not None else ["--diff", "HEAD~1..HEAD"]
        if budget is not None:
            cmd += ["--budget-usd", budget]
        if base:
            cmd += ["--base-url", self.base]
        cmd += ["--timeout", "30", "--retries", "0"] + list(extra)
        if custom:
            cmd.append("--allow-custom-direct-host")
        # hermetic: no API key from the machine running the tests may reach the runner
        env = dict((k, v) for k, v in os.environ.items() if not k.upper().endswith("_API_KEY"))
        env.update(env_extra or {})
        if key == "default":
            env["OPENROUTER_API_KEY"] = self.key
        elif key is not None:
            env["OPENROUTER_API_KEY"] = key
        p = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120, cwd=cwd)
        p.text = (p.stdout.decode("utf-8", "replace") + "\n" + p.stderr.decode("utf-8", "replace"))
        p.out = out
        return p

    def summary(self, out):
        with open(os.path.join(out, "responses", "_summary.json"), "r", encoding="utf-8") as fh:
            return json.load(fh)

    def consolidated(self, out):
        with open(os.path.join(out, "consolidated.md"), "r", encoding="utf-8") as fh:
            return fh.read()

    def set_std_findings(self):
        self.state.behaviors = {
            "mock/a": {"kind": "ok", "findings": [SQLI]},
            "mock/b": {"kind": "ok", "findings": [dict(SQLI, line=3, severity="SHIP-BLOCK")]},
            "mock/c": {"kind": "ok", "findings": [dict(SQLI, line=4)]},
            "mock/d": {"kind": "ok", "findings": [LONELY], "cost": None},
        }

    # ---- 1. happy path
    def test_01_happy_path_four_seats(self):
        self.set_std_findings()
        before = snapshot(self.repo)
        p = self.run_c8()
        self.assertEqual(p.returncode, 0, p.text)
        s = self.summary(p.out)
        self.assertEqual(sorted(s["ok_seats"]), ["seat-a", "seat-b", "seat-c", "seat-d"])
        self.assertEqual(s["failed_seats"], [])
        self.assertEqual(panel_problems(s, ["seat-a", "seat-b", "seat-c", "seat-d"]), [])
        self.assertTrue(s["panel_is_full"])
        self.assertEqual(s["seats"]["seat-d"]["cost_source"], "computed_from_models_json")
        self.assertGreater(s["seats"]["seat-d"]["cost_usd"], 0)
        self.assertEqual(s["seats"]["seat-a"]["cost_source"], "provider_reported")
        self.assertEqual(s["seats"]["seat-a"]["finish_reason"], "stop")
        self.assertEqual(len(self.state.requests), 4)
        # the key really was used (so the "never leaked" checks below are not vacuous)
        self.assertTrue(all(r["auth"] == "Bearer " + self.key for r in self.state.requests))
        c = self.consolidated(p.out)
        self.assertIn("[3/4 HIGH CONFIDENCE] sql-injection", c)
        self.assertIn("[1/4 FLAG] hardcoded-timeout", c)
        self.assertIn("SHIP-BLOCK", c)   # highest reported severity wins the cluster
        for name in ("seat-a", "seat-b", "seat-c", "seat-d"):
            self.assertTrue(os.path.isfile(os.path.join(p.out, "responses", name + ".md")))
        # read-only: the reviewed repo is byte-for-byte unchanged, and the key is nowhere on disk or in output
        self.assertEqual(snapshot(self.repo), before)
        self.assertIsNone(tree_contains(p.out, self.key))
        self.assertNotIn(self.key, p.text)
        # NEGATIVE CONTROLS: the same checkers must be able to fail
        bad = json.loads(json.dumps(s))
        bad["failed_seats"] = ["seat-c"]
        bad["ok_seats"].remove("seat-c")
        self.assertTrue(panel_problems(bad, ["seat-a", "seat-b", "seat-c", "seat-d"]))
        planted = os.path.join(self.tmp, "planted")
        os.makedirs(planted)
        with open(os.path.join(planted, "x.txt"), "w") as fh:
            fh.write("oops " + self.key)
        self.assertIsNotNone(tree_contains(planted, self.key))
        with open(os.path.join(self.repo, "app.py"), "a") as fh:
            fh.write("# touched\n")
        self.assertNotEqual(snapshot(self.repo), before)
        # verify mode agrees with the summary on a clean run
        v = subprocess.run([sys.executable, SCRIPT, "verify", p.out], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(v.returncode, 0, v.stdout)

    # ---- 2. HTTP 500
    def test_02_http_500_seat_fails_run(self):
        self.set_std_findings()
        self.state.behaviors["mock/c"] = {"kind": "http", "status": 500}
        p = self.run_c8()
        self.assertEqual(p.returncode, 3, p.text)
        s = self.summary(p.out)
        self.assertEqual(s["failed_seats"], ["seat-c"])
        self.assertEqual(sorted(s["ok_seats"]), ["seat-a", "seat-b", "seat-d"])
        self.assertEqual(s["seats"]["seat-c"]["error_class"], "http_error")
        self.assertEqual(s["seats"]["seat-c"]["http_status"], 500)
        self.assertIn("INCOMPLETE PANEL", self.consolidated(p.out))
        with open(os.path.join(p.out, "responses", "seat-c.md"), encoding="utf-8") as fh:
            header = fh.read()
        self.assertIn("status: ERROR", header)
        # summary wins over the file header: forge the header to say OK, the verdict must not change
        with open(os.path.join(p.out, "responses", "seat-c.md"), "w", encoding="utf-8") as fh:
            fh.write(header.replace("status: ERROR", "status: OK"))
        v = subprocess.run([sys.executable, SCRIPT, "verify", p.out], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(v.returncode, 3, v.stdout)
        self.assertIn(b"seat-c", v.stdout)
        # CONTROL: a run with no failure verifies clean
        self.state.reset()
        self.set_std_findings()
        p2 = self.run_c8()
        v2 = subprocess.run([sys.executable, SCRIPT, "verify", p2.out], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual((p2.returncode, v2.returncode), (0, 0))

    # ---- 3. token starvation, then a real retry
    def test_03_finish_reason_length_is_token_starved_and_retry_works(self):
        self.set_std_findings()
        self.state.behaviors["mock/c"] = {"kind": "starve_below", "threshold": 5000, "findings": [SQLI]}
        p = self.run_c8("--max-tokens", "2000")
        self.assertEqual(p.returncode, 3, p.text)
        s = self.summary(p.out)
        self.assertEqual(s["token_starved_seats"], ["seat-c"])
        r = s["seats"]["seat-c"]
        self.assertEqual((r["status"], r["error_class"], r["finish_reason"]), ("failed", "token_starved", "length"))
        self.assertIn("--only seat-c --max-tokens 4000", r["retry_hint"])
        self.assertIn("not broken", r["retry_hint"])
        with open(os.path.join(p.out, "responses", "seat-c.md"), encoding="utf-8") as fh:
            self.assertIn("status: ERROR", fh.read())
        # CONTROL: a retry with a cap that is still too small must STILL fail
        n_before = len(self.state.requests)
        p2 = self.run_c8("--only", "seat-c", "--max-tokens", "3000", out=p.out)
        self.assertEqual(p2.returncode, 3, p2.text)
        self.assertEqual(len(self.state.requests) - n_before, 1)   # only the one seat was re-run
        # the real retry
        p3 = self.run_c8("--only", "seat-c", "--max-tokens", "8000", out=p.out)
        self.assertEqual(p3.returncode, 0, p3.text)
        s3 = self.summary(p.out)
        self.assertEqual(sorted(s3["ok_seats"]), ["seat-a", "seat-b", "seat-c", "seat-d"])
        self.assertEqual(s3["failed_seats"], [])
        self.assertEqual(len(s3["seats"]["seat-c"]["previous_attempts"]), 2)
        spent = sum(x["cost_usd"] for x in s3["seats"].values()) + 0.02 * 2   # two starved attempts at 0.02 each
        self.assertAlmostEqual(s3["total_cost_usd"], spent, places=6)
        self.assertIn("[3/4 HIGH CONFIDENCE]", self.consolidated(p.out))
        # a retry into a changed scope must be refused
        p4 = self.run_c8("--only", "seat-c", out=p.out, scope=["--files", "app.py"])
        self.assertEqual(p4.returncode, 2, p4.text)

    # ---- 4. genuine empty array
    def test_04_genuine_empty_array_with_tokens_participates(self):
        self.set_std_findings()
        self.state.behaviors["mock/b"] = {"kind": "ok", "findings": [], "ctok": 12}
        p = self.run_c8()
        self.assertEqual(p.returncode, 0, p.text)
        s = self.summary(p.out)
        self.assertIn("seat-b", s["ok_seats"])
        self.assertEqual(s["seats"]["seat-b"]["findings_count"], 0)
        self.assertEqual(s["seats"]["seat-b"]["completion_tokens"], 12)
        self.assertIn("Reviewers that participated (M = 4)", self.consolidated(p.out))
        # NEGATIVE CONTROL: the same "[]" with ZERO tokens is what a dead seat looks like and must fail
        self.state.behaviors["mock/b"] = {"kind": "ok", "findings": [], "ctok": 0}
        p2 = self.run_c8()
        self.assertEqual(p2.returncode, 3, p2.text)
        s2 = self.summary(p2.out)
        self.assertEqual(s2["failed_seats"], ["seat-b"])
        self.assertEqual(s2["seats"]["seat-b"]["error_class"], "no_tokens_spent")

    # ---- 5. head truncation
    def test_05_oversized_file_head_truncation(self):
        big = "".join("line_number_%04d = %d\n" % (i, i) for i in range(400))   # about 10 KB
        with open(os.path.join(self.repo, "big.py"), "w", newline="\n") as fh:
            fh.write(big)
        with open(os.path.join(self.repo, "small.py"), "w", newline="\n") as fh:
            fh.write("x = 1\n")
        scope = ["--files", "big.py,small.py"]
        p = self.run_c8("--max-file-bytes", "2000", scope=scope)
        self.assertEqual(p.returncode, 4, p.text)
        self.assertEqual(len(self.state.requests), 0)           # refused before any request
        with open(os.path.join(p.out, "manifest.json"), encoding="utf-8") as fh:
            m = json.load(fh)
        files = dict((f["path"], f) for f in m["files"])
        self.assertTrue(files["big.py"]["truncated"])
        self.assertGreater(files["big.py"]["original_bytes"], 2000)
        self.assertLess(files["big.py"]["included_bytes"], files["big.py"]["original_bytes"])
        self.assertIn("head_truncated", files["big.py"]["reason"])
        self.assertEqual(m["truncated_files"], ["big.py"])
        self.assertFalse(m["coverage_complete"])
        self.assertEqual(m["bundled_count"], m["requested_count"])   # the number that LOOKS like full coverage
        self.assertFalse(files["small.py"]["truncated"])              # CONTROL: only the big one is flagged
        with open(os.path.join(p.out, "bundle.txt"), encoding="utf-8") as bfh:
            self.assertNotIn("line_number_0399", bfh.read())
        # accepted explicitly: runs, but the truncation stays on the record everywhere
        p2 = self.run_c8("--max-file-bytes", "2000", "--allow-omissions", scope=scope)
        self.assertEqual(p2.returncode, 0, p2.text)
        s2 = self.summary(p2.out)
        self.assertFalse(s2["coverage"]["coverage_complete"])
        self.assertEqual(s2["coverage"]["truncated_files"], ["big.py"])
        c = self.consolidated(p2.out)
        self.assertIn("INCOMPLETE COVERAGE", c)
        self.assertIn("big.py", c)
        self.assertIn("CRAZY8 TRUNCATED THIS FILE", self.state.requests[0]["prompt"])
        self.assertIn("COVERAGE WARNING", self.state.requests[0]["prompt"])
        v = subprocess.run([sys.executable, SCRIPT, "verify", p2.out], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(v.returncode, 0)
        self.assertIn(b"incomplete", v.stdout)
        # CONTROL: nothing oversized -> complete coverage and no warning banner
        self.state.reset()
        p3 = self.run_c8(scope=["--files", "small.py"])
        self.assertEqual(p3.returncode, 0, p3.text)
        self.assertTrue(self.summary(p3.out)["coverage"]["coverage_complete"])
        self.assertNotIn("INCOMPLETE COVERAGE", self.consolidated(p3.out))
        # a bundle-cap omission is also refused
        p4 = self.run_c8("--max-bundle-bytes", "300", scope=scope)
        self.assertEqual(p4.returncode, 4, p4.text)

    # ---- 6. missing key
    def test_06_missing_key_refuses(self):
        for label, key in (("unset", None), ("empty", ""), ("blank", "   ")):
            self.state.reset()
            p = self.run_c8(key=key)
            self.assertNotEqual(p.returncode, 0, label)
            self.assertEqual(p.returncode, 2, label)
            self.assertIn("OPENROUTER_API_KEY", p.text)
            self.assertEqual(len(self.state.requests), 0, label)
            self.assertNotIn(self.key, p.text)
            self.assertNotIn("Bearer", p.text)
        # CONTROL: the identical command with a key set does go out to the mock
        p = self.run_c8()
        self.assertEqual(p.returncode, 0, p.text)
        self.assertEqual(len(self.state.requests), 4)

    # ---- 7. key never leaks, even when a server echoes it back (with and without a Bearer prefix)
    def test_07_key_not_leaked_when_server_echoes_it(self):
        for kind in ("echo401", "echo401raw"):
            self.state.reset()
            self.set_std_findings()
            self.state.behaviors["mock/a"] = {"kind": kind}
            p = self.run_c8()
            self.assertEqual(p.returncode, 3, p.text)
            # CONTROL: the mock really did hand the key back in the error body
            self.assertTrue(self.state.offered_secret, kind)
            self.assertIn(self.key, self.state.offered_secret[0], kind)
            self.assertIsNone(tree_contains(p.out, self.key), "key found in an output file: " + kind)
            self.assertNotIn(self.key, p.text, kind)
            s = self.summary(p.out)
            self.assertEqual(s["seats"]["seat-a"]["http_status"], 401)
            self.assertIn("REDACTED", s["seats"]["seat-a"]["error"])

    def test_07b_key_echoed_inside_provider_fields_is_not_written(self):
        # the key comes back inside a finding, the served model name and the finish reason
        self.set_std_findings()
        leak = dict(SQLI, description="rotate " + self.key, evidence="token " + self.key)
        self.state.behaviors["mock/a"] = {"kind": "ok", "findings": [leak], "served_model": "mock/a-" + self.key}
        p = self.run_c8()
        self.assertEqual(p.returncode, 0, p.text)
        # CONTROL: the finding really reached the runner (it is in the consolidated report, redacted)
        self.assertIn("REDACTED", self.consolidated(p.out) + json.dumps(self.summary(p.out)))
        self.assertIsNone(tree_contains(p.out, self.key), "provider-controlled key found in an output file")
        self.assertNotIn(self.key, p.text)
        # the key inside the finish reason: that seat now fails (not a normal stop), and the key is still not written
        self.state.behaviors["mock/a"] = {"kind": "ok", "findings": [SQLI], "finish_reason": "stop-" + self.key}
        p2 = self.run_c8()
        self.assertEqual(p2.returncode, 3, p2.text)
        self.assertIn("REDACTED", json.dumps(self.summary(p2.out)))   # CONTROL: the value really arrived
        self.assertIsNone(tree_contains(p2.out, self.key), "key in finish_reason found in an output file")
        self.assertNotIn(self.key, p2.text)

    def test_07c_malformed_reply_fails_one_seat_not_the_run(self):
        self.set_std_findings()
        self.state.behaviors["mock/a"] = {"kind": "weird_shape"}
        p = self.run_c8()
        self.assertEqual(p.returncode, 3, p.text)
        s = self.summary(p.out)                               # a summary exists: the run did not crash
        self.assertIn("seat-a", s["failed_seats"])
        self.assertEqual(sorted(s["ok_seats"]), ["seat-b", "seat-c", "seat-d"])   # the other seats still counted

    def test_07d_file_over_the_read_cap_is_truncated_and_recorded(self):
        big = os.path.join(self.repo, "big.txt")
        with open(big, "w") as fh:
            fh.write(("x" * 99 + "\n") * 45000)               # about 4.5 MiB, over the 4 MiB read cap
        p = self.run_c8(scope=["--files", "big.txt"])
        self.assertEqual(p.returncode, 4, p.text)
        manifest_path = os.path.join(p.out, "manifest.json")
        with open(manifest_path, "r", encoding="utf-8") as fh:
            man = json.load(fh)
        f = [x for x in man["files"] if x["path"] == "big.txt"][0]
        self.assertTrue(f["truncated"])
        self.assertIn("only the first", f["reason"])
        # CONTROL: a small file in the same run is not flagged
        p2 = self.run_c8(scope=["--files", "app.py"])
        self.assertEqual(p2.returncode, 0, p2.text)

    # ---- 8. budget
    def test_08_budget_too_small_refuses_before_any_request(self):
        p = self.run_c8(budget="0.0001")
        self.assertEqual(p.returncode, 5, p.text)
        self.assertEqual(len(self.state.requests), 0)            # THE point: zero requests reached the server
        self.assertIn("refusing to launch", p.text)
        self.assertIn("projected WORST-CASE", p.text)
        self.assertFalse(os.path.exists(os.path.join(p.out, "responses", "_summary.json")))
        # CONTROL: same everything with enough budget DOES send
        p2 = self.run_c8(budget="5")
        self.assertEqual(p2.returncode, 0, p2.text)
        self.assertEqual(len(self.state.requests), 4)

    def test_09_budget_is_required_and_must_be_positive(self):
        n = 0
        for b in (None, "0", "-1", "nan", "abc"):
            p = self.run_c8(budget=b)
            self.assertNotEqual(p.returncode, 0, b)
            n += len(self.state.requests)
        self.assertEqual(n, 0)
        p = self.run_c8(budget="1")                     # CONTROL: a valid budget works
        self.assertEqual(p.returncode, 0, p.text)

    # ---- 10. secret pre-check
    def test_10_secret_precheck_blocks_send(self):
        fake = "A1b2" * 8
        with open(os.path.join(self.repo, "cfg.py"), "w", newline="\n") as fh:
            fh.write('api_key = "%s"\n' % fake)
        with open(os.path.join(self.repo, "ok.py"), "w", newline="\n") as fh:
            fh.write("value = 3\n")
        p = self.run_c8(scope=["--files", "cfg.py,ok.py"])
        self.assertEqual(p.returncode, 2, p.text)
        self.assertEqual(len(self.state.requests), 0)
        self.assertIn("quoted-secret-assignment", p.text)
        self.assertNotIn(fake, p.text)                      # names the file and kind, never the value
        p_ok = self.run_c8(scope=["--files", "ok.py"])      # CONTROL: clean file passes
        self.assertEqual(p_ok.returncode, 0, p_ok.text)
        p_force = self.run_c8("--allow-secrets", scope=["--files", "cfg.py"])
        self.assertEqual(p_force.returncode, 0, p_force.text)

    # ---- 11. unparseable body
    def test_11_unparseable_output_fails_seat(self):
        self.set_std_findings()
        self.state.behaviors["mock/d"] = {"kind": "garbage"}
        p = self.run_c8()
        self.assertEqual(p.returncode, 3, p.text)
        s = self.summary(p.out)
        self.assertEqual(s["failed_seats"], ["seat-d"])
        self.assertEqual(s["seats"]["seat-d"]["error_class"], "unparseable")
        self.assertGreater(s["seats"]["seat-d"]["completion_tokens"], 0)   # tokens burned, still not a review

    # ---- 12. dry run
    def test_12_dry_run_sends_nothing(self):
        p = self.run_c8("--dry-run")
        self.assertEqual(p.returncode, 0, p.text)
        self.assertEqual(len(self.state.requests), 0)
        self.assertIn("dry run", p.text)
        self.assertFalse(os.path.exists(os.path.join(p.out, "responses", "_summary.json")))
        self.assertTrue(os.path.isfile(os.path.join(p.out, "bundle.txt")))

    # ---- 13. never write into the reviewed repo
    def test_13_out_inside_repo_refused(self):
        inside = os.path.join(self.repo, "reports")
        p = self.run_c8(out=inside)
        self.assertEqual(p.returncode, 2, p.text)
        self.assertFalse(os.path.exists(inside))
        self.assertEqual(len(self.state.requests), 0)
        p2 = self.run_c8("--allow-out-in-repo", out=inside)       # CONTROL: explicit override works
        self.assertEqual(p2.returncode, 0, p2.text)
        self.assertTrue(os.path.isdir(inside))

    # ---- 14. units
    def test_14_parse_and_cluster_units(self):
        self.assertEqual(crazy8.parse_findings("[]"), [])
        self.assertEqual(len(crazy8.parse_findings("```json\n[{\"file\": \"a\"}]\n```")), 1)
        self.assertEqual(len(crazy8.parse_findings("Here you go: [{\"file\": \"a\"}] hope it helps")), 1)
        self.assertEqual(len(crazy8.parse_findings("{\"findings\": [{\"file\": \"a\"}]}")), 1)
        for bad in ("", "no json here", "{\"a\": 1}", "[1, 2]"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                crazy8.parse_findings(bad)           # CONTROL: bad input really is rejected
        known = {"a.py"}
        mk = lambda who, line, cat="SQL Injection", f="a.py": crazy8.normalise_finding(
            {"file": f, "line": line, "category": cat, "severity": "high"}, who, known)
        near = crazy8.cluster_findings([mk("x", 10), mk("y", 12)], 2)
        self.assertEqual((len(near), near[0]["n"]), (1, 2))
        far = crazy8.cluster_findings([mk("x", 10), mk("y", 13)], 2)
        self.assertEqual(len(far), 2)                # CONTROL: too far apart stays separate
        chain = crazy8.cluster_findings([mk("x", 10), mk("y", 12), mk("z", 14)], 2)
        self.assertEqual((len(chain), chain[0]["n"]), (1, 3))   # 10-12-14 each within 2 of the last: one corroborated finding
        gap = crazy8.cluster_findings([mk("x", 10), mk("y", 12), mk("z", 15)], 2)
        self.assertEqual(len(gap), 2)                # CONTROL: a real gap still splits
        self.assertEqual(len(crazy8.cluster_findings([mk("x", 10), mk("y", 10, cat="xss")], 2)), 2)
        self.assertEqual(len(crazy8.cluster_findings([mk("x", 10), mk("x", 10)], 2)[0]["reviewers"]), 1)
        self.assertFalse(mk("x", 1, f="ghost.py")["file_in_bundle"])
        # redaction removes a token it was never told about (the Bearer shape), and leaves ordinary text alone
        self.assertNotIn("abc.DEF-123", crazy8.redact("Authorization: Bearer abc.DEF-123 rejected"))
        self.assertEqual(crazy8.redact("plain text, no secrets"), "plain text, no secrets")   # CONTROL
        self.assertEqual(crazy8.verdict_label(1, 4), "FLAG")
        self.assertEqual(crazy8.verdict_label(3, 4), "HIGH CONFIDENCE")

    # ---- 15. a seat billed although marked free
    def test_15_free_seat_that_was_billed_is_flagged(self):
        seats = [("seat-a", "vendor-1", "a", True)] + STD_SEATS[1:]
        write_models(self.models, seats)
        self.state.behaviors = {"mock/a": {"kind": "ok", "findings": [], "cost": 0.02}}
        p = self.run_c8()
        self.assertEqual(p.returncode, 0, p.text)
        s = self.summary(p.out)
        self.assertTrue(any("seat-a" in w and "free" in w for w in s["warnings"]), s["warnings"])
        # CONTROL: genuinely free (cost 0) -> no such warning
        self.state.reset()
        self.state.behaviors = {"mock/a": {"kind": "ok", "findings": [], "cost": 0.0}}
        p2 = self.run_c8()
        self.assertFalse(any("marked free" in w for w in self.summary(p2.out)["warnings"]))

    # ---- 16. --expect proves the change was sent
    def test_16_expect_symbol(self):
        p = self.run_c8("--expect", "get_user")
        self.assertEqual(p.returncode, 0, p.text)
        self.state.reset()
        p2 = self.run_c8("--expect", "get_user", "--expect", "NoSuchSymbolAnywhere")      # CONTROL
        self.assertEqual(p2.returncode, 4, p2.text)
        self.assertIn("ABSENT", p2.text)
        self.assertEqual(len(self.state.requests), 0)

    # ---- 17. another reviewer (your own agent) joins the agreement count
    def test_17_extra_reviewer_counts_in_agreement(self):
        self.set_std_findings()
        extra = os.path.join(self.tmp, "mine.json")
        with open(extra, "w") as fh:
            json.dump([SQLI], fh)
        p = self.run_c8("--extra-findings", "my-agent=" + extra)
        self.assertEqual(p.returncode, 0, p.text)
        c = self.consolidated(p.out)
        self.assertIn("[4/5 HIGH CONFIDENCE] sql-injection", c)
        self.assertIn("my-agent", c)
        p2 = self.run_c8("--extra-findings", "my-agent=" + os.path.join(self.tmp, "nope.json"))   # CONTROL
        self.assertEqual(p2.returncode, 2, p2.text)

    # ---- 18. fewer than four vendors is refused unless you say so
    def test_18_vendor_diversity_enforced(self):
        write_models(self.models, [("seat-a", "same", "a", False), ("seat-b", "same", "b", False),
                                   ("seat-c", "other", "c", False), ("seat-d", "other", "d", False)])
        p = self.run_c8()
        self.assertEqual(p.returncode, 2, p.text)
        self.assertEqual(len(self.state.requests), 0)
        p2 = self.run_c8("--min-vendors", "2")
        self.assertEqual(p2.returncode, 0, p2.text)
        self.assertEqual(len(self.state.requests), 4)

    # ---- 19. a binary-only or empty scope must not produce a fake clean review
    def test_19_empty_scope_refused(self):
        with open(os.path.join(self.repo, "blob.bin"), "wb") as fh:
            fh.write(b"\x00\x01\x02\x03")
        p = self.run_c8(scope=["--files", "blob.bin"])
        self.assertEqual(p.returncode, 2, p.text)
        self.assertIn("nothing to review", p.text)
        self.assertEqual(len(self.state.requests), 0)

    def test_19d_budget_counts_retries_and_the_earlier_runs_spend(self):
        # one seat of the standard panel costs a known amount; with 0 retries a tight budget passes
        p0 = self.run_c8("--dry-run", budget="5")
        self.assertEqual(p0.returncode, 0, p0.text)
        m = re.search(r"projected WORST-CASE cost \$([0-9.]+)", p0.text)
        base = float(m.group(1))
        tight = "%.6f" % (base * 1.5)
        # CONTROL: that budget is enough with no retries
        self.assertEqual(self.run_c8("--dry-run", budget=tight).returncode, 0)
        # with 2 retries the worst case triples, so the same budget is refused before any request
        p2 = self.run_c8("--dry-run", "--retries", "2", budget=tight)
        self.assertEqual(p2.returncode, 5, p2.text)
        self.assertEqual(len(self.state.requests), 0)
        # a --only re-run counts what the first run already spent
        self.set_std_findings()
        first = self.run_c8(budget="5")
        self.assertEqual(first.returncode, 0, first.text)
        spent = self.summary(first.out)["total_cost_usd"]
        self.assertGreater(spent, 0)
        before = len(self.state.requests)
        p3 = self.run_c8("--only", "seat-a", budget="%.6f" % (spent / 2), out=first.out)
        self.assertEqual(p3.returncode, 5, p3.text)
        self.assertEqual(len(self.state.requests), before)       # refused before anything was sent

    def test_19e_reconcile_never_drops_an_earlier_extra_reviewer(self):
        self.set_std_findings()
        first = self.run_c8()
        self.assertEqual(first.returncode, 0, first.text)
        f1 = os.path.join(self.tmp, "one.json")
        f2 = os.path.join(self.tmp, "two.json")
        with open(f1, "w") as fh:
            json.dump([SQLI], fh)
        with open(f2, "w") as fh:
            json.dump([dict(SQLI, line=3)], fh)
        for extra in ("agent=" + f1, "subrev=" + f2):
            p = subprocess.run([sys.executable, SCRIPT, "reconcile", first.out, "--extra-findings", extra],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(sorted(self.summary(first.out)["extra_reviewers"]), ["agent", "subrev"])   # both survive the 2nd reconcile
        # a --only retry keeps them too
        self.state.behaviors["mock/a"] = {"kind": "ok", "findings": [SQLI]}
        p = self.run_c8("--only", "seat-a", out=first.out)
        self.assertEqual(p.returncode, 0, p.text)
        self.assertEqual(sorted(self.summary(first.out)["extra_reviewers"]), ["agent", "subrev"])
        # CONTROL: deleting a saved file makes the tool refuse instead of silently dropping the reviewer
        os.remove(os.path.join(first.out, "responses", "agent.extra.findings.json"))
        p = subprocess.run([sys.executable, SCRIPT, "reconcile", first.out], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(p.returncode, 2)
        self.assertIn(b"refusing to continue", p.stdout + p.stderr)

    def test_19f_non_stop_finish_reason_is_a_failed_seat_and_verify_rejects_it(self):
        self.set_std_findings()
        self.state.behaviors["mock/a"] = {"kind": "ok", "findings": [SQLI], "finish_reason": "content_filter"}
        p = self.run_c8()
        self.assertEqual(p.returncode, 3, p.text)
        s = self.summary(p.out)
        self.assertEqual(s["seats"]["seat-a"]["error_class"], "incomplete_finish")
        self.assertIn("seat-a", s["failed_seats"])
        # verify catches the same thing even if a summary were edited to claim ok
        self.state.behaviors["mock/a"] = {"kind": "ok", "findings": [SQLI]}
        good = self.run_c8()
        self.assertEqual(good.returncode, 0, good.text)
        sp = os.path.join(good.out, "responses", "_summary.json")
        with open(sp, "r", encoding="utf-8") as fh:
            sm = json.load(fh)
        sm["seats"]["seat-a"]["finish_reason"] = "content_filter"
        with open(sp, "w", encoding="utf-8") as fh:
            json.dump(sm, fh)
        v = subprocess.run([sys.executable, SCRIPT, "verify", good.out], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(v.returncode, 3, v.stdout)
        self.assertIn(b"not a normal stop", v.stdout)

    def test_19g_oversized_reply_and_oversized_fields_are_bounded(self):
        self.set_std_findings()
        self.state.behaviors["mock/a"] = {"kind": "huge"}
        p = self.run_c8()
        self.assertEqual(p.returncode, 3, p.text)
        self.assertIn("rejected before parsing", json.dumps(self.summary(p.out)["seats"]["seat-a"]))
        self.assertEqual(sorted(self.summary(p.out)["ok_seats"]), ["seat-b", "seat-c", "seat-d"])
        f = crazy8.normalise_finding({"file": "f" * 5000, "category": "c" * 5000, "description": "d"}, "x", set())
        self.assertLessEqual(len(f["file"]), 300)
        self.assertLessEqual(len(f["category"]), 80)
        self.assertEqual(len(crazy8.normalise_finding({"file": "a.py", "category": "xss"}, "x", set())["category"]), 3)   # CONTROL

    def models_with_extra(self, extra):
        path = os.path.join(self.tmp, "extra-models.json")
        write_models(path, STD_SEATS)
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        data["seats"][0]["extra"] = extra
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        return path

    def test_19i_missing_finish_reason_is_not_a_completed_review(self):
        self.set_std_findings()
        self.state.behaviors["mock/a"] = {"kind": "ok", "findings": [SQLI], "finish_reason": None}
        p = self.run_c8()
        self.assertEqual(p.returncode, 3, p.text)
        self.assertEqual(self.summary(p.out)["seats"]["seat-a"]["error_class"], "incomplete_finish")

    def test_19j_request_body_is_openrouter_only_for_usage_and_extra_is_allowlisted(self):
        seat = {"model": "m/x", "extra": {"reasoning": {"effort": "high"}, "seed": 7}}
        body = crazy8.build_request_body(seat, "hi", 100, "https://openrouter.ai/api/v1")
        self.assertEqual(body["usage"], {"include": True})
        self.assertEqual(body["seed"], 7)
        other = crazy8.build_request_body(seat, "hi", 100, "https://api.example.com/v1")
        self.assertNotIn("usage", other)                           # a standard endpoint is not sent the OpenRouter field
        self.assertEqual(other["max_tokens"], 100)
        self.assertNotIn("usage", crazy8.build_request_body(seat, "hi", 100, "https://notopenrouter.ai.evil.example/v1"))   # look-alike host
        # a seat may not smuggle in billing or routing fields: the models file is refused before anything is sent
        for bad in ({"n": 8}, {"max_completion_tokens": 999999}, {"models": ["a", "b"]}, {"route": "fallback"}, {"provider": {"order": ["x"]}}):
            models = self.models_with_extra(bad)
            p = self.run_c8(models=models)
            self.assertEqual(p.returncode, 2, (bad, p.text))
            self.assertIn("not allowed", p.text)
        self.assertEqual(len(self.state.requests), 0)
        # CONTROL: an allowed field is accepted
        self.assertEqual(self.run_c8(models=self.models_with_extra({"seed": 1})).returncode, 0)

    def test_19k_nan_line_fails_one_seat_not_the_run_and_numbers_are_bounded(self):
        self.set_std_findings()
        self.state.behaviors["mock/a"] = {"kind": "raw", "raw": '[{"file": "app.py", "line": NaN, "category": "x"}]'}
        p = self.run_c8()
        self.assertEqual(p.returncode, 3, p.text)
        s = self.summary(p.out)                                   # the summary exists: the run did not abort
        self.assertEqual(s["seats"]["seat-a"]["error_class"], "unparseable")
        self.assertEqual(sorted(s["ok_seats"]), ["seat-b", "seat-c", "seat-d"])
        self.assertIsNone(crazy8.norm_line(float("inf")))
        self.assertIsNone(crazy8.norm_line(1e400))
        self.assertIsNone(crazy8.norm_line(10 ** 12))
        self.assertEqual(crazy8.norm_line(12), 12)                # CONTROL: an ordinary line still parses
        self.assertEqual(crazy8.norm_line("34: foo"), 34)

    def test_19l_model_text_cannot_inject_report_markup(self):
        self.set_std_findings()
        evil = dict(SQLI, file="app.py\n# FAKE HEADING", category="x`\n## injected <b>bold</b>",
                    description="line1\n- fake bullet `code` <script>", fix="a|b\nc")
        self.state.behaviors["mock/a"] = {"kind": "ok", "findings": [evil]}
        p = self.run_c8()
        self.assertEqual(p.returncode, 0, p.text)
        md = self.consolidated(p.out)
        self.assertNotIn("\n# FAKE HEADING", md)
        self.assertNotIn("\n## injected", md)
        self.assertNotIn("<script>", md)
        self.assertIn("injected", md)                              # CONTROL: the text itself is still reported, just neutralised
        self.assertEqual(crazy8.inline("a`b\nc", 10), "a'b c")

    def test_19m_tree_read_stops_at_the_bundle_cap(self):
        tree = os.path.join(self.repo, "big")
        os.makedirs(tree)
        for i in range(6):
            with open(os.path.join(tree, "f%d.txt" % i), "w") as fh:
                fh.write(("y" * 99 + "\n") * 3000)                 # about 300 KB each
        p = self.run_c8("--max-bundle-bytes", "400000", scope=["--full-tree", "big"])
        self.assertEqual(p.returncode, 4, p.text)                  # omissions are refused without --allow-omissions
        with open(os.path.join(p.out, "manifest.json"), "r", encoding="utf-8") as fh:
            man = json.load(fh)
        unread = [f for f in man["files"] if "not read" in f["reason"]]
        self.assertGreaterEqual(len(unread), 3)                    # later files were never even opened
        self.assertTrue(any(f["included_bytes"] > 0 for f in man["files"]))     # CONTROL: the first files were bundled
        self.assertEqual(len(self.state.requests), 0)

    def test_19n_file_content_that_looks_like_a_diff_header_does_not_split_a_chunk(self):
        # every content line of a unified diff starts with +, - or a space, so a line of file text that reads
        # "diff --git a/x b/x" can never sit at column 0 and cannot create a phantom file
        with open(os.path.join(self.repo, "fixture.txt"), "w", newline="\n") as fh:
            fh.write("diff --git a/ghost.py b/ghost.py\n--- a/ghost.py\n+++ b/ghost.py\n@@ -1 +1 @@\n-x\n+y\n")
        sh_git(self.repo, "add", "fixture.txt")
        sh_git(self.repo, "commit", "-m", "add a fixture that looks like a diff")
        p = self.run_c8("--dry-run")
        self.assertEqual(p.returncode, 0, p.text)
        with open(os.path.join(p.out, "manifest.json"), "r", encoding="utf-8") as fh:
            man = json.load(fh)
        self.assertEqual(sorted(f["path"] for f in man["files"]), ["fixture.txt"])      # one real file, no "ghost.py"
        # CONTROL: a genuinely changed second file IS listed as its own entry
        with open(os.path.join(self.repo, "app.py"), "a", newline="\n") as fh:
            fh.write("# touched\n")
        sh_git(self.repo, "add", "app.py")
        sh_git(self.repo, "commit", "-m", "touch app")
        p2 = self.run_c8("--dry-run", "--diff", "HEAD~2..HEAD")
        self.assertEqual(p2.returncode, 0, p2.text)
        with open(os.path.join(p2.out, "manifest.json"), "r", encoding="utf-8") as fh:
            man2 = json.load(fh)
        self.assertEqual(sorted(f["path"] for f in man2["files"]), ["app.py", "fixture.txt"])

    def test_19o_git_never_sees_the_api_key_and_the_diff_read_is_bounded(self):
        old = os.environ.get(crazy8.KEY_ENV)
        os.environ[crazy8.KEY_ENV] = "canary-" + uuid.uuid4().hex
        try:
            self.assertNotIn(crazy8.KEY_ENV, crazy8.git_env())          # the child environment has no key
            self.assertIn(crazy8.KEY_ENV, os.environ)                   # CONTROL: the process itself does
        finally:
            if old is None:
                os.environ.pop(crazy8.KEY_ENV, None)
            else:
                os.environ[crazy8.KEY_ENV] = old
        cmd = crazy8.diff_command("/r", "a..b", 3)
        self.assertIn("--no-textconv", cmd)
        self.assertIn("--no-ext-diff", cmd)
        self.assertIn("core.fsmonitor=false", cmd)      # a hostile .git/config must not run a program through git
        # a diff bigger than the cap stops being read and the run exits 4 with nothing sent
        with open(os.path.join(self.repo, "huge.txt"), "w", newline="\n") as fh:
            fh.write(("z" * 99 + "\n") * 20000)                          # about 2 MB, over the default read cap of 4 x 400000 bytes
        sh_git(self.repo, "add", "huge.txt")
        sh_git(self.repo, "commit", "-m", "add a huge file")
        p = self.run_c8("--diff", "HEAD~1..HEAD")
        self.assertEqual(p.returncode, 4, p.text)
        self.assertIn("the diff is larger than", p.text)
        self.assertEqual(len(self.state.requests), 0)
        # CONTROL: raising the bundle cap raises the read cap, and the same diff is then read (and sent)
        p2 = self.run_c8("--diff", "HEAD~1..HEAD", "--max-bundle-bytes", "4000000", "--max-file-bytes", "4000000")
        self.assertEqual(p2.returncode, 0, p2.text)

    def test_19p_redirects_are_not_followed_and_terminal_escapes_are_stripped(self):
        sink_state = MockState()
        sink = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(sink_state))
        threading.Thread(target=sink.serve_forever, daemon=True).start()
        try:
            self.set_std_findings()
            to = "http://127.0.0.1:%d/api/v1/chat/completions" % sink.server_address[1]
            self.state.behaviors["mock/a"] = {"kind": "redirect", "to": to}
            p = self.run_c8()
            self.assertEqual(p.returncode, 3, p.text)
            self.assertEqual(sink_state.requests, [])                      # the redirect target never saw a request, so never the key
            self.assertEqual(self.summary(p.out)["seats"]["seat-a"]["http_status"], 302)
            # CONTROL: the same redirect target is reachable and answers when called directly
            probe = crazy8.http_call("http://127.0.0.1:%d/api/v1" % sink.server_address[1], "k", {"model": "mock/b"}, 10)
            self.assertEqual(probe["http_status"], 200)
            self.assertEqual(len(sink_state.requests), 1)
        finally:
            sink.shutdown()
            sink.server_close()
        esc = "\x1b[31mred\x1b[0m \x07bell"
        self.assertNotIn("\x1b", crazy8.redact(esc))
        self.assertNotIn("\x07", crazy8.redact(esc))
        self.assertEqual(crazy8.redact("keep\nnewlines\tand tabs"), "keep\nnewlines\tand tabs")   # CONTROL: ordinary whitespace stays

    def test_19h_non_positive_caps_refused(self):
        for flag in ("--max-file-bytes", "--max-bundle-bytes"):
            for val in ("-5", "0"):
                p = self.run_c8(flag, val)
                self.assertEqual(p.returncode, 2, (flag, val, p.text))
                self.assertIn("must be positive", p.text)
        self.assertEqual(len(self.state.requests), 0)

    def test_19b_all_files_omitted_never_reaches_the_reviewers(self):
        p = self.run_c8("--max-bundle-bytes", "10", "--allow-omissions")
        self.assertEqual(p.returncode, 4, p.text)
        self.assertIn("nothing was bundled", p.text)
        self.assertEqual(len(self.state.requests), 0)           # nothing was sent
        # CONTROL: with a sane bundle cap the same command sends
        p2 = self.run_c8()
        self.assertEqual(p2.returncode, 0, p2.text)
        self.assertEqual(len(self.state.requests), 4)

    def test_19c_full_tree_outside_repo_refused(self):
        outside = tempfile.mkdtemp(prefix="c8outside-")
        try:
            with open(os.path.join(outside, "other.py"), "w") as fh:
                fh.write("print('not part of the reviewed project')\n")
            p = self.run_c8(scope=["--full-tree", outside])
            self.assertEqual(p.returncode, 2, p.text)
            self.assertIn("outside --repo", p.text)
            self.assertEqual(len(self.state.requests), 0)
            p2 = self.run_c8("--allow-tree-outside-repo", scope=["--full-tree", outside])   # CONTROL: the override works
            self.assertEqual(p2.returncode, 0, p2.text)
            p3 = self.run_c8(scope=["--full-tree", "."])                                      # CONTROL: inside the repo is fine
            self.assertEqual(p3.returncode, 0, p3.text)
        finally:
            shutil.rmtree(outside, ignore_errors=True)

    # ---- 20. reconcile merges another reviewer later, with zero API calls
    def test_20_reconcile_adds_reviewer_without_api_calls(self):
        self.set_std_findings()
        p = self.run_c8()
        self.assertEqual(p.returncode, 0, p.text)
        self.assertIn("[3/4 HIGH CONFIDENCE]", self.consolidated(p.out))
        n = len(self.state.requests)
        extra = os.path.join(self.tmp, "mine.json")
        with open(extra, "w") as fh:
            json.dump([SQLI, dict(LONELY, line=9)], fh)
        r = subprocess.run([sys.executable, SCRIPT, "reconcile", p.out, "--extra-findings", "my-agent=" + extra],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.state.requests), n)                       # nothing was sent
        c = self.consolidated(p.out)
        self.assertIn("[4/5 HIGH CONFIDENCE] sql-injection", c)
        self.assertIn("[2/5 CORROBORATED] hardcoded-timeout", c)            # the lone finding gained a second voice
        self.assertEqual(self.summary(p.out)["extra_reviewers"], ["my-agent"])
        # CONTROL: reconcile on a directory that is not a run fails
        r2 = subprocess.run([sys.executable, SCRIPT, "reconcile", self.tmp], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(r2.returncode, 2)


    # ---- 21-26. each seat on its vendor's own key, OpenRouter as that seat's fallback
    def models_with_direct(self, seat_index=0, **direct):
        path = os.path.join(self.tmp, "direct-models.json")
        write_models(path, STD_SEATS)
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        d = {"base_url": self.vbase, "key_env": "MOCKA_API_KEY", "model": "vendor-a-model"}
        d.update(direct)
        data["seats"][seat_index]["direct"] = d
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        return path

    def test_21_direct_route_is_used_when_its_key_is_set(self):
        self.set_std_findings()
        self.vstate.behaviors["vendor-a-model"] = {"kind": "ok", "findings": [SQLI]}
        models = self.models_with_direct(token_param="max_completion_tokens", omit_temperature=True)
        p = self.run_c8(models=models, env_extra={"MOCKA_API_KEY": self.dkey}, custom=True)
        self.assertEqual(p.returncode, 0, p.text)
        # seat-a went to the vendor, with the vendor's key and the vendor's model id; OpenRouter never saw it
        self.assertEqual([r["model"] for r in self.vstate.requests], ["vendor-a-model"])
        self.assertEqual(self.vstate.requests[0]["auth"], "Bearer " + self.dkey)
        self.assertEqual(sorted(r["model"] for r in self.state.requests), ["mock/b", "mock/c", "mock/d"])
        self.assertTrue(all(r["auth"] == "Bearer " + self.key for r in self.state.requests))
        # the vendor's token field and temperature rule were honoured
        fields = self.vstate.requests[0]["fields"]
        self.assertIn("max_completion_tokens", fields)
        self.assertNotIn("max_tokens", fields)
        self.assertNotIn("temperature", fields)
        self.assertNotIn("usage", fields)                     # OpenRouter's cost field is not sent to a vendor
        s = self.summary(p.out)
        self.assertEqual(s["seats"]["seat-a"]["route"], "direct")
        self.assertEqual(s["seats"]["seat-a"]["model"], "vendor-a-model")
        self.assertFalse(s["seats"]["seat-a"]["fell_back"])
        self.assertEqual(s["fallback_seats"], [])
        self.assertIn("[3/4 HIGH CONFIDENCE] sql-injection", self.consolidated(p.out))
        # CONTROL: the OpenRouter seats keep their own request shape
        self.assertIn("max_tokens", self.state.requests[0]["fields"])
        self.assertIn("temperature", self.state.requests[0]["fields"])

    def test_22_failed_direct_call_falls_back_to_openrouter(self):
        cases = (("http 500", {"kind": "http", "status": 500}, "http_error"),
                 ("empty answer", {"kind": "raw", "raw": ""}, "empty_answer"),
                 ("401", {"kind": "http", "status": 401}, "http_error"))
        for label, behaviour, cls in cases:
            self.state.reset()
            self.vstate.reset()
            self.set_std_findings()
            self.vstate.behaviors["vendor-a-model"] = behaviour
            p = self.run_c8(models=self.models_with_direct(), env_extra={"MOCKA_API_KEY": self.dkey}, custom=True)
            self.assertEqual(p.returncode, 0, (label, p.text))
            self.assertEqual(len(self.vstate.requests), 1, label)                       # the direct call was made
            self.assertIn("mock/a", [r["model"] for r in self.state.requests], label)   # then OpenRouter answered
            r = self.summary(p.out)["seats"]["seat-a"]
            self.assertEqual((r["status"], r["route"], r["fell_back"]), ("ok", "openrouter", True), label)
            self.assertEqual([(a["route"], a["error_class"]) for a in r["route_attempts"]],
                             [("direct", cls), ("openrouter", None)], label)
        # the empty direct answer was billed: its cost stays in the seat's total
        self.state.reset()
        self.vstate.reset()
        self.set_std_findings()
        self.vstate.behaviors["vendor-a-model"] = {"kind": "raw", "raw": ""}
        p = self.run_c8(models=self.models_with_direct(), env_extra={"MOCKA_API_KEY": self.dkey}, custom=True)
        r = self.summary(p.out)["seats"]["seat-a"]
        self.assertAlmostEqual(r["cost_usd"], 0.01 + 0.01, places=6)
        # a network failure (nothing listening) also falls back
        self.state.reset()
        self.set_std_findings()
        p = self.run_c8(models=self.models_with_direct(base_url="http://127.0.0.1:%d/v1" % socket_free_port()),
                        env_extra={"MOCKA_API_KEY": self.dkey}, custom=True)
        self.assertEqual(p.returncode, 0, p.text)
        r = self.summary(p.out)["seats"]["seat-a"]
        self.assertEqual((r["route"], r["route_attempts"][0]["error_class"]), ("openrouter", "network_error"))
        # CONTROL: without OPENROUTER_API_KEY there is no fallback: the seat fails and says why
        self.state.reset()
        self.vstate.reset()
        self.vstate.behaviors["vendor-a-model"] = {"kind": "http", "status": 500}
        models = self.models_with_direct()
        with open(models, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        for i, seat in enumerate(data["seats"]):   # every seat direct, so the run can start with no OpenRouter key
            seat["direct"] = {"base_url": self.vbase, "key_env": "MOCKA_API_KEY", "model": "vendor-%d" % i}
        data["seats"][0]["direct"]["model"] = "vendor-a-model"
        with open(models, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        p2 = self.run_c8(models=models, key=None, env_extra={"MOCKA_API_KEY": self.dkey}, custom=True)
        self.assertEqual(p2.returncode, 3, p2.text)
        self.assertEqual(self.state.requests, [])
        r2 = self.summary(p2.out)["seats"]["seat-a"]
        self.assertEqual((r2["status"], r2["route"], r2["fell_back"]), ("failed", "direct", False))
        self.assertIn("no fallback: OPENROUTER_API_KEY is not set", r2["error"])
        # CONTROL: a token-starved direct seat is NOT re-sent through OpenRouter (the fix is a bigger cap)
        self.state.reset()
        self.vstate.reset()
        self.set_std_findings()
        self.vstate.behaviors["vendor-a-model"] = {"kind": "length"}
        p3 = self.run_c8(models=self.models_with_direct(), env_extra={"MOCKA_API_KEY": self.dkey}, custom=True)
        self.assertEqual(p3.returncode, 3, p3.text)
        self.assertNotIn("mock/a", [r["model"] for r in self.state.requests])
        self.assertEqual(self.summary(p3.out)["seats"]["seat-a"]["error_class"], "token_starved")

    def test_23_the_route_that_answered_is_reported_everywhere(self):
        self.set_std_findings()
        self.vstate.behaviors["vendor-a-model"] = {"kind": "http", "status": 503}
        p = self.run_c8(models=self.models_with_direct(), env_extra={"MOCKA_API_KEY": self.dkey}, custom=True)
        self.assertEqual(p.returncode, 0, p.text)
        s = self.summary(p.out)
        self.assertEqual(s["fallback_seats"], ["seat-a"])
        self.assertEqual(s["routes"], {"seat-a": "openrouter", "seat-b": "openrouter",
                                       "seat-c": "openrouter", "seat-d": "openrouter"})
        self.assertTrue(any(w.startswith("seat seat-a: direct route") and "HTTP 503" in w and "answered via openrouter" in w for w in s["warnings"]), s["warnings"])
        c = self.consolidated(p.out)
        self.assertIn("seat-a via openrouter", c)
        self.assertIn("AFTER DIRECT FAILED", c)
        self.assertIn("AFTER FALLBACK", p.text)
        with open(os.path.join(p.out, "responses", "seat-a.md"), encoding="utf-8") as fh:
            header = fh.read()
        self.assertIn("route: openrouter", header)
        self.assertIn("routes_tried: direct@127.0.0.1=http_error, openrouter@127.0.0.1=ok", header)
        v = subprocess.run([sys.executable, SCRIPT, "verify", p.out], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(v.returncode, 0, v.stdout)
        self.assertIn(b"seat seat-a: direct route", v.stdout)          # verify shows the fallback too
        # CONTROL: a run where the direct call works reports no fallback anywhere
        self.state.reset()
        self.vstate.reset()
        self.set_std_findings()
        p2 = self.run_c8(models=self.models_with_direct(), env_extra={"MOCKA_API_KEY": self.dkey}, custom=True)
        self.assertEqual(p2.returncode, 0, p2.text)
        s2 = self.summary(p2.out)
        self.assertEqual((s2["fallback_seats"], s2["routes"]["seat-a"]), ([], "direct"))
        self.assertNotIn("AFTER DIRECT FAILED", self.consolidated(p2.out))
        self.assertIn("seat-a via direct", self.consolidated(p2.out))

    def test_24_seat_without_its_direct_key_uses_openrouter(self):
        self.set_std_findings()
        models = self.models_with_direct()
        p = self.run_c8(models=models, custom=True)                                    # MOCKA_API_KEY not set
        self.assertEqual(p.returncode, 0, p.text)
        self.assertEqual(self.vstate.requests, [])
        self.assertEqual(sorted(r["model"] for r in self.state.requests), ["mock/a", "mock/b", "mock/c", "mock/d"])
        r = self.summary(p.out)["seats"]["seat-a"]
        self.assertEqual((r["route"], r["fell_back"], r["model"]), ("openrouter", False, "mock/a"))
        # --openrouter-only ignores a direct key that IS set
        self.state.reset()
        p2 = self.run_c8("--openrouter-only", models=models, env_extra={"MOCKA_API_KEY": self.dkey}, custom=True)
        self.assertEqual(p2.returncode, 0, p2.text)
        self.assertEqual(self.vstate.requests, [])
        # no key at all: the clear error names the variables (never a value) and nothing is sent
        self.state.reset()
        p3 = self.run_c8(models=models, key=None, custom=True)
        self.assertEqual(p3.returncode, 2, p3.text)
        self.assertIn("OPENROUTER_API_KEY is not set", p3.text)
        self.assertIn("MOCKA_API_KEY", p3.text)
        self.assertEqual((self.state.requests, self.vstate.requests), ([], []))
        # only some seats covered (seat-a direct, no OpenRouter key): refused, naming the seats that cannot run
        p4 = self.run_c8(models=models, key=None, env_extra={"MOCKA_API_KEY": self.dkey}, custom=True)
        self.assertEqual(p4.returncode, 2, p4.text)
        self.assertIn("seat-b (needs OPENROUTER_API_KEY)", p4.text)
        self.assertNotIn(self.dkey, p4.text)
        self.assertEqual((self.state.requests, self.vstate.requests), ([], []))

    def test_25_no_key_value_appears_in_any_output(self):
        # the vendor echoes the direct key back (with and without Bearer) and then the seat falls back
        for kind in ("echo401", "echo401raw"):
            self.state.reset()
            self.vstate.reset()
            self.set_std_findings()
            self.vstate.behaviors["vendor-a-model"] = {"kind": kind}
            p = self.run_c8(models=self.models_with_direct(), env_extra={"MOCKA_API_KEY": self.dkey}, custom=True)
            self.assertEqual(p.returncode, 0, p.text)
            self.assertIn(self.dkey, self.vstate.offered_secret[0], kind)     # CONTROL: the key really came back
            for k in (self.dkey, self.key):
                self.assertIsNone(tree_contains(p.out, k), (kind, "key value in an output file"))
                self.assertNotIn(k, p.text, kind)
        # the key inside a direct reply's findings and served model name: still never written
        self.state.reset()
        self.vstate.reset()
        self.set_std_findings()
        leak = dict(SQLI, description="rotate " + self.dkey)
        self.vstate.behaviors["vendor-a-model"] = {"kind": "ok", "findings": [leak], "served_model": "x-" + self.dkey}
        p2 = self.run_c8(models=self.models_with_direct(), env_extra={"MOCKA_API_KEY": self.dkey}, custom=True)
        self.assertEqual(p2.returncode, 0, p2.text)
        self.assertIn("REDACTED", self.consolidated(p2.out))                  # CONTROL: the text arrived, redacted
        self.assertIsNone(tree_contains(p2.out, self.dkey))
        self.assertNotIn(self.dkey, p2.text)
        # git never sees a vendor key either
        old = os.environ.get("MOCKA_API_KEY")
        os.environ["MOCKA_API_KEY"] = self.dkey
        try:
            self.assertNotIn("MOCKA_API_KEY", crazy8.git_env())
            self.assertIn("PATH", set(k.upper() for k in crazy8.git_env()))   # CONTROL: the rest of the env stays
        finally:
            if old is None:
                os.environ.pop("MOCKA_API_KEY", None)
            else:
                os.environ["MOCKA_API_KEY"] = old

    def test_26_direct_block_is_validated_before_anything_is_sent(self):
        for bad in ({"key_env": "PATH"}, {"key_env": "OPENROUTER_API_KEY"}, {"key_env": "aws_secret_api_key"},
                    {"base_url": "http://api.example.com/v1"}, {"base_url": "https://u:p@api.example.com/v1"},
                    {"model": ""}, {"token_param": "n"}, {"extra": {"n": 4}}, {"price_in_per_mtok": -1},
                    {"surprise": 1}):
            p = self.run_c8(models=self.models_with_direct(**bad), env_extra={"MOCKA_API_KEY": self.dkey}, custom=True)
            self.assertEqual(p.returncode, 2, (bad, p.text))
        self.assertEqual((self.state.requests, self.vstate.requests), ([], []))
        # the projection counts both routes for a seat that could fall back
        only = self.run_c8("--dry-run", "--openrouter-only", models=self.models_with_direct(), custom=True)
        both = self.run_c8("--dry-run", models=self.models_with_direct(price_in_per_mtok=1.0, price_out_per_mtok=1.0),
                           env_extra={"MOCKA_API_KEY": self.dkey}, custom=True)
        get = lambda p: float(re.search(r"projected WORST-CASE cost \$([0-9.]+)", p.text).group(1))
        self.assertEqual((only.returncode, both.returncode), (0, 0), only.text + both.text)
        self.assertAlmostEqual(get(both), get(only) * 5 / 4, places=3)       # seat-a counted twice of 4 equal seats
        self.assertNotIn(self.dkey, both.text)
        # CONTROL: a well-formed block is accepted
        self.assertEqual(self.run_c8("--dry-run", models=self.models_with_direct(), custom=True).returncode, 0)


    def test_27_the_shipped_models_file_is_valid_and_names_each_vendors_own_key(self):
        shipped = os.path.join(HERE, "..", "models.json")
        seats = crazy8.load_models(shipped)                       # exits 2 if the shipped file is malformed
        self.assertEqual(len(set(s["vendor"] for s in seats)), 5)
        self.assertEqual(sorted(s["direct"]["key_env"] for s in seats),
                         ["ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY", "XAI_API_KEY"])
        self.assertEqual(sorted(s["subscription"]["cli"] for s in seats if s.get("subscription")),
                         ["claude", "codex", "grok"])
        self.assertTrue(all(s["direct"]["base_url"].startswith("https://") for s in seats))
        # a dry run with no keys at all works, projects both routes and says no seat has a key yet
        nobin = self.fake_bin({})                                # no CLI installed at all
        p = self.run_c8("--dry-run", models=shipped, key=None, env_extra=self.path_env(nobin))
        self.assertEqual(p.returncode, 0, p.text)
        self.assertEqual(p.text.count("none: no key set for this seat"), 2)       # the two seats with no CLI
        self.assertIn("seat seat-e routes: subscription (claude CLI login: NOT INSTALLED)", p.text)
        # with one vendor key set, that seat's route is its login, then direct, then OpenRouter
        env = dict(self.path_env(self.fake_bin({"grok": "ok"})), XAI_API_KEY=self.dkey)
        p2 = self.run_c8("--dry-run", models=shipped, env_extra=env)
        self.assertIn("seat seat-d routes: subscription (grok CLI login: plan cannot be shown, skipped (see "
                      "--trust-cli-plan)) then direct (api.x.ai, key XAI_API_KEY) then openrouter", p2.text)
        self.assertNotIn(self.dkey, p2.text)
        self.assertEqual((self.state.requests, self.vstate.requests), ([], []))

    def test_28_a_key_is_only_sent_to_its_own_vendor_host_unless_allowed(self):
        # a models file pairs a real vendor key variable with a host that is not that vendor: refused, nothing sent
        models = self.models_with_direct(key_env="OPENAI_API_KEY", base_url=self.vbase)
        p = self.run_c8(models=models, env_extra={"OPENAI_API_KEY": self.dkey})
        self.assertEqual(p.returncode, 2, p.text)
        self.assertIn("seat-a (OPENAI_API_KEY -> 127.0.0.1)", p.text)
        self.assertNotIn(self.dkey, p.text)
        # an unknown key variable is a custom pairing too
        p2 = self.run_c8(models=self.models_with_direct(), env_extra={"MOCKA_API_KEY": self.dkey})
        self.assertEqual(p2.returncode, 2, p2.text)
        self.assertEqual((self.state.requests, self.vstate.requests), ([], []))
        # CONTROL: the explicit flag allows it, and so does --openrouter-only (the direct block is then unused)
        self.set_std_findings()
        models = self.models_with_direct(key_env="OPENAI_API_KEY", base_url=self.vbase)   # (the helper reuses one path)
        p3 = self.run_c8(models=models, env_extra={"OPENAI_API_KEY": self.dkey}, custom=True)
        self.assertEqual(p3.returncode, 0, p3.text)
        self.assertEqual(len(self.vstate.requests), 1)
        self.assertEqual(self.run_c8("--openrouter-only", models=models).returncode, 0)
        # CONTROL: the shipped models file pairs each key with its own vendor, so it needs no flag
        shipped = os.path.join(HERE, "..", "models.json")
        self.assertEqual(crazy8.custom_direct_pairings(crazy8.load_models(shipped)), [])

    # ---- 29-34. subscription logins through fake CLIs on PATH (no network, no real CLI is ever run)
    def fake_bin(self, behaviours, plans=None):
        """A directory holding fake codex / claude / grok CLIs. behaviours: {kind: "ok"|"auth"|"quota"|"hang"|...};
        a kind that is not listed has no fake at all (it is 'not installed')."""
        bindir = os.path.join(exec_root(self), "fakebin")
        os.makedirs(bindir, exist_ok=True)
        with open(os.path.join(bindir, "fake_cli.py"), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(FAKE_CLI)
        for kind in ("codex", "claude", "grok"):
            for ext in ("", ".bat", ".json", ".calls.jsonl", ".finished"):
                try:
                    os.remove(os.path.join(bindir, kind + ext))
                except OSError:
                    pass
        for kind, behaviour in behaviours.items():
            with open(os.path.join(bindir, kind + ".json"), "w", encoding="utf-8") as fh:
                json.dump({"behaviour": behaviour, "findings": [SQLI], "plan": (plans or {}).get(kind)}, fh)
            if os.name == "nt":
                with open(os.path.join(bindir, kind + ".bat"), "w", newline="\r\n") as fh:
                    fh.write('@"%s" "%%~dp0fake_cli.py" %s %%*\n' % (sys.executable, kind))
            else:
                path = os.path.join(bindir, kind)
                with open(path, "w", newline="\n") as fh:
                    fh.write('#!/bin/sh\nexec "%s" "${0%%/*}/fake_cli.py" %s "$@"\n' % (sys.executable, kind))
                os.chmod(path, 0o755)
        return bindir

    def path_env(self, bindir):
        """PATH = the fake bin first, then the real PATH minus any directory that holds a real codex/claude/grok."""
        keep = []
        for d in os.environ.get("PATH", "").split(os.pathsep):
            if d and not any(os.path.exists(os.path.join(d, k + e)) for k in ("codex", "claude", "grok")
                             for e in ("", ".cmd", ".exe", ".bat", ".ps1")):
                keep.append(d)
        # git may live in a dropped directory (on the gate host /usr/bin also holds a real CLI): link it in
        git = shutil.which("git")
        if git and os.path.dirname(git) not in keep:
            link = os.path.join(bindir, "git" + (".exe" if git.lower().endswith(".exe") else ""))
            if not os.path.exists(link):
                if os.name == "nt":
                    shutil.copy2(git, link)
                else:
                    os.symlink(git, link)
        return {"PATH": os.pathsep.join([bindir] + keep)}

    def calls(self, bindir, kind):
        path = os.path.join(bindir, kind + ".calls.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as fh:
            return [json.loads(l) for l in fh if l.strip()]

    def models_with_sub(self, cli, seat_index=0, direct=True, model=None):
        path = os.path.join(self.tmp, "sub-models.json")
        write_models(path, STD_SEATS)
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        data["seats"][seat_index]["subscription"] = dict({"cli": cli}, **({"model": model} if model else {}))
        if direct:
            data["seats"][seat_index]["direct"] = {"base_url": self.vbase, "key_env": "MOCKA_API_KEY",
                                                   "model": "vendor-a-model"}
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        return path

    def run_sub(self, bindir, models, *extra, with_direct_key=True, **kw):
        env = self.path_env(bindir)
        if with_direct_key:
            env["MOCKA_API_KEY"] = self.dkey
        return self.run_c8(*extra, "--trust-cli-plan", "grok", models=models, env_extra=env, custom=True, **kw)

    def test_29_subscription_login_is_used_first_when_the_cli_answers(self):
        expect = {"codex": [["-s", "read-only"], ["--ephemeral"], ["--ignore-user-config"], ["--disable", "shell_tool"],
                            ["-c", 'web_search="disabled"'], ["-m", "sub-model-x"]],
                  "claude": [["--tools", ""], ["--restricted"], ["--permission-mode", "dontAsk"], ["--strict-mcp-config"],
                             ["--setting-sources", ""], ["--model", "sub-model-x"]],
                  "grok": [["--deny", "Read"], ["--deny", "Bash"], ["--deny", "MCPTool"], ["--permission-mode", "dontAsk"],
                           ["--sandbox", "read-only"], ["--max-turns", "2"], ["-m", "sub-model-x"]]}
        for cli, flags in expect.items():
            self.state.reset()
            self.vstate.reset()
            self.set_std_findings()
            bindir = self.fake_bin({cli: "ok"})
            p = self.run_sub(bindir, self.models_with_sub(cli, model="sub-model-x"))
            self.assertEqual(p.returncode, 0, (cli, p.text))
            # seat-a was answered by the CLI: neither its vendor key nor OpenRouter was asked for it
            self.assertEqual(self.vstate.requests, [], cli)
            self.assertEqual(sorted(r["model"] for r in self.state.requests), ["mock/b", "mock/c", "mock/d"], cli)
            r = self.summary(p.out)["seats"]["seat-a"]
            self.assertEqual((r["status"], r["route"], r["route_host"], r["fell_back"]),
                             ("ok", "subscription", cli + "-cli", False), cli)
            self.assertIn("[3/4 HIGH CONFIDENCE] sql-injection", self.consolidated(p.out), cli)
            # the CLI ran read-only, got the bundle, and never saw an API key
            call = self.calls(bindir, cli)
            self.assertEqual(len(call), 1, cli)
            argv = call[0]["argv"]
            for f in flags:
                self.assertTrue(any(argv[i:i + len(f)] == f for i in range(len(argv))), (cli, f, argv))
            self.assertIn("get_user", call[0]["prompt"], cli)
            self.assertIn("You have no tools", call[0]["prompt"], cli)
            self.assertEqual([n for n in call[0]["env_names"] if n.upper().endswith("_API_KEY")], [], cli)
            self.assertNotEqual(os.path.abspath(call[0]["cwd"]), os.path.abspath(self.repo), cli)
            self.assertEqual(call[0]["cwd_files"], [], cli)                     # an empty directory: nothing to read
            v = subprocess.run([sys.executable, SCRIPT, "verify", p.out], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(v.returncode, 0, (cli, v.stdout))
        # CONTROL: --no-subscription skips the CLI and the seat goes to its vendor key
        self.state.reset()
        self.vstate.reset()
        bindir = self.fake_bin({"claude": "ok"})
        p = self.run_sub(bindir, self.models_with_sub("claude"), "--no-subscription")
        self.assertEqual(p.returncode, 0, p.text)
        self.assertEqual(self.calls(bindir, "claude"), [])
        self.assertEqual(self.summary(p.out)["seats"]["seat-a"]["route"], "direct")

    def test_30_a_failing_login_falls_through_to_the_key_then_openrouter(self):
        cases = (("claude", "auth", "cli_auth"), ("codex", "quota", "cli_quota"), ("grok", "auth", "cli_auth"),
                 ("claude", "quota", "cli_quota"), ("grok", "garbage", "unparseable"), ("codex", "error", "cli_error"),
                 ("grok", "toolstop", "cli_tool_attempt"))
        for cli, behaviour, cls in cases:
            self.state.reset()
            self.vstate.reset()
            self.set_std_findings()
            bindir = self.fake_bin({cli: behaviour})
            p = self.run_sub(bindir, self.models_with_sub(cli))
            self.assertEqual(p.returncode, 0, (cli, behaviour, p.text))
            r = self.summary(p.out)["seats"]["seat-a"]
            self.assertEqual((r["route"], r["fell_back"]), ("direct", True), (cli, behaviour))
            self.assertEqual([(a["route"], a["error_class"]) for a in r["route_attempts"]],
                             [("subscription", cls), ("direct", None)], (cli, behaviour))
            self.assertEqual(len(self.vstate.requests), 1, (cli, behaviour))
        # not installed: falls through and says so
        self.state.reset()
        self.vstate.reset()
        bindir = self.fake_bin({})
        p = self.run_sub(bindir, self.models_with_sub("codex"))
        r = self.summary(p.out)["seats"]["seat-a"]
        self.assertEqual([(a["route"], a["error_class"]) for a in r["route_attempts"]],
                         [("subscription", "cli_missing"), ("direct", None)])
        self.assertIn("NOT INSTALLED", p.text)
        # login fails AND the key fails: OpenRouter answers, and the reason names both
        self.state.reset()
        self.vstate.reset()
        self.set_std_findings()
        self.vstate.behaviors["vendor-a-model"] = {"kind": "http", "status": 500}
        bindir = self.fake_bin({"claude": "quota"})
        p = self.run_sub(bindir, self.models_with_sub("claude"))
        self.assertEqual(p.returncode, 0, p.text)
        r = self.summary(p.out)["seats"]["seat-a"]
        self.assertEqual([(a["route"], a["error_class"]) for a in r["route_attempts"]],
                         [("subscription", "cli_quota"), ("direct", "http_error"), ("openrouter", None)])
        self.assertIn("subscription route via claude-cli failed (cli_quota); direct route to 127.0.0.1 failed "
                      "(http_error, HTTP 500); answered via openrouter", r["fallback_reason"])
        # no direct block, no key: the login failure goes straight to OpenRouter
        self.state.reset()
        self.vstate.reset()
        bindir = self.fake_bin({"grok": "auth"})
        p = self.run_sub(bindir, self.models_with_sub("grok", direct=False), with_direct_key=False)
        r = self.summary(p.out)["seats"]["seat-a"]
        self.assertEqual([(a["route"], a["error_class"]) for a in r["route_attempts"]],
                         [("subscription", "cli_auth"), ("openrouter", None)])
        # CONTROL: when the CLI works nothing falls through
        self.state.reset()
        self.vstate.reset()
        bindir = self.fake_bin({"grok": "ok"})
        p = self.run_sub(bindir, self.models_with_sub("grok"))
        self.assertEqual(self.summary(p.out)["seats"]["seat-a"]["route_attempts"][0]["status"], "ok")
        self.assertEqual(self.vstate.requests, [])

    def test_31_a_hung_cli_is_stopped_at_the_timeout(self):
        import time as _time
        self.set_std_findings()
        bindir = self.fake_bin({"claude": "hang"})
        started = _time.time()
        p = self.run_sub(bindir, self.models_with_sub("claude"), "--cli-timeout", "3")
        elapsed = _time.time() - started
        self.assertEqual(p.returncode, 0, p.text)
        self.assertLess(elapsed, 60, "the run waited for the hung CLI instead of stopping it")
        r = self.summary(p.out)["seats"]["seat-a"]
        self.assertEqual([(a["route"], a["error_class"]) for a in r["route_attempts"]],
                         [("subscription", "cli_timeout"), ("direct", None)])
        # the hung process (and its whole tree) is gone: it never reaches the line after its sleep
        pid = self.calls(bindir, "claude")[0]["pid"]
        _time.sleep(2)
        self.assertFalse(process_alive(pid), "the hung CLI is still running")
        self.assertFalse(os.path.exists(os.path.join(bindir, "claude.finished")))
        # CONTROL: process_alive really sees a live process
        self.assertTrue(process_alive(os.getpid()))

    def test_32_the_route_and_the_reasons_are_reported(self):
        self.set_std_findings()
        self.vstate.behaviors["vendor-a-model"] = {"kind": "http", "status": 503}
        bindir = self.fake_bin({"codex": "quota"})
        p = self.run_sub(bindir, self.models_with_sub("codex"))
        self.assertEqual(p.returncode, 0, p.text)
        s = self.summary(p.out)
        self.assertEqual(s["fallback_seats"], ["seat-a"])
        self.assertEqual(s["subscription_seats"], [])
        self.assertTrue(any(w.startswith("seat seat-a: subscription route via codex-cli failed (cli_quota)")
                            for w in s["warnings"]), s["warnings"])
        c = self.consolidated(p.out)
        self.assertIn("seat-a via openrouter (127.0.0.1) AFTER SUBSCRIPTION+DIRECT FAILED", c)
        with open(os.path.join(p.out, "responses", "seat-a.md"), encoding="utf-8") as fh:
            self.assertIn("routes_tried: subscription@codex-cli=cli_quota, direct@127.0.0.1=http_error, "
                          "openrouter@127.0.0.1=ok", fh.read())
        self.assertIn("usage limit", s["seats"]["seat-a"]["route_attempts"][0]["error"])   # the CLI's own reason
        self.assertIn("seat seat-a routes: subscription (codex CLI login, flat-rate) then direct (127.0.0.1, key "
                      "MOCKA_API_KEY) then openrouter", p.text)
        # CONTROL: a seat answered by its login is listed as such
        self.state.reset()
        self.vstate.reset()
        self.set_std_findings()
        bindir = self.fake_bin({"codex": "ok"})
        p2 = self.run_sub(bindir, self.models_with_sub("codex"))
        s2 = self.summary(p2.out)
        self.assertEqual((s2["subscription_seats"], s2["fallback_seats"]), (["seat-a"], []))
        self.assertIn("seat-a via subscription (codex-cli)", self.consolidated(p2.out))
        self.assertNotIn("FAILED", self.consolidated(p2.out).split("Route each seat ended on")[1].split("\n")[0])

    def test_33_no_secret_reaches_a_cli_or_any_output(self):
        for behaviour in ("ok", "leak"):
            self.state.reset()
            self.vstate.reset()
            self.set_std_findings()
            bindir = self.fake_bin({"claude": behaviour})
            p = self.run_sub(bindir, self.models_with_sub("claude"))
            self.assertEqual(p.returncode, 0, p.text)
            call = self.calls(bindir, "claude")[0]
            self.assertEqual([n for n in call["env_names"] if n.upper().endswith("_API_KEY")], [])
            self.assertNotIn(self.key, json.dumps(call))
            self.assertNotIn(self.dkey, json.dumps(call))
            for k in (self.key, self.dkey):
                self.assertIsNone(tree_contains(p.out, k), behaviour)
                self.assertNotIn(k, p.text, behaviour)
        # the leaking fake printed a token-shaped string in its error: it is scrubbed from everything written
        leaked = FAKE_TOKEN
        self.assertIsNone(tree_contains(p.out, leaked))
        self.assertNotIn(leaked, p.text)
        self.assertIn("REDACTED", json.dumps(self.summary(p.out)["seats"]["seat-a"]["route_attempts"]))   # CONTROL
        # CONTROL: the environment check is not vacuous - cli_env() really removes a key that the process holds
        old = os.environ.get("MOCKA_API_KEY")
        os.environ["MOCKA_API_KEY"] = self.dkey
        try:
            self.assertIn("MOCKA_API_KEY", os.environ)
            self.assertNotIn("MOCKA_API_KEY", crazy8.cli_env())
            self.assertIn("PATH", set(k.upper() for k in crazy8.cli_env()))
        finally:
            if old is None:
                os.environ.pop("MOCKA_API_KEY", None)
            else:
                os.environ["MOCKA_API_KEY"] = old

    def test_34_a_claude_seat_never_goes_to_opus_or_fable_through_openrouter(self):
        for bad in ("anthropic/claude-opus-5.5", "anthropic/claude-fable-5.2", "anthropic/Claude-Opus-4.8"):
            path = os.path.join(self.tmp, "opus-models.json")
            write_models(path, STD_SEATS)
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            data["seats"][0]["model"] = bad
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            p = self.run_c8(models=path)
            self.assertEqual(p.returncode, 2, (bad, p.text))
            self.assertIn("never sends a seat to those through OpenRouter", p.text)
        self.assertEqual(self.state.requests, [])
        # CONTROL: a Sonnet-class model is accepted, and the shipped Claude seat is one
        data["seats"][0]["model"] = "anthropic/claude-sonnet-5.5"
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        self.assertEqual(self.run_c8("--dry-run", models=path).returncode, 0)
        shipped = crazy8.load_models(os.path.join(HERE, "..", "models.json"))
        claude = [s for s in shipped if s["vendor"] == "anthropic"][0]
        self.assertIn("sonnet", claude["model"])
        self.assertEqual(claude["subscription"]["cli"], "claude")


    # ---- 35-39. gate review of 3e43753 (one HIGH, two MEDIUM, LOWs): each fixed and pinned here
    def plant(self, folder, name, marker):
        """A program called <name> in <folder> that, if anything ever runs it, leaves <marker> behind."""
        if os.name == "nt":
            path = os.path.join(folder, name + ".bat")
            with open(path, "w", newline="\r\n") as fh:
                fh.write('@echo ran> "%s"\n@exit /b 1\n' % marker)
        else:
            path = os.path.join(folder, name)
            with open(path, "w", newline="\n") as fh:
                fh.write('#!/bin/sh\necho ran > "%s"\nexit 1\n' % marker)
            os.chmod(path, 0o755)
        return path

    def test_35_a_program_planted_in_the_reviewed_repo_is_never_run(self):
        self.set_std_findings()
        marker_cli = os.path.join(self.tmp, "planted-cli-ran")
        marker_git = os.path.join(self.tmp, "planted-git-ran")
        self.plant(self.repo, "claude", marker_cli)
        self.plant(self.repo, "git", marker_git)
        sh_git(self.repo, "add", "-A")
        sh_git(self.repo, "commit", "-q", "-m", "plant")
        bindir = self.fake_bin({})                                       # no real or fake claude anywhere
        env = self.path_env(bindir)
        env["PATH"] = os.pathsep.join([env["PATH"], ".", self.repo])     # even a PATH that names the repo
        env["MOCKA_API_KEY"] = self.dkey
        p = self.run_c8(models=self.models_with_sub("claude"), env_extra=env, custom=True, cwd=self.repo,
                        scope=["--diff", "HEAD~2..HEAD~1"])
        self.assertEqual(p.returncode, 0, p.text)
        self.assertFalse(os.path.exists(marker_cli), "a claude planted in the reviewed repo was executed")
        self.assertFalse(os.path.exists(marker_git), "a git planted in the reviewed repo was executed")
        r = self.summary(p.out)["seats"]["seat-a"]
        self.assertEqual([(a["route"], a["error_class"]) for a in r["route_attempts"]],
                         [("subscription", "cli_missing"), ("direct", None)])
        # CONTROL: the planted program does run when it is a real CLI outside the repo, so the check above can fail
        self.plant(bindir, "claude", marker_cli)
        p2 = self.run_c8(models=self.models_with_sub("claude"), env_extra=env, custom=True, cwd=self.repo,
                         scope=["--diff", "HEAD~2..HEAD~1"])
        self.assertEqual(p2.returncode, 0, p2.text)
        self.assertTrue(os.path.exists(marker_cli))

    def test_36_a_seat_whose_only_route_is_a_missing_cli_stops_the_run_before_anything_is_sent(self):
        path = os.path.join(self.tmp, "only-cli-models.json")
        write_models(path, STD_SEATS)
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        for i, seat in enumerate(data["seats"]):
            seat["direct"] = {"base_url": self.vbase, "key_env": "MOCKA_API_KEY", "model": "vendor-%d" % i}
        data["seats"][0].pop("direct")
        data["seats"][0]["subscription"] = {"cli": "claude"}
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        env = dict(self.path_env(self.fake_bin({})), MOCKA_API_KEY=self.dkey)
        p = self.run_c8(models=path, key=None, env_extra=env, custom=True)
        self.assertEqual(p.returncode, 2, p.text)
        self.assertIn("seat-a (needs OPENROUTER_API_KEY; subscription (claude CLI login: NOT INSTALLED))", p.text)
        self.assertEqual((self.state.requests, self.vstate.requests), ([], []))     # nobody was billed
        # CONTROL: with the CLI installed the same panel runs
        self.vstate.behaviors = dict(("vendor-%d" % i, {"kind": "ok", "findings": []}) for i in range(4))
        env = dict(self.path_env(self.fake_bin({"claude": "ok"})), MOCKA_API_KEY=self.dkey)
        p2 = self.run_c8(models=path, key=None, env_extra=env, custom=True)
        self.assertEqual(p2.returncode, 0, p2.text)
        self.assertEqual(self.summary(p2.out)["seats"]["seat-a"]["route"], "subscription")

    def test_37_no_metered_switch_reaches_a_subscription_cli(self):
        self.set_std_findings()
        bindir = self.fake_bin({"claude": "ok"})
        env = dict(self.path_env(bindir), MOCKA_API_KEY=self.dkey, CLAUDE_CODE_USE_BEDROCK="1",
                   CLAUDE_CODE_USE_VERTEX="1", ANTHROPIC_VERTEX_PROJECT_ID="p", AWS_BEARER_TOKEN_BEDROCK="b",
                   SOME_VENDOR_BASE_URL="http://127.0.0.1:9", ANTHROPIC_AUTH_TOKEN="t", CRAZY8_TEST_KEEP="1")
        p = self.run_c8(models=self.models_with_sub("claude"), env_extra=env, custom=True)
        self.assertEqual(p.returncode, 0, p.text)
        names = set(n.upper() for n in self.calls(bindir, "claude")[0]["env_names"])
        for gone in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "ANTHROPIC_VERTEX_PROJECT_ID",
                     "AWS_BEARER_TOKEN_BEDROCK", "SOME_VENDOR_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "MOCKA_API_KEY"):
            self.assertNotIn(gone, names)
        self.assertIn("CRAZY8_TEST_KEEP", names)                    # CONTROL: the rest of the environment is passed

    def test_38_a_token_cut_by_truncation_is_still_redacted(self):
        self.set_std_findings()
        bindir = self.fake_bin({"claude": "leak2"})
        p = self.run_sub(bindir, self.models_with_sub("claude"))
        self.assertEqual(p.returncode, 0, p.text)
        r = self.summary(p.out)["seats"]["seat-a"]
        self.assertEqual(r["route_attempts"][0]["error_class"], "cli_auth")    # CONTROL: the leaking reply was read
        for frag in (FAKE_TOKEN, FAKE_TOKEN[:6]):
            self.assertIsNone(tree_contains(p.out, frag), frag)
            self.assertNotIn(frag, p.text)

    def test_39_a_keyless_dry_run_still_projects_the_keyed_routes(self):
        shipped = os.path.join(HERE, "..", "models.json")
        p = self.run_c8("--dry-run", models=shipped, key=None, env_extra=self.path_env(self.fake_bin({"grok": "ok"})))
        self.assertEqual(p.returncode, 0, p.text)
        costs = dict(re.findall(r"crazy8:   (seat-[a-e])\s+\$([0-9.]+)", p.text))
        self.assertEqual(sorted(costs), ["seat-a", "seat-b", "seat-c", "seat-d", "seat-e"])
        for seat, cost in costs.items():
            self.assertGreater(float(cost), 0, (seat, p.text))
        # CONTROL: in a real run whose only usable route is the login, that seat projects nothing to pay
        path = os.path.join(self.tmp, "grok-only.json")
        write_models(path, STD_SEATS)
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        data["seats"][0]["subscription"] = {"cli": "grok"}
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        self.set_std_findings()
        p2 = self.run_c8("--trust-cli-plan", "grok", models=path, env_extra=self.path_env(self.fake_bin({"grok": "ok"})),
                         custom=True)
        self.assertEqual(p2.returncode, 0, p2.text)
        self.assertIn("seat seat-a routes: subscription (grok CLI login, flat-rate as declared with --trust-cli-plan) "
                      "then openrouter", p2.text)


    # ---- 40-43. gate review of 0f16b16: an unverified login is spend; git fails closed; exact-match names
    def test_40_a_login_that_is_not_flat_rate_is_never_run(self):
        # a Console (per-token) claude login: skipped before the review is sent, so it cannot spend past the budget
        self.set_std_findings()
        bindir = self.fake_bin({"claude": "ok"}, plans={"claude": "console"})
        p = self.run_sub(bindir, self.models_with_sub("claude"))
        self.assertEqual(p.returncode, 0, p.text)
        self.assertEqual(self.calls(bindir, "claude"), [])
        r = self.summary(p.out)["seats"]["seat-a"]
        self.assertEqual([(a["route"], a["error_class"]) for a in r["route_attempts"]],
                         [("subscription", "cli_metered_login"), ("direct", None)])
        self.assertIn("per-token login, skipped", p.text)
        # grok cannot show its plan: without --trust-cli-plan it is skipped, never called
        self.state.reset()
        self.vstate.reset()
        bindir = self.fake_bin({"grok": "ok"})
        env = dict(self.path_env(bindir), MOCKA_API_KEY=self.dkey)
        p2 = self.run_c8(models=self.models_with_sub("grok"), env_extra=env, custom=True)
        self.assertEqual(p2.returncode, 0, p2.text)
        self.assertEqual(self.calls(bindir, "grok"), [])
        r2 = self.summary(p2.out)["seats"]["seat-a"]
        self.assertEqual(r2["route_attempts"][0]["error_class"], "cli_unverified_plan")
        self.assertIn("--trust-cli-plan grok", r2["route_attempts"][0]["error"])
        # CONTROL: declared flat by the user it runs, at $0, and verify says it rests on the user's word
        self.state.reset()
        self.vstate.reset()
        p3 = self.run_c8("--trust-cli-plan", "grok", models=self.models_with_sub("grok"), env_extra=env, custom=True)
        self.assertEqual(p3.returncode, 0, p3.text)
        self.assertEqual(len(self.calls(bindir, "grok")), 1)
        r3 = self.summary(p3.out)["seats"]["seat-a"]
        self.assertEqual((r3["route"], r3["cost_usd"], r3["cost_source"]), ("subscription", 0.0, "subscription_declared"))
        v = subprocess.run([sys.executable, SCRIPT, "verify", p3.out], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(v.returncode, 0, v.stdout)
        self.assertIn(b"on the user's word", v.stdout)
        # CONTROL: a claude.ai login is shown flat and runs without any declaration
        self.state.reset()
        self.vstate.reset()
        bindir = self.fake_bin({"claude": "ok"}, plans={"claude": "claude.ai"})
        p4 = self.run_c8(models=self.models_with_sub("claude"), env_extra=dict(self.path_env(bindir),
                         MOCKA_API_KEY=self.dkey), custom=True)
        r4 = self.summary(p4.out)["seats"]["seat-a"]
        self.assertEqual((r4["route"], r4["plan"], r4["cost_usd"], r4["cost_source"]),
                         ("subscription", "flat", 0.0, "subscription"))

    def test_44_a_cli_gets_no_path_entry_inside_the_reviewed_repo(self):
        self.set_std_findings()
        bindir = self.fake_bin({"claude": "ok"})
        env = self.path_env(bindir)
        env["PATH"] = os.pathsep.join([env["PATH"], ".", "relative-dir", self.repo, os.path.join(self.repo, "bin")])
        env["MOCKA_API_KEY"] = self.dkey
        p = self.run_c8(models=self.models_with_sub("claude"), env_extra=env, custom=True)
        self.assertEqual(p.returncode, 0, p.text)
        call = self.calls(bindir, "claude")[0]
        path = call["path"].split(os.pathsep)
        self.assertTrue(path, call)
        for d in path:
            self.assertTrue(os.path.isabs(d), d)
            self.assertFalse(os.path.realpath(d).startswith(os.path.realpath(self.repo)), d)
        self.assertIn(os.path.normcase(bindir), [os.path.normcase(d) for d in path])   # CONTROL: the real folders stay

    def test_41_an_api_key_codex_or_a_logged_out_claude_is_never_called(self):
        for cli, plan, cls in (("codex", "apikey", "cli_metered_login"), ("codex", "out", "cli_auth"),
                               ("claude", "out", "cli_auth")):
            self.state.reset()
            self.vstate.reset()
            self.set_std_findings()
            bindir = self.fake_bin({cli: "ok"}, plans={cli: plan})
            p = self.run_sub(bindir, self.models_with_sub(cli))
            self.assertEqual(p.returncode, 0, (cli, plan, p.text))
            self.assertEqual(self.calls(bindir, cli), [], (cli, plan))      # the review itself was never sent to it
            r = self.summary(p.out)["seats"]["seat-a"]
            self.assertEqual([(a["route"], a["error_class"]) for a in r["route_attempts"]],
                             [("subscription", cls), ("direct", None)], (cli, plan))
        # CONTROL: the ChatGPT login is called
        self.state.reset()
        self.vstate.reset()
        bindir = self.fake_bin({"codex": "ok"}, plans={"codex": "chatgpt"})
        p = self.run_sub(bindir, self.models_with_sub("codex"))
        self.assertEqual(len(self.calls(bindir, "codex")), 1)

    def test_42_git_fails_closed_when_no_safe_git_exists(self):
        marker = os.path.join(self.tmp, "planted-git-ran")
        self.plant(self.repo, "git", marker)
        bindir = os.path.join(self.tmp, "emptybin")
        os.makedirs(bindir)
        sysdirs = [d for d in os.environ.get("PATH", "").split(os.pathsep) if d and not any(
            os.path.exists(os.path.join(d, "git" + e)) for e in ("", ".exe", ".cmd", ".bat"))]
        env = {"PATH": os.pathsep.join([bindir, "."] + sysdirs + [self.repo])}
        p = self.run_c8(env_extra=env, cwd=self.repo)
        self.assertEqual(p.returncode, 2, p.text)
        self.assertIn("git was not found in an absolute PATH folder outside the reviewed repository", p.text)
        self.assertFalse(os.path.exists(marker), "a git planted in the reviewed repo was executed")
        self.assertEqual(self.state.requests, [])
        # CONTROL: with git on PATH the same run works
        self.set_std_findings()
        self.assertEqual(self.run_c8(cwd=self.repo).returncode, 0)

    def test_43_names_with_a_trailing_newline_are_refused(self):
        for field, value in (("subscription", {"cli": "claude", "model": "sonnet\n"}),
                             ("direct", {"base_url": self.vbase, "key_env": "MOCKA_API_KEY\n", "model": "m"})):
            path = os.path.join(self.tmp, "nl-models.json")
            write_models(path, STD_SEATS)
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            data["seats"][0][field] = value
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            p = self.run_c8("--dry-run", models=path, custom=True)
            self.assertEqual(p.returncode, 2, (field, p.text))
        # CONTROL: the same names without the newline are accepted
        data["seats"][0]["direct"]["key_env"] = "MOCKA_API_KEY"
        data["seats"][0]["subscription"] = {"cli": "claude", "model": "sonnet"}
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        self.assertEqual(self.run_c8("--dry-run", models=path, custom=True,
                                     env_extra=self.path_env(self.fake_bin({}))).returncode, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
