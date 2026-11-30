"""The exclusions loader is strict, and a stale entry is an error."""
import pathlib
import textwrap

import pytest

from dbsqlparse.corpus.exclusions import (
    Exclusion,
    ExclusionError,
    Exclusions,
    StatementExclusion,
    apply_statement_exclusions,
    load_exclusions,
)
from dbsqlparse.corpus.harness import SourceReport, run_source
from dbsqlparse.corpus.runners import CheckResult
from dbsqlparse.corpus.sources import REMOTE_SOURCES

SRC = REMOTE_SOURCES[0].name


def _load(tmp_path, body: str):
    f = tmp_path / "exclusions.yml"
    f.write_text(textwrap.dedent(body))
    return load_exclusions(f)


def _entry(*sqls: str, whole=False) -> Exclusion:
    return Exclusion(
        SRC, "a.sql", "invalid", "2026-11-29", whole,
        tuple(StatementExclusion(s, "e") for s in sqls),
    )


def test_committed_file_loads():
    assert load_exclusions().entries


def test_valid_entries_load(tmp_path):
    ex = _load(tmp_path, f"""
        - source: {SRC}
          path: a.sql
          reason: invalid
          checked: '2026-11-29'
          whole_file: true
        - source: {SRC}
          path: b.sql
          reason: placeholder
          checked: '2026-11-29'
          statements:
            - {{sql: "SELECT <x>", error: "PARSE_SYNTAX_ERROR"}}
    """)
    assert ex.get(SRC, "a.sql").whole_file
    assert ex.get(SRC, "b.sql").statements[0].sql == "SELECT <x>"
    assert ex.get(SRC, "c.sql") is None


@pytest.mark.parametrize(
    "extra, message",
    [
        ("whole_file: true\n  bogus: 1", "unknown keys"),
        ("", "exactly one"),
        ("whole_file: true\n  statements: [{sql: a, error: b}]", "exactly one"),
        ("whole_file: false", "must be true"),
        ("statements: []", "non-empty"),
        ("statements: [{sql: a}]", "sql and error"),
        ("statements: [{sql: a, error: b}, {sql: a, error: c}]", "duplicate statement"),
    ],
)
def test_malformed_entries_are_errors(tmp_path, extra, message):
    body = (
        f"- source: {SRC}\n  path: a.sql\n  reason: invalid\n"
        f"  checked: '2026-11-29'\n  {extra}\n"
    )
    f = tmp_path / "x.yml"
    f.write_text(body)
    with pytest.raises(ExclusionError, match=message):
        load_exclusions(f)


def test_unknown_reason_is_an_error(tmp_path):
    f = tmp_path / "x.yml"
    f.write_text(
        f"- {{source: {SRC}, path: a.sql, reason: opinion, checked: d, whole_file: true}}\n"
    )
    with pytest.raises(ExclusionError, match="unknown reason"):
        load_exclusions(f)


def test_unknown_source_and_duplicates_are_errors(tmp_path):
    f = tmp_path / "x.yml"
    f.write_text(
        "- {source: nope, path: a.sql, reason: invalid, checked: d, whole_file: true}\n"
    )
    with pytest.raises(ExclusionError, match="unknown source"):
        load_exclusions(f)
    one = f"- {{source: {SRC}, path: a.sql, reason: invalid, checked: d, whole_file: true}}\n"
    f.write_text(one + one)
    with pytest.raises(ExclusionError, match="duplicate entry"):
        load_exclusions(f)


def test_blanking_keeps_newlines_and_takes_the_semicolon():
    text = "SELECT 1;\n-- c\nBAD one\n  two ;\nSELECT 2;\n"
    new, n = apply_statement_exclusions(text, _entry("-- c\nBAD one\n  two"))
    assert n == 1
    assert len(new) == len(text) and new.count("\n") == text.count("\n")
    assert new.startswith("SELECT 1;") and new.endswith("SELECT 2;\n")
    assert "BAD" not in new and new.count(";") == 2


def test_prefix_of_a_longer_statement_does_not_match_inside_it():
    text = "ALTER x ADD f(1);\nALTER x ADD f(1) AS s;\n"
    new, _ = apply_statement_exclusions(text, _entry("ALTER x ADD f(1)"))
    assert new.splitlines()[1] == "ALTER x ADD f(1) AS s;"


def test_notebook_cell_and_end_of_file_end_a_statement():
    text = "OPTIMIZE <t>\n\n-- COMMAND ----------\n\nVACUUM <t>"
    new, n = apply_statement_exclusions(text, _entry("OPTIMIZE <t>", "VACUUM <t>"))
    assert n == 2 and "OPTIMIZE" not in new and "VACUUM" not in new
    assert "-- COMMAND" in new


def test_stale_and_ambiguous_statements_are_errors():
    with pytest.raises(ExclusionError, match="stale"):
        apply_statement_exclusions("SELECT 1;", _entry("SELECT 2"))
    with pytest.raises(ExclusionError, match="ambiguous"):
        apply_statement_exclusions("SELECT 1;\nSELECT 1;", _entry("SELECT 1"))


class _Always:
    name = "fake"

    def __init__(self, ok_fn):
        self.ok_fn = ok_fn
        self.seen = []

    def check(self, text, path):
        self.seen.append(text)
        return CheckResult(self.ok_fn(text))


def test_run_source_applies_exclusions_and_counts(tmp_path):
    source = REMOTE_SOURCES[0]
    (tmp_path / "a.sql").write_text("SELECT 1;\nBAD;\nSELECT 2;\n")
    (tmp_path / "gone.sql").write_text("not sql at all")
    ex = Exclusions([
        Exclusion(source.name, "a.sql", "invalid", "d", False, (StatementExclusion("BAD", "e"),)),
        Exclusion(source.name, "gone.sql", "invalid", "d", True, ()),
    ])
    runner = _Always(lambda text: "BAD" not in text)
    report: SourceReport = run_source(source, tmp_path, runner, exclusions=ex)
    assert report.total == 1 and report.passed == 1
    assert report.skipped_invalid == 1 and report.excluded_statements == 1
    assert runner.seen == ["SELECT 1;\n    \nSELECT 2;\n"]
    # control: without the exclusion the same file fails
    plain = run_source(source, tmp_path, _Always(lambda t: "BAD" not in t), exclusions=Exclusions())
    assert plain.total == 2 and plain.passed == 1  # a.sql fails


def test_missing_whole_file_is_an_error(tmp_path):
    source = REMOTE_SOURCES[0]
    ex = Exclusions([Exclusion(source.name, "missing.sql", "invalid", "d", True, ())])
    with pytest.raises(ExclusionError, match="does not exist"):
        run_source(source, tmp_path, _Always(lambda t: True), exclusions=ex)
