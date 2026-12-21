# Metrics feature

## Recommendation

Use a separate core-owned `src/orchestra/metrics.py` as a read-only query layer. `orchestra-bench` should not open `state/queue.db` directly; it should consume a stable JSON API/CLI from Orchestra core. This preserves the core/plugin boundary (`SPEC.md:13-15,52-68`).

## Identifiers

- **`run_id`** is the best primary selector for one submission, including its automatic verifier (`submit.py:180-205`).
- **`parent_session`** identifies the originating orchestrator session and can be an ownership filter, but alone selects all runs for that session—not one child tree.
- For transitive dependencies across submissions, traverse `job_prerequisites`; `run_id` alone does not define an arbitrary cross-run tree (`submit.py:308-319`).

## Metric sources

| Metric | Source |
| --- | --- |
| Job status, role, model, timestamps, dependencies | Orchestra DB |
| Task/response and failure category | Artifacts |
| Token usage and native transcripts | Plugin/native-session provider |
| Rejected dispatch attempts | Not currently in the DB; failed submissions create no job rows (`session.py:1497-1502`) |
| Proven verifier catches | Not currently available; requires structured finding/defect linkage |

Plugins should return a normalized usage record or an explicit `unavailable` reason. Pi can supply richer usage; Hermes currently exposes only `api_calls`. Core should not contain Pi/Hermes-specific extraction branches.

## Recommended minimal interface

`get_run_metrics(run_id, parent_session=None) -> JSON`

- `run_id` required; `parent_session` optional ownership filter.
- Read-only queries; no migrations or writes.
- Lifecycle metrics from the DB, normalized plugin usage where available, and explicit unavailable reasons.
- `orchestra-bench` consumes that JSON rather than understanding SQLite or plugin storage.

## Open decision

Confirm that `run_id` should be required, with `parent_session` optional, and that bench should use the core JSON interface rather than direct DB access.
