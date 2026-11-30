# Goal
Deliver iteration 3 of the tender-card roadmap: sum saved route-step prices without losing cents.

# Completed
- `calculate_tender` uses exact saved route cost rows for route-priced card items; the rounded unit price remains secondary.
- The endpoint regression covers total-price entry, unit-price entry, exact batch totals, and retaining/removing a neighboring stage price.
- Targeted product-editing, finance, and compatibility tests: 34 passed.

# Current State
CODE_ONLY on `feature/tender-cost-precision`, based on `origin/test-server`. Kept separate from open PR #95, which contains a UI change. Owner authorized TEST delivery; PROD is not authorized.

# Next Step
Open the isolated PR to `test-server`, merge after checks, then verify the deployed SHA, health, and public TEST URL.
