"""Sandboxed read-only Python analysis runner over JSON input (`kube-agents.analysis/v1`)."""

from __future__ import annotations

import ast
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from . import (
    ANALYSIS_SCHEMA,
    MILLISECONDS_PER_SECOND,
    UTF8_ENCODING,
    InvalidQueryError,
    truncate_text,
)

STATUS_OK = "ok"
STATUS_ERROR = "error"
STATUS_REFUSED = "refused"
STATUS_TIMEOUT = "timeout"

CODE_FILE_PREFIX = "@"
STDIN_SENTINEL = "-"
DEFAULT_TIMEOUT_SECONDS = 5.0
MAX_TIMEOUT_SECONDS = 60.0
DEFAULT_MAX_OUTPUT_BYTES = 262_144
MAX_OUTPUT_BYTES = 16_777_216
MIN_MAX_OUTPUT_BYTES = 256
MAX_CODE_BYTES = 131_072
MAX_INPUT_BYTES = 16_777_216
MAX_AST_NODES = 5000
MAX_AST_DEPTH = 40
CHILD_MEMORY_LIMIT_BYTES = 512 * 1024 * 1024
CHILD_NOFILE_LIMIT = 32
CHILD_FSIZE_LIMIT = 0
CHILD_CPU_PAD_SECONDS = 1
CHILD_MIN_NOFILE = 16
READONLY_DIR_MODE = 0o555
OWNER_RWX_MODE = 0o700
SANDBOX_DIR_PREFIX = "fleet-query-analyze-"
DUNDER_PREFIX = "__"
PRIVATE_PREFIX = "_"
PERCENT_MIN = 0.0
PERCENT_MAX = 100.0
QTY_KIND_AUTO = "auto"
QTY_KIND_CPU = "cpu"
QTY_KIND_MEMORY = "memory"
BYTES_PER_GIB = float(1024 ** 3)
KIB_BASE = 1024.0
KB_BASE = 1000.0
EXPONENT_ONE = 1
EXPONENT_TWO = 2
EXPONENT_THREE = 3
EXPONENT_FOUR = 4
EXPONENT_FIVE = 5
EXPONENT_SIX = 6
MILLI_FACTOR = 1e-3
MICRO_FACTOR = 1e-6
NANO_FACTOR = 1e-9
QTY_PATTERN = re.compile(r"^\s*([+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+))\s*([A-Za-z]*)\s*\Z")

CPU_SUFFIX_FACTORS: dict[str, float] = {
    "": 1.0,
    "n": NANO_FACTOR,
    "u": MICRO_FACTOR,
    "m": MILLI_FACTOR,
}
MEMORY_SUFFIX_BYTES: dict[str, float] = {
    "Ki": KIB_BASE ** EXPONENT_ONE,
    "Mi": KIB_BASE ** EXPONENT_TWO,
    "Gi": KIB_BASE ** EXPONENT_THREE,
    "Ti": KIB_BASE ** EXPONENT_FOUR,
    "Pi": KIB_BASE ** EXPONENT_FIVE,
    "Ei": KIB_BASE ** EXPONENT_SIX,
    "k": KB_BASE ** EXPONENT_ONE,
    "M": KB_BASE ** EXPONENT_TWO,
    "G": KB_BASE ** EXPONENT_THREE,
    "T": KB_BASE ** EXPONENT_FOUR,
    "P": KB_BASE ** EXPONENT_FIVE,
    "E": KB_BASE ** EXPONENT_SIX,
}

ALLOWED_AST_NODE_NAMES: frozenset[str] = frozenset(
    {
        "Module",
        "Expr",
        "Assign",
        "AugAssign",
        "AnnAssign",
        "For",
        "While",
        "Break",
        "Continue",
        "If",
        "IfExp",
        "Pass",
        "FunctionDef",
        "Return",
        "Lambda",
        "arguments",
        "arg",
        "Compare",
        "BoolOp",
        "BinOp",
        "UnaryOp",
        "And",
        "Or",
        "Not",
        "Invert",
        "UAdd",
        "USub",
        "Add",
        "Sub",
        "Mult",
        "Div",
        "FloorDiv",
        "Mod",
        "Pow",
        "BitAnd",
        "BitOr",
        "BitXor",
        "LShift",
        "RShift",
        "Eq",
        "NotEq",
        "Lt",
        "LtE",
        "Gt",
        "GtE",
        "Is",
        "IsNot",
        "In",
        "NotIn",
        "Call",
        "keyword",
        "Attribute",
        "Subscript",
        "Slice",
        "Starred",
        "Name",
        "Load",
        "Store",
        "Constant",
        "List",
        "Tuple",
        "Set",
        "Dict",
        "ListComp",
        "SetComp",
        "DictComp",
        "GeneratorExp",
        "comprehension",
        "JoinedStr",
        "FormattedValue",
        "Try",
        "ExceptHandler",
        "Raise",
    }
)

