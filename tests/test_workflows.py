"""The shell scripts inside the bridge and watchdog workflows, run in simulated time
against a stand-in for the GitHub CLI (tests/workflow_sim). No network.

A link of the bridge must start a forecasting run and its successor, notice when
GitHub accepted a start and then failed the run before it began, and leave only when
a successor is waiting. The watchdog must restart a broken chain and raise the alarm
only for a real outage.
"""

import json
import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SIM = Path(__file__).resolve().parent / "workflow_sim"
T0 = 1797190000  # a second in December 2026
ME = 1000  # run id of the link under test
CYCLE = 1140  # seconds a link waits before it hands over

pytestmark = pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("bash") is None, reason="needs bash and jq"
)


def step_script(workflow: str, index: int) -> str:
    """The `run: |` block of the index-th step that has one, without YAML tooling."""
    lines = (ROOT / ".github" / "workflows" / workflow).read_text().splitlines()
    blocks, current, indent = [], None, 0
    for line in lines:
        if current is None:
            if line.strip() == "run: |":
                current, indent = [], len(line) - len(line.lstrip())
        elif line.strip() and len(line) - len(line.lstrip()) <= indent:
            blocks.append("\n".join(current))
            current = None
            if line.strip() == "run: |":
                current, indent = [], len(line) - len(line.lstrip())
        else:
            current.append(line)
    if current is not None:
        blocks.append("\n".join(current))
    return textwrap.dedent(blocks[index]) + "\n"


def run_entry(run_id, workflow, age, status="completed", conclusion="success"):
    return {"id": run_id, "wf": workflow, "created": T0 - age, "status": status, "conclusion": conclusion,
            "ends": None, "end_conclusion": None}


def simulate(tmp_path, script: str, scenario: dict, runs: list | None = None) -> dict:
    work = tmp_path / "sim"
    work.mkdir(parents=True)
    (work / "script.sh").write_text(script)
    scenario = {"t0": T0, "me": ME, "deadline": "2026-12-29T12:00:00Z", **scenario}
    (work / "scenario.json").write_text(json.dumps(scenario))
    if runs is None:
        runs = [run_entry(ME, "bridge.yaml", CYCLE, "in_progress", None)]
    (work / "state.json").write_text(json.dumps({"next_id": 2000, "runs": runs}))
    (work / "clock").write_text(str(T0))
    env = dict(
        os.environ, SIM_DIR=str(work), REAL_DATE=shutil.which("date"), PATH=f"{SIM}{os.pathsep}{os.environ['PATH']}",
        GITHUB_REPOSITORY="owner/repo", GITHUB_RUN_ID=str(ME), GH_TOKEN="x", OWNER="owner",
    )
    result = subprocess.run(["bash", "-e", str(work / "script.sh")], env=env, capture_output=True, text=True, timeout=300)
    end = int((work / "clock").read_text())
    state = json.loads((work / "state.json").read_text())
    log = (work / "gh.log").read_text() if (work / "gh.log").exists() else ""

    def final_status(run):
        if run["status"] != "completed" and run.get("ends") is not None and end >= run["ends"]:
            return "completed"
        return run["status"]

    started = [r for r in state["runs"] if r["id"] >= 2000]
    forecasts = [r for r in started if r["wf"] == "forecast.yaml"]
    return {
        "exit": result.returncode,
        "out": result.stdout,
        "lived": end - T0,
        "bridge_starts": [r["created"] - T0 for r in started if r["wf"] == "bridge.yaml"],
        "forecast_starts": [r["created"] - T0 for r in forecasts],
        "forecasts_that_ran": [r["created"] - T0 for r in forecasts if r.get("end_conclusion") != "startup_failure"],
        "waiting": [r["id"] for r in started if r["wf"] == "bridge.yaml" and final_status(r) != "completed"],
        "log": log,
    }


def link(tmp_path, **scenario):
    return simulate(tmp_path, step_script("bridge.yaml", 0), scenario)


def watchdog(tmp_path, runs, **scenario):
    return simulate(tmp_path, step_script("watchdog.yaml", 1), scenario, runs)


def test_scripts_are_valid_shell(tmp_path):
    for workflow, index in (("bridge.yaml", 0), ("watchdog.yaml", 0), ("watchdog.yaml", 1)):
        path = tmp_path / f"{workflow}-{index}.sh"
        path.write_text(step_script(workflow, index))
        assert subprocess.run(["bash", "-n", str(path)], capture_output=True).returncode == 0, workflow


# ------------------------------------------------------------------------------ bridge
def test_a_link_starts_one_successor_and_one_forecasting_run_and_leaves_after_19_minutes(tmp_path):
    r = link(tmp_path)
    assert r["exit"] == 0 and "the next link is waiting: this one ends" in r["out"]
    assert len(r["bridge_starts"]) == 1 and len(r["forecast_starts"]) == 1
    assert CYCLE <= r["lived"] <= CYCLE + 60
    assert len(r["waiting"]) == 1


def test_runs_that_fail_at_startup_are_started_again(tmp_path):
    # 2026-12-07: GitHub accepted both starts and failed the runs four minutes later
    r = link(tmp_path, startup_failures=[[0, 300]])
    assert r["exit"] == 0 and len(r["waiting"]) == 1
    assert r["forecasts_that_ran"] and r["forecasts_that_ran"][0] < 720  # a forecasting run within 12 minutes
    assert r["lived"] <= CYCLE + 60


