"""
peak_fitting.py
Single- and multi-peak deconvolution (Gaussian / Lorentzian / pseudo-Voigt)
for FTIR and XRD peaks, used to refine center/height/width/area beyond what
simple prominence-based peak picking gives you.
"""
import numpy as np
# scipy is imported lazily inside fit_peak() below -- see the matching
# comment in ftir_analysis.py for why (keeps the startup splash screen short).


def gaussian(x, height, center, fwhm, offset=0.0):
    sigma = fwhm / (2 * np.sqrt(2 * np.log(2)))
    return offset + height * np.exp(-0.5 * ((x - center) / sigma) ** 2)


def lorentzian(x, height, center, fwhm, offset=0.0):
    gamma = fwhm / 2.0
    return offset + height * (gamma ** 2) / ((x - center) ** 2 + gamma ** 2)


def pseudo_voigt(x, height, center, fwhm, eta, offset=0.0):
    """eta in [0,1]: 0 = pure Gaussian, 1 = pure Lorentzian."""
    eta = np.clip(eta, 0.0, 1.0)
    g = gaussian(x, height, center, fwhm, 0.0)
    l = lorentzian(x, height, center, fwhm, 0.0)
    return offset + eta * l + (1 - eta) * g


SHAPES = {"gaussian": gaussian, "lorentzian": lorentzian}

GAUSS_AREA = float(np.sqrt(np.pi / (4.0 * np.log(2.0))))   # area / (height * FWHM) of a Gaussian, 1.0645
LORENTZ_AREA = float(np.pi / 2.0)                          # area / (height * FWHM) of a Lorentzian


def profile_area(height, fwhm, shape="gaussian", eta=0.0):
    """Area of the whole fitted profile (offset excluded), from its parameters:
    Gaussian h*FWHM*sqrt(pi/(4 ln 2)), Lorentzian pi*h*FWHM/2, pseudo-Voigt the eta-weighted sum.
    The profile is integrated to infinity: the long Lorentzian tails outside a fit window
    belong to the peak (truncating them at +/-3 FWHM loses about 10 % of a Lorentzian)."""
    if shape == "lorentzian":
        factor = LORENTZ_AREA
    elif shape == "pseudo_voigt":
        e = float(np.clip(eta, 0.0, 1.0))
        factor = e * LORENTZ_AREA + (1.0 - e) * GAUSS_AREA
    else:
        factor = GAUSS_AREA
    return float(height) * float(fwhm) * factor


