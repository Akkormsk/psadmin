"""One registration point for procurement data providers.

An adapter owns upstream semantics, settings, planning and normalization.
The controller owns execution, resource allocation, scheduling and telemetry.
No request is made by importing the registry or rendering settings.
"""
from dataclasses import dataclass
from functools import lru_cache
from importlib import import_module

@dataclass(frozen=True)
class Setting:
    name: str
    label: str
    kind: str
    default: object
    choices: tuple = ()
    required: bool = False
    minimum: int = 1
    maximum: int = 365
    help: str = ""

@dataclass(frozen=True)
class Policy:
    limits: tuple = ()  # (rolling seconds, maximum requests); only verified limits
    poll_interval: float = 60
    # Unknown quotas are not treated as unlimited parallel work.
    serial_until_verified: bool = False
    @property
    def rate(self):
        return min((limit/seconds for seconds,limit in self.limits),default=None)

# Adding a provider means adding its module here; no controller or template edits.
ADAPTER_MODULES=("tender_selection.intake_adapters.eis","tender_selection.intake_adapters.eat")

@lru_cache(maxsize=1)
def adapters():
    result=tuple(import_module(path).Adapter() for path in ADAPTER_MODULES)
    keys=[a.key for a in result]
    if len(set(keys))!=len(keys) or any(not k or len(k)>12 for k in keys):
        raise ValueError("invalid source registry")
    fields=[s.name for a in result for s in a.settings()]
    if len(fields)!=len(set(fields)):
        raise ValueError("duplicate source settings")
    return result

def adapter_for(key):
    return next(a for a in adapters() if a.key==key)

def source_choices():
    return [(a.key,a.label) for a in adapters()]

def selected(scope,key):
    return key in scope.get("sources",["eis"])

def scope_defaults():
    result={"sources":["eis"]}
    for a in adapters():
        result.update(a.defaults())
    return result
