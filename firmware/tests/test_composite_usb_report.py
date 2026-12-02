"""Derived reports must agree with the capture and reject damaged evidence."""

import json
import re
import shlex
import xml.etree.ElementTree as ET
from copy import deepcopy

import pytest

from firmware.tools import composite_usb_probe as probe
from firmware.tools.composite_usb_report import LIMITS, render


@pytest.fixture(scope="module")
def captured(tmp_path_factory):
    output = tmp_path_factory.mktemp("report with spaces")
    md = output / "result.md"
    assert (
        probe.main(
            [
                "--simulate",
                "--output",
                str(output),
                "--frame-count",
                "1",
                "--markdown",
                str(md),
            ]
        )
        == 0
    )
    return (
        json.loads((output / "acquisition.json").read_text()),
        json.loads((output / "run-plan.json").read_text()),
        output,
    )


def test_render_matches_artifacts_and_decoded_bits(captured):
    report, plan, output = captured
    console, html, markdown = render(report, plan)
    assert (output / "acquisition.html").read_text() == html
    assert (output / "result.md").read_text() == markdown
    for view in (console, html, markdown):
        assert LIMITS in view and report["source_commit"] in view
        assert "packet-fragmented" in view and "batched" in view
        assert "slow-consumer" in view and "PASS" in view
    assert "[[composite-usb-experiment]]" in markdown and "8096" in markdown
    argv = shlex.split(report["reproduction_command"])
    assert argv[:3] == ["python", "firmware/tools/composite_usb_probe.py", "--simulate"]
    assert (probe.ROOT / argv[argv.index("--output") + 1]).resolve() == output
    assert (
        probe.ROOT / argv[argv.index("--markdown") + 1]
    ).resolve() == output / "result.md"
    assert "--frame-count 1" in markdown
    svg = ET.fromstring(re.search(r"<svg\b.*?</svg>", html, re.DOTALL)[0])
    samples = report["cases"][0]["waveform_samples"]
    paths = svg.findall("{http://www.w3.org/2000/svg}path")
    assert len(paths) == 4
    for bit, path in enumerate(paths):
        levels = re.findall(r"(?:M56 |V)(\d+)", path.attrib["d"])
        assert [int(y) for y in levels] == [
            30 + bit * 32 - 16 * ((s >> bit) & 1) for s in samples
        ]


@pytest.mark.parametrize(
    "mutation",
    [
        lambda r: r["cases"].pop(),
        lambda r: r["cases"][0].pop("sequence_errors"),
        lambda r: r["cases"][0]["gpio"].update(delivered_items=-1),
        lambda r: r["cases"][0]["waveform_samples"].append(65536),
        lambda r: r["cases"][-1]["gpio"].update(declared_lost_items=0),
        lambda r: r.update(source_commit="invalid"),
        lambda r: r.update(evidence_kind="hardware"),
    ],
)
def test_render_rejects_corrupt_evidence(captured, mutation):
    report, plan, _ = captured
    broken = deepcopy(report)
    mutation(broken)
    with pytest.raises((ValueError, KeyError)):
        render(broken, plan)


def test_failed_health_visible_in_each_view(captured):
    report, plan, _ = captured
    failed = deepcopy(report)
    failed.update(passed=False)
    failed["cases"][0].update(
        checksum_errors=1, errors=["checksum mismatch"], passed=False
    )
    for view in render(failed, plan):
        assert "FAIL" in view and "checksum mismatch" in view
