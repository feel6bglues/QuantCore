#!/usr/bin/env python3
"""Hardened 3-Layer AST Architecture Guard for QuantCore (Sprint 1 P0-11).

Layer 1: Strict 7-package acyclic import DAG (only pure Import/ImportFrom allowed inside
         `if TYPE_CHECKING:`, and rebinding `TYPE_CHECKING` in ZERO_IO packages is forbidden).
Layer 2: Zero-IO & anti-dynamic-import/reflection/alias AST guard on `qcore_contracts` & `qcore_analytics`.
Layer 3: Cross-checks every package's `pyproject.toml` (`dependencies`, `optional-dependencies`,
         `dependency-groups`) with robust PEP 508 name parsing and forbids 3rd-party IO deps on ZERO_IO.
"""

from __future__ import annotations

import ast
from pathlib import Path
import re
import sys
import tomllib
from typing import Dict, List, Set

ALLOWED_DEPS: Dict[str, Set[str]] = {
    "qcore_contracts": set(),
    "qcore_infra": {"qcore_contracts"},
    "qcore_data": {"qcore_contracts", "qcore_infra"},
    "qcore_analytics": {"qcore_contracts"},
    "qcore_factors": {"qcore_contracts", "qcore_infra", "qcore_data", "qcore_analytics"},
    "qcore_ai": {"qcore_contracts", "qcore_infra"},
    "qcore_execution": {
        "qcore_contracts",
        "qcore_infra",
        "qcore_data",
        "qcore_analytics",
        "qcore_factors",
        "qcore_ai",
    },
}

ZERO_IO_PACKAGES: Set[str] = {"qcore_contracts", "qcore_analytics"}

FORBIDDEN_IO_MODULES: Set[str] = {
    "os", "io", "pathlib", "builtins", "ctypes", "asyncio", "ssl",
    "zipfile", "tarfile", "gzip", "bz2", "lzma", "multiprocessing",
    "requests", "urllib", "urllib3", "http", "httpx", "aiohttp", "websockets",
    "curl_cffi", "socket", "sqlite3", "sqlalchemy", "duckdb", "filelock", "fcntl",
    "subprocess", "shutil", "tempfile", "glob", "mmap", "pickle", "shelve",
    "yaml", "mootdx", "tdxdata", "pytdx", "akshare", "baostock", "lark_oapi",
    "importlib", "runpy", "pkgutil",
}

FORBIDDEN_IO_CALL_NAMES: Set[str] = {"open", "__import__", "eval", "exec", "compile", "getattr", "setattr"}
FORBIDDEN_IO_ATTRS: Set[str] = {
    "open", "write_text", "write_bytes", "read_text", "read_bytes", "unlink", "mkdir",
    "rmdir", "remove", "rename", "replace", "touch", "glob", "rglob", "listdir",
    "system", "popen", "read_parquet", "to_parquet", "read_csv", "to_csv",
    "read_json", "to_json", "read_excel", "read_pickle", "to_pickle",
    "load", "save", "loadtxt", "savetxt", "memmap",
    "scan_parquet", "read_table", "write_table", "import_module",
}