def fit_peak(x, y, center_guess, window, shape="gaussian"):
    """
    Fit a single isolated peak within +/- window of center_guess.
    Returns dict: {center, height, fwhm, area, offset, r_squared, shape} or raises
    ValueError if the fit fails / too few points in the window.
    """
    from scipy.optimize import curve_fit
    from scipy import integrate

    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    mask = (x >= center_guess - window) & (x <= center_guess + window)
    if mask.sum() < 5:
        raise ValueError(f"Not enough points within +/-{window} of {center_guess} to fit a peak (need >= 5).")
    xs, ys = x[mask], y[mask]
    order = np.argsort(xs)
    xs, ys = xs[order], ys[order]

    if shape != "pseudo_voigt" and shape not in SHAPES:
        raise ValueError(f"Unknown peak shape {shape!r}; use one of {sorted(SHAPES) + ['pseudo_voigt']}.")
    if not (np.all(np.isfinite(xs)) and np.all(np.isfinite(ys))):
        keep = np.isfinite(xs) & np.isfinite(ys)
        xs, ys = xs[keep], ys[keep]
        if len(xs) < 5:
            raise ValueError("Not enough finite points in the window to fit a peak (need >= 5).")

    # Start values from the data, not from the click: the top of the band in
    # the window (lightly smoothed so one noise spike does not win) and the
    # width of the region above half height around it. A start at the click
    # position can leave curve_fit in a local minimum when the click is a
    # FWHM or more off the band top.
    k = 2 if len(ys) >= 9 else 0
    ys_s = np.convolve(ys, np.ones(2 * k + 1) / (2 * k + 1), mode="same") if k else ys
    if k:
        ys_s[:k], ys_s[-k:] = ys[:k], ys[-k:]
    i_top = int(np.argmax(ys_s))
    offset_guess = float(np.min(ys_s))
    height_guess = float(max(ys_s[i_top] - offset_guess, 1e-12))
    half = offset_guess + 0.5 * height_guess
    lo = i_top
    while lo > 0 and ys_s[lo - 1] >= half:
        lo -= 1
    hi = i_top
    while hi < len(ys_s) - 1 and ys_s[hi + 1] >= half:
        hi += 1
    fwhm_guess = float(xs[hi] - xs[lo]) if hi > lo else window / 3.0
    fwhm_guess = float(np.clip(fwhm_guess, 1e-3, (xs.max() - xs.min()) * 2))
    top_guess = float(xs[i_top])

    if shape == "pseudo_voigt":
        func = pseudo_voigt
        p0 = [height_guess, top_guess, fwhm_guess, 0.5, offset_guess]
        bounds = ([0, xs.min(), 1e-6, 0, -np.inf], [np.inf, xs.max(), (xs.max() - xs.min()) * 2, 1, np.inf])
    else:
        func = SHAPES[shape]
        p0 = [height_guess, top_guess, fwhm_guess, offset_guess]
        bounds = ([0, xs.min(), 1e-6, -np.inf], [np.inf, xs.max(), (xs.max() - xs.min()) * 2, np.inf])

    try:
        popt, pcov = curve_fit(func, xs, ys, p0=p0, bounds=bounds, maxfev=10000)
    except Exception as e:
        raise ValueError(f"Peak fit did not converge: {e}")
    with np.errstate(invalid="ignore"):
        perr = np.sqrt(np.diag(pcov)) if pcov is not None and np.all(np.isfinite(pcov)) else np.full(len(popt), np.nan)

    y_fit = func(xs, *popt)
    ss_res = np.sum((ys - y_fit) ** 2)
    ss_tot = np.sum((ys - ys.mean()) ** 2)
    r_squared = 1 - ss_res / ss_tot if ss_tot > 0 else float("nan")

    if shape == "pseudo_voigt":
        height, center, fwhm, eta, offset = popt
        result = {"shape": shape, "height": float(height), "center": float(center),
                  "fwhm": float(fwhm), "eta": float(eta), "offset": float(offset),
                  "area": profile_area(height, fwhm, shape, eta), "r_squared": float(r_squared)}
        names = ("height", "center", "fwhm", "eta", "offset")
    else:
        height, center, fwhm, offset = popt
        shape = shape if shape in SHAPES else "gaussian"
        result = {"shape": shape, "height": float(height), "center": float(center),
                  "fwhm": float(fwhm), "offset": float(offset),
                  "area": profile_area(height, fwhm, shape), "r_squared": float(r_squared)}
        names = ("height", "center", "fwhm", "offset")
    # 1-sigma standard errors from the fit covariance (residual-scaled); they describe the fit
    # to this data with this model, not the accuracy of the model itself.
    result["stderr"] = {n: float(e) for n, e in zip(names, perr)}
    result["area_in_window"] = float(integrate.trapezoid(func(xs, *popt) - result["offset"], xs))
    return result


def fit_peaks_batch(x, y, peak_list, window, shape="gaussian"):
    """
    Fit every peak in peak_list (each a dict with an 'x' key giving the initial
    center guess). Returns a list of successful fit-result dicts (each also
    carrying the original peak's 'x' as 'seed_x'); peaks that fail to fit are
    skipped with their reason recorded in 'errors'.
    """
    fits = []
    errors = []
    for p in peak_list:
        try:
            r = fit_peak(x, y, p["x"], window, shape=shape)
            r["seed_x"] = p["x"]
            fits.append(r)
        except ValueError as e:
            errors.append({"seed_x": p["x"], "error": str(e)})
    return fits, errors
