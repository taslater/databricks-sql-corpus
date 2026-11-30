"""The live oracle script, with the Databricks CLI mocked: no network here."""
import importlib.util
import io
import json
import pathlib

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "explain_oracle", pathlib.Path(__file__).resolve().parents[1] / "scripts" / "explain_oracle.py"
)
oracle = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(oracle)


def reply(state, message=None, statement_id="s1"):
    status = {"state": state}
    if message:
        status["error"] = {"message": message}
    return {"statement_id": statement_id, "status": status}


class FakeCli:
    """Answers by the statement text; records every call."""

    def __init__(self, by_sql=None, script=None):
        self.by_sql = by_sql or {}
        self.script = list(script or [])
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        if self.script:
            item = self.script.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        body = json.loads(args[args.index("--json") + 1])
        sql = body["statement"].removeprefix("EXPLAIN ")
        return self.by_sql[sql]


def no_sleep(_):
    pass


@pytest.mark.parametrize(
    "state, message, verdict",
    [
        ("SUCCEEDED", None, "valid"),
        ("FAILED", "[PARSE_SYNTAX_ERROR] Syntax error at or near 'x'", "syntax-error"),
        ("FAILED", "[PARSE_EMPTY_STATEMENT] Syntax error", "syntax-error"),
        ("FAILED", "[TABLE_OR_VIEW_NOT_FOUND] The table t cannot be found", "valid-other-error"),
        ("FAILED", None, "valid-other-error"),
        ("CANCELED", None, "unknown"),
        ("RUNNING", None, "unknown"),
    ],
)
def test_classify(state, message, verdict):
    assert oracle.classify(state, message) == verdict


def test_only_explain_is_sent():
    cli = FakeCli({"SELECT 1": reply("SUCCEEDED")})
    oracle.check_statement("SELECT 1;", "p", "w", cli=cli, sleep=no_sleep)
    (call,) = cli.calls
    assert call[:2] == ["post", "/api/2.0/sql/statements"]
    assert call[call.index("-p") + 1] == "p"
    body = json.loads(call[call.index("--json") + 1])
    assert body["statement"] == "EXPLAIN SELECT 1"
    assert body["warehouse_id"] == "w" and body["on_wait_timeout"] == "CONTINUE"
    with pytest.raises(ValueError):
        oracle.explain_statement("  ;  ")
    # a second statement is refused; a semicolon in a string or comment is fine
    with pytest.raises(ValueError):
        oracle.explain_statement("SELECT 1; DROP TABLE t")
    assert oracle.explain_statement("SELECT 'a;b' /* c; */\n") == "EXPLAIN SELECT 'a;b' /* c; */"


def test_polls_while_running_then_classifies():
    cli = FakeCli(script=[reply("PENDING"), reply("RUNNING"), reply("FAILED", "[PARSE_SYNTAX_ERROR] x")])
    result = oracle.check_statement("bad", "p", "w", cli=cli, sleep=no_sleep)
    assert result["verdict"] == "syntax-error"
    assert [c[0] for c in cli.calls] == ["post", "get", "get"]
    assert cli.calls[1][1] == "/api/2.0/sql/statements/s1"


def test_polling_is_bounded():
    cli = FakeCli(script=[reply("PENDING")] * 50)
    result = oracle.check_statement("slow", "p", "w", cli=cli, max_polls=3, sleep=no_sleep)
    assert result["verdict"] == "unknown" and len(cli.calls) == 4


def test_transient_errors_are_retried_a_bounded_number_of_times():
    cli = FakeCli(script=[oracle.TransientError("503"), reply("SUCCEEDED")])
    assert oracle.check_statement("s", "p", "w", cli=cli, sleep=no_sleep)["verdict"] == "valid"
    cli = FakeCli(script=[oracle.TransientError("503")] * 10)
    with pytest.raises(oracle.TransientError):
        oracle.check_statement("s", "p", "w", cli=cli, retries=2, sleep=no_sleep)
    assert len(cli.calls) == 3


def test_permanent_errors_are_not_retried():
    cli = FakeCli(script=[oracle.CliError("401 unauthorized")])
    with pytest.raises(oracle.CliError):
        oracle.check_statement("s", "p", "w", cli=cli, sleep=no_sleep)
    assert len(cli.calls) == 1


def _good():
    return {
        "SELECT 1": reply("SUCCEEDED"),
        "SELEC 1": reply("FAILED", "[PARSE_SYNTAX_ERROR] near 'SELEC'"),
    }


def test_controls_pass_then_statements_run_in_order():
    by_sql = {**_good(), "GRANT x": reply("FAILED", "[PARSE_SYNTAX_ERROR] y"), "OPTIMIZE t": reply("FAILED", "[TABLE_OR_VIEW_NOT_FOUND]")}
    cli = FakeCli(by_sql)
    out = io.StringIO()
    check = lambda sql: oracle.check_statement(sql, "p", "w", cli=cli, sleep=no_sleep)  # noqa: E731
    code = oracle.run(["GRANT x", "OPTIMIZE t"], check, concurrency=2, out=out)
    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    assert code == 0
    assert [bool(r.get("control")) for r in lines] == [True, True, False, False]
    assert [r["verdict"] for r in lines[2:]] == ["syntax-error", "valid-other-error"]


@pytest.mark.parametrize("broken", ["SELECT 1", "SELEC 1"])
def test_a_misbehaving_control_stops_everything(broken):
    by_sql = _good()
    by_sql[broken] = (
        reply("FAILED", "[PARSE_SYNTAX_ERROR] x") if broken == "SELECT 1" else reply("SUCCEEDED")
    )
    cli = FakeCli(by_sql)
    check = lambda sql: oracle.check_statement(sql, "p", "w", cli=cli, sleep=no_sleep)  # noqa: E731
    out = io.StringIO()
    assert oracle.run(["SELECT 2"], check, out=out) == 2
    assert not any("SELECT 2" in c[-1] for c in cli.calls)


def test_profile_and_warehouse_are_required():
    with pytest.raises(SystemExit):
        oracle.main(["statements.txt"])
    with pytest.raises(SystemExit):
        oracle.main(["--profile", "p", "statements.txt"])


def test_read_statements_lines_and_json(tmp_path):
    (tmp_path / "a.txt").write_text("SELECT 1\n\nSELECT 2\n")
    (tmp_path / "b.json").write_text('["SELECT 1;\\nSELECT 2", ""]')
    assert oracle.read_statements(str(tmp_path / "a.txt")) == ["SELECT 1", "SELECT 2"]
    assert oracle.read_statements(str(tmp_path / "b.json")) == ["SELECT 1;\nSELECT 2"]
