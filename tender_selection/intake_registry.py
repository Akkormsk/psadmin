"""One registration point for procurement data providers.

An adapter owns upstream semantics, settings, planning and normalization.
The controller owns execution, resource allocation, scheduling and telemetry.
No request is made by importing the registry or rendering settings.
"""
from dataclasses import dataclass
from functools import lru_cache
from copy import deepcopy
from typing import Protocol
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
    pressure_errors: tuple = ()
    @property
    def rate(self):
        return min((limit/seconds for seconds,limit in self.limits),default=None)

class AdapterContract(Protocol):
    key: str
    label: str
    policy: Policy
    description: str
    default_selected: bool
    def settings(self) -> tuple[Setting,...]: ...
    def defaults(self) -> dict: ...
    def authorized(self,controller) -> bool: ...
    def prepare(self,config,now): ...
    def plan(self,config,scope,now,context,previous): ...
    def manual_plan(self,config,scope,at,context,previous): ...
    def manual_cells(self,scope,context,plan): ...
    def manual_next(self,scope,now,context,plan,attempted): ...
    def cells(self,scope): ...
    def next_task(self,scope,now,context): ...
    def claim(self,cell): ...
    def execute(self,cell,rule) -> dict: ...
    def finish(self,cell,result): ...
    def recover(self,now): ...
    def fatal(self,result) -> bool: ...
    def scope_query(self,query,scope): ...
    def accepts(self,facts,scope) -> bool: ...
    def status_description(self,scope) -> str: ...
    def legacy_report(self,config,values) -> dict: ...

# Adding a provider means adding its module here; no controller or template edits.
ADAPTER_MODULES=("tender_selection.intake_adapters.eis","tender_selection.intake_adapters.eat")

@lru_cache(maxsize=1)
def adapters():
    result=tuple(import_module(path).Adapter() for path in ADAPTER_MODULES)
    required=("settings","defaults","authorized","prepare","plan","manual_plan","manual_cells","manual_next","cells","next_task","claim","execute","finish","recover","fatal","scope_query","accepts","status_description","legacy_report")
    for a in result:
        if any(not callable(getattr(a,name,None)) for name in required):raise TypeError("incomplete adapter: "+a.key)
        if a.policy.poll_interval<=0 or any(s<=0 or n<=0 for s,n in a.policy.limits):raise ValueError("invalid provider policy: "+a.key)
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
    return key in scope.get("sources",[a.key for a in adapters() if a.default_selected])

def scope_defaults():
    result={"sources":[a.key for a in adapters() if a.default_selected]}
    for a in adapters():
        result.update(deepcopy(a.defaults()))
    return result