FORBIDDEN_NAMES: frozenset[str] = frozenset(
    {
        "open",
        "exec",
        "eval",
        "compile",
        "getattr",
        "setattr",
        "delattr",
        "hasattr",
        "globals",
        "locals",
        "vars",
        "dir",
        "type",
        "object",
        "super",
        "classmethod",
        "staticmethod",
        "property",
        "input",
        "breakpoint",
        "memoryview",
        "bytearray",
        "bytes",
        "help",
        "exit",
        "quit",
        "license",
        "copyright",
        "credits",
        "id",
        "format",
        "__import__",
        "__builtins__",
        "__loader__",
        "__spec__",
    }
)

FORBIDDEN_ATTRS: frozenset[str] = frozenset(
    {
        "format",
        "format_map",
        "gi_frame",
        "gi_code",
        "gi_yieldfrom",
        "cr_frame",
        "cr_code",
        "ag_frame",
        "ag_code",
        "f_globals",
        "f_locals",
        "f_builtins",
        "f_back",
        "f_code",
        "tb_frame",
        "tb_next",
        "func_globals",
        "func_code",
        "func_closure",
    }
)

_CHILD_RUNNER_SCRIPT = textwrap.dedent(
    """
    import _strptime  # noqa: F401 - pre-load before removing __import__ from builtins
    import ast
    import collections
    import contextlib
    import datetime
    import decimal
    import functools
    import io
    import itertools
    import json
    import math
    import re
    import resource
    import statistics
    import sys
    import time as _time  # noqa: F401 - pre-load before removing __import__ from builtins
    import types

    # Warm datetime C/Python lazy hooks (strftime/strptime) while builtins are intact.
    datetime.datetime.strptime("2020-01-01", "%Y-%m-%d").strftime("%Y-%m-%dT%H:%M:%SZ")

    ALLOWED_NODES = __ALLOWED_NODES__
    FORBIDDEN_NAMES = __FORBIDDEN_NAMES__
    FORBIDDEN_ATTRS = __FORBIDDEN_ATTRS__
    MAX_AST_NODES = __MAX_AST_NODES__
    MAX_AST_DEPTH = __MAX_AST_DEPTH__
    MEM_LIMIT = __MEM_LIMIT__
    NOFILE_LIMIT = __NOFILE_LIMIT__
    MIN_NOFILE = __MIN_NOFILE__
    FSIZE_LIMIT = __FSIZE_LIMIT__
    RESULT_SENTINEL = "__ka_expr_result__"
    BYTES_PER_GIB = float(1024 ** 3)
    QTY_RE = re.compile(r"^\\s*([+-]?(?:[0-9]+(?:\\.[0-9]+)?|\\.[0-9]+))\\s*([A-Za-z]*)\\s*\\Z")
    CPU_FACTORS = {"": 1.0, "n": 1e-9, "u": 1e-6, "m": 1e-3}
    MEM_BYTES = {
        "Ki": 1024.0 ** 1, "Mi": 1024.0 ** 2, "Gi": 1024.0 ** 3,
        "Ti": 1024.0 ** 4, "Pi": 1024.0 ** 5, "Ei": 1024.0 ** 6,
        "k": 1000.0 ** 1, "M": 1000.0 ** 2, "G": 1000.0 ** 3,
        "T": 1000.0 ** 4, "P": 1000.0 ** 5, "E": 1000.0 ** 6,
    }

    def _validate(tree):
        violations = []
        stack = [(tree, 0)]
        count = 0
        while stack:
            node, depth = stack.pop()
            count += 1
            if count > MAX_AST_NODES:
                violations.append("AST exceeds node limit")
                break
            if depth > MAX_AST_DEPTH:
                violations.append("AST exceeds depth limit")
                break
            name = type(node).__name__
            if name not in ALLOWED_NODES:
                violations.append(f"disallowed syntax: {name}")
                continue
            if isinstance(node, ast.Attribute):
                if node.attr.startswith("_") or node.attr in FORBIDDEN_ATTRS:
                    violations.append(f"disallowed attribute: {node.attr}")
            elif isinstance(node, ast.Name):
                if node.id.startswith("__") or node.id in FORBIDDEN_NAMES:
                    violations.append(f"disallowed name: {node.id}")
            elif isinstance(node, ast.FunctionDef):
                if node.name.startswith("__") or node.name in FORBIDDEN_NAMES:
                    violations.append(f"disallowed function name: {node.name}")
            elif isinstance(node, ast.arg):
                if node.arg.startswith("__") or node.arg in FORBIDDEN_NAMES:
                    violations.append(f"disallowed parameter name: {node.arg}")
            elif isinstance(node, ast.ExceptHandler):
                if node.name and (node.name.startswith("__") or node.name in FORBIDDEN_NAMES):
                    violations.append(f"disallowed exception name: {node.name}")
            for child in ast.iter_child_nodes(node):
                stack.append((child, depth + 1))
        return violations

    def percentile(vals, p):
        pf = float(p)
        if not math.isfinite(pf) or pf < 0.0 or pf > 100.0:
            raise ValueError("percentile p must be between 0 and 100")
        cleaned = sorted(float(v) for v in vals if v is not None)
        if not cleaned:
            return None
        if len(cleaned) == 1:
            return cleaned[0]
        rank = (len(cleaned) - 1) * (pf / 100.0)
        lo = math.floor(rank)
        hi = math.ceil(rank)
        return cleaned[lo] + (cleaned[hi] - cleaned[lo]) * (rank - lo)

    def parse_k8s_qty(value, kind="auto"):
        if value is None:
            return 0.0
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            num = float(value)
            return num / BYTES_PER_GIB if kind == "memory" else num
        text = str(value).strip()
        if not text:
            return 0.0
        match = QTY_RE.fullmatch(text)
        if not match:
            raise ValueError(f"invalid Kubernetes quantity: {value!r}")
        num = float(match.group(1))
        suffix = match.group(2)
        if suffix in MEM_BYTES:
            return (num * MEM_BYTES[suffix]) / BYTES_PER_GIB
        if suffix in CPU_FACTORS:
            if suffix == "" and kind == "memory":
                return num / BYTES_PER_GIB
            return num * CPU_FACTORS[suffix]
        raise ValueError(f"unsupported Kubernetes quantity suffix: {suffix!r}")

    def _safe_ns(mod, names):
        return types.SimpleNamespace(**{n: getattr(mod, n) for n in names if hasattr(mod, n)})

    def _json_default(obj):
        if isinstance(obj, decimal.Decimal):
            return float(obj)
        if isinstance(obj, (datetime.datetime, datetime.date, datetime.time)):
            return obj.isoformat()
        if isinstance(obj, set):
            return sorted(obj, key=str)
        return str(obj)

    def _emit(obj):
        sys.__stdout__.write(json.dumps(obj, default=_json_default))
        sys.__stdout__.flush()

    def _apply_limits(cpu_seconds):
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
        resource.setrlimit(resource.RLIMIT_FSIZE, (FSIZE_LIMIT, FSIZE_LIMIT))
        _, hard_nofile = resource.getrlimit(resource.RLIMIT_NOFILE)
        target_nofile = NOFILE_LIMIT if hard_nofile == resource.RLIM_INFINITY else min(NOFILE_LIMIT, hard_nofile)
        if target_nofile >= MIN_NOFILE:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target_nofile, target_nofile))
        _, hard_as = resource.getrlimit(resource.RLIMIT_AS)
        target_as = MEM_LIMIT if hard_as == resource.RLIM_INFINITY else min(MEM_LIMIT, hard_as)
        resource.setrlimit(resource.RLIMIT_AS, (target_as, target_as))

    def _run():
        payload = json.loads(sys.stdin.read())
        source = payload["code"]
        data = payload["data"]
        max_bytes = int(payload["max_bytes"])
        cpu_seconds = max(1, int(payload["cpu_seconds"]))

        try:
            tree = ast.parse(source, mode="exec")
        except (SyntaxError, RecursionError, MemoryError, ValueError) as exc:
            _emit({"status": "error", "result": None, "stdout": "", "error": f"{type(exc).__name__}: {exc}"})
            return

        violations = _validate(tree)
        if violations:
            _emit({"status": "refused", "result": None, "stdout": "", "error": "; ".join(violations)})
            return

        if tree.body and isinstance(tree.body[-1], ast.Expr):
            last_expr = tree.body[-1].value
            is_print = isinstance(last_expr, ast.Call) and isinstance(last_expr.func, ast.Name) and last_expr.func.id == "print"
            if not is_print:
                tree.body[-1] = ast.Assign(
                    targets=[ast.Name(id=RESULT_SENTINEL, ctx=ast.Store())],
                    value=last_expr,
                )
                ast.fix_missing_locations(tree)

        try:
            compiled = compile(tree, "<analysis>", "exec")
        except (RecursionError, MemoryError, ValueError) as exc:
            _emit({"status": "error", "result": None, "stdout": "", "error": f"{type(exc).__name__}: {exc}"})
            return
        # CPython's datetime.strftime/strptime look up __builtins__["__import__"]
        # at call time for already-loaded time/_strptime. AST still forbids all
        # user import statements and __import__ references, and this stub returns
        # only those two preloaded modules without touching importlib.
        preloaded_internal = {"time": _time, "_strptime": _strptime}
        def _internal_import(name, _globals=None, _locals=None, _fromlist=(), _level=0):
            if _level == 0 and name in preloaded_internal:
                return preloaded_internal[name]
            raise ImportError(f"import disabled: {name!r}")
        safe_builtins = {
            "__import__": _internal_import,
            "abs": abs, "all": all, "any": any, "bool": bool, "dict": dict,
            "divmod": divmod, "enumerate": enumerate, "filter": filter,
            "float": float, "frozenset": frozenset, "int": int,
            "isinstance": isinstance, "iter": iter, "len": len, "list": list,
            "map": map, "max": max, "min": min, "next": next, "pow": pow,
            "print": print, "range": range, "repr": repr, "reversed": reversed,
            "round": round, "set": set, "slice": slice, "sorted": sorted,
            "str": str, "sum": sum, "tuple": tuple, "zip": zip,
            "True": True, "False": False, "None": None,
            "ValueError": ValueError, "TypeError": TypeError, "KeyError": KeyError,
            "IndexError": IndexError, "ZeroDivisionError": ZeroDivisionError,
            "StopIteration": StopIteration, "RuntimeError": RuntimeError,
            "Exception": Exception,
        }
        math_names = [n for n in dir(math) if not n.startswith("_") and not isinstance(getattr(math, n), types.ModuleType)]
        env = {
            "__builtins__": safe_builtins,
            "data": data,
            "percentile": percentile,
            "parse_k8s_qty": parse_k8s_qty,
            "math": _safe_ns(math, math_names),
            "statistics": _safe_ns(statistics, (
                "mean", "fmean", "median", "median_low", "median_high", "mode",
                "multimode", "pstdev", "pvariance", "stdev", "variance",
                "quantiles", "harmonic_mean", "geometric_mean", "StatisticsError",
            )),
            "datetime": _safe_ns(datetime, ("date", "datetime", "time", "timedelta", "timezone", "UTC")),
            "collections": _safe_ns(collections, ("Counter", "defaultdict", "OrderedDict", "deque")),
            "re": _safe_ns(re, ("match", "search", "fullmatch", "findall", "finditer", "sub", "split", "compile", "escape", "IGNORECASE", "MULTILINE", "DOTALL", "VERBOSE", "I", "M", "S", "X")),
            "itertools": _safe_ns(itertools, ("accumulate", "chain", "combinations", "compress", "count", "cycle", "dropwhile", "filterfalse", "groupby", "islice", "pairwise", "permutations", "product", "repeat", "starmap", "takewhile", "zip_longest")),
            "functools": _safe_ns(functools, ("reduce", "cmp_to_key", "partial")),
            "json": _safe_ns(json, ("loads", "dumps")),
            "decimal": _safe_ns(decimal, ("Decimal", "ROUND_HALF_UP", "ROUND_DOWN", "ROUND_UP", "InvalidOperation")),
        }

        _apply_limits(cpu_seconds)
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
                exec(compiled, env, env)  # noqa: S102 - AST-allowlisted, isolated subprocess
        except Exception as exc:
            out_text = stdout_buf.getvalue()[:max_bytes]
            _emit({"status": "error", "result": None, "stdout": out_text, "error": f"{type(exc).__name__}: {exc}"})
            return

        if "result" in env:
            result_val = env["result"]
        elif RESULT_SENTINEL in env:
            result_val = env[RESULT_SENTINEL]
        else:
            result_val = None

        out_text = stdout_buf.getvalue()
        if len(out_text.encode("utf-8")) > max_bytes:
            out_text = out_text.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore") + "...[truncated]"
        try:
            encoded_result = json.dumps(result_val, default=_json_default).encode("utf-8")
        except (TypeError, ValueError) as exc:
            _emit({"status": "error", "result": None, "stdout": out_text, "error": f"Non-serializable result: {exc}"})
            return
        if len(encoded_result) > max_bytes:
            _emit({"status": "error", "result": None, "stdout": out_text, "error": f"Result exceeds max_bytes ({max_bytes})"})
            return
        _emit({"status": "ok", "result": json.loads(encoded_result), "stdout": out_text, "error": ""})

    _run()
    """
).strip()


