"""Canonical molecular formulas, so a typed formula and a formula computed from SMILES compare equal.

    smiles_formula("CC(=O)O.[Na+].[Cl-]")  -> "C2H4O2ClNa"   (RDKit total over all fragments, RDKit order)
    normalize_formula("2C12H12N2O5.Fe")    -> "C24H24FeN4O10"  (what smiles_formula gives for that molecule)
    normalize_formula("H₂O")               -> "H2O"
    normalize_formula("CH3COOH")           -> "C2H4O2"   (repeated elements are summed)
    normalize_formula("Ca(OH)2")           -> "CaH2O2"

Both functions return the same canonical form, so index time (smiles_formula) and query time (normalize_formula) use one
representation. Rules: RDKit's order (C, H, then other elements A-Z; carbon-free formulas also put H first), count 1 omitted,
components separated by '.' or '·' are summed after their leading multiplier, charges are summed and appended as RDKit does
('+', '-', '+2', '-3'). Isotope labels are not supported: a bracketed isotope returns None.

normalize_formula returns None when the text is not a formula (unknown element, unbalanced brackets, decimal multipliers,
anything left over), so callers can skip the exact-match leg instead of searching for garbage.
"""
import re
from collections import Counter
from rdkit import Chem, RDLogger
from rdkit.Chem.rdMolDescriptors import CalcMolFormula

RDLogger.DisableLog("rdApp.*")
_PT = Chem.GetPeriodicTable()
_SUB = {c: str(i) for i, c in enumerate("₀₁₂₃₄₅₆₇₈₉")}
_SUP = {c: str(i) for i, c in enumerate("⁰¹²³⁴⁵⁶⁷⁸⁹")} | {"⁻": "-", "⁺": "+"}
_MAP = str.maketrans(_SUB | _SUP | {"·": ".", "•": ".", "−": "-", "–": "-", "×": "*", "[": "(", "]": ")", "{": "(", "}": ")"})
_CHARGE = re.compile(r"^(?P<body>.*?)(?P<sign>[+-])(?P<n>\d*)$")
_MARKED = [(re.compile(r"([⁰¹²³⁴⁵⁶⁷⁸⁹]+)([⁺⁻])"), lambda m: m.group(2) + m.group(1)),   # Fe³⁺ -> Fe⁺3 (then mapped to Fe+3)
           (re.compile(r"\^(\d+)([+-])"), lambda m: m.group(2) + m.group(1)),     # Fe^3+  -> Fe+3
           (re.compile(r"\((\d+)([+-])\)"), lambda m: m.group(2) + m.group(1))]  # Fe(3+) -> Fe+3
_ELEM = re.compile(r"[A-Z][a-z]?")


def _is_element(sym):
    try:
        return _PT.GetAtomicNumber(sym) > 0
    except Exception:
        return False


def _parse_body(s):
    """'Ca(OH)2' -> Counter; None if malformed. Nested groups allowed."""
    stack, cur, i = [], Counter(), 0
    while i < len(s):
        ch = s[i]
        if ch == "(":
            stack.append(cur); cur = Counter(); i += 1
        elif ch == ")":
            if not stack: return None
            i += 1
            m = re.match(r"\d+", s[i:]); n = int(m.group()) if m else 1
            i += len(m.group()) if m else 0
            inner, cur = cur, stack.pop()
            for k, v in inner.items(): cur[k] += v * n
        else:
            m = _ELEM.match(s, i)
            if not m or not _is_element(m.group()): return None
            sym = m.group(); i = m.end()
            d = re.match(r"\d+", s[i:]); n = int(d.group()) if d else 1
            i += len(d.group()) if d else 0
            cur[sym] += n
    return None if stack else cur


def _hill(counts, charge):
    if not counts: return None
    # RDKit order: C first when present, then H, then everything else A-Z (so no-carbon formulas read H4FeO2, not FeH4O2)
    order = [k for k in ("C", "H") if k in counts] + sorted(k for k in counts if k not in ("C", "H"))
    out = "".join(k + (str(counts[k]) if counts[k] != 1 else "") for k in order if counts[k] > 0)
    if charge: out += ("+" if charge > 0 else "-") + (str(abs(charge)) if abs(charge) != 1 else "")
    return out or None


def normalize_formula(text):
    if not isinstance(text, str): return None
    t = text.replace(" ", "").replace("\u00a0", "")
    for pat, fn in _MARKED: t = pat.sub(fn, t)           # charges written with a marker: Fe³⁺, Fe^3+, Fe(3+)
    s = t.replace("^", "").translate(_MAP)
    if not s or "[" in text and re.search(r"\[\d", text): return None            # [13C]-style isotope labels
    total, charge = Counter(), 0
    for part in s.split("."):
        if not part: return None
        m = re.match(r"^(\d+)(?=[A-Z(])", part)                                  # leading multiplier: 2C12H12N2O5
        mult = int(m.group(1)) if m else 1
        part = part[m.end():] if m else part
        c = 0
        mc = _CHARGE.match(part)
        if mc:
            c = (1 if mc.group("sign") == "+" else -1) * (int(mc.group("n")) if mc.group("n") else 1); part = mc.group("body")
        counts = _parse_body(part)
        if not counts: return None
        for k, v in counts.items(): total[k] += v * mult
        charge += c * mult
    return _hill(total, charge)


def smiles_formula(smiles):
    """RDKit formula of a SMILES, or None if RDKit cannot parse it. RDKit order, summed over fragments."""
    try:
        m = Chem.MolFromSmiles(smiles)
        return CalcMolFormula(m) if m else None
    except Exception:
        return None
