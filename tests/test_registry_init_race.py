"""The registry is built once, even when many requests arrive at boot.

Regression: after a restart, live-UML event streams reconnected at once and
each request found ``_registry is None``, so each started its own full load of
the ontology library; the copies exhausted the server's memory.
"""
import threading
import time

from app import orchestrator


def test_concurrent_first_calls_build_registry_once(monkeypatch):
    built = []

    class SlowRegistry:
        def __init__(self, **kw):
            time.sleep(0.2)          # loading the library takes a while
            built.append(self)

    monkeypatch.setattr(orchestrator, "OntologyRegistry", SlowRegistry)
    monkeypatch.setattr(orchestrator, "_registry", None)
    monkeypatch.setattr(orchestrator.config, "active_ontology_name", lambda: "x")

    start = threading.Barrier(8)
    got = []

    def hit():
        start.wait()
        got.append(orchestrator._get_registry())

    threads = [threading.Thread(target=hit) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(built) == 1
    assert len(got) == 8 and all(r is built[0] for r in got)
