# Adapter contract and verified boundaries

Current overview updated 2026-12-01. Version numbers and live PASS reports below describe historical runs, not the currently installed CLI or a new acceptance result. Some old `evidence/` artifacts are not distributed with this checkout. Current offline results are in [tests/README](../tests/README.md).

## Instance routing and Local LLM

Each Agent instance owns an adapter; provider type is not its routing ID. Additional Claude/Codex/Local instances use separate settings, sessions, events and approvals. They start disconnected. See [AGENT-CONTEXTS](AGENT-CONTEXTS.md).

Since 2026-10-11, `make_local_adapter` constructs `HermesAdapter`. The Local provider key and existing history remain; old Claude/Codex Local sessions cannot resume through Hermes. Legacy harness classes remain available for historical diagnostics/tests but are no longer selectable in the app. See [HERMES](HERMES.md).

Explicit Connect and Settings probe run `hermes chat --help` only. Each send uses a UTF-8 query file, JSONL events, explicit cwd and bounded turns/time; resume uses the saved exact native ID behind a stable Workspace alias. Success requires both a successful result event and process exit 0. Tool approvals and credentials remain Hermes-owned; there is no Workspace approval bridge. Stops target only the invocation's owned process tree. No Hermes config is written.

## Common interface

All adapters expose `connect`, `disconnect`, `list_models`, `list_efforts`, `list_sessions`, `create_session`, `resume_session`, `send_message`, `stop`, `set_project`, `stream_events`, and `get_history`. The base contract is in `acw/adapters/base.py`. Core receives typed callbacks and owns persistence. Connected is emitted only after a successful backend protocol handshake.

Capabilities include model selection, effort, sessions, files, tools, project, cancel, streaming, history and approvals. Menus consume backend discovery. No model catalog is hardcoded; lack of a supported catalog is rendered as Default backend model or Managed by ChatGPT / dot.

`attachment_capability(model)` is a pure adapter extension exposed by Core. Codex derives selected-model image support from official `model/list` inputModalities, not the existence of any image-capable model. The UI hides attachment/drop controls for unsupported selected models and preserves queued files until explicit clear. Approval controls require backend supports_approval and are disabled in readonly Monitor mode and for historical/resolved requests.

App-server JSON stderr diagnostics are parsed before recursive secret/hidden-reasoning filtering; public remaining fields are reserialized and filtering is annotated. Plain stderr uses text redaction. No raw hidden reasoning is retained to establish fidelity.

## Codex

Uses official Codex `app-server` over stdio (historical acceptance used 0.160.0). Historical generated schemas under `evidence/codex-schema` are absent from this checkout, which limits the schema-fixture test. The adapter initializes, lists models/efforts, starts/resumes/reads/lists threads, streams turn events, and cancels with `turn/interrupt`. It never uses process-tree killing, `thread/shellCommand`, unrestricted `process/*`, or dangerous bypass flags.

`commandExecution.aggregatedOutput` is a **combined stdout/stderr stream**. The adapter preserves that distinction instead of inventing separate stderr. Exit codes, command status and diffs are independently rendered. Backend-specific approval requests require an explicit user response. See the live evidence for which methods passed on this machine.

Official contract: https://learn.chatgpt.com/docs/app-server

## Claude

Explicit `session_mcp_servers` constructor settings accept bounded structured STDIO command/args entries. They become inline official `--mcp-config` plus `--strict-mcp-config` and an empty built-in tool set for that isolated session. No permanent configuration, environment credential forwarding, HTTP endpoint, auto-allow rule or permission-mode flag is added. Defaults are unchanged. Native MCP tool/approval/results use the same adapter/Core/UI event path as other tools. The opt-in `scripts/run_live_mcp_echo_ui.py` exercised the already installed official MCP SDK1.32.0/Zod4.6.5 fixture with explicit user authorization and a human native approval:11 checks PASS, exact fixed string, one tool call, verified process exit. Its own handler has no filesystem/network/shell operations; official inference still uses network. See `evidence/live-mcp-echo-ui/`. This does not authorize another run or certify private connector access.