def percentile(vals: Iterable[float | int | None], p: float) -> float | None:
    """Return the linear-interpolated *p*-th percentile (`0 <= p <= 100`) of *vals*, or None if empty."""
    pf = float(p)
    if not math.isfinite(pf) or pf < PERCENT_MIN or pf > PERCENT_MAX:
        raise ValueError(f"percentile p must be between {PERCENT_MIN} and {PERCENT_MAX}")
    cleaned = sorted(float(v) for v in vals if v is not None)
    if not cleaned:
        return None
    if len(cleaned) == 1:
        return cleaned[0]
    rank = (len(cleaned) - 1) * (pf / PERCENT_MAX)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    return cleaned[lo] + (cleaned[hi] - cleaned[lo]) * (rank - lo)


def parse_k8s_qty(value: Any, kind: str = QTY_KIND_AUTO) -> float:
    """Parse a Kubernetes quantity string into CPU cores or memory GiB."""
    if value is None:
        return 0.0
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        num = float(value)
        return num / BYTES_PER_GIB if kind == QTY_KIND_MEMORY else num
    text = str(value).strip()
    if not text:
        return 0.0
    match = QTY_PATTERN.fullmatch(text)
    if not match:
        raise ValueError(f"Invalid Kubernetes quantity: {value!r}")
    num = float(match.group(1))
    suffix = match.group(2)
    if suffix in MEMORY_SUFFIX_BYTES:
        return (num * MEMORY_SUFFIX_BYTES[suffix]) / BYTES_PER_GIB
    if suffix in CPU_SUFFIX_FACTORS:
        if suffix == "" and kind == QTY_KIND_MEMORY:
            return num / BYTES_PER_GIB
        return num * CPU_SUFFIX_FACTORS[suffix]
    raise ValueError(f"Unsupported Kubernetes quantity suffix: {suffix!r}")