_PEP508_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _is_type_checking_if(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


class _BoundaryVisitor(ast.NodeVisitor):
    def __init__(self, pkg_name: str, py_file: Path) -> None:
        self.pkg_name = pkg_name
        self.py_file = py_file
        self.allowed = ALLOWED_DEPS[pkg_name]
        self.is_zero_io = pkg_name in ZERO_IO_PACKAGES
        self.violations: List[str] = []

    def visit_Assign(self, node: ast.Assign) -> None:
        if self.is_zero_io:
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == "TYPE_CHECKING":
                    self.violations.append(
                        f"TYPE_CHECKING_REBIND {self.py_file}:{node.lineno}: rebinding TYPE_CHECKING forbidden"
                    )
        self.generic_visit(node)

    def visit_If(self, node: ast.If) -> None:
        if _is_type_checking_if(node):
            # Only pure Import / ImportFrom allowed inside `if TYPE_CHECKING:`
            for stmt in node.body:
                if not isinstance(stmt, (ast.Import, ast.ImportFrom, ast.Pass)):
                    self.violations.append(
                        f"TYPE_CHECKING_NON_IMPORT {self.py_file}:{stmt.lineno}: non-import inside TYPE_CHECKING"
                    )
            for stmt in node.orelse:
                self.visit(stmt)
            return
        self.generic_visit(node)

    def _check_module(self, mod: str, lineno: int) -> None:
        top = mod.split(".")[0]
        if top in ALLOWED_DEPS and top != self.pkg_name and top not in self.allowed:
            self.violations.append(
                f"DAG_VIOLATION {self.py_file}:{lineno}: {self.pkg_name} -> {top}"
            )
        if self.is_zero_io and top in FORBIDDEN_IO_MODULES:
            self.violations.append(
                f"ZERO_IO_IMPORT {self.py_file}:{lineno}: {self.pkg_name} imports '{top}'"
            )

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._check_module(alias.name, node.lineno)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level == 0 and node.module:
            self._check_module(node.module, node.lineno)
        if self.is_zero_io:
            for alias in node.names:
                if alias.name in FORBIDDEN_IO_ATTRS or alias.name in FORBIDDEN_IO_CALL_NAMES:
                    self.violations.append(
                        f"ZERO_IO_FROM_IMPORT {self.py_file}:{node.lineno}: {self.pkg_name} imports '{alias.name}'"
                    )

    def visit_Name(self, node: ast.Name) -> None:
        if self.is_zero_io and isinstance(node.ctx, ast.Load) and node.id in ("open", "__import__"):
            self.violations.append(
                f"ZERO_IO_NAME_REF {self.py_file}:{node.lineno}: {self.pkg_name} references '{node.id}'"
            )

    def visit_Call(self, node: ast.Call) -> None:
        if self.is_zero_io:
            if isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_IO_CALL_NAMES:
                self.violations.append(
                    f"ZERO_IO_CALL {self.py_file}:{node.lineno}: {self.pkg_name} calls '{node.func.id}()'"
                )
            elif isinstance(node.func, ast.Attribute) and node.func.attr in FORBIDDEN_IO_ATTRS:
                self.violations.append(
                    f"ZERO_IO_ATTR_CALL {self.py_file}:{node.lineno}: {self.pkg_name} calls '.{node.func.attr}()'"
                )
        self.generic_visit(node)


def _extract_dep_name(spec: str) -> str:
    m = _PEP508_NAME_RE.match(spec)
    return m.group(1).lower().replace("-", "_") if m else ""


def _check_pyproject_deps(pkg_dir: Path, pkg_mod_name: str) -> List[str]:
    violations: List[str] = []
    pp = pkg_dir / "pyproject.toml"
    if not pp.exists():
        return [f"PYPROJECT_MISSING {pkg_dir}: missing pyproject.toml"]
    data = tomllib.loads(pp.read_text(encoding="utf-8"))
    proj = data.get("project", {})
    all_specs: List[str] = list(proj.get("dependencies", []))
    for grp_deps in (proj.get("optional-dependencies") or {}).values():
        all_specs.extend(grp_deps)
    for grp_deps in (data.get("dependency-groups") or {}).values():
        all_specs.extend([d for d in grp_deps if isinstance(d, str)])

    allowed = ALLOWED_DEPS[pkg_mod_name]
    is_zero_io = pkg_mod_name in ZERO_IO_PACKAGES
    for spec in all_specs:
        norm = _extract_dep_name(spec)
        if not norm:
            continue
        if norm in ALLOWED_DEPS and norm != pkg_mod_name and norm not in allowed:
            violations.append(
                f"PYPROJECT_DAG_VIOLATION {pp}: {pkg_mod_name} declares forbidden dep '{spec}'"
            )
        if is_zero_io and norm in FORBIDDEN_IO_MODULES:
            violations.append(
                f"PYPROJECT_ZERO_IO_DEP {pp}: {pkg_mod_name} declares forbidden IO dep '{spec}'"
            )
    return violations




IMPORT_TO_DIST = {
    "sklearn": "scikit_learn",
    "yaml": "pyyaml",
    "PIL": "pillow",
    "cv2": "opencv_python",
}


def _declared_deps_sets(pkg_dir: Path) -> tuple[set[str], set[str]]:
    """Return (required_deps, optional_deps) normalized with underscores."""
    pp = pkg_dir / "pyproject.toml"
    if not pp.exists():
        return set(), set()
    data = tomllib.loads(pp.read_text(encoding="utf-8"))
    proj = data.get("project", {})
    req = {_extract_dep_name(s) for s in proj.get("dependencies", []) if _extract_dep_name(s)}
    opt: set[str] = set()
    for grp in proj.get("optional-dependencies", {}).values():
        for s in grp:
            n = _extract_dep_name(s)
            if n:
                opt.add(n)
    return req, opt


def _check_third_party_imports(py_file: Path, pkg_name: str, req_deps: set[str], opt_deps: set[str]) -> List[str]:
    """Layer 4: Verify all top-level third-party imports are in `dependencies`,
    and lazy function-body third-party imports are in `dependencies` or `optional-dependencies`.
    """
    violations: List[str] = []
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    stdlib = set(sys.stdlib_module_names) | {"__future__"}

    def _norm_root(mod: str) -> str:
        root = mod.split(".")[0]
        return IMPORT_TO_DIST.get(root, root).replace("-", "_").lower()

    def _visit(node: ast.AST, in_func: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.iter_child_nodes(node):
                _visit(child, True)
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in stdlib or root == pkg_name or root in ALLOWED_DEPS:
                    continue
                dist = _norm_root(root)
                if not in_func and dist not in req_deps:
                    violations.append(
                        f"UNDECLARED_THIRD_PARTY_DEP {py_file}:{node.lineno}: top-level import '{root}' missing from pyproject dependencies"
                    )
                elif in_func and dist not in req_deps and dist not in opt_deps:
                    violations.append(
                        f"UNDECLARED_OPTIONAL_DEP {py_file}:{node.lineno}: lazy import '{root}' missing from pyproject dependencies/optional-dependencies"
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                root = node.module.split(".")[0]
                if root not in stdlib and root != pkg_name and root not in ALLOWED_DEPS:
                    dist = _norm_root(root)
                    if not in_func and dist not in req_deps:
                        violations.append(
                            f"UNDECLARED_THIRD_PARTY_DEP {py_file}:{node.lineno}: top-level from-import '{root}' missing from pyproject dependencies"
                        )
                    elif in_func and dist not in req_deps and dist not in opt_deps:
                        violations.append(
                            f"UNDECLARED_OPTIONAL_DEP {py_file}:{node.lineno}: lazy from-import '{root}' missing from pyproject dependencies/optional-dependencies"
                        )
        for child in ast.iter_child_nodes(node):
            _visit(child, in_func)

    _visit(tree, False)
    return violations


def check_workspace(packages_root: Path) -> List[str]:
    violations: List[str] = []
    if not packages_root.exists():
        return [f"Packages root does not exist: {packages_root}"]

    for pkg_dir in sorted(packages_root.iterdir()):
        if not pkg_dir.is_dir():
            continue
        src_dir = pkg_dir / "src"
        if not src_dir.exists():
            continue
        for mod_dir in sorted(src_dir.iterdir()):
            if not mod_dir.is_dir() or mod_dir.name not in ALLOWED_DEPS:
                continue
            pkg_name = mod_dir.name
            violations.extend(_check_pyproject_deps(pkg_dir, pkg_name))
            req_deps, opt_deps = _declared_deps_sets(pkg_dir)
            for py_file in sorted(mod_dir.rglob("*.py")):
                tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
                visitor = _BoundaryVisitor(pkg_name, py_file)
                visitor.visit(tree)
                violations.extend(visitor.violations)
                violations.extend(_check_third_party_imports(py_file, pkg_name, req_deps, opt_deps))
    return violations


def main(argv: List[str]) -> int:
    root = Path(argv[1]) if len(argv) > 1 else Path("packages")
    violations = check_workspace(root)
    if violations:
        print(f"FAILED: {len(violations)} violation(s):")
        for v in violations:
            print(f"  - {v}")
        return 1
    print(f"PASSED: All packages under '{root}' satisfy hardened 4-layer DAG, Zero-IO, pyproject, and 3rd-party dependency rules.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
