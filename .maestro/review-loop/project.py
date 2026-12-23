"""Discover local Maestro sessions by Git checkout, independent of group or agent name."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
PLAYBOOKS = Path(
    os.environ.get("REVIEW_LOOP_PLAYBOOKS", HERE.parent / "playbooks")
).resolve()
MAESTRO = ROOT.parent / "Maestro"
CLI = Path(os.environ.get("REVIEW_LOOP_CLI", MAESTRO / "dist/cli/maestro-cli.js"))
CUE = HERE.parent / "cue.yaml"
OWNER = "teensy_daq"
SUBSCRIPTION = "teensy-review-loop"


def cli(*args: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["node", CLI, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def git(cwd: str | Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", cwd, *args], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def project_agents() -> dict[str, dict]:
    """Keep every ID, even when several agents share a checkout."""
    roots = {
        Path(field.removeprefix("worktree ")).resolve()
        for field in git(ROOT, "worktree", "list", "--porcelain", "-z").split("\0")
        if field.startswith("worktree ")
    }
    result = cli("list", "agents", "--json")
    result.check_returncode()
    members = {}
    for row in json.loads(result.stdout):
        if not row.get("cwd") or (row.get("sessionSshRemoteConfig") or {}).get(
            "enabled"
        ):
            continue
        cwd = Path(row["cwd"]).resolve()
        # An agent may be in a subdirectory. Stop at nested repositories.
        root = next((p for p in (cwd, *cwd.parents) if (p / ".git").exists()), None)
        if root in roots:
            members[row["id"]] = {**row, "cwd": str(root)}
    return members


def named(agents: dict[str, dict], name: str) -> dict:
    matches = [a for a in agents.values() if a["name"] == name]
    if len(matches) != 1:
        raise ValueError(
            f"Expected one {name} agent in this repository, found {len(matches)}"
        )
    return matches[0]


def reviewers(agents: dict[str, dict]) -> dict[str, str]:
    result = {}
    for role in ("fable", "astra"):
        row = named(agents, f"teensy_review_{role}")
        if Path(row["autoRunFolderPath"]).resolve() != PLAYBOOKS:
            raise ValueError(
                f"{row['name']} needs the shared Auto Run folder {PLAYBOOKS}"
            )
        result[role] = row["id"]
    return result


def sync(agents: dict[str, dict], install: bool = False) -> None:
    """Refresh only this subscription's two source lists. Leave UI edits intact."""
    import yaml

    original = CUE.read_text() if CUE.exists() else ""
    text = original
    if install:
        if yaml.safe_load(original) not in (None, {"subscriptions": []}):
            raise ValueError(
                "Cue already configured. Use sync to refresh an existing review loop."
            )
        owner = named(agents, OWNER)
        if Path(owner["cwd"]) != ROOT:
            raise ValueError("Install from the primary checkout")
        reviewers(agents)
        text = (HERE / "cue.yaml.in").read_text().replace("OWNER_ID", owner["id"])

    # Use YAML node offsets so comments, other subscriptions and disabled flags survive.
    subscriptions = {k.value: v for k, v in yaml.compose(text).value}["subscriptions"]
    (fields,) = [
        {k.value: v for k, v in node.value}
        for node in subscriptions.value
        if any(k.value == "name" and v.value == SUBSCRIPTION for k, v in node.value)
    ]
    if fields["agent_id"].value not in agents:
        raise ValueError("The Cue owner is missing from the project roster")
    rows = sorted(agents.values(), key=lambda row: (row["name"], row["id"]))
    updates = []
    for key, field in (("source_session", "name"), ("source_session_ids", "id")):
        node = fields[key]
        values = [row[field] for row in rows]
        if (
            not isinstance(node, yaml.SequenceNode)
            or [item.value for item in node.value] != values
        ):
            start = node.start_mark.index
            end = len(text[: node.end_mark.index].rstrip())
            # A flow list stays valid whether the UI wrote a block or a scalar.
            updates.append(
                (
                    start,
                    end,
                    "[\n      " + ",\n      ".join(map(json.dumps, values)) + "\n    ]",
                )
            )
    for start, end, value in sorted(updates, reverse=True):
        text = text[:start] + value + text[end:]
    if text != original:
        yaml.safe_load(text)
        if CUE.exists() and CUE.read_text() != original:
            raise ValueError("Cue changed during roster update, retry sync")
        tmp = CUE.with_suffix(".yaml.tmp")
        tmp.write_text(text)
        tmp.replace(CUE)
    print(
        f"{SUBSCRIPTION}: {len(rows)} agents in {len({a['cwd'] for a in rows})} checkouts"
    )
