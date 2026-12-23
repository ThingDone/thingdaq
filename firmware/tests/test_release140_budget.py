"""Inclusive release gates for both images."""

import pytest

from firmware.tools.release140_budget import base, margins, report


@pytest.mark.parametrize(
    "kind,heap,irq", [("serial", 4096, None), ("composite", 3968, 256)]
)
def test_budget_boundaries(kind, heap, irq):
    exact = {
        "kind": kind,
        "code": 32768,
        "banks": 1,
        "padding": 0,
        "stack": 32768,
        "heap": heap,
        "irq": irq,
    }
    assert set(margins(**exact).values()) == {0}
    violations = [
        {"code": 32769},
        {"banks": 2},
        {"padding": 1},
        {"stack": 32767},
        {"heap": heap - 1},
    ]
    if irq:
        violations.extend([{"irq": 257}, {"irq": None}])
    for violation in violations:
        with pytest.raises(base.BuildError):
            margins(**(exact | violation))


def test_missing_measurements(tmp_path):

    with pytest.raises(base.BuildError, match="expected one serial"):
        report(tmp_path)