def validate_code_ast(source: str) -> list[str]:
    """Validate *source* against the strict AST allowlist. Returns a list of violation strings."""
    tree = ast.parse(source, mode="exec")
    violations: list[str] = []
    stack: list[tuple[ast.AST, int]] = [(tree, 0)]
    count = 0
    while stack:
        node, depth = stack.pop()
        count += 1
        if count > MAX_AST_NODES:
            violations.append(f"AST exceeds max node count ({MAX_AST_NODES})")
            break
        if depth > MAX_AST_DEPTH:
            violations.append(f"AST exceeds max nesting depth ({MAX_AST_DEPTH})")
            break
        node_name = type(node).__name__
        if node_name not in ALLOWED_AST_NODE_NAMES:
            violations.append(f"disallowed syntax: {node_name}")
            continue
        if isinstance(node, ast.Attribute):
            if node.attr.startswith(PRIVATE_PREFIX) or node.attr in FORBIDDEN_ATTRS:
                violations.append(f"disallowed attribute: {node.attr}")
        elif isinstance(node, ast.Name):
            if node.id.startswith(DUNDER_PREFIX) or node.id in FORBIDDEN_NAMES:
                violations.append(f"disallowed name: {node.id}")
        elif isinstance(node, ast.FunctionDef):
            if node.name.startswith(DUNDER_PREFIX) or node.name in FORBIDDEN_NAMES:
                violations.append(f"disallowed function name: {node.name}")
        elif isinstance(node, ast.arg):
            if node.arg.startswith(DUNDER_PREFIX) or node.arg in FORBIDDEN_NAMES:
                violations.append(f"disallowed parameter name: {node.arg}")
        elif isinstance(node, ast.ExceptHandler):
            if node.name and (node.name.startswith(DUNDER_PREFIX) or node.name in FORBIDDEN_NAMES):
                violations.append(f"disallowed exception name: {node.name}")
        for child in ast.iter_child_nodes(node):
            stack.append((child, depth + 1))
    return violations