Uses the installed official Claude Code 2.1.286 programmatic streaming mode and the published official Agent SDK control protocol. A persistent stream supports partial text events, initialization, permissions and `interrupt`. Assistant completion is separate from tool completion. Model and effort choices come from the actual handshake; the selected model's effort support is checked before sending.

After the user completed official login, the isolated [live run](../evidence/claude-live-run-1791165118613641100.json) passed 13 checks: handshake, model discovery, effort discovery, message, streaming, cwd, tool events, fixture read, resume, model/effort selection, stop, Workspace-owned session list and Workspace-owned history. The earlier OAuth-expired result in `CLAUDE-AUTH-BLOCKER.md` is historical, not the current Claude blocker. This run did not validate the native SDK session reader or desktop UI.

Attachments use native user-message content blocks: bounded UTF-8 text and PNG/JPEG/GIF/WebP images. Paths must pass Core and adapter scope checks. Recognizable text secrets are redacted; image pixels are not. The [separate live attachment test](../evidence/claude-attachments-1791165415288631900.json) passed for a synthetic text marker and blue PNG, with streaming, zero tool calls and zero approval requests. Other formats were not established by that test.

### Native session discovery and history

`ClaudeAdapter.list_sessions(native=True)` invokes the public official SDK through `tools/claude-session-sdk/session-helper.mjs`. The project-local Node package is pinned to `@anthropic-ai/claude-agent-sdk@0.3.289`, installed with lifecycle scripts and optional platform CLI packages disabled. Existing Claude CLI execution remains separate. A compatible installed official Python SDK is a fallback, not a required new installation.

The helper uses only `listSessions`, `getSessionInfo` and `getSessionMessages`. It requires an explicit selected `dir`, disables worktree expansion, bounds pagination, filters metadata titles and omits hidden reasoning and attachment binary from history. Native transcript reads require a previously discovered session in the selected cwd and a known bounded file size (16 MiB by default). It does not query a model, log in, resume, rename or mutate a native session.

UI **Discover…** calls `WorkspaceCore.discover_sessions`; **Import selected (no resume)** calls `import_session` and stores metadata locally. Import does not change the current task mapping or fetch a transcript. **View native history** is enabled only after `native_history_capability` confirms an available official reader. Its worker calls `native_history`, which verifies the selected project and discovered session before and after the read, then displays a read-only conversation/activity view and sanitized structured records. Unsupported backends show **Native history unavailable** with the actual reason.

Native preview does not persist messages, remap a Task, resume or send. **Resume** is a separate action; the panel's **History** reads Workspace-persisted messages. Startup and Connect do not scan native sessions. The explicit native-history UI now has visible Qt case passes; broader real native-session UI scope remains itemized.

The separate [native SDK check](../evidence/claude-native-session-check-1791165508399169700.json) passed all seven checks under normal permissions: discovery, selected cwd, metadata, native history, original message IDs, no implicit resume and pagination. It examined only the isolated `tests/sandbox-claude` index (four records) and explicitly selected one test session's 13 messages. No query or resume was called. This proves the backend reader, not the new UI controls or access to every Desktop conversation. See [SDK research](../evidence/claude-session-sdk-research.md) for the public contracts.

Official references:
- https://code.claude.com/docs/en/agent-sdk/streaming-output
- https://code.claude.com/docs/en/agent-sdk/streaming-vs-single-mode
- https://code.claude.com/docs/en/agent-sdk/sessions
- https://code.claude.com/docs/en/agent-sdk/typescript
- https://github.com/anthropics/claude-agent-sdk-python

## Dot — approved unofficial, manual activation

See [DOT-UNOFFICIAL.md](DOT-UNOFFICIAL.md) for pinned source, bounded adapter contract, per-action local consent, unsupported streaming/cancel/files/New, selected native identity, offline evidence and the exact human handoff. Startup makes no Dot call. The development agent has not launched live authentication; live acceptance remains blocked.

