"""Check Heliograph's Python against its style guide: PEP 8 (https://peps.python.org/pep-0008/), with lines up to 120
characters (the project's agreed limit), plus a few checks for likely bugs (undefined names, unused imports, mutable
default arguments). Standard library only, so it runs anywhere Heliograph does.

    python tools/style_check.py [paths...]      (default: heliograph/ and tests/)

Prints one line per finding, "path:line: CODE message", and exits 1 if there are any. Codes follow pycodestyle's
and pyflakes' where there is one.
"""
import ast
import builtins
import io
import re
import symtable
import sys
import tokenize
import warnings
from pathlib import Path

MAX_LINE = 120
COMPOUND = {"if", "elif", "else", "for", "while", "try", "except", "finally", "with", "def", "class", "async"}
AMBIGUOUS = {"l", "O", "I"}


def logical_lines(tokens):
    """The tokens of each logical line (comments and blank lines dropped)."""
    line = []
    for t in tokens:
        if t.type in (tokenize.NL, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT, tokenize.ENCODING):
            continue
        if t.type in (tokenize.NEWLINE, tokenize.ENDMARKER):
            if line:
                yield line
            line = []
            continue
        line.append(t)


def depth0(line):
    """(index, token) of the line's tokens outside any brackets (f-string fields count as brackets)."""
    depth = 0
    for i, t in enumerate(line):
        if t.type == tokenize.OP and t.string in "([{":
            depth += 1
        elif t.type == tokenize.OP and t.string in ")]}":
            depth -= 1
        elif depth == 0:
            yield i, t


def header_colon(line):
    """The index of the colon ending a compound statement's header, or None (lambdas' colons are skipped)."""
    if not line or line[0].string not in COMPOUND:
        return None
    lambdas = 0
    for i, t in depth0(line):
        if t.type == tokenize.NAME and t.string == "lambda":
            lambdas += 1
        elif t.type == tokenize.OP and t.string == ":":
            if lambdas:
                lambdas -= 1
            else:
                return i
    return None


def check_tokens(path, src, out):
    lines = src.splitlines()
    for n, text in enumerate(lines, 1):
        if len(text) > MAX_LINE:
            out.append((n, "E501", f"line too long ({len(text)} > {MAX_LINE})"))
        if text != text.rstrip():
            out.append((n, "W291", "trailing whitespace"))
        if "\t" in text[:len(text) - len(text.lstrip())]:
            out.append((n, "W191", "indentation contains tabs"))
    toks = list(tokenize.generate_tokens(io.StringIO(src).readline))
    in_string = {r for t in toks if t.type == tokenize.STRING and t.start[0] != t.end[0]
                 for r in range(t.start[0] + 1, t.end[0] + 1)}
    # the style guide continues lines inside parentheses, never with a backslash (pycodestyle has no code for
    # one outside brackets: X101 is this project's)
    strings = {r for t in toks if t.type in (tokenize.STRING, getattr(tokenize, "FSTRING_MIDDLE", -1))
               for r in range(t.start[0], t.end[0])}
    comments = {t.start[0] for t in toks if t.type == tokenize.COMMENT}
    for n, text in enumerate(lines, 1):
        if text.endswith("\\") and n not in strings and n not in comments:
            out.append((n, "X101", "backslash line continuation: wrap the expression in parentheses"))
    for line in logical_lines(toks):
        c = header_colon(line)
        if c is not None and c + 1 < len(line):
            out.append((line[0].start[0], "E701", "multiple statements on one line (colon)"))
        for i, t in depth0(line):
            if t.type == tokenize.OP and t.string == ";":
                code = "E703" if i == len(line) - 1 else "E702"
                out.append((t.start[0], code, "statement ends with a semicolon" if code == "E703"
                            else "multiple statements on one line (semicolon)"))
    # blank lines: two around top-level definitions, at most two anywhere, at most one inside a definition
    blank = 0
    prev_code = None                     # (indent, text) of the previous non-blank, non-comment line
    prev_decorator = False
    for n, text in enumerate(lines, 1):
        s = text.strip()
        if n in in_string:                   # inside a docstring or other multi-line string: not code
            continue
        if not s:
            blank += 1
            continue
        indent = len(text) - len(text.lstrip())
        if s.startswith("#"):
            blank = 0 if prev_code is None else blank
            continue
        defn = re.match(r"(async\s+def|def|class)\b", s) or s.startswith("@")
        if blank > 2:
            out.append((n, "E303", f"too many blank lines ({blank})"))
        elif indent and blank > 1:
            out.append((n, "E303", f"too many blank lines ({blank})"))
        if prev_code is not None and defn and not prev_decorator:
            if indent == 0 and blank < 2 and not _same_block_comment(lines, n):
                out.append((n, "E302", f"expected 2 blank lines, found {blank}"))
        if (prev_code is not None and indent == 0 and not defn and prev_code[0] > 0 and blank < 2
                and not s.startswith(("else", "elif", "except", "finally", ")", "]", "}")) and _in_def(lines, n)):
            out.append((n, "E305", f"expected 2 blank lines after function or class, found {blank}"))
        prev_decorator = s.startswith("@")
        prev_code = (indent, s)
        blank = 0