def _build_child_script() -> str:
    return (
        _CHILD_RUNNER_SCRIPT.replace("__ALLOWED_NODES__", repr(ALLOWED_AST_NODE_NAMES))
        .replace("__FORBIDDEN_NAMES__", repr(FORBIDDEN_NAMES))
        .replace("__FORBIDDEN_ATTRS__", repr(FORBIDDEN_ATTRS))
        .replace("__MAX_AST_NODES__", str(MAX_AST_NODES))
        .replace("__MAX_AST_DEPTH__", str(MAX_AST_DEPTH))
        .replace("__MEM_LIMIT__", str(CHILD_MEMORY_LIMIT_BYTES))
        .replace("__NOFILE_LIMIT__", str(CHILD_NOFILE_LIMIT))
        .replace("__MIN_NOFILE__", str(CHILD_MIN_NOFILE))
        .replace("__FSIZE_LIMIT__", str(CHILD_FSIZE_LIMIT))
    )


def load_code_arg(code_arg: str) -> str:
    """Resolve `--code <py-or-@file>` to Python source text."""
    if code_arg.startswith(CODE_FILE_PREFIX):
        file_path = Path(code_arg[len(CODE_FILE_PREFIX) :])
        if not file_path.is_file():
            raise InvalidQueryError(f"Analysis code file not found: {file_path}")
        try:
            if file_path.stat().st_size > MAX_CODE_BYTES:
                raise InvalidQueryError(f"Analysis code file exceeds {MAX_CODE_BYTES} bytes")
        except OSError as exc:
            raise InvalidQueryError(f"Unable to read analysis code file: {exc}") from exc
        raw = file_path.read_bytes()
        if len(raw) > MAX_CODE_BYTES:
            raise InvalidQueryError(f"Analysis code file exceeds {MAX_CODE_BYTES} bytes")
        return raw.decode(UTF8_ENCODING)
    if len(code_arg.encode(UTF8_ENCODING)) > MAX_CODE_BYTES:
        raise InvalidQueryError(f"Analysis code exceeds {MAX_CODE_BYTES} bytes")
    return code_arg


