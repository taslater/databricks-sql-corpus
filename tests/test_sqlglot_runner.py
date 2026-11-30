"""SqlglotRunner preprocessing, with known-bad controls.

The runner is advisory, but a harness bug that makes failure look like success
is the failure this repo guards against, so every "now parses" case is paired
with something that must still fail.
"""
import pytest

pytest.importorskip("sqlglot")

from dbsqlparse.corpus.runners import SqlglotRunner  # noqa: E402


@pytest.fixture(scope="module")
def runner():
    return SqlglotRunner()


def test_widget_statement_parses_after_preprocessing(runner):
    assert runner.check("SELECT * FROM ${catalog}.sales.orders", "x.sql").ok


def test_notebook_markup_and_magic_cells_are_ignored(runner):
    text = (
        "-- Databricks notebook source\n"
        "-- MAGIC %md\n-- MAGIC # Title\n\n"
        "-- COMMAND ----------\n\n"
        "SELECT 1\n"
    )
    assert runner.check(text, "nb.sql").ok


def test_known_bad_control_still_fails(runner):
    assert not runner.check("SELECT a FROM ((t", "x.sql").ok


def test_error_line_points_into_the_original_file(runner):
    text = (
        "-- Databricks notebook source\n"
        "SELECT 1\n\n"
        "-- COMMAND ----------\n\n"
        "SELECT a +\n"
    )
    result = runner.check(text, "nb.sql")
    assert not result.ok
    assert result.line is not None and result.line >= 5


def test_command_fallback_still_fails(runner):
    # sqlglot 30.35.0 models OPTIMIZE; these still fall back to a Command
    for sql in ("VACUUM t", "CREATE CATALOG c"):
        result = runner.check(sql, "x.sql")
        assert not result.ok, sql
        assert "Command" in (result.message or "")
