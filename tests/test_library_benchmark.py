"""Library-matching benchmark on FTIR-Plastics (Zenodo 10736650, CC BY 4.0; validation_data/, git-ignored).

6,000 labelled %T spectra of PET, HDPE, LDPE, PP, PS and PVC at 4 and 8 cm-1. Many labels are recycling
categories, not pure polymers ("PS" holds PP, SAN/ABS and PMMA pieces; "PVC" holds styrenics), so each label
is first checked with textbook diagnostic bands that do not use the matcher; only spectra that pass are
scored. Filled samples (talc, chalk) count as right when the filler is named first.

Held-out split: odd sample numbers (the matcher constants were tuned on even ones only). Recorded on
2026-12-23, original -> improved matcher: 4 cm-1 top-1 0.892 -> 0.978, confident-wrong 0.094 -> 0.018;
8 cm-1 top-1 0.840 -> 0.922, confident-wrong 0.152 -> 0.070. The thresholds below sit just under the
improved values, so a regression fails the test. Runtime about 3 minutes."""
import csv
import os

import numpy as np
import pytest

import ftir_analysis as fa
import validation_lab as vl

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(APP_DIR, "validation_data", "zenodo_ftir_plastics_full")
DB_PATH = os.path.join(APP_DIR, "database", "ftir_reference_db.json")
PER_CLASS = 50
TRUE = {"PET": {"Polyethylene Terephthalate (PET)"},
        "HDPE": {"Polyethylene (PE)", "Low-Density Polyethylene (LDPE, branched)"},
        "LDPE": {"Low-Density Polyethylene (LDPE, branched)", "Polyethylene (PE)"},
        "PP": {"Polypropylene (PP)"}, "PS": {"Polystyrene (PS)"}, "PVC": {"Polyvinyl Chloride (PVC)"}}
FILLER = {"talc": "Talc (Mg3Si4O10(OH)2)", "chalk": "Calcium Carbonate (CaCO3, calcite)"}


def _has(pk, centre, tol, rel):
    return any(abs(p["x"] - centre) <= tol and p["r"] >= rel for p in pk)


def verify_label(x, y, polymer):
    """(label confirmed by diagnostic bands, filler or None). Independent of the matcher."""
    pk = fa.detect_peaks(x, y, mode="transmittance", prominence_frac=0.01)
    top = max([p["prominence"] for p in pk] or [1.0])
    pk = [dict(p, r=p["prominence"] / top) for p in pk]
    arom = _has(pk, 698, 5, 0.1) and _has(pk, 757, 8, 0.05) and _has(pk, 1493, 5, 0.03)
    nitrile, carbonyl = _has(pk, 2236, 6, 0.01), _has(pk, 1730, 15, 0.08)
    pp = _has(pk, 1376, 5, 0.1) and _has(pk, 2950, 8, 0.05) and _has(pk, 973, 5, 0.03)
    pe = _has(pk, 2915, 8, 0.2) and _has(pk, 2848, 6, 0.2) and _has(pk, 1465, 8, 0.1) and _has(pk, 719, 5, 0.05)
    pvc = (_has(pk, 615, 15, 0.05) or _has(pk, 690, 15, 0.05)) and _has(pk, 1428, 12, 0.03)
    pet = _has(pk, 1715, 10, 0.3) and _has(pk, 1245, 15, 0.2) and _has(pk, 1095, 12, 0.2) and _has(pk, 723, 6, 0.2)
    ok = {"PS": arom and not nitrile and not carbonyl and not pp, "PP": pp and not arom,
          "HDPE": pe and not pp and not arom, "LDPE": pe and not arom, "PVC": pvc and not arom and not pp,
          "PET": pet}[polymer]
    filler = ("talc" if _has(pk, 1015, 15, 0.15) and _has(pk, 669, 5, 0.03) else
              "chalk" if _has(pk, 873, 5, 0.05) and _has(pk, 1415, 25, 0.1) and _has(pk, 712, 3, 0.01) else None)
    return ok, filler


def run(csv_name):
    path = os.path.join(DATA, csv_name)
    if not os.path.exists(path):
        pytest.skip(f"{csv_name} not downloaded (see validation_data/zenodo_ftir_plastics_full/SOURCE.md)")
    db = fa.load_database(DB_PATH)
    csv.field_size_limit(10 ** 9)
    count, right, confident_wrong, n = {}, 0, 0, 0
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = csv.reader(f)
        next(rows)
        for row in rows:
            polymer = row[1]
            if int(row[3]) % 2 == 0 or count.get(polymer, 0) >= PER_CLASS:
                continue
            count[polymer] = count.get(polymer, 0) + 1
            v = np.array(row[6:], dtype=float)
            x, y = v[0::2], v[1::2]
            order = np.argsort(x)
            x, y = x[order], y[order]
            ok, filler = verify_label(x, y, polymer)
            if not ok:
                continue
            p = vl.predict(vl.default_peaks(x, y, "transmittance"), db, 10.0,
                           spectral_range=(float(x.min()), float(x.max())))
            good = bool(p["ranked"]) and p["ranked"][0] in TRUE[polymer] | ({FILLER[filler]} if filler else set())
            n += 1
            right += good
            confident_wrong += (not good) and p["tier"] in ("Strong", "Moderate")
    return right / n, confident_wrong / n, n


@pytest.mark.parametrize("csv_name, min_top1, max_conf_wrong", [
    ("FTIR_PLASTIC_c4.csv", 0.96, 0.03),
    ("FTIR_PLASTIC_c8.csv", 0.90, 0.09),
])
def test_library_matching_on_label_verified_ftir_plastics(csv_name, min_top1, max_conf_wrong):
    top1, wrong, n = run(csv_name)
    assert n >= 200
    assert top1 >= min_top1, f"top-1 {top1:.3f} on {n} verified spectra"
    assert wrong <= max_conf_wrong, f"confident-wrong {wrong:.3f} on {n} verified spectra"
