from __future__ import annotations


from .events import OSEvent

OUR_TAG = 0x05C7D1FE  # "freefall" marker in kCGEventSourceUserData


class DryRunBackend:
    """Records events instead of posting them. Injects nothing."""

    name = "dry-run"

    def __init__(self) -> None:
        self.posted: list[OSEvent] = []

    def post(self, e: OSEvent) -> None:
        self.posted.append(e)
