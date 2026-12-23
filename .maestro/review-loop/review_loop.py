#!/usr/bin/env python3
"""Review loop for teensy_daq Auto Runs. Adapted from pcb_tester_gen.

Auto Run ends -> teensy_review_fable and teensy_review_astra review it in parallel -> if either
finds something, teensy_review_fable writes fix playbooks -> they launch on the agent that
did the original work -> that run ends and fires this again. After MAX_FIX_ROUNDS fix
runs the loop stops and raises a toast.

Document names are relative to the working agent's Auto Run folder, which is read from
Maestro on every call, and fix playbooks are written inside that folder (Maestro refuses
to launch a document outside it). The reviewers' own Auto Run folder must be
.maestro/playbooks, or they may not write reports and fix playbooks here.

  review_loop.py install            configure an empty .maestro/cue.yaml (uses PyYAML)
  review_loop.py sync               refresh sources after changing the Maestro roster
  review_loop.py finished --agent ID --docs "a, b" [--status S --ended ISO --duration-ms N]
  review_loop.py resume LOOP_ID     redo whatever the current round still lacks
  review_loop.py status             list loops

State and reports: .maestro/playbooks/Working/review-loop/<loop-id>/
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from project import OWNER, PLAYBOOKS, cli, git, project_agents, reviewers, sync
from prompts import MAX_FIX_ROUNDS, plan_prompt, review_prompt

SEND_TIMEOUT_S = 6 * 3600 + 300  # maestro-cli send gives up after 6 h itself
STATE_DIR = PLAYBOOKS / "Working" / "review-loop"
LAUNCH_CHECK_S = float(os.environ.get("REVIEW_LOOP_LAUNCH_CHECK_S", "20"))


def log(text: str) -> None:
    print(text, flush=True)


def toast(title: str, message: str, color: str, report: Path | None = None) -> None:
    log(f"{title}: {message}")
    args = ["notify", "toast", title, message, "--color", color, "--agent", OWNER]
    args += ["--source-agent", "review loop"]
    args += ["--timeout", "60"] if color == "green" else ["--dismissible"]
    if report and report.exists():
        args += ["--open-file", str(report)]
    done = cli(*args)
    if done.returncode:
        log(f"toast failed: {(done.stderr or done.stdout).strip()}")


def front_matter(path: Path) -> dict[str, str]:
    """Flat `key: value` front matter; nested YAML is ignored on purpose."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    match = re.match(r"---\n(.*?)\n---\n", text, re.DOTALL)
    if not match:
        return {}
    pairs = (
        line.split(":", 1) for line in match[1].splitlines() if re.match(r"\w+:", line)
    )
    return {key.strip(): value.strip().strip("\"'") for key, value in pairs}


def save(state: dict) -> None:
    path = STATE_DIR / state["loop"] / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def load(loop: str) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", loop):
        raise ValueError("Invalid loop ID")
    return json.loads((STATE_DIR / loop / "state.json").read_text(encoding="utf-8"))


def stop(
    state: dict, status: str, message: str, color: str, report: Path | None = None
) -> None:
    state["status"] = status
    save(state)
    toast(
        f"Review loop {status}",
        f"{state['agent_name']} / {state['slug']}: {message}",
        color,
        report,
    )


# --- the run that just ended -------------------------------------------------------------


def auto_run_folder(agent: dict) -> Path:
    """Some worktrees use a subdirectory of the shared playbooks folder."""
    folder = Path(agent["autoRunFolderPath"]).resolve()
    if not folder.is_relative_to(PLAYBOOKS):
        raise ValueError(f"{agent['name']} needs an Auto Run folder under {PLAYBOOKS}")
    return folder


def commit_before(cwd: str, when: float) -> str:
    return (
        git(cwd, "rev-list", "-1", f"--before={int(when)} +0000", "HEAD")
        or git(cwd, "rev-list", "--max-parents=0", "HEAD").splitlines()[0]
    )