def test_a_link_stays_while_github_cannot_start_runs_and_hands_over_afterwards(tmp_path):
    r = link(tmp_path, startup_failures=[[0, 3600]])
    assert r["exit"] == 0 and len(r["waiting"]) == 1
    assert r["lived"] > 3600  # it did not leave during the outage
    assert 3600 <= r["forecasts_that_ran"][0] <= 3600 + 300  # forecasting resumes within five minutes
    # the successor it left with had been waiting for at least five minutes
    assert r["lived"] - r["bridge_starts"][-1] >= 300


def test_rejected_start_requests_are_repeated(tmp_path):
    r = link(tmp_path, start_requests_rejected=[[0, 1800]])
    assert r["exit"] == 0 and len(r["waiting"]) == 1
    assert 1800 <= r["forecasts_that_ran"][0] <= 1800 + 60


def test_without_run_lists_a_link_keeps_forecasting_and_gives_up_after_eight_cycles(tmp_path):
    r = link(tmp_path, run_lists_unavailable=[[0, 10**9]])
    assert r["exit"] == 1 and "the watchdog restarts the bridge" in r["out"]
    assert len(r["forecasts_that_ran"]) == 8
    gaps = [b - a for a, b in zip(r["forecasts_that_ran"], r["forecasts_that_ran"][1:])]
    assert max(gaps) <= CYCLE + 120
    assert r["lived"] < 175 * 60  # inside the job's time limit of 180 minutes


def test_a_successor_that_disappears_is_replaced_before_the_link_leaves(tmp_path):
    r = link(tmp_path, successor_disappears_at=CYCLE - 15)
    assert r["exit"] == 0 and len(r["waiting"]) == 1
    assert len(r["bridge_starts"]) == 2 and len(r["forecast_starts"]) == 2  # a second cycle
    assert 2 * CYCLE <= r["lived"] <= 2 * CYCLE + 120


def test_the_bridge_ends_at_its_deadline_with_an_alarm(tmp_path):
    r = link(tmp_path, deadline="2026-12-01T00:00:00Z")
    assert r["exit"] == 0 and r["bridge_starts"] == [] and r["forecast_starts"] == []
    assert "issue created: Bot alarm: GitHub's schedule does not start the bot" in r["log"]


def test_the_bridge_ends_when_the_schedule_works(tmp_path):
    r = link(tmp_path, scheduled=3)
    assert r["exit"] == 0 and r["bridge_starts"] == [] and r["forecast_starts"] == []
    assert "issue created" not in r["log"]


def test_an_unreadable_deadline_does_not_stop_the_bridge(tmp_path):
    r = link(tmp_path, deadline=None)
    assert r["exit"] == 0 and len(r["waiting"]) == 1 and len(r["forecast_starts"]) == 1


# ---------------------------------------------------------------------------- watchdog
def test_watchdog_does_nothing_while_everything_runs(tmp_path):
    runs = [run_entry(1, "forecast.yaml", 1150), run_entry(3, "bridge.yaml", 20, "in_progress", None),
            run_entry(4, "bridge.yaml", 5, "pending", None)]
    r = watchdog(tmp_path, runs)
    assert r["exit"] == 0 and r["bridge_starts"] == [] and r["forecast_starts"] == [] and "issue" not in r["log"]


def test_watchdog_restarts_a_broken_chain_and_ignores_runs_that_failed_at_startup(tmp_path):
    runs = [run_entry(1, "forecast.yaml", 2400), run_entry(5, "forecast.yaml", 100, "completed", "startup_failure"),
            run_entry(3, "bridge.yaml", 1250, "completed", "startup_failure")]
    r = watchdog(tmp_path, runs)
    assert "last forecasting run started 240" in r["out"]  # the run that failed at startup does not count
    assert len(r["bridge_starts"]) == 1 and len(r["forecast_starts"]) == 1 and "issue" not in r["log"]


def test_watchdog_raises_the_alarm_after_90_minutes_only_while_live(tmp_path):
    runs = [run_entry(1, "forecast.yaml", 7200), run_entry(2, "bridge.yaml", 7200)]
    live = watchdog(tmp_path / "a", runs)
    assert "issue created: Bot alarm: forecasting workflow is not running" in live["log"]
    assert len(live["bridge_starts"]) == 1 and len(live["forecast_starts"]) == 1
    off = watchdog(tmp_path / "b", runs, config="[run]\nlive = false\n")
    assert "issue created" not in off["log"]


def test_watchdog_closes_the_alarm_when_runs_are_back(tmp_path):
    runs = [run_entry(1, "forecast.yaml", 300), run_entry(3, "bridge.yaml", 20, "in_progress", None)]
    r = watchdog(tmp_path, runs, open_issue="7")
    assert "issue closed: 7" in r["log"]


def test_watchdog_leaves_an_ended_bridge_alone(tmp_path):
    runs = [run_entry(1, "forecast.yaml", 600), run_entry(2, "bridge.yaml", 600)]
    past_deadline = watchdog(tmp_path / "a", runs, deadline="2026-12-01T00:00:00Z")
    assert past_deadline["bridge_starts"] == []
    schedule_works = watchdog(tmp_path / "b", runs, scheduled=3)
    assert schedule_works["bridge_starts"] == []


def test_watchdog_without_run_lists_starts_a_run_but_raises_no_alarm(tmp_path):
    runs = [run_entry(1, "forecast.yaml", 7200), run_entry(2, "bridge.yaml", 7200)]
    r = watchdog(tmp_path, runs, run_lists_unavailable=[[0, 10**9]])
    assert r["exit"] == 0 and len(r["forecast_starts"]) == 1
    assert "issue created" not in r["log"] and "no change to the alarm" in r["out"]
