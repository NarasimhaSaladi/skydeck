"""A plain record of each session, kept on this PC only.

One JSON object per line, one file per day, next to the settings: what the
microphone heard and how it was judged, every request, every engine line and
how each task ended. It answers "why did it do that?" after the fact.
"""

import json
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

KEEP_DAYS = 14


class Journal:
    def __init__(self, folder):
        self.folder = Path(folder) if folder else None
        self.lock = threading.Lock()
        self.started = time.monotonic()
        self.pruned = False

    def file(self):
        return self.folder / f"{datetime.now():%Y-%m-%d}.jsonl"

    def write(self, kind, **data):
        """Never raises: a full disk or a locked file must not stop a task."""
        if self.folder is None:
            return
        row = {"at": datetime.now().isoformat(timespec="milliseconds"), "kind": kind, **data}
        try:
            with self.lock:
                self.folder.mkdir(parents=True, exist_ok=True)
                if not self.pruned:
                    self.pruned = True
                    old = f"{datetime.now() - timedelta(days=KEEP_DAYS):%Y-%m-%d}"
                    for path in self.folder.glob("*.jsonl"):
                        if path.stem < old:
                            path.unlink(missing_ok=True)
                with self.file().open("a", encoding="utf-8") as out:
                    out.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass
