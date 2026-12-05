# PSADMIN: Project Contract

## 0. Documentation Style
- **Consistency:** Match the surrounding language, structure, and brevity when editing documentation. Write new rules in this contract in concise English.

## 1. Environments & Core Invariants
- **Sources of Truth:** GitHub for code; Timeweb PostgreSQL for operational data. Never commit secrets, dumps, or client/supplier exports.
- **Safety Gates:** Work only in `feature/*` branches and TEST. Never touch PROD, prod flags, destructive migrations, deploy, or mass AI/backfill without explicit owner approval (silence is not consent).
- **Architecture:** Preserve V1 until V2 is accepted. Always inspect data structures, entities, and relations before searching, filtering, or building UI. Use existing Django models and services; no parallel registries or calculation engines. LLM interprets language; backend executes math, filtering, and ranking.
- **Django & UI:** New user-facing fields exposed to assistant READ must have `verbose_name` (reply with human labels, not field names). Verify deploy via actual commit SHA and health; verify UI in a real browser ONLY when explicitly requested by the user.
- **Testing & Token Efficiency:** Verify changes with fast end-to-end smoke tests using realistic anonymized data snapshots (golden fixtures) through the real shared backend executor. Run only targeted domain tests unless core logic was touched—never generate bloated synthetic mock suites or run full-repo tests for isolated changes.
- **Bug verification:** Use a short regression test based on the reported scenario. Confirm it fails before the fix and passes after it. If the result is saved for later use, verify what the next step actually reads. Run this test before reporting the bug as fixed.
- **Scoped cleanup:** When changing code, remove obsolete logic in the affected area. Merge duplicate tests only when the remaining test still catches the same failures.

- **Navigation:** Use the shared structural parent registry for every page; never use browser history for Up. Register new routes and preserve collection context; enforce coverage in TEST.
- **Responsive UI:** Use fluid widths, relative sizing and responsive grid/container breakpoints. Every screen must work on desktop, tablet and phone; avoid fixed pixel widths for content, forms and layout. Reuse shared controls.
- **UI/UX discussion:** Do not draft or revise a UI/UX prompt until the owner explicitly requests it at the current discussion stage. Discuss behavior and alternatives first; an earlier prompt request is not ongoing authorization to generate new prompts.
- **Minimal UI:** Do not add unrequested explanatory text, routine statuses, banners, or disclosures. Show visible messages only when they change a decision, require an action, or identify an actual blocker. Put necessary secondary detail in an existing accessible info indicator or compact disclosure; use the shared disclosure style. Do not repeat facts already shown by a label, value, badge, or control. Remove redundant messages in the affected UI. Never hide actionable errors or material uncertainty.
- **Interactive performance:** For a change to a numerical input, request only the affected values through the shared calculator. Do not rebuild cards, reload documents, routes, risk or market data, or chain redundant refreshes. Update existing DOM from the save response; use a scoped refresh only when necessary.

## 2. Branch Lifecycle & Cleanup
- **Hierarchy:** `main` (PROD) ← `test-server` (staging, auto-deploys on push) ← `feature/*` (1 chat = 1 feature).
- **Periodic Branch Cleanup:** Whenever a `feature/*` branch is merged into `test-server` or `main`, immediately propose deleting the merged local and remote `feature/*` branch and its temporary handoff file. Also proactively flag stale/merged `feature/*` branches for cleanup at the start of new tasks.

## 3. Documentation & Modular Protocols
- **Single Source of Truth:** `docs/assistant_protocol.md` is the high-level system index and invariant registry. Do not create `CLAUDE.md` or random notes.
- **Domain Modularity:** When updating documentation adds or expands a distinct business domain, proactively split that domain into `docs/protocols/<domain>.md` and link it in the main index. Before changing a domain, read its applicable protocol(s) via the index. Keep domain behavior and temporary product decisions in those protocols, not in AGENTS.md. Keep active task progress in its temporary handoff.
- **Statuses & Sync:** Use honest statuses (`PROD_VERIFIED`, `TEST_VERIFIED`, `CODE_ONLY`, `DECIDED_BACKLOG`, `DEFERRED`, `REJECTED`) with deployed SHA. Update the relevant protocol in the same commit set as code/TEST changes. Remember: `test-server` deploys on every push; PROD deploy requires explicit approval (and extra confirmation during 09:00–19:00 MSK).

## 4. Assistant Capabilities (M3.1 / M3.2)
- **Shared Executors:** Put HTTP/JS/write logic in a shared backend executor for Web and Telegram (no Telegram-specific business logic, no assistant-only helpers). Require permissions, preview/confirmation, idempotency, and audit.
- **Scope:** M3.1 = one macro-operation with one final confirmation. Multiple independent READ/ACTION = M3.2. Test every published `source` and unified executor before marking `TEST_VERIFIED`.
- **Library Completeness:** Every user-facing change must pass the generic assistant coverage audit before TEST deployment or completion. Owner-approved integration into `test-server` may precede the audit when its deployment workflow enforces the strict audit before release activation; a failed audit must block activation. Audit the candidate against the pre-integration `test-server` revision (or `origin/test-server` before integration), discover new or changed user operations without feature-specific lists, and require each operation to resolve to an existing READ/ACTION declaration or an explicit reasoned exclusion. PROD retains mandatory pre-merge checks and explicit owner approval. Use shared UI executors and verify actual discovery and execution. Treat missing coverage as incomplete branch work, never as owner follow-up.

- **Shared UI and intake:** Use existing shared form-control/button/disclosure styles; do not create browser-default controls or unrelated visual conventions. In tender analysis, strategy is primary; market evidence and risk details are subordinate. Never restrict document eligibility by filename, extension whitelist for risk analysis, or guessed document role; use the shared content reader and stored evidence. Independent risk downloads, autonomous risk AI calls from UI/scheduler, and duplicate refresh buttons are prohibited. Extract structured risk conditions during the first shared document pass; interpret only missing legacy facts from already saved excerpts through the shared intake budget/cache; reuse known facts and recompute numeric policy locally.

## 5. GitHub Issues
- **Single Registry:** GitHub Issues is the only registry for confirmed defects. Diagnose the technical cause and prove the failure before registration; keep unconfirmed cases in normal source diagnostics.
- **Stable Identity:** Match open and closed issues by failure mechanism. Register only through serialized `scripts/issue_memory.py`; duplicate events are idempotent, repeated cases increase the count, and recurrence reopens the original issue.
- **Required Evidence:** Record the cause and stage, scenario, expected and actual behavior, full SHA, evidence link, stable case ID, and a targeted regression or explicit manual status. Never publish secrets or raw business documents.
- **Closure:** After each successful deploy, run saved regressions for open confirmed defects without paid calls. Close only after the exact case passes on the affected environment; deploy health, general CI, or TEST evidence for a PROD defect is insufficient.
