"""Guards against a class of error the test environment cannot see.

The test venv runs Python 3.12; Home Assistant now runs on 3.14. Stacking
``@classmethod`` over ``@staticmethod`` still chained on 3.12 and raises a
TypeError from 3.13 on — so a decorator that lands on the wrong function
passes every test here and fails on the first real call.

This walks the source instead of calling anything, so it holds on any
interpreter.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

COMPONENT = Path(__file__).parent.parent / "custom_components" / "philips_sonicare_ble"
MODULES = sorted(COMPONENT.glob("*.py"))


def _functions(path: Path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names = {
                d.id if isinstance(d, ast.Name) else getattr(d, "attr", "")
                for d in node.decorator_list
            }
            yield node, names


@pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
def test_no_function_is_both_a_class_and_a_static_method(path: Path) -> None:
    """The shape that raises from Python 3.13 on.

    In practice it means an insertion landed between a decorator and the
    function it belonged to, leaving the decorator on the wrong one.
    """
    for node, names in _functions(path):
        assert not ({"classmethod", "staticmethod"} <= names), (
            f"{path.name}:{node.lineno} {node.name} is decorated as both"
        )


@pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
def test_the_first_argument_matches_the_decorator(path: Path) -> None:
    """A method that lost its ``@classmethod`` still names its first
    argument ``cls`` — which is what makes the loss detectable at all."""
    for node, names in _functions(path):
        args = [a.arg for a in node.args.args]
        if not args:
            continue
        if args[0] == "cls":
            assert "classmethod" in names, (
                f"{path.name}:{node.lineno} {node.name} takes cls "
                "but is not a classmethod"
            )
        if args[0] == "self":
            assert not names & {"classmethod", "staticmethod"}, (
                f"{path.name}:{node.lineno} {node.name} takes self "
                "but is bound as a class or static method"
            )