def _same_block_comment(lines, n):
    """A comment directly above (with two blank lines above that) counts as part of the definition."""
    i = n - 2
    while i >= 0 and lines[i].strip().startswith("#"):
        i -= 1
    if i == n - 2:
        return False
    return i < 1 or (not lines[i].strip() and not lines[i - 1].strip())


def _in_def(lines, n):
    """True when the last top-level statement before line n opened a def or class."""
    for text in reversed(lines[:n - 1]):
        if text and not text[0].isspace() and not text.startswith("#"):
            return bool(re.match(r"(async\s+def|def|class|@)", text))
    return False


class Visitor(ast.NodeVisitor):
    def __init__(self, out):
        self.out = out

    def add(self, node, code, msg):
        self.out.append((node.lineno, code, msg))

    def visit_Import(self, node):
        if len(node.names) > 1:
            self.add(node, "E401", "multiple imports on one line")
        self.generic_visit(node)

    def visit_Assign(self, node):
        if isinstance(node.value, ast.Lambda) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            self.add(node, "E731", f"do not assign a lambda expression, use a def ({node.targets[0].id})")
        self.generic_visit(node)

    def visit_Compare(self, node):
        for op, right in zip(node.ops, node.comparators):
            if isinstance(op, (ast.Eq, ast.NotEq)) and isinstance(right, ast.Constant):
                if right.value is None:
                    self.add(node, "E711", "comparison to None should be 'is' / 'is not'")
                elif right.value is True or right.value is False:
                    self.add(node, "E712", "comparison to True/False should be 'if x' / 'if not x' or 'is'")
            if isinstance(op, (ast.Eq, ast.NotEq)) and any(
                    isinstance(x, ast.Call) and isinstance(x.func, ast.Name) and x.func.id == "type"
                    for x in (node.left, right)):
                self.add(node, "E721", "use isinstance() (or 'is') to compare types")
        self.generic_visit(node)

    def visit_UnaryOp(self, node):
        if isinstance(node.op, ast.Not) and isinstance(node.operand, ast.Compare) and len(node.operand.ops) == 1:
            op = node.operand.ops[0]
            if isinstance(op, ast.In):
                self.add(node, "E713", "test for membership should be 'not in'")
            elif isinstance(op, ast.Is):
                self.add(node, "E714", "test for object identity should be 'is not'")
        self.generic_visit(node)

    def visit_ExceptHandler(self, node):
        if node.type is None:
            self.add(node, "E722", "do not use bare 'except'")
        self.generic_visit(node)

    def visit_Name(self, node):
        if isinstance(node.ctx, ast.Store) and node.id in AMBIGUOUS:
            self.add(node, "E741", f"ambiguous variable name '{node.id}'")

    def visit_ClassDef(self, node):
        if not re.fullmatch(r"_*[A-Z][A-Za-z0-9]*", node.name):
            self.add(node, "N801", f"class name '{node.name}' should use CapWords")
        self.generic_visit(node)

    def visit_FunctionDef(self, node):
        if not re.fullmatch(r"_*[a-z0-9_]+_*", node.name) and not node.name.startswith(("do_", "visit_", "test")):
            self.add(node, "N802", f"function name '{node.name}' should be lowercase")
        for d in node.args.defaults + [x for x in node.args.kw_defaults if x is not None]:
            if isinstance(d, (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)) or (
                    isinstance(d, ast.Call) and isinstance(d.func, ast.Name) and d.func.id in ("list", "dict", "set")):
                self.add(d, "B006", f"mutable default argument in '{node.name}' (shared between calls)")
        self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef


def check_names(path, src, tree, out):
    """Names used but defined nowhere (F821), and imports never used (F401)."""
    top = symtable.symtable(src, str(path), "exec")
    defined = set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__spec__", "__builtins__", "__package__",
                                    "__loader__", "__path__", "__dict__", "__class__"}
    defined |= {s.get_name() for s in top.get_symbols() if s.is_assigned() or s.is_imported() or s.is_namespace()}
    star = any(isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names) for n in ast.walk(tree))
    used = set()

    def walk(t):
        for s in t.get_symbols():
            if s.is_referenced():
                used.add(s.get_name())
            if (t is not top and s.is_referenced() and s.is_global() and not s.is_declared_global()
                    and s.get_name() not in defined and not star):
                lines = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == s.get_name()]
                out.append((min(lines) if lines else 1, "F821", f"undefined name '{s.get_name()}'"))
        for c in t.get_children():
            walk(c)
    walk(top)
    for s in top.get_symbols():
        if (s.is_referenced() and not s.is_assigned() and not s.is_imported() and s.get_name() not in defined
                and not star):
            lines = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == s.get_name()]
            out.append((min(lines) if lines else 1, "F821", f"undefined name '{s.get_name()}'"))
    exported = set()
    for n in tree.body:                                   # __all__ = [...] counts as use
        if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in n.targets):
            exported |= {e.value for e in getattr(n.value, "elts", []) if isinstance(e, ast.Constant)}
    if path.name == "__init__.py":
        return                                            # a package's imports are what it offers
    for n in tree.body:
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            for a in n.names:
                name = (a.asname or a.name).split(".")[0]
                if a.name != "*" and name not in used and name not in exported and name != "__future__":
                    out.append((n.lineno, "F401", f"'{a.asname or a.name}' imported but unused"))


def check_tests_run(path, tree, out):
    """Each test file runs the tests it lists: one that's left off the list never runs (X102, this project's own)."""
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    if path.name.startswith("test_") and "globals" not in used:
        for f in tree.body:
            if isinstance(f, ast.FunctionDef) and f.name.startswith("test_") and f.name not in used:
                out.append((f.lineno, "X102", f"{f.name} is never run: add it to the file's list of tests"))


def check_file(path):
    src = path.read_text(encoding="utf-8")
    out = []
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            tree = compile(src, str(path), "exec", ast.PyCF_ONLY_AST)
        except SyntaxError as e:
            return [(e.lineno or 1, "E999", f"syntax error: {e.msg}")]
        compile(src, str(path), "exec")                   # warnings such as invalid escapes, 'is' with a literal
    for w in caught:
        out.append((getattr(w, "lineno", 1) or 1, "W605" if "escape" in str(w.message) else "W999", str(w.message)))
    check_tokens(path, src, out)
    Visitor(out).visit(tree)
    check_names(path, src, tree, out)
    check_tests_run(path, tree, out)
    noqa = {i for i, t in enumerate(src.splitlines(), 1) if re.search(r"#\s*noqa\b", t)}
    return sorted((n, c, m) for n, c, m in set(out) if n not in noqa)


def main(argv):
    roots = [Path(a) for a in argv] or [Path("heliograph"), Path("tests")]
    files = sorted(p for r in roots for p in ([r] if r.suffix == ".py" else r.rglob("*.py")))
    total = 0
    for f in files:
        for n, code, msg in check_file(f):
            print(f"{f.as_posix()}:{n}: {code} {msg}")
            total += 1
    print(f"{total} finding(s) in {len(files)} file(s)", file=sys.stderr)
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
