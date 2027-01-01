"""Import this first in a test: what the code under test logs goes to a temporary folder, not ~/.local/state."""
import atexit
import os
import shutil
import tempfile

_STATE = tempfile.mkdtemp(prefix="oma-use-test-state.")
os.environ["XDG_STATE_HOME"] = _STATE
os.environ.pop("HYPRLAND_INSTANCE_SIGNATURE", None)  # nor does a test ask the desktop it runs on
os.environ["OMA_USE_NO_NOTIFY"] = "1"  # nor put a card on it: a stand-in run's "needs approval" stayed on a real screen
atexit.register(shutil.rmtree, _STATE, ignore_errors=True)
