"""FlexIO2 negotiation, readback, loss and matched word replay."""

from fractions import Fraction

import pytest
from thingdone_daq import ThingDAQ
from thingdone_daq._generated import protocol_v3_constants as c
from thingdone_daq.models_v3 import V3Capabilities, V3Status

from firmware.tools.build_firmware import V3_CONTRACT, enabled_rate_pages
from firmware.tools.stream131_cases import DEFAULT_CELL, plan, settings_for
from firmware.tools.stream131_flexio4 import capture, valid_clock
from firmware.tools.stream131_grade import fixture, grade


@pytest.mark.parametrize("flex,pages", [(False, range(6, 8)), (True, range(6, 11))])
def test_pages(flex, pages):
    with ThingDAQ.simulated(
        protocol_version=3,
        experimental_rates=True,
        gpio8_index=True,
        gpio4_packed=True,
        flexio4=flex,
    ) as daq:
        for page in pages:
            spec = capture(page, flex)
            rate = c.RateProfile(page)
            caps = daq.get_capabilities(rate)
            assert caps.to_payload()[7] == (5 if flex else 4)
            assert caps == V3Capabilities.from_payload(caps.to_payload())
            if page > 7:
                bad = bytearray(caps.to_payload())
                bad[7] = 4
                with pytest.raises(ValueError):
                    V3Capabilities.from_payload(bad)
            daq.configure(
                rate_profile=rate, gpio_width_bits=4, source=c.Source.HARDWARE
            )
            for _ in range(2):
                daq.start()
                a, b = daq.read_block(), daq.read_block()
                assert a.first_sample_index == 0 and b.first_sample_index == 4032
                assert b.exact_sample_seconds(-1) == Fraction(8063, spec["hz"])
                daq.stop()
                status = daq.status()
                assert V3Status.from_payload(status.to_payload()) == status
                assert all(getattr(status, k) == v for k, v in spec["clock"].items())
                assert (
                    status.gpio_shifter_overflows == status.gpio_descriptor_errors == 0
                )
        if not flex:
            with pytest.raises(ValueError):
                capture(8, False)


@pytest.mark.parametrize(
    "page,flex", [(6, False), (7, False), *((p, True) for p in range(6, 11))]
)
def test_matched_grade(page, flex):
    key = "flexio4_research" if flex else "gpio4_research"
    flags = ["--gpio8-index", "--gpio4-packed", "--carrier", "bare"]
    if flex:
        flags.append("--flexio4")
    manifest = {
        "target": {"carrier": "bare"},
        "usb_profile": {
            "buffer_profile": "frame-tail",
            "experimental_rate_pages": enabled_rate_pages(True, flex),
            key: V3_CONTRACT[key],
            "research_flags": flags,
        },
    }
    spec = capture(page, flex)
    cell = dict(DEFAULT_CELL, width=4, rate_profile=page, gpio_rate_hz=spec["hz"])
    settings = settings_for(cell, manifest)
    assert settings.stream_mask == 2 and settings.aux_bank_mode == 0
    case = dict(
        plan()[0],
        experiment="flexio4",
        cell=cell,
        capture=spec,
        build_flags=flags,
        settings_hex=settings.to_bytes().hex(),
    )
    summary = fixture(case, "test")
    result = grade(case, summary)
    assert result["fixture_check"] == "PASS" and not result["rankable"]
    assert result["metrics"]["raw_dma_MB_s"] == pytest.approx(
        spec["hz"] * (0.5 if flex else 4) / 1e6
    )
    raw = summary["evidence"][0]["raw"]
    for key in (*spec["clock"], "gpio_shifter_overflows", "gpio_descriptor_errors"):
        raw["final_status"][key] += 1
        assert grade(case, summary)["fixture_check"] == "FAIL"
        raw["final_status"][key] -= 1
    raw["gpio4_profile"]["backend"] = "wrong"
    assert grade(case, summary)["fixture_check"] == "FAIL"


def test_existing_root():
    spec = capture(6, True)
    for root, cmp, valid in [
        (80_000_000, 0xF04, True),
        (80_000_001, 0xF04, False),
        (144_000_000, 0xF08, False),
        (112_000_000, 0xF06, False),
    ]:
        assert (
            valid_clock(
                dict(
                    spec["clock"], gpio_capture_root_hz=root, gpio_capture_compare=cmp
                ),
                spec,
            )
            == valid
        )