def load_input_arg(input_arg: str) -> Any:
    """Resolve `--input <json-or-->` to parsed JSON data."""
    if input_arg == STDIN_SENTINEL:
        raw_bytes = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    else:
        file_path = Path(input_arg)
        if not file_path.is_file():
            raise InvalidQueryError(f"Input JSON file not found: {input_arg}")
        try:
            if file_path.stat().st_size > MAX_INPUT_BYTES:
                raise InvalidQueryError(f"Input JSON exceeds {MAX_INPUT_BYTES} bytes")
        except OSError as exc:
            raise InvalidQueryError(f"Unable to read input JSON file: {exc}") from exc
        with file_path.open("rb") as handle:
            raw_bytes = handle.read(MAX_INPUT_BYTES + 1)
    if len(raw_bytes) > MAX_INPUT_BYTES:
        raise InvalidQueryError(f"Input JSON exceeds {MAX_INPUT_BYTES} bytes")
    try:
        return json.loads(raw_bytes.decode(UTF8_ENCODING))
    except (ValueError, UnicodeDecodeError) as exc:
        raise InvalidQueryError(f"Invalid input JSON: {exc}") from exc


def _envelope(status: str, result: Any, stdout: str, error: str, duration_ms: int) -> dict[str, Any]:
    return {
        "schema": ANALYSIS_SCHEMA,
        "status": status,
        "result": result,
        "stdout": stdout,
        "error": error,
        "duration_ms": duration_ms,
    }


