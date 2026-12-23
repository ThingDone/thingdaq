"""Offline routing and round-trip checks. No Maestro sends, launches or rig calls."""

import argparse
import json
import subprocess
from pathlib import Path
from threading import Barrier

import project
import pytest
import review_loop as loop
import yaml


@pytest.fixture
def agents(tmp_path, monkeypatch):
    monkeypatch.setattr(project, "CUE", tmp_path / "cue.yaml")
    monkeypatch.setattr(project, "PLAYBOOKS", tmp_path)
    monkeypatch.setattr(loop, "PLAYBOOKS", tmp_path)
    monkeypatch.setattr(loop, "STATE_DIR", tmp_path / "Working/review-loop")
    monkeypatch.setattr(loop, "LAUNCH_CHECK_S", 0)
    roster = {
        key: {
            "id": key,
            "name": name,
            "cwd": str(project.ROOT),
            "autoRunFolderPath": str(tmp_path),
        }
        for key, name in (
            ("parent", "teensy_daq"),
            ("claude", "teensy_review_fable"),
            ("codex", "teensy_review_astra"),
            ("source", "experiment/gpio"),
        )
    }
    roster["source"].update(
        cwd=str(tmp_path / "checkout"), autoRunFolderPath=str(tmp_path / "nested")
    )
    monkeypatch.setattr(loop, "project_agents", lambda: roster)
    return roster


def test_roster_preserves_ids_ui_edits_and_nested_checkouts(
    agents, monkeypatch, tmp_path
):
    checkout = Path(agents["source"]["cwd"])
    checkout.mkdir()
    (checkout / ".git").touch()
    extra = dict(
        agents["source"], id="second", name="shared", cwd=str(checkout / "subdir")
    )
    outsider = dict(extra, id="foreign", cwd=str(tmp_path / "sibling"))
    (tmp_path / "sibling/.git").mkdir(parents=True)
    rows = [*agents.values(), extra, outsider]
    monkeypatch.setattr(
        project, "cli", lambda *_: subprocess.CompletedProcess([], 0, json.dumps(rows))
    )
    monkeypatch.setattr(
        project, "git", lambda *_: f"worktree {project.ROOT}\0worktree {checkout}\0"
    )
    roster = project.project_agents()
    assert set(roster) == {*agents, "second"}
    assert roster["second"]["cwd"] == str(checkout)
    project.sync(agents, install=True)
    cue = project.CUE
    cue.write_text(
        cue.read_text().replace("enabled: true", "enabled: false", 1) + "# user note\n"
    )
    project.sync(roster)
    before = cue.stat().st_ino
    project.sync(roster)
    assert cue.stat().st_ino == before
    assert "# user note" in cue.read_text()
    sub = yaml.safe_load(cue.read_text())["subscriptions"][0]
    assert sub["event"] == "autorun.completed" and not sub["enabled"]
    assert dict(zip(sub["source_session_ids"], sub["source_session"], strict=True)) == {
        key: row["name"] for key, row in roster.items()
    }


def event(agent="source", docs="shared/Phase-01.md, shared/Phase-02"):
    return argparse.Namespace(
        agent=agent,
        docs=docs,
        ended="2026-01-01T00:00:00Z",
        status="completed",
        duration_ms=1000,
        done=2,
        total=2,
    )


@pytest.mark.parametrize("result", ["clean", "issues", "missing"])
def test_review_and_return_to_source(agents, monkeypatch, result):
    launches = []
    reviews = Barrier(2, timeout=5)
    heads = iter(["base", "head", "one", "two", "three"])
    monkeypatch.setattr(loop, "commit_before", lambda *_: next(heads))
    monkeypatch.setattr(loop, "git", lambda *_: "head")
    launch_states = iter([False, True] * 3)
    monkeypatch.setattr(loop, "running", lambda _: next(launch_states))

    def fake_cli(*args):
        if args[0] == "auto-run":
            assert args[2:] == ("--launch", "--agent", "source")
            launches.append(Path(args[1]))
        else:
            assert args[0] in ("notify", "refresh-auto-run")
        return subprocess.CompletedProcess(args, 0)

    def fake_send(agent, prompt):
        assert agents["source"]["cwd"] in prompt
        assert "shared/Phase-01.md" in prompt and "shared/Phase-02.md" in prompt
        (state_path,) = loop.STATE_DIR.glob("*/state.json")
        state = loop.load(state_path.parent.name)
        folder = loop.round_dir(state, len(state["rounds"]) - 1)
        if "type: review-plan" in prompt:
            assert agent == "claude"
            (folder / "plan.md").write_text("---\nplan: fix\n---\n")
            target = Path(state["rounds"][-1]["fix_folder"])
            assert target.parent == Path(agents["source"]["autoRunFolderPath"])
            (target / "Phase-01-Fix.md").write_text("# Fix\n- [ ] Fix and validate\n")
        else:
            reviews.wait()
            reviewer = {"claude": "fable", "codex": "astra"}[agent]
            assert f"reviewer: {reviewer}" in prompt
            verdict = result if reviewer == "astra" else "clean"
            if verdict != "missing":
                (folder / f"{reviewer}.md").write_text(
                    f"---\nverdict: {verdict}\n---\n"
                )

    monkeypatch.setattr(loop, "cli", fake_cli)
    monkeypatch.setattr(loop, "send", fake_send)
    loop.finished(event(), agents)
    (path,) = loop.STATE_DIR.glob("*/state.json")
    key = path.parent.name
    if result == "issues":
        for number in range(1, 4):
            assert len(launches) == number
            doc = launches[-1]
            mark = loop.front_matter(doc)
            assert mark["review_loop"] == key and int(mark["fix_round"]) == number
            args = event(
                docs=str(doc.relative_to(agents["source"]["autoRunFolderPath"]))
            )
            if number == 1:
                args.status = "stopped"
                loop.finished(args, agents)
                assert loop.load(key)["status"] == "paused"
                args.status = "completed"
            loop.finished(args, agents)
            loop.finished(
                args, agents
            )  # Duplicate completion must not launch another fix.
        assert len(set(launches)) == len(launches) == 3
        assert loop.load(key)["status"] == "gave up"
    else:
        assert not launches
        assert loop.load(key)["status"] == ("done" if result == "clean" else "stalled")


def test_no_review_for_outsider_or_incomplete_run(agents):
    loop.finished(event("foreign"), agents)
    args = event()
    for args.status in ("failed", "stopped"):
        loop.finished(args, agents)
    assert not loop.STATE_DIR.exists()


def test_do_not_launch_on_shared_busy_or_switched_checkout(agents, monkeypatch):
    source = agents["source"]
    agents["another"] = dict(source, id="another", name="also here")
    monkeypatch.setattr(loop, "commit_before", lambda *_: "head")
    monkeypatch.setattr(loop, "git", lambda *_: "experiment")
    state = loop.new_loop(event(), [], source, 1.0)
    monkeypatch.setattr(loop, "running", lambda key: key == "another")
    assert "also here" in loop.launch(state, 0, [])
    monkeypatch.setattr(loop, "running", lambda _: False)
    monkeypatch.setattr(loop, "git", lambda *_: "another-branch")
    assert "switched branches" in loop.launch(state, 0, [])
