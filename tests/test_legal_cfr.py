"""CFR ingestion: eCFR XML keeps its section headings, "§ 107.31" opens its
own locator, and the act is recognised as a CFR part."""
from app.legal_source import detect_act, detect_format, split_units, to_text

ECFR = '''<?xml version="1.0" encoding="UTF-8"?>
<DIV5 N="107" TYPE="PART" hierarchy_metadata='{"title":"14","part":"107","citation":"14 CFR Part 107"}'>
<HEAD>PART 107—SMALL UNMANNED AIRCRAFT SYSTEMS</HEAD>
<AUTH><HED>Authority:</HED><PSPACE>49 U.S.C. 106(f), 40101 note, 40103(b), 44701(a)(5), 44807.</PSPACE></AUTH>
<DIV6 N="A" TYPE="SUBPART"><HEAD>Subpart A—General</HEAD>
<DIV8 N="§ 107.3" TYPE="SECTION"><HEAD>§ 107.3 Definitions.</HEAD>
<P>The following definitions apply to this part.</P>
<P><I>Small unmanned aircraft</I> means an unmanned aircraft weighing less than 55 pounds on takeoff, including everything that is on board or otherwise attached to the aircraft.</P>
</DIV8>
<DIV8 N="§ 107.5" TYPE="SECTION"><HEAD>§ 107.5 [Reserved]</HEAD></DIV8>
<DIV8 N="§ 107.9" TYPE="SECTION"><HEAD>§ 107.9 Safety event reporting.</HEAD>
<P>No later than 10 calendar days after an operation that meets the criteria in either paragraph (a) or (b) of this section, a remote pilot in command must report to the FAA.</P>
<P>(a) Serious injury to any person or any loss of consciousness; or</P>
</DIV8>
</DIV6>
<DIV6 N="B" TYPE="SUBPART"><HEAD>Subpart B—Operating Rules</HEAD>
<DIV8 N="§ 107.31" TYPE="SECTION"><HEAD>§ 107.31 Visual line of sight aircraft operation.</HEAD>
<P>(a) With vision that is unaided by any device other than corrective lenses, the remote pilot in command must be able to see the unmanned aircraft.</P>
</DIV8>
</DIV6>
</DIV5>'''


def test_ecfr_detected_and_headings_kept():
    assert detect_format(ECFR) == "ecfr"
    text, fmt = to_text(ECFR)
    assert fmt == "ecfr"
    lines = text.splitlines()
    assert "14 CFR Part 107" in lines[0]
    for h in ("§ 107.3 Definitions.", "§ 107.9 Safety event reporting.",
              "§ 107.31 Visual line of sight aircraft operation."):
        assert h in lines


def test_each_section_gets_its_own_locator():
    text, _ = to_text(ECFR)
    units = split_units(text, "14 CFR 107", "Small Unmanned Aircraft Systems")
    locs = [u.locator for u in units]
    assert any(l == "sec_107.3" for l in locs)
    assert any(l.startswith("sec_107.9") for l in locs)
    assert "sec_107.31/pnt_a" in locs
    defn = next(u for u in units if "55 pounds" in u.text)
    assert defn.locator == "sec_107.3" and defn.kind == "definition"
    report = next(u for u in units if "10 calendar days" in u.text)
    assert report.locator == "sec_107.9"


def test_cfr_act_detected():
    text, _ = to_text(ECFR)
    assert detect_act(text) == ("14 CFR 107", "14 CFR Part 107")
    # plain text with only the part heading still yields a CFR id
    act_id, title = detect_act("PART 107—SMALL UNMANNED AIRCRAFT SYSTEMS\n§ 107.1 Applicability.")
    assert act_id == "CFR 107" and title.startswith("PART 107")


def test_whole_number_sections_unchanged():
    units = split_units("§ 164 Scope.\n(a) This section applies.\n§ 165 Other.\nText.")
    assert [u.locator for u in units] == ["sec_164/pnt_a", "sec_165"]


def test_eu_detection_unaffected():
    assert detect_act("Regulation (EU) 2016/679 of the European Parliament")[0] == "32016R0679"
