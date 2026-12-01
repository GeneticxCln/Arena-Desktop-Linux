---
name: code-graph
description: Navigate unfamiliar code, trace cross-file callers/overrides, and check change blast radius using Arena's local code graph before editing.
tools: graph_context, graph_search, graph_neighbors, graph_impact, graph_read, read_file, search
---

# Code graph navigation and impact analysis

Use the local code-graph tools alongside `search` and `read_file` whenever a
question crosses file boundaries. The graph is persisted in SQLite under
`.arena-artifacts/codegraph.db` and refreshes automatically after every
`write_file`, `edit_file`, or `delete`.

## When to use which tool

- **Starting on a bug report, feature request, or unfamiliar symbol/file:**
  call `graph_context` first (`<issue>...</issue>` for task text, or
  `<target>SymbolOrFile</target>`, or `<target>path:line</target>` right after
  an edit to inspect callers and tests nearby).
- **Finding where a symbol is defined (not every text mention):**
  call `graph_search` (`<term>Name</term>`). Definitions come first and tests
  are hidden by default (`<include_tests>true</include_tests>` to include them).
- **Tracing relationships across files:**
  call `graph_neighbors` with `<relation>` set to `callers`, `callees`,
  `imports`, `imported_by`, or `overrides`. Rows carry `site=` and `snippet=`
  so you do not need a follow-up grep.
- **Checking blast radius before refactoring or changing a signature:**
  call `graph_impact` (`<target>Name</target>`, `<depth>2</depth>`). Review
  the risk level, affected subsystems, and listed test files before editing.
- **Reading a symbol's source without knowing its file:**
  call `graph_read` (`<symbol>Class.method</symbol>`). Output is capped at 400
  lines; pass the returned `next=` cursor back to `<symbol>` only if you need
  more.

## When NOT to use the graph

- Do not use graph tools for literal strings, error messages, regexes, config
  keys, or lines in a file you already have open: `search` and `read_file` are
  faster and exact.

## Reading compact records and handling edge cases

- **Ambiguity notices:** When a name matches multiple symbols, the graph
  answers candidate #1 and prints `diagnostic code=ambiguous_target` followed by
  numbered `candidate n=1..N` rows. Re-run with `<pick>N</pick>` or
  `<path>subdir</path>` only if candidate #1 was not the one you meant.
- **Pagination:** If a header reports `shown < total` with
  `diagnostic code=results_truncated next_offset=N`, pass `<offset>N</offset>`
  only when you need the remaining rows.
- **Method signature changes:** Always run `graph_neighbors` with
  `<relation>overrides</relation>` AND `graph_impact` before changing
  parameters or return types on a method in a class hierarchy.
- **Honest limits:** Static AST/structural edges do not resolve dynamic
  reflection, callbacks passed through untyped dicts, or external libraries.
  Check `unresolved_calls` notes and verify high-risk renames with `search`.
