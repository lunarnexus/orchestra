"""Focused tests for Pi-native session usage aggregation in the worker.

The worker mirrors the installed Pi session statistics: recorded usage from
assistant and toolResult messages, compaction/branch summaries, and standalone
usage entries is summed, while raw tool output is never tokenized. Pi does not
expose an authoritative provider-call count in these records, so that field is
omitted here and reported as unavailable by core metrics.
The Pi worker module is loaded through the same discovery loader the
production routing uses (as in ``tests/test_pi_harness.py``).
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest

from orchestra.plugins import discover

_worker = importlib.import_module(f"{discover()['pi'].__package__}.worker")
worker_session_usage = _worker.worker_session_usage


def _write_transcript(
    directory: Path, filename: str, entries: list[dict[str, object]]
) -> None:
    (directory / filename).write_text(
        "".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8"
    )


def _message(role: str, **usage: object) -> dict[str, object]:
    message: dict[str, object] = {"role": role}
    if usage:
        message["usage"] = usage
    return {"type": "message", "message": message}


def _entry(
    entry_type: str, *, kind: str | None = None, **usage: object
) -> dict[str, object]:
    entry: dict[str, object] = {"type": entry_type, "usage": usage}
    if kind is not None:
        entry["kind"] = kind
    return entry


@pytest.fixture(autouse=True)
def _session_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("PI_CODING_AGENT_SESSION_DIR", str(tmp_path))
    return tmp_path


def test_sums_recorded_usage_from_all_native_entry_categories(
    _session_dir: Path,
) -> None:
    _write_transcript(
        _session_dir,
        "2025-01-01T00-00-00-000Z_abc.jsonl",
        [
            _message(
                "assistant",
                input=10,
                output=5,
                cacheRead=1,
                cacheWrite=2,
                reasoning=3,
                cost={"total": 0.01},
            ),
            _message(
                "toolResult",
                input=20,
                output=7,
                cacheRead=4,
                cacheWrite=8,
                reasoning=9,
                cost={"total": 0.02},
            ),
            _entry("compaction", input=30, output=11, reasoning=13, cost={"total": 0.03}),
            _entry("branch_summary", input=40, output=17, cost={"total": 0.04}),
            _entry("usage", kind="cache_warm", input=50, output=19, cost={"total": 0.05}),
        ],
    )

    result = worker_session_usage("abc")

    assert result is not None
    assert {key: value for key, value in result.items() if key != "cost_usd"} == {
        "input_tokens": 150,
        "output_tokens": 59,
        "cache_read_tokens": 5,
        "cache_write_tokens": 10,
        "reasoning_tokens": 25,
        "total_tokens": 224,
    }
    assert result["cost_usd"] == pytest.approx(0.15)
    assert "provider_calls" not in result


def test_ignores_raw_tool_content_counts_and_non_dict_usage(_session_dir: Path) -> None:
    _write_transcript(
        _session_dir,
        "2025-01-01T00-00-00-000Z_abc.jsonl",
        [
            {
                "type": "message",
                "message": {
                    "role": "toolResult",
                    "content": [{"type": "text", "text": "word " * 1000}],
                },
            },
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "word " * 1000}],
                },
            },
            _message("user", input=1000, output=1000),
            {"type": "message", "message": {"role": "assistant", "usage": "not an object"}},
            {"type": "compaction", "usage": "not an object"},
            {"type": "custom", "usage": {"input": 1000}},
        ],
    )

    result = worker_session_usage("abc")

    assert result is not None
    assert result["total_tokens"] == 0
    assert result["cost_usd"] == 0
    assert "provider_calls" not in result


def test_pi_prefix_sums_across_matching_transcripts(_session_dir: Path) -> None:
    _write_transcript(
        _session_dir,
        "2025-01-01T00-00-00-000Z_abc.jsonl",
        [_message("assistant", input=10, output=5)],
    )
    _write_transcript(
        _session_dir,
        "2025-01-02T00-00-00-000Z_abc.jsonl",
        [
            _message("assistant", input=1),
            _entry("usage", input=2),
        ],
    )

    result = worker_session_usage("pi:abc")

    assert result is not None
    assert result["input_tokens"] == 13
    assert result["output_tokens"] == 5
    assert "provider_calls" not in result


def test_no_matching_transcript_returns_none(_session_dir: Path) -> None:
    _write_transcript(
        _session_dir,
        "2025-01-01T00-00-00-000Z_other.jsonl",
        [_message("assistant", input=10)],
    )

    assert worker_session_usage("abc") is None


def test_malformed_json_still_raises(_session_dir: Path) -> None:
    (_session_dir / "2025-01-01T00-00-00-000Z_abc.jsonl").write_text(
        "not json\n", encoding="utf-8"
    )

    with pytest.raises(json.JSONDecodeError):
        worker_session_usage("abc")
