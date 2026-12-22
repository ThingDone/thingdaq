"""Render the GPIO8 trial with portable measurements separate from rig grades."""

from firmware.tools.stream131_cases import (
    FLAGS,
    case_settings,
    load_json_object,
    sha256_file,
)
from firmware.tools.stream131_rle import PATTERNS, validate_matrix


def attach(report, working, *, allow_partial=False):
    """Collect partial schedules, but require complete arms on revalidation."""
    cases = [r["case"] for r in report["attempts"]]
    first = cases[0]
    path = working / "rle-matrix.json"
    interrupted = any(r["kind"] == "incomplete" for r in report["attempts"])
    arms = set()
    for case in cases:
        cell = case["cell"]
        if (
            any(
                case[name] != first[name]
                for name in (
                    "build",
                    "branch_sha",
                    "board",
                    "cpus",
                    "in_transfers",
                    "transfer_bytes",
                    "read_size",
                    "stimulus",
                    "build_flags",
                )
            )
            or case["warmup"] != 5
            or case["build_flags"] != [*FLAGS, "--gpio8-index", "--gpio8-rle"]
            or case_settings(cell).to_bytes().hex() != case["settings_hex"]
            or cell["streams"] != "gpio"
            or cell["width"] != 8
            or case["build"]["git_commit"] != first["branch_sha"]
        ):
            raise ValueError("unmatched RLE cases")
        arms.add(
            (cell["gpio_rate_hz"], cell["codecs"], case["duration"], case["repetition"])
        )
    planned = {
        (hz, policy, d, r)
        for hz in (8000000, 12000000)
        for policy in ("raw", "compressed")
        for d, r in ((10, 1), (60, 1), (60, 2), (600, 1))
    }
    if arms - planned or (arms != planned and not allow_partial):
        raise ValueError("missing RLE case")
    partial = interrupted or arms != planned
    # A partial campaign can predate the portable sweep. A supplied matrix
    # still has to match its revision and pass every independent check.
    matrix = None if partial and not path.exists() else load_json_object(path)
    groups = {} if matrix is None else validate_matrix(matrix, first["branch_sha"])
    summary = []
    for recovery, points in sorted(groups.items()):
        passed = [p for p in points if not p["lost_items"]]
        last = passed[-1] if passed else None
        failed = points[-1] if points[-1]["lost_items"] else None
        summary.append(
            {
                "recovery_us": recovery,
                "longest_clean_us": last["dense_us"] if last else None,
                "first_loss_us": failed["dense_us"] if failed else None,
                "last_clean_cycle": last["cycles"][-1] if last else None,
            }
        )
    report["rle"] = {
        "matrix_sha256": sha256_file(path) if matrix is not None else None,
        "matrix": matrix,
        "burst_summary": summary,
        "sustained_physical_hz": dict.fromkeys(PATTERNS),
        "physical_bound_seconds": None,
    }
    if partial:
        report["rle"]["missing_windows"] = len(planned - arms)
    # Unstimulated delivery cannot qualify an input class.
    if report["recommendation"] == "adopt":
        report["recommendation"] = "defer"
    report["commands"][:0] = [
        "python -m firmware.tools.stream131 build --gpio8-index --gpio8-rle",
        'python -m firmware.tools.stream131 rle-matrix --output "$WORKING/rle-matrix.json"',
    ]


