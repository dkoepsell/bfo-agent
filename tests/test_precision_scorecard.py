"""scripts/precision_scorecard.py on a non-legal source: a clinical passage
with a defined term, a temperature threshold, a dose limit and two numbered
sections. The scorer must grade it with the same machinery as Part 107."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import precision_scorecard as ps  # noqa: E402

SOURCE = """Section 1 Definitions
Fever means a body temperature above 38 °C.
Section 2 Dosing
The adult dose of paracetamol must not exceed 4 g in 24 hours.
"""

GOOD = """@prefix : <http://ex.org/clin#> . @prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> . @prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
@prefix obo: <http://purl.obolibrary.org/obo/> . @prefix dct: <http://purl.org/dc/terms/> .
:BodyTemperature a owl:Class ; rdfs:label "body temperature" ; rdfs:subClassOf obo:BFO_0000019 ; dct:source "Section 1" .
:Fever a owl:Class ; rdfs:label "fever" ; obo:IAO_0000115 "A condition with body temperature above 38 °C." ; dct:source "Section 1" ;
  owl:equivalentClass [ a owl:Restriction ; owl:onProperty obo:BFO_0000196 ; owl:someValuesFrom [ a owl:Class ; owl:intersectionOf ( :BodyTemperature
    [ a owl:Restriction ; owl:onProperty :hasValueInDegreesCelsius ; owl:someValuesFrom [ a rdfs:Datatype ; owl:onDatatype xsd:decimal ; owl:withRestrictions ( [ xsd:minExclusive "38"^^xsd:decimal ] ) ] ] ) ] ] .
:AdultParacetamolDose a owl:Class ; rdfs:label "adult paracetamol dose" ; dct:source "Section 2" ;
  rdfs:subClassOf [ a owl:Restriction ; owl:onProperty :hasValueInGrams ; owl:someValuesFrom [ a rdfs:Datatype ; owl:onDatatype xsd:decimal ; owl:withRestrictions ( [ xsd:maxInclusive "4"^^xsd:decimal ] ) ] ] .
:hasValueInDegreesCelsius a owl:DatatypeProperty . :hasValueInGrams a owl:DatatypeProperty .
"""

# the same content with the bounds left in prose, a primitive 'fever', and the
# dose credited to Section 1, which does not mention it
BAD = """@prefix : <http://ex.org/clin#> . @prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> . @prefix obo: <http://purl.obolibrary.org/obo/> .
@prefix dct: <http://purl.org/dc/terms/> .
:Fever a owl:Class ; rdfs:label "fever" ; obo:IAO_0000115 "A body temperature above 38 °C." ; dct:source "Section 1" .
:AdultParacetamolDose a owl:Class ; rdfs:label "adult paracetamol dose" ; rdfs:comment "not more than 4 g" ; dct:source "Section 1" .
"""

GOLD = {
    "units": [{"id": "Section 1", "key": "1"}, {"id": "Section 2", "key": "2"}],
    "definitions": [{"term": "fever", "source": "Section 1", "key": "1"}],
    "equivalences": ["fever"],
    "quantities": [
        {"term": "fever", "quality": "body temperature", "comparator": "gt", "value": 38, "unit": "degree Celsius", "section": "Section 1"},
        {"term": "adult paracetamol dose", "quality": "mass", "comparator": "le", "value": 4, "unit": "gram", "section": "Section 2"}],
}


def _run(tmp_path, ttl):
    f = tmp_path / "run.ttl"
    f.write_text(ttl)
    g = tmp_path / "gold.json"
    g.write_text(json.dumps(GOLD))
    s = tmp_path / "src.txt"
    s.write_text(SOURCE)
    return ps.score(str(f), str(g), source=str(s))


def test_good_run_scores_full(tmp_path):
    card = _run(tmp_path, GOOD)
    assert card["units"]["recall"] == 1.0
    assert card["definitions"]["source_accuracy"] == 1.0
    assert card["equivalence"]["recall"] == 1.0
    assert card["numeric"]["facet_accuracy"] == 1.0
    assert card["attribution"]["accuracy"] == 1.0
    assert "positions" not in card          # no legal sections in a clinical gold
    assert card["precision_index"] == 1.0


def test_bad_run_is_penalized_for_each_defect(tmp_path):
    card = _run(tmp_path, BAD)
    assert card["equivalence"]["recall"] == 0.0
    assert card["numeric"]["value_recall"] == 0.0 and card["numeric"]["text_only"] == 2
    assert card["attribution"]["accuracy"] < 1.0
    assert any(f["class"] == "adult paracetamol dose" for f in card["attribution"]["failures"])
    assert card["precision_index"] < 0.6
