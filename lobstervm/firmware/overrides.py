"""Device tree parameters: the ``__overrides__`` node and ``dtparam`` values.

Rules: "Device Tree parameters" in
https://github.com/raspberrypi/documentation/blob/master/documentation/asciidoc/computers/configuration/reference.adoc
and, for what the prose does not say (lookup edge cases, value words), a port
of ``dtoverlay_extract_override`` and ``dtoverlay_override_one_target`` from
https://github.com/raspberrypi/utils/blob/master/dtmerge/dtoverlay.c
"""
import re
from dataclasses import dataclass

from .errors import FirmwareError
from .fdt import NO_PHANDLES

STRING, BOOLEAN, INVERTED, BYTES, INTEGER, FRAGMENTS = range(6)
SEPARATORS = ".;:#?![{="
INTEGER_SIZES = {".": 1, ";": 2, ":": 4, "#": 8}
FLAG_TYPES = {"?": BOOLEAN, "!": INVERTED, "[": BYTES}
TRUE_WORDS = ("y", "yes", "on", "true", "down")
FALSE_WORDS = ("n", "no", "off", "false")
STATUS_OKAY = ("y", "yes", "on", "true", "enable", "1")
STATUS_DISABLED = ("n", "no", "off", "false", "0")
NUMBER = re.compile(r"\s*([+-]?)(0[xX][0-9a-fA-F]+|0[0-7]*|[1-9][0-9]*)")
FRAGMENT_OPS = re.compile(r"([+\-=!])(0[xX][0-9a-fA-F]+|[0-9]+)")
ESCAPES = {"a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t",
           "v": "\v", "\\": "\\", "'": "'", '"': '"'}
MAX_BYTE_STRING = 32
#: Bounds on one parameter; the longest one shipped is 360 bytes.
MAX_OFFSET = 4096
MAX_DECLARATION = 4096


@dataclass
class Target:
    kind: int
    phandle: int
    prop: str
    value: str
    offset: int = 0
    size: int = 0


def _nul(data, start):
    end = data.find(b"\0", start)
    if end < 0:
        raise FirmwareError("damaged __overrides__ entry (string has no end)")
    return end


def _cell(data, position):
    if position + 4 > len(data):
        raise FirmwareError("damaged __overrides__ entry (cell is cut off)")
    return int.from_bytes(data[position:position + 4], "big")


def _text(raw):
    return raw.decode("utf-8", "surrogateescape")


def _span(data, start, stops):
    end = start
    while end < len(data) and data[end] != 0 and data[end] not in stops:
        end += 1
    return end


def _immediate(data, position):
    """One value of a lookup table: a cell, a quoted string or a plain string."""
    if position + 1 < len(data) and data[position] == 0:
        return str(_cell(data, position + 1)), position + 5
    if data[position:position + 1] == b"'":
        end = data.find(b"'", position + 1)
        if end < 0 or b"\0" in data[position + 1:end]:
            raise FirmwareError("damaged __overrides__ lookup (unterminated quote)")
        value, position = data[position + 1:end], end + 1
    else:
        end = _span(data, position, b",}")
        value, position = data[position:end], end
    if data[position:position + 1] == b",":
        position += 1
    return _text(value), position


def _lookup_entry(data, position, key):
    """One ``key[=value]``: ``(kind, value, next)``; kind 2 is the default."""
    end = _span(data, position, b"=,}")
    name = data[position:end]
    separator = data[end:end + 1]
    kind = 1 if name and _text(name) == key else \
        2 if not name and separator not in (b"", b"\0") else 0
    if separator == b"=":
        value, end = _immediate(data, end + 1)
    else:
        value, end = key, end + (separator == b",")
    return kind, value, end


def _lookup(data, position, key):
    """Translate ``key`` through the table starting at ``position``."""
    found, result = 0, ""
    while position < len(data) and data[position] not in (0, ord("}")):
        kind, value, following = _lookup_entry(data, position, key)
        if following <= position:
            raise FirmwareError("damaged __overrides__ lookup")
        if kind and found != 1 and (kind == 1 or not found):
            found, result = kind, value
        position = following
    if not found:
        raise FirmwareError(f"{key!r} is not one of the allowed values")
    if position >= len(data):
        return result, position
    if data[position] == 0:
        raise FirmwareError("damaged __overrides__ lookup (no closing brace)")
    return result, position + 2


def _shape(text):
    """``(kind, property, offset, size)`` from a target declaration."""
    end = next((i for i, c in enumerate(text) if c in SEPARATORS), len(text))
    name, separator = text[:end], text[end:end + 1]
    if separator in FLAG_TYPES:
        return FLAG_TYPES[separator], name, 0, 0
    if separator in INTEGER_SIZES:
        digits = re.match(r"-?[0-9]*", text[end + 1:]).group()
        offset = int(digits) if digits.strip("-") else 0
        if not 0 <= offset <= MAX_OFFSET:
            raise FirmwareError(f"damaged __overrides__ offset in {text!r}")
        return INTEGER, name, offset, INTEGER_SIZES[separator]
    return STRING, name, 0, 0


def _literal(data, position, kind, literal):
    """The value of a ``prop=literal`` declaration and the new position."""
    if kind not in (STRING, BYTES) and not literal:
        return str(_cell(data, position)), position + 4
    if kind == STRING and not literal and position < len(data):
        end = _nul(data, position)
        return _text(data[position:end]), end + 1
    return literal, position


