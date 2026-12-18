from .quartz import DryRunBackend
from .windows import WindowsBackend


def make_input_backend(live: bool):
    return WindowsBackend() if live else DryRunBackend()
