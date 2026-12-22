from dataclasses import dataclass
import numpy as np
from field_code import gen_code_B1I
from fractional_detector import FractionalDetector
N=8000
W=N*10
MAX_MISSES = 3
GATE = 4


@dataclass
class Track:
    number: int
    delay: int
    hits: int = 1
    misses: int = 0
    established: bool = False


class Tracker:
    def __init__(self):
        self.tracks = []
        self.next_id = 1

    def update(self, peaks):
        # Match only measured code delays. The truth and the window number
        # are unavailable to the tracker.
        delays = [d for d, _ in peaks]
        edges = sorted((abs(d-t.delay), t.number, i)
                       for t in self.tracks for i, d in enumerate(delays)
                       if abs(d-t.delay) <= GATE)
        assignments, used = {}, set()
        for _, number, i in edges:
            if number not in assignments and i not in used:
                assignments[number] = i
                used.add(i)
        kept = []
        for t in self.tracks:
            if t.number in assignments:
                t.delay = delays[assignments[t.number]]
                t.hits += 1
                t.misses = 0
                t.established |= t.hits >= 2
            else:
                t.hits = 0
                t.misses += 1
            if not t.misses or (t.established and t.misses <= MAX_MISSES):
                kept.append(t)
        for i, delay in enumerate(delays):
            if i not in used:
                kept.append(Track(self.next_id, delay))
                self.next_id += 1
        self.tracks = kept
        eligible = [t for t in kept if t.hits >= 2 and not t.misses]
        return min(eligible, key=lambda t: t.delay, default=None)


class Selector:
    def __init__(self):
        self.tracker = Tracker()
        self.last_used = None
        self.last_delay = None
        self.unverified_track = None

    def step(self, peaks, *, unresolved_residual=False):
        delays = sorted(p[0] for p in peaks)
        reason = ""
        if unresolved_residual:
            reason = "extra_components"
        elif len(set(delays)) != len(delays):
            reason = "duplicate_delay"
        elif len(delays)>2:
            reason = "extra_components"
        elif len(delays)==2 and delays[-1]-delays[0] <= 3:
            reason = "unresolved_spacing"
        elif len(delays)==2 and delays[-1]-delays[0] >= N//2:
            reason = "code_epoch_boundary"
        selected = self.tracker.update([] if reason else peaks)
        if selected is None:
            return None,reason or ("pending_confirmation" if peaks else "no_peak"),""
        previous = self.last_used
        self.last_used = selected.number
        event = ""
        if previous is None:
            event = "first_selection"
        elif previous != selected.number:
            old_visible = any(t.number==previous and t.misses==0 for t in self.tracker.tracks)
            event = "earlier_confirmed" if old_visible else "prior_track_unavailable"
            self.unverified_track = selected.number if not old_visible and selected.delay-self.last_delay>3 else None
        self.last_delay = selected.delay
        status = "later_path_unverified" if selected.number==self.unverified_track else "used"
        return selected,status,event


class B1IChannel:
    """One B1I channel at 8 MS/s. Feed contiguous 10 ms SC16 complex windows."""
    def __init__(self, prn, doppler_hz, if_hz):
        code = gen_code_B1I(prn)[np.arange(N)*2046//N].astype(float)
        self.fitter = FractionalDetector(code)
        self.mixer = np.exp(-2j*np.pi*(if_hz+doppler_hz)*np.arange(W)/8_000_000)
        self.selector = Selector()

    def reset_tracks(self):
        self.selector = Selector()

    def update(self, signal):
        fit = self.fitter.detect(signal*self.mixer) if signal is not None else None
        peaks = [(p.delay,p.power) for p in fit.components] if fit else []
        pick,status,event = self.selector.step(
            peaks, unresolved_residual=bool(fit and fit.residual_exceeds_threshold))
        return peaks,pick,status,event

    def confirmed_pair(self, peaks, status):
        if len(peaks)!=2 or status not in ("used","later_path_unverified"):
            return None
        tracks = sorted((t for t in self.selector.tracker.tracks
                         if not t.misses and t.hits>=2),key=lambda t:t.delay)
        if len(tracks)!=2:
            return None
        (early,power1),(late,power2) = peaks
        return [tracks[0].number,tracks[1].number,early,late,(late-early)/8,
                power1,power2,10*np.log10(power2/power1)]


