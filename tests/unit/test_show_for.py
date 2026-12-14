"""What the Presenter sends for each Position, beat kind and way of arriving, and what each message settles to."""

from pathlib import Path

import pytest

from manim_presentations import protocol as p
from manim_presentations.deck import BuiltBeat
from manim_presentations.presenter import held, runs_on, show_for


def beat(kind, slug="s"):
    return BuiltBeat("c", slug, None, kind, Path("/c.mp4"), Path("/f.png"), Path("/l.png"), 30)


AT, BEFORE, CLIP = p.At(slug="s"), p.Before(), "/c.mp4"


@pytest.mark.parametrize(
    "position,kind,how,sent",
    [
        (BEFORE, "beat", "show", p.Cover(position=BEFORE, clip=CLIP)),
        (BEFORE, "loop", "show", p.Cover(position=BEFORE, clip=CLIP)),  # Before is beat 0's first frame, either kind
        (BEFORE, "beat", "play", p.Cover(position=BEFORE, clip=CLIP)),
        (BEFORE, "loop", "play", p.Cover(position=BEFORE, clip=CLIP)),
        (AT, "beat", "play", p.Play(position=AT, clip=CLIP)),
        (AT, "beat", "show", p.Hold(position=AT, clip=CLIP)),
        (AT, "loop", "play", p.Loop(position=AT, clip=CLIP)),
        (AT, "loop", "show", p.Loop(position=AT, clip=CLIP)),  # a loop beat seen again is running, never frozen
    ],
)
def test_show_for(position, kind, how, sent):
    assert show_for(position, beat(kind), how) == sent


@pytest.mark.parametrize(
    "sent,settled",
    [
        (p.Play(position=AT, clip=CLIP), p.Hold(position=AT, clip=CLIP)),
        (p.Hold(position=AT, clip=CLIP), p.Hold(position=AT, clip=CLIP)),
        (p.Loop(position=AT, clip=CLIP), p.Loop(position=AT, clip=CLIP)),
        (p.Cover(position=BEFORE, clip=CLIP), p.Cover(position=BEFORE, clip=CLIP)),
    ],
)
def test_held(sent, settled):
    assert held(sent) == settled


DECK = [beat("beat", "a"), beat("beat", "b"), beat("loop", "c"), beat("loop", "d"), beat("beat", "e")]


@pytest.mark.parametrize(
    "played,runs",
    [
        ("a", None),  # the next beat is a plain beat: hold and wait for a click
        ("b", p.At(slug="c")),  # the next beat is a loop: run straight into it
        ("c", p.At(slug="d")),  # never sent for a loop (it never ends), but the rule itself only reads the next beat
        ("d", None),
        ("e", None),  # the last beat
    ],
)
def test_a_played_beat_runs_on_into_a_following_loop(played, runs):
    assert runs_on(DECK, p.At(slug=played)) == runs
