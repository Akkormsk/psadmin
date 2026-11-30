# Goal
Complete TEST verification of the exact route-cost total fix.

# Completed
- Merged the isolated calculation fix into `test-server`.
- Local endpoint, finance, compatibility, and order-independent test passed: 35 tests.
- First TEST deployment installed commit `59101f8f969c763d464b968b27894bd4040426f7`; the container became healthy, but a separate test failed on unordered IDs before public SHA verification.
- Made the failing test compare source IDs without relying on database row order.

# Current State
The follow-up test-only change is not yet delivered. TEST verification remains incomplete; PROD has not been touched.

# Next Step
Run the focused failing test and assistant coverage audit, open and merge the follow-up PR, then verify the TEST workflow's deployed SHA, health, and public URL.
