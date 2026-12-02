"""Shared test setup.

`sounddevice` initialises PortAudio when it is imported and raises on machines
with no sound server (for example CI runners). No test opens a real audio
stream, so fall back to a stub module when the real one cannot be imported.
"""

import sys
import types

try:
    import sounddevice  # noqa: F401
except Exception:
    stub = types.ModuleType("sounddevice")
    stub.InputStream = type("InputStream", (), {})
    stub.query_devices = lambda *a, **k: []
    stub.play = lambda *a, **k: None
    stub.stop = lambda *a, **k: None
    stub.wait = lambda *a, **k: None
    stub.get_stream = lambda: types.SimpleNamespace(active=False)
    sys.modules["sounddevice"] = stub
