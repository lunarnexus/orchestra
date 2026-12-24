"""Behavior tests for the tool-info CLI command and --task-label dispatch.

Covers:
- tool-info response shape, required keys, types, and actions.
- delegation_guidance prompt entry reaches dispatch.description.
- --task-label flows through dispatch ack when supplied; absent when omitted.
- Missing delegation_guidance prompt key raises ConfigError.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, cast

import pytest

from orchestra import plugin_interface
from orchestra.config import load_orchestra_config

REPO_ROOT = Path(__file__).resolve().parents[1]
SESSION = "pi:TI1"


def _config_dir(tmp_path: Path, *, prompts_yaml: str | None = None) -> Path:
    d = tmp_path / "config"
    d.mkdir()
    if prompts_yaml is not None:
        (d / "prompts.yaml").write_text(prompts_yaml, encoding="utf-8")
    else:
        shutil.copy(REPO_ROOT / "prompts.yaml", d / "prompts.yaml")
    (d / "config.yaml").write_text(
        f"state_dir: {tmp_path / 'state'}\n"
        f"log_dir: {tmp_path / 'logs'}\n"
        "default_timeout: 300\nsoft_timeout: 240\nturn_limit: 60\n"
        "concurrency:\n  global: 4\n  per_session: 2\n"
        "retention_days: 90\ndefault_mode: 'on'\n",
        encoding="utf-8",
    )
    (d / "harnesses.yaml").write_text(
        'pi:\n  harness: pi\n  command: ["pi"]\n', encoding="utf-8"
    )
    (d / "agent-catalog.yaml").write_text(
        "default_role: builder\nmodel_limits: {}\nroles:\n"
        "  builder:\n    enabled: true\n    harness_config: pi\n"
        '    model: "m1"\n    env: {}\n    skills: []\n'
        "    dispatch_hint: Build.\n    auto_verify: false\n",
        encoding="utf-8",
    )
    (tmp_path / "state").mkdir()
    (tmp_path / "logs").mkdir()
    return d


# ---------------------------------------------------------------------------
# tool-info response shape
# ---------------------------------------------------------------------------


def test_tool_info_returns_valid_json_with_required_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(_config_dir(tmp_path)))
    assert plugin_interface.main(["tool-info"]) == 0
    info: dict[str, Any] = json.loads(capsys.readouterr().out)

    # Top-level keys
    assert set(info.keys()) == {"dispatch", "status", "command", "actions"}

    # dispatch sub-keys
    assert set(info["dispatch"].keys()) == {"label", "description", "params"}
    assert set(info["dispatch"]["params"].keys()) == {
        "goal",
        "additionalContext",
        "role",
        "taskLabel",
    }

    # status sub-keys
    assert set(info["status"].keys()) == {"label", "description", "params"}
    assert set(info["status"]["params"].keys()) == {"action", "limit", "runId", "sessionId"}

    # command sub-keys
    assert set(info["command"].keys()) == {"description", "subcommands"}

    # the public /orch subcommands are centralized in core for native autocomplete
    assert sorted(info["command"]["subcommands"]) == sorted(plugin_interface.ORCH_SUBCOMMANDS)
    assert set(info["command"]["subcommands"]) >= {
        "help",
        "on",
        "off",
        "doctor",
        "status",
        "history",
        "stop",
        "roles",
        "do",
    }

    # actions
    assert isinstance(info["actions"], list)
    # The model-callable management actions plus the user-request-only live view.
    assert sorted(info["actions"]) == ["doctor", "help", "history", "liveview", "roles", "status", "stop"]


def test_tool_info_all_text_fields_non_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(_config_dir(tmp_path)))
    assert plugin_interface.main(["tool-info"]) == 0
    info: dict[str, Any] = json.loads(capsys.readouterr().out)

    text_fields = [
        info["dispatch"]["label"],
        info["dispatch"]["description"],
        info["dispatch"]["params"]["goal"],
        info["dispatch"]["params"]["additionalContext"],
        info["dispatch"]["params"]["role"],
        info["dispatch"]["params"]["taskLabel"],
        info["status"]["label"],
        info["status"]["description"],
        info["status"]["params"]["action"],
        info["status"]["params"]["limit"],
        info["status"]["params"]["runId"],
        info["status"]["params"]["sessionId"],
        info["command"]["description"],
    ]
    for field in text_fields:
        assert isinstance(field, str) and field.strip(), f"empty text field: {field!r}"


def test_tool_info_status_description_requires_explicit_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The orch_status tip gates use to an explicit user request and forbids polling.

    Behavioral contract (not exact wording): the description must communicate
    that the tool is for an explicit user status/history/control/diagnostic/help
    request, that it must not be used to poll or wait on dispatched work, and
    that returns arrive automatically. Assertions use semantic markers so the
    editable default wording may be reworded without breaking the contract.
    """
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(_config_dir(tmp_path)))
    assert plugin_interface.main(["tool-info"]) == 0
    info: dict[str, Any] = json.loads(capsys.readouterr().out)
    desc = info["status"]["description"].lower()
    assert "explicit" in desc, "tip must gate on an explicit user request"
    assert "poll" in desc, "tip must forbid polling dispatched work"
    assert "automatic" in desc, "tip must state returns arrive automatically"


