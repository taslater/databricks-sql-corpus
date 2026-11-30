"""Corpus exclusions: published SQL that Databricks rejects.

`corpus/exclusions.yml` lists statements (or whole files) in the "valid"
remote sources that a Databricks SQL warehouse rejects with
PARSE_SYNTAX_ERROR, each with the evidence. This module loads it strictly and
applies it in one place, `apply_exclusions`, which the harness uses for every
read of corpus text so recall, the mutation seeds and the differential all see
the same SQL.

Strictness mirrors reference.py: a mistyped entry that loaded silently would
make the corpus agree with the mistake. Unknown keys, an unknown reason or
source, duplicates, and an entry with neither or both of `whole_file` and
`statements` are load errors. At run time a statement that is no longer found
in its file (the pin moved) is an error rather than a silent no-op.
"""
from __future__ import annotations

import pathlib
import re
from dataclasses import dataclass

import yaml

from .sources import REMOTE_SOURCES

EXCLUSIONS_PATH = pathlib.Path(__file__).resolve().parents[3] / "corpus" / "exclusions.yml"

REASONS = ("placeholder", "not-databricks", "fragment", "invalid")
_ENTRY_KEYS = {"source", "path", "reason", "checked", "whole_file", "statements"}
_STATEMENT_KEYS = {"sql", "error"}
# A statement ends at its semicolon or at the end of the file. Requiring that
# boundary keeps a statement that is a prefix of a longer one (`... bucket(16,
# id)` vs `... bucket(16, id) AS shard`) from matching inside it.
# A notebook cell separator ends a statement too (cells need no semicolon).
_END = re.compile(r"[ \t\r\n]*(?:;|(?=--[ \t]*COMMAND[ \t]*-{2,})|\Z)")


class ExclusionError(ValueError):
    """A malformed or stale exclusions file."""


@dataclass(frozen=True)
class StatementExclusion:
    sql: str
    error: str


@dataclass(frozen=True)
class Exclusion:
    source: str
    path: str
    reason: str
    checked: str
    whole_file: bool
    statements: tuple[StatementExclusion, ...]


class Exclusions:
    """The loaded exclusions, indexed by (source, path)."""

    def __init__(self, entries: list[Exclusion] | None = None) -> None:
        self.entries = list(entries or [])
        self._index = {(e.source, e.path): e for e in self.entries}

    def get(self, source: str, path: str) -> Exclusion | None:
        return self._index.get((source, path))

    def for_source(self, source: str) -> list[Exclusion]:
        return [e for e in self.entries if e.source == source]


def load_exclusions(path: pathlib.Path | None = None) -> Exclusions:
    path = path or EXCLUSIONS_PATH
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ExclusionError(f"{path.name}: cannot read: {error}") from error
    except yaml.YAMLError as error:
        raise ExclusionError(f"{path.name}: not valid YAML: {error}") from error
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise ExclusionError(f"{path.name}: expected a list of entries")
    sources = {s.name for s in REMOTE_SOURCES}
    entries: list[Exclusion] = []
    seen: set[tuple[str, str]] = set()
    for i, item in enumerate(raw):
        where = f"{path.name}: entry {i}"
        if not isinstance(item, dict):
            raise ExclusionError(f"{where}: must be a mapping")
        unknown = set(item) - _ENTRY_KEYS
        if unknown:
            raise ExclusionError(f"{where}: unknown keys {sorted(unknown)}")
        for key in ("source", "path", "reason", "checked"):
            if not isinstance(item.get(key), str) or not item[key].strip():
                raise ExclusionError(f"{where}: {key} must be a non-empty string")
        where = f"{path.name}: {item['source']}/{item['path']}"
        if item["source"] not in sources:
            raise ExclusionError(f"{where}: unknown source {item['source']!r}")
        if item["reason"] not in REASONS:
            raise ExclusionError(f"{where}: unknown reason {item['reason']!r}")
        key = (item["source"], item["path"])
        if key in seen:
            raise ExclusionError(f"{where}: duplicate entry")
        seen.add(key)
        whole = item.get("whole_file")
        statements = item.get("statements")
        if (whole is None) == (statements is None):
            raise ExclusionError(f"{where}: needs exactly one of whole_file, statements")
        if whole is not None and whole is not True:
            raise ExclusionError(f"{where}: whole_file must be true")
        parsed: list[StatementExclusion] = []
        if statements is not None:
            if not isinstance(statements, list) or not statements:
                raise ExclusionError(f"{where}: statements must be a non-empty list")
            texts: set[str] = set()
            for s in statements:
                if not isinstance(s, dict) or set(s) != _STATEMENT_KEYS:
                    raise ExclusionError(f"{where}: each statement needs exactly sql and error")
                if not isinstance(s["sql"], str) or not s["sql"].strip():
                    raise ExclusionError(f"{where}: sql must be a non-empty string")
                if not isinstance(s["error"], str) or not s["error"].strip():
                    raise ExclusionError(f"{where}: error must be a non-empty string")
                if s["sql"] in texts:
                    raise ExclusionError(f"{where}: duplicate statement {s['sql'][:40]!r}")
                texts.add(s["sql"])
                parsed.append(StatementExclusion(s["sql"], s["error"]))
        entries.append(
            Exclusion(
                item["source"], item["path"], item["reason"], item["checked"],
                bool(whole), tuple(parsed),
            )
        )
    return Exclusions(entries)


def _blank(text: str) -> str:
    """Replace every character but newlines with a space."""
    return re.sub(r"[^\n]", " ", text)


def apply_statement_exclusions(
    text: str, entry: Exclusion, where: str = ""
) -> tuple[str, int]:
    """Blank each excluded statement and its semicolon; newlines are kept.

    Returns the new text and the number of statements blanked. A statement
    that is not found exactly once is an error: not found means the exclusion
    is stale, found twice means it is ambiguous.
    """
    label = where or f"{entry.source}/{entry.path}"
    spans: list[tuple[int, int]] = []
    for stmt in entry.statements:
        found: list[tuple[int, int]] = []
        start = text.find(stmt.sql)
        while start != -1:
            end = start + len(stmt.sql)
            m = _END.match(text, end)
            if m:
                found.append((start, m.end()))
            start = text.find(stmt.sql, start + 1)
        if not found:
            raise ExclusionError(
                f"stale exclusion in {label}: statement not found: {stmt.sql[:60]!r}"
            )
        if len(found) > 1:
            raise ExclusionError(
                f"ambiguous exclusion in {label}: statement found {len(found)} times: "
                f"{stmt.sql[:60]!r}"
            )
        spans.append(found[0])
    pieces: list[str] = []
    last = 0
    for start, end in sorted(spans):
        pieces.append(text[last:start])
        pieces.append(_blank(text[start:end]))
        last = end
    pieces.append(text[last:])
    return "".join(pieces), len(spans)
