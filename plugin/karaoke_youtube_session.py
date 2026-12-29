"""Align the original to the karaoke automatically using time-varying sync maps and rate locking."""

import json
import subprocess
import time
from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path

from karaoke_guide_audio import GuideError
from karaoke_youtube_browser import BrowserPlayer, LocalAudioPlayer, MediaPosition, WatchTrack, parse_cue


# Smooth rate-locked thresholds (LocalAudioPlayer with pitch-preserved playbackRate)
SMOOTH_DEADBAND = 0.035      # +/- 35ms: play smoothly at exact tempo slope
SMOOTH_SEEK_THRESHOLD = 0.45  # > 450ms: instant seek instead of gradual catch-up
SMOOTH_KP = 0.55             # proportional gain: 180ms error -> ~+10% rate for ~1.8s -> 0ms
RATE_MIN = 0.90
RATE_MAX = 1.12

# MPRIS-only thresholds (second YouTube browser window without smooth rate control)
DRIFT_PLAYING_THRESHOLD = 0.18
DRIFT_TIGHT_THRESHOLD = 0.12
SEEK_COOLDOWN_NORMAL = 1.40
SEEK_COOLDOWN_IMMEDIATE = 0.25
PLAYBACK_COOLDOWN = 0.30
BACKING_JUMP_THRESHOLD = 0.70


@dataclass(frozen=True)
class CuePoints:
    backing: float
    original: float
    bluetooth_ms: int

    @property
    def offset(self) -> float:
        # The headset presents audio later, so read ahead on the original.
        return self.original - self.backing + self.bluetooth_ms / 1000


@dataclass(frozen=True)
class SyncCurve:
    """Piecewise-linear time-varying offset(backing_seconds) from audio alignment."""
    base_offset: float
    times: tuple[float, ...]
    offsets: tuple[float, ...]

    @classmethod
    def from_file(cls, path: Path) -> "SyncCurve | None":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            raw_points = data.get("points") or []
            if not raw_points:
                return None
            points = sorted((float(t), float(o)) for t, o in raw_points)
            base_offset = float(data.get("baseOffset", points[0][1]))
            return cls(
                base_offset=base_offset,
                times=tuple(t for t, _ in points),
                offsets=tuple(o for _, o in points),
            )
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def offset_at(self, backing_sec: float) -> float:
        if not self.times:
            return self.base_offset
        if backing_sec <= self.times[0]:
            return self.offsets[0]
        if backing_sec >= self.times[-1]:
            return self.offsets[-1]
        idx = bisect_right(self.times, backing_sec)
        t0, t1 = self.times[idx - 1], self.times[idx]
        o0, o1 = self.offsets[idx - 1], self.offsets[idx]
        frac = (backing_sec - t0) / max(t1 - t0, 1e-6)
        return o0 + frac * (o1 - o0)

    def slope_at(self, backing_sec: float, span: float = 4.0) -> float:
        """Local d(original)/d(backing) tempo ratio around backing_sec."""
        if len(self.times) < 2:
            return 1.0
        t0 = max(self.times[0], backing_sec - span)
        t1 = min(self.times[-1], backing_sec + span)
        if t1 - t0 < 1.0:
            return 1.0
        do = self.offset_at(t1) - self.offset_at(t0)
        return max(0.93, min(1.07, 1.0 + do / (t1 - t0)))


