"""Reading a file into symbols and edges, as exactly as this machine can.

Python is read by its own parser (``ast``): definitions, nesting, signatures,
docstrings and every call, without a dependency. Other languages are read by a
line scanner, which finds definitions well and calls approximately - so the
index records *how* each file was read (``parser``) instead of pretending both
are equal. A finding from an approximate file says so in its answer.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

#: Extension -> language. ``ast`` for Python; the rest go through the scanner.
LANGUAGES: Dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".rb": "ruby",
    ".php": "php",
    ".cs": "csharp",
    ".kt": "kotlin",
    ".swift": "swift",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".hpp": "cpp",
}

#: A file larger than this is not source anyone reads: skipped and counted.
MAX_FILE_BYTES = 2_000_000


@dataclass
class Symbol:
    qualname: str
    name: str
    kind: str
    line: int
    end_line: int
    signature: str = ""
    doc: str = ""
    parent: Optional[str] = None


@dataclass
class Edge:
    src: str
    name: str
    kind: str
    line: int


@dataclass
class Parsed:
    language: str
    parser: str
    symbols: List[Symbol] = field(default_factory=list)
    edges: List[Edge] = field(default_factory=list)


def language_of(path: str | Path) -> Optional[str]:
    return LANGUAGES.get(Path(path).suffix.lower())


def _short(text: Optional[str], limit: int = 400) -> str:
    if not text:
        return ""
    line = text.strip().splitlines()[0].strip()
    return line[:limit]


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef, *, drop_first: bool = False) -> str:
    """A readable signature: ``(prefix, limit=...)``, and no ``self`` for a method."""
    arguments = node.args
    positional = [*arguments.posonlyargs, *arguments.args]
    defaults = [None] * (len(positional) - len(arguments.defaults)) + list(arguments.defaults)
    pairs = list(zip(positional, defaults))
    if drop_first and pairs and pairs[0][0].arg in ("self", "cls"):
        pairs = pairs[1:]
    parts = [argument.arg if default is None else f"{argument.arg}=..." for argument, default in pairs]
    if arguments.vararg:
        parts.append(f"*{arguments.vararg.arg}")
    elif arguments.kwonlyargs:
        parts.append("*")
    for argument, default in zip(arguments.kwonlyargs, arguments.kw_defaults):
        parts.append(argument.arg if default is None else f"{argument.arg}=...")
    if arguments.kwarg:
        parts.append(f"**{arguments.kwarg.arg}")
    returns = ""
    if node.returns is not None:
        try:
            returns = f" -> {ast.unparse(node.returns)}"
        except Exception:  # an unparseable annotation costs the arrow, not the symbol
            returns = ""
    return f"({', '.join(parts)}){returns}"


class _PythonReader(ast.NodeVisitor):
    """One module, read with scope: every definition knows its parents."""

    def __init__(self, module: str) -> None:
        self.module = module
        self.parsed = Parsed(language="python", parser="ast")
        self.scope: List[str] = []

    # -- naming ------------------------------------------------------------
    def _qualname(self, name: str) -> str:
        parts = [self.module, *self.scope, name]
        return ".".join(part for part in parts if part)

    def _current(self) -> str:
        return ".".join([self.module, *self.scope])

    def _edge(self, name: str, kind: str, line: int) -> None:
        if name:
            self.parsed.edges.append(Edge(src=self._current(), name=name, kind=kind, line=line))

    # -- definitions -------------------------------------------------------
    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        qualname = self._qualname(node.name)
        self.parsed.symbols.append(Symbol(
            qualname=qualname, name=node.name, kind="class",
            line=node.lineno, end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
            signature=", ".join(_base_name(base) for base in node.bases),
            doc=_short(ast.get_docstring(node)), parent=self._current() or None,
        ))
        for base in node.bases:
            self._edge(_base_name(base), "inherits", node.lineno)
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        qualname = self._qualname(node.name)
        kind = "method" if self.scope and self._enclosing_is_class(node) else "function"
        self.parsed.symbols.append(Symbol(
            qualname=qualname, name=node.name, kind=kind,
            line=node.lineno, end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
            signature=_signature(node, drop_first=kind == "method"),
            doc=_short(ast.get_docstring(node)), parent=self._current() or None,
        ))
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def _enclosing_is_class(self, node: ast.AST) -> bool:
        # The scope stack holds names only; a method is a function whose parent
        # symbol is a class - checked against what has been recorded so far.
        parent = self._current()
        for symbol in reversed(self.parsed.symbols):
            if symbol.qualname == parent:
                return symbol.kind == "class"
        return False

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function

    # -- uses --------------------------------------------------------------
    def visit_Call(self, node: ast.Call) -> None:
        self._edge(_call_name(node.func), "calls", node.lineno)
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._edge(alias.name, "imports", node.lineno)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        base = node.module or ""
        for alias in node.names:
            if alias.name == "*":
                self._edge(base, "imports", node.lineno)
                continue
            self._edge(f"{base}.{alias.name}" if base else alias.name, "imports", node.lineno)


def _base_name(node: ast.AST) -> str:
    try:
        return ast.unparse(node)
    except Exception:
        return getattr(node, "id", "") or ""


def _call_name(node: ast.AST) -> str:
    """The name a call is made by: ``close`` for ``self.store.close()``."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def parse_python(path: str | Path, source: str) -> Parsed:
    """One Python module, read by its own parser."""
    module = Path(path).with_suffix("").as_posix().replace("/", ".")
    reader = _PythonReader(module)
    tree = ast.parse(source, filename=str(path))
    reader.parsed.symbols.append(Symbol(
        qualname=module, name=Path(path).stem, kind="module", line=1,
        end_line=len(source.splitlines()) or 1, doc=_short(ast.get_docstring(tree)),
    ))
    reader.scope = []
    for node in tree.body:
        reader.visit(node)
    return reader.parsed


