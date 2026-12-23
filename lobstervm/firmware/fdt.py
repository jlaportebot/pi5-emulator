"""Flattened device tree blobs: parse to a tree, change it, write it back.

Format: https://devicetree-specification.readthedocs.io/en/stable/flattened-format.html
``/memreserve/`` entries are kept. New properties and nodes go to the front of
their node, as libfdt (which the firmware uses) places them.
"""
import struct

from .errors import FirmwareError

MAGIC = 0xD00DFEED
HEADER = struct.Struct(">10I")
VERSION, LAST_COMPATIBLE = 17, 16
BEGIN_NODE, END_NODE, PROP, NOP, END = 1, 2, 3, 4, 9
MAX_BLOB_BYTES = 4 << 20
MAX_DEPTH = 64
MAX_NODES = 50000
MAX_RESERVE = 1024
#: The specification allows 31; a long name would be copied for every property.
MAX_PROPERTY_NAME = 255
NO_PHANDLES = (0, 0xFFFFFFFF)


PHANDLE_PROPS = ("phandle", "linux,phandle")


def u32(value):
    return (value & 0xFFFFFFFF).to_bytes(4, "big")


class _Phandles:
    """``{phandle: node}`` of a tree; the first node in tree order wins."""

    def __init__(self, root):
        self.nodes, self.highest = {}, 0
        for node in root.walk():
            self.add(node)

    def add(self, node):
        phandle = node.phandle
        if phandle not in NO_PHANDLES:
            self.nodes.setdefault(phandle, node)
            self.highest = max(self.highest, phandle)

    def move(self, node, before):
        if self.nodes.get(before) is node:
            del self.nodes[before]
        self.add(node)


class Node:
    def __init__(self, name, parent=None):
        self.name, self.parent = name, parent
        self.props, self.children = {}, {}
        #: Set on a root once somebody asked for a phandle.
        self.index = None

    @property
    def path(self):
        names, node = [], self
        while node.parent is not None:
            names.append(node.name)
            node = node.parent
        return "/" + "/".join(reversed(names))

    @property
    def phandle(self):
        value = self.props.get("phandle") or self.props.get("linux,phandle") or b""
        return int.from_bytes(value, "big") if len(value) == 4 else 0

    def set(self, name, value):
        before = self.phandle if name in PHANDLE_PROPS else None
        if name in self.props:
            self.props[name] = bytes(value)
        else:
            self.props = {name: bytes(value), **self.props}
        if before is not None:
            self._reindex(before)

    def remove(self, name):
        before = self.phandle if name in PHANDLE_PROPS else None
        self.props.pop(name, None)
        if before is not None:
            self._reindex(before)

    def _reindex(self, before):
        root = self
        while root.parent is not None:
            root = root.parent
        if root.index is not None:
            root.index.move(self, before)

    def string(self, name):
        """The first string of property ``name``, or ``None``."""
        value = self.props.get(name)
        return None if value is None else value.split(b"\0")[0].decode("utf-8", "replace")

    def child(self, name):
        """The child called ``name``; a name without ``@`` may omit the address."""
        found = self.children.get(name)
        if found is None and "@" not in name:
            found = next((c for n, c in self.children.items()
                          if n.split("@")[0] == name), None)
        return found

    def add(self, name):
        """The child ``name``, created in front of its siblings if missing."""
        if name not in self.children:
            self.children = {name: Node(name, self), **self.children}
        return self.children[name]

    def prepend(self, props, children):
        """Many :meth:`set` and :meth:`add` of names that are new, at once."""
        self.props = {**dict(reversed(list(props.items()))), **self.props}
        added = {name: Node(name, self) for name in reversed(list(children))}
        self.children = {**added, **self.children}

    def rename(self, name):
        parent = self.parent
        if parent is None or name == self.name:
            return
        if name in parent.children or "/" in name or "\0" in name:
            raise FirmwareError(f"cannot rename node {self.path} to {name!r}")
        parent.children = {name if child is self else key: child
                           for key, child in parent.children.items()}
        self.name = name

    def walk(self):
        stack = [self]
        while stack:
            node = stack.pop()
            yield node
            stack.extend(reversed(list(node.children.values())))

    def clone(self, parent=None):
        copy = Node(self.name, parent)
        copy.props = dict(self.props)
        copy.children = {k: c.clone(copy) for k, c in self.children.items()}
        return copy