def test_independent_dma_words_and_every_tail(tmp_path):
    import struct
    import subprocess

    from thingdone_daq.models_v3 import V3Settings
    from thingdone_daq.protocol_v3 import V3FrameParser, decode_v3_block

    from firmware.tools.stream131_gpio4 import compile_probe

    # Literal SHIFTBUF, PSR and wire references. Two asymmetric walks followed
    # by every nibble value, including isolated D11 and D12 transitions.
    logical = bytes([1, 2, 4, 8, 0, 15, 5, 10, 12, 3, 7, 11, 13, 14, 6, 9]) * 252
    lanes = bytes([1, 4, 2, 8, 0, 15, 3, 12, 10, 5, 7, 13, 11, 14, 6, 9])
    raw_psr = b"".join(struct.pack("<I", 0xFFFFFFF0 | x) for x in lanes) * 252
    shiftbuf = struct.pack("<II", 0xC3F08241, 0x96EBD75A) * 252
    counts = [4032, 4032, *range(1, 4032)]
    settings = V3Settings.from_bytes(
        bytes.fromhex("020101030107000400000c0040420f00001bb700")
    )
    wires = []
    for flex in (False, True):
        exe = tmp_path / str(flex)
        compile_probe(exe, flexio4=flex)
        raw = bytearray(settings.to_bytes())
        for n in counts:
            raw.extend(struct.pack("<H", n))
            if not flex:
                raw.extend(raw_psr[: 4 * n])
                continue
            words, tail = divmod(n, 8)
            raw.extend(shiftbuf[: 4 * words])
            if tail:
                # Poison every unused nibble in the partial shift register.
                word = struct.unpack_from("<I", shiftbuf, 4 * words)[0]
                pad = 4 * (8 - tail)
                raw.extend(
                    struct.pack("<I", ((word << pad) & 0xFFFFFFFF) | ((1 << pad) - 1))
                )
        result = subprocess.run(
            [exe, "words"], input=raw, capture_output=True, check=True
        )
        wires.append(result.stdout)
    assert wires[0] == wires[1]
    parser = V3FrameParser()
    index = seq = 0
    for i in range(0, len(wires[0]), 8191):
        for frame in parser.feed(wires[0][i : i + 8191]):
            block = decode_v3_block(frame, settings)
            n = counts[seq]
            assert block.sequence == seq and block.payload == logical[:n]
            assert block.first_time_seconds == Fraction(index, 12000000)
            assert block.exact_sample_seconds(-1) == Fraction(index + n - 1, 12000000)
            assert block.wire_bytes == 60 + (n + 1) // 2
            if n % 2:
                assert frame.payload[-1] < 16
            index += n
            seq += 1
    assert seq == len(counts)
    assert not parser.counters.corruption_events and not parser.counters.buffered_bytes


def test_report_requires_matching_images_and_replay(tmp_path):
    from firmware.tests.rig_native_usb_benchmark import case_settings
    from firmware.tools.stream131_cases import attempt_dir, fingerprint, write_once
    from firmware.tools.stream131_flexio4 import pairs, validate_campaign
    from firmware.tools.stream131_grade import save_grade
    from firmware.tools.stream131_report import collect, markdown

    template = plan()[0]
    template.pop("case_id")
    revision = template["branch_sha"]
    replay = pairs(revision)
    write_once(tmp_path / "flexio4-pairs.json", replay)
    cell = dict(DEFAULT_CELL, width=4, rate_profile=6, gpio_rate_hz=8000000)
    for flex in (False, True):
        case = dict(
            template,
            experiment="flexio4",
            cell=cell,
            settings_hex=case_settings(cell).to_bytes().hex(),
            capture=capture(6, flex),
            build=dict(
                template["build"],
                git_commit=revision,
                manifest_sha256=str(int(flex)) * 64,
            ),
            build_flags=["--gpio4-packed"] + (["--flexio4"] if flex else []),
            memory={
                "ram1": {"free_for_locals_bytes": 32800},
                "ram2": {"free_for_heap_bytes": 4128},
            },
            irq_bytes=236,
        )
        case["case_id"] = fingerprint(case)
        path = attempt_dir(tmp_path, case)
        summary = fixture(case, "no authorized board assignment")
        write_once(path / "fixture.json", summary)
        save_grade(path, case, summary)
    report = collect(tmp_path, "flexio4")
    assert report["recommendation"] == "defer"
    assert report["delivery_lower_bound_hz"] == {"GPIO2": None, "FlexIO2": None}
    rendered = markdown(report)
    for expected in ("[[gpio4]]", "[[gpio8]]", "87.5%", "UNVERIFIED", "0x0F05"):
        assert expected in rendered
    rows = report["attempts"]
    for key, value in (
        ("branch_sha", "bad"),
        ("transfer_bytes", 512),
        ("settings_hex", ""),
        ("capture", {}),
    ):
        changed = dict(rows[0], case=dict(rows[0]["case"], **{key: value}))
        with pytest.raises(ValueError):
            validate_campaign([changed, rows[1]], replay)
    with pytest.raises(ValueError):
        validate_campaign(rows[:1], replay)
    replay["rows"][0]["wire_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="replay mismatch"):
        validate_campaign(rows, replay)


@pytest.mark.parametrize("flex", [False, True])
def test_interrupted_flexio4_report(tmp_path, flex):
    from firmware.tests.rig_native_usb_benchmark import case_settings
    from firmware.tools.stream131_cases import attempt_dir, fingerprint, write_once
    from firmware.tools.stream131_flexio4 import pairs
    from firmware.tools.stream131_report import collect, markdown

    case = plan()[0]
    case.pop("case_id")
    cell = dict(DEFAULT_CELL, width=4)
    case.update(
        experiment="flexio4",
        cell=cell,
        settings_hex=case_settings(cell).to_bytes().hex(),
        capture=capture(6, flex),
        build=dict(case["build"], git_commit=case["branch_sha"]),
        build_flags=["--gpio4-packed"] + (["--flexio4"] if flex else []),
        memory={
            "ram1": {"free_for_locals_bytes": 32800},
            "ram2": {"free_for_heap_bytes": 4128},
        },
        irq_bytes=236,
    )
    case["case_id"] = fingerprint(case)
    path = attempt_dir(tmp_path, case)
    (path / "job").mkdir()
    write_once(path / "job/submission.json", {"agent_name": "held-capture"})
    for paired in (False, True):
        if paired:
            write_once(tmp_path / "flexio4-pairs.json", pairs(case["branch_sha"]))
        report = collect(tmp_path, "flexio4")
        assert (
            report["recommendation"] == "defer"
            and not report["attempts"][0]["rankable"]
        )
        assert report["delivery_lower_bound_hz"] == {"GPIO2": None, "FlexIO2": None}
        md = markdown(report)
        assert "held-capture" in md and "Missing completed evidence" in md
        assert ("replay is unavailable" in md) != paired
        assert "Incomplete campaign" in md
    write_once(path / "grade.json", {})
    with pytest.raises(ValueError, match="graded evidence removed"):
        collect(tmp_path, "flexio4")
