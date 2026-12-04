from types import SimpleNamespace

from app.core import voice_listener
from app.core.voice_listener import Microphone


class FakeStream:
    def __init__(self, fail_reads=0):
        self.fail_reads = fail_reads

    def read(self, n, exception_on_overflow=False):
        if self.fail_reads:
            self.fail_reads -= 1
            raise OSError("Input overflowed / device gone")
        return b"\0" * (n * 2)

    def stop_stream(self):
        pass

    def close(self):
        pass


def fake_pyaudio(streams, opened):
    class PA:
        def open(self, **kwargs):
            opened.append(kwargs)
            return streams.pop(0)

        def get_default_input_device_info(self):
            return {"name": f"mic-{len(opened)}"}

        def terminate(self):
            pass

    return SimpleNamespace(PyAudio=PA, paInt16=8)


def test_microphone_reopens_after_repeated_read_errors(monkeypatch):
    monkeypatch.setattr(voice_listener.time, "sleep", lambda s: None)
    opened = []
    mic = Microphone(fake_pyaudio([FakeStream(fail_reads=3), FakeStream()], opened), 1280, device_id=lambda: 1)
    mic.open()

    assert [mic.read() for _ in range(3)] == [None, None, None]
    assert len(opened) == 2  # third failure in a row reopened the stream
    assert mic.read() == b"\0" * 2560


def test_microphone_follows_a_new_default_input_device(monkeypatch):
    opened = []
    device = {"id": 87}
    mic = Microphone(fake_pyaudio([FakeStream(), FakeStream()], opened), 1280, device_id=lambda: device["id"])
    mic.open()

    mic.follow_default_device()
    assert len(opened) == 1  # same device: nothing happens

    device["id"] = 142  # AirPods connected
    mic._last_check = 0.0
    mic.follow_default_device()
    assert len(opened) == 2 and mic.name == "mic-2"
