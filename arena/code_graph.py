"""
Native local code-graph engine for Arena Desktop.

Zero external dependencies: uses Python's standard library (``ast``, ``sqlite3``,
``re``, ``hashlib``, ``math``) to parse workspace files into a persistent,
workspace-scoped SQLite graph of files, symbols, containment, imports,
inheritance, and call sites, persisted at ``<workspace>/.arena-artifacts/codegraph.db``.

Architectural inspiration:
    Clean-room Python implementation inspired by the public architecture,
    5-tool core surface (context, search, neighbors, impact, read), token-minimal
    ``llm`` wire format, file role classification, and lexical-first BM25 +
    bounded graph issue ranking of Ix (https://github.com/ix-infrastructure/Ix,
    Apache-2.0, Copyright 2026 Ix Infrastructure Inc.). No code was copied from Ix;
    no Docker, ArangoDB, or Node.js runtime is required.
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import threading
import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

SCHEMA_VERSION = "1"
EXTRACTOR_VERSION = "arena-ast/1.1"
DB_REL_PATH = Path(".arena-artifacts") / "codegraph.db"
MAX_FILE_BYTES = 1_000_000
MAX_BM25_BYTES = 200_000
MAX_READ_LINES = 400
MAX_UNRESOLVED_CALLS = 20
MAX_SNIPPET_CHARS = 160

SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    ".next", ".nuxt", "dist", "build", "out", "target", "coverage",
    ".arena-artifacts", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    ".tox", ".eggs", ".cache", ".gradle", ".idea", ".vscode",
    "vendor", "third_party", "extern",
})

EXT_LANGUAGE: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".cs": "csharp",
    ".scala": "scala",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".rb": "ruby",
    ".php": "php",
    ".sh": "bash",
    ".bash": "bash",
    ".zsh": "bash",
}

CODE_ROLES_PRODUCTION = frozenset({"production"})
NON_PRODUCTION_ROLES = frozenset({"test", "fixture", "generated", "external", "tooling"})
CONTAINER_KINDS = frozenset({"file", "class", "interface", "trait"})
TYPE_KINDS = frozenset({"class", "interface", "trait"})

_SHARED_BUILTINS = frozenset({
    "if", "for", "while", "switch", "catch", "return", "throw", "yield", "await",
    "new", "delete", "typeof", "instanceof", "void", "this", "self", "super",
    "true", "false", "null", "undefined", "none", "println", "printf", "sizeof",
})

_PYTHON_BUILTINS = _SHARED_BUILTINS | frozenset({
    "print", "len", "range", "int", "str", "float", "bool", "bytes", "bytearray",
    "list", "dict", "set", "frozenset", "tuple", "object", "type", "isinstance",
    "issubclass", "super", "property", "classmethod", "staticmethod", "enumerate",
    "zip", "map", "filter", "sorted", "reversed", "any", "all", "min", "max", "sum",
    "open", "repr", "ascii", "chr", "ord", "abs", "round", "pow", "divmod", "hash",
    "id", "callable", "iter", "next", "vars", "dir", "getattr", "setattr", "hasattr",
    "delattr", "format", "input", "eval", "exec", "compile", "globals", "locals",
    "Exception", "ValueError", "TypeError", "KeyError", "IndexError", "AttributeError",
    "RuntimeError", "OSError", "FileNotFoundError", "PermissionError", "NotImplementedError",
    "StopIteration", "LookupError", "NotADirectoryError", "IsADirectoryError",
})

_JS_BUILTINS = _SHARED_BUILTINS | frozenset({
    "console", "log", "warn", "error", "debug", "info", "require", "import",
    "Promise", "Array", "Object", "String", "Number", "Boolean", "JSON", "Math",
    "Date", "Error", "TypeError", "RangeError", "Map", "Set", "WeakMap", "WeakSet",
    "Symbol", "RegExp", "BigInt", "URL", "URLSearchParams", "FormData", "Headers",
    "Request", "Response", "AbortController", "TextEncoder", "TextDecoder",
    "setTimeout", "setInterval", "clearTimeout", "clearInterval", "fetch",
    "parseInt", "parseFloat", "isNaN", "isFinite", "encodeURIComponent", "decodeURIComponent",
    "push", "pop", "shift", "unshift", "slice", "splice", "concat", "join", "split",
    "map", "filter", "reduce", "forEach", "find", "some", "every", "includes", "indexOf",
    "keys", "values", "entries", "assign", "freeze", "create", "from", "isArray",
    "then", "catch", "finally", "resolve", "reject", "all", "race", "allSettled",
    "toString", "valueOf", "trim", "replace", "match", "test", "exec", "startsWith",
    "endsWith", "toLowerCase", "toUpperCase", "hasOwnProperty", "getElementById",
    "querySelector", "querySelectorAll", "addEventListener", "removeEventListener",
    "createElement", "appendChild", "setAttribute", "getAttribute",
})

_BUILTINS_BY_LANG: dict[str, frozenset[str]] = {
    "python": _PYTHON_BUILTINS,
    "javascript": _JS_BUILTINS,
    "typescript": _JS_BUILTINS,
}

# Ultra-common stdlib/container method names excluded from untyped instance-receiver fallback
_COMMON_STDLIB_METHODS = frozenset({
    "get", "set", "items", "keys", "values", "update", "append", "extend", "pop",
    "clear", "copy", "strip", "lstrip", "rstrip", "split", "rsplit", "join",
    "replace", "lower", "upper", "startswith", "endswith", "encode", "decode",
    "format", "read", "write", "close", "seek", "tell", "flush", "exists",
    "is_file", "is_dir", "mkdir", "unlink", "stat", "match", "search", "sub",
    "findall", "finditer", "group", "groups", "start", "end", "add", "remove",
    "discard", "sort", "reverse", "count", "index", "find", "put", "acquire",
    "release", "wait", "notify", "is_set", "is_alive", "read_text", "write_text",
    "read_bytes", "write_bytes",
})


# ---------------------------------------------------------------------------
# Token-minimal `llm` wire format
# ---------------------------------------------------------------------------

_LLM_QUOTE_RE = re.compile(r'[\s="\\\x00-\x1f]')


def llm_quote(raw: str) -> str:
    """Quote and escape a scalar value so every record stays on a single line."""
    if raw == "":
        return '""'
    if not _LLM_QUOTE_RE.search(raw):
        return raw
    escaped = (
        raw.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def llm_line(record_kind: str, fields: Iterable[tuple[str, Any]]) -> str:
    """Render one newline-free record: ``kind k1=v1 k2="v 2"`` (dropping empty/None)."""
    parts = [record_kind] if record_kind else []
    for key, val in fields:
        if val is None or val == "":
            continue
        if isinstance(val, bool):
            s = "true" if val else "false"
        else:
            s = str(val)
        if s == "":
            continue
        parts.append(f"{key}={llm_quote(s)}")
    return " ".join(parts)


def llm_error(code: str, message: str, extra: Iterable[tuple[str, Any]] = ()) -> str:
    return llm_line("error", [("code", code), ("message", message), *extra])


def _short_id(node_id: str) -> str:
    return node_id[:8]


def _det_id(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _file_sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# File role classification
# ---------------------------------------------------------------------------

_TEST_PATH_RE = re.compile(
    r"(?:^|/)(?:__tests__|tests?|spec|specs|src/test|test/unit|test/integration|[^/]*\.tests?)/",
    re.IGNORECASE,
)
_TEST_FILE_RE = re.compile(
    r"(?:\.(?:test|spec)\.[^.]+$|(?:Tests?|IT)\.(?:java|kt|kts|cs|scala|groovy)$|"
    r"Spec\.(?:scala|groovy|kt|kts)$|_(?:test|spec)\.[^.]+$|^test_[^/]*\.py$|^conftest\.py$)",
    re.IGNORECASE,
)
_FIXTURE_PATH_RE = re.compile(
    r"(?:^|/)(?:fixtures?|__fixtures__|test-fixtures|test/resources|testdata|samples)/",
    re.IGNORECASE,
)
_FIXTURE_FILE_RE = re.compile(
    r"(?:^|[._-])(?:fixtures?|mocks?|stubs?|fakes?|samples?)(?:[._-]|$)",
    re.IGNORECASE,
)
_GENERATED_PATH_RE = re.compile(
    r"(?:^|/)(?:generated|gen|\.gen)/|\.(?:pb|gen)\.[^.]+$|_generated\.[^.]+$|_pb2(?:_grpc)?\.py$",
    re.IGNORECASE,
)
_GENERATED_HEADER_RE = re.compile(
    r"(?:@generated\b|\bDO NOT (?:EDIT|MODIFY)\b|(?:Code |auto-?|automatically )generated (?:by|from)\b)",
    re.IGNORECASE,
)
_EXTERNAL_PATH_RE = re.compile(r"(?:^|/)(?:vendor|third[-_]?party|extern|node_modules)/", re.IGNORECASE)
_TOOLING_PATH_RE = re.compile(r"(?:^|/)(?:scripts?|tools?|ci|\.github|dev)/", re.IGNORECASE)
_TOOLING_FILE_RE = re.compile(
    r"^(?:Makefile|Dockerfile.*|docker-compose.*\.ya?ml|(?:vite|webpack|jest|babel|rollup|eslint)\.config\..*|"
    r"tsconfig.*\.json|setup\.py|conftest\.py)$",
    re.IGNORECASE,
)
_TEST_IMPORT_RE = re.compile(
    r"(?:\bimport\s+(?:pytest|unittest)\b|\bfrom\s+(?:pytest|unittest)\b|"
    r"from\s+['\"](?:jest|vitest|mocha|chai|sinon|@testing-library)|"
    r"\bimport\s+org\.junit\b|\bimport\s+\"testing\")",
)


def classify_file_role(rel_path: str, source: str = "") -> str:
    """Classify a workspace-relative file into production|test|fixture|generated|external|tooling."""
    posix = rel_path.replace("\\", "/").lstrip("/")
    fname = posix.rsplit("/", 1)[-1]
    scores: dict[str, float] = defaultdict(float)

    if _EXTERNAL_PATH_RE.search(posix):
        scores["external"] += 0.9
    if _GENERATED_PATH_RE.search(posix):
        scores["generated"] += 0.7
    if source and _GENERATED_HEADER_RE.search(source[:2048]):
        scores["generated"] += 0.9
    if _FIXTURE_PATH_RE.search(posix):
        scores["fixture"] += 0.8
    if _FIXTURE_FILE_RE.search(fname):
        scores["fixture"] += 0.6
    if _TEST_PATH_RE.search(posix):
        scores["test"] += 0.8
    if _TEST_FILE_RE.search(fname):
        scores["test"] += 0.9
    if source and _TEST_IMPORT_RE.search(source[:4096]):
        scores["test"] += 0.5
    if _TOOLING_PATH_RE.search(posix):
        scores["tooling"] += 0.6
    if _TOOLING_FILE_RE.search(fname):
        scores["tooling"] += 0.7

    best_role = "production"
    best_score = 0.49
    for role in ("fixture", "test", "generated", "external", "tooling"):
        sc = scores.get(role, 0.0)
        if sc > best_score:
            best_score = sc
            best_role = role
    return best_role


def detect_language(rel_path: str) -> str | None:
    posix = rel_path.replace("\\", "/")
    ext = os.path.splitext(posix)[1].lower()
    return EXT_LANGUAGE.get(ext)


# ---------------------------------------------------------------------------
# Parsed AST / structural extraction structures
# ---------------------------------------------------------------------------

@dataclass
class ExtractedSymbol:
    name: str
    qkey: str
    kind: str  # class|interface|trait|function|method|constant
    line_start: int
    line_end: int
    container: str | None = None
    signature: str = ""


@dataclass
class ExtractedImport:
    raw: str
    module: str
    names: list[tuple[str, str]] = field(default_factory=list)  # [(local_name, imported_name)]
    line: int = 1
    level: int = 0  # Python relative import dot count


@dataclass
class ExtractedCall:
    caller_qkey: str  # qkey of enclosing function/method/class, or "" for file level
    callee_name: str
    receiver: str | None = None  # e.g. "self", "mod", "ClassName", or None for bare call
    line: int = 1
    is_super: bool = False


@dataclass
class ExtractedHeritage:
    child_qkey: str
    base_name: str
    line: int = 1


@dataclass
class ParsedFile:
    rel_path: str
    language: str
    role: str
    line_count: int
    symbols: list[ExtractedSymbol] = field(default_factory=list)
    imports: list[ExtractedImport] = field(default_factory=list)
    calls: list[ExtractedCall] = field(default_factory=list)
    heritage: list[ExtractedHeritage] = field(default_factory=list)
    parse_errors: bool = False

    def binding_signature(self) -> str:
        payload = sorted(f"{s.kind}:{s.qkey}" for s in self.symbols)
        payload.extend(sorted(f"imp:{i.module}:{','.join(a for a, _ in i.names)}" for i in self.imports))
        payload.extend(sorted(f"ext:{h.child_qkey}:{h.base_name}" for h in self.heritage))
        return hashlib.sha256("\n".join(payload).encode("utf-8")).hexdigest()[:32]

    def referenced_names(self) -> set[str]:
        refs: set[str] = set()
        for imp in self.imports:
            if imp.module:
                for seg in re.split(r"[/\\.:]+", imp.module):
                    if seg:
                        refs.add(seg)
            for local_name, orig_name in imp.names:
                if orig_name and orig_name != "*":
                    refs.add(orig_name)
                if local_name and local_name != "*":
                    refs.add(local_name)
        for c in self.calls:
            if c.callee_name:
                refs.add(c.callee_name)
            if c.receiver and c.receiver not in ("self", "cls", "this", "super"):
                refs.add(c.receiver)
        for h in self.heritage:
            if h.base_name:
                refs.add(h.base_name.split(".")[-1])
        return refs


# ---------------------------------------------------------------------------
# Python AST Extractor (exact)
# ---------------------------------------------------------------------------

def _py_dotted(node: ast.AST | None) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _py_dotted(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    if isinstance(node, ast.Subscript):
        return _py_dotted(node.value)
    return ""


def _py_sig_line(lines: list[str], lineno: int) -> str:
    if 1 <= lineno <= len(lines):
        raw = lines[lineno - 1].strip()
        return raw[:140]
    return ""


class _PythonExtractor(ast.NodeVisitor):
    def __init__(self, lines: list[str]):
        self.lines = lines
        self.symbols: list[ExtractedSymbol] = []
        self.imports: list[ExtractedImport] = []
        self.calls: list[ExtractedCall] = []
        self.heritage: list[ExtractedHeritage] = []
        self._class_stack: list[str] = []
        self._scope_stack: list[str] = []
        self._locals_stack: list[set[str]] = [set()]

    def _current_caller(self) -> str:
        return self._scope_stack[-1] if self._scope_stack else ""

    def _record_target_names(self, target: ast.AST) -> None:
        if isinstance(target, ast.Name):
            self._locals_stack[-1].add(target.id)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                self._record_target_names(elt)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            mod = alias.name
            local = alias.asname or mod.split(".")[0]
            self.imports.append(ExtractedImport(
                raw=mod, module=mod, names=[(local, "")], line=node.lineno, level=0,
            ))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        mod = node.module or ""
        level = node.level or 0
        raw = ("." * level) + mod
        names = [(alias.asname or alias.name, alias.name) for alias in node.names]
        self.imports.append(ExtractedImport(
            raw=raw, module=mod, names=names, line=node.lineno, level=level,
        ))

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        container = self._class_stack[-1] if self._class_stack else None
        qkey = f"{container}.{node.name}" if container else node.name
        self.symbols.append(ExtractedSymbol(
            name=node.name,
            qkey=qkey,
            kind="class",
            line_start=node.lineno,
            line_end=getattr(node, "end_lineno", None) or node.lineno,
            container=container,
            signature=_py_sig_line(self.lines, node.lineno),
        ))
        for base in node.bases:
            bname = _py_dotted(base)
            if bname and bname not in ("object", "ABC", "Generic", "Protocol"):
                self.heritage.append(ExtractedHeritage(child_qkey=qkey, base_name=bname, line=node.lineno))
        # Visit decorators in outer scope
        for dec in node.decorator_list:
            self.visit(dec)
        self._class_stack.append(qkey)
        self._scope_stack.append(qkey)
        self._locals_stack.append(set())
        for stmt in node.body:
            self.visit(stmt)
        self._locals_stack.pop()
        self._scope_stack.pop()
        self._class_stack.pop()

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        container = self._class_stack[-1] if self._class_stack else None
        is_method = container is not None and (not self._scope_stack or self._scope_stack[-1] == container)
        kind = "method" if is_method else "function"
        if is_method:
            qkey = f"{container}.{node.name}"
            owner = container
        elif self._scope_stack:
            qkey = f"{self._scope_stack[-1]}.{node.name}"
            owner = self._scope_stack[-1]
        else:
            qkey = node.name
            owner = None

        self.symbols.append(ExtractedSymbol(
            name=node.name,
            qkey=qkey,
            kind=kind,
            line_start=node.lineno,
            line_end=getattr(node, "end_lineno", None) or node.lineno,
            container=owner,
            signature=_py_sig_line(self.lines, node.lineno),
        ))
        for dec in node.decorator_list:
            self.visit(dec)
        for default in (node.args.defaults or []) + [d for d in (node.args.kw_defaults or []) if d is not None]:
            self.visit(default)

        local_params: set[str] = set()
        for arg in (
            list(node.args.posonlyargs)
            + list(node.args.args)
            + list(node.args.kwonlyargs)
        ):
            local_params.add(arg.arg)
        if node.args.vararg:
            local_params.add(node.args.vararg.arg)
        if node.args.kwarg:
            local_params.add(node.args.kwarg.arg)

        self._scope_stack.append(qkey)
        self._locals_stack.append(local_params)
        for stmt in node.body:
            self.visit(stmt)
        self._locals_stack.pop()
        self._scope_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_func(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        if not self._scope_stack:
            for t in node.targets:
                if isinstance(t, ast.Name) and (t.id.isupper() or re.match(r"^_?[A-Z][A-Z0-9_]+$", t.id)):
                    self.symbols.append(ExtractedSymbol(
                        name=t.id,
                        qkey=t.id,
                        kind="constant",
                        line_start=node.lineno,
                        line_end=getattr(node, "end_lineno", None) or node.lineno,
                        signature=_py_sig_line(self.lines, node.lineno),
                    ))
        else:
            for t in node.targets:
                self._record_target_names(t)
        self.visit(node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if not self._scope_stack and isinstance(node.target, ast.Name):
            if node.target.id.isupper() or re.match(r"^_?[A-Z][A-Z0-9_]+$", node.target.id):
                self.symbols.append(ExtractedSymbol(
                    name=node.target.id,
                    qkey=node.target.id,
                    kind="constant",
                    line_start=node.lineno,
                    line_end=getattr(node, "end_lineno", None) or node.lineno,
                    signature=_py_sig_line(self.lines, node.lineno),
                ))
        elif self._scope_stack:
            self._record_target_names(node.target)
        if node.value is not None:
            self.visit(node.value)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        caller = self._current_caller()
        cur_locals = self._locals_stack[-1] if self._locals_stack else set()
        if isinstance(func, ast.Name):
            name = func.id
            if name not in _PYTHON_BUILTINS and name not in cur_locals:
                self.calls.append(ExtractedCall(
                    caller_qkey=caller, callee_name=name, receiver=None, line=node.lineno,
                ))
        elif isinstance(func, ast.Attribute):
            attr = func.attr
            is_super = (
                isinstance(func.value, ast.Call)
                and isinstance(func.value.func, ast.Name)
                and func.value.func.id == "super"
            )
            if is_super:
                self.calls.append(ExtractedCall(
                    caller_qkey=caller, callee_name=attr, receiver="super", line=node.lineno, is_super=True,
                ))
            else:
                recv = _py_dotted(func.value)
                if attr not in _PYTHON_BUILTINS:
                    self.calls.append(ExtractedCall(
                        caller_qkey=caller, callee_name=attr, receiver=recv or None, line=node.lineno,
                    ))
        self.generic_visit(node)


def _parse_python(rel_path: str, source: str, role: str) -> ParsedFile:
    lines = source.splitlines()
    pf = ParsedFile(rel_path=rel_path, language="python", role=role, line_count=len(lines))
    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError:
        pf.parse_errors = True
        return pf
    extractor = _PythonExtractor(lines)
    extractor.visit(tree)
    pf.symbols = extractor.symbols
    pf.imports = extractor.imports
    pf.calls = extractor.calls
    pf.heritage = extractor.heritage
    return pf


# ---------------------------------------------------------------------------
# Generic structural extractor for JS/TS, Go, Rust, Java/C#/Kotlin/Scala, C/C++, Ruby, PHP, Shell
# ---------------------------------------------------------------------------

def _mask_comments_and_strings(source: str, language: str) -> str:
    """Replace string literals and comments with spaces while preserving newlines."""
    out: list[str] = []
    i = 0
    n = len(source)
    hash_comments = language in ("python", "ruby", "bash", "php")
    slash_comments = language not in ("python", "ruby", "bash")
    while i < n:
        ch = source[i]
        # Line comments
        if slash_comments and ch == "/" and i + 1 < n and source[i + 1] == "/":
            while i < n and source[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if hash_comments and ch == "#":
            while i < n and source[i] != "\n":
                out.append(" ")
                i += 1
            continue
        # Block comments
        if slash_comments and ch == "/" and i + 1 < n and source[i + 1] == "*":
            out.append("  ")
            i += 2
            while i < n:
                if source[i] == "*" and i + 1 < n and source[i + 1] == "/":
                    out.append("  ")
                    i += 2
                    break
                out.append("\n" if source[i] == "\n" else " ")
                i += 1
            continue
        # Strings
        if ch in ('"', "'", "`"):
            quote = ch
            out.append(" ")
            i += 1
            while i < n:
                c = source[i]
                if c == "\\" and i + 1 < n:
                    out.append("\n" if source[i + 1] == "\n" else "  ")
                    i += 2
                    continue
                if c == quote:
                    out.append(" ")
                    i += 1
                    break
                out.append("\n" if c == "\n" else " ")
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _find_brace_end(masked_lines: list[str], start_idx: int) -> int:
    """Given 0-based line index of a brace-delimited declaration, find matching ``}`` line (1-based)."""
    depth = 0
    opened = False
    for idx in range(start_idx, len(masked_lines)):
        line = masked_lines[idx]
        for ch in line:
            if ch == "{":
                depth += 1
                opened = True
            elif ch == "}":
                depth -= 1
                if opened and depth <= 0:
                    return idx + 1
        if not opened and idx - start_idx >= 5:
            return start_idx + 1
    return len(masked_lines)


def _find_indent_end(lines: list[str], start_idx: int) -> int:
    """Fallback block-end finder for indentation/end-keyword languages."""
    if start_idx >= len(lines):
        return start_idx + 1
    base_indent = len(lines[start_idx]) - len(lines[start_idx].lstrip(" \t"))
    end = start_idx + 1
    for idx in range(start_idx + 1, len(lines)):
        stripped = lines[idx].strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(lines[idx]) - len(lines[idx].lstrip(" \t"))
        if indent <= base_indent and stripped in ("end", "}", "fi", "done"):
            return idx + 1
        if indent <= base_indent and idx > start_idx + 1:
            return end
        end = idx + 1
    return end


_JS_IMPORT_FROM_RE = re.compile(
    r"""^\s*import\s+(?:type\s+)?(?:(?P<default>[A-Za-z_$][\w$]*)\s*(?:,\s*)?)?(?:\*\s+as\s+(?P<ns>[A-Za-z_$][\w$]*)|\{(?P<named>[^}]*)\})?\s*from\s*['"](?P<mod>[^'"]+)['"]""",
    re.MULTILINE,
)
_JS_IMPORT_SIDE_RE = re.compile(r"""^\s*import\s+['"](?P<mod>[^'"]+)['"]""", re.MULTILINE)
_JS_REQUIRE_RE = re.compile(
    r"""(?:const|let|var)\s+(?:(?P<default>[A-Za-z_$][\w$]*)|\{(?P<named>[^}]*)\})\s*=\s*require\(\s*['"](?P<mod>[^'"]+)['"]\s*\)""",
)
_JS_CLASS_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:abstract\s+)?(?:class|interface)\s+([A-Za-z_$][\w$]*)(?:\s*<[^>]*>)?(?:\s+extends\s+([A-Za-z_$][\w$.]*))?(?:\s+implements\s+([^{]+))?",
)
_JS_FUNC_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*\(",
)
_JS_ARROW_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*(?::[^=]+)?=>",
)
_JS_CONST_RE = re.compile(r"^\s*(?:export\s+)?const\s+([A-Z][A-Z0-9_]{2,})\s*(?::[^=]+)?=")
_JS_METHOD_RE = re.compile(
    r"^\s*(?:public|private|protected|static|readonly|async|override|get|set|\s)*([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*\([^;]*\)\s*(?::[^{;]+)?\{",
)
_JS_NON_METHOD_KEYWORDS = frozenset({"if", "for", "while", "switch", "catch", "function", "return", "else", "try", "do"})
_CALL_TOKEN_RE = re.compile(r"(?:([A-Za-z_$][\w$.]*)\s*\.\s*)?([A-Za-z_$][\w$]*)\s*(?:<[^()<>]{0,40}>)?\s*\(")

_GO_IMPORT_SINGLE_RE = re.compile(r'^\s*import\s+(?:([A-Za-z_]\w*)\s+)?"([^"]+)"', re.MULTILINE)
_GO_IMPORT_BLOCK_RE = re.compile(r"import\s*\((.*?)\)", re.DOTALL)
_GO_TYPE_RE = re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+(struct|interface)\b")
_GO_FUNC_RE = re.compile(r"^\s*func\s+(?:\(\s*[A-Za-z_]\w*\s+\*?([A-Za-z_]\w*)\s*\)\s+)?([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*\(")

_RUST_USE_RE = re.compile(r"^\s*(?:pub\s+)?use\s+([^;]+);", re.MULTILINE)
_RUST_TYPE_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(struct|enum|trait)\s+([A-Za-z_]\w*)")
_RUST_IMPL_RE = re.compile(r"^\s*impl(?:<[^>]*>)?\s+(?:([A-Za-z_][\w:]*)\s+for\s+)?([A-Za-z_][\w:]*)")
_RUST_FN_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+([A-Za-z_]\w*)")

_JVM_IMPORT_RE = re.compile(r"^\s*(?:import|using)\s+(?:static\s+)?([A-Za-z_][\w.]*(?:\.\*)?)", re.MULTILINE)
_JVM_TYPE_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|abstract|final|static|sealed|data|open|partial)\s+)*"
    r"(class|interface|enum|record|struct|trait|object)\s+([A-Za-z_]\w*)(?:<[^>]*>)?(?:\s*(?:extends|:)\s*([A-Za-z_][\w.]*))?(?:\s+implements\s+([^{]+))?",
)
_JVM_METHOD_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|static|final|abstract|synchronized|override|virtual|async|suspend|fun|def)\s+)+"
    r"(?:<[^>]*>\s+)?(?:[A-Za-z_][\w<>\[\], ?.]*\s+)?([A-Za-z_]\w*)\s*\([^;]*\)\s*(?:throws\s+[^{]+)?\{",
)

_C_INCLUDE_RE = re.compile(r'^\s*#\s*include\s*[<"]([^>"]+)[>"]', re.MULTILINE)
_C_TYPE_RE = re.compile(r"^\s*(?:class|struct)\s+([A-Za-z_]\w*)(?:\s*:\s*(?:public|private|protected)?\s*([A-Za-z_][\w:]*))?")
_C_FUNC_RE = re.compile(
    r"^\s*(?:(?:static|inline|extern|virtual|constexpr|const|unsigned|signed|struct)\s+)*"
    r"[A-Za-z_][\w:*&<>\s]*?\s+([A-Za-z_]\w*(?:::[A-Za-z_]\w*)?)\s*\([^;]*\)\s*(?:const\s*)?\{",
)

_BASH_FUNC_RE = re.compile(r"^\s*(?:function\s+)?([A-Za-z_][\w-]*)\s*\(\s*\)\s*\{")
_BASH_SOURCE_RE = re.compile(r"""^\s*(?:source|\.)\s+['"]?([^\s'"]+)['"]?""", re.MULTILINE)


def _extract_calls_in_lines(
    masked_lines: list[str],
    symbols: list[ExtractedSymbol],
    language: str,
) -> list[ExtractedCall]:
    """Scan masked source lines for call sites and attribute each to its innermost enclosing symbol."""
    builtins = _BUILTINS_BY_LANG.get(language, _SHARED_BUILTINS)
    decl_lines = {s.line_start for s in symbols}
    # Sort symbols smallest-span first so innermost symbol wins
    ordered = sorted(
        [s for s in symbols if s.kind in ("function", "method", "class")],
        key=lambda s: (s.line_end - s.line_start, s.line_start),
    )

    def enclosing(lineno: int) -> str:
        for s in ordered:
            if s.line_start <= lineno <= s.line_end:
                return s.qkey
        return ""

    calls: list[ExtractedCall] = []
    seen: set[tuple[str, str, str | None]] = set()
    for idx, line in enumerate(masked_lines):
        lineno = idx + 1
        if lineno in decl_lines:
            continue
        for m in _CALL_TOKEN_RE.finditer(line):
            recv = m.group(1)
            name = m.group(2)
            if not name or name in builtins:
                continue
            caller = enclosing(lineno)
            # Don't record a bare declaration keyword as a call
            key = (caller, name, recv)
            if key in seen:
                continue
            seen.add(key)
            calls.append(ExtractedCall(
                caller_qkey=caller,
                callee_name=name,
                receiver=recv,
                line=lineno,
                is_super=(recv == "super"),
            ))
    return calls


def _parse_js_ts(rel_path: str, source: str, language: str, role: str) -> ParsedFile:
    lines = source.splitlines()
    masked = _mask_comments_and_strings(source, language)
    masked_lines = masked.splitlines()
    pf = ParsedFile(rel_path=rel_path, language=language, role=role, line_count=len(lines))

    # Imports (against raw source because specifiers are inside quotes)
    for m in _JS_IMPORT_FROM_RE.finditer(source):
        lineno = source.count("\n", 0, m.start()) + 1
        mod = m.group("mod")
        names: list[tuple[str, str]] = []
        if m.group("default"):
            names.append((m.group("default"), "default"))
        if m.group("ns"):
            names.append((m.group("ns"), "*"))
        if m.group("named"):
            for item in m.group("named").split(","):
                item = item.strip()
                if not item:
                    continue
                if " as " in item:
                    orig, local = [p.strip() for p in item.split(" as ", 1)]
                    names.append((local, orig))
                else:
                    names.append((item, item))
        pf.imports.append(ExtractedImport(raw=mod, module=mod, names=names, line=lineno))
    for m in _JS_IMPORT_SIDE_RE.finditer(source):
        lineno = source.count("\n", 0, m.start()) + 1
        mod = m.group("mod")
        pf.imports.append(ExtractedImport(raw=mod, module=mod, line=lineno))
    for m in _JS_REQUIRE_RE.finditer(source):
        lineno = source.count("\n", 0, m.start()) + 1
        mod = m.group("mod")
        names = []
        if m.group("default"):
            names.append((m.group("default"), "default"))
        if m.group("named"):
            for item in m.group("named").split(","):
                item = item.strip()
                if item:
                    parts = [p.strip() for p in item.split(":", 1)]
                    names.append((parts[-1], parts[0]))
        pf.imports.append(ExtractedImport(raw=mod, module=mod, names=names, line=lineno))

    # Symbols with brace-depth tracking
    class_spans: list[tuple[str, int, int]] = []  # (name, start, end)
    for idx, line in enumerate(masked_lines):
        lineno = idx + 1
        raw_sig = lines[idx].strip()[:140]
        cm = _JS_CLASS_RE.match(line)
        if cm:
            cname = cm.group(1)
            kind = "interface" if re.search(r"\binterface\b", line) else "class"
            end_line = _find_brace_end(masked_lines, idx)
            pf.symbols.append(ExtractedSymbol(
                name=cname, qkey=cname, kind=kind,
                line_start=lineno, line_end=end_line, signature=raw_sig,
            ))
            class_spans.append((cname, lineno, end_line))
            if cm.group(2):
                pf.heritage.append(ExtractedHeritage(child_qkey=cname, base_name=cm.group(2), line=lineno))
            if cm.group(3):
                for impl in cm.group(3).split(","):
                    b = impl.strip().split("<")[0].strip()
                    if b:
                        pf.heritage.append(ExtractedHeritage(child_qkey=cname, base_name=b, line=lineno))
            continue

        fm = _JS_FUNC_RE.match(line)
        if fm:
            fname = fm.group(1)
            end_line = _find_brace_end(masked_lines, idx)
            pf.symbols.append(ExtractedSymbol(
                name=fname, qkey=fname, kind="function",
                line_start=lineno, line_end=end_line, signature=raw_sig,
            ))
            continue

        am = _JS_ARROW_RE.match(line)
        if am:
            fname = am.group(1)
            end_line = _find_brace_end(masked_lines, idx) if "{" in line else lineno
            pf.symbols.append(ExtractedSymbol(
                name=fname, qkey=fname, kind="function",
                line_start=lineno, line_end=end_line, signature=raw_sig,
            ))
            continue

        # Methods inside a class span
        enclosing_cls = next((c for c, s, e in class_spans if s < lineno <= e), None)
        if enclosing_cls:
            mm = _JS_METHOD_RE.match(line)
            if mm and mm.group(1) not in _JS_NON_METHOD_KEYWORDS:
                mname = mm.group(1)
                end_line = _find_brace_end(masked_lines, idx)
                pf.symbols.append(ExtractedSymbol(
                    name=mname, qkey=f"{enclosing_cls}.{mname}", kind="method",
                    line_start=lineno, line_end=end_line, container=enclosing_cls, signature=raw_sig,
                ))
                continue

        km = _JS_CONST_RE.match(line)
        if km and not enclosing_cls:
            cname = km.group(1)
            pf.symbols.append(ExtractedSymbol(
                name=cname, qkey=cname, kind="constant",
                line_start=lineno, line_end=lineno, signature=raw_sig,
            ))

    pf.calls = _extract_calls_in_lines(masked_lines, pf.symbols, language)
    return pf


def _parse_generic_brace(rel_path: str, source: str, language: str, role: str) -> ParsedFile:
    lines = source.splitlines()
    masked = _mask_comments_and_strings(source, language)
    masked_lines = masked.splitlines()
    pf = ParsedFile(rel_path=rel_path, language=language, role=role, line_count=len(lines))

    # Imports
    if language == "go":
        for m in _GO_IMPORT_SINGLE_RE.finditer(source):
            lineno = source.count("\n", 0, m.start()) + 1
            pf.imports.append(ExtractedImport(
                raw=m.group(2), module=m.group(2),
                names=[(m.group(1) or m.group(2).rsplit("/", 1)[-1], "")], line=lineno,
            ))
        for blk in _GO_IMPORT_BLOCK_RE.finditer(source):
            base_line = source.count("\n", 0, blk.start()) + 1
            for offset, row in enumerate(blk.group(1).splitlines()):
                rm = re.search(r'(?:([A-Za-z_]\w*)\s+)?"([^"]+)"', row)
                if rm:
                    pf.imports.append(ExtractedImport(
                        raw=rm.group(2), module=rm.group(2),
                        names=[(rm.group(1) or rm.group(2).rsplit("/", 1)[-1], "")],
                        line=base_line + offset,
                    ))
    elif language == "rust":
        for m in _RUST_USE_RE.finditer(source):
            lineno = source.count("\n", 0, m.start()) + 1
            raw = m.group(1).strip()
            pf.imports.append(ExtractedImport(raw=raw, module=raw, line=lineno))
    elif language in ("java", "kotlin", "csharp", "scala"):
        for m in _JVM_IMPORT_RE.finditer(source):
            lineno = source.count("\n", 0, m.start()) + 1
            mod = m.group(1)
            pf.imports.append(ExtractedImport(
                raw=mod, module=mod, names=[(mod.rsplit(".", 1)[-1], mod.rsplit(".", 1)[-1])], line=lineno,
            ))
    elif language in ("c", "cpp"):
        for m in _C_INCLUDE_RE.finditer(source):
            lineno = source.count("\n", 0, m.start()) + 1
            pf.imports.append(ExtractedImport(raw=m.group(1), module=m.group(1), line=lineno))
    elif language == "bash":
        for m in _BASH_SOURCE_RE.finditer(source):
            lineno = source.count("\n", 0, m.start()) + 1
            pf.imports.append(ExtractedImport(raw=m.group(1), module=m.group(1), line=lineno))

    # Symbols
    container_spans: list[tuple[str, int, int]] = []
    for idx, line in enumerate(masked_lines):
        lineno = idx + 1
        raw_sig = lines[idx].strip()[:140]
        if language == "go":
            tm = _GO_TYPE_RE.match(line)
            if tm:
                kind = "interface" if tm.group(2) == "interface" else "class"
                end_line = _find_brace_end(masked_lines, idx)
                pf.symbols.append(ExtractedSymbol(
                    name=tm.group(1), qkey=tm.group(1), kind=kind,
                    line_start=lineno, line_end=end_line, signature=raw_sig,
                ))
                continue
            fm = _GO_FUNC_RE.match(line)
            if fm:
                recv, fname = fm.group(1), fm.group(2)
                end_line = _find_brace_end(masked_lines, idx)
                qkey = f"{recv}.{fname}" if recv else fname
                pf.symbols.append(ExtractedSymbol(
                    name=fname, qkey=qkey, kind="method" if recv else "function",
                    line_start=lineno, line_end=end_line, container=recv, signature=raw_sig,
                ))
        elif language == "rust":
            tm = _RUST_TYPE_RE.match(line)
            if tm:
                kind = "trait" if tm.group(1) == "trait" else "class"
                end_line = _find_brace_end(masked_lines, idx)
                pf.symbols.append(ExtractedSymbol(
                    name=tm.group(2), qkey=tm.group(2), kind=kind,
                    line_start=lineno, line_end=end_line, signature=raw_sig,
                ))
                container_spans.append((tm.group(2), lineno, end_line))
                continue
            im = _RUST_IMPL_RE.match(line)
            if im:
                trait_name, target_type = im.group(1), im.group(2).split("::")[-1]
                end_line = _find_brace_end(masked_lines, idx)
                container_spans.append((target_type, lineno, end_line))
                if trait_name:
                    pf.heritage.append(ExtractedHeritage(
                        child_qkey=target_type, base_name=trait_name.split("::")[-1], line=lineno,
                    ))
                continue
            fm = _RUST_FN_RE.match(line)
            if fm:
                fname = fm.group(1)
                enclosing = next((c for c, s, e in container_spans if s < lineno <= e), None)
                end_line = _find_brace_end(masked_lines, idx)
                pf.symbols.append(ExtractedSymbol(
                    name=fname, qkey=f"{enclosing}.{fname}" if enclosing else fname,
                    kind="method" if enclosing else "function",
                    line_start=lineno, line_end=end_line, container=enclosing, signature=raw_sig,
                ))
        elif language in ("java", "kotlin", "csharp", "scala"):
            tm = _JVM_TYPE_RE.match(line)
            if tm:
                raw_kind, cname = tm.group(1), tm.group(2)
                kind = "interface" if raw_kind == "interface" else ("trait" if raw_kind == "trait" else "class")
                end_line = _find_brace_end(masked_lines, idx)
                pf.symbols.append(ExtractedSymbol(
                    name=cname, qkey=cname, kind=kind,
                    line_start=lineno, line_end=end_line, signature=raw_sig,
                ))
                container_spans.append((cname, lineno, end_line))
                if tm.group(3):
                    pf.heritage.append(ExtractedHeritage(child_qkey=cname, base_name=tm.group(3), line=lineno))
                if tm.group(4):
                    for impl in tm.group(4).split(","):
                        b = impl.strip().split("<")[0].strip()
                        if b:
                            pf.heritage.append(ExtractedHeritage(child_qkey=cname, base_name=b, line=lineno))
                continue
            mm = _JVM_METHOD_RE.match(line)
            if mm and mm.group(1) not in _JS_NON_METHOD_KEYWORDS:
                mname = mm.group(1)
                enclosing = next((c for c, s, e in container_spans if s < lineno <= e), None)
                end_line = _find_brace_end(masked_lines, idx)
                pf.symbols.append(ExtractedSymbol(
                    name=mname, qkey=f"{enclosing}.{mname}" if enclosing else mname,
                    kind="method" if enclosing else "function",
                    line_start=lineno, line_end=end_line, container=enclosing, signature=raw_sig,
                ))
        elif language in ("c", "cpp"):
            tm = _C_TYPE_RE.match(line)
            if tm and "{" in line:
                cname = tm.group(1)
                end_line = _find_brace_end(masked_lines, idx)
                pf.symbols.append(ExtractedSymbol(
                    name=cname, qkey=cname, kind="class",
                    line_start=lineno, line_end=end_line, signature=raw_sig,
                ))
                container_spans.append((cname, lineno, end_line))
                if tm.group(2):
                    pf.heritage.append(ExtractedHeritage(child_qkey=cname, base_name=tm.group(2), line=lineno))
                continue
            fm = _C_FUNC_RE.match(line)
            if fm and fm.group(1) not in _JS_NON_METHOD_KEYWORDS:
                raw_name = fm.group(1)
                if "::" in raw_name:
                    cls, mname = raw_name.rsplit("::", 1)
                    enclosing = cls
                else:
                    mname = raw_name
                    enclosing = next((c for c, s, e in container_spans if s < lineno <= e), None)
                end_line = _find_brace_end(masked_lines, idx)
                pf.symbols.append(ExtractedSymbol(
                    name=mname, qkey=f"{enclosing}.{mname}" if enclosing else mname,
                    kind="method" if enclosing else "function",
                    line_start=lineno, line_end=end_line, container=enclosing, signature=raw_sig,
                ))
        elif language == "bash":
            fm = _BASH_FUNC_RE.match(line)
            if fm:
                fname = fm.group(1)
                end_line = _find_brace_end(masked_lines, idx)
                pf.symbols.append(ExtractedSymbol(
                    name=fname, qkey=fname, kind="function",
                    line_start=lineno, line_end=end_line, signature=raw_sig,
                ))
        else:
            # Ruby / PHP minimal class & function capture
            cm = re.match(r"^\s*(?:class|module|interface|trait)\s+([A-Za-z_]\w*)", line)
            if cm:
                end_line = _find_brace_end(masked_lines, idx) if language == "php" else _find_indent_end(lines, idx)
                pf.symbols.append(ExtractedSymbol(
                    name=cm.group(1), qkey=cm.group(1), kind="class",
                    line_start=lineno, line_end=end_line, signature=raw_sig,
                ))
                container_spans.append((cm.group(1), lineno, end_line))
                continue
            fm = re.match(r"^\s*(?:(?:public|private|protected|static)\s+)*(?:def|function)\s+([A-Za-z_]\w*[!?]?)", line)
            if fm:
                enclosing = next((c for c, s, e in container_spans if s < lineno <= e), None)
                end_line = _find_brace_end(masked_lines, idx) if language == "php" else _find_indent_end(lines, idx)
                pf.symbols.append(ExtractedSymbol(
                    name=fm.group(1), qkey=f"{enclosing}.{fm.group(1)}" if enclosing else fm.group(1),
                    kind="method" if enclosing else "function",
                    line_start=lineno, line_end=end_line, container=enclosing, signature=raw_sig,
                ))

    pf.calls = _extract_calls_in_lines(masked_lines, pf.symbols, language)
    return pf


def parse_source_file(rel_path: str, source: str) -> ParsedFile | None:
    language = detect_language(rel_path)
    if not language:
        return None
    role = classify_file_role(rel_path, source)
    if language == "python":
        return _parse_python(rel_path, source, role)
    if language in ("javascript", "typescript"):
        return _parse_js_ts(rel_path, source, language, role)
    return _parse_generic_brace(rel_path, source, language, role)


# ---------------------------------------------------------------------------
# On-disk re-anchoring & snippet extraction
# ---------------------------------------------------------------------------

_DEF_KW_RE_TPL = (
    r"\b(?:function|def|fn|func|class|interface|struct|trait|enum|type|const|let|var|val|record)\s*\*?\s+{name}(?![\w$])"
    r"|\bfunc\s*\([^)]*\)\s*{name}\s*\("
)


def _anchor_span(lines: list[str], name: str, line_start: int, line_end: int) -> tuple[int, int]:
    """Re-anchor a stored span against the live file on disk if edits shifted line numbers."""
    bare = name.rsplit(".", 1)[-1]
    if not lines or not bare:
        return line_start, line_end
    pat = re.compile(_DEF_KW_RE_TPL.format(name=re.escape(bare)))
    best = -1
    for i, ln in enumerate(lines):
        if pat.search(ln):
            if best < 0 or abs((i + 1) - line_start) < abs((best + 1) - line_start):
                best = i
    if best >= 0:
        delta = (best + 1) - line_start
        return max(1, line_start + delta), min(len(lines), max(line_start + delta, line_end + delta))
    return max(1, min(line_start, len(lines))), max(1, min(line_end, len(lines)))


def _snippet_at(lines: list[str], lineno: int | None) -> str:
    if not lines or lineno is None or lineno < 1 or lineno > len(lines):
        return ""
    text = lines[lineno - 1].strip()
    depth = text.count("(") - text.count(")")
    idx = lineno
    while depth > 0 and idx < len(lines) and idx < lineno + 2:
        nxt = lines[idx].strip()
        text = f"{text} {nxt}"
        depth += nxt.count("(") - nxt.count(")")
        idx += 1
    return text[:MAX_SNIPPET_CHARS - 1] + "…" if len(text) > MAX_SNIPPET_CHARS else text


def _locality_rank(edited_path: str, other_path: str) -> int:
    """Directory distance between two workspace-relative paths (0 = same directory)."""
    a = edited_path.split("/")[:-1]
    b = other_path.split("/")[:-1]
    shared = 0
    while shared < len(a) and shared < len(b) and a[shared] == b[shared]:
        shared += 1
    return (len(a) - shared) + (1 if len(b) > shared else 0)


# ---------------------------------------------------------------------------
# Pure-Python BM25 for issue localization
# ---------------------------------------------------------------------------

_BM25_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were", "have",
    "has", "had", "not", "but", "when", "where", "which", "what", "will", "would",
    "should", "could", "can", "into", "out", "about", "after", "before", "only",
    "also", "more", "than", "then", "does", "did", "done", "file", "files", "line",
    "lines", "code", "error", "bug", "fix", "issue", "change", "update", "using",
    "used", "use", "true", "false", "none", "null", "return", "import", "def", "class",
})


def _tokenize_identifier(text: str) -> list[str]:
    """Split CamelCase and snake_case identifiers into lowercase search terms."""
    tokens: list[str] = []
    for raw in _BM25_TOKEN_RE.findall(text):
        low = raw.lower()
        if len(low) >= 2 and low not in _STOPWORDS:
            tokens.append(low)
        split = re.sub(r"([a-z])([A-Z])", r"\1 \2", raw)
        split = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", split)
        parts = [p.lower() for p in re.split(r"[_\s]+", split) if len(p) >= 2]
        if len(parts) > 1:
            for p in parts:
                if p not in _STOPWORDS:
                    tokens.append(p)
    return tokens


def _extract_issue_candidates(issue_text: str, known_paths: set[str]) -> tuple[list[str], list[str]]:
    """Extract (mentioned_paths, candidate_symbol_names) from an issue/task description."""
    paths: list[str] = []
    seen_p: set[str] = set()
    # Explicit file path mentions
    for m in re.finditer(r"[\w./-]+\.(?:py|pyi|js|jsx|mjs|cjs|ts|tsx|go|rs|java|kt|cs|scala|c|h|cpp|hpp|rb|php|sh)\b", issue_text):
        cand = m.group(0).lstrip("./")
        if cand in known_paths and cand not in seen_p:
            seen_p.add(cand)
            paths.append(cand)
            continue
        # Suffix match
        suffix = "/" + cand
        matches = [kp for kp in known_paths if kp == cand or kp.endswith(suffix)]
        if len(matches) == 1 and matches[0] not in seen_p:
            seen_p.add(matches[0])
            paths.append(matches[0])

    # Multi-part identifiers (CamelCase, snake_case, Class.method) + backticked tokens
    names: list[str] = []
    seen_n: set[str] = set()
    for m in re.finditer(r"`([A-Za-z_][\w.:-]{2,80})`", issue_text):
        tok = m.group(1).strip()
        if "." in tok and tok.rsplit(".", 1)[-1].lower() in ("py", "js", "ts", "go", "rs", "java", "md", "json"):
            continue
        if tok not in seen_n and tok.lower() not in _STOPWORDS:
            seen_n.add(tok)
            names.append(tok)
    for m in re.finditer(r"\b([A-Z][a-z0-9]+[A-Z][A-Za-z0-9]*|[a-z][a-z0-9]*_[a-z0-9_]+)\b", issue_text):
        tok = m.group(1)
        if tok not in seen_n and len(tok) >= 4:
            seen_n.add(tok)
            names.append(tok)
    return paths[:5], names[:25]


# ---------------------------------------------------------------------------
# SQLite CodeGraph Engine
# ---------------------------------------------------------------------------

_DB_LOCKS_GUARD = threading.Lock()
_DB_LOCKS: dict[str, threading.RLock] = {}


def _lock_for_db(db_path: Path) -> threading.RLock:
    key = str(db_path.resolve())
    with _DB_LOCKS_GUARD:
        lock = _DB_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _DB_LOCKS[key] = lock
        return lock


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    language TEXT NOT NULL,
    role TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    line_count INTEGER NOT NULL,
    binding_sig TEXT NOT NULL,
    parse_errors INTEGER NOT NULL DEFAULT 0,
    imports_json TEXT NOT NULL DEFAULT '[]',
    calls_json TEXT NOT NULL DEFAULT '[]',
    heritage_json TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS nodes (
    id TEXT PRIMARY KEY,
    file_path TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
    name TEXT NOT NULL,
    qkey TEXT NOT NULL,
    kind TEXT NOT NULL,
    container TEXT,
    line_start INTEGER NOT NULL,
    line_end INTEGER NOT NULL,
    role TEXT NOT NULL,
    signature TEXT NOT NULL DEFAULT '',
    unresolved_calls TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_nodes_name ON nodes(name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_nodes_qkey ON nodes(qkey COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_nodes_file ON nodes(file_path);
CREATE INDEX IF NOT EXISTS idx_nodes_kind ON nodes(kind);
CREATE TABLE IF NOT EXISTS edges (
    src_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    dst_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    predicate TEXT NOT NULL,
    site_line INTEGER,
    confidence REAL NOT NULL DEFAULT 1.0,
    tier TEXT NOT NULL DEFAULT 'same_file',
    PRIMARY KEY (src_id, dst_id, predicate)
);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst_id, predicate);
CREATE INDEX IF NOT EXISTS idx_edges_src ON edges(src_id, predicate);
CREATE TABLE IF NOT EXISTS file_refs (
    file_path TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
    ref_name TEXT NOT NULL,
    PRIMARY KEY (file_path, ref_name)
);
CREATE INDEX IF NOT EXISTS idx_file_refs_name ON file_refs(ref_name);
"""


