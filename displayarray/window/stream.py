"""Show frames that arrive in bursts as a steady stream.

A producer (e.g. a training loop) makes frames a batch at a time: dozens at once, then nothing until the next
batch. StreamDisplay plays each batch back evenly instead of jumping to its last frame, like token streaming:
it measures the time between batch arrivals and spreads the queued frames over the time left until the next
batch is due. The first batch plays at `start_fps` (the rate needs two arrivals); after that the rate
follows the producer. Behind (frames still queued when a batch is due) it speeds up. When the frames come
faster than the window can draw (it waits for vsync, ~60 fps) it shows every k-th frame, evenly, rather than
dropping runs of frames. Out of frames it holds the last one.

The window lives in its own process, so the producer never waits on drawing or the GIL, and OpenGL keeps
that process's main thread; it closes when end() is called or the producer process dies (also when it is
killed). send() never blocks: when `max_batches` batches are already waiting, the oldest
is dropped.

    stream = StreamDisplay("prediction")
    for step in range(n):
        frames = ...                 # (N, H, W, 3) uint8 BGR, or a list of (H, W[, 3]) arrays
        stream.send(frames)
    stream.end()
"""

from __future__ import annotations

import math
import multiprocessing as mp
import queue
import time
from collections import deque

import numpy as np


class StreamDisplay:
    def __init__(self, name: str = "stream", start_fps: float = 30.0, max_fps: float = 240.0,
                 max_batches: int = 4, mgl_config=None):
        ctx = mp.get_context("spawn")
        self._q = ctx.Queue()
        # frames are disposable: at exit never wait to flush them to a window that is gone (it would hang the
        # producer's interpreter shutdown forever)
        self._q.cancel_join_thread()
        self._proc = ctx.Process(target=_play, args=(self._q, name, start_fps, max_fps, max_batches, mgl_config),
                                 daemon=True)
        self._proc.start()

    def send(self, frames) -> None:
        """Queue one batch of frames, shown in order. Never blocks."""
        if self.exited():
            return
        self._q.put((time.time(), [np.ascontiguousarray(f) for f in frames]))

    def exited(self) -> bool:
        """True once the window was closed (or the process ended)."""
        return not self._proc.is_alive()

    def end(self, timeout: float = 5.0) -> None:
        if self._proc.is_alive():
            self._q.put(None)
            self._proc.join(timeout)
            if self._proc.is_alive():
                self._proc.terminate()


def _play(q, name: str, start_fps: float, max_fps: float, max_batches: int, mgl_config) -> None:
    from displayarray import display

    d = display(mgl_config=mgl_config)
    parent = mp.parent_process()  # the producer; if it dies without end() (killed), close the window too
    batches: deque[list] = deque()  # waiting batches, oldest first; the front one is playing
    last_arrival = None
    interval = None  # running average of the time between batch arrivals
    next_t = 0.0
    draw = 0.0  # running average of one frame's draw time (update() waits for vsync)
    while not d.exited():
        if parent is not None and not parent.is_alive():
            d.end()
            return
        while True:  # take whatever arrived
            try:
                item = q.get_nowait()
            except queue.Empty:
                break
            if item is None:
                d.end()
                return
            t, frames = item
            if last_arrival is not None:
                dt = t - last_arrival
                interval = dt if interval is None else 0.8 * interval + 0.2 * dt
            last_arrival = t
            batches.append(list(frames))
            while len(batches) > max_batches:
                batches.popleft()
        now = time.time()
        if batches and now >= next_t:
            left = sum(len(b) for b in batches)
            if interval is None:
                per_frame = 1.0 / start_fps
            else:
                # spread what is queued over the time until the next batch is due (one interval when that
                # time has passed: then the backlog alone sets the pace)
                due = last_arrival + interval - now
                per_frame = (due if due > 0 else interval) / left
            # faster than the window can draw (vsync, ~60 fps): show every k-th frame, so motion stays even
            k = min(left, max(1, math.ceil(max(draw, 1.0 / max_fps) / per_frame)))
            for _ in range(k):
                frame = batches[0].pop(0)
                if not batches[0]:
                    batches.popleft()
            t0 = time.time()
            d.update(frame, name)
            dt = time.time() - t0
            draw = dt if draw == 0.0 else 0.9 * draw + 0.1 * dt
            next_t = now + per_frame * k
        else:
            d.update()  # keep the window responsive between frames
            time.sleep(max(0.0, min(next_t - time.time(), 0.004)))
