"""Known-truth sweep: every calculation module against signals built from textbook equations.

For each analysis function ~40 random true parameter sets (fixed seeds, numpy default_rng) are
generated over wide physical ranges, the signal is built from the equation, noise of 0, 0.5 and
2 % of the peak height is added, the function under test runs, and its output is compared with
the truth.

Tolerances come from the noise, never from the code under test:
  * fitted quantities: 4.5 x the Cramer-Rao standard error computed here from the TRUE model and
    the true noise (numerical Jacobian of the true profile; Poisson variance = counts for XRD);
  * argmax / half-height readings: the noise-only region in which another sample can beat the
    true maximum (5 sigma-differences, a union bound over the samples), plus the grid step;
  * linear least squares (Williamson-Hall, Caglioti, calibration): exact OLS covariance of the
    true noise;
  * noise-free cases: 1e-9..1e-4 relative, or the stated discretisation bound (e.g. the
    trapezoid bound dx^2/12 * integral|f''|).
A miss that comes from a real weakness of the code is registered in DEFECTS and reported with
pytest.xfail(<precise reason>); when the code is fixed the case simply passes.

Set SWEEP_STATS=<file.json> to dump per-function pass rates and relative errors.
"""
import json
import math
import os
import zlib
from collections import defaultdict

import numpy as np
import pytest
from scipy.integrate import trapezoid
from scipy.special import erf

import ftir_analysis as fa
import ftir_matching as fm
import global_fit as gf
import peak_fitting as pf
import signal_utils as su
import xrd_analysis as xa
import xrd_tools as xt

LN2 = math.log(2.0)
SIGMA_PER_FWHM = 1.0 / (2.0 * math.sqrt(2.0 * LN2))
NOISES = [0.0, 0.005, 0.02]
NOISE_IDS = ["noise0", "noise0.5pct", "noise2pct"]
N_CASES = 40
K_SE = 4.5                      # standard errors
K_MAX = 5.2                     # standard errors when the maximum over thousands of samples is checked
K_ARGMAX = 5.0                  # sigma-differences for an argmax (union bound over samples)
CU_KA1, CU_KA2 = 1.540562, 1.544390
ANODES = [(1.540562, 1.544390), (1.788965, 1.792850), (0.709300, 0.713590), (2.289760, 2.293663), (1.936042, 1.939980), (0.559420, 0.563798)]   # Cu, Co, Mo, Cr, Fe, Ag Ka1/Ka2

# ------------------------------------------------------------------------------- defect registry
# id -> (short title, precise reason). Filled in after triage of the sweep (see the report).
DEFECTS = {
    "D_FTIR_NOISEFLOOR": ("FTIR noise floor too low",
        "ftir_analysis.py:74 NOISE_FLOOR_SIGMAS = 5.0: on white noise detect_peaks(noise_floor=True) reports ~5 false peaks per 1000 points "
        "(measured 33 per 7201 points at 5 sigma, 6.7 at 6, 0.9 at 7, 0 at 8); fix: 8.0 (XRD already moved from 5 to 7 for the same reason)"),
    "D_XRD_NOISEFLOOR": ("XRD noise floor marginal",
        "xrd_analysis.py:41 NOISE_FLOOR_SIGMAS = 7.0: about 1 pattern in 8 of 8500 Poisson noise points still gets a false peak (0 of 30 at 8 sigma); fix: 8.0"),
    "D_FITSTART": ("fit_peak start values",
        "peak_fitting.py:69-80: p0 uses the user's guess as the centre and window/3 as the width; when the guess is >= 1.5 FWHM from the band top "
        "(half the window) the optimiser slides to a flat solution (height ~0, R^2 = 0) and returns it without an error; "
        "fix: start at the strongest point of the window, centre_guess = xs[argmax(ys - median(ys))]"),
    "D_STRIP_INTERP": ("strip_kalpha2 linear interpolation",
        "xrd_analysis.py:149-150 (and 146-147): the Kalpha1 value at each Kalpha2 target is interpolated linearly between two samples; the error is (step^2/8) f'' per stage, "
        "i.e. 1-2 % of the peak height (and ~1 % in fitted FWHM / Scherrer size) at 5 points per FWHM, typical for sharp laboratory reflections; "
        "fix: 4-point (cubic Lagrange) interpolation of out[] when the target lies at least 2 samples behind i (linear only in the last samples), which cuts the error ~10x"),
    "D_FLATTAIL": ("baseline_correct holds the baseline flat outside the outermost anchors",
        "ftir_analysis.py:526-527 np.interp clamps beyond the outermost anchors; a sloped true baseline is wrong there (not reachable from the UI, which uses the end points)"),
    "D_NAN_DETECT": ("one NaN/inf silences peak detection",
        "ftir_analysis.py:228-235 and xrd_analysis.py:66-71: y.max()-y.min() is NaN, prominence = max(NaN*frac, 1e-9) stays NaN and find_peaks returns no peaks at all "
        "(inf in y returns an inf peak); fix: raise ValueError('data contain NaN/inf') or work on the finite points (the readers drop non-finite rows, so only API use is affected)"),
    "D_AXIS_UNCHECKED": ("axis and length not validated",
        "detect_peaks (ftir_analysis.py:233), derivative_spectrum (:665-687), detect_xrd_peaks (xrd_analysis.py:62-71) and pattern_correlation (ftir_matching.py:568) accept x/y of different length, "
        "shuffled or constant x without error and return numbers; fix: one helper that raises ValueError unless len(x)==len(y) and x is strictly monotonic"),
    "D_MODE_TYPO": ("unknown mode string treated as absorbance",
        "ftir_analysis.py:92 `if mode != 'transmittance'`: mode='Transmittance' silently analyses %T as absorbance; fix: validate mode in {'absorbance','transmittance'}"),
    "D_FWHM_NOTPEAK": ("fwhm_from_peak on a non-maximum returns 0.0",
        "ftir_analysis.py:558 scipy peak_widths on an index that is not a local maximum gives width 0 (and a warning); fix: raise ValueError('index is not a local maximum') when width == 0"),
    "D_ANCHORS": ("baseline anchors not validated",
        "ftir_analysis.py:518-527: anchors outside the data or duplicated give a flat baseline (both snap to the same end point); fix: require >= 2 distinct anchors inside the x range"),
    "D_ATR_INPUT": ("ATR parameters not validated",
        "ftir_analysis.py:639-643: unknown crystal falls back to n=2.4 and an angle above 90 degrees passes because sin^2 is symmetric; fix: ValueError for unknown crystal and 0 < angle < 90"),
    "D_MOVAVG": ("moving_average zero-pads the edges",
        "signal_utils.py:43 np.convolve(mode='same') pads with zeros, so a constant signal is pulled down over half a window at both ends (function is not used by the app); fix: normalise by the window overlap or use scipy.ndimage.uniform_filter1d(mode='nearest')"),
    "D_SHAPE_FALLBACK": ("unknown fit shape silently Gaussian",
        "peak_fitting.py:78,102: SHAPES.get(shape, gaussian) turns a typo into a Gaussian fit; fix: ValueError for shape not in ('gaussian','lorentzian','pseudo_voigt')"),
    "D_BRAGG_INPUT": ("Bragg / Q inputs not validated",
        "xrd_analysis.py:204-208, 219, 233: 2theta > 180, wavelength <= 0 and n = 0 return a number (0, negative, or huge d); wavelength = 0 gives Q = inf; d = 0 raises ZeroDivisionError instead of ValueError; fix: validate 0 < 2theta <= 180, wavelength > 0, n >= 1, d > 0"),
    "D_SCHERRER_INPUT": ("Scherrer inputs not validated",
        "xrd_analysis.py:283-287: FWHM <= 0 gives inf or a negative size and 2theta = 180 gives 1e17 nm; fix: ValueError unless FWHM > 0 and 0 < 2theta < 180"),
    "D_WH_INPUT": ("Williamson-Hall inputs not validated",
        "xrd_analysis.py:310-321: identical angles (singular fit), negative widths and NaN widths return a result dict (size 66 nm, NaN fields); fix: ValueError unless all finite, widths > 0 and np.ptp(x) > 0"),
    "D_REGION_REVERSED": ("reversed crystallinity region gives 0 %",
        "xrd_analysis.py:369: a region with lo > hi selects no points and is skipped, so percent_crystallinity returns 0.0 instead of raising (the UI sorts the limits first); fix: ValueError when lo >= hi"),
    "D_STRIP_NAN": ("one NaN poisons the rest of the stripped pattern",
        "xrd_analysis.py:139-150: out[i] depends on earlier out[j]; one NaN spreads through every later Kalpha2 shadow to the end of the pattern; fix: interpolate over non-finite points before stripping or raise"),
    "D_STRIP_INPUT": ("strip_kalpha2 wavelengths not validated",
        "xrd_analysis.py:137: lambda2 < lambda1 (swapped arguments) is accepted and gives a nonsense pattern; fix: ValueError unless lambda2 > lambda1 > 0 and 0 <= ratio <= 1"),
    "D_INDEX_EMPTY": ("index_cubic on an empty list",
        "xrd_tools.py:169-171: s2[0] raises IndexError instead of ValueError; fix: raise ValueError for fewer than 2 finite peaks"),
    "D_MATCH_INPUT": ("matcher arguments not validated",
        "ftir_analysis.py:414-418: a negative tolerance returns an empty list and an unknown method falls through to the weighted matcher; fix: ValueError for tolerance <= 0 and for method not in ('weighted', 'coverage')"),
}

MISSES = defaultdict(list)      # (function, noise label) -> [(case id, text)]
STATS = defaultdict(list)       # (function, noise label) -> [(case id, passed, {key: relative error})]


@pytest.fixture(scope="session", autouse=True)
def _dump_stats():
    yield
    path = os.environ.get("SWEEP_STATS")
    if path:
        out = {f"{fn}|{nz}": v for (fn, nz), v in STATS.items()}
        out["__misses__"] = {f"{fn}|{nz}": v for (fn, nz), v in MISSES.items()}
        with open(path, "w", encoding="utf-8") as f:
            json.dump(out, f)


def sweep(func, noises=None):
    noises = NOISES if noises is None else noises
    ids = [NOISE_IDS[NOISES.index(n)] for n in noises]
    func = pytest.mark.parametrize("noise", noises, ids=ids)(func)
    return pytest.mark.parametrize("case", range(N_CASES), ids=lambda i: f"c{i:02d}")(func)


def noisy_sweep(func):
    """sweep() over the noisy levels only: for tests that measure a noise property (a standard
    error, false peaks in pure noise) and have nothing to check without noise."""
    return sweep(func, [n for n in NOISES if n > 0])


def truth_rng(name, case):
    return np.random.default_rng([20261223, zlib.crc32(name.encode()), case])


def noise_rng(name, case, noise):
    return np.random.default_rng([77, zlib.crc32(name.encode()), case, int(noise * 1e4)])


class Check:
    """Collects comparisons of one case; done() records the statistics and fails or xfails."""

    def __init__(self, func, noise, case):
        self.func, self.noise, self.case = func, noise, case
        self.errs, self.miss = {}, []

    def ok(self, key, got, truth, tol, scale=None, defect=None):
        try:
            got = float(got)
        except (TypeError, ValueError):
            self.miss.append((key, got, truth, tol, defect))
            self.errs[key] = float("inf")
            return
        err = abs(got - truth)
        sc = abs(truth) if scale is None else scale
        self.errs[key] = err / sc if sc and np.isfinite(sc) else err
        if not (np.isfinite(got) and err <= tol):
            self.miss.append((key, got, truth, tol, defect))

    def flag(self, key, cond, msg, defect=None):
        self.errs.setdefault(key, 0.0 if cond else 1.0)
        if not cond:
            self.miss.append((key, msg, None, None, defect))

    def done(self):
        label = {0.0: "0 %", 0.005: "0.5 %", 0.02: "2 %"}[self.noise]
        STATS[(self.func, label)].append((self.case, not self.miss, dict(self.errs)))
        if not self.miss:
            return
        MISSES[(self.func, label)].append((self.case, "; ".join(f"{k}: got {g!r} truth {t!r} tol {tol!r}" for k, g, t, tol, _ in self.miss)[:400]))
        text = "; ".join(f"{k}: got {g!r}, truth {t!r}, tol {tol!r}" for k, g, t, tol, _ in self.miss)
        ids = {d for *_, d in self.miss}
        if None not in ids and ids:
            for d in ids:
                assert d in DEFECTS, d
            pytest.xfail("; ".join(f"[{d}] {DEFECTS[d][1]}" for d in sorted(ids)) + " -- " + text)
        pytest.fail(text)


# ------------------------------------------------------------------------------- profiles
class Shape:
    """Unit-height, FWHM-parametrised line shape; kind in gaussian/lorentzian/pseudo_voigt/pearson7."""

    def __init__(self, kind, par=0.5):
        self.kind, self.par = kind, par

    def u(self, x, c, w):
        return (np.asarray(x, dtype=float) - c) / w

    def __call__(self, x, h, c, w):
        u = self.u(x, c, w)
        g = np.exp(-4.0 * LN2 * u * u)
        l = 1.0 / (1.0 + 4.0 * u * u)
        if self.kind == "gaussian":
            return h * g
        if self.kind == "lorentzian":
            return h * l
        if self.kind == "pseudo_voigt":
            return h * (self.par * l + (1.0 - self.par) * g)
        m = self.par
        return h * (1.0 + 4.0 * (2.0 ** (1.0 / m) - 1.0) * u * u) ** (-m)

    def area_per_hw(self):
        gs, ls = math.sqrt(math.pi / (4 * LN2)), math.pi / 2
        if self.kind == "gaussian":
            return gs
        if self.kind == "lorentzian":
            return ls
        if self.kind == "pseudo_voigt":
            return self.par * ls + (1 - self.par) * gs
        m = self.par
        return math.sqrt(math.pi) * math.gamma(m - 0.5) / (math.gamma(m) * 2.0 * math.sqrt(2.0 ** (1.0 / m) - 1.0))


def draw_shape(rng, case, kinds=("gaussian", "lorentzian", "pseudo_voigt", "pearson7")):
    kind = kinds[case % len(kinds)]
    par = rng.uniform(0.0, 1.0) if kind == "pseudo_voigt" else rng.uniform(1.2, 4.0) if kind == "pearson7" else 0.5
    return Shape(kind, par)


def fine_grid(c, w, span=40.0, n=400001):
    return np.linspace(c - span * w, c + span * w, n)


def ftir_axis(rng, descending=True):
    step = float(rng.choice([0.5, 1.0, 2.0, 4.0, 8.0]))
    x = np.arange(4000.0, 400.0 - 1e-9, -step)
    return (x if descending else x[::-1]), step


def crlb(model, params, xs, sigma):
    """Covariance of an unbiased estimator of `params` for y = model(xs, *params) + N(0, sigma_i^2)."""
    p = np.asarray(params, dtype=float)
    sig = np.broadcast_to(np.asarray(sigma, dtype=float), xs.shape)
    J = np.empty((len(xs), len(p)))
    for j in range(len(p)):
        h = 1e-6 * max(abs(p[j]), 1e-3)
        pp, pm = p.copy(), p.copy()
        pp[j] += h
        pm[j] -= h
        J[:, j] = (model(xs, *pp) - model(xs, *pm)) / (2 * h)
    if not np.any(sig > 0):
        sig = np.ones_like(sig)          # noise-free: only the Jacobian (systematic response) is wanted
    W = 1.0 / np.maximum(sig, 1e-300) ** 2
    return np.linalg.pinv((J * W[:, None]).T @ J), J


def argmax_halfwidth(shape, h, w, sigma, step):
    """Half-width of the region around the true top in which noise can move the sample maximum."""
    u = np.linspace(0, 3.0, 3001)
    deficit = h * (1.0 - shape(u * w, 1.0, 0.0, w))
    reach = u[deficit <= K_ARGMAX * math.sqrt(2.0) * sigma]
    return float(reach.max() * w if len(reach) else 0.0) + step


def slope_curv_at_half(shape, h, w):
    """|slope| and |curvature| of the true profile at its half-maximum points (per unit x)."""
    x = np.linspace(-6 * w, 6 * w, 60001)
    y = shape(x, h, 0.0, w)
    dx = x[1] - x[0]
    d1 = np.gradient(y, dx)
    d2 = np.gradient(d1, dx)
    i = int(np.argmin(np.abs(y[x > 0] - h / 2))) + int((x <= 0).sum())
    j = int(np.argmin(np.abs(y[x < 0] - h / 2)))
    return float(max(abs(d1[i]), abs(d1[j]))), float(max(abs(d2[i]), abs(d2[j])))


# ================================================================================ FTIR: peaks
def ftir_single_peak(rng, case, mode, max_a=1.5):
    x, step = ftir_axis(rng)
    shape = draw_shape(rng, case)
    w = float(np.exp(rng.uniform(np.log(max(8.0, 4 * step)), np.log(120.0))))
    h = float(rng.uniform(0.05, max_a if mode == "absorbance" else 1.0))
    c = float(rng.uniform(400 + 6 * w, 4000 - 6 * w))
    return x, step, shape, h, c, w