def run_analysis(
    *,
    code: str,
    data: Any,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
) -> dict[str, Any]:
    """Run AST-validated Python analysis *code* over *data* in an isolated subprocess."""
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0 or timeout_seconds > MAX_TIMEOUT_SECONDS:
        raise InvalidQueryError(f"--timeout must be a finite number between 0 and {MAX_TIMEOUT_SECONDS}s")
    if max_bytes < MIN_MAX_OUTPUT_BYTES or max_bytes > MAX_INPUT_BYTES:
        raise InvalidQueryError(f"--max-bytes must be between {MIN_MAX_OUTPUT_BYTES} and {MAX_INPUT_BYTES}")
    if len(code.encode(UTF8_ENCODING)) > MAX_CODE_BYTES:
        raise InvalidQueryError(f"Analysis code exceeds {MAX_CODE_BYTES} bytes")

    started = time.monotonic()
    try:
        violations = validate_code_ast(code)
    except (SyntaxError, RecursionError, MemoryError, ValueError) as exc:
        elapsed = int(round((time.monotonic() - started) * MILLISECONDS_PER_SECOND))
        return _envelope(STATUS_ERROR, None, "", f"{type(exc).__name__}: {exc}", elapsed)

    if violations:
        elapsed = int(round((time.monotonic() - started) * MILLISECONDS_PER_SECOND))
        return _envelope(STATUS_REFUSED, None, "", "; ".join(violations), elapsed)

    cpu_seconds = max(1, int(math.ceil(timeout_seconds)) + CHILD_CPU_PAD_SECONDS)
    stdin_payload = json.dumps(
        {"code": code, "data": data, "max_bytes": max_bytes, "cpu_seconds": cpu_seconds}
    ).encode(UTF8_ENCODING)
    child_script = _build_child_script()

    sandbox_dir = tempfile.mkdtemp(prefix=SANDBOX_DIR_PREFIX)
    try:
        os.chmod(sandbox_dir, READONLY_DIR_MODE)
        try:
            completed = subprocess.run(
                [sys.executable, "-I", "-S", "-c", child_script],
                input=stdin_payload,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=sandbox_dir,
                env={},
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            elapsed = int(round((time.monotonic() - started) * MILLISECONDS_PER_SECOND))
            return _envelope(STATUS_TIMEOUT, None, "", f"Analysis timed out after {timeout_seconds}s", elapsed)
    finally:
        try:
            os.chmod(sandbox_dir, OWNER_RWX_MODE)
        except OSError:
            pass
        shutil.rmtree(sandbox_dir, ignore_errors=True)

    elapsed = int(round((time.monotonic() - started) * MILLISECONDS_PER_SECOND))
    sigxcpu = getattr(signal, "SIGXCPU", None)
    if sigxcpu is not None and completed.returncode == -int(sigxcpu):
        return _envelope(STATUS_TIMEOUT, None, "", "Analysis exceeded CPU time limit", elapsed)

    if not completed.stdout:
        stderr_text = truncate_text(completed.stderr.decode(UTF8_ENCODING, errors="replace"))
        return _envelope(
            STATUS_ERROR,
            None,
            "",
            stderr_text or f"Sandbox exited with code {completed.returncode}",
            elapsed,
        )

    try:
        parsed = json.loads(completed.stdout.decode(UTF8_ENCODING))
    except (ValueError, UnicodeDecodeError) as exc:
        return _envelope(STATUS_ERROR, None, "", f"Invalid sandbox output: {exc}", elapsed)

    return _envelope(
        str(parsed.get("status", STATUS_ERROR)),
        parsed.get("result"),
        str(parsed.get("stdout", "")),
        str(parsed.get("error", "")),
        elapsed,
    )