## Cursor — official cursor-agent CLI (headless)

`acw/adapters/cursor.py` runs the newest `%LOCALAPPDATA%\cursor-agent\versions\<ver>\` install directly as `node.exe index.js` (adapters never exec the `.cmd`/`.ps1` shims). `probe()` requires `--help` to expose `--print --output-format --resume --model --list-models --workspace`; live-verified against `2026.11.22-e9042b2` (274 models via `--list-models`, best-effort: catalog failure keeps Connect working). Send uses `-p --output-format stream-json --stream-partial-output --trust --workspace <cwd>` plus optional `--mode plan|ask`, `--model`, `--resume <native uuid>`; the prompt is a positional argv capped at ~20k chars, so long content must live in project files. stream-json is Claude-Code-shaped; `thinking` deltas are dropped per the hidden-reasoning policy and `system/init.model` is exposed as `runtime_model`. Login is Cursor-owned; the adapter never reads tokens. Headless tool permission is CLI-owned, so `supports_approval=False` — plan/ask read-only modes are the safety lever, and `--force/--yolo` are never passed. Live probe (2026-12-01) passed: connect, send, native session capture, context-keeping `--resume`, runtime model display.

## Grok — xAI API (the Grok Bot desktop app has no CLI)

`acw/adapters/grok.py` speaks OpenAI-compatible xAI: `GET /models` on Connect, `POST /chat/completions` with `stream:true` and SSE parsing until `[DONE]`. The API key is read **only** from a user-set environment variable (settings names it; default `XAI_API_KEY`); it is never persisted, echoed or logged, and error text passes through `redact_text`. Message history is kept per session in memory; an HTTP failure pops the just-appended user turn so retries do not duplicate context. No tools, files or approvals (`supports_tools=False`), therefore it can be a collaboration counterpart/second opinion but never the lead. Offline contract tests cover streaming, history, key-redaction and turn rollback; live acceptance needs the user's own key.

## Antigravity — official agy CLI (headless)

`acw/adapters/agv.py` runs the official `agy.exe` (installed by `irm https://antigravity.google/cli/install.ps1 | iex`, auto-detected at `%LOCALAPPDATA%\agy\bin\agy.exe`). `probe()` checks `--help` (agy renders help on **stderr**, so stdout+stderr are combined) for `--print --output-format --conversation --model --mode --print-timeout`; live-verified against `1.5.21`. `agy models` (also stderr) gives the model catalog; model slugs encode reasoning effort (`-high/-medium/-low`), so effort is selected via the model, not a separate control. Send uses `-p --output-format stream-json --print-timeout <budget>s` plus optional `--mode plan|accept-edits|auto`, `--model`, `--conversation <uuid>`, prompt as trailing argv capped ~20k chars. stream-json is NDJSON: `init` (conversation_id, tools, permission_mode, model), `step_update` (`agent_response` deltas → message_delta; `tool` steps carry `tool_info{name,parameters,output,error}`; subagent steps carry `subagent_info.subagents[]` normalized to `invoke_subagent` for the dispatch recognizer), and `result` (status SUCCESS/ERROR, response). Login is the agy keyring/Google sign-in owned by the CLI; the adapter never reads credentials. Headless `-p` grants tool access with no per-window approval bridge, so `supports_approval=False`; `--mode plan` is the verified read-only lever, and `--dangerously-skip-permissions` is never passed. Live probe (2026-12-02) passed: connect (20 models), send, native conversation capture, context-keeping `--conversation` resume, runtime model display.

## Sub-agent dispatch visibility

One shared recognizer, `subagent_event()` in `acw/presentation.py` (`SUBAGENT_TOOLS` = Task / delegate_task / …), parses `tool_start`/`tool_result` payloads (`description`/`goal`, `subagent_type`, `model`, multi-task `tasks[]`) and labels dispatches 「⚡ 派工 · 子代理」/「⚡ 子代理結果」. It feeds both the transcript `EventCard` and the monitor's 「04 / SUBAGENTS」 trail; new dispatch tool names are added there only.