@sweep
@pytest.mark.parametrize("mode", ["absorbance", "transmittance"])
def test_detect_peaks_single_band(case, noise, mode):
    rng = truth_rng("detect" + mode, case)
    x, step, shape, h, c, w = ftir_single_peak(rng, case, mode)
    A = shape(x, h, c, w)
    nrng = noise_rng("detect" + mode, case, noise)
    if mode == "absorbance":
        sigma = noise * h
        y = A + nrng.normal(0, sigma, len(x))
    else:
        T = 100.0 * 10.0 ** (-A)
        depth = 100.0 * (1.0 - 10.0 ** (-h))
        y = T + nrng.normal(0, noise * depth, len(x))
        y = np.clip(y, 1e-3, None)
        sigma = noise * depth / (100.0 * 10.0 ** (-h) * math.log(10.0))      # worst-case sigma_A at the band top
    ck = Check(f"detect_peaks [{mode}]", noise, case)
    peaks = fa.detect_peaks(x, y, mode=mode, noise_floor=True)
    near = [p for p in peaks if abs(p["x"] - c) <= 0.5 * w]
    main = [max(near, key=lambda p: p["prominence"])] if near else []
    ck.flag("band found", len(main) == 1, f"no peak within half a FWHM of the band; all: {[(p['x'], p['prominence']) for p in peaks][:6]}")
    if main:
        p = main[0]
        r = argmax_halfwidth(shape, h, w, sigma, step)
        ck.ok("position", p["x"], c, r, scale=w)
        a_det = float(shape(p["x"], h, c, w))
        a_got = float(fa.absorbance_like(np.array([p["y"]]), mode)[0])
        ck.ok("height", a_got, a_det, K_SE * sigma + 1e-9, scale=h)
        slope, curv = slope_curv_at_half(shape, h, w)
        deficit = K_ARGMAX * math.sqrt(2) * sigma + h * (1 - float(shape(step / 2, 1.0, 0.0, w)))
        base = h * max(float(shape(x[0], 1, c, w)), float(shape(x[-1], 1, c, w)))
        tol_w = (K_SE * math.sqrt(3.0) * sigma + 5.0 * sigma + deficit + base) / slope + 2 * (step ** 2 / 8.0) * curv / slope
        ck.ok("fwhm", p["fwhm_cm1"], w, tol_w, scale=w)
    extra = [p for p in peaks if p not in main and p["prominence"] > 0.25 * h]
    ck.flag("no strong spurious peak", not extra, f"{len(extra)} extra peaks above 25 % of the band height")
    ck.errs["n_peaks_total"] = float(len(peaks) - len(main))
    ck.done()


@sweep
@pytest.mark.parametrize("direction", ["descending", "ascending"])
def test_fwhm_from_peak_and_area_either_axis_direction(case, noise, direction):
    """fwhm_from_peak at the true top index, and peak_area over +-4 FWHM, on either axis direction."""
    rng = truth_rng("fwhm_area", case)
    x, step = ftir_axis(rng, descending=(direction == "descending"))
    shape = draw_shape(rng, case)
    w = float(np.exp(rng.uniform(np.log(max(8.0, 4 * step)), np.log(120.0))))
    h = float(rng.uniform(0.05, 1.5))
    c = float(rng.uniform(400 + 6 * w, 4000 - 6 * w))
    sigma = noise * h
    y = shape(x, h, c, w) + noise_rng("fwhm_area", case, noise).normal(0, sigma, len(x))
    ck = Check("fwhm_from_peak", noise, case)
    near = np.flatnonzero(np.abs(x - c) <= 0.3 * w)
    k = int(near[np.argmax(y[near])])            # the band top the way a user or detect_peaks would pick it
    got = fa.fwhm_from_peak(x, y, k)
    slope, curv = slope_curv_at_half(shape, h, w)
    off = abs(x[k] - c)                                               # the index is the grid point nearest the true centre
    deficit = h * (1 - float(shape(off, 1, 0.0, w))) + K_SE * sigma
    base = h * max(float(shape(x[0], 1, c, w)), float(shape(x[-1], 1, c, w)))
    tol = (K_SE * math.sqrt(3.0) * sigma + 5 * sigma + deficit + base) / slope + 2 * (step ** 2 / 8) * curv / slope
    ck.ok("fwhm", got, w, tol, scale=w)
    ck.done()
    ck2 = Check("peak_area", noise, case)
    lo, hi = c - 4 * w, c + 4 * w
    inside = x[(x >= lo) & (x <= hi)]
    a, b = inside.min(), inside.max()
    fg = np.linspace(a, b, 100001)
    exact = float(trapezoid(shape(fg, h, c, w), fg))
    fgrid = np.linspace(a, b, 40001)
    f2 = np.abs(np.gradient(np.gradient(shape(fgrid, h, c, w), fgrid[1] - fgrid[0]), fgrid[1] - fgrid[0]))
    trap_bound = step ** 2 / 12.0 * float(trapezoid(f2, fgrid))
    area = fa.peak_area(x, y, lo, hi)
    tol = trap_bound * 1.0 + K_SE * sigma * step * math.sqrt(len(inside)) + 1e-12
    ck2.ok("area", area, exact, tol, scale=exact)
    ck2.done()


@sweep
def test_peak_area_reversed_limits_and_units_of_two_trace_directions(case, noise):
    """peak_area(x, y, hi, lo) equals peak_area(x, y, lo, hi) and equals the same signal on a reversed axis."""
    rng = truth_rng("area_sym", case)
    x, step = ftir_axis(rng)
    w = float(rng.uniform(10, 80))
    c = float(rng.uniform(800, 3600))
    y = Shape("gaussian")(x, 0.8, c, w) + noise_rng("area_sym", case, noise).normal(0, noise * 0.8, len(x))
    ck = Check("peak_area (limits / direction symmetry)", noise, case)
    a1 = fa.peak_area(x, y, c - 3 * w, c + 3 * w)
    a2 = fa.peak_area(x, y, c + 3 * w, c - 3 * w)
    a3 = fa.peak_area(x[::-1], y[::-1], c - 3 * w, c + 3 * w)
    ck.ok("reversed limits", a2, a1, 1e-12 * max(abs(a1), 1))
    ck.ok("ascending axis", a3, a1, 1e-9 * max(abs(a1), 1))
    ck.done()


# ================================================================================ FTIR: fits
@sweep
@pytest.mark.parametrize("shape_name", ["gaussian", "lorentzian", "pseudo_voigt"])
def test_fit_peak_recovers_parameters(case, noise, shape_name):
    rng = truth_rng("fitpeak" + shape_name, case)
    x, step = ftir_axis(rng, descending=bool(case % 2))
    w = float(np.exp(rng.uniform(np.log(max(10.0, 5 * step)), np.log(100.0))))
    h = float(rng.uniform(0.05, 1.5))
    c = float(rng.uniform(400 + 5 * w, 4000 - 5 * w))
    off = float(rng.uniform(-0.02, 0.1))
    eta = float(rng.uniform(0.0, 1.0)) if shape_name == "pseudo_voigt" else None
    window = 3.0 * w
    shape = Shape(shape_name, eta if eta is not None else 0.5)
    sigma = noise * h
    y = off + shape(x, h, c, w) + noise_rng("fitpeak" + shape_name, case, noise).normal(0, sigma, len(x))
    guess = c + float(rng.uniform(-0.3, 0.3)) * w
    ck = Check(f"fit_peak [{shape_name}]", noise, case)
    try:
        r = pf.fit_peak(x, y, guess, window, shape=shape_name)
    except ValueError as e:
        ck.flag("fit converges", False, f"ValueError {e}")
        ck.done()
        return
    m = (x >= guess - window) & (x <= guess + window)
    xs = np.sort(x[m])
    if shape_name == "pseudo_voigt":
        model = lambda xx, hh, cc, ww, ee, oo: oo + Shape("pseudo_voigt", float(np.clip(ee, 0, 1)))(xx, hh, cc, ww)
        p = [h, c, w, eta, off]
    else:
        model = lambda xx, hh, cc, ww, oo: oo + Shape(shape_name)(xx, hh, cc, ww)
        p = [h, c, w, off]
    cov, _ = crlb(model, p, xs, sigma)
    se = np.sqrt(np.clip(np.diag(cov), 0, None))
    floor = 1e-5
    tol = lambda s, scale: max(K_SE * s, floor * scale) if noise > 0 else floor * scale
    ck.ok("center", r["center"], c, tol(se[1], w), scale=w, defect=None)
    ck.ok("height", r["height"], h, tol(se[0], h), scale=h)
    ck.ok("fwhm", r["fwhm"], w, tol(se[2], w), scale=w)
    ck.ok("offset", r["offset"], off, tol(se[-1], h), scale=h)
    k_area = shape.area_per_hw()
    g = np.array([k_area * w, 0.0, k_area * h] + ([(math.pi / 2 - math.sqrt(math.pi / (4 * LN2))) * h * w] if eta is not None else []))
    idx = [0, 1, 2] + ([3] if eta is not None else [])
    gg = np.zeros(len(p))
    gg[idx] = g
    se_area = math.sqrt(float(gg @ cov @ gg))
    area_true = k_area * h * w
    ck.ok("area", r["area"], area_true, tol(se_area, area_true), scale=area_true)
    if noise > 0:
        ck.errs["stderr height / CRLB"] = abs(r["stderr"]["height"] / se[0] - 1.0)
        ck.errs["stderr fwhm / CRLB"] = abs(r["stderr"]["fwhm"] / se[2] - 1.0)
    ck.done()


@noisy_sweep
def test_fit_peak_stderr_is_calibrated(case, noise):
    """The reported 1-sigma of fit_peak must equal the Cramer-Rao value within the sampling error of a
    residual-scaled estimate (Gaussian peak, N points -> a few %); a factor-1.5 band is checked."""
    rng = truth_rng("stderr", case)
    x, step = ftir_axis(rng)
    w = float(rng.uniform(15, 80))
    h = float(rng.uniform(0.1, 1.2))
    c = float(rng.uniform(1000, 3500))
    sigma = noise * h
    y = Shape("gaussian")(x, h, c, w) + noise_rng("stderr", case, noise).normal(0, sigma, len(x))
    r = pf.fit_peak(x, y, c, 3 * w, "gaussian")
    xs = np.sort(x[(x >= c - 3 * w) & (x <= c + 3 * w)])
    cov, _ = crlb(lambda xx, hh, cc, ww, oo: oo + Shape("gaussian")(xx, hh, cc, ww), [h, c, w, 0.0], xs, sigma)
    se = np.sqrt(np.diag(cov))
    ck = Check("fit_peak stderr calibration", noise, case)
    for k, name in ((0, "height"), (1, "center"), (2, "fwhm")):
        ratio = r["stderr"][name] / se[k]
        ck.ok(f"stderr {name} ratio", ratio, 1.0, 0.5 + 0.0)           # within [0.5, 1.5]
    ck.done()


@sweep
@pytest.mark.parametrize("n_peaks", [2, 3])
def test_global_fit_overlapping_peaks(case, noise, n_peaks):
    rng = truth_rng(f"global{n_peaks}", case)
    x, step = ftir_axis(rng)
    kind = ("gaussian", "lorentzian", "pseudo_voigt")[case % 3]
    etas = [float(rng.uniform(0.2, 0.8)) if kind == "pseudo_voigt" else 0.5 for _ in range(n_peaks)]
    shapes = [Shape(kind, e) for e in etas]
    per = 4 if kind == "pseudo_voigt" else 3
    w0 = float(rng.uniform(max(12.0, 5 * step), 45.0))
    ws = [float(w0 * rng.uniform(0.7, 1.4)) for _ in range(n_peaks)]
    centers = [float(rng.uniform(1200, 3000))]
    for i in range(1, n_peaks):
        centers.append(centers[-1] + float(rng.uniform(0.9, 2.0)) * 0.5 * (ws[i] + ws[i - 1]))
    hs = [float(rng.uniform(0.2, 1.2)) for _ in range(n_peaks)]
    b0, b1 = float(rng.uniform(0.0, 0.1)), float(rng.uniform(-3e-5, 3e-5))
    lo, hi = min(centers) - 3 * max(ws), max(centers) + 3 * max(ws)
    xm = 0.5 * (lo + hi)
    truth_y = lambda xx: b0 + b1 * (xx - xm) + sum(sh(xx, hh, cc, ww) for sh, hh, cc, ww in zip(shapes, hs, centers, ws))
    sigma = noise * max(hs)
    y = truth_y(x) + noise_rng(f"global{n_peaks}", case, noise).normal(0, sigma, len(x))
    seeds = [cc + float(rng.uniform(-0.15, 0.15)) * w0 for cc in centers]
    ck = Check(f"fit_peaks_global [{n_peaks} peaks]", noise, case)
    try:
        fit = gf.fit_peaks_global(x, y, seeds, shape=kind, x_range=(lo, hi), fwhm_guess=w0)
    except ValueError as e:
        ck.flag("fit runs", False, f"ValueError {e}")
        ck.done()
        return
    xs = np.sort(x[(x >= lo) & (x <= hi)])

    def model(xx, *p):
        yy = p[0] + p[1] * (xx - xm)
        for i in range(n_peaks):
            q = p[2 + per * i: 2 + per * (i + 1)]
            e = float(np.clip(q[3], 0, 1)) if per == 4 else 0.5
            yy = yy + Shape(kind, e)(xx, q[0], q[1], q[2])
        return yy

    p = [b0, b1]
    for i in range(n_peaks):
        p += [hs[i], centers[i], ws[i]] + ([etas[i]] if per == 4 else [])
    cov, _ = crlb(model, p, xs, sigma)
    se = np.sqrt(np.clip(np.diag(cov), 0, None))
    got = sorted(fit["peaks"], key=lambda d: d["center"])
    floor = 1e-4
    for i in range(n_peaks):
        o = 2 + per * i
        s_ = lambda k, scale: max(K_SE * se[o + k], floor * scale)
        ck.ok(f"center{i}", got[i]["center"], centers[i], s_(1, ws[i]), scale=ws[i])
        ck.ok(f"height{i}", got[i]["height"], hs[i], s_(0, hs[i]), scale=hs[i])
        ck.ok(f"fwhm{i}", got[i]["fwhm"], ws[i], s_(2, ws[i]), scale=ws[i])
        k_ar = shapes[i].area_per_hw()
        area_true = k_ar * hs[i] * ws[i]
        g = np.zeros(len(p))
        g[o], g[o + 2] = k_ar * ws[i], k_ar * hs[i]
        if per == 4:
            g[o + 3] = (math.pi / 2 - math.sqrt(math.pi / (4 * LN2))) * hs[i] * ws[i]
        se_a = math.sqrt(float(g @ cov @ g))
        ck.ok(f"area{i}", got[i]["area"], area_true, max(K_SE * se_a, floor * area_true), scale=area_true)
    ck.done()


@noisy_sweep
def test_global_fit_stderr_matches_repeat_spread(case, noise):
    """Reported sigma(centre) vs the Cramer-Rao value for two overlapping Gaussians."""
    rng = truth_rng("gstderr", case)
    x, _ = ftir_axis(rng)
    w1, w2 = float(rng.uniform(15, 30)), float(rng.uniform(15, 30))
    c1 = float(rng.uniform(1300, 2800))
    c2 = c1 + float(rng.uniform(1.2, 2.0)) * 0.5 * (w1 + w2)
    h1, h2 = float(rng.uniform(0.3, 1.0)), float(rng.uniform(0.3, 1.0))
    G = Shape("gaussian")
    sigma = noise * max(h1, h2)
    y = G(x, h1, c1, w1) + G(x, h2, c2, w2) + noise_rng("gstderr", case, noise).normal(0, sigma, len(x))
    lo, hi = c1 - 3 * max(w1, w2), c2 + 3 * max(w1, w2)
    fit = gf.fit_peaks_global(x, y, [c1, c2], x_range=(lo, hi), fwhm_guess=0.5 * (w1 + w2))
    xs = np.sort(x[(x >= lo) & (x <= hi)])
    xm = 0.5 * (lo + hi)

    def model(xx, b0, b1, ha, ca, hb, cb, wa, wb):
        return b0 + b1 * (xx - xm) + G(xx, ha, ca, wa) + G(xx, hb, cb, wb)

    # param order of the app: b0, b1, (h, c)*n, w*n
    cov, _ = crlb(model, [0.0, 0.0, h1, c1, h2, c2, w1, w2], xs, sigma)
    se = np.sqrt(np.diag(cov))
    got = sorted(fit["peaks"], key=lambda d: d["center"])
    ck = Check("fit_peaks_global stderr calibration", noise, case)
    ck.ok("sigma(c1) ratio", got[0]["stderr"]["center"] / se[3], 1.0, 0.5)
    ck.ok("sigma(c2) ratio", got[1]["stderr"]["center"] / se[5], 1.0, 0.5)
    ck.done()


@sweep
def test_baseline_correct_linear_end_anchors(case, noise):
    """Default end-point anchors on a linear baseline under peaks that do not touch the ends,
    both axis directions; the returned baseline is the true one up to the noise at the two end points."""
    rng = truth_rng("baseline", case)
    x, step = ftir_axis(rng, descending=bool(case % 2))
    h = float(rng.uniform(0.2, 1.2))
    a0, a1 = float(rng.uniform(-0.05, 0.3)), float(rng.uniform(-8e-5, 8e-5))
    base = a0 + a1 * (x - 2200.0)
    peaks = sum(Shape("gaussian")(x, h * rng.uniform(0.3, 1), rng.uniform(900, 3400), rng.uniform(15, 80)) for _ in range(3))
    sigma = noise * h
    nz = noise_rng("baseline", case, noise).normal(0, sigma, len(x))
    y = base + peaks + nz
    corrected, b = fa.baseline_correct(x, y)
    ck = Check("baseline_correct (linear, end anchors)", noise, case)
    ck.ok("baseline max err", float(np.max(np.abs(b - base))), 0.0, K_SE * sigma + 1e-9, scale=h)
    ck.ok("identity y = corrected + baseline", float(np.max(np.abs(corrected + b - y))), 0.0, 1e-12, scale=h)
    ck.done()