def _target(data, position, value):
    """Decode the target at ``position``: ``(Target, next position)``."""
    phandle = _cell(data, position)
    start = position + 4
    end = _nul(data, start)
    text, position = _text(data[start:end]), end + 1
    if phandle == 0:
        return Target(FRAGMENTS, 0, text, value), position
    kind, name, offset, size = _shape(text)
    mark = re.search("[={]", text)
    if mark and mark.group() == "=":
        value, position = _literal(data, position, kind, text[mark.end():])
    elif mark:
        table = start + len(text[:mark.end()].encode("utf-8", "surrogateescape"))
        value, position = _lookup(data, table, value)
    if kind == STRING and name == "status":
        value = "okay" if value in STATUS_OKAY else \
            "disabled" if value in STATUS_DISABLED else value
    return Target(kind, phandle, name, value, offset, size), position


def number(value, kind=INTEGER):
    """The integer meaning of a parameter value (``on``, ``0x50``, ``up``...)."""
    match = NUMBER.fullmatch(value)
    if match:
        digits = match.group(2)
        base = 16 if digits[1:2] in ("x", "X") else 8 if digits[0] == "0" else 10
        return int(digits, base) * (-1 if match.group(1) == "-" else 1)
    if not value or value in FALSE_WORDS:
        return 0
    if value in TRUE_WORDS:
        return 1
    if value == "up":
        return 2
    if kind == FRAGMENTS:
        return 1
    raise FirmwareError(f"invalid value {value!r}")


def _unescape(value):
    def replace(match):
        body = match.group(1)
        if body[0] == "x" and len(body) == 3:
            return chr(int(body[1:], 16))
        if body[0] in "01234567":
            return chr(int(body, 8) & 0xFF)
        if body not in ESCAPES:
            raise FirmwareError(f"invalid escape in {value!r}")
        return ESCAPES[body]
    return re.sub(r"\\(x[0-9a-fA-F]{2}|[0-7]{1,3}|.|$)", replace, value)


def _set_string(node, prop, value):
    value = _unescape(value)
    raw = value.encode("utf-8", "surrogateescape") + b"\0"
    old = node.props.get(prop, b"")
    if prop == "bootargs" and old.rstrip(b"\0"):
        node.set(prop, old[:-1] + b" " + raw)
    elif prop == "name":
        node.rename(value)
    else:
        node.set(prop, raw)


def _set_bytes(node, prop, value):
    digits = re.sub(r"[: \t]", "", value)
    if len(digits) % 2 or re.search("[^0-9a-fA-F]", digits) \
            or len(digits) > MAX_BYTE_STRING * 2:
        raise FirmwareError(f"invalid byte string {value!r}")
    node.set(prop, bytes.fromhex(digits))


def _set_integer(node, target):
    amount = number(target.value) % (1 << 64)
    raw = (amount % (1 << (8 * target.size))).to_bytes(target.size, "big")
    old = node.props.get(target.prop, b"")
    end = target.offset + target.size
    new = bytearray(old.ljust(end, b"\0"))
    new[target.offset:end] = raw
    # "reg" is never created or extended: it may only name the node address.
    if len(old) >= end or target.prop != "reg":
        node.set(target.prop, new)
    if target.prop == "reg" and target.offset == 0 and "@" in node.name:
        node.rename(f"{node.name.split('@')[0]}@{amount & 0xFFFFFFFF:x}")


def _set_boolean(node, target):
    if bool(number(target.value)) != (target.kind == INVERTED):
        node.set(target.prop, b"")
    else:
        node.props.pop(target.prop, None)


def _switch_fragments(tree, target):
    """``+n -n =n !n``: rename ``__overlay__`` and ``__dormant__``."""
    truth = number(target.value, FRAGMENTS) != 0
    position = 0
    while position < len(target.prop):
        match = FRAGMENT_OPS.match(target.prop, position)
        if not match:
            raise FirmwareError(f"invalid fragment operation {target.prop!r}")
        operation, index = match.group(1), int(match.group(2), 0)
        active = {"+": True, "-": False, "=": truth, "!": not truth}[operation]
        fragment = tree.root.children.get(f"fragment@{index}") \
            or tree.root.children.get(f"fragment-{index}")
        if fragment is None:
            raise FirmwareError(f"fragment {index} not found")
        old, new = ("__dormant__", "__overlay__") if active \
            else ("__overlay__", "__dormant__")
        if old in fragment.children:
            fragment.children[old].rename(new)
        position = match.end()


def _apply(tree, nodes, target):
    if target.kind == FRAGMENTS:
        _switch_fragments(tree, target)
        return
    node = nodes.get(target.phandle)
    if node is None:
        raise FirmwareError(f"parameter target (phandle {target.phandle}) not found")
    if target.kind == STRING:
        _set_string(node, target.prop, target.value)
    elif target.kind == BYTES:
        _set_bytes(node, target.prop, target.value)
    elif target.kind == INTEGER:
        _set_integer(node, target)
    else:
        _set_boolean(node, target)


def has_override(tree, name):
    node = tree.root.children.get("__overrides__")
    return node is not None and name in node.props


def apply_override(tree, name, value):
    """Apply parameter ``name`` of ``tree``'s ``__overrides__`` with ``value``."""
    data = tree.root.children["__overrides__"].props[name]
    if len(data) > MAX_DECLARATION:
        raise FirmwareError(f"the declaration of parameter {name} is too large")
    nodes = {node.phandle: node for node in tree.root.walk()
             if node.phandle not in NO_PHANDLES}
    position = 0
    while position < len(data):
        target, position = _target(data, position, value)
        _apply(tree, nodes, target)
