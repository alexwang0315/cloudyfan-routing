"""The ids of messages a client already acknowledged, so a redelivery is not handled twice.

With a file, the ids survive a restart: each acknowledgement appends one line, and the file is
rewritten with only the newest ids once it holds twice as many lines as are remembered. A line cut
short by a crash is dropped on load; at worst that message is handed to the handler once more,
which is what happens without a file at all.
"""
import os
import re
import threading
from collections import OrderedDict
from pathlib import Path

REMEMBERED = 10_000
_ID = re.compile(r'[0-9a-f]{32}')


class AckedIds:
    def __init__(self, path=None, *, limit=REMEMBERED):
        self._ids = OrderedDict()
        self._path = Path(path).expanduser() if path else None
        self._limit = limit
        self._lines = 0
        self._lock = threading.Lock()
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if self._path.exists():
            text = self._path.read_text(encoding='ascii', errors='replace')
            for line in text.splitlines():
                self._lines += 1
                if _ID.fullmatch(line):
                    self._remember(line)
            if text and not text.endswith('\n'):
                self._rewrite()  # the next append would otherwise land on the cut line

    def __contains__(self, message_id):
        return message_id in self._ids

    def __len__(self):
        return len(self._ids)

    def add(self, message_id):
        with self._lock:
            if message_id in self._ids:
                return
            self._remember(message_id)
            if self._path is None:
                return
            if self._lines >= 2 * self._limit:
                self._rewrite()
            else:
                with open(self._path, 'a', encoding='ascii') as file:
                    file.write(message_id + '\n')
                self._lines += 1

    def _remember(self, message_id):
        self._ids[message_id] = None
        self._ids.move_to_end(message_id)
        while len(self._ids) > self._limit:
            self._ids.popitem(last=False)

    def _rewrite(self):
        staging = self._path.with_name(self._path.name + '.new')
        staging.write_text(''.join(item + '\n' for item in self._ids), encoding='ascii')
        os.replace(staging, self._path)
        self._lines = len(self._ids)