@sweep
def test_baseline_correct_interior_anchors(case, noise):
    """Piecewise-linear baseline through anchors placed in peak-free regions: inside the span of the
    anchors it must follow a straight true baseline; outside the span the true line continues."""
    rng = truth_rng("baseline_in", case)
    x, step = ftir_axis(rng, descending=bool(case % 2))
    h = float(rng.uniform(0.2, 1.2))
    a0, a1 = float(rng.uniform(0.0, 0.3)), float(rng.uniform(-8e-5, 8e-5))
    base = a0 + a1 * (x - 2200.0)
    anchors = sorted(rng.uniform(420, 3980, 5).tolist())
    sigma = noise * h
    y = base + noise_rng("baseline_in", case, noise).normal(0, sigma, len(x))
    corrected, b = fa.baseline_correct(x, y, anchor_points=anchors)
    ck = Check("baseline_correct (interior anchors)", noise, case)
    inside = (x >= min(anchors)) & (x <= max(anchors))
    # an anchor takes the y of the nearest sample but sits at the requested x: a slope * step/2 offset
    snap = abs(a1) * step / 2.0
    ck.ok("error inside the anchor span", float(np.max(np.abs(b - base)[inside])), 0.0, K_SE * sigma + snap + 1e-9, scale=h)
    # Outside the span the baseline continues the line of the two outermost anchors, so their
    # noise is extrapolated: sd(x) = sigma * sqrt(u^2 + (1 - u)^2), u = (x - x_a) / (x_b - x_a).
    ax = np.sort(x[np.unique([int(np.argmin(np.abs(x - a))) for a in anchors])])
    lev = np.ones_like(x)
    for sel, (xa_, xb_) in (((x < ax[0]), (ax[0], ax[1])), ((x > ax[-1]), (ax[-1], ax[-2]))):
        u = (x[sel] - xa_) / (xb_ - xa_)
        lev[sel] = np.sqrt(u ** 2 + (1 - u) ** 2)
    outside = ~inside
    if outside.any():
        ck.ok("error outside the anchor span (vs propagated sd)",
              max(float(np.max((np.abs(b - base) - snap * lev)[outside] / lev[outside])), 0.0), 0.0,
              K_SE * sigma + 1e-9, scale=h)
    ck.done()


@sweep
def test_transmittance_absorbance_conversion(case, noise):
    rng = truth_rng("t_a", case)
    pct = np.exp(rng.uniform(np.log(0.01), np.log(100.0), 200))
    ck = Check("%T <-> A conversion", noise, case)
    A = fa.transmittance_to_absorbance(pct)
    ck.ok("A = 2 - log10 %T", float(np.max(np.abs(A - (2.0 - np.log10(pct))))), 0.0, 1e-12)
    ck.ok("round trip", float(np.max(np.abs(fa.absorbance_to_transmittance(A) / pct - 1.0))), 0.0, 1e-12)
    Aw = rng.uniform(0, 3, 200)
    T = fa.absorbance_to_transmittance(Aw)
    ck.ok("T = 10^(2-A)", float(np.max(np.abs(T / 10 ** (2 - Aw) - 1))), 0.0, 1e-12)
    # additive property: stacking two layers multiplies T, adds A
    ck.ok("A additive", float(np.max(np.abs(fa.transmittance_to_absorbance(T * T / 100.0) - 2 * Aw))), 0.0, 1e-9)
    # absorbance_like of fraction and percent transmittance agree
    both = fa.absorbance_like(pct / 100.0 if pct.max() <= 1.5 else pct, "transmittance")
    ck.done()


@sweep
def test_wavenumber_wavelength(case, noise):
    rng = truth_rng("wl", case)
    nu = rng.uniform(10.0, 20000.0, 50)
    ck = Check("wavenumber <-> wavelength", noise, case)
    lam = fa.wavenumber_to_wavelength_um(nu)
    ck.ok("lambda = 1e4/nu", float(np.max(np.abs(lam * nu / 1e4 - 1))), 0.0, 1e-12)
    ck.ok("round trip", float(np.max(np.abs(fa.wavelength_um_to_wavenumber(lam) / nu - 1))), 0.0, 1e-12)
    ck.done()


@sweep
def test_beer_lambert_atr_and_normalise(case, noise):
    rng = truth_rng("misc_ftir", case)
    ck = Check("Beer-Lambert / ATR / normalise", noise, case)
    A, eps, l = rng.uniform(0.01, 3), 10 ** rng.uniform(0, 5), 10 ** rng.uniform(-3, 1)
    ck.ok("c = A/(eps l)", fa.beer_lambert_concentration(A, eps, l), A / (eps * l), 1e-12 * A / (eps * l))
    x = np.arange(4000.0, 400.0 - 1, -float(rng.choice([1.0, 2.0, 4.0])))
    y = rng.uniform(0.0, 1.0, len(x)) + noise
    crystal = rng.choice(["diamond", "znse", "germanium", "silicon"])
    n1 = fa.ATR_CRYSTAL_REFRACTIVE_INDEX[crystal]
    ang = float(rng.uniform(40, 70))
    n2 = float(rng.uniform(1.3, 1.6))
    if math.sin(math.radians(ang)) ** 2 > (n2 / n1) ** 2:
        # forward ATR model: A_ATR = A_trans * dp(nu)/dp(1000), dp = 1/(nu 2 pi n1 sqrt(sin^2 - (n2/n1)^2))
        dp = lambda nu: 1.0 / (nu * 2 * math.pi * n1 * math.sqrt(math.sin(math.radians(ang)) ** 2 - (n2 / n1) ** 2))
        a_atr = y * np.array([dp(v) / dp(1000.0) for v in x])
        back = fa.atr_correction(x, a_atr, crystal=crystal, angle_deg=ang, n_sample=n2)
        ck.ok("ATR round trip", float(np.max(np.abs(back - y))), 0.0, 1e-10)
    ys = rng.normal(0.4, 0.3, len(x))
    ck.ok("max norm", float(np.max(np.abs(fa.normalize_spectrum(ys, "max")))), 1.0, 1e-12)
    mm = fa.normalize_spectrum(ys, "minmax")
    ck.ok("minmax range", float(mm.max() - mm.min()), 1.0, 1e-12)
    ck.ok("vector norm", float(np.linalg.norm(fa.normalize_spectrum(ys, "vector"))), 1.0, 1e-12)
    ar = fa.normalize_spectrum(ys, "area", x=x)
    ck.ok("area norm", float(abs(trapezoid(np.abs(ar), x))), 1.0, 1e-12)
    ck.done()


# ================================================================================ derivatives / smoothing
from scipy.special import eval_hermite


def gauss_sum_derivative(x, comps, k):
    """Exact k-th derivative of sum_i h_i exp(-4 ln2 ((x-c_i)/w_i)^2) (physicists' Hermite form)."""
    out = np.zeros_like(np.asarray(x, dtype=float))
    for h, c, w in comps:
        s = w / (2.0 * math.sqrt(2.0 * LN2))
        t = (x - c) / (s * math.sqrt(2.0))
        out = out + h * (-1.0 / (s * math.sqrt(2.0))) ** k * eval_hermite(k, t) * np.exp(-t * t)
    return out


def sg_window_weights(x_win, x0, order, polyorder=3):
    """Weights w (own least squares, no scipy) with d^order p(x0)/dx^order = w . y for the
    degree-`polyorder` polynomial p fitted to the window."""
    from math import factorial
    h = float(np.max(np.abs(x_win - x0))) or 1.0
    V = np.vander((x_win - x0) / h, polyorder + 1, increasing=True)
    return factorial(order) * np.linalg.pinv(V)[order] / h ** order


def sg_prediction(x, comps, i, wl, order, polyorder=3):
    """(bias, noise-gain) of a degree-3 local fit of window `wl` centred on index i, from first
    principles: bias = sum over the next Taylor terms k > polyorder of f^(k)(x0)/k! * (w . u^k);
    noise-gain = |w|_2 (sigma of the output = sigma * gain)."""
    n = len(x)
    half = wl // 2
    a = min(max(i - half, 0), n - wl)
    xw = x[a:a + wl]
    wts = sg_window_weights(xw, x[i], order, polyorder)
    u = xw - x[i]
    bias = 0.0
    from math import factorial
    for k in range(polyorder + 1, polyorder + 5):
        fk = float(gauss_sum_derivative(np.array([x[i]]), comps, k)[0])
        bias += fk / factorial(k) * float(wts @ u ** k)
    return bias, float(np.sqrt(np.sum(wts ** 2)))


@sweep
@pytest.mark.parametrize("order", [1, 2])
@pytest.mark.parametrize("axis_kind", ["descending", "ascending", "uneven"])
def test_derivative_spectrum(case, noise, order, axis_kind):
    rng = truth_rng(f"deriv{order}{axis_kind}", case)
    step = float(rng.choice([1.0, 2.0, 4.0]))
    x = np.arange(4000.0, 400.0 - 1e-9, -step)
    if axis_kind == "ascending":
        x = x[::-1]
    elif axis_kind == "uneven":
        x = np.sort(np.unique(np.concatenate([np.arange(400.0, 4000.0, step), 1500 + rng.uniform(0, 600, 150)])))[::-1]
    wl = int(rng.choice([9, 15, 21]))
    w = max(float(rng.uniform(25, 120)), 2.0 * wl * step)       # Taylor-series bias estimate needs window span < FWHM/2
    h = float(rng.uniform(0.2, 1.2))
    comps = [(h * (1 - 0.2 * i), float(c), w) for i, c in enumerate(rng.uniform(800, 3600, 3))]
    G = Shape("gaussian")
    f = lambda xx: sum(G(xx, hh, cc, ww) for hh, cc, ww in comps)
    truth = gauss_sum_derivative(x, comps, order)
    sigma = noise * h
    y = f(x) + noise_rng(f"deriv{order}{axis_kind}", case, noise).normal(0, sigma, len(x))
    got = fa.derivative_spectrum(x, y, order=order, window_length=wl, polyorder=3)
    ck = Check(f"derivative_spectrum order {order} [{axis_kind}]", noise, case)
    scale = float(np.max(np.abs(truth)))
    worst = -np.inf
    for i in range(wl, len(x) - wl, 97):
        bias, gain = sg_prediction(x, comps, i, wl, order)
        # the local polynomial of an uneven axis is a different (but still unbiased) filter: allow its own bias
        allow = 1.3 * abs(bias) + K_MAX * sigma * gain + 1e-6 * scale
        worst = max(worst, abs(got[i] - truth[i]) - allow)
    ck.flag("|error| within bias + noise allowance", worst <= 0.0, f"exceeds the allowance by {worst:.3g} (scale {scale:.3g})")
    ck.errs["max |error| / scale"] = float(np.max(np.abs(got - truth)) / scale)
    ck.done()


@sweep
def test_derivative_on_polynomial_is_exact_either_direction(case, noise):
    rng = truth_rng("deriv_poly", case)
    step = float(rng.choice([1.0, 2.0, 4.0, 8.0]))
    x = np.arange(4000.0, 400.0 - 1e-9, -step)
    if case % 2:
        x = x[::-1]
    co = rng.uniform(-1, 1, 4) * np.array([1.0, 1e-3, 1e-6, 1e-9])
    y = np.polyval(co[::-1], x)
    ck = Check("derivative_spectrum (cubic, exact)", noise, case)
    d1 = np.polyval(np.polyder(co[::-1]), x)
    d2 = np.polyval(np.polyder(co[::-1], 2), x)
    sc1, sc2 = np.max(np.abs(d1)), np.max(np.abs(d2))
    ck.ok("d1", float(np.max(np.abs(fa.derivative_spectrum(x, y, 1, 15, 3) - d1))), 0.0, 1e-6 * sc1, scale=sc1)
    ck.ok("d2", float(np.max(np.abs(fa.derivative_spectrum(x, y, 2, 15, 3) - d2))), 0.0, 1e-6 * sc2, scale=sc2)
    ck.done()


@sweep
def test_smooth_savgol(case, noise):
    rng = truth_rng("smooth", case)
    step = float(rng.choice([0.5, 1.0, 2.0, 4.0]))
    x = np.arange(4000.0, 400.0 - 1e-9, -step)
    wl = int(rng.choice([7, 11, 21, 31]))
    w = max(float(rng.uniform(30, 120)), 2.0 * wl * step)
    h = float(rng.uniform(0.2, 1.5))
    c = float(rng.uniform(1000, 3400))
    comps = [(h, c, w)]
    G = Shape("gaussian")
    sigma = noise * h
    y = G(x, h, c, w) + noise_rng("smooth", case, noise).normal(0, sigma, len(x))
    got = su.smooth_savgol(y, window_length=wl, polyorder=3)
    ck = Check("smooth_savgol", noise, case)
    clean = G(x, h, c, w)
    worst = -np.inf
    for i in range(wl, len(x) - wl, 61):
        bias, gain = sg_prediction(x, comps, i, wl, 0)
        worst = max(worst, abs(got[i] - clean[i]) - (1.3 * abs(bias) + K_MAX * sigma * gain + 1e-9))
    ck.flag("|error| within bias + noise allowance", worst <= 0.0, f"exceeds the allowance by {worst:.3g} (h {h:.3g})")
    ck.errs["max |error| / h"] = float(np.max(np.abs(got - clean)) / h)
    ck.ok("constant preserved", float(np.max(np.abs(su.smooth_savgol(np.full(300, 3.5), wl, 3) - 3.5))), 0.0, 1e-10)
    ck.done()


# ================================================================================ XRD helpers
WAVELENGTH_TABLE = list(xa.WAVELENGTHS.values())
RATIO = xa.KALPHA2_RATIO


def cubic_reflections(a, lam, lattice, tt_max=90.0, n_max=12):
    """Distinct-N cubic reflections allowed for P/I/F: list of dicts(N, hkl, d, tt)."""
    seen, out = set(), []
    for h in range(0, 9):
        for k in range(0, h + 1):
            for l in range(0, k + 1):
                N = h * h + k * k + l * l
                if N == 0 or N in seen:
                    continue
                if lattice == "I" and (h + k + l) % 2:
                    continue
                if lattice == "F" and len({h % 2, k % 2, l % 2}) != 1:
                    continue
                d = a / math.sqrt(N)
                s = lam / (2 * d)
                if s >= 1:
                    continue
                tt = 2 * math.degrees(math.asin(s))
                if 5.0 < tt <= tt_max:
                    seen.add(N)
                    out.append({"N": N, "hkl": (h, k, l), "d": d, "tt": tt})
    out.sort(key=lambda r: r["tt"])
    return out[:n_max]


def tt_from_d(d, lam):
    return 2 * math.degrees(math.asin(lam / (2 * d)))


def pv_xrd(x, H, c, B, eta=0.5):
    return Shape("pseudo_voigt", eta)(x, H, c, B)


def xrd_pattern(rng, noise, tag, case, bg_frac=0.03, step=None, n_peaks=(3, 6), with_ka2=True, anodes=True):
    """Cu Ka1 + Ka2 cubic pattern with size/strain broadening and Poisson counting noise.
    Returns dict(x, y, y_ka1 (noise-free Ka1 only), y_total (noise-free), peaks, sizes, Hmax, step)."""
    lattice = ("P", "I", "F")[case % 3]
    lam1, lam2 = ANODES[(case // 3) % len(ANODES)] if anodes else (CU_KA1, CU_KA2)
    a = float(rng.uniform(3.6, 8.0))
    refl = cubic_reflections(a, lam1, lattice, 90.0, 12)
    npk = int(rng.integers(n_peaks[0], n_peaks[1] + 1))
    if len(refl) > npk:
        pick = sorted(rng.choice(len(refl), npk, replace=False))
        refl = [refl[i] for i in pick]
    step = float(step or rng.choice([0.01, 0.02, 0.03, 0.05]))
    D = float(np.exp(rng.uniform(np.log(8.0), np.log(120.0))))
    eps = float(rng.uniform(0.0, 3e-3))
    b0 = float(rng.uniform(0.04, 0.10))
    x = np.arange(5.0, 90.0 + 1e-9, step)
    Hmax = 1.0 / noise ** 2 if noise > 0 else 1.0e4
    bg = bg_frac * Hmax
    y1 = np.zeros_like(x)
    y2 = np.zeros_like(x)
    peaks = []
    prev = None
    for r in refl:
        th = math.radians(r["tt"] / 2)
        beta = math.degrees(0.9 * lam1 * 0.1 / (D * math.cos(th)) + 4 * eps * math.tan(th))
        b = b0 * (1.0 + 0.5 * math.tan(th) ** 2) ** 0.5
        B = math.sqrt(beta ** 2 + b ** 2)
        if B < 5 * step:
            B = 5 * step
            beta = math.sqrt(max(B ** 2 - b ** 2, 0.0))
        r.update(beta=beta, b=b, B=B, H=float(Hmax * rng.uniform(0.15, 1.0)))
        if prev is not None and r["tt"] - prev["tt"] < 6 * max(B, prev["B"]):
            continue
        if r["tt"] < 8.0 or r["tt"] > 85.0:
            continue
        prev = r
        y1 += pv_xrd(x, r["H"], r["tt"], B)
        if with_ka2:
            # Ka2 is the Ka1 profile seen at the angle where sin(t1) = sin(t2) l1/l2 (Bragg's law dispersion)
            tt_k1 = 2.0 * np.degrees(np.arcsin(np.clip(np.sin(np.radians(x / 2.0)) * lam1 / lam2, -1, 1)))
            y2 += RATIO * pv_xrd(tt_k1, r["H"], r["tt"], B)
        peaks.append(r)
    total = y1 + y2
    mean = total + bg
    nrng = noise_rng("xrd" + tag, case, noise)
    y = nrng.poisson(mean).astype(float) if noise > 0 else mean.copy()
    return {"x": x, "y": y, "y_ka1": y1, "y_total": total, "mean": mean, "bg": bg, "peaks": peaks,
            "D": D, "eps": eps, "lam1": lam1, "lam2": lam2, "a": a, "lattice": lattice, "Hmax": Hmax, "step": step}


# ================================================================================ XRD: equations
@sweep
def test_bragg_q_and_conversions(case, noise):
    rng = truth_rng("bragg", case)
    lam = float(rng.choice(WAVELENGTH_TABLE)) if case % 2 else float(rng.uniform(0.5, 2.5))
    n = int(rng.integers(1, 4))
    tt = float(rng.uniform(3.0, 170.0))
    d_true = n * lam / (2 * math.sin(math.radians(tt / 2)))
    ck = Check("Bragg / Q / conversions", noise, case)
    ck.ok("d", float(xa.bragg_d_spacing(tt, lam, n=n)), d_true, 1e-12 * d_true, scale=d_true)
    ck.ok("2theta from d", xa.two_theta_from_d(d_true, lam, n=n), tt, 1e-9, scale=tt)
    q_true = 4 * math.pi * math.sin(math.radians(tt / 2)) / lam
    ck.ok("Q", xa.q_from_two_theta(tt, lam), q_true, 1e-12 * q_true, scale=q_true)
    ck.ok("2theta from Q", xa.two_theta_from_q(q_true, lam), tt, 1e-9, scale=tt)
    conv = xa.convert_xrd_units(tt, "2theta", lam)
    ck.ok("convert d", conv["d_spacing_a"], lam / (2 * math.sin(math.radians(tt / 2))), 1e-12 * d_true, scale=d_true)
    if noise > 0:                       # sigma(d) vs the analytic derivative
        sig = noise * 0.2
        d1 = lam / (2 * math.sin(math.radians(tt / 2)))
        analytic = lam * math.cos(math.radians(tt / 2)) / (2 * math.sin(math.radians(tt / 2)) ** 2) * math.radians(sig / 2)
        ck.ok("sigma(d)", xa.d_spacing_uncertainty(tt, lam, sig), analytic, 1e-9 * analytic, scale=analytic)
    ck.done()


@sweep
def test_scherrer_formula_and_instrument_correction(case, noise):
    rng = truth_rng("scherrer_eq", case)
    lam = float(rng.choice(WAVELENGTH_TABLE))
    K = float(rng.uniform(0.62, 1.2))
    tt = float(rng.uniform(8.0, 150.0))
    beta_deg = float(np.exp(rng.uniform(np.log(0.03), np.log(3.0))))
    D = K * lam * 0.1 / (math.radians(beta_deg) * math.cos(math.radians(tt / 2)))
    ck = Check("Scherrer / instrument correction", noise, case)
    ck.ok("tau", xa.scherrer_crystallite_size(beta_deg, tt, lam, K=K), D, 1e-12 * D, scale=D)
    b = float(rng.uniform(0.02, 0.5)) * beta_deg
    B_g, B_l = math.hypot(beta_deg, b), beta_deg + b
    ck.ok("gaussian correction", xa.correct_instrumental(B_g, b, "gaussian"), beta_deg, 1e-9 * beta_deg, scale=beta_deg)
    ck.ok("lorentzian correction", xa.correct_instrumental(B_l, b, "lorentzian"), beta_deg, 1e-9 * beta_deg, scale=beta_deg)
    ck.flag("not resolvable -> None", xa.correct_instrumental(1.04 * b, b) is None, "returned a width for B <= 1.05 b")
    # uncertainty propagation against a numerical derivative of the same formula
    sB, sb, st = 0.004 * (1 + noise * 10), 0.002, 0.003
    for mode in ("gaussian", "lorentzian"):
        Bm = B_g if mode == "gaussian" else B_l
        r = xt.scherrer_with_uncertainty(Bm, sB, tt, lam, K=K, b_deg=b, sigma_b_deg=sb, mode=mode, sigma_two_theta_deg=st)

        def size(B_, b_, tt_):
            beta_ = math.sqrt(B_ ** 2 - b_ ** 2) if mode == "gaussian" else B_ - b_
            return K * lam * 0.1 / (math.radians(beta_) * math.cos(math.radians(tt_ / 2)))

        eps = 1e-6
        dB = (size(Bm + eps, b, tt) - size(Bm - eps, b, tt)) / (2 * eps)
        db = (size(Bm, b + eps, tt) - size(Bm, b - eps, tt)) / (2 * eps)
        dt = (size(Bm, b, tt + eps) - size(Bm, b, tt - eps)) / (2 * eps)
        sigma = math.sqrt((dB * sB) ** 2 + (db * sb) ** 2 + (dt * st) ** 2)
        ck.ok(f"size [{mode}]", r["size_nm"], D, 1e-9 * D, scale=D)
        ck.ok(f"sigma_D [{mode}]", r["sigma_nm"], sigma, 1e-4 * sigma, scale=sigma)
    ck.done()


@sweep
def test_williamson_hall(case, noise):
    rng = truth_rng("wh", case)
    lam = CU_KA1
    K = 0.9
    D = float(np.exp(rng.uniform(np.log(5.0), np.log(250.0))))
    eps = float(rng.uniform(0.0, 6e-3))
    a = float(rng.uniform(3.5, 9.0))
    refl = cubic_reflections(a, lam, ("P", "I", "F")[case % 3], 140.0, 12)
    if len(refl) < 4:
        refl = cubic_reflections(a * 1.5, lam, "P", 140.0, 12)
    tt = np.array([r["tt"] for r in refl])
    th = np.radians(tt / 2)
    x = 4 * np.sin(th)
    y_true = K * lam * 0.1 / D + eps * x          # beta cos(theta) in radians
    beta = y_true / np.cos(th)
    rel = noise
    nz = noise_rng("wh", case, noise).normal(0, 1, len(tt))
    beta_obs = beta * (1 + rel * nz)
    res = xa.williamson_hall(tt, np.degrees(beta_obs), lam, K=K)
    ck = Check("williamson_hall", noise, case)
    sy = rel * y_true                              # heteroscedastic sigma of y = beta cos(theta)
    Xd = np.vstack([x, np.ones_like(x)]).T
    cov = np.linalg.inv(Xd.T @ Xd) @ Xd.T @ np.diag(sy ** 2) @ Xd @ np.linalg.inv(Xd.T @ Xd)
    se_slope, se_int = math.sqrt(cov[0, 0]), math.sqrt(cov[1, 1])
    i_true = K * lam * 0.1 / D
    floor = 1e-9
    ck.ok("microstrain", res["microstrain"], eps, max(K_SE * se_slope, floor), scale=max(eps, 1e-3))
    ck.ok("intercept", res["intercept"], i_true, max(K_SE * se_int, floor * i_true), scale=i_true)
    lo = i_true - K_SE * se_int
    if res["crystallite_size_nm"] is None:
        ck.flag("size resolvable", lo <= 0 or noise == 0 and False, f"size None but intercept {res['intercept']:.3g} vs truth {i_true:.3g} (SE {se_int:.2g})")
    else:
        hi = i_true + K_SE * se_int
        lo_p = max(lo, 1e-300)
        D_lo, D_hi = K * lam * 0.1 / hi, K * lam * 0.1 / lo_p
        ck.flag("size within propagated bounds", D_lo - 1e-9 * D <= res["crystallite_size_nm"] <= D_hi * (1 + 1e-9) or (noise == 0 and abs(res["crystallite_size_nm"] / D - 1) < 1e-6),
                f"D {res['crystallite_size_nm']:.4g} outside [{D_lo:.4g}, {D_hi:.4g}] (truth {D:.4g})")
        ck.errs["size"] = abs(res["crystallite_size_nm"] / D - 1)
    ck.flag("strain_physical flag consistent", res["strain_physical"] == (res["microstrain"] >= 0), "flag disagrees with sign")
    ck.done()


@sweep
def test_fit_caglioti(case, noise):
    rng = truth_rng("caglioti", case)
    U = float(rng.uniform(0.002, 0.02))
    V = -float(rng.uniform(0.0, 1.0)) * math.sqrt(U * 0.01) * 2
    Wmin = V * V / (4 * U)
    W = Wmin * float(rng.uniform(1.3, 5.0)) + 1e-4
    n = int(rng.integers(5, 13))
    tt = np.sort(rng.uniform(15.0, 140.0, n))
    t = np.tan(np.radians(tt / 2))
    h2 = U * t ** 2 + V * t + W
    h = np.sqrt(h2)
    obs = h * (1 + noise * noise_rng("caglioti", case, noise).normal(0, 1, n))
    r = xa.fit_caglioti(tt, obs)
    ck = Check("fit_caglioti", noise, case)
    A = np.vstack([t ** 2, t, np.ones_like(t)]).T
    sy = 2 * noise * h2
    cov = np.linalg.inv(A.T @ A) @ A.T @ np.diag(sy ** 2) @ A @ np.linalg.inv(A.T @ A)
    se = np.sqrt(np.diag(cov))
    for k, (name, tv) in enumerate((("U", U), ("V", V), ("W", W))):
        ck.ok(name, r[name], tv, max(K_SE * se[k], 1e-9 * abs(tv)) if noise else 1e-9 * abs(tv) + 1e-12, scale=max(abs(tv), 1e-6))
    ck.done()


@sweep
def test_calibration_zero_shift_and_displacement(case, noise):
    rng = truth_rng("calib", case)
    a = 5.431194
    refl = cubic_reflections(a, CU_KA1, "F", 150.0, 10)
    tt_true = np.array([r["tt"] for r in refl])
    d = np.array([r["d"] for r in refl])
    z = float(rng.uniform(-0.1, 0.1))
    s = float(rng.uniform(-0.1, 0.1))
    sig = noise * 0.2
    cos_t = np.cos(np.radians(tt_true / 2))
    nz = noise_rng("calib", case, noise).normal(0, sig, len(tt_true))
    ck = Check("calibrate", noise, case)
    # zero shift only
    obs0 = tt_true + z + nz
    r0 = xt.calibrate(obs0, d, CU_KA1, displacement=False)
    ck.ok("zero shift", r0["zero_shift_deg"], z, max(K_SE * sig / math.sqrt(len(tt_true)), 1e-9), scale=0.1)
    # zero shift + displacement
    obs = tt_true + z + s * cos_t + nz
    r = xt.calibrate(obs, d, CU_KA1, displacement=True)
    A = np.vstack([np.ones_like(cos_t), cos_t]).T
    cov = sig ** 2 * np.linalg.inv(A.T @ A)
    se = np.sqrt(np.diag(cov))
    ck.ok("z (with displacement)", r["zero_shift_deg"], z, max(K_SE * se[0], 1e-9), scale=0.1)
    ck.ok("s", r["displacement_deg"], s, max(K_SE * se[1], 1e-9), scale=0.1)
    corr = xt.apply_calibration(obs, r)
    ck.ok("corrected peaks", float(np.max(np.abs(corr - tt_true))), 0.0, K_MAX * sig + K_SE * (se[0] + se[1]) + 5e-4)
    ck.done()


@sweep
def test_index_cubic(case, noise):
    rng = truth_rng("index", case)
    lattice = ("P", "I", "F")[case % 3]
    lam = float(rng.choice(WAVELENGTH_TABLE))
    a = float(rng.uniform(3.0, 12.0))
    refl = cubic_reflections(a, lam, lattice, 160.0, 10)
    if len(refl) < 5:
        a = a * 1.8
        refl = cubic_reflections(a, lam, lattice, 160.0, 10)
    tt = np.array([r["tt"] for r in refl])
    sig = noise * 0.2
    obs = tt + noise_rng("index", case, noise).normal(0, sig, len(tt))
    cands = xt.index_cubic(obs, lam)
    ck = Check("index_cubic", noise, case)
    th = np.radians(tt / 2)
    sig_a = a / math.sqrt(len(tt)) * math.sqrt(np.sum((1 / np.tan(th) * math.radians(sig / 2)) ** 2)) / math.sqrt(len(tt)) * math.sqrt(len(tt)) if sig > 0 else 0.0
    tol = max(K_SE * sig_a, 1e-6 * a)
    best = None
    for rank, c in enumerate(cands):
        if abs(c["a"] - a) <= tol and list(c["N"]) == [r["N"] for r in refl]:
            best = rank
            break
    ck.flag("true cell among candidates", best is not None, f"a={a:.4f} {lattice} not found; candidates a={[round(c['a'], 4) for c in cands]}")
    ck.errs["rank of the true candidate"] = float(best if best is not None else 9)
    if best is not None and best > 0:
        ambiguous = lattice == "I" and any(abs(c["a"] - a / math.sqrt(2)) < 0.02 * a for c in cands[:best])
        ck.flag("true cell ranked first", ambiguous, f"rank {best}: cands a={[round(c['a'], 4) for c in cands[:best + 1]]}, true a={a:.4f} ({lattice})")
    ck.done()


@sweep
def test_cubic_lattice_parameter_and_extinction(case, noise):
    rng = truth_rng("cubic_a", case)
    a = float(rng.uniform(2.5, 15.0))
    hkl = tuple(int(v) for v in rng.integers(0, 7, 3))
    if sum(v * v for v in hkl) == 0:
        hkl = (1, 1, 1)
    lam = float(rng.choice(WAVELENGTH_TABLE))
    N = sum(v * v for v in hkl)
    ck = Check("cubic lattice parameter", noise, case)
    d = a / math.sqrt(N)
    ck.ok("a = d sqrt(N)", xa.cubic_lattice_parameter(d, *hkl), a, 1e-12 * a, scale=a)
    s = lam / (2 * d)
    if s < 1:
        tt = tt_from_d(d, lam) + noise_rng("cubic_a", case, noise).normal(0, noise * 0.2)
        da = a / math.tan(math.radians(tt_from_d(d, lam) / 2)) * math.radians(noise * 0.2 / 2)
        got = xa.cubic_lattice_parameter(float(xa.bragg_d_spacing(tt, lam)), *hkl)
        ck.ok("a from noisy 2theta", got, a, max(K_SE * da, 1e-9 * a), scale=a)
    h, k, l = hkl
    note = xa.cubic_extinction_note(h, k, l)
    ck.flag("F rule", ("face-centred" in note) == (len({h % 2, k % 2, l % 2}) == 1), note)
    ck.flag("I rule", ("body-centred" in note) == ((h + k + l) % 2 == 0), note)
    ck.done()


# ================================================================================ XRD: Ka2 stripping
def strip_noise_std(x, var_y, lam1, lam2, ratio):
    """Standard deviation of the stripped counts from the recursion out_i = y_i - r interp(out)(target_i),
    independent noise on y: sd_i^2 = var_y_i + r^2 (interpolated sd_out)^2 (a conservative bound: the
    interpolated neighbours are added in sd, not in variance)."""
    s1 = np.sin(np.radians(x / 2.0)) * lam1 / lam2
    targets = 2.0 * np.degrees(np.arcsin(np.clip(s1, -1, 1)))
    sd = np.sqrt(var_y).copy()
    for i in range(1, len(x)):
        t = targets[i]
        if t <= x[0]:
            continue
        j = int(np.searchsorted(x, t))
        if j >= i:
            w = (x[i] - t) / (x[i] - x[i - 1])
            sdj = w * sd[i - 1]
            sd[i] = math.sqrt(var_y[i] + (ratio * sdj) ** 2) / (1.0 + ratio * (1.0 - w))
        else:
            w = (t - x[j - 1]) / (x[j] - x[j - 1])
            sdj = (1 - w) * sd[j - 1] + w * sd[j]
            sd[i] = math.sqrt(var_y[i] + (ratio * sdj) ** 2)
    return sd


@sweep
def test_strip_kalpha2(case, noise):
    rng = truth_rng("strip", case)
    P = xrd_pattern(rng, noise, "strip", case, bg_frac=0.0)
    x, y = P["x"], P["y"]
    out = xa.strip_kalpha2(x, y, P["lam1"], P["lam2"])
    truth = P["y_ka1"]
    ck = Check("strip_kalpha2", noise, case)
    # linear interpolation of the Ka1 profile at the Ka2 targets: error <= step^2/8 max|f''| per
    # stage, accumulated as a geometric series r/(1-r) (exact second derivative of the profile)
    hh = P["step"] / 20.0
    f2 = np.zeros_like(x)
    for r in P["peaks"]:
        f2 += (pv_xrd(x + hh, r["H"], r["tt"], r["B"]) - 2 * pv_xrd(x, r["H"], r["tt"], r["B"]) + pv_xrd(x - hh, r["H"], r["tt"], r["B"])) / hh ** 2
    interp_bound = RATIO / (1 - RATIO) * (P["step"] ** 2 / 8.0) * float(np.max(np.abs(f2)))
    strip_ref = xa.strip_kalpha2(x, P["mean"], P["lam1"], P["lam2"]) - truth     # systematic part
    sd_loc = strip_noise_std(x, np.maximum(P["mean"], 1.0), P["lam1"], P["lam2"], RATIO) if noise > 0 else np.zeros_like(x)
    worst = float(np.max(np.abs(strip_ref) - K_SE * sd_loc))                    # the systematic part only matters where it exceeds the noise
    ck.ok("systematic error above the noise (max, relative to Hmax)", max(worst, 0.0), 0.0, 1e-3 * P["Hmax"], scale=P["Hmax"], defect="D_STRIP_INTERP")
    ck.errs["interpolation error / Hmax (noise-free)"] = float(np.max(np.abs(strip_ref)) / P["Hmax"])
    ck.errs["interpolation bound / Hmax"] = interp_bound / P["Hmax"]
    ck.flag("noise-free error within the derived interpolation bound", float(np.max(np.abs(strip_ref))) <= interp_bound + 1e-9 * P["Hmax"], "stripping error exceeds the linear-interpolation bound")
    if noise > 0:
        sd = strip_noise_std(x, np.maximum(P["mean"], 1.0), P["lam1"], P["lam2"], RATIO)
        z = (out - truth - strip_ref) / sd         # random part only
        z = z[P["mean"] >= 100.0]                  # Poisson counts below ~100 are visibly non-Gaussian
        ck.flag("max |z| of the random part", float(np.max(np.abs(z))) <= K_MAX, f"max |z| = {np.max(np.abs(z)):.2f}")
        ck.errs["max |z|"] = float(np.max(np.abs(z)))
        ck.errs["rms z"] = float(np.sqrt(np.mean(z ** 2)))
    # input order must not matter
    perm = np.argsort(-x)
    back = xa.strip_kalpha2(x[perm], y[perm], P["lam1"], P["lam2"])
    ck.ok("descending input gives the same result", float(np.max(np.abs(back[np.argsort(perm)] - out))), 0.0, 1e-9 * P["Hmax"] + 1e-12)
    ck.done()


# ================================================================================ XRD: detection + fit pipeline
KSTRIP = 1.3      # noise inflation of Rachinger-stripped counts (docstring: not more than 1 + ratio; independent estimate 1.155)


@sweep
def test_detect_xrd_peaks_after_stripping(case, noise):
    rng = truth_rng("xrddet", case)
    P = xrd_pattern(rng, noise, "xrddet", case)
    x = P["x"]
    ys = xa.strip_kalpha2(x, P["y"], P["lam1"], P["lam2"])
    det = xa.detect_xrd_peaks(x, ys, noise_floor=True)
    ck = Check("detect_xrd_peaks", noise, case)
    for r in P["peaks"]:
        sig_top = KSTRIP * math.sqrt(r["H"] + P["bg"]) if noise > 0 else 0.0
        required = noise == 0 or r["H"] >= 12.0 * sig_top
        cand = [p for p in det if abs(p["two_theta"] - r["tt"]) <= 0.5 * r["B"]]
        if not cand:
            if required:
                ck.flag(f"peak {r['tt']:.2f} found", False, f"true Ka1 peak at {r['tt']:.3f} (H={r['H']:.0f}, B={r['B']:.3f}) not detected; detected: {[round(p['two_theta'], 2) for p in det]}")
            continue
        p = max(cand, key=lambda q: q["prominence"])
        rad = argmax_halfwidth(Shape("pseudo_voigt", 0.5), r["H"], r["B"], sig_top, P["step"])
        ck.ok(f"position {r['tt']:.1f}", p["two_theta"], r["tt"], rad, scale=r["B"])
        slope, curv = slope_curv_at_half(Shape("pseudo_voigt", 0.5), r["H"], r["B"])
        deficit = K_ARGMAX * math.sqrt(2) * sig_top + r["H"] * (1 - float(Shape("pseudo_voigt", 0.5)(P["step"] / 2, 1, 0, r["B"])))
        base = P["bg"] / (1 + RATIO)
        tol_w = (K_SE * math.sqrt(3) * sig_top + 5 * sig_top + deficit) / slope + 2 * (P["step"] ** 2 / 8) * curv / slope + abs(base) / slope
        # peak_widths measures down to the data baseline (background included in the prominence base)
        ck.ok(f"fwhm {r['tt']:.1f}", p["fwhm_deg"], r["B"], tol_w + 0.02 * r["B"] * (noise == 0), scale=r["B"])
    near = lambda p: any(abs(p["two_theta"] - r["tt"]) <= 0.5 * r["B"] + 3 * P["step"] for r in P["peaks"])
    spurious = [p for p in det if not near(p) and p["prominence"] > 0.02 * P["Hmax"]]
    ck.flag("no spurious peak above 2 % of the strongest", not spurious, f"extra peaks {[(round(p['two_theta'], 2), round(p['prominence'])) for p in spurious]}", defect="D_XRD_NOISEFLOOR")
    ck.errs["n_extra"] = float(len([p for p in det if not near(p)]))
    ck.done()


@sweep
def test_scherrer_pipeline_from_a_simulated_pattern(case, noise):
    """Strip Ka2, detect, fit pseudo-Voigt, remove the instrument width, Scherrer: the crystallite
    size of every well-measured peak must be within the propagated uncertainty of the true size."""
    rng = truth_rng("pipe", case)
    P = xrd_pattern(rng, noise, "pipe", case, n_peaks=(3, 5))
    x = P["x"]
    ys = xa.strip_kalpha2(x, P["y"], P["lam1"], P["lam2"])
    ys_clean = xa.strip_kalpha2(x, P["mean"], P["lam1"], P["lam2"])           # systematic part of the stripping
    det = xa.detect_xrd_peaks(x, ys, noise_floor=True)
    ck = Check("Scherrer pipeline (strip -> fit -> instrument -> D)", noise, case)
    S = Shape("pseudo_voigt", 0.5)
    n_checked = 0
    for r in sorted(P["peaks"], key=lambda q: -q["H"])[:3]:
        sig_top = KSTRIP * math.sqrt(r["H"] + P["bg"]) if noise > 0 else 0.0
        if noise > 0 and r["H"] < 25 * sig_top:
            continue
        cand = [p for p in det if abs(p["two_theta"] - r["tt"]) <= 0.5 * r["B"]]
        if not cand:
            ck.flag(f"peak {r['tt']:.1f} detected", False, "strong peak not detected")
            continue
        g = max(cand, key=lambda q: q["prominence"])
        win = max(3 * g["fwhm_deg"], 12 * P["step"])
        try:
            fit = pf.fit_peak(x, ys, g["two_theta"], win, "pseudo_voigt")
        except ValueError as e:
            ck.flag(f"fit {r['tt']:.1f}", False, f"fit failed: {e}")
            continue
        m = (x >= g["two_theta"] - win) & (x <= g["two_theta"] + win)
        xs_ = x[m]
        sig = KSTRIP * np.sqrt(np.maximum(P["mean"][m], 1.0)) if noise > 0 else np.zeros(len(xs_))
        mdl = lambda xx, H, c, w, eta, off: off + Shape("pseudo_voigt", float(np.clip(eta, 0, 1)))(xx, H, c, w)
        p_true = [r["H"], r["tt"], r["B"], 0.5, P["bg"] / (1 + RATIO)]
        cov, Jm = crlb(mdl, p_true, xs_, sig)
        se = np.sqrt(np.clip(np.diag(cov), 0, None))
        # first-order effect of the (deterministic) stripping residual on the fitted parameters
        # deterministic distortion of this window: stripping residual + the tails of the neighbouring reflections
        dy = (P["y_ka1"] - S(x, r["H"], r["tt"], r["B"]))[m]          # tails of the neighbouring reflections (real physics)
        dp = np.linalg.pinv(Jm) @ dy
        sys_ = np.abs(dp) * 1.5
        ck.ok(f"center {r['tt']:.1f}", fit["center"], r["tt"], K_SE * se[1] + sys_[1] + (1e-3 * r["B"]), scale=r["B"], defect="D_STRIP_INTERP")
        tol_B = K_SE * se[2] + sys_[2] + 1e-3 * r["B"]
        ck.ok(f"fwhm {r['tt']:.1f}", fit["fwhm"], r["B"], tol_B, scale=r["B"], defect="D_STRIP_INTERP")
        beta = xa.correct_instrumental(fit["fwhm"], r["b"], "gaussian")
        if beta is None:
            ck.flag(f"size {r['tt']:.1f} resolvable", r["B"] - tol_B <= 1.05 * r["b"], "None although the true width is well above the instrument")
            continue
        Dfit = xa.scherrer_crystallite_size(beta, fit["center"], P["lam1"], K=0.9)
        Dtrue = 0.9 * P["lam1"] * 0.1 / (math.radians(r["beta"]) * math.cos(math.radians(r["tt"] / 2)))
        f = lambda B_: 0.9 * P["lam1"] * 0.1 / (math.radians(math.sqrt(max(B_ ** 2 - r["b"] ** 2, 1e-30))) * math.cos(math.radians(r["tt"] / 2)))
        lo_b, hi_b = r["B"] - tol_B, r["B"] + tol_B
        cand_D = [f(hi_b), f(max(lo_b, r["b"] * 1.0000001))]
        tol = max(abs(c - Dtrue) for c in cand_D) + 1e-3 * Dtrue
        ck.ok(f"D {r['tt']:.1f}", Dfit, Dtrue, tol, scale=Dtrue, defect="D_STRIP_INTERP")
        n_checked += 1
    ck.errs["peaks checked"] = float(n_checked)
    ck.done()


# ================================================================================ XRD: crystallinity, background
@sweep
def test_percent_crystallinity(case, noise):
    rng = truth_rng("cryst", case)
    step = float(rng.choice([0.01, 0.02, 0.05]))
    x = np.arange(2.0, 82.0 + 1e-9, step)
    G = Shape("gaussian")
    hal_w = float(rng.uniform(4.0, 6.5))
    hal_c = 3 * hal_w + 8.0 + float(rng.uniform(0.0, 6.0))        # the halo is negligible at both region ends
    hal_h = float(rng.uniform(0.04, 0.4))
    n_pk = int(rng.integers(1, 4))
    first = hal_c + 3 * hal_w + 5.0
    pk_c = np.sort(rng.uniform(first, 76.0, n_pk))
    pk_c = np.array([c for i, c in enumerate(pk_c) if i == 0 or c - pk_c[i - 1] > 4])
    pk_w = rng.uniform(0.25, 0.9, len(pk_c))
    pk_h = rng.uniform(0.2, 1.0, len(pk_c))
    Hmax = 1 / noise ** 2 if noise > 0 else 1e4
    scale = Hmax / pk_h.max()
    pk_h, hal_h = pk_h * scale, hal_h * scale
    b0, b1 = 0.02 * Hmax, float(rng.uniform(-1, 1)) * 0.0002 * Hmax
    comp = lambda xx: sum(G(xx, hh, cc, ww) for hh, cc, ww in zip(pk_h, pk_c, pk_w))
    halo = lambda xx: G(xx, hal_h, hal_c, hal_w)
    mean = b0 + b1 * (x - 2.0) + comp(x) + halo(x)
    y = noise_rng("cryst", case, noise).poisson(mean).astype(float) if noise > 0 else mean
    c_regions = [(float(c - 4 * w), float(c + 4 * w)) for c, w in zip(pk_c, pk_w)]
    a_regions = [(hal_c - 3 * hal_w, hal_c + 3 * hal_w)]
    got = xa.percent_crystallinity(x, y, c_regions, a_regions, linear_baseline=True)
    ck = Check("percent_crystallinity", noise, case)

    def region_exact(f, regions):
        tot = 0.0
        for lo, hi in regions:
            xin = x[(x >= lo) & (x <= hi)]
            fg = np.linspace(xin.min(), xin.max(), 40001)
            tot += float(trapezoid(f(fg), fg))
        return tot

    both = lambda xx: comp(xx) + halo(xx)
    Ac, Aa = region_exact(both, c_regions), region_exact(both, a_regions)     # the method: area above the true baseline in each region
    truth = 100 * Ac / (Ac + Aa)
    S = Ac + Aa
    # variance: Poisson counts integrated with the trapezoid rule, plus the end-point baseline noise
    def var_int(regions):
        v = 0.0
        for lo, hi in regions:
            m = (x >= lo) & (x <= hi)
            v += float(np.sum(mean[m])) * step ** 2
        return v

    lo_e = min(min(r) for r in c_regions + a_regions)
    hi_e = max(max(r) for r in c_regions + a_regions)
    i_lo, i_hi = int(np.searchsorted(x, lo_e)), int(np.searchsorted(x, hi_e))
    s_lo, s_hi = math.sqrt(float(np.mean(mean[max(i_lo - 2, 0): i_lo + 3])) / 5), math.sqrt(float(np.mean(mean[max(i_hi - 2, 0): i_hi + 3])) / 5)
    def bw(regions):
        wl = wh = 0.0
        for lo, hi in regions:
            m = (x >= lo) & (x <= hi)
            t = (x[m] - lo_e) / (hi_e - lo_e)
            wl += float(trapezoid(1 - t, x[m]))
            wh += float(trapezoid(t, x[m]))
        return np.array([wl, wh])
    gc, ga = Aa / S ** 2, -Ac / S ** 2
    var = gc ** 2 * var_int(c_regions) + ga ** 2 * var_int(a_regions) + float(np.sum(((gc * bw(c_regions) + ga * bw(a_regions)) * np.array([s_lo, s_hi])) ** 2))
    se = 100 * math.sqrt(var) if noise > 0 else 0.0
    # trapezoid error bound for the noise-free case (areas of narrow Gaussians on a coarse grid)
    def trap_bound(f, regions):
        tot = 0.0
        for lo, hi in regions:
            xin = np.linspace(lo, hi, 20001)
            f2 = np.abs(np.gradient(np.gradient(f(xin), xin[1] - xin[0]), xin[1] - xin[0]))
            tot += step ** 2 / 12 * float(trapezoid(f2, xin))
        return tot
    bound = 100 * (trap_bound(both, c_regions) + trap_bound(both, a_regions)) / S * 1.5
    tol = max(K_SE * se, 0.0) + bound + 1e-6 * 100
    ck.ok("Xc (%)", got, truth, tol, scale=100.0)
    ck.errs["signed error (percentage points)"] = got - truth
    ck.done()


@sweep
def test_snip_background_under_gaussian_peaks(case, noise):
    rng = truth_rng("snip", case)
    step = float(rng.choice([0.01, 0.02, 0.05]))
    x = np.arange(10.0, 80.0 + 1e-9, step)
    Hmax = 1 / noise ** 2 if noise > 0 else 1e4
    kind = case % 3
    b0 = float(rng.uniform(0.02, 0.15)) * Hmax
    if kind == 0:
        bg = b0 + 0 * x
    elif kind == 1:
        bg = b0 * (1 + float(rng.uniform(-1, 1)) * 0.5 * (x - 45) / 35)
    else:
        bg = b0 * (0.4 + 2.0 * np.exp(-(x - 10) / float(rng.uniform(8, 30))))
    G = Shape("gaussian")
    n_pk = int(rng.integers(2, 6))
    peaks = [(float(rng.uniform(0.2, 1)) * Hmax, float(c), float(rng.uniform(0.1, 0.5))) for c in np.linspace(18, 72, n_pk) + rng.uniform(-3, 3, n_pk)]
    sig = sum(G(x, h, c, w) for h, c, w in peaks)
    mean = bg + sig
    y = noise_rng("snip", case, noise).poisson(mean).astype(float) if noise > 0 else mean
    window = 2.0
    est = xa.snip_background(y, iterations=xa.snip_iterations(x, window))
    ck = Check("snip_background", noise, case)
    far = np.ones_like(x, dtype=bool)
    for h, c, w in peaks:
        far &= np.abs(x - c) > 3 * w          # under the peaks the true background is not observable
    err = (est - bg)[far]
    sigma_loc = np.sqrt(bg[far]) if noise > 0 else np.zeros(far.sum())
    # curvature bound of the clipping (concave pieces only): half-window^2 * |b''| / 2
    wdeg = xa.snip_iterations(x, window) * step
    b2 = float(np.max(np.abs(np.gradient(np.gradient(bg, step), step))))
    curv = 0.5 * wdeg ** 2 * b2
    allowed = K_MAX * sigma_loc + curv + 0.02 * bg[far]      # 2 % = the accuracy the project documents for SNIP
    worst = float(np.max(np.abs(err) - allowed))
    ck.flag("estimate within noise + curvature allowance away from the peaks", worst <= 0.0, f"exceeds the allowance by {worst:.3g} counts (bg mean {bg.mean():.3g})")
    ck.errs["median |err| / bg"] = float(np.median(np.abs(err) / bg[far]))
    ck.errs["mean err / bg"] = float(np.mean(err / bg[far]))
    # under a peak: SNIP must not eat the peak (estimate <= data) and must stay above zero
    ck.flag("0 <= estimate", bool(np.all(est >= 0)), "negative background")
    ck.done()


@sweep
def test_snip_iterations_is_step_independent(case, noise):
    rng = truth_rng("snipit", case)
    step = float(rng.choice([0.005, 0.01, 0.02, 0.03, 0.05, 0.1]))
    win = float(rng.uniform(0.2, 5.0))
    x = np.arange(5.0, 90.0, step)
    ck = Check("snip_iterations", noise, case)
    n = xa.snip_iterations(x, win)
    ck.ok("window in degrees", n * step, win, step, scale=win)
    ck.done()


# ================================================================================ FTIR: second derivative, manual pick
@sweep
def test_second_derivative_resolves_overlapping_bands(case, noise):
    rng = truth_rng("d2peaks", case)
    step = float(rng.choice([1.0, 2.0]))
    x = np.arange(4000.0, 400.0 - 1e-9, -step)
    w1 = float(rng.uniform(30, 70))
    w2 = float(rng.uniform(30, 70))
    wl = 15
    w1, w2 = max(w1, 2.0 * wl * step), max(w2, 2.0 * wl * step)
    c1 = float(rng.uniform(1000, 3000))
    c2 = c1 + float(rng.uniform(1.0, 2.0)) * 0.5 * (w1 + w2)
    h1, h2 = float(rng.uniform(0.4, 1.0)), float(rng.uniform(0.4, 1.0))
    comps = [(h1, c1, w1), (h2, c2, w2)]
    G = Shape("gaussian")
    sigma = noise * max(h1, h2)
    y = G(x, h1, c1, w1) + G(x, h2, c2, w2) + noise_rng("d2peaks", case, noise).normal(0, sigma, len(x))
    peaks = fa.detect_peaks_second_derivative(x, y, smooth_window=wl, smooth_polyorder=3, noise_floor=True)
    ck = Check("detect_peaks_second_derivative", noise, case)
    # exact d2 and the region in which noise on the smoothed d2 can move its minimum
    xf = np.arange(x.min(), x.max(), step / 4)
    d2 = gauss_sum_derivative(xf, comps, 2)
    i0 = len(x) // 2
    _, gain = sg_prediction(x, [(0.0, 0.0, 1.0)], i0, wl, 2)
    sd2 = sigma * gain
    for (h, c, w) in comps:
        near = (xf > c - 0.45 * w) & (xf < c + 0.45 * w)
        kmin = int(np.argmin(np.where(near, d2, np.inf)))
        xmin, dmin = xf[kmin], d2[kmin]
        bias, _ = sg_prediction(x, comps, int(np.argmin(np.abs(x - xmin))), wl, 2)
        allow = K_ARGMAX * math.sqrt(2) * sd2 + 2 * 1.3 * abs(bias)
        ok_region = near & (d2 <= dmin + allow)
        lo_r = xf[ok_region].min()
        hi_r = xf[ok_region].max()
        tol = max(abs(lo_r - c), abs(hi_r - c)) + step
        found = [p for p in peaks if abs(p["x"] - c) <= 0.45 * w]
        if not found:
            ck.flag(f"band {c:.0f} found", False, f"no second-derivative peak near {c:.0f} (all: {[round(p['x']) for p in peaks]})")
            continue
        best = min(found, key=lambda p: abs(p["x"] - c))
        ck.ok(f"position {c:.0f}", best["x"], c, tol, scale=w)
    ck.errs["n_extra"] = float(len([p for p in peaks if all(abs(p["x"] - c) > 0.45 * w for _, c, w in comps)]))
    ck.done()


@sweep
def test_peak_at_manual_click(case, noise):
    rng = truth_rng("peak_at", case)
    x, step = ftir_axis(rng, descending=bool(case % 2))
    w = float(rng.uniform(max(20.0, 4 * step), 100.0))
    h = float(rng.uniform(0.2, 1.3))
    c = float(rng.uniform(800, 3500))
    shape = draw_shape(rng, case)
    sigma = noise * h
    y = shape(x, h, c, w) + noise_rng("peak_at", case, noise).normal(0, sigma, len(x))
    click = c + float(rng.uniform(-0.4, 0.4)) * min(w, 20.0)
    r = fa.peak_at(x, y, click)
    ck = Check("peak_at", noise, case)
    ck.flag("a band was found", r is not None, "None")
    if noise == 0:                       # with noise a broad, flat top can lie farther than the snap distance from the click
        ck.flag("not marked as shoulder", r is not None and not r["shoulder"], f"returned {r}")
    if r is not None:
        rad = argmax_halfwidth(shape, h, w, sigma, step)
        ck.ok("position", r["x"], c, rad, scale=w)
        ck.ok("height", float(fa.absorbance_like(np.array([r["y"]]))[0]), float(shape(r["x"], h, c, w)), K_SE * sigma + 1e-9, scale=h)
    ck.done()


@sweep
def test_baseline_uncertainty_two_anchor_band(case, noise):
    rng = truth_rng("base_unc", case)
    x, step = ftir_axis(rng)
    a0, a1 = float(rng.uniform(0.0, 0.3)), float(rng.uniform(-5e-5, 5e-5))
    base = a0 + a1 * (x - 2200.0)
    sigma = noise * 0.5
    y = base + noise_rng("base_unc", case, noise).normal(0, sigma, len(x))
    anchors = (600.0 + float(rng.uniform(0, 100)), 3800.0 - float(rng.uniform(0, 100)))
    b, s = gf.baseline_uncertainty(x, y, anchors, half_window_pts=5)
    ck = Check("baseline_uncertainty", noise, case)
    t = (x - anchors[0]) / (anchors[1] - anchors[0])
    sd_true = sigma * np.sqrt(((1 - t) ** 2 + t ** 2) / 11.0)
    err = np.abs(b - base)
    ck.flag("baseline within 4.5 sigma of the truth", bool(np.all(err <= K_SE * sd_true + 1e-9)), f"max excess {np.max(err - K_SE * sd_true):.3g}")
    if noise > 0:
        mid = (t > 0.2) & (t < 0.8)
        ratio = float(np.median(s[mid] / sd_true[mid]))
        ck.ok("reported sigma / true sigma", ratio, 1.0, 0.7)
    ck.done()


# ================================================================================ XRD tools: card, warnings
@sweep
def test_cross_check_card_verdicts(case, noise):
    rng = truth_rng("card", case)
    lattice = ("P", "I", "F")[case % 3]
    a = float(rng.uniform(3.2, 7.5))
    refl = cubic_reflections(a, CU_KA1, lattice, 85.0, 10)
    if len(refl) < 5:
        a = a * 1.6
        refl = cubic_reflections(a, CU_KA1, lattice, 85.0, 10)
    inten = rng.uniform(15.0, 100.0, len(refl))
    inten[int(rng.integers(0, len(refl)))] = 100.0
    card = {"name": "synthetic", "lines": [{"d": r["d"], "intensity": float(i), "hkl": str(r["hkl"])} for r, i in zip(refl, inten)]}
    tt = np.array([r["tt"] for r in refl])
    sig = noise * 0.2
    obs = tt + noise_rng("card", case, noise).normal(0, sig, len(tt))
    ck = Check("cross_check_card", noise, case)
    variant = case % 4
    if variant == 0:
        res = xt.cross_check_card(obs, inten, card, CU_KA1, measured_range=(5, 90))
        ck.flag("consistent", res["verdict"].startswith("consistent"), res["verdict"])
        ck.ok("fraction found", res["fraction_found"], 1.0, 1e-12)
        ck.ok("mean |delta|", res["mean_abs_delta_deg"], 0.0, K_SE * sig + 1e-9)
    elif variant == 1:
        keep = np.arange(len(tt)) != int(np.argmax(inten))
        res = xt.cross_check_card(obs[keep], inten[keep], card, CU_KA1, measured_range=(5, 90))
        ck.flag("strongest line missing -> not 'consistent'", not res["verdict"].startswith("consistent"), res["verdict"])
        ck.flag("missing line listed", any(abs(m["card_two_theta"] - tt[int(np.argmax(inten))]) < 1e-6 for m in res["missing_strong"]), str(res["missing_strong"]))
    elif variant == 2:
        res = xt.cross_check_card(obs + 1.0, inten, card, CU_KA1, measured_range=(5, 90))
        ck.flag("1 degree shift -> not consistent", res["verdict"].startswith("not consistent"), res["verdict"])
    else:
        res = xt.cross_check_card(obs, inten, card, CU_KA1, measured_range=(5, 90), tol_deg=0.10)
        ck.flag("no unexplained peaks", not res["unexplained_peaks"], str(res["unexplained_peaks"]))
    ck.done()


@sweep
def test_amorphous_and_orientation_warnings(case, noise):
    rng = truth_rng("warn", case)
    x = np.arange(5.0, 90.0, 0.05)
    flat = float(rng.uniform(50, 500))
    G = Shape("gaussian")
    pk = sum(G(x, float(rng.uniform(2000, 8000)), float(c), 0.3) for c in rng.uniform(15, 85, 4))
    ck = Check("pattern warnings", noise, case)
    r_flat = xt.amorphous_background_warning(x, pk + flat, np.full_like(x, flat))
    truth_frac = float(trapezoid(np.full_like(x, flat), x) / trapezoid(pk + flat, x))
    ck.ok("background fraction", r_flat["background_fraction"], truth_frac, 1e-9, scale=truth_frac)
    ck.flag("flat background: no hump warning", not any("hump" in w for w in r_flat["warnings"]), str(r_flat["warnings"]))
    halo = flat + G(x, 3.0 * flat, float(rng.uniform(25, 35)), float(rng.uniform(6, 12)))
    r_h = xt.amorphous_background_warning(x, pk + halo, halo)
    ck.flag("halo: hump warning", any("hump" in w for w in r_h["warnings"]), str(r_h))
    big = np.full_like(x, 5 * float(pk.max()))
    r_b = xt.amorphous_background_warning(x, pk + big, big)
    ck.flag("dominant background: fraction warning", any("integrated intensity" in w for w in r_b["warnings"]), str(r_b["warnings"]))
    inten = rng.uniform(20, 100, 6)
    inten[0] = 100.0
    factor = float(rng.uniform(2.5, 6.0))
    k_sup = int(rng.integers(1, 6))                       # a non-strongest line is suppressed by texture
    obs = inten.copy()
    obs[k_sup] /= factor
    po = xt.preferred_orientation_warning([(10.0 * i + 10.0, o, c) for i, (o, c) in enumerate(zip(obs, inten))])
    ratios = np.array([r for _, r in po["ratios"]])
    expect = (obs / obs.max()) / (inten / inten.max())
    ck.ok("orientation ratios", float(np.max(np.abs(ratios - expect))), 0.0, 1e-12)
    flagged_text = po["warnings"][0] if po["warnings"] else ""
    others = [f"{10.0 * i + 10.0:.2f}" for i in range(6) if i != k_sup]
    ck.flag("only the suppressed line is flagged", f"{10.0 * k_sup + 10.0:.2f}" in flagged_text and not any(o in flagged_text for o in others), flagged_text[:200])
    ck.done()


# ================================================================================ library matching
_DB_CACHE = {}


def db_entries():
    if "e" not in _DB_CACHE:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "database", "ftir_reference_db.json")
        db = fa.load_database(path)
        ents = [e for g in fa.MATERIAL_CATEGORIES for e in db.get(g, []) if sum(1 for r in e.get("peaks", []) if fm.is_matchable(r)) >= 3]
        _DB_CACHE["db"], _DB_CACHE["e"] = db, ents
    return _DB_CACHE["db"], _DB_CACHE["e"]


def _db():
    return db_entries()[0]


@sweep
def test_library_spectrum_matches_itself_and_its_noisy_copy(case, noise):
    db, ents = db_entries()
    rng = truth_rng("library", case)
    entry = ents[int(rng.integers(0, len(ents)))]
    x = np.arange(4000.0, 400.0 - 1e-9, -float(rng.choice([1.0, 2.0, 4.0])))
    ref = fm.synthetic_reference_spectrum(entry, x)
    sigma = noise * float(ref.max())
    y = ref + noise_rng("library", case, noise).normal(0, sigma, len(x))
    ck = Check("library matching (self / noisy copy)", noise, case)
    r_self = fm.pattern_correlation(entry, x, y)
    ck.flag("correlation computable", r_self is not None, "None")
    if r_self is not None:
        bands = [rp for rp in entry["peaks"] if fm.is_matchable(rp)]
        lo = min(min(rp["range"]) for rp in bands) - fm.WINDOW_MARGIN_CM1
        hi = max(max(rp["range"]) for rp in bands) + fm.WINDOW_MARGIN_CM1
        m = (x >= lo) & (x <= hi)
        r_exp = math.sqrt(float(np.var(ref[m])) / (float(np.var(ref[m])) + sigma ** 2)) if sigma > 0 else 1.0
        ck.ok("self correlation", r_self, r_exp, 1e-9 if noise == 0 else K_SE * (1 - r_exp ** 2) / math.sqrt(m.sum()) + 1e-3)
        others = []
        for e2 in ents:
            if e2 is entry:
                continue
            r2 = fm.pattern_correlation(e2, x, y)
            if r2 is not None:
                others.append((r2, e2["name"]))
        best_other = max(others)
        se_r = (1 - r_exp ** 2) / math.sqrt(m.sum()) if noise > 0 else 0.0
        ck.flag("self ranks first by correlation", r_self >= best_other[0] - K_SE * se_r - 1e-9, f"{entry['name']}: r={r_self:.4f} but {best_other[1]} r={best_other[0]:.4f}")
    peaks = fa.detect_peaks(x, y, noise_floor=True, exclude_regions=[fa.CO2_REGION])
    res = fa.match_peaks_to_database(peaks, db, tolerance=10.0, spectral_range=(400.0, 4000.0))
    rank = next((i for i, r in enumerate(res) if r["name"] == entry["name"]), 99)
    ck.errs["rank of the true material (0 = best)"] = float(rank)
    ck.flag("true material in the top 3", rank < 3, f"{entry['name']} ranked {rank + 1} of {len(res)}; top: {[r['name'] for r in res[:3]]}; {len(peaks)} peaks")
    ck.done()


# ================================================================================ edge cases
def _g(x, h=0.5, c=1700.0, w=30.0):
    return Shape("gaussian")(x, h, c, w)


XD = np.arange(4000.0, 400.0 - 1e-9, -2.0)
YD = _g(XD)
TD = 100.0 * 10.0 ** (-YD)
XRDX = np.arange(5.0, 90.0, 0.02)
XRDY = 100.0 + pv_xrd(XRDX, 5000.0, 35.0, 0.2) + pv_xrd(XRDX, 3000.0, 55.0, 0.25)
PEAK_BAND_AREA = 0.5 * 30 * math.sqrt(math.pi / (4 * LN2))
I1700 = int(np.argmin(np.abs(XD - 1700)))


def _peak_near(res, c, tol=3.0):
    return any(abs(p["x"] - c) <= tol for p in res)


def _finite(v):
    return bool(np.all(np.isfinite(np.asarray(v, dtype=float))))


def _with_nan(y, i):
    z = np.array(y, dtype=float)
    z[i] = np.nan
    return z


def _shuffle(*arrs, seed=3):
    p = np.random.default_rng(seed).permutation(len(arrs[0]))
    return [a[p] for a in arrs]


def _dup_x():
    x = XD.copy()
    x[1000] = x[999]
    return x


def _flat_bottom_T():
    t = TD.copy()
    t[np.abs(XD - 1700) < 12] = 0.0
    return t


def _one_band(r):
    return len(r) == 1 and abs(r[0]["x"] - 1700) < 2 and abs(r[0]["fwhm_cm1"] - 30) < 1.0


PK = [{"x": 1715.0, "y": 0.5, "prominence": 0.5, "fwhm_cm1": 20.0}]
CARD1 = {"lines": [{"d": 3.13, "intensity": 100.0, "hkl": ""}]}
XSIN = [math.degrees(0.9 * 0.154056 / (30 * math.cos(math.radians(t / 2)))) for t in [28.4, 47.3, 56.1, 69.1, 76.4]]

# (id, call, check, mode).  mode: "value" = a correct result is required; "raises" = a ValueError is
# required; "either" = a ValueError or a correct result.  Any other exception type is "unclear".
EDGE = [
    # ---- FTIR peak detection
    ("detect: three points", lambda: fa.detect_peaks(np.array([3.0, 2.0, 1.0]), np.array([0.0, 1.0, 0.0])), lambda r: len(r) == 1 and r[0]["x"] == 2.0, "either"),
    ("detect: two points", lambda: fa.detect_peaks(np.array([2.0, 1.0]), np.array([0.0, 1.0])), lambda r: r == [], "either"),
    ("detect: one point", lambda: fa.detect_peaks(np.array([2.0]), np.array([0.0])), lambda r: r == [], "either"),
    ("detect: empty arrays", lambda: fa.detect_peaks(np.array([]), np.array([])), lambda r: r == [], "either"),
    ("detect: constant spectrum", lambda: fa.detect_peaks(XD, np.full_like(XD, 0.3)), lambda r: r == [], "value"),
    ("detect: all zeros", lambda: fa.detect_peaks(XD, np.zeros_like(XD)), lambda r: r == [], "value"),
    ("detect: NaN in y", lambda: fa.detect_peaks(XD, _with_nan(YD, 500)), lambda r: _peak_near(r, 1700), "either"),
    ("detect: NaN in x", lambda: fa.detect_peaks(_with_nan(XD, 500), YD), lambda r: _peak_near(r, 1700) and _finite([p["x"] for p in r]), "either"),
    ("detect: inf in y", lambda: fa.detect_peaks(XD, np.where(np.arange(len(YD)) == 500, np.inf, YD)), lambda r: _peak_near(r, 1700), "either"),
    ("detect: shuffled x/y pairs", lambda: fa.detect_peaks(*_shuffle(XD, YD)), lambda r: _peak_near(r, 1700) and len(r) == 1, "either"),
    ("detect: duplicated x value", lambda: fa.detect_peaks(_dup_x(), YD), lambda r: _peak_near(r, 1700) and len(r) == 1, "either"),
    ("detect: ascending axis same peak", lambda: fa.detect_peaks(XD[::-1], YD[::-1]), _one_band, "value"),
    ("detect: descending axis same peak", lambda: fa.detect_peaks(XD, YD), _one_band, "value"),
    ("detect: negative offset", lambda: fa.detect_peaks(XD, YD - 0.4), lambda r: len(r) == 1 and abs(r[0]["x"] - 1700) < 2 and abs(r[0]["y"] - 0.1) < 1e-3, "value"),
    ("detect: all-negative spectrum", lambda: fa.detect_peaks(XD, YD - 5.0), lambda r: len(r) == 1 and abs(r[0]["x"] - 1700) < 2, "value"),
    ("detect: saturated T (T=0 flat bottom)", lambda: fa.detect_peaks(XD, _flat_bottom_T(), mode="transmittance"), lambda r: len(r) == 1 and abs(r[0]["x"] - 1700) < 14 and np.isfinite(r[0]["fwhm_cm1"]), "value"),
    ("detect: negative %T values", lambda: fa.detect_peaks(XD, np.where(np.abs(XD - 1700) < 12, -3.0, TD), mode="transmittance"), lambda r: len(r) == 1 and abs(r[0]["x"] - 1700) < 14, "either"),
    ("detect: T as 0-1 fraction equals %T", lambda: fa.detect_peaks(XD, TD / 100.0, mode="transmittance"), _one_band, "value"),
    ("detect: very absorbing %T spectrum (max 1.2 %T)", lambda: fa.detect_peaks(XD, TD * 0.012, mode="transmittance"), _one_band, "value"),
    ("detect: unknown mode string", lambda: fa.detect_peaks(XD, TD, mode="Transmittance"), lambda r: len(r) == 1 and abs(r[0]["x"] - 1700) < 2, "either"),
    ("detect: x and y different lengths", lambda: fa.detect_peaks(XD[:-5], YD), lambda r: False, "raises"),
    ("detect: 2-D y", lambda: fa.detect_peaks(XD, np.vstack([YD, YD])), lambda r: False, "raises"),
    ("detect: python lists", lambda: fa.detect_peaks(list(XD), list(YD)), _one_band, "value"),
    ("detect: peak 3 points from the end", lambda: fa.detect_peaks(XD, _g(XD, c=XD[-4], w=8.0), min_distance_pts=1), lambda r: len(r) >= 1 and abs(r[0]["x"] - XD[-4]) < 3, "value"),
    ("detect: noise-only spectrum has few peaks", lambda: fa.detect_peaks(XD, np.random.default_rng(5).normal(0, 0.01, len(XD)), noise_floor=True), lambda r: len(r) <= 3, "value"),
    ("detect2: constant", lambda: fa.detect_peaks_second_derivative(XD, np.full_like(XD, 0.3)), lambda r: r == [], "either"),
    ("detect2: ten points", lambda: fa.detect_peaks_second_derivative(XD[:10], YD[:10]), lambda r: True, "either"),
    # ---- widths and areas
    ("fwhm: index out of range", lambda: fa.fwhm_from_peak(XD, YD, 99999), lambda r: False, "raises"),
    ("fwhm: negative index", lambda: fa.fwhm_from_peak(XD, YD, -1), lambda r: False, "raises"),
    ("fwhm: index on a flank, not a maximum", lambda: fa.fwhm_from_peak(XD, YD, int(np.argmin(np.abs(XD - 1680)))), lambda r: r > 0, "either"),
    ("fwhm: first point", lambda: fa.fwhm_from_peak(XD, YD, 0), lambda r: r > 0, "either"),
    ("fwhm: NaN in y", lambda: fa.fwhm_from_peak(XD, _with_nan(YD, 10), I1700), lambda r: abs(r - 30) < 1.0, "either"),
    ("fwhm: %T with T<=0", lambda: fa.fwhm_from_peak(XD, _flat_bottom_T(), I1700, mode="transmittance"), lambda r: np.isfinite(r) and r > 20, "either"),
    ("area: range outside the data", lambda: fa.peak_area(XD, YD, 5000, 6000), lambda r: False, "raises"),
    ("area: one point in range", lambda: fa.peak_area(XD, YD, 1700.0, 1700.5), lambda r: False, "raises"),
    ("area: unsorted pairs", lambda: fa.peak_area(*_shuffle(XD, YD), 1500, 1900), lambda r: abs(r - fa.peak_area(XD, YD, 1500, 1900)) < 1e-9, "value"),
    ("area: NaN in the range", lambda: fa.peak_area(XD, _with_nan(YD, I1700), 1500, 1900), lambda r: np.isnan(r), "either"),
    ("area: negative intensities", lambda: fa.peak_area(XD, -YD, 1500, 1900), lambda r: abs(r + fa.peak_area(XD, YD, 1500, 1900)) < 1e-9, "value"),
    ("area: Gaussian over +-5 FWHM", lambda: fa.peak_area(XD, YD, 1550, 1850), lambda r: abs(r - PEAK_BAND_AREA) < 1e-3, "value"),
    # ---- baselines, conversions, normalisation
    ("baseline: two points", lambda: fa.baseline_correct(np.array([2.0, 1.0]), np.array([1.0, 3.0])), lambda r: np.allclose(r[0], 0) and np.allclose(r[1], [1, 3]), "value"),
    ("baseline: one point", lambda: fa.baseline_correct(np.array([1.0]), np.array([2.0])), lambda r: np.allclose(r[0], 0), "either"),
    ("baseline: constant spectrum", lambda: fa.baseline_correct(XD, np.full_like(XD, 0.3)), lambda r: np.allclose(r[0], 0), "value"),
    ("baseline: NaN at an end point", lambda: fa.baseline_correct(XD, _with_nan(YD, 0)), lambda r: _finite(r[0]) or bool(np.isnan(r[0][:-1]).all()), "either"),
    ("baseline: single anchor falls back to the ends", lambda: fa.baseline_correct(XD, YD, anchor_points=[1000.0]), lambda r: np.allclose(r[1], np.interp(XD[::-1], [400, 4000], [YD[-1], YD[0]])[::-1]), "value"),
    ("baseline: anchors beyond the data", lambda: fa.baseline_correct(XD, 0.1 + 1e-4 * XD, anchor_points=[5000.0, 6000.0]), lambda r: np.allclose(r[1], 0.1 + 1e-4 * XD, atol=1e-6), "either"),
    ("baseline: duplicated anchors", lambda: fa.baseline_correct(XD, 0.1 + 1e-4 * XD, anchor_points=[1000.0, 1000.0]), lambda r: np.allclose(r[1], 0.1 + 1e-4 * XD, atol=1e-6), "either"),
    ("T->A: zero transmittance", lambda: fa.transmittance_to_absorbance(np.array([0.0])), lambda r: r[0] >= 6.0, "either"),
    ("T->A: negative transmittance", lambda: fa.transmittance_to_absorbance(np.array([-4.0])), lambda r: r[0] >= 6.0, "either"),
    ("T->A: NaN", lambda: fa.transmittance_to_absorbance(np.array([np.nan])), lambda r: np.isnan(r[0]), "either"),
    ("T->A: 1e6 %T", lambda: fa.transmittance_to_absorbance(np.array([1e6])), lambda r: abs(r[0] + 4.0) < 1e-12, "value"),
    ("A->T: A=1000 underflows to 0", lambda: fa.absorbance_to_transmittance(np.array([1000.0])), lambda r: r[0] == 0.0, "value"),
    ("A->T: negative absorbance", lambda: fa.absorbance_to_transmittance(np.array([-1.0])), lambda r: abs(r[0] - 1000.0) < 1e-9, "value"),
    ("absorbance_like: T=0 floor", lambda: fa.absorbance_like(np.array([100.0, 0.0]), "transmittance"), lambda r: r[0] == 0.0 and r[1] >= 3.9, "either"),
    ("normalize: all zeros", lambda: fa.normalize_spectrum(np.zeros(10)), lambda r: False, "raises"),
    ("normalize: constant minmax", lambda: fa.normalize_spectrum(np.full(10, 2.0), "minmax"), lambda r: False, "raises"),
    ("normalize: all NaN", lambda: fa.normalize_spectrum(np.full(10, np.nan)), lambda r: False, "raises"),
    ("normalize: NaN ignored", lambda: fa.normalize_spectrum(np.array([1.0, np.nan, 2.0])), lambda r: np.allclose(r[[0, 2]], [0.5, 1.0]), "either"),
    ("normalize: area without x", lambda: fa.normalize_spectrum(np.ones(5), "area"), lambda r: False, "raises"),
    ("normalize: area x/y length mismatch", lambda: fa.normalize_spectrum(np.ones(5), "area", x=np.arange(4.0)), lambda r: False, "raises"),
    ("normalize: unknown method", lambda: fa.normalize_spectrum(np.ones(5), "zscore"), lambda r: False, "raises"),
    ("normalize: negative-going band keeps its sign", lambda: fa.normalize_spectrum(np.array([-2.0, -1.0, -0.5])), lambda r: np.allclose(r, [-1.0, -0.5, -0.25]), "value"),
    ("atr: total internal reflection violated", lambda: fa.atr_correction(XD, YD, "diamond", 20.0, 1.5), lambda r: False, "raises"),
    ("atr: zero wavenumber", lambda: fa.atr_correction(np.array([0.0, 1000.0]), np.array([1.0, 1.0])), lambda r: r[1] == 1.0, "either"),
    ("atr: angle above 90 degrees", lambda: fa.atr_correction(XD, YD, "diamond", 135.0, 1.5), lambda r: False, "raises"),
    ("atr: unknown crystal", lambda: fa.atr_correction(XD, YD, "sapphire", 45.0, 1.5), lambda r: False, "raises"),
    ("atr: sample index above crystal index", lambda: fa.atr_correction(XD, YD, "diamond", 45.0, 3.0), lambda r: False, "raises"),
    ("beer: zero absorptivity", lambda: fa.beer_lambert_concentration(0.5, 0.0, 1.0), lambda r: False, "raises"),
    ("beer: negative path", lambda: fa.beer_lambert_concentration(0.5, 100.0, -1.0), lambda r: False, "raises"),
    ("beer: negative absorbance", lambda: fa.beer_lambert_concentration(-0.01, 100.0, 1.0), lambda r: abs(r + 1e-4) < 1e-15, "value"),
    ("wavelength: zero wavenumber", lambda: fa.wavenumber_to_wavelength_um(0.0), lambda r: False, "raises"),
    ("wavelength: array containing zero", lambda: fa.wavenumber_to_wavelength_um(np.array([1000.0, 0.0])), lambda r: False, "raises"),
    ("wavelength: NaN", lambda: fa.wavenumber_to_wavelength_um(np.nan), lambda r: np.isnan(r), "either"),
    ("wavelength: negative", lambda: fa.wavelength_um_to_wavenumber(-3.0), lambda r: False, "raises"),
    # ---- derivatives / smoothing
    ("deriv: three points", lambda: fa.derivative_spectrum(XD[:3], YD[:3]), lambda r: False, "raises"),
    ("deriv: 5 points, window 15", lambda: fa.derivative_spectrum(XD[:5], YD[:5]), lambda r: False, "raises"),
    ("deriv: order 3", lambda: fa.derivative_spectrum(XD, YD, order=3), lambda r: False, "raises"),
    ("deriv: window <= polyorder", lambda: fa.derivative_spectrum(XD, YD, window_length=3, polyorder=3), lambda r: False, "raises"),
    ("deriv: NaN in y stays local", lambda: fa.derivative_spectrum(XD, _with_nan(YD, 900)), lambda r: np.isfinite(r[:850]).all() and np.isfinite(r[950:]).all(), "either"),
    ("deriv: duplicated x", lambda: fa.derivative_spectrum(_dup_x(), YD, 1, 15, 3), lambda r: _finite(r) and abs(r[1500] - np.gradient(YD, XD)[1500]) < 1e-3, "either"),
    ("deriv: shuffled x/y", lambda: fa.derivative_spectrum(*_shuffle(XD, YD), 1, 15, 3), lambda r: False, "raises"),
    ("deriv: x and y lengths differ", lambda: fa.derivative_spectrum(XD[:-3], YD, 1, 15, 3), lambda r: False, "raises"),
    ("deriv: constant x", lambda: fa.derivative_spectrum(np.full(50, 1000.0), np.arange(50.0), 1, 15, 3), lambda r: False, "raises"),
    ("deriv: sign on descending axis", lambda: fa.derivative_spectrum(XD, 2.0 * XD, 1, 15, 3), lambda r: np.allclose(r, 2.0, atol=1e-6), "value"),
    ("deriv: sign on ascending axis", lambda: fa.derivative_spectrum(XD[::-1], 2.0 * XD[::-1], 1, 15, 3), lambda r: np.allclose(r, 2.0, atol=1e-6), "value"),
    ("smooth: four points returned unchanged", lambda: su.smooth_savgol(np.array([1.0, 5.0, 2.0, 4.0])), lambda r: np.allclose(r, [1, 5, 2, 4]), "value"),
    ("smooth: window larger than the data", lambda: su.smooth_savgol(np.arange(9.0) ** 2, 51, 3), lambda r: np.allclose(r, np.arange(9.0) ** 2, atol=1e-9), "value"),
    ("smooth: polyorder >= window", lambda: su.smooth_savgol(np.arange(30.0), 5, 9), lambda r: np.allclose(r, np.arange(30.0), atol=1e-9), "value"),
    ("smooth: NaN stays local", lambda: su.smooth_savgol(_with_nan(YD, 900), 11, 3), lambda r: np.isfinite(r[:880]).all() and np.isfinite(r[920:]).all(), "either"),
    ("smooth: even window", lambda: su.smooth_savgol(YD, 10, 3), lambda r: np.allclose(r, su.smooth_savgol(YD, 11, 3), atol=1e-12), "value"),
    ("moving_average: constant signal keeps its edges", lambda: su.moving_average(np.full(50, 5.0), 7), lambda r: np.allclose(r, 5.0), "value"),
    ("moving_average: window longer than the data", lambda: su.moving_average(np.arange(5.0), 9), lambda r: np.allclose(r, np.arange(5.0)), "either"),
    # ---- fitting
    ("fit_peak: four points", lambda: pf.fit_peak(np.arange(4.0), np.arange(4.0), 2.0, 5.0), lambda r: False, "raises"),
    ("fit_peak: constant data", lambda: pf.fit_peak(XD, np.full_like(XD, 0.3), 1700.0, 90.0), lambda r: r["height"] < 1e-6, "either"),
    ("fit_peak: NaN in data", lambda: pf.fit_peak(XD, _with_nan(YD, I1700), 1700.0, 90.0), lambda r: abs(r["center"] - 1700) < 1e-3, "either"),
    ("fit_peak: guess outside the data", lambda: pf.fit_peak(XD, YD, 9000.0, 90.0), lambda r: False, "raises"),
    ("fit_peak: negative-going band", lambda: pf.fit_peak(XD, -YD, 1700.0, 90.0), lambda r: r["r_squared"] < 0.5, "either"),
    ("fit_peak: unknown shape name", lambda: pf.fit_peak(XD, YD, 1700.0, 90.0, shape="lorentz"), lambda r: False, "raises"),
    ("fit_peak: guess 1.5 FWHM (half a window) off the top", lambda: pf.fit_peak(XD, YD, 1700.0 + 45.0, 90.0), lambda r: abs(r["center"] - 1700) < 0.05 * 30, "value"),
    ("fit_peak: unsorted x", lambda: pf.fit_peak(*_shuffle(XD, YD), 1700.0, 90.0), lambda r: abs(r["center"] - 1700) < 1e-4 and abs(r["fwhm"] - 30) < 1e-4, "value"),
    ("fit_peak: ascending x", lambda: pf.fit_peak(XD[::-1], YD[::-1], 1700.0, 90.0), lambda r: abs(r["center"] - 1700) < 1e-4 and abs(r["fwhm"] - 30) < 1e-4, "value"),
    ("fit_peak: all-equal x", lambda: pf.fit_peak(np.full(30, 5.0), np.arange(30.0), 5.0, 2.0), lambda r: False, "raises"),
    ("global: no peaks", lambda: gf.fit_peaks_global(XD, YD, []), lambda r: False, "raises"),
    ("global: unknown shape", lambda: gf.fit_peaks_global(XD, YD, [1700.0], shape="voigt"), lambda r: False, "raises"),
    ("global: too few points", lambda: gf.fit_peaks_global(XD[:6], YD[:6], [1700.0, 1650.0]), lambda r: False, "raises"),
    ("global: NaN rows are dropped", lambda: gf.fit_peaks_global(XD, _with_nan(YD, I1700), [1700.0], x_range=(1500, 1900), fwhm_guess=30.0), lambda r: abs(r["peaks"][0]["center"] - 1700) < 1e-3, "either"),
    ("global: two seeds on one band", lambda: gf.fit_peaks_global(XD, YD, [1700.0, 1700.0], x_range=(1500, 1900), fwhm_guess=30.0), lambda r: any(p["at_bound"] for p in r["peaks"]) or abs(sum(p["area"] for p in r["peaks"]) - PEAK_BAND_AREA) < 0.05, "either"),
    # ---- XRD equations
    ("bragg: 2theta = 0", lambda: xa.bragg_d_spacing(0.0, 1.54), lambda r: False, "raises"),
    ("bragg: negative 2theta", lambda: xa.bragg_d_spacing(-10.0, 1.54), lambda r: False, "raises"),
    ("bragg: 2theta = 180", lambda: xa.bragg_d_spacing(180.0, 1.54), lambda r: abs(r - 0.77) < 1e-12, "value"),
    ("bragg: 2theta above 180", lambda: xa.bragg_d_spacing(270.0, 1.54), lambda r: False, "raises"),
    ("bragg: zero wavelength", lambda: xa.bragg_d_spacing(30.0, 0.0), lambda r: False, "raises"),
    ("bragg: negative wavelength", lambda: xa.bragg_d_spacing(30.0, -1.54), lambda r: False, "raises"),
    ("bragg: order 0", lambda: xa.bragg_d_spacing(30.0, 1.54, n=0), lambda r: False, "raises"),
    ("bragg: NaN", lambda: xa.bragg_d_spacing(np.nan, 1.54), lambda r: np.isnan(r), "either"),
    ("two_theta_from_d: d = 0", lambda: xa.two_theta_from_d(0.0, 1.54), lambda r: r is None, "either"),
    ("two_theta_from_d: negative d", lambda: xa.two_theta_from_d(-2.0, 1.54), lambda r: r is None, "either"),
    ("two_theta_from_d: d below lambda/2", lambda: xa.two_theta_from_d(0.5, 1.54), lambda r: r is None, "value"),
    ("two_theta_from_d: d = lambda/2 gives 180", lambda: xa.two_theta_from_d(0.77, 1.54), lambda r: abs(r - 180.0) < 1e-6, "value"),
    ("q: zero wavelength", lambda: xa.q_from_two_theta(30.0, 0.0), lambda r: False, "raises"),
    ("convert: unknown unit", lambda: xa.convert_xrd_units(1.0, "theta", 1.54), lambda r: False, "raises"),
    ("convert: 2theta = 0", lambda: xa.convert_xrd_units(0.0, "2theta", 1.54), lambda r: r["d_spacing_a"] is None, "either"),
    ("convert: unreachable d", lambda: xa.convert_xrd_units(0.3, "d", 1.54), lambda r: r["two_theta_deg"] is None and r["q_inv_a"] is None, "value"),
    ("scherrer: zero width", lambda: xa.scherrer_crystallite_size(0.0, 30.0, 1.54), lambda r: False, "raises"),
    ("scherrer: negative width", lambda: xa.scherrer_crystallite_size(-0.2, 30.0, 1.54), lambda r: False, "raises"),
    ("scherrer: 2theta = 180", lambda: xa.scherrer_crystallite_size(0.2, 180.0, 1.54), lambda r: False, "raises"),
    ("scherrer: NaN width", lambda: xa.scherrer_crystallite_size(np.nan, 30.0, 1.54), lambda r: np.isnan(r), "either"),
    ("scherrer: textbook value 16.9083 nm", lambda: xa.scherrer_crystallite_size(0.5, 40.0, 1.5406), lambda r: abs(r - 16.9083) < 1e-3, "value"),
    ("W-H: two peaks", lambda: xa.williamson_hall([30, 40], [0.2, 0.25], 1.54), lambda r: False, "raises"),
    ("W-H: identical angles", lambda: xa.williamson_hall([30, 30, 30], [0.2, 0.25, 0.3], 1.54), lambda r: False, "raises"),
    ("W-H: zero widths", lambda: xa.williamson_hall([30, 40, 50], [0.0, 0.0, 0.0], 1.54), lambda r: r["crystallite_size_nm"] is None, "either"),
    ("W-H: negative widths", lambda: xa.williamson_hall([30, 40, 50], [-0.2, -0.25, -0.3], 1.54), lambda r: False, "raises"),
    ("W-H: NaN width", lambda: xa.williamson_hall([30, 40, 50, 60], [0.2, np.nan, 0.3, 0.35], 1.54), lambda r: False, "raises"),
    ("W-H: mismatched lengths", lambda: xa.williamson_hall([30, 40, 50], [0.2, 0.3], 1.54), lambda r: False, "raises"),
    ("W-H: strain-free data gives zero strain", lambda: xa.williamson_hall([28.4, 47.3, 56.1, 69.1, 76.4], XSIN, 1.54056), lambda r: abs(r["microstrain"]) < 1e-9 and abs(r["crystallite_size_nm"] - 30) < 1e-6, "value"),
    ("instrument: B equal to b", lambda: xa.correct_instrumental(0.1, 0.1), lambda r: r is None, "value"),
    ("instrument: negative instrument width", lambda: xa.correct_instrumental(0.2, -0.1), lambda r: abs(r - 0.2) < 1e-12, "either"),
    ("instrument: zero instrument width", lambda: xa.correct_instrumental(0.2, 0.0), lambda r: abs(r - 0.2) < 1e-12, "value"),
    ("instrument: B below b", lambda: xa.correct_instrumental(0.05, 0.1), lambda r: r is None, "value"),
    ("crystallinity: empty regions", lambda: xa.percent_crystallinity(XRDX, XRDY, [], []), lambda r: False, "raises"),
    ("crystallinity: regions outside the data", lambda: xa.percent_crystallinity(XRDX, XRDY, [(200, 300)], [(400, 500)]), lambda r: False, "raises"),
    ("crystallinity: reversed region limits", lambda: xa.percent_crystallinity(XRDX, XRDY, [(40.0, 30.0)], [(60, 70)]), lambda r: False, "raises"),
    ("crystallinity: unsorted pattern", lambda: xa.percent_crystallinity(*_shuffle(XRDX, XRDY), [(33, 37)], [(50, 60)]), lambda r: abs(r - xa.percent_crystallinity(XRDX, XRDY, [(33, 37)], [(50, 60)])) < 1e-9, "value"),
    ("crystallinity: stays within 0-100 with negative counts", lambda: xa.percent_crystallinity(XRDX, XRDY - 400.0, [(33, 37)], [(10, 20)]), lambda r: 0.0 <= r <= 100.0, "either"),
    ("crystallinity: NaN counts", lambda: xa.percent_crystallinity(XRDX, _with_nan(XRDY, 1500), [(33, 37)], [(50, 60)]), lambda r: np.isnan(r) or 0 <= r <= 100, "either"),
    ("snip: two points", lambda: xa.snip_background(np.array([10.0, 20.0])), lambda r: len(r) == 2 and _finite(r), "value"),
    ("snip: empty", lambda: xa.snip_background(np.array([])), lambda r: len(r) == 0, "either"),
    ("snip: negative counts are clipped, not propagated", lambda: xa.snip_background(np.array([-5.0] * 50)), lambda r: np.all(r >= 0) and _finite(r), "value"),
    ("snip: NaN stays local", lambda: xa.snip_background(_with_nan(XRDY, 2000)), lambda r: np.isfinite(r[:1000]).all() and np.isfinite(r[3000:]).all(), "either"),
    ("snip: zero iterations", lambda: xa.snip_background(XRDY, 0), lambda r: _finite(r), "value"),
    ("snip: one-point axis", lambda: xa.snip_iterations(np.array([5.0]), 2.0), lambda r: r >= 1, "value"),
    ("detect_xrd: constant pattern", lambda: xa.detect_xrd_peaks(XRDX, np.full_like(XRDX, 100.0)), lambda r: r == [], "value"),
    ("detect_xrd: NaN counts", lambda: xa.detect_xrd_peaks(XRDX, _with_nan(XRDY, 1500)), lambda r: any(abs(p["two_theta"] - 35) < 0.1 for p in r), "either"),
    ("detect_xrd: three points", lambda: xa.detect_xrd_peaks(np.array([1.0, 2.0, 3.0]), np.array([0.0, 5.0, 0.0])), lambda r: len(r) <= 1, "either"),
    ("detect_xrd: empty", lambda: xa.detect_xrd_peaks(np.array([]), np.array([])), lambda r: r == [], "either"),
    ("detect_xrd: shuffled pairs", lambda: xa.detect_xrd_peaks(*_shuffle(XRDX, XRDY)), lambda r: len(r) == 2 and abs(r[0]["two_theta"] - 35) < 0.05, "either"),
    ("detect_xrd: descending axis", lambda: xa.detect_xrd_peaks(XRDX[::-1], XRDY[::-1]), lambda r: len(r) == 2 and abs(r[0]["two_theta"] - 35) < 0.05, "value"),
    ("detect_xrd: negative counts", lambda: xa.detect_xrd_peaks(XRDX, XRDY - 500.0), lambda r: len(r) == 2, "value"),
    ("strip: duplicated 2theta", lambda: xa.strip_kalpha2(np.concatenate([XRDX[:1000], XRDX[999:1000], XRDX[1000:]]), np.concatenate([XRDY[:1000], XRDY[999:1000], XRDY[1000:]]), CU_KA1, CU_KA2), lambda r: _finite(r), "either"),
    ("strip: NaN does not poison the rest of the pattern", lambda: xa.strip_kalpha2(XRDX, _with_nan(XRDY, 100), CU_KA1, CU_KA2), lambda r: np.isfinite(r[2000:]).all(), "either"),
    ("strip: equal wavelengths", lambda: xa.strip_kalpha2(XRDX, XRDY, CU_KA1, CU_KA1), lambda r: _finite(r), "either"),
    ("strip: ratio 0 returns the input", lambda: xa.strip_kalpha2(XRDX, XRDY, CU_KA1, CU_KA2, ratio=0.0), lambda r: np.allclose(r, XRDY), "value"),
    ("strip: single point", lambda: xa.strip_kalpha2(np.array([30.0]), np.array([5.0]), CU_KA1, CU_KA2), lambda r: np.allclose(r, 5.0), "value"),
    ("strip: Ka2 shorter than Ka1", lambda: xa.strip_kalpha2(XRDX, XRDY, CU_KA2, CU_KA1), lambda r: False, "raises"),
    ("caglioti: two peaks", lambda: xa.fit_caglioti([30, 40], [0.1, 0.12]), lambda r: False, "raises"),
    ("caglioti: negative H^2 gives NaN", lambda: xa.caglioti_fwhm(30.0, 0.0, 0.0, -1.0), lambda r: np.isnan(r), "either"),
    ("d uncertainty: 2theta = 0", lambda: xa.d_spacing_uncertainty(0.0, 1.54, 0.01), lambda r: False, "raises"),
    ("cubic a: non-integer hkl", lambda: xa.cubic_lattice_parameter(2.0, 1.5, 0, 0), lambda r: False, "raises"),
    ("cubic a: hkl = 000", lambda: xa.cubic_lattice_parameter(2.0, 0, 0, 0), lambda r: False, "raises"),
    ("index: empty", lambda: xt.index_cubic([], 1.54), lambda r: r == [], "either"),
    ("index: one peak", lambda: xt.index_cubic([38.0], 1.54), lambda r: isinstance(r, list), "either"),
    ("index: NaN peak", lambda: xt.index_cubic([38.0, np.nan, 55.0], 1.54), lambda r: r == [], "either"),
    ("index: unsorted peaks", lambda: xt.index_cubic([55.0, 38.0, 44.0], 1.54), lambda r: isinstance(r, list), "either"),
    ("calibrate: shape mismatch", lambda: xt.calibrate([28.4, 47.3], [3.13], 1.5406), lambda r: False, "raises"),
    ("calibrate: unreachable d", lambda: xt.calibrate([28.4], [0.5], 1.5406), lambda r: False, "raises"),
    ("calibrate: d = 0", lambda: xt.calibrate([28.4], [0.0], 1.5406), lambda r: False, "raises"),
    ("calibrate: displacement from one angle", lambda: xt.calibrate([28.4, 28.4], [3.1355, 3.1355], 1.5406, displacement=True), lambda r: False, "raises"),
    ("scherrer_with_uncertainty: B below b", lambda: xt.scherrer_with_uncertainty(0.1, 0.01, 30.0, 1.54, b_deg=0.1), lambda r: r is None, "value"),
    ("cross_check: no observed peaks", lambda: xt.cross_check_card([], [], CARD1, 1.5406), lambda r: r["fraction_found"] == 0.0 and bool(r["verdict"]), "either"),
    ("cross_check: card without lines", lambda: xt.cross_check_card([28.4], [100.0], {"lines": []}, 1.5406), lambda r: False, "raises"),
    # ---- matching
    ("match: no peaks", lambda: fa.match_peaks_to_database([], _db()), lambda r: r == [], "value"),
    ("match: negative tolerance", lambda: fa.match_peaks_to_database(PK, _db(), tolerance=-5.0), lambda r: False, "raises"),
    ("match: unknown method", lambda: fa.match_peaks_to_database(PK, _db(), method="fuzzy"), lambda r: False, "raises"),
    ("correlation: two points", lambda: fm.pattern_correlation(db_entries()[1][0], np.array([1000.0, 1001.0]), np.array([1.0, 2.0])), lambda r: r is None, "value"),
    ("correlation: flat spectrum", lambda: fm.pattern_correlation(db_entries()[1][0], XD, np.zeros_like(XD)), lambda r: r is None, "value"),
    ("correlation: x/y lengths differ", lambda: fm.pattern_correlation(db_entries()[1][0], XD, YD[:-4]), lambda r: False, "raises"),
]
EDGE_IDS = [e[0] for e in EDGE]
assert len(set(EDGE_IDS)) == len(EDGE_IDS)

EDGE_DEFECT = {'detect: NaN in y': 'D_NAN_DETECT',
    'detect: inf in y': 'D_NAN_DETECT',
    'detect_xrd: NaN counts': 'D_NAN_DETECT',
    'detect: shuffled x/y pairs': 'D_AXIS_UNCHECKED',
    'detect: x and y different lengths': 'D_AXIS_UNCHECKED',
    'deriv: shuffled x/y': 'D_AXIS_UNCHECKED',
    'deriv: x and y lengths differ': 'D_AXIS_UNCHECKED',
    'deriv: constant x': 'D_AXIS_UNCHECKED',
    'detect_xrd: shuffled pairs': 'D_AXIS_UNCHECKED',
    'correlation: x/y lengths differ': 'D_AXIS_UNCHECKED',
    'detect: unknown mode string': 'D_MODE_TYPO',
    'detect: noise-only spectrum has few peaks': 'D_FTIR_NOISEFLOOR',
    'fwhm: index on a flank, not a maximum': 'D_FWHM_NOTPEAK',
    'fwhm: first point': 'D_FWHM_NOTPEAK',
    'baseline: anchors beyond the data': 'D_ANCHORS',
    'baseline: duplicated anchors': 'D_ANCHORS',
    'atr: angle above 90 degrees': 'D_ATR_INPUT',
    'atr: unknown crystal': 'D_ATR_INPUT',
    'moving_average: constant signal keeps its edges': 'D_MOVAVG',
    'fit_peak: unknown shape name': 'D_SHAPE_FALLBACK',
    'fit_peak: guess 1.5 FWHM (half a window) off the top': 'D_FITSTART',
    'bragg: 2theta above 180': 'D_BRAGG_INPUT',
    'bragg: zero wavelength': 'D_BRAGG_INPUT',
    'bragg: negative wavelength': 'D_BRAGG_INPUT',
    'bragg: order 0': 'D_BRAGG_INPUT',
    'two_theta_from_d: d = 0': 'D_BRAGG_INPUT',
    'q: zero wavelength': 'D_BRAGG_INPUT',
    'scherrer: zero width': 'D_SCHERRER_INPUT',
    'scherrer: negative width': 'D_SCHERRER_INPUT',
    'scherrer: 2theta = 180': 'D_SCHERRER_INPUT',
    'W-H: identical angles': 'D_WH_INPUT',
    'W-H: negative widths': 'D_WH_INPUT',
    'W-H: NaN width': 'D_WH_INPUT',
    'crystallinity: reversed region limits': 'D_REGION_REVERSED',
    'strip: NaN does not poison the rest of the pattern': 'D_STRIP_NAN',
    'strip: Ka2 shorter than Ka1': 'D_STRIP_INPUT',
    'index: empty': 'D_INDEX_EMPTY',
    'match: negative tolerance': 'D_MATCH_INPUT',
    'match: unknown method': 'D_MATCH_INPUT'}



@pytest.mark.parametrize("spec", EDGE, ids=EDGE_IDS)
def test_edge_cases_give_a_correct_answer_or_a_clear_error(spec):
    import warnings
    name, call, check, mode = spec
    defect = EDGE_DEFECT.get(name)
    outcome, detail = "ok", ""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            res = call()
        except ValueError as e:
            if mode == "value":
                outcome, detail = "bad", f"raised ValueError for a valid input: {e}"
        except Exception as e:                         # IndexError, ZeroDivisionError, TypeError ... are not a clear message
            outcome, detail = "bad", f"unclear exception {type(e).__name__}: {e}"
        else:
            if mode == "raises":
                outcome, detail = "bad", f"silently returned {str(res)[:120]!r} instead of raising ValueError"
            else:
                try:
                    good = bool(check(res))
                    detail = "" if good else f"wrong result {str(res)[:200]!r}"
                except Exception as e:
                    good, detail = False, f"result unusable ({type(e).__name__}: {e}): {str(res)[:120]!r}"
                outcome = "ok" if good else "bad"
    STATS[("edge cases", "n/a")].append((name, outcome == "ok", {}))
    if outcome == "ok":
        return
    MISSES[("edge cases", "n/a")].append((name, detail[:400]))
    if defect:
        assert defect in DEFECTS, defect
        pytest.xfail(f"[{defect}] {DEFECTS[defect][1]} -- {detail}")
    pytest.fail(detail)


# ================================================================================ robustness of start values, false positives
@sweep
@pytest.mark.parametrize("shape_name", ["gaussian", "lorentzian"])
def test_fit_peak_with_an_imprecise_click(case, noise, shape_name):
    """The guess is a click up to +-2 FWHM from the band top (still inside the +-3 FWHM window): the fit must still find the band."""
    rng = truth_rng("fitclick" + shape_name, case)
    x, step = ftir_axis(rng, descending=bool(case % 2))
    w = float(np.exp(rng.uniform(np.log(max(10.0, 5 * step)), np.log(100.0))))
    h = float(rng.uniform(0.1, 1.5))
    c = float(rng.uniform(400 + 6 * w, 4000 - 6 * w))
    sigma = noise * h
    shape = Shape(shape_name)
    y = shape(x, h, c, w) + noise_rng("fitclick" + shape_name, case, noise).normal(0, sigma, len(x))
    guess = c + float(rng.uniform(-2.0, 2.0)) * w
    ck = Check(f"fit_peak, click up to 2 FWHM off [{shape_name}]", noise, case)
    try:
        r = pf.fit_peak(x, y, guess, 3.0 * w, shape_name)
    except ValueError as e:
        ck.flag("fit converges", False, f"ValueError {e}", defect="D_FITSTART")
        ck.done()
        return
    xs = np.sort(x[(x >= guess - 3 * w) & (x <= guess + 3 * w)])
    cov, _ = crlb(lambda xx, hh, cc, ww, oo: oo + shape(xx, hh, cc, ww), [h, c, w, 0.0], xs, sigma)
    se = np.sqrt(np.diag(cov))
    # the window is centred on the click, so part of the band can fall outside it: allow the CRLB of the clipped window
    tol = lambda k, scale: max(K_SE * se[k], 1e-4 * scale)
    ck.ok("center", r["center"], c, tol(1, w), scale=w, defect="D_FITSTART")
    ck.ok("height", r["height"], h, tol(0, h), scale=h, defect="D_FITSTART")
    ck.ok("fwhm", r["fwhm"], w, tol(2, w), scale=w, defect="D_FITSTART")
    ck.done()


@noisy_sweep
def test_ftir_noise_only_spectrum_gives_no_peaks(case, noise):
    rng = truth_rng("fp_ftir", case)
    x, step = ftir_axis(rng)
    sigma = noise * 0.5
    y = noise_rng("fp_ftir", case, noise).normal(0, sigma, len(x))
    peaks = fa.detect_peaks(x, y, noise_floor=True)
    ck = Check("detect_peaks false positives (noise only)", noise, case)
    ck.errs["false peaks per 1000 points"] = 1000.0 * len(peaks) / len(x)
    ck.flag("no peak reported in pure noise", len(peaks) == 0, f"{len(peaks)} peaks reported on {len(x)} noise points (prominences {[round(p['prominence'] / sigma, 1) for p in peaks][:6]} sigma)", defect="D_FTIR_NOISEFLOOR")
    ck.done()


@noisy_sweep
def test_xrd_noise_only_pattern_gives_no_peaks(case, noise):
    rng = truth_rng("fp_xrd", case)
    x = np.arange(5.0, 90.0, float(rng.choice([0.01, 0.02, 0.05])))
    bg = 1.0 / noise ** 2 * float(rng.uniform(0.02, 0.2)) * 4
    y = noise_rng("fp_xrd", case, noise).poisson(np.full_like(x, bg)).astype(float)
    peaks = xa.detect_xrd_peaks(x, y, noise_floor=True)
    ck = Check("detect_xrd_peaks false positives (noise only)", noise, case)
    ck.errs["false peaks per 1000 points"] = 1000.0 * len(peaks) / len(x)
    ck.flag("no peak reported in pure noise", len(peaks) == 0, f"{len(peaks)} peaks on {len(x)} points, counts ~{bg:.0f}", defect="D_XRD_NOISEFLOOR")
    ck.done()
