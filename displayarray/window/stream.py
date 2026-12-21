"""Show frames that arrive in bursts as a steady stream.

A producer (e.g. a training loop) makes frames a batch at a time: dozens at once, then nothing until the next
batch. StreamDisplay plays each batch back evenly instead of jumping to its last frame, like token streaming:
it measures the time between batch arrivals and spreads the queued frames over the time left until the next
batch is due. The first batch plays at `start_fps` (the rate needs two arrivals); after that the rate
follows the producer. Behind (frames still queued when a batch is due) it speeds up, up to `max_fps`; out of
frames it holds the last one.

The window lives in its own process, so the producer never waits on drawing or the GIL, and OpenGL keeps
that process's main thread. send() never blocks: when `max_batches` batches are already waiting, the oldest
is dropped.

    stream = StreamDisplay("prediction")
    for step in range(n):
        frames = ...                 # (N, H, W, 3) uint8 BGR, or a list of (H, W[, 3]) arrays
        stream.send(frames)
    stream.end()
"""

from __future__ import annotations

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
    batches: deque[list] = deque()  # waiting batches, oldest first; the front one is playing
    last_arrival = None
    interval = None  # running average of the time between batch arrivals
    next_t = 0.0
    while not d.exited():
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
            frame = batches[0].pop(0)
            if not batches[0]:
                batches.popleft()
            d.update(frame, name)
            left = sum(len(b) for b in batches)
            if interval is None:
                period = 1.0 / start_fps
            else:
                # spread what is queued over the time until the next batch is due (one interval when that
                # time has passed: then the backlog alone sets the pace)
                due = last_arrival + interval - now
                period = (due if due > 0 else interval) / max(left, 1)
            next_t = now + max(period, 1.0 / max_fps)
        else:
            d.update()  # keep the window responsive between frames
            time.sleep(max(0.0, min(next_t - time.time(), 0.004)))