class CodeGraph:
    """Workspace-scoped persistent SQLite code graph with incremental updates."""

    def __init__(self, root: Path | str, overlay: Path | str | None = None, lane_dirs: Iterable[str] = ("option-a", "option-b")):
        self.root = Path(root).expanduser().resolve()
        self.overlay = Path(overlay).expanduser().resolve() if overlay else None
        self.lane_dirs = frozenset(lane_dirs)
        self.db_path = (self.overlay or self.root) / DB_REL_PATH
        self._lock = _lock_for_db(self.db_path)
        self._last_sync = 0.0

    # -- low-level SQLite lifecycle ----------------------------------------

    def _unlink_db_files(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.db_path) + suffix)
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(2):
            conn = sqlite3.connect(str(self.db_path), timeout=10.0)
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys = ON")
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")
                return conn
            except sqlite3.DatabaseError:
                try:
                    conn.close()
                except Exception:
                    pass
                if attempt == 0:
                    self._unlink_db_files()
                    continue
                raise
            except BaseException:
                try:
                    conn.close()
                except Exception:
                    pass
                raise
        raise sqlite3.DatabaseError("Failed to initialize codegraph.db")

    def _ensure_schema(self, conn: sqlite3.Connection) -> bool:
        """Ensure schema exists and matches current version; returns True if DB was reset."""
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            ext = conn.execute("SELECT value FROM meta WHERE key = 'extractor_version'").fetchone()
            if row and ext and row["value"] == SCHEMA_VERSION and ext["value"] == EXTRACTOR_VERSION:
                return False
        except sqlite3.DatabaseError:
            pass
        conn.executescript(
            "DROP TABLE IF EXISTS file_refs; DROP TABLE IF EXISTS edges; "
            "DROP TABLE IF EXISTS nodes; DROP TABLE IF EXISTS files; DROP TABLE IF EXISTS meta;"
        )
        conn.executescript(_SCHEMA_SQL)
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('extractor_version', ?)", (EXTRACTOR_VERSION,))
        conn.commit()
        return True

    # -- workspace file access (overlay-aware & symlink-safe) --------------

    def _resolve_disk_path(self, rel_path: str) -> Path | None:
        rel_clean = rel_path.replace("\\", "/").lstrip("/")
        if self.overlay is not None:
            cand = (self.overlay / rel_clean).resolve()
            if (cand == self.overlay or self.overlay in cand.parents) and cand.is_file():
                return cand
        cand = (self.root / rel_clean).resolve()
        if (cand == self.root or self.root in cand.parents) and cand.is_file():
            return cand
        return None

    def _read_lines(self, rel_path: str) -> list[str]:
        p = self._resolve_disk_path(rel_path)
        if p is None:
            return []
        try:
            if p.stat().st_size > MAX_FILE_BYTES:
                return []
            return p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []

    def _discover_files(self) -> dict[str, Path]:
        """Return ``{rel_posix_path: abs_path}`` for all supported source files in workspace."""
        found: dict[str, Path] = {}
        allowed = [r for r in (self.root, self.overlay) if r is not None]

        def _is_safe(p: Path) -> bool:
            try:
                rp = p.resolve()
            except OSError:
                return False
            return any(rp == base or base in rp.parents for base in allowed)

        def _scan_dir(base: Path, skip_lanes: bool) -> None:
            if not base.is_dir():
                return
            for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
                dp = Path(dirpath)
                rel_dir = dp.relative_to(base)
                dirnames[:] = [
                    d for d in dirnames
                    if d not in SKIP_DIRS
                    and not d.endswith(".egg-info")
                    and not (skip_lanes and rel_dir == Path(".") and d in self.lane_dirs)
                ]
                for fname in filenames:
                    if detect_language(fname) is None:
                        continue
                    fp = dp / fname
                    if fp.is_symlink() and not _is_safe(fp):
                        continue
                    try:
                        st = fp.stat()
                    except OSError:
                        continue
                    if not fp.is_file() or st.st_size == 0 or st.st_size > MAX_FILE_BYTES:
                        continue
                    rel = fp.relative_to(base).as_posix()
                    found[rel] = fp

        # Try git ls-files for fast tracked+untracked discovery when single-lane and inside git
        used_git = False
        if self.overlay is None and (self.root / ".git").exists():
            try:
                proc = subprocess.run(
                    ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                    cwd=str(self.root), capture_output=True, timeout=5, check=False,
                )
                if proc.returncode == 0:
                    used_git = True
                    for raw_b in proc.stdout.split(b"\x00"):
                        if not raw_b:
                            continue
                        rel = raw_b.decode("utf-8", "replace")
                        parts = rel.split("/")
                        if any(part in SKIP_DIRS for part in parts[:-1]):
                            continue
                        if detect_language(rel) is None:
                            continue
                        fp = self.root / rel
                        if fp.is_symlink() and not _is_safe(fp):
                            continue
                        try:
                            st = fp.stat()
                        except OSError:
                            continue
                        if not fp.is_file() or st.st_size == 0 or st.st_size > MAX_FILE_BYTES:
                            continue
                        found[rel] = fp
            except Exception:
                used_git = False

        if not used_git:
            _scan_dir(self.root, skip_lanes=(self.overlay is not None))
            if self.overlay is not None:
                _scan_dir(self.overlay, skip_lanes=False)
        return found

    # -- indexing & incremental cross-file resolution ----------------------

    def sync(self, force: bool = False) -> dict[str, int]:
        """Incrementally synchronize the SQLite graph with files on disk."""
        with self._lock:
            now = time.monotonic()
            if not force and (now - self._last_sync) < 0.75 and self.db_path.is_file():
                return {"parsed": 0, "removed": 0, "re_resolved": 0}
            conn = self._connect()
            try:
                was_reset = self._ensure_schema(conn)
                if was_reset:
                    force = True
                disk_files = self._discover_files()
                stored = {
                    r["path"]: (r["mtime_ns"], r["sha256"], r["binding_sig"])
                    for r in conn.execute("SELECT path, mtime_ns, sha256, binding_sig FROM files").fetchall()
                }

                removed = [p for p in stored if p not in disk_files]
                changed_paths: list[str] = []
                changed_binding_names: set[str] = set()
                changed_stems: set[str] = set()

                for rel in removed:
                    for nr in conn.execute("SELECT name, qkey FROM nodes WHERE file_path = ?", (rel,)).fetchall():
                        changed_binding_names.add(nr["name"])
                        changed_binding_names.add(nr["qkey"])
                    changed_stems.add(self._import_stem(rel))
                    conn.execute("DELETE FROM files WHERE path = ?", (rel,))

                for rel, abs_path in disk_files.items():
                    try:
                        st = abs_path.stat()
                    except OSError:
                        continue
                    prev = stored.get(rel)
                    if not force and prev and prev[0] == st.st_mtime_ns:
                        continue
                    try:
                        raw = abs_path.read_bytes()
                    except OSError:
                        continue
                    if b"\x00" in raw[:1024]:
                        continue
                    sha = _file_sha(raw)
                    if not force and prev and prev[1] == sha:
                        conn.execute("UPDATE files SET mtime_ns = ? WHERE path = ?", (st.st_mtime_ns, rel))
                        continue
                    text = raw.decode("utf-8", errors="replace")
                    parsed = parse_source_file(rel, text)
                    if parsed is None:
                        continue
                    old_names = {
                        r["name"] for r in conn.execute("SELECT name FROM nodes WHERE file_path = ?", (rel,)).fetchall()
                    }
                    # Collect files with incoming edges pointing into `rel` BEFORE
                    # DELETE FROM files cascades and removes those edges.
                    incoming_files = {
                        r["file_path"]
                        for r in conn.execute(
                            "SELECT DISTINCT n.file_path FROM edges e "
                            "JOIN nodes n ON n.id = e.src_id "
                            "WHERE e.dst_id IN (SELECT id FROM nodes WHERE file_path = ?)",
                            (rel,),
                        ).fetchall()
                    }
                    new_sig = parsed.binding_signature()
                    self._upsert_parsed_file(conn, parsed, st.st_mtime_ns, sha, new_sig)
                    changed_paths.append(rel)
                    changed_paths.extend(f for f in incoming_files if f != rel)
                    if prev is None or prev[2] != new_sig:
                        new_names = {s.name for s in parsed.symbols}
                        changed_binding_names |= (old_names | new_names)
                        changed_stems.add(self._import_stem(rel))

                re_resolve = set(changed_paths)
                if changed_binding_names or changed_stems:
                    tokens = list(changed_binding_names | changed_stems)
                    for i in range(0, len(tokens), 200):
                        chunk = tokens[i:i + 200]
                        placeholders = ",".join("?" for _ in chunk)
                        for r in conn.execute(
                            f"SELECT DISTINCT file_path FROM file_refs WHERE ref_name IN ({placeholders})",
                            chunk,
                        ).fetchall():
                            re_resolve.add(r["file_path"])

                if re_resolve:
                    self._resolve_edges_for_files(conn, re_resolve)

                conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('last_indexed_ts', ?)", (str(int(time.time())),))
                conn.commit()
                self._last_sync = time.monotonic()
                return {
                    "parsed": len(changed_paths),
                    "removed": len(removed),
                    "re_resolved": len(re_resolve),
                }
            finally:
                conn.close()

    def update_file(self, rel_path: str) -> None:
        """Incrementally update (or delete) one file and re-resolve its dependents."""
        rel = rel_path.replace("\\", "/").lstrip("./")
        if detect_language(rel) is None:
            return
        with self._lock:
            if not self.db_path.is_file():
                return  # Not yet indexed; first query will index everything cleanly.
            conn = self._connect()
            try:
                if self._ensure_schema(conn):
                    return
                abs_path = self._resolve_disk_path(rel)
                old_names = {
                    r["name"] for r in conn.execute("SELECT name FROM nodes WHERE file_path = ?", (rel,)).fetchall()
                }
                re_resolve: set[str] = {
                    r["file_path"]
                    for r in conn.execute(
                        "SELECT DISTINCT n.file_path FROM edges e "
                        "JOIN nodes n ON n.id = e.src_id "
                        "WHERE e.dst_id IN (SELECT id FROM nodes WHERE file_path = ?)",
                        (rel,),
                    ).fetchall()
                }
                affected_names = set(old_names)
                affected_stems = {self._import_stem(rel)}

                if abs_path is None:
                    conn.execute("DELETE FROM files WHERE path = ?", (rel,))
                else:
                    try:
                        st = abs_path.stat()
                        raw = abs_path.read_bytes()
                    except OSError:
                        return
                    if st.st_size > MAX_FILE_BYTES or b"\x00" in raw[:1024]:
                        conn.execute("DELETE FROM files WHERE path = ?", (rel,))
                    else:
                        text = raw.decode("utf-8", errors="replace")
                        parsed = parse_source_file(rel, text)
                        if parsed is not None:
                            self._upsert_parsed_file(conn, parsed, st.st_mtime_ns, _file_sha(raw), parsed.binding_signature())
                            affected_names |= {s.name for s in parsed.symbols}
                            re_resolve.add(rel)

                tokens = list(affected_names | affected_stems)
                for i in range(0, len(tokens), 200):
                    chunk = tokens[i:i + 200]
                    placeholders = ",".join("?" for _ in chunk)
                    for r in conn.execute(
                        f"SELECT DISTINCT file_path FROM file_refs WHERE ref_name IN ({placeholders})",
                        chunk,
                    ).fetchall():
                        re_resolve.add(r["file_path"])

                if re_resolve:
                    self._resolve_edges_for_files(conn, re_resolve)
                conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('last_indexed_ts', ?)", (str(int(time.time())),))
                conn.commit()
                self._last_sync = time.monotonic()
            finally:
                conn.close()

    @staticmethod
    def _import_stem(rel_path: str) -> str:
        posix = rel_path.replace("\\", "/")
        base = posix.rsplit("/", 1)[-1]
        stem = os.path.splitext(base)[0]
        if stem in ("__init__", "index", "mod") and "/" in posix:
            return posix.rsplit("/", 2)[-2]
        return stem

    def _upsert_parsed_file(
        self,
        conn: sqlite3.Connection,
        parsed: ParsedFile,
        mtime_ns: int,
        sha: str,
        binding_sig: str,
    ) -> None:
        rel = parsed.rel_path
        conn.execute("DELETE FROM files WHERE path = ?", (rel,))
        imports_json = json.dumps([
            {"raw": i.raw, "module": i.module, "names": i.names, "line": i.line, "level": i.level}
            for i in parsed.imports
        ])
        calls_json = json.dumps([
            {"caller": c.caller_qkey, "callee": c.callee_name, "recv": c.receiver, "line": c.line, "super": c.is_super}
            for c in parsed.calls
        ])
        heritage_json = json.dumps([
            {"child": h.child_qkey, "base": h.base_name, "line": h.line}
            for h in parsed.heritage
        ])
        conn.execute(
            "INSERT INTO files(path, language, role, mtime_ns, sha256, line_count, binding_sig, parse_errors, "
            "imports_json, calls_json, heritage_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (rel, parsed.language, parsed.role, mtime_ns, sha, parsed.line_count,
             binding_sig, 1 if parsed.parse_errors else 0, imports_json, calls_json, heritage_json),
        )

        file_nid = _det_id(f"{rel}:__file__")
        fname = rel.rsplit("/", 1)[-1]
        conn.execute(
            "INSERT INTO nodes(id, file_path, name, qkey, kind, container, line_start, line_end, role, signature) "
            "VALUES (?, ?, ?, ?, 'file', NULL, 1, ?, ?, ?)",
            (file_nid, rel, fname, rel, max(1, parsed.line_count), parsed.role, rel),
        )

        seen_ids: set[str] = {file_nid}
        sym_ids: dict[str, str] = {}
        for s in parsed.symbols:
            nid = _det_id(f"{rel}:{s.qkey}")
            if nid in seen_ids:
                continue
            seen_ids.add(nid)
            sym_ids[s.qkey] = nid
            conn.execute(
                "INSERT INTO nodes(id, file_path, name, qkey, kind, container, line_start, line_end, role, signature) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (nid, rel, s.name, s.qkey, s.kind, s.container, s.line_start, s.line_end, parsed.role, s.signature),
            )
            parent_nid = sym_ids.get(s.container, file_nid) if s.container else file_nid
            conn.execute(
                "INSERT OR IGNORE INTO edges(src_id, dst_id, predicate, site_line, confidence, tier) "
                "VALUES (?, ?, 'CONTAINS', ?, 1.0, 'same_file')",
                (parent_nid, nid, s.line_start),
            )

        refs = parsed.referenced_names()
        if refs:
            conn.executemany(
                "INSERT OR IGNORE INTO file_refs(file_path, ref_name) VALUES (?, ?)",
                [(rel, r) for r in refs],
            )

    def _resolve_edges_for_files(self, conn: sqlite3.Connection, target_files: set[str]) -> None:
        """Build global symbol index and resolve IMPORTS, EXTENDS, CALLS for ``target_files``."""
        all_files = {r["path"]: r["language"] for r in conn.execute("SELECT path, language FROM files").fetchall()}
        file_node_by_path: dict[str, str] = {}
        nodes_by_file: dict[str, list[sqlite3.Row]] = defaultdict(list)
        by_name: dict[str, list[sqlite3.Row]] = defaultdict(list)
        by_type_name: dict[str, list[sqlite3.Row]] = defaultdict(list)
        module_index: dict[str, str] = {}

        for p in all_files:
            # Map dotted Python module path & slash path without extension
            no_ext = os.path.splitext(p)[0]
            module_index[no_ext] = p
            module_index[no_ext.replace("/", ".")] = p
            if no_ext.endswith("/__init__"):
                pkg = no_ext[:-len("/__init__")]
                module_index[pkg] = p
                module_index[pkg.replace("/", ".")] = p
            elif no_ext.endswith("/index"):
                pkg = no_ext[:-len("/index")]
                module_index[pkg] = p

        for nr in conn.execute(
            "SELECT id, file_path, name, qkey, kind, container, role FROM nodes"
        ).fetchall():
            if nr["kind"] == "file":
                file_node_by_path[nr["file_path"]] = nr["id"]
                continue
            nodes_by_file[nr["file_path"]].append(nr)
            by_name[nr["name"]].append(nr)
            if nr["kind"] in TYPE_KINDS:
                by_type_name[nr["name"]].append(nr)

        # Delete previous non-CONTAINS outgoing edges for target files
        for rel in target_files:
            conn.execute(
                "DELETE FROM edges WHERE predicate != 'CONTAINS' AND src_id IN "
                "(SELECT id FROM nodes WHERE file_path = ?)",
                (rel,),
            )

        def _resolve_import_path(src_file: str, lang: str, imp: dict[str, Any]) -> str | None:
            raw = imp.get("raw") or ""
            mod = imp.get("module") or ""
            level = int(imp.get("level") or 0)
            src_dir = src_file.rsplit("/", 1)[0] if "/" in src_file else ""
            if lang == "python":
                if level > 0:
                    parts = src_dir.split("/") if src_dir else []
                    up = level - 1
                    base = parts[:max(0, len(parts) - up)]
                    if mod:
                        base.extend(mod.split("."))
                    cand = "/".join(base)
                    return module_index.get(cand)
                if mod in module_index:
                    return module_index[mod]
                # Try `from pkg import submod`
                for _, orig in imp.get("names") or []:
                    if orig and orig != "*":
                        comb = f"{mod}.{orig}" if mod else orig
                        if comb in module_index:
                            return module_index[comb]
                return None
            if lang in ("javascript", "typescript"):
                if raw.startswith("."):
                    joined = os.path.normpath(os.path.join(src_dir, raw)).replace("\\", "/")
                    for cand in (joined, os.path.splitext(joined)[0]):
                        if cand in all_files:
                            return cand
                        if cand in module_index:
                            return module_index[cand]
                return None
            if lang in ("c", "cpp", "bash"):
                joined = os.path.normpath(os.path.join(src_dir, raw)).replace("\\", "/")
                if joined in all_files:
                    return joined
                if raw in all_files:
                    return raw
                return None
            if mod in module_index:
                return module_index[mod]
            return None

        # Pass 1: IMPORTS and EXTENDS for target files
        for rel in target_files:
            frow = conn.execute(
                "SELECT language, imports_json, calls_json, heritage_json FROM files WHERE path = ?",
                (rel,),
            ).fetchone()
            if not frow:
                continue
            lang = frow["language"]
            file_nid = file_node_by_path.get(rel)
            if not file_nid:
                continue
            local_nodes = nodes_by_file.get(rel, [])
            local_by_qkey = {nr["qkey"]: nr for nr in local_nodes}
            local_by_name: dict[str, list[sqlite3.Row]] = defaultdict(list)
            for nr in local_nodes:
                local_by_name[nr["name"]].append(nr)

            imports = json.loads(frow["imports_json"] or "[]")
            imported_files: list[str] = []
            # alias_to_file: local module alias -> imported file path
            alias_to_file: dict[str, str] = {}
            # imported_symbol: local name -> target node row
            imported_symbol: dict[str, sqlite3.Row] = {}
            # external_aliases: imports that did not resolve to any repo file (stdlib / 3rd-party)
            external_aliases: set[str] = set()

            for imp in imports:
                dst_file = _resolve_import_path(rel, lang, imp)
                if dst_file and dst_file != rel:
                    imported_files.append(dst_file)
                    dst_fnid = file_node_by_path.get(dst_file)
                    if dst_fnid:
                        conn.execute(
                            "INSERT OR IGNORE INTO edges(src_id, dst_id, predicate, site_line, confidence, tier) "
                            "VALUES (?, ?, 'IMPORTS', ?, 1.0, 'import')",
                            (file_nid, dst_fnid, imp.get("line")),
                        )
                    dst_nodes = nodes_by_file.get(dst_file, [])
                    dst_by_name = {nr["name"]: nr for nr in dst_nodes if not nr["container"]}
                    for local_name, orig_name in imp.get("names") or []:
                        if not orig_name or orig_name == "*":
                            alias_to_file[local_name] = dst_file
                        elif orig_name == "default":
                            if dst_nodes:
                                imported_symbol[local_name] = dst_nodes[0]
                            alias_to_file[local_name] = dst_file
                        elif orig_name in dst_by_name:
                            imported_symbol[local_name] = dst_by_name[orig_name]
                        else:
                            # Submodule import `from arena import agent`
                            sub_mod = f"{imp.get('module')}.{orig_name}" if imp.get("module") else orig_name
                            sub_file = module_index.get(sub_mod)
                            if sub_file and sub_file != rel:
                                imported_files.append(sub_file)
                                alias_to_file[local_name] = sub_file
                                sub_fnid = file_node_by_path.get(sub_file)
                                if sub_fnid:
                                    conn.execute(
                                        "INSERT OR IGNORE INTO edges(src_id, dst_id, predicate, site_line, confidence, tier) "
                                        "VALUES (?, ?, 'IMPORTS', ?, 1.0, 'import')",
                                        (file_nid, sub_fnid, imp.get("line")),
                                    )
                elif dst_file is None:
                    for local_name, _ in imp.get("names") or []:
                        if local_name and local_name != "*":
                            external_aliases.add(local_name)
                    if imp.get("module"):
                        external_aliases.add(str(imp["module"]).split(".", 1)[0])

            # Heritage (EXTENDS)
            heritage = json.loads(frow["heritage_json"] or "[]")
            base_map: dict[str, list[sqlite3.Row]] = defaultdict(list)
            for h in heritage:
                child_nr = local_by_qkey.get(h["child"])
                if not child_nr:
                    continue
                raw_base = h["base"]
                short_base = raw_base.rsplit(".", 1)[-1]
                target_nr: sqlite3.Row | None = None
                tier = "same_file"
                conf = 1.0
                if short_base in local_by_qkey and local_by_qkey[short_base]["kind"] in TYPE_KINDS:
                    target_nr = local_by_qkey[short_base]
                elif short_base in imported_symbol and imported_symbol[short_base]["kind"] in TYPE_KINDS:
                    target_nr = imported_symbol[short_base]
                    tier, conf = "import", 0.95
                elif "." in raw_base:
                    prefix = raw_base.split(".", 1)[0]
                    if prefix in alias_to_file:
                        for nr in nodes_by_file.get(alias_to_file[prefix], []):
                            if nr["name"] == short_base and nr["kind"] in TYPE_KINDS:
                                target_nr = nr
                                tier, conf = "import", 0.95
                                break
                if target_nr is None:
                    cands = [nr for nr in by_type_name.get(short_base, []) if nr["id"] != child_nr["id"]]
                    prod_cands = [nr for nr in cands if nr["role"] == "production"]
                    pool = prod_cands or cands
                    if len(pool) == 1:
                        target_nr = pool[0]
                        tier, conf = "unique", 0.80
                if target_nr is not None and target_nr["id"] != child_nr["id"]:
                    base_map[h["child"]].append(target_nr)
                    conn.execute(
                        "INSERT OR IGNORE INTO edges(src_id, dst_id, predicate, site_line, confidence, tier) "
                        "VALUES (?, ?, 'EXTENDS', ?, ?, ?)",
                        (child_nr["id"], target_nr["id"], h.get("line"), conf, tier),
                    )

            # Calls (CALLS) — zero dangling edges; record unresolved calls on caller node
            calls = json.loads(frow["calls_json"] or "[]")
            unresolved_by_src: dict[str, list[str]] = defaultdict(list)
            for c in calls:
                caller_qkey = c.get("caller") or ""
                src_nr = local_by_qkey.get(caller_qkey)
                src_id = src_nr["id"] if src_nr else file_nid
                callee = c.get("callee") or ""
                recv = c.get("recv")
                line = c.get("line")
                is_super = bool(c.get("super"))
                if not callee:
                    continue

                dst_nr: sqlite3.Row | None = None
                tier = "same_file"
                conf = 1.0

                # 1. Self / this / super method call
                if recv in ("self", "cls", "this", "super") or is_super:
                    enclosing_cls = src_nr["container"] if (src_nr and src_nr["container"]) else (
                        src_nr["qkey"] if (src_nr and src_nr["kind"] in TYPE_KINDS) else None
                    )
                    if enclosing_cls:
                        if not is_super and f"{enclosing_cls}.{callee}" in local_by_qkey:
                            dst_nr = local_by_qkey[f"{enclosing_cls}.{callee}"]
                        else:
                            for base_nr in base_map.get(enclosing_cls, []):
                                for bmember in nodes_by_file.get(base_nr["file_path"], []):
                                    if bmember["container"] == base_nr["qkey"] and bmember["name"] == callee:
                                        dst_nr = bmember
                                        tier, conf = "heritage", 0.90
                                        break
                                if dst_nr:
                                    break
                # 2. Qualified module/class receiver (`mod.fn()` or `Class.method()`)
                elif recv:
                    top_recv = recv.split(".", 1)[0]
                    if top_recv in external_aliases:
                        pass  # External/stdlib call (e.g. subprocess.run): never bind to repo symbols
                    elif top_recv in alias_to_file:
                        for nr in nodes_by_file.get(alias_to_file[top_recv], []):
                            if nr["name"] == callee and not nr["container"]:
                                dst_nr = nr
                                tier, conf = "import", 0.95
                                break
                    else:
                        if f"{recv}.{callee}" in local_by_qkey:
                            dst_nr = local_by_qkey[f"{recv}.{callee}"]
                        if dst_nr is None and top_recv in imported_symbol:
                            owner = imported_symbol[top_recv]
                            for nr in nodes_by_file.get(owner["file_path"], []):
                                if nr["container"] == owner["qkey"] and nr["name"] == callee:
                                    dst_nr = nr
                                    tier, conf = "import", 0.92
                                    break
                        if dst_nr is None and callee not in _COMMON_STDLIB_METHODS:
                            # Unique method match across imported files for an untyped instance receiver
                            imp_hits = [
                                nr for imp_f in imported_files
                                for nr in nodes_by_file.get(imp_f, [])
                                if nr["name"] == callee and nr["container"] is not None
                            ]
                            if len(imp_hits) == 1:
                                dst_nr = imp_hits[0]
                                tier, conf = "import", 0.85
                # 3. Bare identifier call (`fn()`)
                else:
                    if callee in external_aliases:
                        pass
                    elif callee in local_by_qkey:
                        dst_nr = local_by_qkey[callee]
                    elif callee in local_by_name:
                        top_local = [nr for nr in local_by_name[callee] if not nr["container"]]
                        if len(top_local) == 1:
                            dst_nr = top_local[0]
                    elif callee in imported_symbol:
                        dst_nr = imported_symbol[callee]
                        tier, conf = "import", 0.95
                    else:
                        # Check globally unique non-member production symbol
                        global_cands = [
                            nr for nr in by_name.get(callee, [])
                            if not nr["container"] and nr["role"] == "production"
                        ]
                        if len(global_cands) == 1:
                            dst_nr = global_cands[0]
                            tier, conf = "unique", 0.75

                if dst_nr is not None and dst_nr["id"] != src_id:
                    conn.execute(
                        "INSERT OR IGNORE INTO edges(src_id, dst_id, predicate, site_line, confidence, tier) "
                        "VALUES (?, ?, 'CALLS', ?, ?, ?)",
                        (src_id, dst_nr["id"], line, conf, tier),
                    )
                else:
                    label = f"{recv}.{callee}" if recv else callee
                    if label not in unresolved_by_src[src_id]:
                        unresolved_by_src[src_id].append(label)

            # Persist unresolved calls cleanly on caller nodes
            conn.execute("UPDATE nodes SET unresolved_calls = '[]' WHERE file_path = ?", (rel,))
            for src_id, names in unresolved_by_src.items():
                conn.execute(
                    "UPDATE nodes SET unresolved_calls = ? WHERE id = ?",
                    (json.dumps(names[:MAX_UNRESOLVED_CALLS]), src_id),
                )

    # -- graph health & target resolution ----------------------------------

    def _graph_health(self, conn: sqlite3.Connection) -> tuple[str, str | None]:
        n_nodes = conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
        n_files = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        n_edges = conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
        if n_files == 0 or n_nodes == 0:
            return "empty", "no supported source files indexed in this workspace"
        if n_nodes > 20 and n_edges == 0:
            return "degraded", f"{n_nodes} nodes but 0 edges; call and import relationships are unavailable"
        return "ok", None

    def _resolve_target(
        self,
        conn: sqlite3.Connection,
        target: str,
        *,
        kind: str | None = None,
        path: str | None = None,
        pick: int | None = None,
        include_tests: bool = True,
    ) -> tuple[sqlite3.Row | None, list[sqlite3.Row], str | None]:
        """Resolve a target (id prefix, path, ``Class.method``, or symbol name).

        Returns ``(chosen_row, tied_or_ambiguous_candidates, notice_code)``.
        """
        raw = (target or "").strip()
        if not raw:
            return None, [], None

        # 8..16 hex id prefix lookup
        if re.fullmatch(r"[0-9a-f]{8,16}", raw):
            rows = conn.execute("SELECT * FROM nodes WHERE id LIKE ? LIMIT 10", (raw + "%",)).fetchall()
            if len(rows) == 1:
                return rows[0], [], None
            if len(rows) > 1:
                idx = (pick - 1) if (pick and 1 <= pick <= len(rows)) else 0
                return rows[idx], rows, "ambiguous_target"

        norm_path = raw.replace("\\", "/").lstrip("./")
        clauses: list[str] = []
        params: list[Any] = []
        if kind:
            clauses.append("kind = ?")
            params.append(kind.lower())
        if path:
            clauses.append("file_path LIKE ?")
            params.append(f"%{path.replace(chr(92), '/')}%")
        if not include_tests:
            clauses.append("role NOT IN ('test', 'fixture')")
        where_extra = (" AND " + " AND ".join(clauses)) if clauses else ""

        # Exact file path or file basename
        if "/" in norm_path or "." in norm_path:
            frows = conn.execute(
                f"SELECT * FROM nodes WHERE kind = 'file' AND (file_path = ? OR file_path LIKE ?){where_extra} "
                "ORDER BY LENGTH(file_path) ASC, file_path ASC LIMIT 20",
                [norm_path, f"%/{norm_path}", *params],
            ).fetchall()
            if frows:
                exact = [r for r in frows if r["file_path"] == norm_path]
                pool = exact or frows
                idx = (pick - 1) if (pick and 1 <= pick <= len(pool)) else 0
                notice = "ambiguous_target" if len(pool) > 1 and not pick else None
                return pool[idx], pool[:8] if len(pool) > 1 else [], notice

        # Qualified `Class.method` or `Class#method`
        if "." in raw or "#" in raw:
            qnorm = raw.replace("#", ".")
            qrows = conn.execute(
                f"SELECT * FROM nodes WHERE LOWER(qkey) = LOWER(?){where_extra} "
                "ORDER BY CASE role WHEN 'production' THEN 0 WHEN 'tooling' THEN 1 ELSE 2 END, file_path, line_start LIMIT 25",
                [qnorm, *params],
            ).fetchall()
            if qrows:
                idx = (pick - 1) if (pick and 1 <= pick <= len(qrows)) else 0
                notice = "ambiguous_target" if len(qrows) > 1 and not pick else None
                return qrows[idx], qrows[:8] if len(qrows) > 1 else [], notice

        # Exact symbol name (case-sensitive first, then case-insensitive)
        rows = conn.execute(
            f"SELECT * FROM nodes WHERE name = ? COLLATE NOCASE{where_extra} LIMIT 100",
            [raw, *params],
        ).fetchall()

        if not rows:
            # Prefix / substring fallback
            rows = conn.execute(
                f"SELECT * FROM nodes WHERE (name LIKE ? COLLATE NOCASE OR qkey LIKE ? COLLATE NOCASE){where_extra} LIMIT 50",
                [f"%{raw}%", f"%{raw}%", *params],
            ).fetchall()
            if not rows:
                return None, [], None
            fuzzy = True
        else:
            fuzzy = False

        def _score(r: sqlite3.Row) -> tuple[int, int, int, int, str, int]:
            exact_case = 0 if r["name"] == raw else 1
            exact_ci = 0 if r["name"].lower() == raw.lower() else 1
            role_rank = 0 if r["role"] == "production" else (1 if r["role"] == "tooling" else 2)
            kind_rank = 0 if r["kind"] in ("class", "interface", "trait", "function", "method") else (
                1 if r["kind"] == "file" else 2
            )
            return (exact_ci, exact_case, role_rank, kind_rank, r["file_path"], r["line_start"])

        ranked = sorted(rows, key=_score)
        # Round-robin top tie group across files so one file doesn't crowd out others
        best_tier = _score(ranked[0])[:4]
        ties = [r for r in ranked if _score(r)[:4] == best_tier]
        if len(ties) > 1:
            by_file: dict[str, list[sqlite3.Row]] = defaultdict(list)
            for r in ties:
                by_file[r["file_path"]].append(r)
            rr: list[sqlite3.Row] = []
            keys = sorted(by_file.keys())
            while any(by_file[k] for k in keys):
                for k in keys:
                    if by_file[k]:
                        rr.append(by_file[k].pop(0))
            candidates = rr + [r for r in ranked if _score(r)[:4] != best_tier]
        else:
            candidates = ranked

        if pick is not None and 1 <= pick <= len(candidates):
            return candidates[pick - 1], [], None
        notice = "fuzzy_match" if fuzzy else ("ambiguous_target" if len(ties) > 1 else None)
        return candidates[0], candidates[:8] if (len(ties) > 1 or fuzzy) else [], notice

    def _format_resolution_notice(self, target: str, chosen: sqlite3.Row, candidates: list[sqlite3.Row], notice: str | None) -> list[str]:
        if not notice or not candidates:
            return []
        lines = [llm_line("diagnostic", [
            ("code", notice),
            ("target", target),
            ("chosen", f"{chosen['qkey']} ({chosen['file_path']}:{chosen['line_start']})"),
            ("shown", len(candidates)),
            ("message", f"{target!r} matched {len(candidates)} candidates; showing #1. Pass pick=N or path= to select another."),
        ])]
        for i, c in enumerate(candidates, 1):
            lines.append(llm_line("candidate", [
                ("n", i),
                ("name", c["name"]),
                ("kind", c["kind"]),
                ("path", c["file_path"]),
                ("lines", f"{c['line_start']}-{c['line_end']}"),
                ("container", c["container"]),
                ("id", _short_id(c["id"])),
            ]))
        return lines

    def _text_match_fallback(self, conn: sqlite3.Connection, term: str, limit: int = 8) -> list[str]:
        """When a name is not a code symbol, report bounded production source lines mentioning it."""
        if not term or len(term) < 2:
            return []
        rx = re.compile(rf"(?<![\w$]){re.escape(term)}(?![\w$])")
        hits: list[tuple[int, str, int, str]] = []
        for r in conn.execute("SELECT path FROM files WHERE role = 'production' ORDER BY path").fetchall():
            rel = r["path"]
            lines = self._read_lines(rel)
            for idx, ln in enumerate(lines, 1):
                if rx.search(ln):
                    is_assign = 0 if re.search(rf"\b{re.escape(term)}\s*[:=]", ln) else 1
                    hits.append((is_assign, rel, idx, ln.strip()[:MAX_SNIPPET_CHARS]))
                    break
        if not hits:
            return []
        hits.sort()
        shown = hits[:limit]
        out = [llm_line("note", [
            ("code", "text_matches"),
            ("target", term),
            ("shown", len(shown)),
            ("total", len(hits)),
            ("message", f"{term!r} is not a code symbol in the graph; source files mentioning it:"),
        ])]
        for i, (_, rel, lineno, snippet) in enumerate(shown, 1):
            out.append(llm_line("match", [("n", i), ("path", rel), ("line", lineno), ("text", snippet)]))
        return out

    # -----------------------------------------------------------------------
    # Public Tool 1: graph_search
    # -----------------------------------------------------------------------

    def query_search(
        self,
        term: str,
        *,
        kind: str | None = None,
        path: str | None = None,
        include_tests: bool = False,
        limit: int = 15,
    ) -> str:
        self.sync()
        term = (term or "").strip()
        if not term:
            return llm_error("usage_error", "graph_search requires a non-empty <term>.")
        limit = max(1, min(int(limit or 15), 100))

        with self._lock:
            conn = self._connect()
            try:
                clauses = ["(name LIKE ? COLLATE NOCASE OR qkey LIKE ? COLLATE NOCASE)"]
                params: list[Any] = [f"%{term}%", f"%{term}%"]
                if kind:
                    clauses.append("kind = ?")
                    params.append(kind.lower())
                if path:
                    clauses.append("file_path LIKE ?")
                    params.append(f"%{path.replace(chr(92), '/')}%")
                where_all = " AND ".join(clauses)
                rows = conn.execute(f"SELECT * FROM nodes WHERE {where_all} LIMIT 400", params).fetchall()

                hidden_tests = 0
                filtered: list[sqlite3.Row] = []
                for r in rows:
                    if not include_tests and r["role"] in ("test", "fixture"):
                        hidden_tests += 1
                        continue
                    filtered.append(r)

                def _rank(r: sqlite3.Row) -> tuple[int, int, int, int, str, int]:
                    low = term.lower()
                    nl = r["name"].lower()
                    ql = r["qkey"].lower()
                    match_tier = (
                        0 if r["name"] == term else
                        1 if nl == low else
                        2 if ql == low else
                        3 if nl.startswith(low) else
                        4
                    )
                    kind_tier = 0 if r["kind"] in ("class", "interface", "trait", "function", "method") else (
                        1 if r["kind"] == "constant" else 2
                    )
                    role_tier = 0 if r["role"] == "production" else 1
                    return (match_tier, role_tier, kind_tier, len(r["name"]), r["file_path"], r["line_start"])

                filtered.sort(key=_rank)
                shown = filtered[:limit]
                # Detect duplicate (name, kind, path) to decide if id= is needed
                dup_keys = Counter((r["name"], r["kind"], r["file_path"]) for r in shown)

                out = [llm_line("search", [
                    ("term", term),
                    ("shown", len(shown)),
                    ("total", len(filtered)),
                    ("hidden_tests", hidden_tests if hidden_tests > 0 else None),
                ])]
                for r in shown:
                    need_id = dup_keys[(r["name"], r["kind"], r["file_path"])] > 1
                    out.append(llm_line("node", [
                        ("name", r["name"]),
                        ("kind", r["kind"]),
                        ("path", r["file_path"]),
                        ("lines", f"{r['line_start']}-{r['line_end']}" if r["kind"] != "file" else None),
                        ("container", r["container"]),
                        ("role", r["role"] if r["role"] != "production" else None),
                        ("sig", r["signature"] if r["kind"] != "file" and r["signature"] else None),
                        ("id", _short_id(r["id"]) if need_id else None),
                    ]))
                if not shown:
                    text_fb = self._text_match_fallback(conn, term, limit=6)
                    if text_fb:
                        out.extend(text_fb)
                    else:
                        hint_msg = (
                            "No symbol matched. Try one identifier word, pass include_tests=true, "
                            "or use search for literal text/regex."
                        )
                        out.append(llm_line("hint", [("text", hint_msg)]))
                elif len(filtered) > limit:
                    out.append(llm_line("diagnostic", [
                        ("code", "results_truncated"),
                        ("message", f"{len(filtered)} matches; showing {limit}. Narrow with kind= or path= or raise limit."),
                    ]))
                return "\n".join(out)
            finally:
                conn.close()

    # -----------------------------------------------------------------------
    # Public Tool 2: graph_neighbors (callers|callees|imports|imported_by|overrides)
    # -----------------------------------------------------------------------

    def query_neighbors(
        self,
        symbol: str,
        relation: str,
        *,
        path: str | None = None,
        pick: int | None = None,
        limit: int = 30,
        offset: int = 0,
    ) -> str:
        self.sync()
        rel_kind = (relation or "").strip().lower().replace("-", "_")
        valid = ("callers", "callees", "imports", "imported_by", "overrides")
        if rel_kind not in valid:
            return llm_error("usage_error", f"relation must be one of: {', '.join(valid)}")
        limit = max(1, min(int(limit or 30), 100))
        offset = max(0, int(offset or 0))

        with self._lock:
            conn = self._connect()
            try:
                target_kind = "file" if rel_kind in ("imports", "imported_by") and ("/" in symbol or "." in symbol) else None
                chosen, cands, notice = self._resolve_target(conn, symbol, kind=target_kind, path=path, pick=pick)
                if chosen is None:
                    fb = self._text_match_fallback(conn, symbol)
                    if fb:
                        return "\n".join(fb)
                    return llm_error("unresolved_target", f"Symbol or file {symbol!r} was not found in the code graph.")

                out = self._format_resolution_notice(symbol, chosen, cands, notice)

                if rel_kind == "overrides":
                    out.extend(self._query_overrides_rows(conn, chosen, limit=limit, offset=offset))
                    return "\n".join(out)

                # For imports/imported_by on a symbol, pivot to its file node
                anchor = chosen
                if rel_kind in ("imports", "imported_by") and chosen["kind"] != "file":
                    fnode = conn.execute(
                        "SELECT * FROM nodes WHERE file_path = ? AND kind = 'file'", (chosen["file_path"],)
                    ).fetchone()
                    if fnode:
                        anchor = fnode

                if rel_kind == "callers":
                    rows = conn.execute(
                        "SELECT n.*, e.site_line, e.confidence, e.tier "
                        "FROM edges e JOIN nodes n ON n.id = e.src_id "
                        "WHERE e.dst_id = ? AND e.predicate = 'CALLS' "
                        "ORDER BY CASE n.role WHEN 'production' THEN 0 ELSE 1 END, n.file_path, e.site_line",
                        (anchor["id"],),
                    ).fetchall()
                elif rel_kind == "callees":
                    rows = conn.execute(
                        "SELECT n.*, e.site_line, e.confidence, e.tier "
                        "FROM edges e JOIN nodes n ON n.id = e.dst_id "
                        "WHERE e.src_id = ? AND e.predicate = 'CALLS' "
                        "ORDER BY e.site_line, n.file_path, n.line_start",
                        (anchor["id"],),
                    ).fetchall()
                elif rel_kind == "imports":
                    rows = conn.execute(
                        "SELECT n.*, e.site_line, e.confidence, e.tier "
                        "FROM edges e JOIN nodes n ON n.id = e.dst_id "
                        "WHERE e.src_id = ? AND e.predicate = 'IMPORTS' "
                        "ORDER BY e.site_line, n.file_path",
                        (anchor["id"],),
                    ).fetchall()
                else:  # imported_by
                    rows = conn.execute(
                        "SELECT n.*, e.site_line, e.confidence, e.tier "
                        "FROM edges e JOIN nodes n ON n.id = e.src_id "
                        "WHERE e.dst_id = ? AND e.predicate = 'IMPORTS' "
                        "ORDER BY CASE n.role WHEN 'production' THEN 0 ELSE 1 END, n.file_path, e.site_line",
                        (anchor["id"],),
                    ).fetchall()

                total = len(rows)
                page = rows[offset:offset + limit]
                out.append(llm_line(rel_kind, [
                    ("target", anchor["qkey"]),
                    ("path", anchor["file_path"]),
                    ("offset", offset if offset > 0 else None),
                    ("shown", len(page)),
                    ("total", total),
                ]))

                file_cache: dict[str, list[str]] = {}

                def _lines_for(fp: str) -> list[str]:
                    if fp not in file_cache:
                        file_cache[fp] = self._read_lines(fp)
                    return file_cache[fp]

                for r in page:
                    site_file = r["file_path"] if rel_kind in ("callers", "imported_by") else anchor["file_path"]
                    site_line = r["site_line"]
                    snippet = _snippet_at(_lines_for(site_file), site_line) if site_line else ""
                    site_val: Any = None
                    if site_line:
                        site_val = site_line if site_file == r["file_path"] else f"{site_file}:{site_line}"
                    out.append(llm_line("ref", [
                        ("name", r["qkey"] if r["kind"] != "file" else r["name"]),
                        ("kind", r["kind"]),
                        ("path", r["file_path"]),
                        ("lines", f"{r['line_start']}-{r['line_end']}" if r["kind"] != "file" else None),
                        ("site", site_val),
                        ("role", r["role"] if r["role"] != "production" else None),
                        ("tier", r["tier"] if r["tier"] != "same_file" else None),
                        ("snippet", snippet or None),
                    ]))

                if offset + len(page) < total:
                    next_off = offset + len(page)
                    out.append(llm_line("diagnostic", [
                        ("code", "results_truncated"),
                        ("next_offset", next_off),
                        ("message", f"{total} {rel_kind}; showing {offset + 1}-{offset + len(page)}. Next: offset={next_off}"),
                    ]))
                elif offset > 0 and not page:
                    out.append(llm_line("diagnostic", [
                        ("code", "offset_past_end"),
                        ("message", f"offset={offset} is past total={total}."),
                    ]))
                if rel_kind == "callees":
                    unresolved = json.loads(anchor["unresolved_calls"] or "[]")
                    if unresolved:
                        out.append(llm_line("note", [
                            ("code", "unresolved_calls"),
                            ("count", len(unresolved)),
                            ("names", ",".join(unresolved[:10])),
                        ]))
                return "\n".join(out)
            finally:
                conn.close()

    def _query_overrides_rows(self, conn: sqlite3.Connection, target: sqlite3.Row, *, limit: int, offset: int) -> list[str]:
        if not target["container"]:
            return [
                llm_line("overrides", [("target", target["qkey"]), ("shown", 0), ("total", 0)]),
                llm_line("diagnostic", [("code", "no_owner_type"), ("message", f"{target['qkey']!r} is not a method of a class/interface/trait.")]),
            ]
        owner = conn.execute(
            "SELECT * FROM nodes WHERE file_path = ? AND qkey = ?",
            (target["file_path"], target["container"]),
        ).fetchone()
        if not owner:
            return [llm_line("overrides", [("target", target["qkey"]), ("shown", 0), ("total", 0)])]

        mname = target["name"]
        rows_out: list[tuple[str, int, sqlite3.Row, sqlite3.Row]] = []  # (relation, depth, owner_node, method_node)

        # Walk supertypes up to depth 5
        visited_up = {owner["id"]}
        frontier = deque([(owner, 0)])
        roots: list[sqlite3.Row] = []
        while frontier:
            cur, depth = frontier.popleft()
            if depth >= 5:
                continue
            parents = conn.execute(
                "SELECT n.* FROM edges e JOIN nodes n ON n.id = e.dst_id "
                "WHERE e.src_id = ? AND e.predicate = 'EXTENDS'",
                (cur["id"],),
            ).fetchall()
            if not parents and cur["id"] != owner["id"]:
                roots.append(cur)
            for p in parents:
                if p["id"] in visited_up:
                    continue
                visited_up.add(p["id"])
                meth = conn.execute(
                    "SELECT * FROM nodes WHERE file_path = ? AND container = ? AND name = ?",
                    (p["file_path"], p["qkey"], mname),
                ).fetchone()
                if meth:
                    rel_label = "implements" if p["kind"] in ("interface", "trait") else "overrides"
                    rows_out.append((rel_label, depth + 1, p, meth))
                frontier.append((p, depth + 1))

        # Walk subtypes down to depth 5
        visited_dn = {owner["id"]}
        frontier = deque([(owner, 0)])
        while frontier:
            cur, depth = frontier.popleft()
            if depth >= 5:
                continue
            children = conn.execute(
                "SELECT n.* FROM edges e JOIN nodes n ON n.id = e.src_id "
                "WHERE e.dst_id = ? AND e.predicate = 'EXTENDS'",
                (cur["id"],),
            ).fetchall()
            for ch in children:
                if ch["id"] in visited_dn:
                    continue
                visited_dn.add(ch["id"])
                meth = conn.execute(
                    "SELECT * FROM nodes WHERE file_path = ? AND container = ? AND name = ?",
                    (ch["file_path"], ch["qkey"], mname),
                ).fetchone()
                if meth:
                    rows_out.append(("overridden_by", depth + 1, ch, meth))
                frontier.append((ch, depth + 1))

        # Walk sibling implementations under roots
        seen_method_ids = {target["id"]} | {m["id"] for _, _, _, m in rows_out}
        for rt in roots:
            children = conn.execute(
                "SELECT n.* FROM edges e JOIN nodes n ON n.id = e.src_id "
                "WHERE e.dst_id = ? AND e.predicate = 'EXTENDS'",
                (rt["id"],),
            ).fetchall()
            for ch in children:
                if ch["id"] == owner["id"]:
                    continue
                meth = conn.execute(
                    "SELECT * FROM nodes WHERE file_path = ? AND container = ? AND name = ?",
                    (ch["file_path"], ch["qkey"], mname),
                ).fetchone()
                if meth and meth["id"] not in seen_method_ids:
                    seen_method_ids.add(meth["id"])
                    rows_out.append(("sibling", 1, ch, meth))

        total = len(rows_out)
        page = rows_out[offset:offset + limit]
        lines = [llm_line("overrides", [
            ("target", target["qkey"]),
            ("owner", owner["qkey"]),
            ("shown", len(page)),
            ("total", total),
        ])]
        for rel_label, depth, own, meth in page:
            lines.append(llm_line("override", [
                ("name", meth["name"]),
                ("relation", rel_label),
                ("owner", own["qkey"]),
                ("kind", meth["kind"]),
                ("path", meth["file_path"]),
                ("lines", f"{meth['line_start']}-{meth['line_end']}"),
                ("depth", depth),
            ]))
        return lines

    # -----------------------------------------------------------------------
    # Public Tool 3: graph_impact
    # -----------------------------------------------------------------------

    @staticmethod
    def _subsystem_of(rel_path: str) -> str:
        parts = rel_path.split("/")
        if len(parts) <= 1:
            return "root"
        if len(parts) >= 3 and parts[0] in ("src", "lib", "packages", "arena"):
            return f"{parts[0]}/{parts[1]}"
        return parts[0]

    def query_impact(
        self,
        target: str,
        *,
        depth: int = 2,
        path: str | None = None,
        pick: int | None = None,
        limit: int = 15,
    ) -> str:
        self.sync()
        depth = max(1, min(int(depth or 2), 3))
        limit = max(1, min(int(limit or 15), 100))

        with self._lock:
            conn = self._connect()
            try:
                health, health_msg = self._graph_health(conn)
                chosen, cands, notice = self._resolve_target(conn, target, path=path, pick=pick)
                if chosen is None:
                    fb = self._text_match_fallback(conn, target)
                    if fb:
                        return "\n".join(fb)
                    return llm_error("unresolved_target", f"Target {target!r} was not found in the code graph.")

                out = self._format_resolution_notice(target, chosen, cands, notice)
                if health != "ok":
                    out.append(llm_line("graph", [("status", health), ("message", health_msg)]))

                # Seed nodes: target itself + its contained members (for file/class targets)
                seed_ids = [chosen["id"]]
                if chosen["kind"] in CONTAINER_KINDS:
                    members = conn.execute(
                        "SELECT id FROM nodes WHERE file_path = ? AND (container = ? OR ? = 'file')",
                        (chosen["file_path"], chosen["qkey"], chosen["kind"]),
                    ).fetchall()
                    seed_ids.extend(m["id"] for m in members if m["id"] != chosen["id"])

                # Reverse BFS along CALLS, IMPORTS, EXTENDS
                visited: dict[str, tuple[int, str, sqlite3.Row]] = {}  # id -> (hop, rel, node)
                seen_set = set(seed_ids)
                q = deque((sid, 0) for sid in seed_ids)
                while q:
                    cur_id, hop = q.popleft()
                    if hop >= depth:
                        continue
                    in_edges = conn.execute(
                        "SELECT n.*, e.predicate FROM edges e JOIN nodes n ON n.id = e.src_id "
                        "WHERE e.dst_id = ? AND e.predicate IN ('CALLS', 'IMPORTS', 'EXTENDS')",
                        (cur_id,),
                    ).fetchall()
                    for r in in_edges:
                        nid = r["id"]
                        if nid in seen_set:
                            continue
                        seen_set.add(nid)
                        visited[nid] = (hop + 1, r["predicate"].lower(), r)
                        q.append((nid, hop + 1))

                prod_deps = [item for item in visited.values() if item[2]["role"] != "test"]
                test_deps = [item for item in visited.values() if item[2]["role"] == "test"]
                affected_files = {item[2]["file_path"] for item in prod_deps if item[2]["file_path"] != chosen["file_path"]}
                subsystems: Counter[str] = Counter(self._subsystem_of(item[2]["file_path"]) for item in prod_deps)
                direct_count = sum(1 for hop, _, _ in prod_deps if hop == 1)

                # Honest risk classification
                if health != "ok":
                    risk = "unknown"
                elif len(affected_files) >= 12 or len(subsystems) >= 4 or direct_count >= 15:
                    risk = "critical"
                elif len(affected_files) >= 5 or len(subsystems) >= 2 or direct_count >= 6:
                    risk = "high"
                elif len(affected_files) >= 2 or direct_count >= 2:
                    risk = "medium"
                else:
                    risk = "low"

                out.append(llm_line("impact", [
                    ("target", chosen["qkey"]),
                    ("kind", chosen["kind"]),
                    ("path", chosen["file_path"]),
                    ("lines", f"{chosen['line_start']}-{chosen['line_end']}" if chosen["kind"] != "file" else None),
                    ("risk", risk),
                    ("depth", depth),
                    ("dependents", len(prod_deps)),
                    ("direct", direct_count),
                    ("files", len(affected_files)),
                    ("tests", len(test_deps)),
                ]))

                for sub, cnt in subsystems.most_common(8):
                    out.append(llm_line("bucket", [("subsystem", sub), ("dependents", cnt)]))

                # Sort affected dependents: direct first, then locality, then file/line
                prod_deps.sort(key=lambda item: (
                    item[0],
                    _locality_rank(chosen["file_path"], item[2]["file_path"]),
                    item[2]["file_path"],
                    item[2]["line_start"],
                ))
                shown_deps = prod_deps[:limit]
                for hop, pred, nr in shown_deps:
                    out.append(llm_line("dependent", [
                        ("name", nr["qkey"] if nr["kind"] != "file" else nr["name"]),
                        ("kind", nr["kind"]),
                        ("via", pred),
                        ("hop", hop),
                        ("path", nr["file_path"]),
                        ("lines", f"{nr['line_start']}-{nr['line_end']}" if nr["kind"] != "file" else None),
                    ]))
                if len(prod_deps) > limit:
                    out.append(llm_line("diagnostic", [
                        ("code", "results_truncated"),
                        ("message", f"{len(prod_deps)} dependents; showing {limit}. Raise limit or inspect with graph_neighbors."),
                    ]))

                # Affected test files (deduplicated by path)
                seen_tests: set[str] = set()
                for hop, pred, nr in sorted(test_deps, key=lambda x: (x[0], x[2]["file_path"])):
                    if nr["file_path"] in seen_tests:
                        continue
                    seen_tests.add(nr["file_path"])
                    out.append(llm_line("test", [("path", nr["file_path"]), ("hop", hop), ("via", pred)]))
                    if len(seen_tests) >= 8:
                        break
                return "\n".join(out)
            finally:
                conn.close()

    # -----------------------------------------------------------------------
    # Public Tool 4: graph_read
    # -----------------------------------------------------------------------

    _CURSOR_RE = re.compile(r"^(?P<path>.+?):(?P<start>\d+)-(?P<end>\d+)(?:@(?P<from>\d+))?$")

    def query_read(
        self,
        symbol: str,
        *,
        path: str | None = None,
        pick: int | None = None,
        max_lines: int = MAX_READ_LINES,
    ) -> str:
        self.sync()
        raw = (symbol or "").strip()
        if not raw:
            return llm_error("usage_error", "graph_read requires a <symbol> (symbol name, Class.method, path, or path:start-end).")
        cap = max(20, min(int(max_lines or MAX_READ_LINES), 600))

        # 1. Explicit range or continuation cursor (`path:start-end` or `path:start-end@from`)
        cm = self._CURSOR_RE.match(raw)
        if cm:
            rel = cm.group("path").replace("\\", "/").lstrip("./")
            lines = self._read_lines(rel)
            if not lines:
                return llm_error("unresolved_target", f"File {rel!r} does not exist or cannot be read.")
            span_start = max(1, int(cm.group("start")))
            span_end = min(len(lines), int(cm.group("end")))
            cur_from = int(cm.group("from")) if cm.group("from") else span_start
            if cur_from > span_end:
                return llm_error("usage_error", f"Cursor @{cur_from} is past span_end {span_end}.")
            is_cursor = cm.group("from") is not None
            actual_end = min(span_end, cur_from + cap - 1) if is_cursor else span_end
            truncated = actual_end < span_end
            nxt = f"{rel}:{span_start}-{span_end}@{actual_end + 1}" if truncated else None
            header = llm_line("file", [
                ("path", rel),
                ("line_start", cur_from),
                ("line_end", actual_end),
                ("target", "file-range"),
                ("truncated", True if truncated else None),
                ("total_lines", span_end - span_start + 1),
                ("span_end", span_end),
                ("next", nxt),
            ])
            body = "\n".join(f"{n}: {lines[n - 1]}" for n in range(cur_from, actual_end + 1))
            return f"{header}\n{body}"

        # 2. Resolve symbol or file via graph
        with self._lock:
            conn = self._connect()
            try:
                chosen, cands, notice = self._resolve_target(conn, raw, path=path, pick=pick)
                if chosen is None:
                    # Try direct workspace file path even if unsupported extension
                    lines = self._read_lines(raw)
                    if lines:
                        end = min(len(lines), cap)
                        trunc = end < len(lines)
                        header = llm_line("file", [
                            ("path", raw.replace("\\", "/").lstrip("./")),
                            ("line_start", 1),
                            ("line_end", end),
                            ("target", "file"),
                            ("truncated", True if trunc else None),
                            ("total_lines", len(lines)),
                            ("next", f"{raw}:1-{len(lines)}@{end + 1}" if trunc else None),
                        ])
                        body = "\n".join(f"{n}: {lines[n - 1]}" for n in range(1, end + 1))
                        return f"{header}\n{body}"
                    return llm_error("unresolved_target", f"Symbol or file {raw!r} was not found.")

                out = self._format_resolution_notice(raw, chosen, cands, notice)
                rel = chosen["file_path"]
                lines = self._read_lines(rel)
                if not lines:
                    return llm_error("file_not_found", f"Indexed file {rel!r} could not be read from disk.")
                if chosen["kind"] == "file":
                    span_start, span_end = 1, len(lines)
                    target_type = "file"
                else:
                    span_start, span_end = _anchor_span(lines, chosen["name"], chosen["line_start"], chosen["line_end"])
                    target_type = "symbol"

                actual_end = min(span_end, span_start + cap - 1)
                truncated = actual_end < span_end
                nxt = f"{rel}:{span_start}-{span_end}@{actual_end + 1}" if truncated else None
                out.append(llm_line("file", [
                    ("path", rel),
                    ("line_start", span_start),
                    ("line_end", actual_end),
                    ("target", target_type),
                    ("symbol", chosen["qkey"] if target_type == "symbol" else None),
                    ("kind", chosen["kind"] if target_type == "symbol" else None),
                    ("truncated", True if truncated else None),
                    ("total_lines", span_end - span_start + 1),
                    ("span_end", span_end if truncated else None),
                    ("next", nxt),
                ]))
                body = "\n".join(f"{n}: {lines[n - 1]}" for n in range(span_start, actual_end + 1))
                out.append(body)
                return "\n".join(out)
            finally:
                conn.close()

    # -----------------------------------------------------------------------
    # Public Tool 5: graph_context (target / path:line / issue)
    # -----------------------------------------------------------------------

    _AROUND_LINE_RE = re.compile(r"^(?P<path>.+?):(?P<line>\d+)$")

    def query_context(
        self,
        *,
        target: str | None = None,
        issue: str | None = None,
        path: str | None = None,
        pick: int | None = None,
        budget: int = 3000,
    ) -> str:
        self.sync()
        has_target = bool((target or "").strip())
        has_issue = bool((issue or "").strip())
        if has_target == has_issue:
            return llm_error("usage_error", "Pass exactly one of <target> or <issue> to graph_context.")
        max_chars = max(1200, min(int(budget or 3000) * 4, 48000))

        if has_issue:
            return self._context_for_issue((issue or "").strip(), max_chars=max_chars)

        raw_target = (target or "").strip()
        am = self._AROUND_LINE_RE.match(raw_target)
        if am:
            return self._context_around_line(am.group("path"), int(am.group("line")), max_chars=max_chars)
        return self._context_for_target(raw_target, path=path, pick=pick, max_chars=max_chars)

    def _trim_to_budget(self, lines: list[str], max_chars: int) -> str:
        kept: list[str] = []
        used = 0
        dropped = 0
        for ln in lines:
            if used + len(ln) + 1 > max_chars and len(kept) >= 3:
                dropped += 1
                continue
            kept.append(ln)
            used += len(ln) + 1
        if dropped:
            kept.append(llm_line("diagnostic", [
                ("code", "budget_trimmed"),
                ("dropped_rows", dropped),
                ("message", f"Trimmed {dropped} lower-priority rows to stay within budget."),
            ]))
        return "\n".join(kept)

    def _context_around_line(self, rel_raw: str, lineno: int, *, max_chars: int) -> str:
        """Ix-style `around path:line`: enclosing symbols (innermost first) + locality-ranked callers & tests."""
        rel = rel_raw.replace("\\", "/").lstrip("./")
        with self._lock:
            conn = self._connect()
            try:
                fnode = conn.execute("SELECT * FROM nodes WHERE file_path = ? AND kind = 'file'", (rel,)).fetchone()
                if not fnode:
                    return llm_error("unresolved_target", f"File {rel!r} is not in the code graph.")
                defs = conn.execute(
                    "SELECT * FROM nodes WHERE file_path = ? AND kind != 'file' "
                    "AND line_start <= ? AND line_end >= ? "
                    "ORDER BY (line_end - line_start) ASC, line_start ASC LIMIT 3",
                    (rel, lineno, lineno),
                ).fetchall()
                out = [llm_line("around", [("path", rel), ("line", lineno), ("symbols", len(defs))])]
                file_cache: dict[str, list[str]] = {}
                for d in defs:
                    callers = conn.execute(
                        "SELECT n.*, e.site_line FROM edges e JOIN nodes n ON n.id = e.src_id "
                        "WHERE e.dst_id = ? AND e.predicate = 'CALLS'",
                        (d["id"],),
                    ).fetchall()
                    prod_c = sorted(
                        [c for c in callers if c["role"] != "test"],
                        key=lambda c: (_locality_rank(rel, c["file_path"]), c["file_path"], c["site_line"] or 0),
                    )
                    test_c = sorted(
                        [c for c in callers if c["role"] == "test"],
                        key=lambda c: (c["file_path"], c["site_line"] or 0),
                    )
                    out.append(llm_line("symbol", [
                        ("name", d["qkey"]),
                        ("kind", d["kind"]),
                        ("lines", f"{d['line_start']}-{d['line_end']}"),
                        ("callers", len(prod_c)),
                        ("tests", len(test_c)),
                    ]))
                    for c in prod_c[:8]:
                        if c["file_path"] not in file_cache:
                            file_cache[c["file_path"]] = self._read_lines(c["file_path"])
                        out.append(llm_line("caller", [
                            ("of", d["name"]),
                            ("name", c["qkey"]),
                            ("site", f"{c['file_path']}:{c['site_line'] or c['line_start']}"),
                            ("snippet", _snippet_at(file_cache[c["file_path"]], c["site_line"]) or None),
                        ]))
                    for t in test_c[:5]:
                        out.append(llm_line("test", [
                            ("of", d["name"]),
                            ("name", t["qkey"]),
                            ("site", f"{t['file_path']}:{t['site_line'] or t['line_start']}"),
                        ]))
                importers = conn.execute(
                    "SELECT n.file_path, n.role, e.site_line FROM edges e JOIN nodes n ON n.id = e.src_id "
                    "WHERE e.dst_id = ? AND e.predicate = 'IMPORTS' ORDER BY n.file_path",
                    (fnode["id"],),
                ).fetchall()
                if importers:
                    out.append(llm_line("importers", [
                        ("shown", min(len(importers), 8)),
                        ("total", len(importers)),
                        ("tests", sum(1 for i in importers if i["role"] == "test")),
                    ]))
                    for imp in importers[:8]:
                        out.append(llm_line("importer", [("path", imp["file_path"]), ("site", imp["site_line"])]))
                return self._trim_to_budget(out, max_chars)
            finally:
                conn.close()

    def _context_for_target(
        self,
        target: str,
        *,
        path: str | None,
        pick: int | None,
        max_chars: int,
    ) -> str:
        with self._lock:
            conn = self._connect()
            try:
                health, health_msg = self._graph_health(conn)
                chosen, cands, notice = self._resolve_target(conn, target, path=path, pick=pick)
                if chosen is None:
                    fb = self._text_match_fallback(conn, target)
                    if fb:
                        return "\n".join(fb)
                    return llm_error("unresolved_target", f"Target {target!r} was not found in the code graph.")

                out = self._format_resolution_notice(target, chosen, cands, notice)
                if health != "ok":
                    out.append(llm_line("graph", [("status", health), ("message", health_msg)]))

                out.append(llm_line("context", [
                    ("target", chosen["qkey"]),
                    ("kind", chosen["kind"]),
                    ("path", chosen["file_path"]),
                    ("lines", f"{chosen['line_start']}-{chosen['line_end']}"),
                    ("role", chosen["role"] if chosen["role"] != "production" else None),
                    ("sig", chosen["signature"] if chosen["kind"] != "file" else None),
                ]))

                # Members (if file or class/interface/trait)
                if chosen["kind"] in CONTAINER_KINDS:
                    if chosen["kind"] == "file":
                        members = conn.execute(
                            "SELECT * FROM nodes WHERE file_path = ? AND kind != 'file' ORDER BY line_start LIMIT 30",
                            (chosen["file_path"],),
                        ).fetchall()
                    else:
                        members = conn.execute(
                            "SELECT * FROM nodes WHERE file_path = ? AND container = ? ORDER BY line_start LIMIT 30",
                            (chosen["file_path"], chosen["qkey"]),
                        ).fetchall()
                    for m in members:
                        out.append(llm_line("member", [
                            ("name", m["name"]),
                            ("kind", m["kind"]),
                            ("lines", f"{m['line_start']}-{m['line_end']}"),
                            ("sig", m["signature"] or None),
                        ]))

                # Bases & subclasses
                bases = conn.execute(
                    "SELECT n.* FROM edges e JOIN nodes n ON n.id = e.dst_id WHERE e.src_id = ? AND e.predicate = 'EXTENDS'",
                    (chosen["id"],),
                ).fetchall()
                for b in bases:
                    out.append(llm_line("extends", [("name", b["qkey"]), ("path", b["file_path"]), ("lines", f"{b['line_start']}-{b['line_end']}")]))
                subs = conn.execute(
                    "SELECT n.* FROM edges e JOIN nodes n ON n.id = e.src_id WHERE e.dst_id = ? AND e.predicate = 'EXTENDS' LIMIT 10",
                    (chosen["id"],),
                ).fetchall()
                for s in subs:
                    out.append(llm_line("extended_by", [("name", s["qkey"]), ("path", s["file_path"]), ("lines", f"{s['line_start']}-{s['line_end']}")]))

                # Direct callers (with call site snippets)
                callers = conn.execute(
                    "SELECT n.*, e.site_line FROM edges e JOIN nodes n ON n.id = e.src_id "
                    "WHERE e.dst_id = ? AND e.predicate = 'CALLS' "
                    "ORDER BY CASE n.role WHEN 'production' THEN 0 ELSE 1 END, n.file_path, e.site_line",
                    (chosen["id"],),
                ).fetchall()
                file_cache: dict[str, list[str]] = {}
                for c in callers[:12]:
                    if c["file_path"] not in file_cache:
                        file_cache[c["file_path"]] = self._read_lines(c["file_path"])
                    out.append(llm_line("caller", [
                        ("name", c["qkey"]),
                        ("path", c["file_path"]),
                        ("lines", f"{c['line_start']}-{c['line_end']}"),
                        ("site", c["site_line"]),
                        ("role", c["role"] if c["role"] != "production" else None),
                        ("snippet", _snippet_at(file_cache[c["file_path"]], c["site_line"]) or None),
                    ]))
                if len(callers) > 12:
                    out.append(llm_line("note", [("callers_total", len(callers)), ("shown", 12)]))

                # Direct callees
                callees = conn.execute(
                    "SELECT n.*, e.site_line FROM edges e JOIN nodes n ON n.id = e.dst_id "
                    "WHERE e.src_id = ? AND e.predicate = 'CALLS' ORDER BY e.site_line LIMIT 12",
                    (chosen["id"],),
                ).fetchall()
                for c in callees:
                    out.append(llm_line("callee", [
                        ("name", c["qkey"]),
                        ("kind", c["kind"]),
                        ("path", c["file_path"]),
                        ("lines", f"{c['line_start']}-{c['line_end']}"),
                        ("site", c["site_line"]),
                    ]))

                # File imports & importers
                fnode = chosen if chosen["kind"] == "file" else conn.execute(
                    "SELECT * FROM nodes WHERE file_path = ? AND kind = 'file'", (chosen["file_path"],)
                ).fetchone()
                if fnode:
                    imps = conn.execute(
                        "SELECT n.file_path, e.site_line FROM edges e JOIN nodes n ON n.id = e.dst_id "
                        "WHERE e.src_id = ? AND e.predicate = 'IMPORTS' ORDER BY e.site_line LIMIT 12",
                        (fnode["id"],),
                    ).fetchall()
                    for im in imps:
                        out.append(llm_line("imports", [("path", im["file_path"]), ("site", im["site_line"])]))
                    imp_by = conn.execute(
                        "SELECT n.file_path, n.role, e.site_line FROM edges e JOIN nodes n ON n.id = e.src_id "
                        "WHERE e.dst_id = ? AND e.predicate = 'IMPORTS' "
                        "ORDER BY CASE n.role WHEN 'production' THEN 0 ELSE 1 END, n.file_path LIMIT 12",
                        (fnode["id"],),
                    ).fetchall()
                    for im in imp_by:
                        out.append(llm_line("imported_by", [
                            ("path", im["file_path"]),
                            ("site", im["site_line"]),
                            ("role", im["role"] if im["role"] != "production" else None),
                        ]))

                return self._trim_to_budget(out, max_chars)
            finally:
                conn.close()

    def _context_for_issue(self, issue_text: str, *, max_chars: int) -> str:
        """Lexical-first BM25 over production source files + bounded 10% graph-start/neighbor boost."""
        with self._lock:
            conn = self._connect()
            try:
                prod_files = [
                    r["path"] for r in conn.execute(
                        "SELECT path FROM files WHERE role IN ('production', 'tooling') ORDER BY path"
                    ).fetchall()
                ]
                if not prod_files:
                    return llm_error("workspace_empty", "No production source files are indexed in this workspace.")

                known_set = set(prod_files)
                path_starts, name_cands = _extract_issue_candidates(issue_text, known_set)

                # Resolve named symbols in the issue to exact definitions
                start_nodes: list[sqlite3.Row] = []
                start_files: set[str] = set(path_starts)
                for cand in name_cands:
                    if len(start_nodes) >= 5:
                        break
                    nr, _, notice = self._resolve_target(conn, cand, include_tests=False)
                    if nr is not None and notice != "fuzzy_match" and nr["file_path"] in known_set:
                        start_nodes.append(nr)
                        start_files.add(nr["file_path"])

                # 1-hop graph neighbors of starting points
                near_files: dict[str, str] = {}
                for sn in start_nodes:
                    for edge_q in (
                        "SELECT n.file_path FROM edges e JOIN nodes n ON n.id = e.src_id WHERE e.dst_id = ?",
                        "SELECT n.file_path FROM edges e JOIN nodes n ON n.id = e.dst_id WHERE e.src_id = ?",
                    ):
                        for r in conn.execute(edge_q, (sn["id"],)).fetchall():
                            fp = r["file_path"]
                            if fp in known_set and fp != sn["file_path"] and fp not in near_files:
                                near_files[fp] = f"1-hop from {sn['name']}"

                # BM25 scoring over production source files
                query_terms = _tokenize_identifier(issue_text)
                query_tf = Counter(query_terms)
                doc_tfs: dict[str, Counter[str]] = {}
                doc_lens: dict[str, int] = {}
                df: Counter[str] = Counter()

                for rel in prod_files:
                    p = self._resolve_disk_path(rel)
                    if p is None:
                        continue
                    try:
                        if p.stat().st_size > MAX_BM25_BYTES:
                            continue
                        text = p.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                    toks = _tokenize_identifier(rel + "\n" + text)
                    if not toks:
                        continue
                    tf = Counter(toks)
                    doc_tfs[rel] = tf
                    doc_lens[rel] = len(toks)
                    for t in query_tf:
                        if t in tf:
                            df[t] += 1

                n_docs = max(1, len(doc_tfs))
                avg_dl = (sum(doc_lens.values()) / n_docs) if doc_lens else 1.0
                k1, b = 1.5, 0.75
                bm25_scores: dict[str, float] = {}
                for rel, tf in doc_tfs.items():
                    dl = doc_lens[rel]
                    score = 0.0
                    for term, q_weight in query_tf.items():
                        f = tf.get(term, 0)
                        if f <= 0:
                            continue
                        idf = math.log(1.0 + (n_docs - df[term] + 0.5) / (df[term] + 0.5))
                        denom = f + k1 * (1.0 - b + b * (dl / avg_dl))
                        score += min(q_weight, 3) * idf * (f * (k1 + 1.0)) / denom
                    if score > 0:
                        bm25_scores[rel] = score

                max_bm25 = max(bm25_scores.values(), default=1.0)
                final_scores: list[tuple[float, str, str]] = []
                for rel in set(bm25_scores) | start_files | set(near_files):
                    base = bm25_scores.get(rel, 0.0)
                    reason = "lexical"
                    if rel in start_files:
                        base += 0.10 * max_bm25
                        reason = "mentioned+lexical"
                    elif rel in near_files:
                        base += 0.10 * base if base > 0 else 0.05 * max_bm25
                        reason = near_files[rel]
                    if base > 0:
                        final_scores.append((base, rel, reason))

                final_scores.sort(key=lambda x: (-x[0], x[1]))
                top_files = final_scores[:12]

                out = [llm_line("context_issue", [
                    ("starts", len(start_nodes) + len(path_starts)),
                    ("ranked_files", len(top_files)),
                ])]
                for sn in start_nodes:
                    out.append(llm_line("start", [
                        ("name", sn["qkey"]),
                        ("kind", sn["kind"]),
                        ("path", sn["file_path"]),
                        ("lines", f"{sn['line_start']}-{sn['line_end']}"),
                    ]))
                for score, rel, reason in top_files:
                    out.append(llm_line("file", [
                        ("path", rel),
                        ("score", f"{score:.2f}"),
                        ("reason", reason),
                    ]))
                    # Top definitions inside the leading 5 files
                    if len(out) < 45:
                        defs = conn.execute(
                            "SELECT name, kind, line_start, line_end FROM nodes "
                            "WHERE file_path = ? AND kind IN ('class', 'interface', 'trait', 'function', 'method') "
                            "ORDER BY line_start LIMIT 8",
                            (rel,),
                        ).fetchall()
                        for d in defs:
                            out.append(llm_line("def", [
                                ("path", rel),
                                ("name", d["name"]),
                                ("kind", d["kind"]),
                                ("lines", f"{d['line_start']}-{d['line_end']}"),
                            ]))
                if not top_files:
                    out.append(llm_line("hint", [
                        ("text", "No matching source files found for issue text; try graph_search with a specific symbol name."),
                    ]))
                return self._trim_to_budget(out, max_chars)
            finally:
                conn.close()

    # -----------------------------------------------------------------------
    # Diagnostics / Stats
    # -----------------------------------------------------------------------

    def stats(self, sync_first: bool = True) -> dict[str, Any]:
        if sync_first:
            self.sync()
        with self._lock:
            if not self.db_path.is_file():
                return {"indexed": False, "files": 0, "nodes": 0, "edges": 0, "by_kind": {}, "by_language": {}}
            conn = self._connect()
            try:
                self._ensure_schema(conn)
                n_files = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
                n_nodes = conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
                n_edges = conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
                by_kind = {
                    r["kind"]: r["c"]
                    for r in conn.execute("SELECT kind, COUNT(*) AS c FROM nodes GROUP BY kind").fetchall()
                }
                by_pred = {
                    r["predicate"]: r["c"]
                    for r in conn.execute("SELECT predicate, COUNT(*) AS c FROM edges GROUP BY predicate").fetchall()
                }
                by_lang = {
                    r["language"]: r["c"]
                    for r in conn.execute("SELECT language, COUNT(*) AS c FROM files GROUP BY language").fetchall()
                }
                ts_row = conn.execute("SELECT value FROM meta WHERE key = 'last_indexed_ts'").fetchone()
                health, health_msg = self._graph_health(conn)
                return {
                    "indexed": n_files > 0,
                    "status": health,
                    "message": health_msg,
                    "files": n_files,
                    "nodes": n_nodes,
                    "edges": n_edges,
                    "by_kind": by_kind,
                    "by_predicate": by_pred,
                    "by_language": by_lang,
                    "last_indexed_ts": int(ts_row["value"]) if ts_row else None,
                    "db_path": str(self.db_path),
                }
            finally:
                conn.close()
