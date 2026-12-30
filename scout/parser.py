"""Language-aware parsing for card generation.

Uses regex-based extraction with a trait-like interface so tree-sitter
can be plugged in later. Covers the top languages well enough for v0.1.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

# Bump whenever parser output changes, so cached cards get rebuilt.
PARSER_VERSION = 2

LANGUAGE_MAP: dict[str, str] = {
    ".py": "python", ".pyi": "python",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".tsx": "typescript", ".jsx": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".rb": "ruby",
    ".php": "php",
    ".c": "c", ".h": "c",
    ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".hpp": "cpp",
    ".cs": "csharp",
    ".swift": "swift",
    ".kt": "kotlin", ".kts": "kotlin",
    ".scala": "scala",
    ".sh": "shell", ".bash": "shell", ".zsh": "shell",
    ".lua": "lua",
    ".r": "r", ".R": "r",
    ".sql": "sql",
    ".tf": "terraform", ".hcl": "terraform",
    ".yaml": "yaml", ".yml": "yaml",
    ".toml": "toml",
    ".json": "json",
    ".md": "markdown",
    ".html": "html", ".htm": "html",
    ".css": "css", ".scss": "scss", ".less": "less",
    ".vue": "vue", ".svelte": "svelte",
    ".zig": "zig",
    ".ex": "elixir", ".exs": "elixir",
    ".erl": "erlang",
    ".clj": "clojure",
    ".dart": "dart",
    ".el": "elisp",
    ".nim": "nim",
    ".v": "vlang",
    ".ml": "ocaml", ".mli": "ocaml",
    ".hs": "haskell",
    ".fs": "fsharp", ".fsx": "fsharp",
    ".cr": "crystal",
    ".pp": "puppet",
    ".proto": "protobuf",
    ".graphql": "graphql", ".gql": "graphql",
}


@dataclass
class ParseResult:
    language: str
    imports: list[str] = field(default_factory=list)
    exports: list[str] = field(default_factory=list)
    functions: list[str] = field(default_factory=list)
    classes: list[str] = field(default_factory=list)
    types: list[str] = field(default_factory=list)
    constants: list[str] = field(default_factory=list)


def detect_language(path: Path) -> str | None:
    return LANGUAGE_MAP.get(path.suffix.lower())


def parse_file(path: Path, content: str | None = None) -> ParseResult | None:
    lang = detect_language(path)
    if lang is None:
        return None

    if content is None:
        try:
            content = path.read_text(errors="replace")
        except (OSError, PermissionError):
            return None

    result = ParseResult(language=lang)

    lines = content.splitlines()
    if len(lines) > 10_000:
        lines = lines[:10_000]

    parser = _PARSERS.get(lang, _parse_generic)
    parser(lines, result)

    result.imports = result.imports[:30]
    result.exports = result.exports[:50]
    result.functions = result.functions[:50]
    result.classes = result.classes[:30]
    result.types = result.types[:30]
    result.constants = result.constants[:20]

    return result


# How far to look for the end of a signature, in characters. FastAPI.__init__
# documents its parameters inline and needs about 30,000.
_MAX_SIGNATURE = 50_000

_PY_STRING = (
    r'"""(?:\\.|[^\\])*?"""'
    r"|'''(?:\\.|[^\\])*?'''"
    # A plain string that is never closed ends with its line
    r'|"(?:\\.|[^"\\\n])*"?'
    r"|'(?:\\.|[^'\\\n])*'?"
)

# Strings and comments come first, so nothing inside them counts as a bracket.
# Group 1 is the start of another definition.
_PY_TOKEN = re.compile(
    _PY_STRING + r"|#[^\n]*|\\\n"
    r"|(\n[ \t]*(?:async[ \t]+)?(?:def|class)\b)"
    r"|[()\[\]{}:\n]",
    re.DOTALL,
)

# Group 1 is a string, anything else is a run of line breaks and comments.
_PY_LINE_BREAK = re.compile(
    rf"({_PY_STRING})|(?:[ \t]*(?:#[^\n]*|\\)?\n)+[ \t]*", re.DOTALL,
)


def _parse_python(lines: list[str], r: ParseResult) -> None:
    source = "\n".join(lines)
    line_start = 0
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("import "):
            r.imports.append(stripped.split("#")[0].strip())
        elif stripped.startswith("from ") and "import" in stripped:
            r.imports.append(stripped.split("#")[0].strip())
        elif re.match(r"^(async\s+)?def\s+(\w+)", stripped):
            m = re.match(r"^(async\s+)?def\s+(\w+)\s*\(", stripped)
            if m:
                name = m.group(2)
                params_start = line_start + line.index("(") + 1
                r.functions.append(name + _python_signature(source, params_start))
                if not line.startswith(" ") and not line.startswith("\t"):
                    r.exports.append(name)
        elif re.match(r"^class\s+(\w+)", stripped):
            m = re.match(r"^class\s+(\w+)(\([^)]*\))?", stripped)
            if m:
                name = m.group(1)
                bases = m.group(2) or ""
                r.classes.append(f"{name}{bases}")
                if not line.startswith(" ") and not line.startswith("\t"):
                    r.exports.append(name)
        elif re.match(r"^[A-Z_][A-Z0-9_]*\s*=", stripped) and not line.startswith(" "):
            name = stripped.split("=")[0].strip()
            r.constants.append(name)
        elif stripped.startswith("@dataclass") or stripped.startswith("@typing"):
            pass
        elif re.match(r"^(\w+):\s*TypeAlias", stripped):
            r.types.append(stripped.split("=")[0].strip())
        elif stripped.startswith("__all__"):
            match = re.search(r"\[([^\]]+)\]", stripped)
            if match:
                names = re.findall(r"['\"](\w+)['\"]", match.group(1))
                r.exports = names
        line_start += len(line) + 1


def _python_signature(source: str, start: int) -> str:
    """Parameters and return annotation. The parameters begin at start."""
    close = _find_outside_brackets(source, start, ")")
    if close < 0:
        return "(...)"
    params = _join_python_lines(source[start:close]).rstrip(", ")
    ret = ""
    end = _find_outside_brackets(source, close + 1, ":\n")
    if end >= 0 and source[end] == ":":
        annotation = _join_python_lines(source[close + 1:end])
        if annotation.startswith("->"):
            ret = f" -> {annotation[2:].strip()}"
    return f"{_truncate_params(f'({params})')}{ret}"


def _find_outside_brackets(source: str, start: int, stops: str) -> int:
    """Index of the first stop character outside brackets, strings and comments.

    Returns -1 if another definition starts first, or nothing is in reach.
    """
    depth = 0
    for m in _PY_TOKEN.finditer(source, start, start + _MAX_SIGNATURE):
        token = m.group()
        if m.group(1):
            break
        if depth == 0 and token in stops:
            return m.start()
        if token in "([{":
            depth += 1
        elif token in ")]}":
            depth -= 1
    return -1


def _join_python_lines(source: str) -> str:
    """Put source on one line, dropping comments and padding inside brackets."""
    def join(m: re.Match) -> str:
        if m.group(1):
            return re.sub(r"\s*\n\s*", " ", m.group(1))
        before = source[m.start() - 1:m.start()]
        after = source[m.end():m.end() + 1]
        return "" if before in "([{" or after in ")]}" else " "

    return _PY_LINE_BREAK.sub(join, source).strip()


def _parse_typescript(lines: list[str], r: ParseResult) -> None:
    for line in lines:
        stripped = line.strip()
        if re.match(r"^import\s", stripped):
            r.imports.append(stripped.rstrip(";"))
        elif re.match(r"^export\s+(default\s+)?(async\s+)?function\s+(\w+)", stripped):
            m = re.match(r"^export\s+(default\s+)?(async\s+)?function\s+(\w+)\s*(\([^)]*\))?", stripped)
            if m:
                name = m.group(3)
                params = m.group(4) or "()"
                r.functions.append(f"{name}{_truncate_params(params)}")
                r.exports.append(name)
        elif re.match(r"^(async\s+)?function\s+(\w+)", stripped):
            m = re.match(r"^(async\s+)?function\s+(\w+)\s*(\([^)]*\))?", stripped)
            if m:
                r.functions.append(f"{m.group(2)}{_truncate_params(m.group(3) or '()')}")
        elif re.match(r"^export\s+(default\s+)?class\s+(\w+)", stripped):
            m = re.match(r"^export\s+(default\s+)?class\s+(\w+)(\s+extends\s+\w+)?", stripped)
            if m:
                name = m.group(2) + (m.group(3) or "")
                r.classes.append(name)
                r.exports.append(m.group(2))
        elif re.match(r"^class\s+(\w+)", stripped):
            m = re.match(r"^class\s+(\w+)(\s+extends\s+\w+)?", stripped)
            if m:
                r.classes.append(m.group(1) + (m.group(2) or ""))
        elif re.match(r"^export\s+(type|interface)\s+(\w+)", stripped):
            m = re.match(r"^export\s+(type|interface)\s+(\w+)", stripped)
            if m:
                r.types.append(m.group(2))
                r.exports.append(m.group(2))
        elif re.match(r"^(type|interface)\s+(\w+)", stripped):
            m = re.match(r"^(type|interface)\s+(\w+)", stripped)
            if m:
                r.types.append(m.group(2))
        elif re.match(r"^export\s+(const|let|var)\s+(\w+)", stripped):
            m = re.match(r"^export\s+(const|let|var)\s+(\w+)", stripped)
            if m:
                r.exports.append(m.group(2))
        elif re.match(r"^export\s*\{", stripped):
            names = re.findall(r"(\w+)(?:\s+as\s+\w+)?", stripped)
            r.exports.extend([n for n in names if n not in ("export", "as", "default")])
        elif re.match(r"^const\s+(\w+)\s*=\s*(async\s+)?\(", stripped):
            m = re.match(r"^const\s+(\w+)\s*=\s*(async\s+)?\(([^)]*)\)", stripped)
            if m:
                r.functions.append(f"{m.group(1)}{_truncate_params(m.group(3))}")


def _parse_go(lines: list[str], r: ParseResult) -> None:
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("import "):
            if '"' in stripped:
                r.imports.append(stripped)
        elif stripped.startswith('"') and stripped.endswith('"'):
            r.imports.append(f"import {stripped}")
        elif re.match(r"^func\s+(\([^)]+\)\s+)?(\w+)", stripped):
            m = re.match(r"^func\s+(\([^)]+\)\s+)?(\w+)\s*(\([^)]*\))", stripped)
            if m:
                receiver = m.group(1) or ""
                name = m.group(2)
                params = m.group(3)
                sig = f"{receiver}{name}{_truncate_params(params)}"
                r.functions.append(sig)
                if name[0].isupper():
                    r.exports.append(name)
        elif re.match(r"^type\s+(\w+)\s+(struct|interface)", stripped):
            m = re.match(r"^type\s+(\w+)\s+(struct|interface)", stripped)
            if m:
                r.classes.append(f"{m.group(1)} {m.group(2)}")
                if m.group(1)[0].isupper():
                    r.exports.append(m.group(1))
        elif re.match(r"^type\s+(\w+)\s+", stripped):
            m = re.match(r"^type\s+(\w+)", stripped)
            if m:
                r.types.append(m.group(1))
        elif re.match(r"^const\s+(\w+)", stripped):
            m = re.match(r"^const\s+(\w+)", stripped)
            if m:
                r.constants.append(m.group(1))


def _parse_rust(lines: list[str], r: ParseResult) -> None:
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("use "):
            r.imports.append(stripped.rstrip(";"))
        elif re.match(r"^pub(\s*\(crate\))?\s+(async\s+)?fn\s+(\w+)", stripped):
            m = re.match(r"^pub(\s*\(crate\))?\s+(async\s+)?fn\s+(\w+)\s*(\([^)]*\))?", stripped)
            if m:
                name = m.group(3)
                params = m.group(4) or "()"
                r.functions.append(f"{name}{_truncate_params(params)}")
                r.exports.append(name)
        elif re.match(r"^(async\s+)?fn\s+(\w+)", stripped):
            m = re.match(r"^(async\s+)?fn\s+(\w+)\s*(\([^)]*\))?", stripped)
            if m:
                r.functions.append(f"{m.group(2)}{_truncate_params(m.group(3) or '()')}")
        elif re.match(r"^pub\s+(struct|enum)\s+(\w+)", stripped):
            m = re.match(r"^pub\s+(struct|enum)\s+(\w+)", stripped)
            if m:
                r.classes.append(f"{m.group(1)} {m.group(2)}")
                r.exports.append(m.group(2))
        elif re.match(r"^(struct|enum)\s+(\w+)", stripped):
            m = re.match(r"^(struct|enum)\s+(\w+)", stripped)
            if m:
                r.classes.append(f"{m.group(1)} {m.group(2)}")
        elif re.match(r"^pub\s+trait\s+(\w+)", stripped):
            m = re.match(r"^pub\s+trait\s+(\w+)", stripped)
            if m:
                r.types.append(f"trait {m.group(1)}")
                r.exports.append(m.group(1))
        elif re.match(r"^pub\s+type\s+(\w+)", stripped):
            m = re.match(r"^pub\s+type\s+(\w+)", stripped)
            if m:
                r.types.append(m.group(1))
                r.exports.append(m.group(1))


def _parse_java(lines: list[str], r: ParseResult) -> None:
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("import "):
            r.imports.append(stripped.rstrip(";"))
        elif re.match(r"^(public|protected|private)?\s*(static\s+)?(abstract\s+)?class\s+(\w+)", stripped):
            m = re.match(r"^(public|protected|private)?\s*(static\s+)?(abstract\s+)?class\s+(\w+)(\s+extends\s+\w+)?", stripped)
            if m:
                r.classes.append(m.group(4) + (m.group(5) or ""))
                if m.group(1) == "public":
                    r.exports.append(m.group(4))
        elif re.match(r"^(public|protected|private)?\s*(static\s+)?(abstract\s+)?interface\s+(\w+)", stripped):
            m = re.match(r"interface\s+(\w+)", stripped)
            if m:
                r.types.append(m.group(1))
        elif re.match(r"^\s*(public|protected|private)\s+.*\w+\s*\(", stripped):
            m = re.match(r"^\s*(public|protected|private)\s+(static\s+)?(\w[\w<>\[\],\s]*?)\s+(\w+)\s*\(([^)]*)\)", stripped)
            if m:
                ret_type = m.group(3)
                name = m.group(4)
                params = m.group(5)
                r.functions.append(f"{name}{_truncate_params(params)}: {ret_type}")


def _parse_ruby(lines: list[str], r: ParseResult) -> None:
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("require ") or stripped.startswith("require_relative "):
            r.imports.append(stripped)
        elif re.match(r"^class\s+(\w+)", stripped):
            m = re.match(r"^class\s+(\w+)(\s*<\s*\w+)?", stripped)
            if m:
                r.classes.append(m.group(1) + (m.group(2) or ""))
                r.exports.append(m.group(1))
        elif re.match(r"^module\s+(\w+)", stripped):
            m = re.match(r"^module\s+(\w+)", stripped)
            if m:
                r.types.append(f"module {m.group(1)}")
        elif re.match(r"^\s*def\s+(\w+[\w?!]*)", stripped):
            m = re.match(r"^\s*def\s+(self\.)?(\w+[\w?!]*)\s*(\([^)]*\))?", stripped)
            if m:
                prefix = "self." if m.group(1) else ""
                r.functions.append(f"{prefix}{m.group(2)}{m.group(3) or ''}")


def _parse_yaml(lines: list[str], r: ParseResult) -> None:
    """Parser for YAML files. Extracts nothing.

    YAML structural keys (apiVersion, kind, metadata) appear in every
    file and add zero signal. Let the directory listing speak for itself.
    """
    pass


def _parse_terraform(lines: list[str], r: ParseResult) -> None:
    """Parser for Terraform/HCL. Extracts resource, module, variable, output."""
    seen: set[str] = set()
    for line in lines:
        stripped = line.strip()
        m = re.match(
            r'^(resource|module|variable|output|data)\s+"([^"]+)"', stripped
        )
        if m:
            symbol = f"{m.group(1)} {m.group(2)}"
            if symbol not in seen:
                seen.add(symbol)
                r.exports.append(symbol)
    r.exports = r.exports[:15]


def _parse_elixir(lines: list[str], r: ParseResult) -> None:
    """Parser for Elixir. Extracts modules, functions, structs, types."""
    in_doc = False
    for line in lines:
        stripped = line.strip()
        # Track heredoc strings to skip doc content
        if '"""' in stripped or "'''" in stripped:
            in_doc = not in_doc
            continue
        if in_doc:
            continue
        if re.match(r"^defmodule\s+", stripped):
            m = re.match(r"^defmodule\s+([\w.]+)", stripped)
            if m:
                r.classes.append(m.group(1))
        elif re.match(r"^defprotocol\s+", stripped):
            m = re.match(r"^defprotocol\s+([\w.]+)", stripped)
            if m:
                r.classes.append(m.group(1))
        elif re.match(r"^\s*defstruct\b", stripped):
            r.types.append("defstruct")
        elif re.match(r"^\s*def\s+(\w+)", stripped):
            m = re.match(r"^\s*def\s+(\w+[\w?!]*)\s*(\([^)]*\))?", stripped)
            if m:
                r.functions.append(f"{m.group(1)}{_truncate_params(m.group(2) or '()')}")
        elif re.match(r"^\s*defp\s+", stripped):
            m = re.match(r"^\s*defp\s+(\w+[\w?!]*)", stripped)
            if m:
                r.functions.append(f"_{m.group(1)}")  # mark private
        elif re.match(r"^\s*@callback\s+", stripped):
            m = re.match(r"^\s*@callback\s+(\w+[\w?!]*)", stripped)
            if m:
                r.exports.append(m.group(1))
        elif re.match(r"^\s*@type\s+", stripped):
            m = re.match(r"^\s*@type\s+(\w+)", stripped)
            if m:
                r.types.append(m.group(1))
        elif re.match(r"^\s*(alias|import|require|use)\s+", stripped):
            r.imports.append(stripped)