def details(report):
    result = report["rle"]
    matrix = result["matrix"]
    lines = []
    if "missing_windows" in result:
        lines.extend(
            [
                f"Incomplete campaign. {result['missing_windows']} planned windows have no attempt. Physical delivery remains UNVERIFIED.",
                "",
            ]
        )
    if matrix is None:
        return lines + ["The portable RLE matrix is unavailable.", ""]
    bursts = matrix["bursts"]
    image = report["attempts"][0]["case"]["build"]
    lines += [
        "## GPIO8 delivery and compression",
        "",
        "Keep RAW as the default. RLE_AUTO reduces wire traffic for long runs. Dense signals still pay for selection and need full RAW bandwidth. Require independent stimulation, measured USB service and loss-free soaks before raising a supported clock.",
        "",
        "**Physical sustained rates and burst tolerance are UNVERIFIED.** The portable C++ pipeline ran synthetic data at virtual 8 and 12 MS/s. Both clocks produced the same byte counts. Neither clock is a measured throughput result.",
        "",
        f"Tested revision `{matrix['revision']}`, build `{image['build_id']}`, HEX SHA-256 `{image['hex_sha256']}`. GPIO8 on D6–D13, 600 MHz CPU, ADC off with RAW policy, auxiliary off, Adler-32. Stock page 6 stays RAW-only.",
        "",
        "Each arm sent three 4,032-byte pages and a 37-byte tail. The independent decoder verified Adler-32, sequence, position, canonical runs and every sample. The SDK checked each frame against the same source and exact time base. Page 6 advances by one 8 MHz tick per sample. Page 7 carries a 12 MHz sample index.",
        "",
        "Each run costs three bytes. A mean run of three samples ties RAW and falls back. Compression requires a mean above three within a frame. Both formats add 60 bytes per frame. Worst-case full frames require 8.119 and 12.179 MB/s at the two clocks.",
        "",
        "| Input | Changes / adjacent pairs | RAW bytes | AUTO bytes | AUTO RLE / RAW frames | Physical MS/s |",
        "|---|---:|---:|---:|---:|---|",
    ]
    for name in PATTERNS:
        rows = [r for r in matrix["rows"] if r["pattern"] == name]
        raw, auto = ([r for r in rows if r["policy"] == p] for p in ("RAW", "RLE_AUTO"))
        a = auto[0]
        lines.append(
            f"| {name} | {a['transition_density']:.4%} | {raw[0]['wire_bytes']:,} | {a['wire_bytes']:,} | {a['rle_frames']} / {a['raw_frames']} | UNVERIFIED |"
        )
    lines += [
        "",
        "Long runs span 1,024 samples. Sparse pulses occupy one sample every 997. The last-edge pattern changes on each frame’s final sample. Noise uses seed 1221 plus the frame start index. The JSON retains host timing, CPU load, peak queue depth and hashes. Host timings include no target cycle estimates. [[rle-encoder-optimization]] measured GPIO16 separately.",
        "",
        "## Simulated USB bursts at 12 MS/s",
        "",
        f"The portable queue drained continuously at an assumed {bursts['assumed_service_Bps'] / 1e6:g} MB/s. Each point repeated three alternating-byte bursts on a constant background. The acquisition clock stayed at 12 MS/s through recovery. Durations below describe only the dense input. Each transfer kept its front page until the last byte.",
        "",
        "| Recovery ms | Longest loss-free burst ms | First loss ms | Third-cycle pages before / dense end / after | Drain ms |",
        "|---:|---:|---:|---:|---:|",
    ]

    def ms(value):
        return f"{value / 1000:.3f}" if value is not None else "—"

    for row in result["burst_summary"]:
        cycle = row["last_clean_cycle"]
        pages = (
            f"{cycle['before_pages']} / {cycle['dense_end_pages']} / {cycle['after_pages']}"
            if cycle
            else "—"
        )
        drain = ms(cycle["drain_us"]) if cycle else "—"
        lines.append(
            f"| {ms(row['recovery_us'])} | {ms(row['longest_clean_us'])} | {ms(row['first_loss_us'])} | {pages} | {drain} |"
        )
    lines += [
        "",
        "Queue and drain values refer to the longest passing point. A dash means the backlog persisted through recovery. Three clean cycles with a growing queue cannot establish sustained delivery. Drain is sampled every 336 µs.",
        "",
        f"The byte-only projection from an empty queue is {bursts['projected_seconds'] * 1000:.3f} ms. It divides {bursts['usable_wire_bytes']:,} wire bytes (200 pages less one scratch and one in flight) by the assumed {1e-6 * (bursts['dense_Bps'] - bursts['assumed_service_Bps']):.3f} MB/s deficit. Loss occurred sooner. Even a 63-byte background frame needs a page while waiting behind RAW data, and a short recovery carries backlog into the next cycle. The physical bound is unknown.",
        "",
        "The overflow sweep was isolated from graded windows. A fresh virtual 12 MS/s RAW run passed afterward. The [[gpio8]] control supplies the clock constraints.",
        "",
        f"Offline matrix SHA-256 `{result['matrix_sha256']}`.",
        "",
        "## Native USB windows",
        "",
    ]
    return lines
