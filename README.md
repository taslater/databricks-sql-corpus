# databricks-sql-corpus

A corpus of published Databricks SQL, and a harness that measures
[SQLFluff](https://github.com/sqlfluff/sqlfluff) against it.

Every file SQLFluff cannot parse is a candidate bug in its Databricks dialect.
This finds them, groups them by construct, and checks that fixes contributed
upstream do not make SQLFluff accept invalid SQL in exchange.

## What it has found

Nineteen bugs in SQLFluff's Databricks support, found by running the corpus
and grouping the failures by construct. Thirteen have pull requests upstream,
five of them merged; six more are recorded in `docs/gaps.md` without one
yet.

Recall over the corpus, before and after. Statements Databricks itself rejects
are excluded, which leaves 863 files:

| source | SQLFluff 4.3.0 | SQLFluff 4.5.0 |
| --- | ---: | ---: |
| `dbx-learn-databricks` | 13/46 — 28.3% | **46/46 — 100%** |
| `dbx-dlt-notebooks` | 15/19 — 78.9% | **19/19 — 100%** |
| `dbx-lakeflow-connector` | 51/53 — 96.2% | **53/53 — 100%** |
| **valid sources** | 505/559 — 90.3% | **552/559 — 98.7%** |
| **all sources** | 732/863 — 84.8% | **773/863 — 89.6%** |

Reference conformance moved with it. The doc-derived corpus now carries 1277
scored cases over 210 reference pages: released 4.3.0 accepts 511 of the 861
must-parse cases and 4.5.0 accepts 674 of 860. Rejection over the scraped corpus held at
100% throughout — the fixes widened what SQLFluff accepts without letting invalid
SQL through, which is the trade the mutation corpus exists to check.

One source moved the other way. `spark-sql-tests` went from 74.7% to 72.7%,
because upstream tightened empty-parenthesis handling and six of those files
are Spark's own labelled *negative* cases (the 4.5.0 figure is unchanged). Recall scores a parser getting
stricter-and-more-correct as a loss. That is the metric's known blind spot,
not a regression.

## Why this exists

It started as an ANTLR parser, built from Spark's `SqlBase` grammar because
SQLFluff appeared not to cover Databricks SQL. Measured head to head, SQLFluff
scored **59/59** on its own Databricks fixtures and the parser here scored
**36/59** — and the advantage this project genuinely had turned out to be
notebook preprocessing, not parsing. So the parser was deleted and the effort
went into fixing SQLFluff instead of competing with it.

`docs/design-notes.md` keeps the reasoning from the parser era.

## Quick start

```bash
make venv
make corpus-fetch     # ~22 MB from 14 pinned public repositories
make corpus           # recall + rejection + reference conformance
make gaps             # failures grouped by construct
make diff             # advisory: sqlfluff vs sqlglot disagreements (not scored)
make reference        # doc-derived cases only -- no fetched corpus needed
make reference-gaps   # just the divergences, shaped for docs/gaps.md
```

`make diff` is triage only: the reference corpus stays the oracle and nothing
it prints is scored. Its limits are documented in `docs/sqlglot-plan.md`.

To measure an **unmerged** SQLFluff branch, install a fork checkout over the
release:

```bash
.venv/bin/pip install -e ../sqlfluff
make gaps
```

Nothing needs Java, a Databricks workspace, or network access at measurement
time.

## What it reports

**Recall** — how much valid SQL SQLFluff accepts. A miss is a false positive:
CI blocks a merge request that was fine. This is the number that decides
whether the tool is deployable.

**Rejection** — how much invalid SQL it catches. A miss is a false negative:
broken SQL sails through review. Measured by mutating corpus SQL into forms
that are invalid on structural grounds — unbalanced parentheses, unterminated
literals, doubled punctuation — which no keyword rule can rescue.

Recall matters more. A linter that blocks good work gets uninstalled; one that
misses a bug gets a second look at review.

A corpus of only-valid SQL cannot distinguish a good parser from one that
accepts everything, which is why both numbers exist.

**Reference conformance** — a third number, from `corpus/reference/`: cases
transcribed from the Databricks SQL reference, each `must-parse` or
`must-reject` and citing the page and anchor it came from. The scraped corpus
samples what people publish, not what the dialect allows, so a construct no
file uses — and any partial form of it — is invisible to recall and to
mutation. This is the corpus that catches those, and the one that would have
caught the `REPLACE USING (…) SEQUENCE BY …` defect before it merged.

## The corpus

867 files across 14 sources, each pinned to an exact commit: Apache Spark's
SQL test suites and its TPC-DS / TPC-H / SSB queries, SQLFluff's own
`databricks` and `sparksql` dialect fixtures, and real published Databricks
work — Databricks' own Delta Live Tables and developer-relations notebooks, a
Lakeflow connector project, a published book's companion code, and public
teaching material.

The cache is not committed: every source is reproducible from
`src/dbsqlparse/corpus/sources.py`. `corpus/reports/baseline.json` is
committed, so a change in accuracy shows up in a diff, including case-by-case
reference conformance.

`corpus/reference/` is committed, because it is not scraped from anywhere: it
is a small set of cases written from the
[SQL reference](https://docs.databricks.com/aws/en/sql/language-manual/), one
file per page, with the anchor and production recorded so a reviewer can check
the transcription against the doc.

## Contributing upstream

`docs/gaps.md` is the queue — each entry a construct with a minimal repro
verified against SQLFluff `main`, plus the pull requests already open.

## Licence

Apache-2.0. The corpus itself is third-party work under its own licences,
fetched on demand and never redistributed; see `NOTICE`.