def _parse_elisp(lines: list[str], r: ParseResult) -> None:
    """Parser for Emacs Lisp / Clojure. Extracts defun, defvar, defmacro etc."""
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(";"):
            continue  # skip comments
        # (defun name (...) ...) / (defmacro name ...)
        m = re.match(r"^\(def(?:un|macro|subst|advice)\s+([\w-]+)", stripped)
        if m:
            r.functions.append(m.group(1))
            continue
        # (defvar name ...) / (defcustom name ...) / (defconst name ...)
        m = re.match(r"^\(def(?:var|custom|const|face|group)\s+([\w-]+)", stripped)
        if m:
            r.exports.append(m.group(1))
            continue
        # (provide 'name)
        m = re.match(r"^\(provide\s+'([\w-]+)", stripped)
        if m:
            r.exports.insert(0, m.group(1))
            continue
        # (require 'name)
        m = re.match(r"^\(require\s+'([\w-]+)", stripped)
        if m:
            r.imports.append(m.group(1))


def _parse_generic(lines: list[str], r: ParseResult) -> None:
    for line in lines:
        stripped = line.strip()
        if re.match(r"^(import|require|use|include|from)\s", stripped):
            r.imports.append(stripped.split("#")[0].split("//")[0].strip().rstrip(";"))
        elif re.match(r"^(?:pub\s+)?(?:export\s+)?(def|fn|func|function|sub)\s+(\w+)", stripped):
            m = re.match(r"^(?:pub\s+)?(?:export\s+)?(def|fn|func|function|sub)\s+(\w+)\s*(\([^)]*\))?", stripped)
            if m:
                r.functions.append(f"{m.group(2)}{_truncate_params(m.group(3) or '()')}")
        elif re.match(r"^(?:pub\s+)?(?:export\s+)?(class|struct|enum|interface|type|trait|module)\s+(\w+)", stripped):
            m = re.match(r"^(?:pub\s+)?(?:export\s+)?(class|struct|enum|interface|type|trait|module)\s+(\w+)", stripped)
            if m:
                r.classes.append(f"{m.group(1)} {m.group(2)}")
        elif re.match(r"^pub\s+const\s+(\w+)\s*=", stripped):
            m = re.match(r"^pub\s+const\s+(\w+)\s*=", stripped)
            if m and m.group(1)[0].isupper():
                r.exports.append(m.group(1))
        elif re.match(r"^export\s", stripped):
            m = re.match(r"^export\s+(?:default\s+)?(?:function|class|const|let|var|type|interface)\s+(\w+)", stripped)
            if m:
                r.exports.append(m.group(1))