# -- the scanner -----------------------------------------------------------
#
# A scanner reads structure where no parser is installed, which on a user's
# machine is the normal case: nothing to pip install, nothing to download. It
# finds definitions and the calls written in a body, tracks which definition a
# call belongs to by braces (or ``end`` for Ruby), and never claims to be a
# parser: the file is recorded as ``regex`` and every answer drawn from it says
# ``approximate``.

#: Words that precede ``(`` without being a call: control flow and declarations.
KEYWORDS = frozenset("""
if else for while switch case catch return function func fn fun def class new delete typeof instanceof
await async import from export default throw try finally do with yield sizeof struct interface enum
impl trait public private protected internal static final const let var val mut pub package using
super this self match when unless until loop in of and or not is as raise assert lambda print
""".split())

_CALL = re.compile(r"\b([A-Za-z_][\w]*)\s*\(")
#: Text inside quotes is not code: "call me at once(" is not a call.
_QUOTED = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`')


@dataclass(frozen=True)
class Grammar:
    """How one language writes a definition, a class, an import and a comment."""

    language: str
    functions: Tuple[re.Pattern, ...]
    classes: Optional[re.Pattern]
    imports: Tuple[re.Pattern, ...]
    line_comment: Tuple[str, ...] = ("//",)
    block_comment: Tuple[Tuple[str, str], ...] = (("/*", "*/"),)
    braces: bool = True
    #: A definition whose name is in a later group: (receiver group, name group).
    method_with_receiver: Optional[Tuple[int, int]] = None


_JS_FUNCTIONS = (
    re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)"),
    re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*"
               r"(?:async\s*)?(?:function|(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>)"),
    re.compile(r"^\s*(?:static\s+|async\s+|get\s+|set\s+|readonly\s+|public\s+|private\s+|protected\s+)*"
               r"([A-Za-z_$][\w$]*)\s*\([^;]*\)\s*(?::\s*[^={]+)?\{\s*$"),
)
_JAVA_FUNCTIONS = (
    re.compile(r"^\s*(?:@\w+\s*)*(?:public\s+|private\s+|protected\s+|internal\s+|static\s+|final\s+"
               r"|abstract\s+|synchronized\s+|override\s+|virtual\s+|native\s+)*"
               r"(?:[\w<>\[\],.?]+\s+)+([A-Za-z_]\w*)\s*\([^;]*\)\s*(?:throws\s+[\w, ]+)?\{"),
)
_CPP_FUNCTIONS = (
    re.compile(r"^(?:template\s*<[^>]*>\s*)?[\w \*&:<>,]+[\s\*&]\**([A-Za-z_]\w*)\s*\([^;]*\)"
               r"\s*(?:const\s*)?(?:noexcept\s*)?\{?\s*$"),
)

GRAMMARS: Dict[str, Grammar] = {
    "javascript": Grammar(
        "javascript", _JS_FUNCTIONS,
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:class|extends)\s+([A-Za-z_$][\w$]*)"),
        (re.compile(r"\bfrom\s+['\"]([^'\"]+)['\"]"), re.compile(r"\brequire\(\s*['\"]([^'\"]+)['\"]"),
         re.compile(r"^\s*import\s+['\"]([^'\"]+)['\"]"))),
    "go": Grammar(
        "go",
        (re.compile(r"^func\s+\(\s*\w+\s+\*?([A-Za-z_]\w*)\s*\)\s*([A-Za-z_]\w*)"),
         re.compile(r"^func\s+([A-Za-z_]\w*)\s*\(")),
        re.compile(r"^type\s+([A-Za-z_]\w*)\s+(?:struct|interface)"),
        (re.compile(r"^\s*(?:import\s+)?(?:\(\s*)?[\w.]*\s*\"([^\"]+)\"\s*\)?\s*$"),),
        method_with_receiver=(1, 2)),
    "rust": Grammar(
        "rust", (re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)"),),
        re.compile(r"^\s*(?:pub\s+)?(?:struct|enum|trait|impl|union)\s+([A-Za-z_]\w*)"),
        (re.compile(r"^\s*use\s+([\w:]+)"),)),
    "java": Grammar(
        "java", _JAVA_FUNCTIONS,
        re.compile(r"^\s*(?:public\s+|private\s+|protected\s+|abstract\s+|final\s+)*"
                   r"(?:class|interface|enum|record)\s+([A-Za-z_]\w*)"),
        (re.compile(r"^\s*import\s+(?:static\s+)?([\w.]+)"),)),
    "kotlin": Grammar(
        "kotlin", (re.compile(r"^\s*(?:suspend\s+)?fun\s+(?:<[^>]*>\s*)?([A-Za-z_]\w*)"),),
        re.compile(r"^\s*(?:data\s+|sealed\s+|open\s+|abstract\s+)*(?:class|interface|object)\s+([A-Za-z_]\w*)"),
        (re.compile(r"^\s*import\s+([\w.]+)"),)),
    "swift": Grammar(
        "swift", (re.compile(r"^\s*(?:public\s+|private\s+|internal\s+|static\s+|override\s+|mutating\s+)*"
                             r"func\s+([A-Za-z_]\w*)"),),
        re.compile(r"^\s*(?:public\s+|private\s+|final\s+)*(?:class|struct|enum|protocol|extension|actor)\s+"
                   r"([A-Za-z_]\w*)"),
        (re.compile(r"^\s*import\s+([\w.]+)"),)),
    "php": Grammar(
        "php", (re.compile(r"\bfunction\s+([A-Za-z_]\w*)\s*\("),),
        re.compile(r"\b(?:class|interface|trait|enum)\s+([A-Za-z_]\w*)"),
        (re.compile(r"^\s*use\s+([\w\\]+)"), re.compile(r"\brequire(?:_once)?\s*\(?\s*['\"]([^'\"]+)")),
        line_comment=("//", "#")),
    "ruby": Grammar(
        "ruby", (re.compile(r"^\s*def\s+(?:self\.)?([A-Za-z_]\w*[?!]?)"),),
        re.compile(r"^\s*(?:class|module)\s+([A-Za-z_]\w*)"),
        (re.compile(r"^\s*require(?:_relative)?\s+['\"]([^'\"]+)"),),
        line_comment=("#",), braces=False),
    "csharp": Grammar(
        "csharp", _JAVA_FUNCTIONS,
        re.compile(r"^\s*(?:public\s+|private\s+|internal\s+|abstract\s+|sealed\s+|partial\s+)*"
                   r"(?:class|interface|struct|record|enum)\s+([A-Za-z_]\w*)"),
        (re.compile(r"^\s*using\s+(?:static\s+)?([\w.]+)\s*;"),)),
    "c": Grammar(
        "c", _CPP_FUNCTIONS,
        re.compile(r"^\s*(?:typedef\s+)?(?:struct|union|enum)\s+([A-Za-z_]\w*)"),
        (re.compile(r"^\s*#include\s+[<\"]([^>\"]+)[>\"]"),)),
    "cpp": Grammar(
        "cpp", _CPP_FUNCTIONS,
        re.compile(r"^\s*(?:template\s*<[^>]*>\s*)?(?:class|struct|union|enum)\s+([A-Za-z_]\w*)"),
        (re.compile(r"^\s*#include\s+[<\"]([^>\"]+)[>\"]"),)),
}
# C# and C++ share the shape of a class declaration with their own lists above.
GRAMMARS["typescript"] = GRAMMARS["javascript"]
GRAMMARS["tsx"] = GRAMMARS["javascript"]
GRAMMARS["jsx"] = GRAMMARS["javascript"]


def _strip(line: str, active: str, grammar: Grammar) -> Tuple[str, str]:
    """One line with comments removed, and which block comment is still open.

    A comment is not code: a call written in one must never become an edge. The
    whole function is string surgery on one line, so an unterminated comment is
    a shorter line and never a loop.
    """
    if active:
        closing = line.find(active)
        if closing < 0:
            return "", active
        line = line[closing + len(active):]
    for opening_token, closing_token in grammar.block_comment:
        while True:
            opening = line.find(opening_token)
            if opening < 0:
                break
            closing = line.find(closing_token, opening + len(opening_token))
            if closing < 0:
                return line[:opening], closing_token
            line = line[:opening] + line[closing + len(closing_token):]
    for token in grammar.line_comment:
        index = line.find(token)
        if index >= 0:
            line = line[:index]
    return line, ""


def parse_scanned(path: str | Path, language: str, source: str) -> Parsed:
    """Definitions, calls and imports by line scanner, with scopes by braces.

    Good enough to answer "where is it" and "who calls it" for a language this
    machine cannot parse; the file is marked ``regex`` so no answer pretends to
    be exact. Calls are attributed to the definition whose braces contain them,
    and a call to an unknown name stays unresolved rather than being dropped.
    """
    grammar = GRAMMARS.get(language)
    module = module_of(path)
    parsed = Parsed(language=language, parser="regex")
    parsed.symbols.append(Symbol(qualname=module, name=Path(path).stem, kind="module",
                                 line=1, end_line=len(source.splitlines()) or 1))
    if grammar is None:
        return parsed

    stack: List[Tuple[int, str]] = [(0, module)]  # (brace depth, qualname)
    classes: set[str] = set()  # a function inside one of these is a method
    depth = 0
    block = ""
    for number, raw in enumerate(source.splitlines(), start=1):
        line, block = _strip(raw, block, grammar)
        if not line.strip():
            continue
        # A definition ends where its braces close.
        while len(stack) > 1 and stack[-1][0] > depth:
            stack.pop()
        owner = stack[-1][1]

        name = ""
        kind = ""
        receiver = ""
        for index, pattern in enumerate(grammar.functions):
            match = pattern.match(line)
            if not match:
                continue
            if grammar.method_with_receiver and index == 0:
                receiver, name = match.group(1), match.group(2)
            else:
                name = match.group(1)
            kind = "method" if receiver or owner in classes else "function"
            break
        if name and name in KEYWORDS:
            name = ""
        if not name and grammar.classes is not None:
            match = grammar.classes.match(line)
            if match:
                name = match.group(1)
                kind = "class"
        opened = line.count("{") - line.count("}")
        if name:
            qualname = f"{owner}.{receiver}.{name}" if receiver else f"{owner}.{name}"
            if owner == module and not receiver:
                qualname = f"{module}.{name}"
            parsed.symbols.append(Symbol(
                qualname=qualname, name=name, kind=kind, line=number, end_line=number,
                signature=_inline_signature(line), parent=owner,
            ))
            if kind == "class":
                classes.add(qualname)
            if grammar.braces and "{" in line and opened >= 0:
                stack.append((depth + 1, qualname))
            elif not grammar.braces:
                stack.append((depth, qualname))
        else:
            for pattern in grammar.imports:
                match = pattern.search(line)
                if match:
                    parsed.edges.append(Edge(src=owner, name=match.group(1), kind="imports", line=number))
                    break
            # Not a definition: whatever it calls belongs to the enclosing one.
            for match in _CALL.finditer(_QUOTED.sub('""', line)):
                called = match.group(1)
                if called not in KEYWORDS and called != name:
                    parsed.edges.append(Edge(src=owner, name=called, kind="calls", line=number))

        if grammar.braces:
            depth += opened
            while len(stack) > 1 and stack[-1][0] > depth:
                stack.pop()
        else:
            stripped = line.strip()
            if stripped.startswith("end") and len(stack) > 1:
                stack.pop()
    return parsed


def _inline_signature(line: str) -> str:
    """The text inside the first parenthesis pair: a signature without a parser."""
    opening = line.find("(")
    closing = line.find(")", opening + 1)
    return line[opening:closing + 1].strip() if 0 <= opening < closing else ""


#: A reader for one language: ``(path, source) -> Parsed``. A grammar-backed
#: reader registers here and takes precedence over the scanner; the scanner is
#: what runs when nothing is installed.
READERS: Dict[str, object] = {}


def register_reader(language: str, reader) -> None:
    READERS[language] = reader


def parse(path: str | Path, source: str) -> Parsed:
    """Read one file with the best reader this machine has for its language."""
    language = language_of(path)
    if language is None:
        raise ValueError(f"no reader for {path}")
    reader = READERS.get(language)
    if reader is not None:
        return reader(path, source)
    if language == "python":
        return parse_python(path, source)
    return parse_scanned(path, language, source)


def module_of(path: str | Path) -> str:
    return Path(path).with_suffix("").as_posix().replace("/", ".")
