# SPDX-License-Identifier: MIT OR Apache-2.0
"""Specs load and render the same on every OS.

Two things differ on Windows:

- ``Path`` objects sort case-insensitively there (``PureWindowsPath`` compares
  case-folded parts), so ``sorted(columns_dir.glob("*.yaml"))`` put
  ``Address1`` before ``AQIID`` on Windows and after it on macOS and Linux.
  Column order, and every DDL or SELECT rendered from it, changed with the OS.
  Path sorts now use ``key=lambda path: path.parts``, a plain string order.
- Text I/O without ``encoding=`` uses cp1252 on Windows, which garbles or fails
  on UTF-8 specs holding non-ASCII text (``—``, ``→``). Every text-mode read or
  write in ``src/tablespec`` names its encoding.
"""

import ast
import pathlib
from pathlib import Path

import pytest

from tablespec.umf_loader import UMFLoader

pytestmark = [pytest.mark.no_spark, pytest.mark.fast]

SRC = Path(__file__).resolve().parents[2] / "src" / "tablespec"
SUBPROCESS_CALLS = {"run", "check_output", "check_call", "Popen"}


def _write_spec(root: Path, names: list[str]) -> None:
    (root / "table.yaml").write_text(
        "version: '1.0'\ntable_name: t\ncanonical_name: T\n", encoding="utf-8"
    )
    (root / "columns").mkdir()
    for name in names:
        (root / "columns" / f"{name}.yaml").write_text(
            f"column:\n  name: {name}\n  data_type: VARCHAR\n  description: a — b\n",
            encoding="utf-8",
        )


def test_column_order_ignores_os_path_sorting(tmp_path, monkeypatch):
    """Sort paths the way Windows does: the loaded order must not change."""
    names = ["AQIID", "Address1", "CLIANumber", "City", "NPI", "Name"]
    _write_spec(tmp_path, names)
    expected = [c.name for c in UMFLoader().load(tmp_path).columns]
    assert expected == sorted(names)  # case-sensitive: uppercase runs first

    def windows_lt(self, other):
        return [p.lower() for p in self.parts] < [p.lower() for p in other.parts]

    monkeypatch.setattr(pathlib.PurePath, "__lt__", windows_lt)
    assert sorted(Path(n) for n in ("AQIID", "Address1")) == [
        Path("Address1"),
        Path("AQIID"),
    ]
    assert [c.name for c in UMFLoader().load(tmp_path).columns] == expected


def _str_const(node):
    return (
        node.value
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        else None
    )


def _missing_encoding(call: ast.Call) -> bool:
    kwargs = {k.arg: k.value for k in call.keywords}
    if "encoding" in kwargs or None in kwargs:  # None: a **kwargs splat
        return False
    func = call.func
    if isinstance(func, ast.Attribute) and func.attr in ("read_text", "write_text"):
        return True
    is_builtin_open = isinstance(func, ast.Name) and func.id == "open"
    is_path_open = (
        isinstance(func, ast.Attribute)
        and func.attr == "open"
        and not (
            isinstance(func.value, ast.Name)
            and func.value.id in ("os", "io", "gzip", "zipfile", "tarfile")
        )
    )
    if is_builtin_open or is_path_open:
        mode_pos = 1 if is_builtin_open else 0
        mode = kwargs.get(
            "mode", call.args[mode_pos] if len(call.args) > mode_pos else None
        )
        if mode is None:
            return True
        mode_str = _str_const(mode)
        return mode_str is not None and "b" not in mode_str
    if (
        isinstance(func, ast.Attribute)
        and func.attr in SUBPROCESS_CALLS
        and isinstance(func.value, ast.Name)
        and func.value.id == "subprocess"
    ):
        return any(
            isinstance(kwargs.get(k), ast.Constant) and kwargs[k].value is True
            for k in ("text", "universal_newlines")
        )
    return False


def _unkeyed_path_sort(call: ast.Call) -> bool:
    return (
        isinstance(call.func, ast.Name)
        and call.func.id == "sorted"
        and not any(k.arg == "key" for k in call.keywords)
        and bool(call.args)
        and any(
            isinstance(c, ast.Call)
            and isinstance(c.func, ast.Attribute)
            and c.func.attr in ("glob", "rglob", "iterdir")
            for c in ast.walk(call.args[0])
        )
    )


def _offenders(check) -> list[str]:
    found = []
    for path in sorted(SRC.rglob("*.py"), key=lambda path: path.parts):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        found += [
            f"{path.relative_to(SRC).as_posix()}:{node.lineno}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and check(node)
        ]
    return found


def test_text_io_names_utf8():
    offenders = _offenders(_missing_encoding)
    assert not offenders, (
        'add encoding="utf-8" (Windows defaults to cp1252):\n  '
        + "\n  ".join(offenders)
    )


def test_path_sorts_are_os_independent():
    offenders = _offenders(_unkeyed_path_sort)
    assert not offenders, (
        "add key=lambda path: path.parts (Windows sorts paths case-insensitively):\n  "
        + "\n  ".join(offenders)
    )


@pytest.mark.parametrize(
    ("src", "flagged"),
    [
        ("p.read_text()", True),
        ("p.write_text(s)", True),
        ("open(f)", True),
        ("open(f, 'w')", True),
        ("p.open('a')", True),
        ("subprocess.run(cmd, text=True)", True),
        ("p.read_text(encoding='utf-8')", False),
        ("open(f, 'rb')", False),
        ("p.open(mode='wb')", False),
        ("os.open(f, flags)", False),
        ("subprocess.run(cmd)", False),
        ("open(f, **kw)", False),
    ],
)
def test_encoding_lint(src, flagged):
    assert _missing_encoding(ast.parse(src).body[0].value) is flagged


@pytest.mark.parametrize(
    ("src", "flagged"),
    [
        ("sorted(d.glob('*.yaml'))", True),
        ("sorted({p.parent for p in d.rglob('t.yaml')})", True),
        ("sorted(d.iterdir())", True),
        ("sorted(d.glob('*'), key=lambda path: path.parts)", False),
        ("sorted(names)", False),
    ],
)
def test_path_sort_lint(src, flagged):
    assert _unkeyed_path_sort(ast.parse(src).body[0].value) is flagged
