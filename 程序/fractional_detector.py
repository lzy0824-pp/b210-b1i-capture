"""Per-PRN fractional code delay fitting at a specified carrier hypothesis."""
from dataclasses import dataclass
import numpy as np
from scipy.optimize import minimize_scalar
from scipy.fft import fft, ifft, fftfreq


@dataclass
class Component:
    delay: float
    power: float


@dataclass
class Fit:
    components: list
    residual_exceeds_threshold: bool


class FractionalDetector:
    """Input is carrier-wiped complex baseband; one row per full code period.

    Amplitudes are complex and independent per period to absorb data-bit signs.
    Delays are cyclic samples relative to the window, not absolute pseudoranges.
    """
    def __init__(self, code, threshold_ratio=8.0):
        self.n = len(code)
        code = np.asarray(code, dtype=np.float64)
        self.spectrum = fft(code)
        self.norm = np.vdot(code, code).real
        self.omega = 2j * np.pi * fftfreq(self.n)
        self.threshold_ratio = threshold_ratio

    def _template(self, delay):
        return ifft(self.spectrum * np.exp(-self.omega * delay))

    def _correlation(self, signal):
        # Keep period amplitudes separate before noncoherent averaging.
        cross = fft(signal, axis=1) * self.spectrum.conj()
        power = np.mean(np.abs(ifft(cross, axis=1) / self.norm) ** 2, axis=0)
        return cross, power

    def _refine(self, cross, initial):
        def neg_power(delay):
            phasor = np.exp(self.omega * delay)
            amps = np.sum(cross * phasor, axis=1) / (self.n * self.norm)
            return -np.mean(np.abs(amps) ** 2)
        result = minimize_scalar(neg_power, bounds=(initial-0.85,initial+0.85),
                                 method="bounded", options={"xatol":0.002})
        return result.x % self.n

    def detect(self, baseband, max_components=2):
        data = np.asarray(baseband, dtype=np.complex128).reshape(-1, self.n)
        residual = data.copy()
        paths = []
        for _ in range(max_components + 1):
            cross, power = self._correlation(residual)
            lag = int(np.argmax(power))
            if power[lag] <= self.threshold_ratio * np.median(power):
                return Fit(sorted(paths, key=lambda p:p.delay), False)
            if len(paths) >= max_components:
                return Fit(sorted(paths, key=lambda p:p.delay), True)
            delay = self._refine(cross, lag)
            paths.append(Component(delay,0.0))
            # Joint LS across retained waveforms, not sequential amplitudes.
            template = np.column_stack([self._template(p.delay) for p in paths])
            amplitudes = np.linalg.lstsq(template, data.T, rcond=None)[0]
            residual = data - (template @ amplitudes).T
            for p, amplitude in zip(paths, amplitudes):
                p.power = float(np.mean(np.abs(amplitude) ** 2))
        raise AssertionError("unreachable")