def test_tool_info_liveview_target_guides_to_job_id_not_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Live-view metadata must tell the model to target a subagent by JOB ID.

    Behavioral contract (not exact wording): both the status description and the
    ``sessionId`` parameter must instruct that viewing a subagent uses the
    Orchestra job id from the acknowledgement/report, and must distinguish that
    from the parent session id shown in the report header. The job's native
    session id also identifies that same Orchestra-dispatched job. Markers keep
    the editable wording free to reword without breaking the contract.
    """
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(_config_dir(tmp_path)))
    assert plugin_interface.main(["tool-info"]) == 0
    info: dict[str, Any] = json.loads(capsys.readouterr().out)
    status_desc = info["status"]["description"].lower()
    session_param = info["status"]["params"]["sessionId"].lower()
    for text in (status_desc, session_param):
        assert "job id" in text, "live-view guidance must name the Orchestra job id"
        assert "parent" in text, "live-view guidance must exclude the parent session id"
        assert "native session" in text, (
            "live-view guidance must accept the job's native session id"
        )


def test_tool_info_dispatch_description_contains_delegation_guidance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = "DISTINCTIVE-DELEGATION-MARKER-XYZZY"
    prompts = (
        "delegation_guidance: 'Delegate work. DISTINCTIVE-DELEGATION-MARKER-XYZZY'\n"
        "dispatch_ack: accepted\n"
        "budget_intervention: budget stop\n"
        "return_hint_all_succeeded: ok\n"
        "return_hint_verification_disagreement: disagree\n"
        "return_hint_budget_exhausted: budget\n"
        "return_hint_hard_failure: failed\n"
        "return_hint_cancelled_by_request: cancelled\n"
    )
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(_config_dir(tmp_path, prompts_yaml=prompts)))
    assert plugin_interface.main(["tool-info"]) == 0
    info: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert marker in info["dispatch"]["description"]


def test_tool_info_role_description_lists_callable_roles_and_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_dir = _config_dir(tmp_path)
    catalog = config_dir / "agent-catalog.yaml"
    catalog.write_text(
        catalog.read_text(encoding="utf-8").replace("builder", "local_builder")
        + "  hidden_verifier:\n    enabled: internal\n    harness_config: pi\n"
        '    model: "m1"\n    env: {}\n    skills: []\n'
        "    dispatch_hint: Verify.\n    auto_verify: false\n"
        "  disabled_role:\n    enabled: false\n    harness_config: pi\n"
        '    model: "m1"\n    env: {}\n    skills: []\n'
        "    dispatch_hint: Disabled.\n    auto_verify: false\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(config_dir))
    assert plugin_interface.main(["tool-info"]) == 0
    description = json.loads(capsys.readouterr().out)["dispatch"]["params"]["role"]
    assert "local_builder" in description
    assert "default" in description
    assert "hidden_verifier" not in description
    assert "disabled_role" not in description


def test_tool_info_no_forbidden_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(_config_dir(tmp_path)))
    assert plugin_interface.main(["tool-info"]) == 0
    raw = capsys.readouterr().out
    info: dict[str, Any] = json.loads(raw)
    forbidden = {"defaultRole", "historyDefault", "errorMaps", "default_role", "history_default"}
    for key in forbidden:
        assert key not in info, f"forbidden field {key!r} in tool-info response"


# ---------------------------------------------------------------------------
# capability-gated projection (reusable core-owned function)
# ---------------------------------------------------------------------------


def _load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(_config_dir(tmp_path)))
    return load_orchestra_config()


def test_projection_available_advertises_liveview_action_and_target_help(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = cast(dict[str, Any], plugin_interface.project_tool_metadata(
        _load(tmp_path, monkeypatch), liveview_available=True))
    assert "liveview" in info["actions"]
    assert "sessionId" in info["status"]["params"]
    assert "live view" in info["status"]["description"].lower()


def test_projection_unavailable_hides_only_liveview_from_agent_surface(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = cast(dict[str, Any], plugin_interface.project_tool_metadata(
        _load(tmp_path, monkeypatch), liveview_available=False))
    # The live-view action disappears from the agent-facing enum and its help text.
    assert "liveview" not in info["actions"]
    assert "sessionId" not in info["status"]["params"]
    assert "live view" not in info["status"]["description"].lower()
    assert "liveview" not in info["status"]["description"].lower()
    # No other management action is removed: every non-liveview action remains.
    assert sorted(info["actions"]) == sorted(plugin_interface.MANAGEMENT_HANDLERS)
    # The manual /orch surface and core operation are untouched: the slash
    # subcommand list still advertises liveview for the user-facing command.
    assert "liveview" in info["command"]["subcommands"]


def test_projection_unavailable_keeps_management_help(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Hiding liveview must not strip the general orch_status usage guidance.
    info = cast(dict[str, Any], plugin_interface.project_tool_metadata(
        _load(tmp_path, monkeypatch), liveview_available=False))
    desc = info["status"]["description"].lower()
    assert "explicit" in desc and "poll" in desc and "automatic" in desc
    # The remaining management parameter help stays present.
    assert set(info["status"]["params"]) == {"action", "limit", "runId"}


def test_projection_dispatch_unchanged_by_capability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _load(tmp_path, monkeypatch)
    on = cast(dict[str, Any], plugin_interface.project_tool_metadata(config, liveview_available=True))
    off = cast(dict[str, Any], plugin_interface.project_tool_metadata(config, liveview_available=False))
    assert on["dispatch"] == off["dispatch"]
    assert on["command"] == off["command"]


# ---------------------------------------------------------------------------
# delegation_guidance config validation
# ---------------------------------------------------------------------------


def test_missing_delegation_guidance_raises_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompts = (
        "dispatch_ack: accepted\n"
        "budget_intervention: budget stop\n"
        "return_hint_all_succeeded: ok\n"
        "return_hint_verification_disagreement: disagree\n"
        "return_hint_budget_exhausted: budget\n"
        "return_hint_hard_failure: failed\n"
        "return_hint_cancelled_by_request: cancelled\n"
    )
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(_config_dir(tmp_path, prompts_yaml=prompts)))
    assert plugin_interface.main(["tool-info"]) == 1


# ---------------------------------------------------------------------------
# --task-label dispatch
# ---------------------------------------------------------------------------


def test_dispatch_ack_includes_task_label_when_supplied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--task-label value is echoed in the ack and does not prefix the goal."""
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(_config_dir(tmp_path)))
    # Stub dispatch internals: submit returns a fake submission; harness/run do nothing.
    from orchestra import plugin_interface
    from orchestra.lifetime import DispatcherLifetimeLock
    from orchestra.queue import Job
    from orchestra.submit import Submission

    fake_job = Job(
        job_id="r-lbl:1",
        run_id="r-lbl",
        parent_session=SESSION,
        role="builder",
        model="m1",
        status="succeeded",
        sequence=1,
        prerequisites=(),
        created_at="2026-01-01T00:00:00+00:00",
        started_at=None,
        finished_at=None,
        soft_timeout=None,
        hard_timeout=None,
        turn_limit=None,
    )
    fake_sub = Submission(run_id="r-lbl", jobs=(fake_job,), payloads={}, skills={})

    monkeypatch.setattr(
        plugin_interface, "submit", lambda *a, **kw: fake_sub
    )
    monkeypatch.setattr(plugin_interface, "run_dispatcher", lambda *a, **kw: None)
    monkeypatch.setattr(plugin_interface, "assemble", lambda *a, **kw: type("A", (), {
        "run_id": "r-lbl",
        "category": "all_succeeded",
        "hint": "ok",
        "note": "",
        "jobs": (),
    })())
    monkeypatch.setattr(
        plugin_interface, "_stop_event", lambda *a, **kw: type("E", (), {"is_set": lambda s: False, "stop_requested": False})()
    )
    monkeypatch.setattr(
        DispatcherLifetimeLock, "create",
        classmethod(lambda cls, *a, **kw: type("T", (), {"close": lambda s: None, "__enter__": lambda s: s, "__exit__": lambda s, *a: None})()),
    )

    # Provide empty stdin for parent context
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(""))

    assert plugin_interface.main([
        "dispatch",
        "--session-id", SESSION,
        "--goal", "Build widget",
        "--task-label", "widget-label",
    ]) == 0
    output = capsys.readouterr().out
    lines = [line for line in output.strip().split("\n") if line.strip()]
    ack = json.loads(lines[0])
    assert ack["type"] == "ack"
    assert ack["task_label"] == "widget-label"
    # Goal is NOT prefixed by label
    assert "widget-label" not in ack.get("goal", "")


