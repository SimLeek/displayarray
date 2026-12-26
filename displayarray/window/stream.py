"""Show frames that arrive in bursts as a steady stream.

A producer (e.g. a training loop) makes frames a batch at a time: dozens at once, then nothing until the next
batch. StreamDisplay plays each batch back evenly instead of jumping to its last frame, like token streaming:
it measures the time between batch arrivals and spreads the queued frames over the time left until the next
batch is due. The first batch plays at `start_fps` (the rate needs two arrivals); after that the rate
follows the producer. Behind (frames still queued when a batch is due) it speeds up. When the frames come
faster than the window can draw (it waits for vsync, ~60 fps) it shows every k-th frame, evenly, rather than
dropping runs of frames. Out of frames it holds the last one.

The window lives in its own process, so the producer never waits on drawing or the GIL, and OpenGL keeps
that process's main thread. send() never blocks: when `max_batches` batches are already waiting, the oldest
is dropped.

    stream = StreamDisplay("prediction")
    for step in range(n):
        frames = ...                 # (N, H, W, 3) uint8 BGR, or a list of (H, W[, 3]) arrays
        stream.send(frames)
    stream.end()

shared=False (the default): the window is this producer's own; it closes when end() is called or the
producer process dies (also when it is killed).
shared=True: one window for every producer on the machine (e.g. several training runs). The tiles are
packed whenever a stream is added or removed (p packs them again). The first producer starts a window server
(a detached process, so it outlives that producer); each producer streams to it under its own name, each name
paced on its own. The server closes the window `linger` seconds after its last producer is gone (ended,
exited or killed). Closing the window stops no producer, and a producer whose window went away (closed, or
the server restarted to update it) reconnects every few seconds, starting a new server if none answers: the
window comes back with every live stream. Address: a Unix socket per user (`address` to choose another).

DISPLAYARRAY_STREAM_STATS=<file>: the window loop appends one JSON line per second: draws per second and
frames shown per second for each stream (to check the frame rate).
"""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import multiprocessing as mp
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from multiprocessing.connection import Client, Listener

import numpy as np

DEFAULT_ADDRESS = os.path.join(tempfile.gettempdir(), f"displayarray-stream-{os.getuid()}.sock")
_AUTH = b"displayarray-stream"


class StreamDisplay:
    def __init__(self, name: str = "stream", start_fps: float = 30.0, max_fps: float = 240.0,
                 max_batches: int = 4, mgl_config=None, shared: bool = False, address: str | None = None,
                 linger: float = 30.0):
        self.name, self.shared = name, shared
        if not shared:
            ctx = mp.get_context("spawn")
            self._q = ctx.Queue()
            # frames are disposable: at exit never wait to flush them to a window that is gone (it would hang
            # the producer's interpreter shutdown forever)
            self._q.cancel_join_thread()
            self._proc = ctx.Process(target=_play, args=(self._q, name, start_fps, max_fps, max_batches,
                                                         mgl_config), daemon=True)
            self._proc.start()
            return
        self._address = address or DEFAULT_ADDRESS
        self._server_args = (start_fps, max_fps, max_batches, linger)
        self._out: queue.Queue = queue.Queue(maxsize=max_batches)
        self._broken = False  # shared: True only after end(); a lost window is reopened (see _send_loop)
        self._sender = threading.Thread(target=self._send_loop, daemon=True)
        self._sender.start()

    def send(self, frames) -> None:
        """Queue one batch of frames, shown in order. Never blocks."""
        if self.exited():
            return
        item = (time.time(), [np.ascontiguousarray(f) for f in frames])
        if not self.shared:
            self._q.put(item)
            return
        while True:
            try:
                self._out.put_nowait(item)
                return
            except queue.Full:
                try:
                    self._out.get_nowait()  # drop the oldest waiting batch
                except queue.Empty:
                    pass

    def exited(self) -> bool:
        """True once the window was closed (or the process ended). Shared: only after end(); a lost window
        is reopened."""
        if self.shared:
            return self._broken
        return not self._proc.is_alive()

    def end(self, timeout: float = 5.0) -> None:
        if not self.shared:
            if self._proc.is_alive():
                self._q.put(None)
                self._proc.join(timeout)
                if self._proc.is_alive():
                    self._proc.terminate()
            return
        if not self._broken:
            try:
                self._out.put(None, timeout=timeout)
            except queue.Full:
                pass
            self._sender.join(timeout)
        self._broken = True

    def _send_loop(self) -> None:
        """Send the queued batches to the window server. If there is none, or it goes away (closed, or
        restarted to update it), connect again every few seconds, starting a server if none answers: the
        stream comes back by itself. Batches queued meanwhile are kept (the oldest dropped when full)."""
        while not self._broken:
            conn = _connect_or_start(self._address, *self._server_args)
            if conn is None:
                time.sleep(5.0)
                continue
            try:
                while True:
                    item = self._out.get()
                    if item is None:
                        self._broken = True
                        return
                    conn.send((self.name, *item))
            except (OSError, EOFError):  # the window (server) is gone: reconnect
                time.sleep(1.0)
            finally:
                try:
                    conn.close()
                except OSError:
                    pass


