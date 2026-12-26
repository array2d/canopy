import fcntl
import json
import os
import struct
import time
from pathlib import Path

import kvspace


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def key(collection, number):
    return f"/{collection}/@int64:{number}"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def lock_project(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(not directory.is_symlink() and directory.stat().st_mode & 0o077 == 0, "Project must be private")
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(descriptor)
        raise
    return descriptor


class Brain:
    def __init__(self, root: Path, number):
        self.number = number
        directory = root / ("principal" if number == 0 else f"worker-{number}")
        directory.mkdir(mode=0o700, exist_ok=True)
        require(not directory.is_symlink() and directory.stat().st_mode & 0o077 == 0, "Private store required")
        self.space = kvspace.KVSpace(f"shm://{directory}/space")
        self.events = []
        self.published = {}
        self.state = {}
        while True:
            record = self.space.get(key("events", len(self.events) + 1))
            if record is None:
                break
            self.index(self.decode(record))
        for path in self.published:
            self.read(path)

    @staticmethod
    def decode(record):
        length = struct.unpack_from("<Q", record)[0]
        return json.loads(record[16:16 + length])

    def read(self, path):
        require(path in self.published, "Unpublished key")
        return self.decode(self.space.get(path))

    def index(self, event):
        self.events.append(event)
        self.state.update(event["changes"])
        for path in event["keys"]:
            require(path not in self.published, "Duplicate publication")
            self.published[path] = event["sequence"]

    def write(self, path, value):
        self.space.set(path, encode(value).encode(), struct.pack("<BH", 1, 11) + b"string/utf8")

    def commit(self, action, values=None, *, usage=None, command=None, **changes):
        values = values or {}
        require(self.published.keys().isdisjoint(values), "Immutable record")
        sequence = len(self.events) + 1
        event = dict(sequence=sequence, time=time.time_ns() // 1000, brain=self.number,
                     action=action, keys=list(values), changes=changes, usage=usage, command=command)
        for path, value in values.items():
            self.write(path, value)
        self.write(key("events", sequence), event)
        self.index(event)
        return event

    def entries(self, prefix):
        return [path for path in self.published if path.startswith(prefix)]