def test_dispatch_ack_omits_task_label_when_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Without --task-label, the ack has no task_label key."""
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(_config_dir(tmp_path)))
    from orchestra import plugin_interface
    from orchestra.lifetime import DispatcherLifetimeLock
    from orchestra.queue import Job
    from orchestra.submit import Submission

    fake_job = Job(
        job_id="r-nolbl:1",
        run_id="r-nolbl",
        parent_session=SESSION,
        role="builder",
        model="m1",
        status="succeeded",
        sequence=1,
        prerequisites=(),
        created_at="2026-01-01T00:00:00+00:00",
        started_at=None,
        finished_at=None,
        soft_timeout=None,
        hard_timeout=None,
        turn_limit=None,
    )
    fake_sub = Submission(run_id="r-nolbl", jobs=(fake_job,), payloads={}, skills={})

    monkeypatch.setattr(plugin_interface, "submit", lambda *a, **kw: fake_sub)
    monkeypatch.setattr(plugin_interface, "run_dispatcher", lambda *a, **kw: None)
    monkeypatch.setattr(plugin_interface, "assemble", lambda *a, **kw: type("A", (), {
        "run_id": "r-nolbl",
        "category": "all_succeeded",
        "hint": "ok",
        "note": "",
        "jobs": (),
    })())
    monkeypatch.setattr(
        plugin_interface, "_stop_event", lambda *a, **kw: type("E", (), {"is_set": lambda s: False, "stop_requested": False})()
    )
    monkeypatch.setattr(
        DispatcherLifetimeLock, "create",
        classmethod(lambda cls, *a, **kw: type("T", (), {"close": lambda s: None, "__enter__": lambda s: s, "__exit__": lambda s, *a: None})()),
    )
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(""))

    assert plugin_interface.main([
        "dispatch",
        "--session-id", SESSION,
        "--goal", "Build widget",
    ]) == 0
    output = capsys.readouterr().out
    lines = [line for line in output.strip().split("\n") if line.strip()]
    ack = json.loads(lines[0])
    assert ack["type"] == "ack"
    assert "task_label" not in ack


def test_dispatch_ack_echoes_empty_task_label_when_supplied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An explicitly supplied empty label echoes literally, not dropped."""
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(_config_dir(tmp_path)))
    from orchestra import plugin_interface
    from orchestra.lifetime import DispatcherLifetimeLock
    from orchestra.queue import Job
    from orchestra.submit import Submission

    fake_job = Job(
        job_id="r-empty:1",
        run_id="r-empty",
        parent_session=SESSION,
        role="builder",
        model="m1",
        status="succeeded",
        sequence=1,
        prerequisites=(),
        created_at="2026-01-01T00:00:00+00:00",
        started_at=None,
        finished_at=None,
        soft_timeout=None,
        hard_timeout=None,
        turn_limit=None,
    )
    fake_sub = Submission(run_id="r-empty", jobs=(fake_job,), payloads={}, skills={})

    monkeypatch.setattr(plugin_interface, "submit", lambda *a, **kw: fake_sub)
    monkeypatch.setattr(plugin_interface, "run_dispatcher", lambda *a, **kw: None)
    monkeypatch.setattr(plugin_interface, "assemble", lambda *a, **kw: type("A", (), {
        "run_id": "r-empty",
        "category": "all_succeeded",
        "hint": "ok",
        "note": "",
        "jobs": (),
    })())
    monkeypatch.setattr(
        plugin_interface, "_stop_event", lambda *a, **kw: type("E", (), {"is_set": lambda s: False, "stop_requested": False})()
    )
    monkeypatch.setattr(
        DispatcherLifetimeLock, "create",
        classmethod(lambda cls, *a, **kw: type("T", (), {"close": lambda s: None, "__enter__": lambda s: s, "__exit__": lambda s, *a: None})()),
    )
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(""))

    assert plugin_interface.main([
        "dispatch",
        "--session-id", SESSION,
        "--goal", "Build widget",
        "--task-label", "",
    ]) == 0
    output = capsys.readouterr().out
    lines = [line for line in output.strip().split("\n") if line.strip()]
    ack = json.loads(lines[0])
    assert ack["task_label"] == ""