_CLOSERS = {"(": ")", "[": "]", "{": "}", "<": ">"}

# Strings count as one token. A quote after & or < is a Rust lifetime, and < or >
# in "<-", "->", "=>" or a comparison is not a bracket.
_NESTING = re.compile(
    r'"(?:\\.|[^"\\])*"'
    r"|(?<![&<])'(?:\\.|[^'\\])*'"
    r"|[()\[\]{},]|<(?![-<=\s])|(?<![-=\s])>"
)


def _truncate_params(params: str) -> str:
    if not params:
        return "()"
    params = params.strip()
    if not (params.startswith("(") and params.endswith(")")):
        params = f"({params})"
    if len(params) <= 80:
        return params

    # Cut after the last whole parameter that fits. If even the first is too
    # long, cut inside it and close what is still open.
    cut, whole, closers = 75, 0, ""
    for m in _NESTING.finditer(params):
        token = m.group()
        if m.end() > cut:
            cut = min(cut, m.start())
            break
        if token in _CLOSERS:
            closers = _CLOSERS[token] + closers
        elif closers.startswith(token):
            closers = closers[1:]
        elif token == "," and len(closers) == 1:
            whole = m.end()
    if whole:
        return f"{params[:whole]} ...)"
    return f"{params[:cut]}...{closers}"


_PARSERS: dict[str, callable] = {
    "python": _parse_python,
    "typescript": _parse_typescript,
    "javascript": _parse_typescript,
    "vue": _parse_typescript,
    "svelte": _parse_typescript,
    "go": _parse_go,
    "rust": _parse_rust,
    "java": _parse_java,
    "kotlin": _parse_java,
    "ruby": _parse_ruby,
    "yaml": _parse_yaml,
    "toml": _parse_yaml,
    "json": _parse_yaml,
    "markdown": _parse_yaml,
    "html": _parse_yaml,
    "css": _parse_yaml,
    "scss": _parse_yaml,
    "less": _parse_yaml,
    "terraform": _parse_terraform,
    "elixir": _parse_elixir,
    "erlang": _parse_elixir,
    "elisp": _parse_elisp,
    "clojure": _parse_elisp,
}
