# Goal
Единое получение и отбор тендеров ЕИС/ЕАТ без Госплана на TEST.

# Current State
Canonical branch `feature/tender-intake`; both parent histories retained. Universal intake and EAT running on TEST; last successful deployment 4260717. EIS provider quota block until 05:14:55 UTC on 2026-12-05; safe diagnostics deployed, rejection scope unknown. See [intake](../../protocols/intake.md), [EIS](../../protocols/eis.md), [EAT](../../protocols/eat.md). Legacy Gosplan census not restored. PROD unchanged.

# Next Step
Read-only check after natural cooldown expiry; verify EIS ordinary recovery and inspect safe persisted metadata if code 13 recurs. No deliberate provider probes or PROD changes.