class _Pacer:
    """One stream's pacing: its waiting batches, the running average time between batch arrivals, when its
    next frame is due."""

    def __init__(self, start_fps: float, max_batches: int):
        self.start_fps, self.max_batches = start_fps, max_batches
        self.batches: deque[list] = deque()  # oldest first; the front one is playing
        self.last_arrival = None
        self.interval = None
        self.next_t = 0.0

    def add(self, t: float, frames) -> None:
        if self.last_arrival is not None:
            dt = t - self.last_arrival
            self.interval = dt if self.interval is None else 0.8 * self.interval + 0.2 * dt
        self.last_arrival = t
        self.batches.append(list(frames))
        while len(self.batches) > self.max_batches:
            self.batches.popleft()

    def take(self, now: float, draw: float, max_fps: float):
        """The frame to show now, or None (not due, or nothing waiting)."""
        if not self.batches or now < self.next_t:
            return None
        left = sum(len(b) for b in self.batches)
        if self.interval is None:
            per_frame = 1.0 / self.start_fps
        else:
            # spread what is queued over the time until the next batch is due (one interval when that time
            # has passed: then the backlog alone sets the pace)
            due = self.last_arrival + self.interval - now
            per_frame = (due if due > 0 else self.interval) / left
        # faster than the window can draw (vsync, ~60 fps): show every k-th frame, so motion stays even
        k = min(left, max(1, math.ceil(max(draw, 1.0 / max_fps) / per_frame)))
        frame = None
        for _ in range(k):
            frame = self.batches[0].pop(0)
            if not self.batches[0]:
                self.batches.popleft()
        self.next_t = now + per_frame * k
        return frame


def _run(d, poll, stop, start_fps: float, max_fps: float, max_batches: int) -> None:
    """The window loop: poll() -> new (name, t, frames) items, (name,) for "that stream's producer is
    gone" (its tile is removed once its queued frames have played), or None for "close"; stop() -> close
    now. Every due stream's frame is drawn in one update (one vsync wait however many streams)."""
    pacers: dict[str, _Pacer] = {}
    gone: set[str] = set()
    tiles: set[str] = set()  # the streams with a tile in the window
    repack = 0  # updates left to pack the tiles after (as the P key): a tile was added or removed
    draw = 0.0  # running average of one update's draw time
    stats_path = os.environ.get("DISPLAYARRAY_STREAM_STATS")
    shown: dict[str, int] = {}
    n_draws, stats_t = 0, time.time()
    while not d.exited():
        if stats_path and time.time() - stats_t >= 1.0:
            el, stats_t = time.time() - stats_t, time.time()
            with open(stats_path, "a") as fh:
                fh.write(json.dumps({"t": round(stats_t, 2), "draws_per_s": round(n_draws / el, 1),
                                     "shown_per_s": {k: round(v / el, 1) for k, v in shown.items()}}) + "\n")
            shown, n_draws = {}, 0
        if stop():
            d.end()
            return
        for item in poll():
            if item is None:
                d.end()
                return
            if len(item) == 1:
                gone.add(item[0])
                continue
            name, t, frames = item
            gone.discard(name)  # a producer that came back under the same name
            pacers.setdefault(name, _Pacer(start_fps, max_batches)).add(t, frames)
        for name in [n for n in gone if n not in pacers or not pacers[n].batches]:
            gone.discard(name)
            pacers.pop(name, None)
            shown.pop(name, None)
            if hasattr(d, "remove_source"):
                d.remove_source(name)
            tiles.discard(name)
            repack = 2
        now = time.time()
        names, frames = [], []
        for name, p in pacers.items():
            f = p.take(now, draw, max_fps)
            if f is not None:
                names.append(name)
                frames.append(f)
        if frames:
            n_draws += 1
            for n in names:
                shown[n] = shown.get(n, 0) + 1
            t0 = time.time()
            d.update(frames, names)
            dt = time.time() - t0
            if not tiles.issuperset(names):
                tiles.update(names)
                repack = 2
            draw = dt if draw == 0.0 else 0.9 * draw + 0.1 * dt
        else:
            d.update()  # keep the window responsive between frames
        if repack:  # this update and the next: the new or removed tile's texture level may land one update late
            repack -= 1
            _pack(d)
            nxt = min((p.next_t for p in pacers.values() if p.batches), default=now + 0.004)
            time.sleep(max(0.0, min(nxt - time.time(), 0.004)))