class YouTubePair:
    def __init__(
        self,
        backing: BrowserPlayer | LocalAudioPlayer,
        original: BrowserPlayer | LocalAudioPlayer,
        backing_track: WatchTrack,
        original_track: WatchTrack,
        *,
        cues: CuePoints | None = None,
        auto_sync: bool = True,
        expected_backing_duration: float | None = None,
        sync_curve: SyncCurve | None = None,
    ):
        self.backing = backing
        self.original = original
        self.backing_track = backing_track
        self.original_track = original_track
        self.live_cues = cues or CuePoints(backing_track.timestamp, original_track.timestamp, 0)
        self.auto_sync_enabled = auto_sync
        self.expected_backing_duration = expected_backing_duration
        self.sync_curve = sync_curve
        self._last_seek = 0.0
        self._last_playback = 0.0
        self._last_rate = 1.0
        self._last_backing_pos: float | None = None
        self._last_backing_sample = 0.0
        self._last_backing_playing: bool | None = None
        self._pending_immediate = True
        self._post_start_check_at: float | None = None

    @property
    def alive(self) -> bool:
        return self.backing.alive and self.original.alive

    def positions(self) -> tuple[MediaPosition | None, MediaPosition | None]:
        return self.backing.position(), self.original.position()

    def target_at(self, backing_sec: float, cues: CuePoints | None = None) -> tuple[float, float]:
        """Return (target_original_sec, local_tempo_ratio) for backing_sec."""
        active_cues = cues or self.live_cues
        if self.sync_curve is not None:
            # Preserve any manual cue tweak or live Bluetooth delay relative to the map's base offset.
            cue_shift = (active_cues.original - active_cues.backing) - self.sync_curve.base_offset
            offset = self.sync_curve.offset_at(backing_sec) + cue_shift + active_cues.bluetooth_ms / 1000.0
            return backing_sec + offset, self.sync_curve.slope_at(backing_sec)
        return backing_sec + active_cues.offset, 1.0

    def cues(self, command: dict) -> CuePoints:
        backing = command.get("backingCue", "")
        original = command.get("originalCue", "")
        delay = command.get("delay", 0)
        if not isinstance(backing, str) or not isinstance(original, str):
            raise GuideError("guide.youtube-cue-error")
        if type(delay) is not int or not -1000 <= delay <= 1000:
            raise GuideError("guide.settings")
        return CuePoints(
            parse_cue(backing) if backing.strip() else self.backing_track.timestamp,
            parse_cue(original) if original.strip() else self.original_track.timestamp,
            delay,
        )

    def _is_likely_ad(self, backing: MediaPosition) -> bool:
        expected = self.expected_backing_duration
        if expected is None or expected < 45.0 or backing.length is None:
            return False
        return backing.length < expected - 15.0

    def _apply_rate(self, rate: float) -> None:
        if not getattr(self.original, "supports_smooth_rate", False):
            return
        clamped = max(RATE_MIN, min(RATE_MAX, rate))
        if abs(clamped - self._last_rate) >= 0.004:
            self.original.set_rate(clamped)
            self._last_rate = clamped

    def step_auto_sync(
        self,
        backing: MediaPosition | None,
        original: MediaPosition | None,
        *,
        now: float | None = None,
    ) -> str | None:
        """Keep the original track locked to the karaoke player's play/pause/seek state."""
        if not self.auto_sync_enabled or original is None:
            return None

        moment = time.monotonic() if now is None else now

        # While the karaoke video is still loading or not yet started, keep the
        # original track paused and parked at its starting alignment (0:00 if it
        # must wait for a karaoke intro, or +offset if it must jump ahead).
        if backing is None:
            try:
                if original.playing and moment - self._last_playback >= PLAYBACK_COOLDOWN:
                    self.original.playback("Pause")
                    self._last_playback = moment
                initial_target = max(0.0, self.target_at(0.0)[0])
                if (
                    original.seekable
                    and (original.length is None or initial_target < original.length - 0.10)
                    and abs(original.seconds - initial_target) > 0.15
                    and moment - self._last_seek >= 0.60
                ):
                    self.original.seek(original, initial_target)
                    self._last_seek = moment
            except subprocess.SubprocessError:
                pass
            return None

        # Detect jumps/seeks or play-state flips in the karaoke video.
        if self._last_backing_pos is not None:
            elapsed = max(0.0, moment - self._last_backing_sample)
            expected_b = self._last_backing_pos + (elapsed * backing.rate if self._last_backing_playing else 0.0)
            if abs(backing.seconds - expected_b) > BACKING_JUMP_THRESHOLD:
                self._pending_immediate = True
        if self._last_backing_playing is not None and backing.playing != self._last_backing_playing:
            self._pending_immediate = True
        self._last_backing_pos = backing.seconds
        self._last_backing_sample = moment
        self._last_backing_playing = backing.playing

        try:
            if self._is_likely_ad(backing):
                if original.playing and moment - self._last_playback >= PLAYBACK_COOLDOWN:
                    self.original.playback("Pause")
                    self._last_playback = moment
                return "guide.youtube-ad-wait"

            backing_now = backing.at(moment)
            target, base_rate = self.target_at(backing_now)

            # Karaoke is still in its intro before the original song starts.
            if target < 0.0:
                if original.playing and moment - self._last_playback >= PLAYBACK_COOLDOWN:
                    self.original.playback("Pause")
                    self._last_playback = moment
                if original.seekable and original.seconds > 0.15 and moment - self._last_seek >= 0.60:
                    self.original.seek(original, 0.0)
                    self._last_seek = moment
                self._apply_rate(base_rate)
                return "guide.youtube-intro-wait" if backing.playing else ""

            # Original track has already finished while karaoke outro continues.
            if original.length is not None and target >= original.length - 0.10:
                if original.playing and moment - self._last_playback >= PLAYBACK_COOLDOWN:
                    self.original.playback("Pause")
                    self._last_playback = moment
                return ""

            if not backing.playing:
                if original.playing and moment - self._last_playback >= PLAYBACK_COOLDOWN:
                    self.original.playback("Pause")
                    self._last_playback = moment
                if original.seekable and abs(original.seconds - target) > 0.15 and moment - self._last_seek >= 0.60:
                    self.original.seek(original, target)
                    self._last_seek = moment
                self._apply_rate(base_rate)
                self._pending_immediate = False
                return ""

            # Backing is playing inside the original track's valid range.
            orig_now = original.at(moment)
            error = target - orig_now  # >0: original is behind, <0: original is ahead
            drift = abs(error)
            smooth = getattr(self.original, "supports_smooth_rate", False)

            if not original.playing:
                if original.seekable and drift > 0.06 and moment - self._last_seek >= SEEK_COOLDOWN_IMMEDIATE:
                    self.original.seek(original, target)
                    self._last_seek = moment
                self._apply_rate(base_rate)
                if moment - self._last_playback >= PLAYBACK_COOLDOWN:
                    self.original.playback("Play")
                    self._last_playback = moment
                    self._pending_immediate = False
                    if not smooth:
                        # MPRIS players can take ~150-250ms to start outputting audio;
                        # schedule a tight post-startup check so startup lag doesn't persist.
                        self._post_start_check_at = moment + 0.45
                return "guide.youtube-auto-synced"

            if smooth:
                if original.seekable and drift > SMOOTH_SEEK_THRESHOLD and moment - self._last_seek >= SEEK_COOLDOWN_IMMEDIATE:
                    self.original.seek(original, target)
                    self._last_seek = moment
                    self._apply_rate(base_rate)
                    self._pending_immediate = False
                elif drift > SMOOTH_DEADBAND:
                    desired_rate = base_rate + SMOOTH_KP * error
                    self._apply_rate(desired_rate)
                    self._pending_immediate = False
                else:
                    self._apply_rate(base_rate)
                    self._pending_immediate = False
                return "guide.youtube-auto-synced"

            # MPRIS-only follower (e.g. second YouTube window).
            post_start_due = self._post_start_check_at is not None and moment >= self._post_start_check_at
            if post_start_due:
                self._post_start_check_at = None
            urgent = self._pending_immediate or post_start_due
            cooldown = SEEK_COOLDOWN_IMMEDIATE if urgent else SEEK_COOLDOWN_NORMAL
            threshold = DRIFT_TIGHT_THRESHOLD if urgent else DRIFT_PLAYING_THRESHOLD
            if original.seekable and drift > threshold and moment - self._last_seek >= cooldown:
                self.original.seek(original, target)
                self._last_seek = moment
                self._pending_immediate = False
            return "guide.youtube-auto-synced"
        except subprocess.SubprocessError:
            return None

    def control(self, command: dict) -> str:
        action = command.get("action")
        if action == "youtube-config":
            self.live_cues = self.cues(command)
            if isinstance(command.get("autoSync"), bool):
                self.auto_sync_enabled = command["autoSync"]
            self._pending_immediate = True
            return ""
        if action not in {"youtube-sync", "youtube-cue", "pause"}:
            return ""
        backing, original = self.positions()
        if backing is None or original is None:
            raise GuideError("guide.youtube-wait")
        try:
            if action == "pause":
                if backing.playing or original.playing:
                    if backing.playing:
                        self.backing.playback("Pause")
                    if original.playing:
                        self.original.playback("Pause")
                else:
                    self.backing.playback("Play")
                    target, base_rate = self.target_at(backing.at(time.monotonic()))
                    if target >= 0.0 and (original.length is None or target < original.length - 0.10):
                        if original.seekable and abs(original.seconds - target) > 0.10:
                            self.original.seek(original, target)
                        self._apply_rate(base_rate)
                        self.original.playback("Play")
                self._last_playback = time.monotonic()
                return ""

            if not backing.seekable or not original.seekable:
                raise GuideError("guide.youtube-not-seekable")
            cues = self.cues(command)
            self.live_cues = cues
            backing_seconds = backing.at(time.monotonic())
            if action == "youtube-cue":
                start_offset = self.target_at(0.0, cues)[0]
                backing_seconds = max(cues.backing, -start_offset)
                if backing.length is not None and backing_seconds >= backing.length:
                    raise GuideError("guide.youtube-range")
            original_seconds, base_rate = self.target_at(backing_seconds, cues)
            if original_seconds < 0 or (original.length is not None and original_seconds >= original.length):
                raise GuideError("guide.youtube-range")
            if action == "youtube-cue":
                self.backing.seek(backing, backing_seconds)
            self.original.seek(original, original_seconds)
            self._apply_rate(base_rate)
            self._last_seek = time.monotonic()
            self._pending_immediate = False
            return "guide.youtube-synced"
        except subprocess.SubprocessError as error:
            raise GuideError("guide.youtube-control-error") from error
