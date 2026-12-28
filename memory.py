import ctypes
import fcntl
import json
import os
import re
import sys
import time
from pathlib import Path

import kvspace


def configure_storage():
    global new_character_value
    kvspace.configure(os.environ["KVSPACE_LIBRARY_DIR"])
    extension = ".dylib" if sys.platform == "darwin" else ".so"
    library = Path(os.environ["KVLANG_XVALUE_LIBRARY_DIR"]) / f"libkvlang_xvalue{extension}"
    new_character_value = ctypes.CDLL(str(library.resolve())).kvlangXvalueNewChar
    new_character_value.argtypes = (ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p)
    new_character_value.restype = ctypes.c_void_p


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def key(collection, number):
    return f"/{collection}/@int64:{number}"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def identifier(name):
    return type(name) is str and name.isidentifier() and name not in ("rwfunc", "inplace")


def parameter(name):
    return type(name) is str and identifier(name.removesuffix("/"))


def task_signature(name, reads, writes, inplace):
    require(identifier(name), "请用中文或其他有效标识符命名任务")
    require(1 <= len(writes) <= 8 and len(reads) + len(inplace) <= 8, "任务需要 1 至 8 个写参，最多 8 个输入")
    names = reads + writes
    require(all(map(parameter, names)), "参数应为标识符，目录参数以 / 结尾")
    require(len({item.removesuffix("/") for item in names}) == len(names),
            "参数名不可重复，同一参数读写只在右侧声明一次 inplace")
    outputs = [("inplace " if item in inplace else "") + item for item in writes]
    signature = f"rwfunc {name}({', '.join(reads)}) -> ({', '.join(outputs)})"
    return dict(signature=signature, reads=reads, writes=writes, inplace=inplace)


def parse_signature(signature):
    require(type(signature) is str, "任务签名必须是文本")
    match = re.fullmatch(r"rwfunc\s+(\w+)\s*\(([^()]*)\)\s*->\s*\(([^()]*)\)", signature.strip())
    require(match, "签名格式为 rwfunc 函数名(读参, 目录/) -> (写参, inplace 进度)")
    name, left, right = match.groups()
    reads = [item.strip() for item in left.split(",")] if left.strip() else []
    outputs = [item.strip().split() for item in right.split(",")]
    require(all(len(item) == 1 or len(item) == 2 and item[0] == "inplace" for item in outputs),
            "写参应为参数名或 inplace 参数名")
    return task_signature(name, reads, [item[-1] for item in outputs], [item[-1] for item in outputs if len(item) == 2])


def leaves(root, value):
    if not root.endswith("/"):
        require(type(value) is str and value.strip(), f"{root} 需要非空文本")
        return {root: value}
    require(type(value) is list and value, f"{root} 需要至少一个子路径")
    result = {}
    for entry in value:
        require(type(entry) is dict and entry.keys() == {"path", "text"}, "目录项需要 path 和 text")
        path = entry["path"]
        require(type(path) is str and all(re.fullmatch(r"[\w-]+(?:\.[\w-]+)*", part) for part in path.split("/")),
                "目录项必须使用相对路径，如 灯塔/明信片")
        require(root + path not in result, f"子路径重复 {path}")
        result.update(leaves(root + path, entry["text"]))
    for path in result:
        parts = path.split("/")
        require(all("/".join(parts[:end]) not in result for end in range(1, len(parts))), "子路径不能同时是文件和目录")
    return result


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
    def __init__(self, directory: Path, number):
        self.number = number
        directory.mkdir(mode=0o700, exist_ok=True)
        require(not directory.is_symlink() and directory.stat().st_mode & 0o077 == 0, "Private store required")
        self.space = kvspace.KVSpace(f"shm://{directory}/space")
        self.events = []
        self.published = {}
        self.state = {}
        while True:
            try:
                event = self.space.xvalue(key("events", len(self.events) + 1))
            except FileNotFoundError:
                break
            self.index(json.loads(bytes(event.body)))
        for path in self.published:
            self.read(path)

    def record(self, path):
        require(path in self.published, "Unpublished key")
        return self.space.xvalue(path)

    def read(self, path):
        body = bytes(self.record(path).body)
        if path.startswith(("/arguments/", "/results/")):
            return body.decode()
        return json.loads(body)

    def argument_paths(self, path):
        if not path.endswith("/"):
            return [path]
        entries = self.entries(path)
        require(entries, f"引用的目录为空或不存在 {path}")
        return entries

    def copy_argument(self, source, destination):
        return {destination + path[len(source):]: self.record(path) for path in self.argument_paths(source)}

    def argument(self, path):
        if not path.endswith("/"):
            return self.read(path)
        return [dict(path=entry[len(path):], text=self.read(entry)) for entry in self.argument_paths(path)]

    def source_paths(self, sources):
        inputs = self.state["task"]["inputs"]
        result = []
        for source in sources:
            path = inputs.get(source, source)
            result.extend(self.argument_paths(path))
        return result

    def expand(self, item):
        if type(item) is dict and "results" in item:
            return dict(item, outputs={name: self.argument(path) for name, path in item["results"].items()})
        return item

    def index(self, event):
        self.events.append(event)
        self.state.update(event["changes"])
        for path in event["keys"]:
            require(path not in self.published, "Duplicate publication")
            self.published[path] = event["sequence"]

    def write(self, path, value):
        if isinstance(value, kvspace.Xvalue):
            attributes = bytes(value)[kvspace.KVSPACE_XVALUE_HEAD_LEN + value.body_length:]
            self.space.set(path, value.body, attributes, value.storage)
            return
        text = value if path.startswith(("/arguments/", "/results/")) else encode(value)
        body = text.encode()
        require(new_character_value(self.space._connection.handle, path.encode(), body, len(body), b"[]char/utf8"),
                f"无法写入 XValue {path}")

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
