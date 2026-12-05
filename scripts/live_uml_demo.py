"""Drive the live UML view without an LLM: create a small ontology and commit
hand-written proposals to it one at a time through the real /commit gate
(construction linter, HermiT), pausing between commits so the diagram can be
watched growing at /uml.

    python scripts/live_uml_demo.py                 # server on localhost:5000
    python scripts/live_uml_demo.py --delay 4 --base http://koeppybox:5000

It creates (or reuses) the ontology ``LiveUMLDemo`` and makes it active, so
the viewer in "active" mode follows it. Delete it afterwards from the
workbench, or with DELETE /ontologies/LiveUMLDemo.
"""
from __future__ import annotations

import argparse
import sys
import time

import requests

NAME = "LiveUMLDemo"


def ent(label, bfo, bfo_label, parent=None, kind="class", definition=None):
    return {
        "label": label, "iri_suggestion": f"working:{label}", "bfo_type": bfo,
        "bfo_label": bfo_label, "kind": kind,
        "parent_class": parent or f"bfo:{bfo}",
        "rationale": "live UML demo",
        # genus-differentia (PC-14): the genus is the parent class
        "definition": definition or (
            f"A {parent.split(':')[-1]} that is a {label}." if parent and parent.startswith("working:")
            else f"A {bfo_label.lower()} that is a {label}."),
    }


def rel(s, p, o, q="some"):
    return {"s": f"working:{s}", "p": p, "o": f"working:{o}",
            "rationale": "live UML demo", "quantifier": q}


# A short build of a contract-law fragment, in the order an extraction might
# meet it: first the parties and the instrument, then the positions, then the
# acts that create and discharge them.
STEPS = [
    ("A contracting party is a person who bears the role of party to a contract.",
     [ent("Person", "BFO_0000040", "Material entity"),
      ent("PartyRole", "BFO_0000023", "Role")],
     [rel("Person", "BFO_0000196", "PartyRole")]),
    ("A contract document is an information artifact that records an agreement.",
     [ent("Agreement", "BFO_0000031", "Generically dependent continuant"),
      ent("ContractDocument", "BFO_0000040", "Material entity")],
     []),
    ("An agreement is concretized by the pattern of ink on the contract document.",
     [ent("AgreementPattern", "BFO_0000019", "Quality")],
     [rel("AgreementPattern", "BFO_0000059", "Agreement"),
      rel("AgreementPattern", "BFO_0000197", "ContractDocument")]),
    ("Contract formation is a process in which persons participate as parties.",
     [ent("ContractFormation", "BFO_0000015", "Process")],
     [rel("ContractFormation", "BFO_0000057", "Person")]),
    ("Offer and acceptance are parts of contract formation.",
     [ent("Offer", "BFO_0000015", "Process"),
      ent("Acceptance", "BFO_0000015", "Process")],
     [rel("Offer", "BFO_0000132", "ContractFormation"),
      rel("Acceptance", "BFO_0000132", "ContractFormation")]),
    ("A contractual duty is a disposition of a party to perform.",
     [ent("ContractualDuty", "BFO_0000016", "Disposition")],
     [rel("ContractualDuty", "BFO_0000197", "Person")]),
    ("A payment duty is a contractual duty to transfer money.",
     [ent("PaymentDuty", "BFO_0000016", "Disposition", parent="working:ContractualDuty")],
     []),
    ("A delivery duty is a contractual duty to deliver goods.",
     [ent("DeliveryDuty", "BFO_0000016", "Disposition", parent="working:ContractualDuty")],
     []),
    ("Performance is a process that realizes a contractual duty.",
     [ent("Performance", "BFO_0000015", "Process")],
     [rel("Performance", "BFO_0000055", "ContractualDuty")]),
    ("Payment is a performance that realizes a payment duty.",
     [ent("Payment", "BFO_0000015", "Process", parent="working:Performance")],
     [rel("Payment", "BFO_0000055", "PaymentDuty")]),
    ("A breach is a process in which a party with a duty fails to perform.",
     [ent("Breach", "BFO_0000015", "Process")],
     [rel("Breach", "BFO_0000057", "Person")]),
    ("A remedy is a court's order that follows a breach.",
     [ent("Remedy", "BFO_0000031", "Generically dependent continuant"),
      ent("DamagesAward", "BFO_0000031", "Generically dependent continuant",
          parent="working:Remedy")],
     []),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:5000")
    ap.add_argument("--delay", type=float, default=3.0)
    args = ap.parse_args()
    s = requests.Session()
    b = args.base.rstrip("/")

    r = s.get(f"{b}/ontologies", timeout=30).json()
    names = [o.get("name", o) if isinstance(o, dict) else o for o in r.get("ontologies", [])]
    if NAME not in names:
        r = s.post(f"{b}/ontologies", json={
            "name": NAME, "description": "Live UML demo: a contract-law fragment"}, timeout=120)
        print("create:", r.status_code, r.text[:200])
    r = s.post(f"{b}/ontologies/{NAME}/activate", timeout=120)
    print("activate:", r.status_code)
    print(f"open {b}/uml and watch; committing {len(STEPS)} proposals "
          f"{args.delay:g}s apart")

    ok = 0
    for i, (text, entities, relations) in enumerate(STEPS, 1):
        pid = f"prop_demo{int(time.time())}{i:02d}"
        proposal = {"proposal_id": pid, "session_id": "live_uml_demo", "utterance": text,
                    "entities": entities, "relations": relations,
                    "rationale_summary": "live UML demo"}
        r = s.post(f"{b}/commit", json={"proposal_id": pid, "session_id": "live_uml_demo",
                                        "proposal": proposal, "user_decision": "accept"},
                   timeout=300)
        verdict = r.json().get("status", r.status_code)
        ok += verdict == "committed"
        print(f"[{i:2d}/{len(STEPS)}] {verdict:<24} {text}")
        if verdict != "committed":
            print("        ", r.text[:300])
        time.sleep(args.delay)
    print(f"done: {ok}/{len(STEPS)} committed")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
