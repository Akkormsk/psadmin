"""Run through manage.py shell on updated PROD, after every source consumer is upgraded."""
from tender_selection.intake_shared_budget import activate,ready
activate()
assert ready()
print("Shared EIS rolling budget active")
