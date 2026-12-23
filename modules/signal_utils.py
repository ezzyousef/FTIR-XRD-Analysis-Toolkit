"""
signal_utils.py
Shared signal-processing helpers used by both FTIR and XRD analysis modules.
"""
import numpy as np
# scipy is imported lazily below -- see the matching comment in
# ftir_analysis.py for why (keeps the startup splash screen short).


def smooth_savgol(y, window_length=11, polyorder=3):
    """
    Savitzky-Golay smoothing. Automatically clamps window_length to a valid
    odd value <= len(y), and polyorder to < window_length, so it never raises
    on short or noisy arrays.
    """
    from scipy.signal import savgol_filter

    y = np.asarray(y, dtype=float)
    n = len(y)
    if n < 5:
        return y.copy()

    wl = int(window_length)
    if wl % 2 == 0:
        wl += 1
    wl = max(5, min(wl, n if n % 2 == 1 else n - 1))

    po = int(polyorder)
    if po >= wl:
        po = wl - 2
    po = max(1, po)

    return savgol_filter(y, window_length=wl, polyorder=po)


def moving_average(y, window=5):
    """Simple centered moving-average smoothing (fallback / alternative to Savitzky-Golay).
    Near the ends the average is over the points that exist (zero padding pulled a constant
    signal down over half a window at both ends)."""
    y = np.asarray(y, dtype=float)
    window = max(1, int(window))
    if window <= 1 or window >= len(y):
        return y.copy()
    kernel = np.ones(window)
    total = np.convolve(y, kernel, mode="same")
    count = np.convolve(np.ones_like(y), kernel, mode="same")
    return total / count


def check_xy(x, y, what="spectrum", require_finite_y=True):
    """x, y as float arrays after checking they describe one curve: same length, at least two
    points, finite x running strictly up or strictly down (not shuffled, not constant), and
    (by default) finite y. Raises ValueError with a message naming the problem."""
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    if x.ndim != 1 or y.ndim != 1 or len(x) != len(y):
        raise ValueError(f"The {what} needs x and y of the same length (got {x.size} and {y.size}).")
    if len(x) < 2:
        raise ValueError(f"The {what} needs at least 2 points.")
    if not np.all(np.isfinite(x)):
        raise ValueError(f"The x axis of the {what} contains NaN or infinite values.")
    dx = np.diff(x)
    if not (np.all(dx > 0) or np.all(dx < 0)):
        raise ValueError(f"The x axis of the {what} must run strictly up or strictly down "
                         "(it is unsorted, has repeated values or is constant).")
    if require_finite_y and not np.all(np.isfinite(y)):
        raise ValueError(f"The {what} contains NaN or infinite values; remove or interpolate them first.")
    return x, y
