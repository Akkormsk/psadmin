# Current state — 07.12.2026
TEST deployed eba40490f23d69a6b590ad15eb5785cd3a84845c, [47794012311](https://github.com/Akkormsk/psadmin/actions/runs/47794012311) SUCCESS, 393 PASS/1 SKIP, no background workers. MCP code deployed, fixture endpoint inactive, no agent or key. PROD unchanged. Earlier M0–M3 technical decisions and test evidence in [assistant protocol](../protocols/assistant.md).

# Next step
Owner prefers Hermes first on existing VDS; Timeweb managed agent is fallback. Only isolated offline resource probe is authorized now; no model, paid calls, MCP connection, public activation, persistent service or infrastructure purchase until explicit owner selection. Official pinned image from successful runner probe; verify RAM and sites, remove disposable container. Report actual results and blockers. Next choose model and provider with owner, then validate on synthetic MCP scenarios after separate permission.

Offline VDS probe: Hermes health passed but overall FAILURE due TEST HTTP 502 after cleanup; PROD final check skipped. Diagnose read-only, no repeat/persistent launch/model/MCP until agreement. See protocol for exact evidence.

Owner approved Hermes+Timeweb Gateway Luna, initial budget 20 RUB, TEST only. Production is being deployed in parallel. Read-only diagnosis PASS. Prepare first paid synthetic runner pilot (no VDS); gate off pending separate capped key and model ID verification. No actual model requests. Public TEST MCP activation remains separate.

Owner confirmed separate capped key. One paid pilot authorized; model catalog and MCP discovery precede inference. No VDS changes. Report actual output/usage and disable gate after run.

First paid attempt 47804995116: model discovery and MCP discovery PASS, API 400 tool+reasoning, no business tool calls. Prepared none + optional SSE GET 405 fix, offline tests; paid gate disabled. Actual spending unknown; no rerun until agreement.

Owner approved one native Responses API retry, same Luna and existing budget. Named custom provider codex_responses, medium. SSE regression PASS. Exact commit-message gate, no auto-reruns. No VDS or PROD changes.

Responses pilot works but archive number failed; 64s/20 calls. Owner requests native Hermes best practices. Compact direct field descriptions, optional relation details, remove display duplication, safe READ validation feedback, native direct tools for small benchmark. No new registry or search layer. Paid gate disabled; offline tests first.
