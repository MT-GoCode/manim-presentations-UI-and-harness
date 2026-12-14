"""The Audience View, driven by a scripted socket client: what the player shows for each message, as it reports it
and as its video sink presents it."""

import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"  # never a window on the screen; set before Qt starts

import contextlib
import itertools
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from fractions import Fraction
from pathlib import Path

import av
import numpy as np
import pytest
from conftest import REPO, SUBPROCESS_TIMEOUT
from PySide6.QtCore import QEvent, QObject, QSize, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtMultimedia import QMediaPlayer, QVideoFrame
from PySide6.QtNetwork import QLocalSocket
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from manim_presentations import audience, clip
from manim_presentations import protocol as p

FPS = 30
FRAMES = 30
WAIT_MS = 5000  # per expected message; P1's slowest first frame was 120 ms at 3456×2168, these clips are 480×270


CLIP_BLUE = {"a": 64, "b": 192}


@pytest.fixture(scope="module")
def clips(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Clips encoded the way builds encode them. Frame i of clip k is flat: red 8·i names the frame, blue names the
    clip, so a presented frame says which clip and which frame it is."""
    out = {}
    for name, blue in CLIP_BLUE.items():
        path = out[name] = tmp_path_factory.mktemp("clips") / f"{name}.mp4"
        with av.open(str(path), "w") as f:
            stream = f.add_stream(clip.OUTPUT["video_codec"], rate=FPS, options=clip.ENCODE)
            stream.width, stream.height, stream.pix_fmt = 480, 270, clip.OUTPUT["pixel_format"]
            stream.time_base = Fraction(1, FPS)
            for i in range(FRAMES):
                pixels = np.zeros((270, 480, 3), np.uint8)
                pixels[..., 0], pixels[..., 2] = 8 * i, blue
                frame = av.VideoFrame.from_ndarray(pixels, format="rgb24")
                frame.pts = i
                f.mux(stream.encode(frame))
            f.mux(stream.encode())
    return out


def socket_path() -> str:
    """Absolute, so QLocalServer listens exactly there; under /tmp to fit the 104-byte sun_path."""
    return str(Path(tempfile.mkdtemp(prefix="mpres-", dir="/tmp")) / "audience")


def shows(frame: QVideoFrame) -> tuple[str, int]:
    """(clip, frame index) of a presented frame, read from its colour."""
    image = frame.toImage()
    color = image.pixelColor(image.width() // 2, image.height() // 2)
    return ("a" if color.blue() < 128 else "b"), round(color.red() / 8)


@contextlib.contextmanager
def audience_process(engine: Path | None = None):
    """A real Audience subprocess (from a package copy when `engine` is given) and a connected stdlib socket."""
    name = socket_path()
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", **({"PYTHONPATH": str(engine)} if engine else {})}
    proc = subprocess.Popen([sys.executable, "-P", "-m", "manim_presentations.audience", name, "T"], env=env)
    deadline = time.monotonic() + SUBPROCESS_TIMEOUT
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(WAIT_MS / 1000)
            while s.connect_ex(name) != 0:
                assert proc.poll() is None, "the Audience exited before listening"
                assert time.monotonic() < deadline, "the Audience never listened"
                time.sleep(0.01)
            yield proc, s, s.makefile("rb")
    finally:
        proc.kill()
        proc.wait()


class Client:
    """The test's Presenter: one QLocalSocket, every message the Audience sends kept in order."""

    def __init__(self, qtbot, name: str):
        self.qtbot, self.got, self.buffer = qtbot, [], b""
        self.socket = QLocalSocket()
        self.socket.readyRead.connect(self._read)
        self.socket.connectToServer(name)
        assert self.socket.waitForConnected(WAIT_MS), self.socket.errorString()

    def _read(self):
        self.buffer += bytes(self.socket.readAll().data())
        *lines, self.buffer = self.buffer.split(b"\n")
        self.got += [p.to_presenter(line) for line in lines]

    def send(self, message):
        self.socket.write(p.encode(message))
        self.socket.flush()

    def next(self):
        n = len(self.got)
        self.qtbot.waitUntil(lambda: len(self.got) > n, timeout=WAIT_MS)
        return self.got[n]


@pytest.fixture
def rig(qtbot):
    """An Audience in this process (its player and sink are inspectable), a connected client, and every frame the
    player presented (a frame the Audience puts back to keep the picture up is not one)."""
    view = audience.Audience(socket_path(), "Test talk")
    qtbot.addWidget(view)
    view.place()
    presented: list[QVideoFrame] = []
    view.sink.videoFrameChanged.connect(
        lambda f: f.isValid() and not view.keeping and presented.append(QVideoFrame(f))
    )
    client = Client(qtbot, view.server.fullServerName())
    hello = client.next()
    assert hello == p.Hello(last=None, protocol=p.AUDIENCE_CODE)
    yield view, client, presented
    client.socket.disconnectFromServer()


def at(slug="s"):
    return p.At(slug=slug)


def test_the_loaded_media_backend_is_ffmpeg(rig):
    view, _, _ = rig
    assert view.fatal is None and audience.loaded_media_plugins() == ["libffmpegmediaplugin.dylib"]


def test_an_unloadable_backend_sends_fatal_and_exits(tmp_path):
    """Qt loads ffmpeg in place of an unknown backend without a word: the dyld check is what notices."""
    pkg = tmp_path / "engine" / "manim_presentations"
    shutil.copytree(REPO / "manim_presentations", pkg, ignore=shutil.ignore_patterns("__pycache__"))
    source = (pkg / "audience.py").read_text()
    assert 'REQUIRED_BACKEND = "ffmpeg"' in source
    (pkg / "audience.py").write_text(source.replace('REQUIRED_BACKEND = "ffmpeg"', 'REQUIRED_BACKEND = "nosuch"'))
    with audience_process(pkg.parent) as (proc, _, lines):
        assert p.to_presenter(lines.readline()) == p.Fatal(
            reason="media backend ['libffmpegmediaplugin.dylib'] loaded, libnosuchmediaplugin.dylib required"
        )
        assert proc.wait(WAIT_MS / 1000) == 1


def test_an_exception_in_the_audience_sends_fatal_and_exits():
    """Qt prints a slot's exception and keeps going; the Audience must not run on in an unknown state."""
    with audience_process() as (proc, s, lines):
        assert isinstance(p.to_presenter(lines.readline()), p.Hello)
        s.sendall(b'{"type": "nope"}\n')
        fatal = p.to_presenter(lines.readline())
        assert isinstance(fatal, p.Fatal) and fatal.reason.startswith("ValidationError")
        assert proc.wait(WAIT_MS / 1000) == 1


def test_play_reports_playing_then_holds_the_last_frame(rig, clips):
    view, client, _ = rig
    client.send(p.Play(position=at(), clip=str(clips["a"])))
    first = client.next()
    assert isinstance(first, p.NowAt) and (first.position, first.clip, first.state) == (
        at(),
        str(clips["a"]),
        "playing",
    )
    held = client.next()
    assert isinstance(held, p.NowAt) and held.state == "held" and round(held.pts * FPS) == FRAMES - 1
    assert view.player.mediaStatus() == QMediaPlayer.MediaStatus.EndOfMedia
    assert shows(view.sink.videoFrame()) == ("a", FRAMES - 1)  # still on screen after the end, not an empty frame


def test_loop_is_still_playing_after_two_durations(rig, clips, qtbot):
    view, client, presented = rig
    client.send(p.Loop(position=at(), clip=str(clips["a"])))
    assert client.next() == p.NowAt(position=at(), clip=str(clips["a"]), state="looping", pts=0.0)
    start = len(presented)
    qtbot.wait(round(2 * FRAMES / FPS * 1000))
    indices = [shows(f)[1] for f in presented[start:]]
    assert view.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
    assert any(b < a for a, b in itertools.pairwise(indices)), indices  # it wrapped to the start
    assert client.got[-1].state == "looping"  # nothing reported since: a loop never holds


def test_a_play_after_a_loop_plays_once_and_holds(rig, clips):
    """Next from a loop beat: the player's infinite loop count must not carry over."""
    view, client, _ = rig
    client.send(p.Loop(position=at("x"), clip=str(clips["a"])))
    assert client.next().state == "looping"
    client.send(p.Play(position=at(), clip=str(clips["b"])))
    assert client.next().state == "playing"
    held = client.next()
    assert isinstance(held, p.NowAt) and (held.clip, held.state) == (str(clips["b"]), "held")
    assert shows(view.sink.videoFrame()) == ("b", FRAMES - 1)


SWITCHES = 10  # the outgoing clip's late frames hit about 1 switch in 4 (review r3), so 10 catch it near-surely


@pytest.mark.parametrize("to", ["play", "loop", "cover"])
def test_a_switch_from_a_running_loop_reports_only_the_new_clip(rig, clips, qtbot, to):
    """Next during a loop: the outgoing clip's frames still arriving must never be reported for the new message."""
    view, client, presented = rig
    a, b = str(clips["a"]), str(clips["b"])
    for n in range(SWITCHES):
        client.send(p.Loop(position=at("x"), clip=a))
        assert client.next().state == "looping"
        mark = len(presented)
        qtbot.waitUntil(lambda m=mark: any(shows(f)[1] >= 10 for f in presented[m:]), timeout=WAIT_MS)
        start = len(presented)
        match to:
            case "play":
                client.send(p.Play(position=at(f"p{n}"), clip=b))
                now = client.next()
                assert isinstance(now, p.NowAt) and now.state == "playing" and now.pts == 0.0
                assert client.next().state == "held"
            case "loop":
                client.send(p.Loop(position=at(f"l{n}"), clip=b))
                now = client.next()
                assert isinstance(now, p.NowAt) and now.state == "looping" and now.pts == 0.0
            case _:
                client.send(p.Cover(position=p.Before(), clip=b))
                assert client.next() == p.NowCovered(position=p.Before(), clip=b)
                after = [shows(f) for f in presented[start:]]
                assert ("a", 0) not in after[after.index(("b", 0)) :] and shows(view.sink.videoFrame()) == ("b", 0)


@pytest.mark.parametrize("to", ["play", "loop"])
def test_a_switch_never_leaves_an_empty_frame_on_the_sink(rig, clips, qtbot, to):
    """Qt emits an empty frame when the source changes and when a clip ends; the audience must keep the last picture
    up until the next real frame, or every Next flashes black."""
    view, client, presented = rig
    on_sink: list[bool] = []
    view.sink.videoFrameChanged.connect(lambda _frame: on_sink.append(view.sink.videoFrame().isValid()))
    client.send(p.Loop(position=at("x"), clip=str(clips["a"])))
    assert client.next().state == "looping"
    qtbot.waitUntil(lambda: any(shows(f)[1] >= 10 for f in presented), timeout=WAIT_MS)
    on_sink.clear()
    if to == "play":
        client.send(p.Play(position=at(), clip=str(clips["b"])))
        assert client.next().state == "playing"
        assert client.next().state == "held"
    else:
        client.send(p.Loop(position=at(), clip=str(clips["b"])))
        assert client.next().state == "looping"
    assert on_sink and all(on_sink)


@pytest.mark.parametrize("running", ["play", "loop"])
@pytest.mark.parametrize("to", ["play", "hold"])
def test_the_clip_already_playing_again_reports_only_its_new_start(rig, clips, qtbot, running, to):
    """Replay mid-animation, or a timeline click on the current beat: the same clip, still in flight. Qt's same-source
    path emits LoadedMedia during setSource, so only the frame itself (its time) tells old from new."""
    _, client, presented = rig
    a = str(clips["a"])
    for n in range(SWITCHES):
        first = p.Loop(position=at(f"r{n}"), clip=a) if running == "loop" else p.Play(position=at(f"r{n}"), clip=a)
        client.send(first)
        assert client.next().state in ("looping", "playing")
        mark = len(presented)
        qtbot.waitUntil(lambda m=mark: any(shows(f)[1] >= 10 for f in presented[m:]), timeout=WAIT_MS)
        if to == "play":
            client.send(p.Play(position=at(f"p{n}"), clip=a))
            now = client.next()
            assert isinstance(now, p.NowAt) and (now.state, now.pts) == ("playing", 0.0)
            assert client.next().state == "held"
        else:
            client.send(p.Hold(position=at(f"h{n}"), clip=a))
            now = client.next()
            assert isinstance(now, p.NowAt) and now.state == "held" and round(now.pts * FPS) == FRAMES - 1


@pytest.mark.parametrize("again", ["replay", "previous"])
def test_the_clip_on_screen_can_be_played_again_or_covered(rig, clips, again):
    """Replay (Play the same clip) and Previous to Before (Cover the same clip): Qt's same-source path."""
    view, client, presented = rig
    client.send(p.Play(position=at(), clip=str(clips["a"])))
    assert client.next().state == "playing" and client.next().state == "held"
    start = len(presented)
    if again == "replay":
        client.send(p.Play(position=at(), clip=str(clips["a"])))
        assert client.next().state == "playing" and client.next().state == "held"
        assert next(shows(f) for f in presented[start:]) == ("a", 0)
        assert shows(view.sink.videoFrame()) == ("a", FRAMES - 1)
    else:
        client.send(p.Cover(position=p.Before(), clip=str(clips["a"])))
        assert client.next() == p.NowCovered(position=p.Before(), clip=str(clips["a"]))
        assert shows(view.sink.videoFrame()) == ("a", 0)
        assert view.player.playbackState() == QMediaPlayer.PlaybackState.PausedState


def test_a_missing_clip_fails_naming_it_and_keeps_the_picture(rig, clips, tmp_path):
    view, client, _ = rig
    client.send(p.Cover(position=p.Before(), clip=str(clips["b"])))
    client.next()
    gone = str(tmp_path / "gone.mp4")
    client.send(p.Play(position=at(), clip=gone))
    failed = client.next()
    assert isinstance(failed, p.Failed) and (failed.position, failed.clip) == (at(), gone) and failed.reason
    assert shows(view.sink.videoFrame()) == ("b", 0)  # the audience never sees a black window
    client.send(p.Play(position=at("y"), clip=str(tmp_path / "gone-too.mp4")))
    assert isinstance(client.next(), p.Failed)
    assert shows(view.sink.videoFrame()) == ("b", 0)  # nor after a second failure


def test_cover_shows_frame_zero_paused(rig, clips):
    view, client, _ = rig
    client.send(p.Cover(position=p.Before(), clip=str(clips["b"])))
    assert client.next() == p.NowCovered(position=p.Before(), clip=str(clips["b"]))
    assert shows(view.sink.videoFrame()) == ("b", 0)
    assert view.player.playbackState() == QMediaPlayer.PlaybackState.PausedState


@pytest.mark.parametrize(
    "first",
    ["play-other", "play-same-held", "play-same-mid", "cover-same", "loop-same", "hold-same"],
)
def test_hold_shows_only_the_last_frame_paused(rig, clips, first):
    """After any message, of another clip or of this very clip (Qt's same-source path), mid-play or settled."""
    view, client, presented = rig
    a = str(clips["a"])
    match first:
        case "play-other":
            client.send(p.Play(position=at("x"), clip=str(clips["b"])))
            assert client.next().state == "playing" and client.next().state == "held"
        case "play-same-held":
            client.send(p.Play(position=at("x"), clip=a))
            assert client.next().state == "playing" and client.next().state == "held"
        case "play-same-mid":
            client.send(p.Play(position=at("x"), clip=a))
            assert client.next().state == "playing"
        case "cover-same":
            client.send(p.Cover(position=p.Before(), clip=a))
            client.next()
        case "loop-same":
            client.send(p.Loop(position=at("x"), clip=a))
            client.next()
        case _:
            assert first == "hold-same"
            client.send(p.Hold(position=at("x"), clip=a))
            client.next()
    start, sent = len(presented), len(client.got)
    client.send(p.Hold(position=at(), clip=a))
    held = client.next()
    assert isinstance(held, p.NowAt) and (held.position, held.clip, held.state) == (at(), a, "held")
    assert round(held.pts * FPS) == FRAMES - 1
    assert [shows(f) for f in presented[start:]][-1] == ("a", FRAMES - 1)
    assert ("a", 0) not in [shows(f) for f in presented[start:]]  # frame 0 never flashes first
    assert view.player.playbackState() == QMediaPlayer.PlaybackState.PausedState
    assert len(client.got) == sent + 1


def test_the_window_is_titled_letterboxed_and_sized_for_one_screen(rig):
    view, _, _ = rig
    assert view.windowTitle() == "Test talk — Audience View"
    assert view.video.aspectRatioMode() == Qt.AspectRatioMode.KeepAspectRatio
    assert view.minimumSizeHint() == QSize(0, 0)  # a large video never stretches the window past a screen
    assert view.width() == round(audience.NO_SCREEN_WIDTH * view.screen().availableGeometry().width())
    assert not view.isFullScreen()


def test_a_reconnecting_presenter_is_told_what_is_on_screen(rig, clips, qtbot):
    view, client, _ = rig
    client.send(p.Cover(position=p.Before(), clip=str(clips["a"])))
    now = client.next()
    client.socket.disconnectFromServer()
    again = Client(qtbot, view.server.fullServerName())
    assert again.next() == p.Hello(last=now, protocol=p.AUDIENCE_CODE)


def test_a_new_presenter_replaces_the_old_connection(rig, clips, qtbot):
    view, client, _ = rig
    second = Client(qtbot, view.server.fullServerName())
    assert second.next() == p.Hello(last=None, protocol=p.AUDIENCE_CODE)
    qtbot.waitUntil(lambda: client.socket.state() == QLocalSocket.LocalSocketState.UnconnectedState, timeout=WAIT_MS)
    second.send(p.Cover(position=p.Before(), clip=str(clips["a"])))
    assert second.next() == p.NowCovered(position=p.Before(), clip=str(clips["a"]))
    assert client.got[1:] == []


def test_keys_pressed_on_the_audience_reach_the_presenter_once(rig, qtbot, qapp):
    view, client, _ = rig
    forwarder = audience.KeyForwarder(view)
    qapp.installEventFilter(forwarder)
    try:
        for key in (Qt.Key.Key_PageDown, Qt.Key.Key_Up, Qt.Key.Key_R):
            QTest.keyClick(view.windowHandle(), key)  # through the window, as a real press arrives
        repeat = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier, "", True)
        QApplication.sendEvent(view, repeat)  # a held key's repeats
        qtbot.waitUntil(lambda: len(client.got) >= 4, timeout=WAIT_MS)
        qtbot.wait(200)  # a duplicate or a forwarded repeat would arrive in this window
    finally:
        qapp.removeEventFilter(forwarder)
    assert client.got[1:] == [p.Key(action=a) for a in ("next", "previous", "replay")]


