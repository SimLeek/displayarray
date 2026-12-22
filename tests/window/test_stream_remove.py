import numpy as np

from displayarray.window import stream
from displayarray.window.mglwindow import InputTextureInfosUBO


def test_removing_a_texture_packs_the_later_ones_down():
    u = InputTextureInfosUBO()
    for k, side in enumerate((2, 3, 4)):
        u.append_input_stream(np.full((side, side, 3), k, np.uint8), name=f"s{k}")
    u.remove_input_stream(1)
    assert u.names == ["s0", "s2"]
    assert [lv["startIdx"] for lv in u.tex_levels] == [0, 2 * 2 * 3]
    assert [start for _, start in u.input_image] == [0, 12]
    assert int(u.input_image[1][0][0, 0, 0]) == 2


class FakeDisplay:
    def __init__(self, polls):
        self.polls, self.updates, self.removed = polls, [], []

    def exited(self):
        return False

    def update(self, frames=None, names=None):
        if frames:
            self.updates.append(list(names))

    def remove_source(self, name):
        self.removed.append(name)

    def end(self):
        pass


def test_a_gone_producers_stream_is_removed_after_its_frames_play():
    f = np.zeros((2, 2, 3), np.uint8)
    polls = [[("a", 0.0, [f, f]), ("b", 0.0, [f])], [("a",)], [], [], [], [], [], [], [], [], None]
    d = FakeDisplay(polls)
    it = iter(polls)
    stream._run(d, lambda: (lambda x: [None] if x is None else x)(next(it)), lambda: False,
                start_fps=1000.0, max_fps=1000.0, max_batches=4)
    assert d.removed == ["a"]
    shown_a = sum(n.count("a") for n in d.updates)
    assert shown_a == 2  # both queued frames of "a" were drawn before it was removed
