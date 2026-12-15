"""On Linux the interface opens in the browser, and the launcher must get there.

WHY IT EXISTS
    Every Linux package from v0.3.2 to 2026.12.1 closed at start. The bundle
    cannot open a native window on Linux (no GTK for the bundled Python), the
    import of webview succeeded anyway, and the failure came inside
    webview.start(). A September fallback keyed on the import would never have
    fired, and it was never merged either. The platform now decides
    (decision 6 in documents/04_software_engineering/15_llm_runtime_packaging.md).

WHAT IS ASSERTED HERE
    Behaviour, not source text: which path main() takes on each platform, the
    order of the browser path (server, lock, answer, browser, wait), that a
    browser that will not open does not take the server down, and that the
    server listens on the loopback only. The start of the real package is
    proved in CI by packaging/linux/smoke-launch.sh.
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

# Same stub as the other launcher tests: the desktop extra is not installed in
# the test environment.
sys.modules.setdefault("webview", types.SimpleNamespace(
    create_window=lambda *a, **kw: None,
    start=lambda *a, **kw: None,
))

from desktop import launcher  # noqa: E402


class _FakeServer:
    """Stands in for the Streamlit process.

    Attributes:
        events: the shared list each step of the launcher appends its name to,
            so the order can be asserted.
        returncode: what a finished process reports; 0 after wait().
    """

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.returncode: int | None = None
        self.pid = 4242

    def wait(self) -> int:
        """Record that the launcher blocked on the server, then end at once."""
        self.events.append("wait")
        self.returncode = 0
        return 0


@pytest.fixture
def browser_steps(monkeypatch):
    """Replace every side effect of the browser path with a recorder.

    Returns:
        A dict with ``events`` (the ordered step names) and ``set``, a helper
        to change how a step behaves: ``answers`` (does the port answer) and
        ``browser`` (True, False, or an exception to raise).
    """
    events: list[str] = []
    behaviour = {"answers": True, "browser": True}

    monkeypatch.setattr(launcher, "_bootstrap_env", lambda app_dir: events.append("bootstrap"))
    monkeypatch.setattr(launcher, "_prepare_model", lambda app_dir: events.append("model"))

    def _start(port, app_dir):
        events.append("server")
        return _FakeServer(events)

    monkeypatch.setattr(launcher, "_start_streamlit", _start)
    monkeypatch.setattr(launcher, "_write_instance_lock", lambda proc: events.append("lock"))

    def _wait(port, timeout=30.0):
        events.append("port")
        return behaviour["answers"]

    monkeypatch.setattr(launcher, "_wait_for_port", _wait)

    def _open(url):
        events.append("browser")
        outcome = behaviour["browser"]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    import webbrowser
    monkeypatch.setattr(webbrowser, "open", _open)
    return {"events": events, "set": behaviour}


def test_linux_is_the_browser_and_the_others_are_the_window(monkeypatch):
    """The decision belongs to the platform, so it is checked per platform."""
    for platform, expected in (("linux", True), ("darwin", False), ("win32", False)):
        monkeypatch.setattr(launcher.sys, "platform", platform)
        assert launcher._use_browser() is expected, platform


def test_the_browser_opens_only_after_the_server_answers(browser_steps):
    """Opening the address first shows the person a connection error."""
    launcher._run_in_browser(Path("."), 8765)

    assert browser_steps["events"] == ["bootstrap", "model", "server", "lock", "port", "browser", "wait"]


def test_a_server_that_never_answers_opens_no_browser(browser_steps):
    browser_steps["set"]["answers"] = False

    launcher._run_in_browser(Path("."), 8765)

    assert "browser" not in browser_steps["events"]
    assert "wait" not in browser_steps["events"]


@pytest.mark.parametrize("outcome", [False, RuntimeError("no display")])
def test_a_browser_that_will_not_open_does_not_stop_the_server(browser_steps, outcome):
    """The address stays in the log; the server keeps serving it."""
    browser_steps["set"]["browser"] = outcome

    launcher._run_in_browser(Path("."), 8765)

    assert browser_steps["events"][-2:] == ["browser", "wait"]


def _patch_main_prelude(monkeypatch, home: Path, events: list[str]) -> None:
    """Neutralise what main() does before choosing the path.

    Args:
        monkeypatch: the pytest fixture.
        home: a temporary directory standing in for ~/.spendifai.
        events: the list the replaced steps append their names to.
    """
    monkeypatch.setattr(launcher, "_SPENDIFAI_HOME", home)
    monkeypatch.setattr(launcher, "_kill_previous_instance", lambda: None)
    monkeypatch.setattr(launcher, "_resolve_app_dir", lambda: Path("."))
    monkeypatch.setattr(launcher, "_get_free_port", lambda: 8765)
    monkeypatch.setattr(launcher, "_cleanup", lambda: events.append("cleanup"))
    monkeypatch.setattr(launcher, "_run_in_browser", lambda app_dir, port: events.append("browser path"))


def test_on_linux_main_never_touches_the_window(monkeypatch, tmp_path):
    """With webview unusable, as it is in the Linux bundle."""
    events: list[str] = []
    _patch_main_prelude(monkeypatch, tmp_path, events)
    monkeypatch.setattr(launcher.sys, "platform", "linux")
    monkeypatch.setattr(launcher, "webview", None)

    launcher.main()

    assert events == ["browser path", "cleanup"]


def test_elsewhere_a_missing_window_library_is_still_fatal(monkeypatch, tmp_path):
    """macOS and Windows have no browser path: failing loudly is right there."""
    events: list[str] = []
    _patch_main_prelude(monkeypatch, tmp_path, events)
    monkeypatch.setattr(launcher.sys, "platform", "darwin")
    monkeypatch.setattr(launcher, "webview", None)

    with pytest.raises(RuntimeError, match="native window"):
        launcher.main()
    assert "browser path" not in events


def test_the_server_listens_on_the_loopback_only(monkeypatch, tmp_path):
    """Unset, Streamlit binds 0.0.0.0 and the ledger is open to the network."""
    captured: dict = {}

    class _Recorder:
        """Captures the command instead of starting a process.

        Attributes:
            pid: a fake process id, read by the caller.
        """

        pid = 4242

        def __init__(self, cmd, **kwargs):
            captured["cmd"] = cmd

    monkeypatch.setattr(launcher.subprocess, "Popen", _Recorder)
    monkeypatch.setattr(launcher, "_LOG_DIR", tmp_path)
    launcher._start_streamlit(8765, tmp_path)
    launcher._procs.clear()

    cmd = captured["cmd"]
    assert "--server.address" in cmd, "no bind address: Streamlit listens on every interface"
    assert cmd[cmd.index("--server.address") + 1] == "127.0.0.1"
