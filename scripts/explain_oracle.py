"""Ask a Databricks SQL warehouse whether statements parse: EXPLAIN as oracle.

Opt-in. Nothing in CI or any make target runs this; it needs a Databricks CLI
profile and a SQL warehouse you are allowed to use, and both are REQUIRED
arguments with no defaults, so it can never pick a workspace on its own.

    python scripts/explain_oracle.py --profile <profile> --warehouse <id> \
        statements.txt            # one statement per line, or a JSON list

Every statement is wrapped as `EXPLAIN <statement>`, which parses and plans
without executing, and nothing else is ever sent except the two controls below
(also EXPLAIN-wrapped). Verdicts, one JSON object per line:

    syntax-error       PARSE_SYNTAX_ERROR (or any [PARSE_ error): invalid
    valid              EXPLAIN succeeded
    valid-other-error  failed for another reason (missing table, ...): the
                       syntax parsed, so it is valid syntax
    unknown            never reached a verdict (cancelled, or still running
                       after the bounded polling): inconclusive, not valid

Controls run first: `SELECT 1` must be valid and `SELEC 1` must be
syntax-error. If either misbehaves nothing else runs and the exit code is 2,
because verdicts from an oracle that fails its controls mean nothing.

The method and why it is trusted: corpus/exclusions.yml (header) and
docs/maintenance.md.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import subprocess
import sys
import time
from typing import Callable

SYNTAX_ERROR = "syntax-error"
VALID = "valid"
VALID_OTHER = "valid-other-error"
UNKNOWN = "unknown"

CONTROLS = (("SELECT 1", VALID), ("SELEC 1", SYNTAX_ERROR))

_PARSE_ERROR = re.compile(r"PARSE_SYNTAX_ERROR|\[PARSE_")
_TRANSIENT = re.compile(
    r"timed? ?out|temporar|unavailable|rate limit|429|50[0-4]|connection|reset by peer|EOF",
    re.I,
)
_RUNNING = ("PENDING", "RUNNING")


class TransientError(RuntimeError):
    """A client error worth retrying (network, throttling, 5xx)."""


class CliError(RuntimeError):
    """A client error that is not worth retrying (auth, bad request)."""


def classify(state: str, message: str | None) -> str:
    """Turn a statement's final state and error message into a verdict."""
    if state == "SUCCEEDED":
        return VALID
    if state == "FAILED":
        return SYNTAX_ERROR if _PARSE_ERROR.search(message or "") else VALID_OTHER
    return UNKNOWN


def explain_statement(sql: str) -> str:
    """The only text ever sent: the statement behind EXPLAIN."""
    body = sql.strip().rstrip(";").strip()
    if not body:
        raise ValueError("empty statement")
    if _has_inner_semicolon(body):
        raise ValueError("more than one statement: send one statement at a time")
    return f"EXPLAIN {body}"


def _has_inner_semicolon(sql: str) -> bool:
    """True for a semicolon outside quotes and comments (a second statement)."""
    i, n, quote = 0, len(sql), None
    while i < n:
        ch = sql[i]
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"`":
            quote = ch
        elif sql.startswith("--", i):
            i = sql.find("\n", i)
            if i == -1:
                return False
        elif sql.startswith("/*", i):
            i = sql.find("*/", i + 2)
            if i == -1:
                return False
        elif ch == ";":
            return True
        i += 1
    return False


def databricks_cli(args: list[str]) -> dict:
    """Run `databricks api ...` and return the parsed JSON body."""
    try:
        proc = subprocess.run(
            ["databricks", "api", *args], capture_output=True, text=True, timeout=120
        )
    except subprocess.TimeoutExpired as error:
        raise TransientError(f"cli timed out: {error}") from error
    if proc.returncode != 0:
        text = (proc.stderr or proc.stdout).strip()
        raise (TransientError if _TRANSIENT.search(text) else CliError)(text[:300])
    try:
        return json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as error:
        raise TransientError(f"unparseable response: {proc.stdout[:100]!r}") from error


Cli = Callable[[list[str]], dict]


def _retrying(call: Callable[[], dict], retries: int, sleep: Callable[[float], None]) -> dict:
    for attempt in range(retries + 1):
        try:
            return call()
        except TransientError:
            if attempt == retries:
                raise
            sleep(min(2.0 ** attempt, 10.0))
    raise AssertionError("unreachable")


def check_statement(
    sql: str,
    profile: str,
    warehouse: str,
    cli: Cli = databricks_cli,
    retries: int = 3,
    max_polls: int = 30,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Run one statement through EXPLAIN and return its verdict record."""
    body = json.dumps(
        {
            "warehouse_id": warehouse,
            "statement": explain_statement(sql),
            "wait_timeout": "50s",
            "on_wait_timeout": "CONTINUE",
            "disposition": "INLINE",
            "format": "JSON_ARRAY",
        }
    )
    reply = _retrying(
        lambda: cli(["post", "/api/2.0/sql/statements", "-p", profile, "--json", body]),
        retries,
        sleep,
    )
    statement_id = reply.get("statement_id")
    polls = 0
    while (reply.get("status") or {}).get("state") in _RUNNING and polls < max_polls:
        polls += 1
        sleep(2.0)
        reply = _retrying(
            lambda: cli(["get", f"/api/2.0/sql/statements/{statement_id}", "-p", profile]),
            retries,
            sleep,
        )
    status = reply.get("status") or {}
    state = status.get("state", "UNKNOWN")
    message = (status.get("error") or {}).get("message")
    return {
        "sql": sql,
        "verdict": classify(state, message),
        "state": state,
        "error": message,
    }


def run_controls(check: Callable[[str], dict]) -> list[dict]:
    """Run both controls; each result carries ok=True when it behaved."""
    out = []
    for sql, expected in CONTROLS:
        result = dict(check(sql))
        result["expected"] = expected
        result["ok"] = result["verdict"] == expected
        out.append(result)
    return out


def read_statements(path: str) -> list[str]:
    text = open(path, encoding="utf-8").read()
    if text.lstrip().startswith("["):
        items = json.loads(text)
        if not all(isinstance(s, str) for s in items):
            raise SystemExit("a JSON statement file must be a list of strings")
        return [s for s in items if s.strip()]
    return [line for line in text.splitlines() if line.strip()]


def run(
    statements: list[str],
    check: Callable[[str], dict],
    concurrency: int = 4,
    out=sys.stdout,
) -> int:
    """Controls first, then the statements; JSON lines in input order."""
    controls = run_controls(check)
    for c in controls:
        print(json.dumps({"control": True, **c}), file=out)
    if not all(c["ok"] for c in controls):
        print("controls failed: verdicts would be meaningless; nothing else run", file=sys.stderr)
        return 2
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        for result in pool.map(check, statements):
            print(json.dumps(result), file=out)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--profile", required=True, help="Databricks CLI profile (never auto-selected)")
    ap.add_argument("--warehouse", required=True, help="SQL warehouse id")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("statements", help="file: one statement per line, or a JSON list")
    args = ap.parse_args(argv)
    statements = read_statements(args.statements)

    def check(sql: str) -> dict:
        return check_statement(sql, args.profile, args.warehouse)

    return run(statements, check, args.concurrency)


if __name__ == "__main__":
    raise SystemExit(main())
