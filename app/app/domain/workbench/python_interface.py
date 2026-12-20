"""Conservative Python interface inference from syntax, never from live objects."""

import ast
import re
from typing import Literal

from pydantic import Field

from app.domain.workbench.formal_method_generated import Strict

Kind = Literal[
    "integer", "number", "string", "boolean", "date", "object", "array", "unknown"
]


class Port(Strict):
    name: str = Field(min_length=1, max_length=120)
    kind: Kind
    required: bool
    unit: str | None = Field(default=None, max_length=40)


def symbol(node) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def string(node) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return ""


def readable(text, size=120) -> bool:
    return bool(text.strip()) and len(text) <= size and text.isprintable()


_TYPES: dict[str, Kind] = {
    "int": "integer",
    "float": "number",
    "str": "string",
    "bool": "boolean",
    "dict": "object",
    "list": "array",
    "date": "date",
}


def annotation(node) -> tuple[Kind, str | None]:
    if (
        isinstance(node, ast.Subscript)
        and symbol(node.value) == "Annotated"
        and isinstance(node.slice, ast.Tuple)
        and node.slice.elts
    ):
        base, *details = node.slice.elts
        for detail in details:
            unit = re.fullmatch(
                r"(?:unit|单位)\s*[:：]\s*(.{1,40})", string(detail), re.I
            )
            if unit and unit[1].isprintable():
                return _TYPES.get(symbol(base), "unknown"), unit[1]
        node = base
    return _TYPES.get(symbol(node) or string(node), "unknown"), None