def test_unmapped_keys_pass_through_the_forwarder(rig, qtbot, qapp):
    """Only the five mapped keys, pressed bare, are taken; Cmd+R and unmapped keys still reach the window."""
    view, client, _ = rig
    forwarder = audience.KeyForwarder(view)
    qapp.installEventFilter(forwarder)
    seen = []

    class Recorder(QObject):
        def eventFilter(self, watched, event):
            if event.type() == QEvent.Type.KeyPress:
                seen.append(event.key())
            return False

    recorder = Recorder()
    view.installEventFilter(recorder)
    try:
        QTest.keyClick(view.windowHandle(), Qt.Key.Key_A)
        QTest.keyClick(view.windowHandle(), Qt.Key.Key_R, Qt.KeyboardModifier.ControlModifier)  # Cmd+R on macOS
        qtbot.wait(200)
    finally:
        qapp.removeEventFilter(forwarder)
    assert [k for k in seen if k != Qt.Key.Key_Control] == [Qt.Key.Key_A, Qt.Key.Key_R] and client.got[1:] == []


def test_the_audience_runs_only_the_code_its_hash_covers(tmp_path):
    """AUDIENCE_CODE hashes audience.py and protocol.py: importing the Audience loads no other engine module, and a
    change to either file changes the hash."""
    probe = "import sys, manim_presentations.audience; print(sorted(m for m in sys.modules if m.split('.')[0] in {0}))"
    roots = ("manim_presentations", "manim", "av", "cairo")
    run = [sys.executable, "-P", "-c", probe.format(set(roots))]
    loaded = subprocess.run(run, capture_output=True, text=True, timeout=60, check=True).stdout
    assert loaded.split() == [
        "['manim_presentations',",
        "'manim_presentations.audience',",
        "'manim_presentations.protocol']",
    ]
    for edited in ("audience.py", "protocol.py"):
        pkg = tmp_path / edited / "manim_presentations"
        shutil.copytree(REPO / "manim_presentations", pkg, ignore=shutil.ignore_patterns("__pycache__"))
        (pkg / edited).write_text((pkg / edited).read_text() + "\n")
        code = "from manim_presentations import protocol; print(protocol.AUDIENCE_CODE)"
        env = {**os.environ, "PYTHONPATH": str(pkg.parent)}
        other = subprocess.run(
            [sys.executable, "-P", "-c", code], env=env, capture_output=True, text=True, timeout=60, check=True
        )
        assert other.stdout.strip() != p.AUDIENCE_CODE, edited


def test_closing_the_window_tells_the_presenter(rig):
    view, client, _ = rig
    view.close()
    assert client.next() == p.Closed()