def new_loop(
    args: argparse.Namespace, docs: list[str], agent: dict, ended: float
) -> dict:
    name, cwd = agent["name"], agent["cwd"]
    folder = auto_run_folder(agent)
    # A document directly in the Auto Run folder is named after that folder.
    source = (
        "goal-run"
        if not docs
        else docs[0].split("/")[0]
        if "/" in docs[0]
        else folder.name
    )
    slug = re.sub(
        r"[^A-Za-z0-9]+", "-", re.sub(r"^\d{4}-\d\d-\d\d-", "", source)
    ).strip("-")[:60]
    stamp = dt.datetime.fromtimestamp(ended, tz=dt.timezone.utc).strftime(
        "%Y-%m-%d-%H%M%S%fZ"
    )
    # Branch-style names contain slashes. Two agents can run the same playbook together.
    safe_name = re.sub(r"[^A-Za-z0-9_-]+", "-", name)[:48]
    return {
        "loop": f"{stamp}-{safe_name}-{args.agent[:8]}-{slug}",
        "slug": slug,
        "agent": args.agent,
        "agent_name": name,
        "cwd": cwd,
        "branch": git(cwd, "branch", "--show-current"),
        "origin_docs": docs,
        "rounds": [
            {
                "docs": docs,
                "folder": str(folder),
                # Start is end minus the reported duration, so base is an estimate here.
                "base": commit_before(cwd, ended - args.duration_ms / 1000),
                "head": commit_before(cwd, ended + 60),
            }
        ],
    }


def finished(args: argparse.Namespace, agents: dict[str, dict]) -> None:
    # Cue can also match a display name shared by an unrelated project.
    if args.agent not in agents:
        log(f"agent {args.agent} is not reviewed")
        return
    docs = [doc.strip() for doc in args.docs.split(", ") if doc.strip()]
    docs = [doc.removesuffix(".md") for doc in docs]
    agent = agents[args.agent]
    folder = auto_run_folder(agent)
    if any(not (folder / f"{doc}.md").resolve().is_relative_to(folder) for doc in docs):
        raise ValueError("Document outside the source Auto Run folder")
    marks = [front_matter(folder / f"{doc}.md") for doc in docs]
    mark = next((m for m in marks if m.get("review_loop")), None)
    state = load(mark["review_loop"]) if mark else None
    if state:
        live = state["status"] in ("fixing", "paused", "stalled")
        current = len(state["rounds"])
        if (
            not live
            or int(mark["fix_round"]) != current
            or state["agent"] != args.agent
            or state["cwd"] != agent["cwd"]
        ):
            log(f"{state['loop']}: ignoring stale or unrelated fix completion")
            return
    if args.status != "completed":
        if state:
            stop(
                state,
                "paused",
                f"fix run ended as '{args.status}', not reviewed",
                "orange",
            )
        log(f"run ended as {args.status}: nothing to review")
        return
    ended = (
        dt.datetime.fromisoformat(args.ended.replace("Z", "+00:00")).timestamp()
        if args.ended
        else time.time()
    )
    if state:
        base = state["rounds"][-1].get("launch_head") or state["rounds"][-1]["head"]
        head = commit_before(state["cwd"], ended + 60)
        state["rounds"].append(
            {"docs": docs, "folder": str(folder), "base": base, "head": head}
        )
    else:
        state = new_loop(args, docs, agent, ended)
        if (STATE_DIR / state["loop"]).exists():
            log(f"{state['loop']} already handled")
            return
    state["rounds"][-1]["tasks"] = f"{args.done}/{args.total}"
    state["status"] = "reviewing"
    save(state)
    advance(state, reviewers(agents))


# --- reviews -----------------------------------------------------------------------------


def round_dir(state: dict, number: int) -> Path:
    return STATE_DIR / state["loop"] / f"round-{number}"