class Tree:
    def __init__(self, root=None, reserve=(), boot_cpu=0):
        self.root = root or Node("")
        self.reserve, self.boot_cpu = list(reserve), boot_cpu

    def clone(self):
        return Tree(self.root.clone(), self.reserve, self.boot_cpu)

    def find(self, path):
        """The node at ``path``; a relative path starts with an alias."""
        if not path.startswith("/"):
            alias, _, rest = path.partition("/")
            aliases = self.root.children.get("aliases")
            target = aliases.string(alias) if aliases else None
            if not target or not target.startswith("/"):
                return None
            path = f"{target}/{rest}"
        node = self.root
        for part in path.split("/"):
            if part and node is not None:
                node = node.child(part)
        return node

    def _index(self):
        """Built once; :meth:`Node.set` and :meth:`Node.remove` keep it current."""
        if self.root.index is None:
            self.root.index = _Phandles(self.root)
        return self.root.index

    def phandles(self):
        return self._index().nodes

    def by_phandle(self, phandle):
        return self.phandles().get(phandle)

    def max_phandle(self):
        return self._index().highest

    @classmethod
    def parse(cls, data):
        header = _header(data)
        total, struct_at, strings_at, reserve_at = header[1:5]
        boot_cpu, strings_size, struct_size = header[7:10]
        data = bytes(data[:total])
        strings = data[strings_at:strings_at + strings_size]
        block = data[struct_at:struct_at + struct_size]
        return cls(_parse_struct(block, strings), _parse_reserve(data, reserve_at),
                   boot_cpu)

    def to_bytes(self):
        strings, offsets, block = bytearray(), {}, bytearray()
        _write_node(self.root, block, strings, offsets)
        block += u32(END)
        reserve = b"".join(struct.pack(">QQ", *pair) for pair in self.reserve + [(0, 0)])
        struct_at = HEADER.size + len(reserve)
        strings_at = struct_at + len(block)
        header = HEADER.pack(MAGIC, strings_at + len(strings), struct_at, strings_at,
                             HEADER.size, VERSION, LAST_COMPATIBLE, self.boot_cpu,
                             len(strings), len(block))
        return header + reserve + bytes(block) + bytes(strings)


def _header(data):
    if len(data) < HEADER.size:
        raise FirmwareError("device tree blob is too short")
    header = HEADER.unpack_from(data)
    magic, total, struct_at, strings_at, reserve_at = header[:5]
    strings_size, struct_size = header[8:10]
    if magic != MAGIC or header[6] > VERSION or header[5] < LAST_COMPATIBLE:
        raise FirmwareError("not a device tree blob this reader understands")
    if total > min(len(data), MAX_BLOB_BYTES) or reserve_at < HEADER.size \
            or struct_at + struct_size > total or strings_at + strings_size > total \
            or struct_at % 4 or reserve_at > total:
        raise FirmwareError("damaged device tree blob (bad size or offsets)")
    return header


def _parse_reserve(data, offset):
    pairs = []
    while offset + 16 <= len(data) and len(pairs) <= MAX_RESERVE:
        pair = struct.unpack_from(">QQ", data, offset)
        if pair == (0, 0):
            return pairs
        pairs.append(pair)
        offset += 16
    raise FirmwareError("damaged device tree blob (reserve map has no end)")


def _text(data, start):
    end = data.find(b"\0", start)
    if start >= len(data) or end < 0:
        raise FirmwareError("damaged device tree blob (string runs past its block)")
    return data[start:end].decode("utf-8", "surrogateescape"), end + 1


class _Parser:
    def __init__(self, block, strings):
        self.block, self.strings, self.position = block, strings, 0
        self.root, self.stack, self.nodes = None, [], 0

    def word(self):
        if self.position + 4 > len(self.block):
            raise FirmwareError("damaged device tree blob (structure is cut off)")
        value = int.from_bytes(self.block[self.position:self.position + 4], "big")
        self.position += 4
        return value

    def align(self, position):
        self.position = (position + 3) & ~3

    def begin(self):
        name, end = _text(self.block, self.position)
        self.align(end)
        self.nodes += 1
        parent = self.stack[-1] if self.stack else None
        if len(self.stack) >= MAX_DEPTH or self.nodes > MAX_NODES \
                or (parent is None and self.root is not None) \
                or (parent is not None and name in parent.children):
            raise FirmwareError("damaged device tree blob (node nesting or names)")
        node = Node(name, parent)
        if parent is None:
            self.root = node
        else:
            parent.children[name] = node
        self.stack.append(node)

    def prop(self):
        length, name_at = self.word(), self.word()
        value = self.block[self.position:self.position + length]
        if not self.stack or len(value) != length:
            raise FirmwareError("damaged device tree blob (bad property)")
        self.align(self.position + length)
        end = self.strings.find(b"\0", name_at, name_at + MAX_PROPERTY_NAME + 1)
        if end < 0:
            raise FirmwareError("damaged device tree blob (property name runs on "
                                f"past {MAX_PROPERTY_NAME} bytes)")
        name = self.strings[name_at:end].decode("utf-8", "surrogateescape")
        self.stack[-1].props[name] = value


def _parse_struct(block, strings):
    parser = _Parser(block, strings)
    while True:
        token = parser.word()
        if token == BEGIN_NODE:
            parser.begin()
        elif token == PROP:
            parser.prop()
        elif token == END_NODE and parser.stack:
            parser.stack.pop()
        elif token == END and parser.root is not None and not parser.stack:
            return parser.root
        elif token != NOP:
            raise FirmwareError("damaged device tree blob (unexpected token)")


def _padded(data):
    return data + bytes(-len(data) % 4)


def _write_node(node, block, strings, offsets):
    block += u32(BEGIN_NODE)
    block += _padded(node.name.encode("utf-8", "surrogateescape") + b"\0")
    for name, value in node.props.items():
        if name not in offsets:
            offsets[name] = len(strings)
            strings += name.encode("utf-8", "surrogateescape") + b"\0"
        block += u32(PROP) + u32(len(value)) + u32(offsets[name]) + _padded(value)
    for child in node.children.values():
        _write_node(child, block, strings, offsets)
    block += u32(END_NODE)
