"""Render the frozen December campaign. Offline observations never set live bounds."""

from firmware.tools.stream131_report import evidence_lines

REPO = "https://github.com/ThingDone/thingdaq"
RELEASE_DOC = "70fa15fb20b4daac4cc34cad915a68d52b507203"
# Source report verdicts are kept separately from next-revision decisions.
DECISIONS = {
    "control": (
        "Retain the v1.3.1 baseline. The earlier Composite run is historical.",
        "Current board and USB service unknown.",
        "Screen 8 MS/s for 10 s through STOP and Serial restore.",
    ),
    "gpio8": (
        "PIT admits 8 and 12 MS/s. The 12 MS/s replay uses sample indices.",
        "Trigger rearm and service margin at 12 MS/s.",
        "After the matched 8 MS/s control, screen 12 MS/s with a clocked counter.",
    ),
    "zero": (
        "The zero trailer accepted an altered byte and saved no wire bytes.",
        "Silent payload corruption.",
        "Keep Adler. Measure checksum cycles on identical full frames before pursuing optimization.",
    ),
    "rle": (
        "Long runs shrink. Dense frames fall back to RAW.",
        "Selection cost and backlog across bursts.",
        "Measure one alternating burst and drain at 12 MS/s after a constant background.",
    ),
    "gpio4": (
        "Packing halves payload while retaining a page and one DMA read per snapshot.",
        "Unpack cost and loss of four lanes.",
        "Compare both widths at 8 MS/s on identical upper bits and record host CPU.",
    ),
    "flexio4": (
        "Eight snapshots per request reduce modeled DMA traffic.",
        "Lane order, missed edges and shared clock contention.",
        "Compare GPIO2 and FlexIO2 at 8 MS/s against one independent four-bit counter.",
    ),
    "static": (
        "Masked updates and release passed in simulation.",
        "Pin levels, write latency and input loss under load.",
        "Trace a walking bit through STOP and release against a no-drive control.",
    ),
    "pattern": (
        "Register replay exercised wrap, STOP and refill faults.",
        "Jitter, START phase, bus contention and reduced buffering.",
        "Trace two 35 µs plays against START with both ADCs and GPIO8 active.",
    ),
}


def navigation(md, commit):
    # Neither document lives at lab_base. Redirect only these two graph references.
    for name, rev, path in (
        ("release-1.3.1", RELEASE_DOC, "results"),
        ("stream131-flexio4-plan", commit, "research"),
    ):
        wiki = f"[[{name}]]"
        md = md.replace(f", '{wiki}'", "").replace(
            wiki, f"[{name}]({REPO}/blob/{rev}/doc/{path}/{name}.md)"
        )
    return md


def observations(reports):
    out = {}
    if "control" in reports:
        out["historical_only"] = reports["control"]["historical_only"]
    if "zero" in reports:
        z = reports["zero"]["zero"]
        out["checksum"] = {
            "corruption": z["corruption"],
            "pairs": len(z["pairs"]),
            "rates": z["rates"],
        }
    if "rle" in reports:
        r = reports["rle"]["rle"]
        matrix = r["matrix"]
        out["codec"] = {
            "assumed_service_Bps": matrix["bursts"]["assumed_service_Bps"],
            "hz": matrix["bursts"]["hz"],
            "bursts": r["burst_summary"],
            "wire_bytes": {
                a["pattern"]: {
                    b["policy"]: b["wire_bytes"]
                    for b in matrix["rows"]
                    if b["source_sha256"] == a["source_sha256"] and b["hz"] == a["hz"]
                }
                for a in matrix["rows"]
                if a["hz"] == matrix["bursts"]["hz"]
            },
        }
    models = []
    for name in ("gpio8", "gpio4", "flexio4"):
        if name not in reports:
            continue
        for a in reports[name]["attempts"]:
            c = a["case"]
            if c["duration"] != 10 or c["repetition"] != 1:
                continue
            cell = c["cell"]
            flex = "--flexio4" in c["build_flags"]
            if (name == "gpio4" and cell["width"] != 4) or (
                name == "flexio4" and not flex
            ):
                continue
            hz = cell["gpio_rate_hz"]
            bits = cell["width"]
            frame = 4032 * bits // 8 + 60
            models.append(
                {
                    "experiment": name,
                    "case_id": a["case_id"],
                    "target_hz": hz,
                    "useful_bits_s": hz * bits,
                    "wire_MB_s": hz * frame / 4032e6,
                    "dma_MB_s": hz
                    * 4
                    / 1e6
                    / c.get("capture", {}).get("samples_per_request", 1),
                }
            )
    out["modeled_full_frames"] = sorted(
        models, key=lambda r: (r["experiment"], r["target_hz"], r["case_id"])
    )
    if "gpio4" in reports:
        out["host_decode_only"] = {
            str(a["width"]): a["decode_snapshots_s"]
            for a in reports["gpio4"]["gpio4"]["rows"]
            if a["hz"] == 8000000
        }
    if "static" in reports:
        out["simulator_latency"] = reports["static"]["static"][
            "simulator_write_latency"
        ]
    if "pattern" in reports:
        p = reports["pattern"]
        out["register_ticks"] = sum(
            a["metrics"]["pattern"]["register_ticks_checked"]
            for a in p["attempts"]
            if a["kind"] != "incomplete"
        )
        out["linked_pages"] = {k: v["pages"] for k, v in p["builds"].items()}
    return out


