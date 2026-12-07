# Codex Assisted

[Основная документация на русском](README.md)

Codex Assisted is a local MCP server that lets Codex and Z.ai work in parallel. Codex hands off a subtask, and the server runs Claude Code with Z.ai in the project directory. Codex continues the main task while the assistant works. Results and usefulness verdicts are stored in SQLite.

![Codex delegates through MCP, Claude Code uses Z.ai, and SQLite stores results and usefulness verdicts.](docs/assets/codex-assisted-workflow.png)

- [When to delegate](#when-to-delegate)
- [Installation](#installation)
- [First task](#first-task)
- [MCP tools](#mcp-tools)
- [Journal and recommendations](#journal-and-recommendations)
- [Configuration and access](#configuration-and-access)
- [Tests and diagnostics](#tests-and-diagnostics)

## When to delegate

Codex decides when to call the assistant and what to hand off. It weighs the expected benefit against the time it takes to verify the answer. Good candidates include a focused code review, a hypothesis check, regression investigation, test design, and independent implementation work. For the selected subtask, Codex defines the objective, relevant files, and expected result.

MCP returns a task ID when it accepts the request. A separate worker manages the Claude Code run, timeout, and cancellation. Results and execution diagnostics remain available after the client reconnects. When SQLite is temporarily locked, the worker saves the finished result in a private file for a subsequent request to recover.

## Installation

You need Linux with `/proc`, Python 3.11+, `uv`, the Claude Code CLI, a Codex client, and a Z.ai Coding Plan key. Workspace isolation requires a working Bubblewrap installation (`bwrap`). The installer prepares `.venv` from the hashed [dependency lockfile](requirements.lock), which pins MCP SDK 2.3.0. Use `--python` to supply an environment that already has that SDK version.

Run these commands from the repository checkout.

```bash
./install.py --prefix .installed
.installed/bin/codex-assisted set-plan-key
.installed/bin/codex-assisted status
.installed/bin/codex-with-assisted
```

`set-plan-key` prompts for the key interactively without echoing it. `codex-with-assisted` connects MCP for the session it launches. To connect regular Codex sessions to the same installation, run the following commands.

```bash
./install.py --prefix .installed --connect-codex
codex mcp get codex-assisted
```

Restart Codex after connecting or updating the MCP schema. The installer adds managed blocks to `config.toml` and `AGENTS.md` under `CODEX_HOME` (`~/.codex` by default). The launchers refer to the source checkout.

The prefixed installation keeps its profile in `.installed/state`. To update, rerun the installation command with the same prefix. To remove the integration, run `./install.py --prefix .installed --uninstall`. Updates and uninstall preserve the key and SQLite journal. Installation without `--prefix` connects regular Codex immediately, uses `~/.local/bin/codex-assisted`, and resolves its state directory from `ASSISTED_HOME`, `$XDG_STATE_HOME/codex-assisted`, or `~/.local/state/codex-assisted`, in that order.

## First task

Once MCP is connected, give Codex a task as usual.

> Check how a series of failures affects the recommendations in `assisted/journal.py`. Verify the behavior against the tests and identify which boundary cases are covered.

When Codex sees value in an independent check, it takes the following steps.

1. Checks readiness and recommendations with `get_assisted_status`, passing the absolute project path.
2. If it decides to delegate, calls `submit_task` with `project`, a stable `session`, a `category`, a `task`, and an `idempotency_key` unique to the task. It can add context through `files` and `acceptance` and keeps the returned ID.
3. Continues the main task. At a checkpoint, checks the state with `task_status` or lists ready IDs with `get_ready_findings`.
4. For acknowledged delivery, uses `reliable=true` with the same `session`, reads the result with `get_finding_details`, and includes the processed ID in `ack_ids` in a subsequent `get_ready_findings` call. To recover from another session, it specifies the original in `source_session`. An acknowledgement removes the ID from the original queue for all its readers.
5. Verifies the answer against the source or tests. For a `completed` task, calls `record_verdict` with `useful` or `not_useful` and concrete evidence. For a failed task, checks `reason`, `exit_code`, and `error`.

Retrying the same submission with the same key in the same project and session returns the original ID. Changing the parameters with an existing key returns `idempotency_conflict`. Submissions without a key create separate tasks. A cancellation can return `cancelling` while tracked processes are stopping.

## MCP tools

| Tool | Purpose |
| --- | --- |
| `get_assisted_status` | Local readiness, recommendation categories, access mode, limits, and last execution |
| `submit_task` | Enqueue a task and return its ID. Set `evaluate_only=true` to check the local launch plan without creating a task |
| `task_status` | Read state, response, diagnostic output, and exit code by ID |
| `get_ready_findings` | List ready IDs and optionally acknowledge delivery. Calls without `reliable` use the legacy one-time project-wide delivery |
| `get_finding_details` | Read a result by ID. The finding and task share the same ID |
| `cancel_task` | Request cancellation of a task |
| `record_verdict` | Review a completed task with evidence and optional timing data |
| `get_impact` | Read tasks, aggregate statistics, and recommendation history |

## Journal and recommendations

After checking an answer, Codex records whether it was useful. The MCP server uses those verdicts and execution failures to update its recommendations. Codex draws on that experience when deciding what to delegate next, including in new sessions.

`ledger.sqlite` stores tasks, states, redacted results, verdicts, and recommendation changes. MCP `get_impact` and CLI `impact` support `limit` and `offset`. The lists are paginated, and aggregates cover the entire selected project or profile.

```bash
.installed/bin/codex-assisted impact --project "$PWD" --limit 20
```

Recommendations are computed per category from usefulness verdicts and failures among completed or failed executions. A category becomes `prefer_when_relevant` when it has at least three verdicts, at least two thirds of reviews are useful, and at most one third of executions fail. A failure rate of at least half across three or more executions yields `delegate_selectively`, even with few verdicts. A conclusive project recommendation takes priority, with profile-wide history as a fallback. Codex reads the advice through `get_assisted_status`.

## Configuration and access

For the prefixed installation, place settings in `.installed/state/config.toml`. The default model is `glm-5.3-flash[1m]`. The launcher searches `PATH` and `~/.local/bin` for `claude`. Set `claude_binary` to use an explicit path. Set `model = "auto"` to use model roles from the Claude Code profile.

```toml
model = "glm-5.3-flash[1m]"
access_mode = "workspace"
```

| Mode | Behavior |
| --- | --- |
| `auto` (default) | Uses Bubblewrap when available. Falls back to `trusted` with an `access_warning` if isolation is unavailable |
| `workspace` | Requires Bubblewrap. Allows writes to the project, a temporary directory, the existing cache, and directories in `writable_paths`. Network access follows the host policy |
| `trusted` | Runs Claude Code with the current user's permissions and the surrounding process policy |

The `files` argument provides task context. The selected mode and filesystem mounts determine file access. Claude Code receives the original task and may send data to Z.ai during execution. Recognized secrets are redacted from new journal entries, and common credential environment variables are filtered. Explicit environment exceptions are configured through `pass_env`. The profile keeps its key, database, and recovery spool in a private directory.

| Setting | Default value |
| --- | --- |
| `max_active_tasks` | 32 per profile |
| `task_timeout_seconds` | 28,800 (8 hours) |
| `max_prompt_bytes` | 4,194,304 (4 MiB) |
| `max_stream_bytes` | 16,777,216 (16 MiB per stream) |

## Tests and diagnostics

```bash
.venv/bin/python -m unittest discover -v
.installed/bin/codex-assisted status
```

Tests use temporary profiles, real MCP over stdio, and a local substitute for Claude Code. They run without a Z.ai key. The isolation test requires usable Bubblewrap on the host. Codex tool discovery is tested when the Codex CLI is on `PATH`.

The `ready` state confirms local launch prerequisites. The `network` field reports whether the process can create IPv4 and IPv6 sockets. A short live task checks Z.ai connectivity and the model response. For failed tasks, read `reason`, `exit_code`, and stderr. The `requested_model` and `reported_models` fields identify the requested model and any model names reported by Claude Code.

[Technical report in Russian](reports/TECHNICAL_REPORT.md) · [Changelog](CHANGELOG.md) · [Codex delegation instructions](integration/codex-assisted/SKILL.md)

## Contributors

- **Black Triangle** — repository owner.
- **Codex** — development and documentation.