def send(agent: str, prompt: str) -> str | None:
    """One headless turn on `agent`. Returns an error text, or None when it succeeded."""
    try:
        done = cli("send", agent, prompt, timeout=SEND_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return "timed out"
    try:
        reply = json.loads(done.stdout)
    except ValueError:
        return (done.stderr or done.stdout or f"exit {done.returncode}").strip()[:300]
    return None if reply.get("success") else str(reply.get("error"))[:300]


def verdict(report: Path) -> str | None:
    value = front_matter(report).get("verdict")
    return value if value in ("clean", "issues") else None


def review(state: dict, number: int, team: dict[str, str]) -> dict[str, str | None]:
    folder = round_dir(state, number)
    folder.mkdir(parents=True, exist_ok=True)

    dirty = git(state["cwd"], "--no-optional-locks", "status", "--short") or "none"
    earlier = "\n".join(
        f"- {round_dir(state, n)} (reviews and plan.md)" for n in range(number)
    )

    def one(item: tuple[str, str]) -> tuple[str, str | None]:
        reviewer, agent = item
        report = folder / f"{reviewer}.md"
        if verdict(report) is None:
            error = send(
                agent, review_prompt(state, number, reviewer, report, dirty, earlier)
            )
            if error:
                log(f"{reviewer}: {error}")
        return reviewer, verdict(report)

    with ThreadPoolExecutor(len(team)) as pool:
        return dict(pool.map(one, team.items()))


# --- fix playbooks -----------------------------------------------------------------------


def stamp(state: dict, number: int, docs: list[Path]) -> None:
    """Record in each fix document exactly which review and which run caused it."""
    this = state["rounds"][number]
    for doc in docs:
        body = doc.read_text(encoding="utf-8")
        body = re.sub(r"\A---\n.*?\n---\n+", "", body, flags=re.DOTALL)
        reports = round_dir(state, number)
        mark = [
            "---",
            "type: review-fix",
            f"review_loop: {state['loop']}",
            f"fix_round: {number + 1}",
            f"target_agent: {json.dumps(state['agent_name'])}",
            f"caused_by_playbook: {json.dumps(', '.join(this['docs']))}",
            f"origin_playbook: {json.dumps(', '.join(state['origin_docs']))}",
            f"caused_by_commits: {this['base'][:10]}..{this['head'][:10]}",
            f"caused_by_reviews: {reports}",
            "---",
            "",
        ]
        doc.write_text("\n".join(mark) + "\n" + body, encoding="utf-8")


def problem(docs: list[Path]) -> str | None:
    if not docs:
        return "the planner wrote no Phase-*.md documents"
    for doc in docs:
        if doc.is_symlink() or not doc.is_file():
            return f"{doc.name} must be a regular playbook file"
        text = re.sub(
            r"^```.*?^```",
            "",
            doc.read_text(encoding="utf-8"),
            flags=re.DOTALL | re.MULTILINE,
        )
        if not re.search(r"^\s*- \[ \]", text, re.MULTILINE):
            return f"{doc.name} has no open task"
        if re.search(r"<!--\s*maestro:(halt|hitl)", text, re.IGNORECASE):
            return f"{doc.name} has a halt or HITL marker"
    return None


def running(agent: str) -> bool | None:
    try:
        return bool(
            json.loads(cli("auto-run-status", "--agent", agent, "--json").stdout)[
                "running"
            ]
        )
    except (ValueError, KeyError, subprocess.TimeoutExpired):
        return None


def launch(state: dict, number: int, docs: list[Path]) -> str | None:
    agents = project_agents()
    agent = agents.get(state["agent"])
    if not agent or agent["cwd"] != state["cwd"]:
        return "the originating agent or checkout changed"
    if str(auto_run_folder(agent)) != state["rounds"][number]["folder"]:
        return "the originating agent's Auto Run folder changed"
    for member in agents.values():
        if member["cwd"] == state["cwd"] and running(member["id"]) is not False:
            return f"could not confirm {member['name']} is idle in this checkout"
    if git(state["cwd"], "branch", "--show-current") != state["branch"]:
        return "the source checkout switched branches during review"
    state["rounds"][number]["launch_head"] = git(state["cwd"], "rev-parse", "HEAD")
    state["status"] = "fixing"
    save(state)  # before launching: a short run could end before this returns
    done = cli("auto-run", *map(str, docs), "--launch", "--agent", state["agent"])
    if done.returncode:
        return (done.stderr or done.stdout).strip()[:300]
    time.sleep(LAUNCH_CHECK_S)
    if running(state["agent"]) is False and load(state["loop"])["status"] == "fixing":
        return "the launch was accepted but no Auto Run is active"
    return None


# --- one round ---------------------------------------------------------------------------


def advance(state: dict, team: dict[str, str]) -> None:
    """Review the newest round, then fix or stop. Safe to repeat: finished steps are kept."""
    number = len(state["rounds"]) - 1
    folder = round_dir(state, number)
    if state["rounds"][number]["base"] == state["rounds"][number]["head"] and not git(
        state["cwd"], "--no-optional-locks", "status", "--short", "--untracked-files=no"
    ):
        if number:
            text = f"fix round {number} changed nothing, so its findings are still open. Needs you"
            return stop(
                state, "stalled", text, "red", round_dir(state, number - 1) / "plan.md"
            )
        return stop(
            state,
            "done",
            "the run changed no tracked files, nothing to review",
            "green",
        )

    verdicts = review(state, number, team)
    state["rounds"][number]["verdicts"] = verdicts
    save(state)
    missing = [name for name, value in verdicts.items() if value is None]
    worst = next(
        (folder / f"{n}.md" for n, v in verdicts.items() if v == "issues"), None
    )
    hint = f"Resume: python3 .maestro/review-loop/review_loop.py resume {state['loop']}"
    if worst is None:
        if missing:
            text = f"no usable review from {', '.join(missing)}, so this is not a clean pass. {hint}"
            return stop(state, "stalled", text, "red")
        return stop(
            state, "done", f"both reviews clean after {number} fix round(s)", "green"
        )
    if number >= MAX_FIX_ROUNDS:
        text = (
            f"still has issues after {number} fix rounds. Needs you. Reviews: {folder}"
        )
        return stop(state, "gave up", text, "red", worst)

    plan = folder / "plan.md"
    this = state["rounds"][number]
    if "fix_folder" not in this:
        name = f"{state['loop']}-Review-Fix-{number + 1}"
        this["fix_folder"] = str(Path(this["folder"]) / name)
    target = Path(this["fix_folder"])
    state["status"] = "planning"
    save(state)
    error = None
    if "plan" not in front_matter(plan):
        target.mkdir(parents=True, exist_ok=True)
        usable = (path for name in team if verdict(path := folder / f"{name}.md"))
        reports = "\n".join(f"- {path}" for path in usable)
        error = send(team["fable"], plan_prompt(state, number, target, plan, reports))
    decision = front_matter(plan).get("plan")
    if decision == "nothing-to-fix":
        return stop(
            state,
            "done",
            "the planner rejected every finding, see plan.md",
            "orange",
            plan,
        )
    docs = sorted(target.glob("Phase-*.md"))
    error = (error or "no usable plan.md") if decision != "fix" else problem(docs)
    if error:
        return stop(state, "stalled", f"planning failed: {error}. {hint}", "red", plan)
    stamp(state, number, docs)
    cli("refresh-auto-run", "--agent", state["agent"], "--background")
    error = launch(state, number, docs)
    if error:
        return stop(
            state,
            "stalled",
            f"fix playbook not started: {error}. {hint}",
            "red",
            docs[0],
        )
    log(
        f"{state['loop']}: fix round {number + 1} of {MAX_FIX_ROUNDS} started on {state['agent_name']}"
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("finished")
    run.add_argument("--agent", required=True)
    run.add_argument("--docs", default="")
    run.add_argument("--status", default="completed")
    run.add_argument("--ended", default="")
    run.add_argument("--duration-ms", type=float, default=0)
    run.add_argument("--done", default="?")
    run.add_argument("--total", default="?")
    sub.add_parser("resume").add_argument("loop")
    sub.add_parser("status")
    sub.add_parser("install")
    sub.add_parser("sync")
    args = parser.parse_args()
    if args.command == "status":
        for path in sorted(STATE_DIR.glob("*/state.json")):
            state = load(path.parent.name)
            log(
                f"{state['status']:10} fix rounds {len(state['rounds']) - 1}  {state['loop']}"
            )
        return 0
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if args.command in ("install", "sync"):
        with open(STATE_DIR / "roster.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            sync(project_agents(), install=args.command == "install")
        return 0
    with open(STATE_DIR / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            agents = project_agents()
            if args.command == "resume":
                state = load(args.loop)
                if state["cwd"] != agents[state["agent"]]["cwd"]:
                    raise ValueError("Source checkout changed")
                if state["status"] in ("done", "gave up", "fixing"):
                    log(f"{args.loop}: {state['status']}, no pending review to resume")
                    return 1
                if running(state["agent"]) is not False:
                    log(f"{state['agent_name']} is in an Auto Run; resume when it ends")
                    return 1
                advance(state, reviewers(agents))
            else:
                finished(args, agents)
        except Exception as error:
            toast(
                "Review loop crashed", f"{type(error).__name__}: {error}"[:300], "red"
            )
            raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
