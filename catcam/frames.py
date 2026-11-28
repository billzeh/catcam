"""Choose the best frame of a visit and tile a summary of it.

No hardware or MQTT here, so this can be tested on any machine.
"""

import io
from dataclasses import dataclass
from datetime import datetime

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

THUMB_SIZE = (160, 120)
PIXEL_DIFF = 25         # 0-255 change that counts a pixel as "different"
MIN_SCORE = 0.01        # below this, nothing stands out from the empty dish
SUMMARY_MIN_REL = 0.25  # drop summary frames scoring under this share of the best
MOTION_GRACE = 1.0      # s after the last motion that a frame still counts as active

SHEET_COLS = 3
SHEET_TILES = 6
TILE_SIZE = (480, 360)


def thumbnail(jpeg):
    """Small blurred RGB array, for comparing frames."""
    im = Image.open(io.BytesIO(jpeg))
    im.draft("RGB", THUMB_SIZE)  # decode at reduced size: much faster on a Pi
    im = im.convert("RGB").resize(THUMB_SIZE).filter(ImageFilter.GaussianBlur(1))
    return np.asarray(im, dtype=np.int16)


def difference(a, b):
    """Fraction of pixels that differ, ignoring an overall brightness/color shift."""
    d = a.astype(np.float32) - b
    d -= np.median(d, axis=(0, 1))
    return float((np.abs(d).max(axis=2) > PIXEL_DIFF).mean())


@dataclass
class Frame:
    t: float         # time.monotonic()
    when: datetime   # local wall-clock time
    jpeg: bytes
    thumb: np.ndarray


class VisitBuffer:
    """Frames from one visit, in bounded memory.

    When full, it drops every other frame and from then on keeps half as many,
    so a long visit stays evenly covered from start to end.
    """

    def __init__(self, limit=60):
        self.limit = max(2, limit // 2 * 2)  # even, so thinning keeps the spacing
        self.frames = []
        self.last = None  # always the newest frame, kept or not
        self._stride = 1
        self._count = 0

    def add(self, t, when, jpeg):
        self.last = Frame(t, when, jpeg, thumbnail(jpeg))
        if self._count % self._stride == 0:
            if len(self.frames) >= self.limit:
                self.frames = self.frames[::2]
                self._stride *= 2
            self.frames.append(self.last)
        self._count += 1

    def tail_thumb(self, last_motion):
        """Thumbnail from after motion stopped (usually an empty dish), or None."""
        if self.last is None or self.last.t <= last_motion + MOTION_GRACE:
            return None
        return self.last.thumb

    def choose(self, last_motion, before=None):
        """Return (best frame, summary frames), or (None, []) with no frames.

        `before` is a thumbnail from before the visit. A frame must differ from
        both it and the tail to score well, so one bad reference (a cat sitting
        still, or a light switched on mid-visit) can't make an empty frame win.
        """
        active = [f for f in self.frames if f.t <= last_motion + MOTION_GRACE]
        if not active:
            active = self.frames[:1]
        if not active:
            return None, []
        refs = [r for r in (before, self.tail_thumb(last_motion)) if r is not None]
        scores = [min((difference(f.thumb, r) for r in refs), default=0.0) for f in active]
        top = max(scores)
        if top < MIN_SCORE:
            return active[len(active) // 2], spread(active, SHEET_TILES)
        best = active[scores.index(top)]
        visible = [f for f, s in zip(active, scores) if s >= top * SUMMARY_MIN_REL]
        return best, spread(visible, SHEET_TILES)


def spread(items, n):
    """Up to n items, evenly spaced, including the first and last."""
    if len(items) <= n:
        return list(items)
    return [items[round(i * (len(items) - 1) / (n - 1))] for i in range(n)]


def contact_sheet(frames):
    """Tile frames, each labeled with its time, into one JPEG."""
    w, h = TILE_SIZE
    cols = min(SHEET_COLS, len(frames))
    rows = -(-len(frames) // cols)
    sheet = Image.new("RGB", (cols * w, rows * h))
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default(size=24)
    for i, frame in enumerate(frames):
        x, y = i % cols * w, i // cols * h
        im = Image.open(io.BytesIO(frame.jpeg))
        im.draft("RGB", TILE_SIZE)
        sheet.paste(im.convert("RGB").resize(TILE_SIZE), (x, y))
        draw.text((x + 8, y + 6), frame.when.strftime("%H:%M:%S"), font=font,
                  fill="white", stroke_width=2, stroke_fill="black")
    buf = io.BytesIO()
    sheet.save(buf, "JPEG", quality=85)
    return buf.getvalue()