def _pack(d) -> None:
    """Pack the window's tiles (what the P key does), if the window can."""
    cfg = getattr(getattr(d, "displayer", None), "config", None)
    if hasattr(cfg, "pack"):
        try:
            cfg.pack()
        except Exception:  # a packing failure must not take the shared window down
            pass


def _play(q, name: str, start_fps: float, max_fps: float, max_batches: int, mgl_config) -> None:
    from displayarray import display

    d = display(mgl_config=mgl_config)
    parent = mp.parent_process()  # the producer; if it dies without end() (killed), close the window too

    def poll():
        items = []
        while True:
            try:
                item = q.get_nowait()
            except queue.Empty:
                return items
            items.append(None if item is None else (name, *item))
            if item is None:
                return items

    _run(d, poll, lambda: parent is not None and not parent.is_alive(), start_fps, max_fps, max_batches)


# --- shared window: one server, many producers --------------------------------------------------------------


def _connect(address: str):
    try:
        return Client(address, family="AF_UNIX", authkey=_AUTH)
    except (OSError, EOFError):
        return None


def _connect_or_start(address: str, start_fps: float, max_fps: float, max_batches: int, linger: float,
                      wait: float = 15.0):
    """A connection to the window server at `address`, starting one (detached) if none answers; None if no
    server comes up within `wait` seconds (the producer then runs without a window)."""
    conn = _connect(address)
    if conn is not None:
        return conn
    subprocess.Popen([sys.executable, "-m", "displayarray.window.stream", "--serve", address,
                      "--start-fps", str(start_fps), "--max-fps", str(max_fps),
                      "--max-batches", str(max_batches), "--linger", str(linger)],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    t_end = time.time() + wait
    while time.time() < t_end:
        time.sleep(0.2)
        conn = _connect(address)
        if conn is not None:
            return conn
    return None


def serve(address: str = DEFAULT_ADDRESS, start_fps: float = 30.0, max_fps: float = 240.0,
          max_batches: int = 4, linger: float = 30.0, mgl_config=None) -> None:
    """Run the shared window: accept producers at `address`, show each one's stream under its name. Returns
    when the window is closed, or `linger` seconds after the last producer is gone (or after start with none).
    One server per address: a second one finds the lock held and returns at once."""
    lock = open(address + ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return  # another server owns this address
    if os.path.exists(address):
        os.unlink(address)  # a stale socket from a server that died (we hold the lock, so none is running)
    listener = Listener(address, family="AF_UNIX", authkey=_AUTH)
    conns: list = []
    names_of: dict = {}  # connection -> the stream names it sent
    lock_c = threading.Lock()

    def accept_loop():
        while True:
            try:
                c = listener.accept()
            except (OSError, EOFError):
                return
            with lock_c:
                conns.append(c)

    threading.Thread(target=accept_loop, daemon=True).start()
    last_seen = [time.time()]

    def poll():
        items = []
        with lock_c:
            live = list(conns)
        for c in live:
            try:
                while c.poll():
                    items.append(c.recv())
                    names_of.setdefault(c, set()).add(items[-1][0])
            except (OSError, EOFError):  # that producer is gone (ended, exited or killed): drop its streams
                with lock_c:
                    conns.remove(c)
                c.close()
                items += [(n,) for n in sorted(names_of.pop(c, ()))]
        with lock_c:
            if conns:
                last_seen[0] = time.time()
        return items

    def stop():
        with lock_c:
            return not conns and time.time() - last_seen[0] > linger

    from displayarray import display

    d = display(mgl_config=mgl_config)
    try:
        _run(d, poll, stop, start_fps, max_fps, max_batches)
    finally:
        listener.close()
        if os.path.exists(address):
            os.unlink(address)
        lock.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="the shared StreamDisplay window server")
    ap.add_argument("--serve", default=DEFAULT_ADDRESS)
    ap.add_argument("--start-fps", type=float, default=30.0)
    ap.add_argument("--max-fps", type=float, default=240.0)
    ap.add_argument("--max-batches", type=int, default=4)
    ap.add_argument("--linger", type=float, default=30.0)
    a = ap.parse_args()
    serve(a.serve, a.start_fps, a.max_fps, a.max_batches, a.linger)