class Interface(ast.NodeVisitor):
    """Follow only direct assignments and literal keys in the file contract."""

    def __init__(self):
        self.inputs: dict[str, Port] = {}
        self.outputs: dict[str, Port] = {}
        self.values: dict[str, ast.expr] = {}
        self.uncertain: set[str] = set()
        self.cli: list[str] = []
        self.functions: list[ast.FunctionDef] = []
        self.has_input = False
        self.has_output = False

    def resolve(self, node):
        for _ in range(8):
            if not isinstance(node, ast.Name) or node.id not in self.values:
                break
            node = self.values[node.id]
        return node

    def file(self, node, depth=0):
        """Classify the two protocol paths. Unrelated paths remain external."""
        if depth >= 8:
            return ""
        node = self.resolve(node)
        if isinstance(node, ast.Subscript) and symbol(node.value) == "environ":
            return {"SUNMOON_INPUT_DIR": "input", "SUNMOON_OUTPUT_DIR": "output"}.get(
                string(node.slice), ""
            )
        if isinstance(node, ast.Call) and node.args:
            name = symbol(node.func)
            if name in {"getenv", "get"} and (
                name == "getenv"
                or (
                    isinstance(node.func, ast.Attribute)
                    and symbol(node.func.value) == "environ"
                )
            ):
                return {
                    "SUNMOON_INPUT_DIR": "input",
                    "SUNMOON_OUTPUT_DIR": "output",
                }.get(string(node.args[0]), "")
            if name == "open":
                return self.file(node.args[0], depth + 1)
            if name in {"Path", "join"}:
                root = self.file(node.args[0], depth + 1)
                if len(node.args) == 1:
                    return root
                if len(node.args) == 2:
                    return self.child(root, string(node.args[1]))
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            return self.child(self.file(node.left, depth + 1), string(node.right))
        return ""

    @staticmethod
    def child(root, name):
        return {
            ("input", "arguments.json"): "arguments",
            ("output", "result.json"): "result",
        }.get((root, name), "")

    def arguments(self, node):
        node = self.resolve(node)
        if not isinstance(node, ast.Call) or not node.args:
            return False
        param = self.resolve(node.args[0])
        if (
            symbol(node.func) == "loads"
            and isinstance(param, ast.Call)
            and isinstance(param.func, ast.Attribute)
            and param.func.attr in {"read_text", "read"}
        ):
            return self.file(param.func.value) == "arguments"
        return symbol(node.func) == "load" and self.file(param) == "arguments"

    def record(self, table, name, kind: Kind = "unknown", required=True, unit=None):
        if not readable(name) or len(table) >= 100 and name not in table:
            self.uncertain.add("mapping")
            return
        old = table.get(name)
        if old:
            required = required or old.required
            unit = unit or old.unit
            if old.kind != "unknown" and kind not in (old.kind, "unknown"):
                self.uncertain.add("mapping")
                kind = "unknown"
            elif kind == "unknown":
                kind = old.kind
        table[name] = Port(name=name, kind=kind, required=required, unit=unit)

    def input(self, node, kind: Kind = "unknown", unit=None):
        node = self.resolve(node)
        if isinstance(node, ast.Subscript) and self.arguments(node.value):
            self.record(self.inputs, string(node.slice), kind, unit=unit)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
            and self.arguments(node.func.value)
        ):
            self.record(self.inputs, string(node.args[0]), kind, False, unit)

    def kind(self, node, depth=0) -> Kind:
        if depth >= 8:
            return "unknown"
        node = self.resolve(node)
        if isinstance(node, ast.Constant):
            return _TYPES.get(type(node.value).__name__, "unknown")
        if isinstance(node, ast.Dict):
            return "object"
        if isinstance(node, (ast.List, ast.Tuple)):
            return "array"
        if isinstance(node, ast.Attribute) and node.attr == "days":
            expr = self.resolve(node.value)
            if (
                isinstance(expr, ast.BinOp)
                and isinstance(expr.op, ast.Sub)
                and all(
                    self.kind(arg, depth + 1) == "date"
                    for arg in (expr.left, expr.right)
                )
            ):
                return "integer"
        if isinstance(node, ast.Call):
            name = symbol(node.func)
            if (
                name == "fromisoformat"
                and isinstance(node.func, ast.Attribute)
                and symbol(node.func.value) == "date"
            ):
                return "date"
            if name in {"len", "ceil", "floor"}:
                return "integer"
            if name == "isoformat":
                return "string"
            return _TYPES.get(name, "unknown")
        if isinstance(node, ast.BinOp):
            left, right = (self.kind(x, depth + 1) for x in (node.left, node.right))
            if {left, right} <= {"integer", "number"} and isinstance(
                node.op, (ast.Add, ast.Mult, ast.Sub, ast.Div, ast.FloorDiv, ast.Mod)
            ):
                return (
                    "integer"
                    if left == right == "integer" and not isinstance(node.op, ast.Div)
                    else "number"
                )
        return "unknown"

    def result(self, node):
        node = self.resolve(node)
        if self.has_output:
            self.outputs.clear()
            self.uncertain.add("mapping")
            return
        self.has_output = True
        if not isinstance(node, ast.Dict):
            self.uncertain.add("mapping")
            return
        for key, value in zip(node.keys, node.values, strict=True):
            name = string(key)
            if not name or name in self.outputs:
                self.uncertain.add("mapping")
                self.outputs.clear()
                break
            self.record(self.outputs, name, self.kind(value))

    def visit_Assign(self, node):
        self.generic_visit(node)
        for target in node.targets:
            if isinstance(target, ast.Name):
                self.values[target.id] = self.resolve(node.value)

    def visit_AnnAssign(self, node):
        self.generic_visit(node)
        if node.value:
            self.input(node.value, *annotation(node.annotation))
            if isinstance(node.target, ast.Name):
                self.values[node.target.id] = self.resolve(node.value)

    def visit_With(self, node):
        for item in node.items:
            if isinstance(item.optional_vars, ast.Name):
                self.values[item.optional_vars.id] = item.context_expr
        self.generic_visit(node)

    def visit_Subscript(self, node):
        if symbol(node.value) == "environ" and not self.file(node):
            self.uncertain.add("environment")
        self.input(node)
        self.generic_visit(node)

    def visit_FunctionDef(self, node):
        if not node.name.startswith("_") and node.name != "main":
            self.functions.append(node)
        before = self.values
        local = {
            p.arg
            for p in (*node.args.args, *node.args.kwonlyargs, *node.args.posonlyargs)
        }
        self.values = {k: v for k, v in before.items() if k not in local}
        self.generic_visit(node)
        self.values = before

    def visit_Attribute(self, node):
        if node.attr == "argv" and symbol(node.value) == "sys":
            self.uncertain.add("entry")
        self.generic_visit(node)

    def visit_Call(self, node):
        self.generic_visit(node)
        func = node.func
        name = symbol(func)
        obj = func.value if isinstance(func, ast.Attribute) else None
        arg = node.args[0] if node.args else None
        if self.arguments(node):
            self.has_input = True
        if name == "get":
            self.input(node)
        if name == "fromisoformat" and symbol(obj) == "date":
            self.input(arg, "date")
        if name in _TYPES:
            self.input(arg, _TYPES[name])
        if name == "add_argument":
            self.argument(node)
        if (
            name == "dump"
            and len(node.args) >= 2
            and self.file(node.args[1]) == "result"
        ):
            self.result(arg)
        if name in {"write", "write_text"} and self.file(obj) == "result":
            data = self.resolve(arg)
            self.result(
                data.args[0]
                if isinstance(data, ast.Call)
                and symbol(data.func) == "dumps"
                and data.args
                else None
            )
        if name in {
            "open",
            "read_text",
            "read",
            "read_bytes",
            "touch",
            "read_csv",
            "to_csv",
            "read_excel",
            "to_excel",
            "read_sql",
            "write_text",
            "write_bytes",
            "write",
            "unlink",
            "rename",
            "remove",
            "rmdir",
            "listdir",
            "glob",
            "mkdir",
            "rglob",
            "copy",
            "move",
        }:
            path = self.file(arg if name == "open" and arg else obj)
            if not path or path in {"input", "output"}:
                self.uncertain.add("files")
        if name in {
            "__import__",
            "eval",
            "exec",
            "compile",
            "import_module",
            "getattr",
            "globals",
            "locals",
        }:
            self.uncertain.add("dynamic")
        if name in {"system", "popen", "Popen", "spawn", "check_call", "check_output"}:
            self.uncertain.add("process")
        if name in {
            "send",
            "post",
            "put",
            "sendall",
            "sendmail",
            "upload",
            "urlopen",
            "request",
            "send_message",
            "connect",
        }:
            self.uncertain.add("transfer")
        if (
            name in {"get", "getenv"}
            and (name == "getenv" or symbol(obj) == "environ")
            and not self.file(node)
        ):
            self.uncertain.add("environment")

    def argument(self, node):
        options = [string(x) for x in node.args if readable(string(x))]
        kw = {k.arg: k.value for k in node.keywords}
        if not options or len(self.cli) >= 64:
            self.uncertain.add("mapping")
            return
        option = next((v for v in options if v.startswith("--")), options[0])
        self.cli.append(option)
        name = string(kw.get("dest")) or option.lstrip("-").replace("-", "_")
        required = (
            not option.startswith("-")
            or getattr(kw.get("required"), "value", False) is True
        )
        action = string(kw.get("action"))
        kind: Kind = "string"
        if action in {"store_true", "store_false"}:
            kind = "boolean"
        elif kw.get("type"):
            kind = _TYPES.get(symbol(kw["type"]), "unknown")
        if "nargs" in kw:
            if string(kw["nargs"]) in {"?", "*"}:
                required = False
            if string(kw["nargs"]) != "?":
                kind = "array"
        self.record(self.inputs, name, kind, required)

    def signature(self):
        """Surface annotations as a candidate, never claim a runnable file adapter."""
        if self.has_input or self.has_output or self.cli:
            return None
        if len(self.functions) != 1:
            if self.functions:
                self.uncertain.add("mapping")
            return None
        fn = self.functions[0]
        args = fn.args
        positional = [*args.posonlyargs, *args.args]
        for i, p in enumerate(positional + args.kwonlyargs):
            required = (
                i < len(positional) - len(args.defaults)
                if i < len(positional)
                else args.kw_defaults[i - len(positional)] is None
            )
            kind, unit = annotation(p.annotation)
            self.record(self.inputs, p.arg, kind, required, unit)
        if args.vararg or args.kwarg:
            self.uncertain.add("mapping")
        results = [r.value for r in fn.body if isinstance(r, ast.Return)]
        if len(results) == 1 and isinstance(results[0], ast.Dict):
            self.result(results[0])
        elif fn.returns:
            kind, unit = annotation(fn.returns)
            self.record(self.outputs, "result", kind, True, unit)
        return fn.name if readable(fn.name) else None
