"""Measured bounds in source text, and their OWL form. Domain-general.

Any text can state a quantity that constrains a kind: "an unmanned aircraft
weighing less than 55 pounds", "a dose not exceeding 4 g per day", "a
tolerance of at most 0.05 mm", "patients at least 18 years of age", "report
within 10 calendar days". Left in a definition's prose, such a bound is
invisible to the reasoner: it cannot classify a 2 lb aircraft as small or
flag a 6 g dose. This module

1. parses bounds from text deterministically (``parse``): value, unit,
   comparator, and the span they came from;
2. names the facet that encodes each comparator (``FACETS``) and the
   unit-specific datatype property that carries the value (``unit_property``);
3. lists the quantities in a passage that a proposal left unencoded
   (``unencoded``), which the construction linter reports as
   ``quantity-unencoded`` so a number never silently stays in prose.

The parser is a recall aid and a check, not the extractor: the proposer
decides which class a bound constrains and which quality it bounds; this
module makes sure the bound it states is the bound the text states.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass

# comparator -> XSD facet(s). 'range' and 'eq' use two facets.
FACETS = {"lt": ("maxExclusive",), "le": ("maxInclusive",), "gt": ("minExclusive",),
          "ge": ("minInclusive",), "eq": ("minInclusive", "maxInclusive"),
          "range": ("minInclusive", "maxInclusive")}
COMPARATORS = tuple(FACETS)

# canonical unit -> (surface forms, dimension). Longest forms are tried first.
UNITS: dict[str, tuple[tuple[str, ...], str]] = {
    # mass
    "pound": (("pounds", "pound", "lbs", "lb"), "mass"),
    "ounce": (("ounces", "ounce", "oz"), "mass"),
    "kilogram": (("kilograms", "kilogram", "kg"), "mass"),
    "gram": (("grams", "gram", "g"), "mass"),
    "milligram": (("milligrams", "milligram", "mg"), "mass"),
    "microgram": (("micrograms", "microgram", "µg", "μg", "mcg", "ug"), "mass"),
    "metric ton": (("metric tons", "tonnes", "tonne", "metric ton"), "mass"),
    # length
    "statute mile": (("statute miles", "statute mile", "sm"), "length"),
    "nautical mile": (("nautical miles", "nautical mile", "nmi", "nm"), "length"),
    "mile": (("miles", "mile", "mi"), "length"),
    "foot": (("feet", "foot", "ft"), "length"),
    "inch": (("inches", "inch", "in."), "length"),
    "kilometer": (("kilometres", "kilometers", "kilometre", "kilometer", "km"), "length"),
    "meter": (("metres", "meters", "metre", "meter", "m"), "length"),
    "centimeter": (("centimetres", "centimeters", "centimetre", "centimeter", "cm"), "length"),
    "millimeter": (("millimetres", "millimeters", "millimetre", "millimeter", "mm"), "length"),
    "micrometer": (("micrometres", "micrometers", "micrometre", "micrometer", "µm", "μm", "microns", "micron"), "length"),
    # speed
    "knot": (("knots", "knot", "kt", "kts"), "speed"),
    "mile per hour": (("miles per hour", "mile per hour", "mph"), "speed"),
    "kilometer per hour": (("kilometers per hour", "kilometres per hour", "km/h", "kph"), "speed"),
    "meter per second": (("meters per second", "metres per second", "m/s"), "speed"),
    # time
    "calendar day": (("calendar days", "calendar day"), "time"),
    "business day": (("business days", "business day", "working days", "working day"), "time"),
    "calendar month": (("calendar months", "calendar month"), "time"),
    "second": (("seconds", "second", "sec", "s"), "time"),
    "minute": (("minutes", "minute", "min"), "time"),
    "hour": (("hours", "hour", "hrs", "hr", "h"), "time"),
    "day": (("days", "day"), "time"),
    "week": (("weeks", "week", "wk"), "time"),
    "month": (("months", "month"), "time"),
    "year": (("years of age", "years old", "years", "year", "yr", "yrs"), "time"),
    # energy, power, force, pressure
    "foot-pound": (("foot-pounds", "foot-pound", "foot pounds", "ft-lb", "ft-lbs", "ft·lbf", "ft-lbf"), "energy"),
    "joule": (("joules", "joule", "J"), "energy"),
    "kilojoule": (("kilojoules", "kilojoule", "kJ"), "energy"),
    "calorie": (("kilocalories", "kilocalorie", "kcal", "calories", "calorie"), "energy"),
    "watt": (("watts", "watt", "W"), "power"),
    "kilowatt": (("kilowatts", "kilowatt", "kW"), "power"),
    "newton": (("newtons", "newton", "N"), "force"),
    "pascal": (("pascals", "pascal", "Pa"), "pressure"),
    "kilopascal": (("kilopascals", "kilopascal", "kPa"), "pressure"),
    "psi": (("pounds per square inch", "psi"), "pressure"),
    "millimeter of mercury": (("mmHg", "mm Hg"), "pressure"),
    # volume
    "liter": (("litres", "liters", "litre", "liter", "L"), "volume"),
    "milliliter": (("millilitres", "milliliters", "millilitre", "milliliter", "mL", "ml"), "volume"),
    "gallon": (("gallons", "gallon", "gal"), "volume"),
    # temperature
    "degree Celsius": (("degrees Celsius", "degree Celsius", "°C", "℃"), "temperature"),
    "degree Fahrenheit": (("degrees Fahrenheit", "degree Fahrenheit", "°F", "℉"), "temperature"),
    "kelvin": (("kelvin", "K"), "temperature"),
    # concentration, dose
    "milligram per kilogram": (("mg/kg", "milligrams per kilogram"), "dose"),
    "milligram per deciliter": (("mg/dL", "mg/dl", "milligrams per deciliter"), "concentration"),
    "millimole per liter": (("mmol/L", "mmol/l", "millimoles per liter"), "concentration"),
    "part per million": (("parts per million", "ppm"), "concentration"),
    "percent": (("percent", "per cent", "%"), "ratio"),
    # money
    "US dollar": (("US dollars", "U.S. dollars", "dollars", "dollar", "USD", "$"), "currency"),
    "euro": (("euros", "euro", "EUR", "€"), "currency"),
    "pound sterling": (("pounds sterling", "GBP", "£"), "currency"),
    # data
    "byte": (("bytes", "byte"), "information"),
    "megabyte": (("megabytes", "megabyte", "MB"), "information"),
    "gigabyte": (("gigabytes", "gigabyte", "GB"), "information"),
}
PREFIX_UNITS = {"$": "US dollar", "€": "euro", "£": "pound sterling"}

_WORDNUM = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
    "fifteen sixteen seventeen eighteen nineteen twenty".split())}
_WORDNUM.update({"thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
                 "eighty": 80, "ninety": 90, "hundred": 100, "a hundred": 100,
                 "one hundred": 100, "a thousand": 1000, "one thousand": 1000})

_NUM = r"(?P<num>(?:\d{1,3}(?:[,\u00a0\u202f ]\d{3})+(?!\d)|\d+)(?:\.\d+)?|\.\d+|" + "|".join(
    sorted((re.escape(w) for w in _WORDNUM), key=len, reverse=True)) + r")"

# comparator phrases, before the number ("less than 55 pounds") ...
_PRE = [
    ("le", r"not (?:more|greater|higher|larger) than|no (?:more|greater|higher|larger) than|"
           r"(?:does|do|shall|must|may) not exceed|not (?:to )?exceed(?:ing)?|not exceeding|at most|"
           r"up to(?: and including)?|a maximum of|maximum(?: of)?|max\.?|no later than|within|"
           r"cannot be (?:higher|more|greater) than|may not (?:be )?(?:higher|more|greater) than|≤|=<|<="),
    ("ge", r"not (?:less|fewer|lower|smaller) than|no (?:less|fewer|lower|smaller) than|at least|"
           r"a minimum of|minimum(?: of)?|min\.?|no earlier than|≥|=>|>="),
    ("lt", r"less than|fewer than|lower than|smaller than|below|under|<"),
    ("gt", r"more than|greater than|higher than|larger than|exceed(?:s|ing)?|in excess of|above|over|>"),
    ("eq", r"exactly|equal to|equals"),
]
# ... and after it ("0.55 pounds or less")
_POST = [("le", r"or less|or fewer|or lower|or below|or under|and (?:less|under|below)|maximum|max"),
         ("ge", r"or more|or greater|or higher|or above|or over|or older|and (?:more|over|above)|minimum|min")]


def _unit_alternation() -> str:
    forms = []
    for canon, (surfaces, _) in UNITS.items():
        forms += [(s, canon) for s in surfaces]
    forms.sort(key=lambda x: len(x[0]), reverse=True)
    return "|".join(re.escape(s) for s, _ in forms)


_UNIT_RX = _unit_alternation()
_SURFACE = {}
for _canon, (_surfaces, _dim) in UNITS.items():
    for _s in _surfaces:
        _SURFACE.setdefault(_s.lower(), _canon)
        _SURFACE.setdefault(_s, _canon)


@dataclass(frozen=True)
class Quantity:
    comparator: str            # lt | le | gt | ge | eq | range | none
    value: float
    unit: str                  # canonical unit name
    dimension: str
    value_high: float | None = None
    span: str = ""
    start: int = 0
    end: int = 0

    def facets(self) -> list[tuple[str, float]]:
        if self.comparator == "range":
            return [("minInclusive", self.value), ("maxInclusive", self.value_high)]
        if self.comparator in FACETS:
            fs = FACETS[self.comparator]
            return [(f, self.value) for f in fs]
        return []

    def as_dict(self) -> dict:
        return asdict(self)


def _to_number(s: str) -> float | None:
    s = s.strip().lower()
    if s in _WORDNUM:
        return float(_WORDNUM[s])
    try:
        return float(re.sub(r"[,\u00a0\u202f ]", "", s))
    except ValueError:
        return None


def _unit_for(surface: str) -> str | None:
    return _SURFACE.get(surface) or _SURFACE.get(surface.lower())


_CORE = re.compile(
    r"(?P<pre>" + "|".join(f"(?:{p})" for _, p in _PRE) + r")?\s*"
    r"(?P<prefix>[$€£])?\s*" + _NUM +
    r"(?:\s*(?:-|to|and|–)\s*(?P<prefix2>[$€£])?\s*(?P<num2>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?))?"
    r"(?:\s*(?:-|\s)?\s*(?P<unit>" + _UNIT_RX + r"))?(?![\w])"
    r"(?:\s*\((?P<paren>[^)]{1,40})\))?"
    r"\s*(?P<post>" + "|".join(f"(?:{p})" for _, p in _POST) + r")?",
    re.IGNORECASE)
_BETWEEN = re.compile(r"\bbetween\s+$", re.I)


def parse(text: str) -> list[Quantity]:
    """Every bounded or unbounded quantity with a recognised unit in ``text``.

    A bare number with no unit is skipped: without a unit it is usually a
    count, a section number or a date, and the gate cannot check it."""
    out: list[Quantity] = []
    for m in _CORE.finditer(text or ""):
        num = m.group("num")
        unit_surface = m.group("unit")
        prefix = m.group("prefix") or m.group("prefix2")
        unit = _unit_for(unit_surface) if unit_surface else (PREFIX_UNITS.get(prefix) if prefix else None)
        if not unit:
            continue
        # a single-letter or ambiguous unit needs the number right before it
        if unit_surface and len(unit_surface) <= 2 and not re.search(r"\d\s*-?\s*" + re.escape(unit_surface) + r"$",
                                                                      m.group(0).split("(")[0].rstrip(), re.I) and \
                not re.search(r"\d\s*" + re.escape(unit_surface), m.group(0), re.I):
            continue
        v = _to_number(num)
        if v is None:
            continue
        comp = "none"
        if m.group("pre"):
            pre = m.group("pre").lower()
            comp = next(c for c, p in _PRE if re.fullmatch(p, pre, re.I))
        elif m.group("post"):
            comp = next(c for c, p in _POST if re.fullmatch(p, m.group("post"), re.I))
        if comp == "none":
            back = (text or "")[max(0, m.start() - 40):m.start()]
            for c, p in _PRE:
                if re.search(rf"(?:{p})\s+(?:the\s+)?(?:previous|preceding|last|next|first|following|period of|total of|distance of)?\s*$",
                             back, re.I):
                    comp = c
                    break
        v2 = _to_number(m.group("num2")) if m.group("num2") else None
        if v2 is not None and _BETWEEN.search(text[max(0, m.start() - 12):m.start()]):
            comp = "range"
        elif v2 is not None and comp == "none":
            comp = "range"
        else:
            v2 = v2 if comp == "range" else None
        dim = UNITS[unit][1]
        out.append(Quantity(comp, v, unit, dim, v2, m.group(0).strip(), m.start(), m.end()))
    return out


def plural(unit: str) -> str:
    irregular = {"foot": "feet", "foot-pound": "foot-pounds", "inch": "inches", "US dollar": "US dollars",
                 "degree Celsius": "degrees Celsius", "degree Fahrenheit": "degrees Fahrenheit",
                 "mile per hour": "miles per hour", "kilometer per hour": "kilometers per hour",
                 "meter per second": "meters per second", "percent": "percent", "psi": "psi",
                 "kelvin": "kelvin", "pound sterling": "pounds sterling", "part per million": "parts per million",
                 "millimeter of mercury": "millimeters of mercury",
                 "milligram per kilogram": "milligrams per kilogram",
                 "milligram per deciliter": "milligrams per deciliter",
                 "millimole per liter": "millimoles per liter"}
    return irregular.get(unit, unit + "s")


def unit_property(unit: str) -> tuple[str, str]:
    """(local name, label) of the functional datatype property that carries
    a value in ``unit``: ('hasValueInPounds', 'has value in pounds')."""
    label = f"has value in {plural(unit)}"
    local = "hasValueIn" + "".join(w[:1].upper() + w[1:] for w in re.split(r"[\s\-/]+", plural(unit)) if w)
    local = re.sub(r"[^A-Za-z0-9_]", "", local)
    return local, label


def unencoded(span: str, encoded: list[tuple[float, str]], bounded_only: bool = False) -> list[Quantity]:
    """Quantities in ``span`` whose (value, unit) is not among ``encoded``.
    A bounded one (comparator found) is a bound the proposal dropped; an
    unbounded one may be a bound whose comparator is phrased further away,
    or a plain measurement, and is reported for review."""
    have = {(round(v, 9), u) for v, u in encoded}
    return [q for q in parse(span)
            if (round(q.value, 9), q.unit) not in have
            and (q.comparator != "none" or not bounded_only)]


_COMPARATOR_WORDS = {"lt": "less than", "le": "at most", "gt": "more than", "ge": "at least",
                     "eq": "exactly", "range": "between", "none": "no comparator stated"}


def stated_block(*texts: str) -> str:
    """The ``STATED QUANTITIES`` prompt block for a claim (SPEC-extraction-
    precision 4.1): every quantity the parser finds in ``texts`` (the claim's
    verified quote, its sentence, its paraphrase), deduplicated, so the
    proposer places bounds it was shown instead of ones it must notice.
    Empty string when there are none, so prompts for unquantified claims stay
    byte-identical (prompt cache preserved)."""
    seen, lines = set(), []
    for t in texts:
        for q in parse(t or ""):
            key = (q.comparator, round(q.value, 9), q.unit,
                   None if q.value_high is None else round(q.value_high, 9))
            if key in seen:
                continue
            seen.add(key)
            val = f"{q.value:g}" + (f" to {q.value_high:g}" if q.value_high is not None else "")
            lines.append(f"- \"{q.span}\": comparator {q.comparator} ({_COMPARATOR_WORDS[q.comparator]}), "
                         f"value {val}, unit '{q.unit}' ({q.dimension})")
    if not lines:
        return ""
    return ("\nSTATED QUANTITIES (parsed from the source text; encode each bounded one as a "
            "quantity_constraints entry on the class it constrains, per rule 21; one with no "
            "comparator is a measurement, or a bound whose comparator is phrased elsewhere):\n"
            + "\n".join(lines) + "\n")
