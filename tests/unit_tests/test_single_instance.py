"""The single-instance guard: a second start asks the first GUI to show itself."""

import subprocess
import sys
from uuid import uuid4

import pytest

pytest.importorskip("PySide6")

from pypts.hmi.gui.single_instance import (
    InstanceServer,
    server_name,
    show_running_instance,
)


def a_unique_name() -> str:
    """Never the real one: a PyPTS open on this machine must not answer a test."""
    return f"pypts-test-{uuid4().hex}"


def test_the_server_name_is_per_user_and_safe():
    name = server_name()
    assert name.startswith("pypts-gui-")
    assert all(ch.isalnum() or ch in "-_" for ch in name)


def test_with_nobody_listening_a_start_goes_ahead(qapp):
    assert show_running_instance(a_unique_name()) is False


def test_a_second_start_asks_the_running_gui_to_show(qtbot):
    # The second start in a process of its own, as it really is: in this one its
    # blocking calls would hold up the very event loop the server answers on.
    name = a_unique_name()
    server = InstanceServer(name)
    assert server.listen()
    code = (
        "import sys\n"
        "from pypts.hmi.gui.single_instance import show_running_instance\n"
        f"sys.exit(0 if show_running_instance({name!r}) else 1)\n"
    )
    try:
        with qtbot.waitSignal(server.show_requested, timeout=20000):
            second_start = subprocess.Popen([sys.executable, "-c", code])
        assert second_start.wait(timeout=20) == 0
    finally:
        server.close()


def test_after_the_gui_closes_a_start_goes_ahead(qtbot):
    name = a_unique_name()
    server = InstanceServer(name)
    assert server.listen()
    server.close()
    assert show_running_instance(name) is False
