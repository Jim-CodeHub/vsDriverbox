"""Phase correlation retaining the original patch and padding. No global fftshift."""
import numpy as np
import cv2


import threading

_scratch = threading.local()


def paired_features(a, b):
    """Compute both operands in one thread. Consume before measuring the next pair."""
    if a.shape != b.shape or a.ndim != 2 or a.size > 7*1024*1024 or a.size < 256*1024:
        return feature(a), feature(b)
    # Grow once for small changes of overlap. A pool worker is never
    # shared by active window jobs and the pool is closed on camera reset.
    n = a.size
    buf = getattr(_scratch, "features", None)
    if buf is None or buf.shape[1] < n:
        rounded = ((n + 65535) // 65536) * 65536
        try:
            buf = np.empty((3, rounded), np.float32)
        except MemoryError:
            _scratch.features = None
            return feature(a), feature(b)
        _scratch.features = buf
    x, y, tmp = (v[:n].reshape(a.shape) for v in buf)
    return feature(a, x, tmp), feature(b, y, tmp)


def feature(patch, out=None, tmp=None):
    """Same float32 reduction order as normalize_feature without a third full plane."""
    src = patch if patch.dtype == np.uint8 else patch.astype(np.float32)
    out = cv2.Sobel(src, cv2.CV_32F, 1, 0, dst=out, ksize=3)
    tmp = cv2.Sobel(src, cv2.CV_32F, 0, 1, dst=tmp, ksize=3)
    cv2.magnitude(out, tmp, out)
    out -= float(out.mean())
    # Match np.std on the already centred feature, reusing the scratch plane.
    np.subtract(out, out.mean(), out=tmp)
    np.square(tmp, out=tmp)
    std = float(np.sqrt(tmp.mean()))
    if std < 1.e-3:
        return None
    out /= std
    return out


def _measure(surface):
    """Compute the weighted centre after a virtual fftshift."""
    h, w = surface.shape
    _, _, _, (x, y) = cv2.minMaxLoc(surface)
    cx, cy = (x + w // 2) % w, (y + h // 2) % h
    # Clip at the boundary of the centred array, wrap in the stored array.
    xx = np.arange(max(-2, -cx), min(3, w-cx))
    yy = np.arange(max(-2, -cy), min(3, h-cy))
    roi = surface[np.ix_((yy + y) % h, (xx + x) % w)]
    mass = roi.sum(dtype=np.float64) + np.finfo(np.float64).eps
    if not np.isfinite(mass) or mass <= 0:
        return (0., 0.), 0.
    dx = w * .5 - cx - np.sum(xx * roi) / mass
    dy = h * .5 - cy - np.sum(yy[:, None] * roi) / mass
    return (float(dx), float(dy)), float(mass / (w*h))


def correlate(a, b):
    """Full-resolution correlation for single-channel R2 patches.

    Keep OpenCV for uniform input, unsupported formats and boundary peaks.
    Both transforms below use private buffers. Input views remain unmodified.
    """
    if (a.ndim != 2 or a.dtype != np.float32 or a.shape != b.shape
            or b.dtype != a.dtype or min(a.shape) < 4):
        return cv2.phaseCorrelate(a, b)
    eps = np.finfo(np.float32).eps
    for plane in (a, b):
        lo, hi, _, _ = cv2.minMaxLoc(plane)
        if not np.isfinite(lo + hi) or hi-lo <= eps:
            return cv2.phaseCorrelate(a, b)
    (dx, dy), response = _packed(a, b)
    if not (response > eps and abs(dx) < a.shape[1]/2.-3 and abs(dy) < a.shape[0]/2.-3):
        return cv2.phaseCorrelate(a, b)
    return (dx, dy), response


def _normalize(z):
    norm = np.absolute(z)
    np.maximum(norm, np.finfo(np.float32).eps, out=norm)
    np.reciprocal(norm, out=norm)
    np.multiply(z, norm, out=z)


def _packed(a, b):
    h, w = map(cv2.getOptimalDFTSize, a.shape)

    def dft(im):
        frame = cv2.copyMakeBorder(im, 0, h-len(im), 0, w-im.shape[1], cv2.BORDER_CONSTANT, value=0)
        return cv2.dft(frame, dst=frame)

    pa, pb = dft(a), dft(b)
    cross = cv2.mulSpectrums(pa, pb, 0, c=pa, conjB=True)
    del pb
    # DC and (for even widths) Nyquist are packed vertically. Elsewhere
    # adjacent floats in a row are the real and imaginary parts of one bin.
    for col in ([0, -1] if w % 2 == 0 else [0]):
        side = cross[:, col].copy()
        side[0] = np.sign(side[0])
        if h % 2 == 0:
            side[-1] = np.sign(side[-1])
        _normalize(side[1:1 + (h-1)//2*2].view(np.complex64))
        cross[:, col] = side
    _normalize(cross[:, 1:1 + (w-1)//2*2].view(np.complex64))
    return _measure(cv2.idft(cross, dst=cross))
