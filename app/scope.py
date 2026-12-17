"""Per-request / per-job scope: whose library, which ontology, whose key.

The orchestrator was built around one global registry with one global
"active" ontology. Two members feeding at once, or a guest working in a
private scratch library, need each request and each runner thread to carry
its own answer to three questions:

* which registry (the shared member library, or a guest's private one);
* which ontology in it is "active" for this caller;
* which Anthropic key pays (None = the owner key from config).

These live in ContextVars. Flask request threads set them in
``before_request`` and reset them in ``teardown_request``; job-runner
threads set them once at thread start from the job's binding. When nothing
is set (CLI, tests, legacy paths) every accessor falls back to the global
registry and its on-disk active.txt, exactly as before.
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Optional

MEMBER = "member"
GUEST = "guest"


@dataclass(frozen=True)
class Scope:
    kind: str                       # MEMBER | GUEST
    user_id: Optional[int] = None
    registry: Any = None            # OntologyRegistry; None = global library
    api_key: Optional[str] = None   # None = owner key (members)


_scope: ContextVar[Optional[Scope]] = ContextVar("bfo_scope", default=None)
# Name of the ontology that is "active" for the current caller. Consulted by
# OntologyRegistry.active_name()/active_manager() before the registry's own
# global active name.
active_override: ContextVar[Optional[str]] = ContextVar(
    "bfo_active_override", default=None)


def current() -> Optional[Scope]:
    return _scope.get()


def is_guest() -> bool:
    s = _scope.get()
    return s is not None and s.kind == GUEST


def bind(scope: Optional[Scope], active: Optional[str] = None):
    """Set scope + active override; returns tokens for ``unbind``."""
    return (_scope.set(scope), active_override.set(active))


def unbind(tokens) -> None:
    s_tok, a_tok = tokens
    active_override.reset(a_tok)
    _scope.reset(s_tok)