def decisions(manifest, reports, analysis):
    gaps = {g["experiment"] for g in analysis["missing"]}
    rows = {}
    for name, r in reports.items():
        finding, risk, follow = DECISIONS[name]
        if name in gaps:
            finding = "UNVERIFIED due to missing planned cases."
        decision = (
            "reject"
            if name == "zero" and r[name]["corruption"]["zero"] == "accepted"
            else "defer"
        )
        rows[name] = {
            "branch_recommendation": r["recommendation"],
            "decision": decision,
            "finding": finding,
            "risk": risk,
            "follow_up": follow,
            "attempts": len(r["attempts"]),
            "active_builds": sorted(
                {a["case"]["build"]["build_id"] for a in r["attempts"]}
            ),
            "report_commit": manifest["branches"][name]["report_commit"],
        }
    analysis.update(
        decisions=rows,
        offline=observations(reports),
        created=max((r["created"] for r in reports.values()), default="2026-12-21"),
    )


def markdown(manifest, analysis):
    rows = analysis["decisions"]
    off = analysis["offline"]
    names = [k for k in DECISIONS if k in rows]
    links = [f"[[{n}]]" for n in names]
    lines = [
        "---",
        "type: analysis",
        "title: Stream131 capture limits and output decisions for the next revision",
        f"created: {analysis['created']}",
        "tags: [stream131, teensy, usb, gpio, evidence]",
        f"related: {links}",
        "---",
        "",
        "# Stream131 next-revision decisions",
        "",
        "| Experiment | Branch vote | Decision | Decisive evidence | Open risk | Smallest follow-up |",
        "|---|---|---|---|---|---|",
    ]
    for n in names:
        r = rows[n]
        lines.append(
            f"| [{n}]({n}.md) | {r['branch_recommendation']} | **{r['decision']}** | {r['finding']} | {r['risk']} | {r['follow_up']} |"
        )
    windows = [
        w
        for g in analysis["groups"]
        for rate in g["rates"].values()
        for w in rate["windows"].values()
    ]
    attempts = [a for w in windows for a in w["attempts"]]
    lines += [
        "",
        f"The campaign retained {len(attempts)} distinct attempts. The grader excluded {sum(w['excluded'] for w in windows)} from hardware rankings and recorded {sum(w['failures'] for w in windows)} verified failures.",
    ]
    if attempts and all(a["kind"] == "simulation" for a in attempts):
        lines += [
            "",
            "**Physical delivery is UNVERIFIED.** All attempts used simulated counters. No qualifying 10 s screen, pair of 60 s repeats or 600 s confirmation establishes a rate per pin. No reproducible hardware failure bounds the range. The campaign lacked an authorized fixture. Keep v1.3.1 unchanged.",
        ]
    for gap in analysis["missing"]:
        lines.append(
            f"- {gap['experiment']} {gap.get('case_id', '')} UNVERIFIED ({gap['reason']})"
        )
    interrupted = [a for a in attempts if a["kind"] == "incomplete"]
    if interrupted:
        lines += ["", "## Incomplete attempts"]
        for a in interrupted:
            lines += [
                "",
                f"### {a['attempt']} — UNVERIFIED, excluded from rankings",
                "",
                f"- Missing {', '.join(a['missing'])}",
                *evidence_lines(a),
            ]
    lines += ["", "## Acquisition", ""]
    if "historical_only" in off:
        h = off["historical_only"]
        lines += [
            f"The [earlier Composite run]({REPO}/blob/{RELEASE_DOC}/doc/results/release-1.3.1.md) delivered {h['snapshots']:,} GPIO8 snapshots in {h['seconds']} s (about {h['snapshots'] / h['seconds'] / 1e6:.3f} MS/s per pin). It is outside this comparison. The matched control and candidate both request 8 MS/s. No measured improvement follows from a higher setting.",
            "",
        ]
    lines += [
        "**Full-frame model.** Each 4,032-snapshot frame adds 60 bytes. Rates exclude USB link overhead. Useful bits count all active pins. Host CPU, independent timing and pin fidelity require a live trace.",
        "",
        "| Path | Target MS/s per pin | Useful Mbit/s | Wire MB/s | DMA MB/s | Source case |",
        "|---|---:|---:|---:|---:|---|",
    ]
    for a in off["modeled_full_frames"]:
        n = a["experiment"]
        lines.append(
            f"| {n} | {a['target_hz'] / 1e6:g} | {a['useful_bits_s'] / 1e6:g} | {a['wire_MB_s']:.3f} | {a['dma_MB_s']:g} | [{a['case_id'][:12]}]({n}.json) |"
        )
    if "gpio8" in rows:
        lines += [
            "",
            "GPIO2 samples D6–D13. The 24 MHz PIT divides by three or two. It cannot generate 16 MHz exactly and divide-by-one lacks proven rearm. Page 6 uses ticks, higher pages use sample indices. Neither proves edge timing.",
        ]
    if "host_decode_only" in off:
        d = off["host_decode_only"]
        lines += [
            "",
            f"[Packed GPIO4](gpio4.json) retains D10–D13 (GPIO2 bits 0,2,1,3). The frame falls from 4,092 to 2,076 bytes. At the 8 MS/s setting, host payload decode alone ran at {d['8'] / 1e6:.1f} versus {d['4'] / 1e6:.1f} MS/s for eight versus four pins. Those microbenchmarks exclude USB, packing and application work.",
        ]
    if "flexio4" in rows:
        lines += [
            "",
            "FlexIO2 swaps the middle lanes of D10/D12/D11/D13. SHIFTBUF3 uses DMAMUX 65 and eDMA 2. Only 8 and 12 MS/s have GPIO2 peers. Higher targets depend on an exact shared root. Check D13 loading on the bare board. FlexIO2 host load remains unmeasured.",
        ]
    if "checksum" in off:
        z = off["checksum"]
        c = z["corruption"]
        lines += [
            "",
            "## Integrity and compression",
            "",
            f"[Zero trailer](zero.json) kept four trailer bytes and saved zero wire bytes. Of {z['pairs']} matched pairs, {sum(r['eligible_repeats'] for r in z['rates'])} eligible repeats support a CPU or rate delta. The gain is unknown. At offset {c['wire_offset']}, sample {c['changed_sample']} changed from 0x{c['expected']:02X} to 0x{c['observed']:02X}. Adler {c['adler32']} the frame and zero {c['zero']} it. Sequence and length survived. Reject unchecked delivery for production.",
        ]
    if "codec" in off:
        codec = off["codec"]
        b = codec["wire_bytes"]
        lines += [
            "",
            f"[Synthetic RLE](rle.json) helps when the frame averages more than three samples per run. Constant input fell from {b['constant']['RAW']:,} to {b['constant']['RLE_AUTO']:,} wire bytes. Noise still needed {b['noise']['RLE_AUTO']:,}. Workload-independent streaming must budget for RAW plus selection work.",
            "",
            f"**Burst simulation** at {codec['hz'] / 1e6:g} MS/s assumes {codec['assumed_service_Bps'] / 1e6:g} MB/s service. Three dense bursts alternate with constant recovery. The shortest recovery leaves backlog. Neither sustained physical RLE delivery nor a physical burst limit was measured.",
            "",
            "| Recovery ms | Longest clean ms | First loss ms |",
            "|---:|---:|---:|",
        ]
        for r in codec["bursts"]:
            lines.append(
                f"| {r['recovery_us'] / 1000:.3f} | {r['longest_clean_us'] / 1000:.3f} | {r['first_loss_us'] / 1000:.3f} |"
            )
    if "static" in rows or "pattern" in rows:
        lines += [
            "",
            "## D16–D23 during acquisition",
            "",
            "Both APIs default off. Require a board-bound bare Composite build and a protected or isolated fixture. Exclude buffered Rev C, ambiguous carriers and GPIO16 input. The retained images authorize no drive. Both arms request D6–D13 RAW at 4 MS/s and two 1 MS/s ADCs. Physical input interference, drive, mapping, held levels, release, latency, phase and jitter remain **UNVERIFIED**.",
            "",
        ]
        lines += [
            "| Active build | ITCM B | Locals free B | Heap free B |",
            "|---|---:|---:|---:|",
        ]
        for n in ("static", "pattern"):
            for ident in rows.get(n, {}).get("active_builds", []):
                memory = manifest["branches"][n]["memory_bytes"][ident]
                lines.append(
                    f"| [{n} `{ident}`](inputs.json) | {memory['itcm']:,} | {memory['locals']:,} | {memory['heap']:,} |"
                )
        lines.append("")
    if "static" in rows:
        t = off["simulator_latency"]
        lines += [
            f"[Static](static.json) uses enable, masked write, status and release. Each write toggles GPIO1 once. STOP holds the latch. The host simulator recorded {t['count']} writes with median {t['p50_seconds'] * 1000:.3f} ms and p95 {t['p95_seconds'] * 1000:.3f} ms. Simulated drain succeeded.",
            "",
        ]
    if "pattern" in rows:
        p = off["linked_pages"]
        lines += [
            f"[Preloaded](pattern.json) adds program, upload, arm, progress and clear. PIT1 drives a 1 µs schedule via XBAR, DMAMUX 31 and eDMA 3. Two 1,024-segment slots and three 1,024-word DMA blocks reduce linked packet capacity from {p['ordinary']} to {p['pattern']} pages versus its ordinary build. The fake register observer checked {off['register_ticks']:,} ticks. Verify actual edges and refill margin under USB load.",
            "",
        ]
    lines += [
        "## Reproduction and provenance",
        "",
        "Each branch stands alone. Use its report commit for tooling and the recorded source for firmware (the control uses v1.3.1). Each source already contains its parent. Use the branch-local SDK and the matching build flags and HEX digests in [inputs.json](inputs.json) and the case records. Do not add gains across branches.",
        "",
        "| Branch | Parent | Source | Report | Snapshots |",
        "|---|---|---|---|---|",
    ]
    for n in names:
        pin = manifest["branches"][n]
        refs = " | ".join(
            f"[{pin[k][:10]}]({REPO}/commit/{pin[k]})"
            for k in ("parent", "source", "report_commit")
        )
        lines.append(
            f"| `{pin['branch']}` | {refs} | [[{n}]] · [MD]({n}.md) · [JSON]({n}.json) |"
        )
    lines += [
        "",
        "With the eight branch histories fetched, run from the results root using the SDK environment.",
        "",
        "```bash",
        'PYTHONPATH=daq_api/src:. "$PY" -m firmware.tools.stream131 compare --check',
        "```",
        "",
        "The [comparison data](comparison.json) retains attempt IDs, case hashes, exclusions, separate duration statistics, matched arms and bounds. Null means unverified. Each confirmed rate requires a screen, two independent repeats and a soak with full recovery. Pass `--index` with the private campaign index to regrade the original counters. Snapshot navigation redirects two cross-branch references to pinned documents.",
        "",
    ]
    return "\n".join(lines)
