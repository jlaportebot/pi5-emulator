"""Apply a ``.dtbo`` to a base tree the way the firmware does.

Rules: "Device Tree overlays" and "The overlay map file" in
https://github.com/raspberrypi/documentation/blob/master/documentation/asciidoc/computers/configuration/reference.adoc
The order of work, the handling of phandles, ``__symbols__``/``__exports__``,
fragments that target the overlay itself and appending to ``bootargs`` are a
port of https://github.com/raspberrypi/utils/blob/master/dtmerge/dtoverlay.c
(``dtmerge`` and the firmware share it; libfdt's ``fdtoverlay`` differs).
An unknown or invalid parameter is reported and skipped; ``dtmerge`` gives up
on the whole overlay there, and what the firmware does is not documented.
"""
import itertools

from .errors import FirmwareError
from .fdt import MAX_NODES, NO_PHANDLES, PHANDLE_PROPS, u32
from .overrides import apply_override, has_override

PLATFORM = "bcm2712"
FRAGMENT_PREFIXES = ("fragment@", "fragment-")
SKIPPED_PROPS = ("name", "dtoverlay,preserve-phandle")


def remap(overlay_map, name):
    """``(file name, parameters)`` for ``name`` according to ``overlay_map.dtb``."""
    entry = overlay_map.root.children.get(name) if overlay_map else None
    if entry is None:
        return name, []
    target = entry.string(PLATFORM)
    if target is not None:
        new, _, rest = (target or name).partition(",")
        return new or name, split_params(rest)
    if entry.string("renamed"):
        return entry.string("renamed"), []
    if "deprecated" in entry.props:
        raise FirmwareError(f"overlay {name} is deprecated: {entry.string('deprecated')}")
    raise FirmwareError(f"overlay {name} is not supported on {PLATFORM}")


def split_params(text):
    """``a=1,b`` as ``[("a", "1"), ("b", "true")]``."""
    pairs = []
    for item in text.split(","):
        name, equals, value = item.partition("=")
        if name.strip():
            pairs.append((name.strip(), value.strip() if equals else "true"))
    return pairs


def _fixup_location(tree, entry):
    """The node, property and offset of a ``path:property:offset`` string."""
    try:
        path, prop, offset = entry.split(":")
        offset = int(offset)
    except ValueError:
        raise FirmwareError(f"damaged overlay fixup {entry!r}") from None
    node = tree.find(path)
    if node is None or prop not in node.props:
        raise FirmwareError(f"overlay fixup points nowhere: {entry}")
    return node, prop, offset


def _patch(node, prop, offset, value=None, add=0):
    old = node.props.get(prop, b"")
    if not 0 <= offset <= len(old) - 4:
        raise FirmwareError(f"overlay fixup outside {node.path}:{prop}")
    if value is None:
        value = int.from_bytes(old[offset:offset + 4], "big") + add
    node.set(prop, old[:offset] + u32(value) + old[offset + 4:])


def _symbol_target(base, label):
    """The base node behind a ``__fixups__`` label (or path)."""
    path = label
    if not label.startswith("/"):
        symbols = base.root.children.get("__symbols__")
        path = symbols.string(label) if symbols else None
    node = base.find(path) if path else None
    if node is None:
        raise FirmwareError(f"the base device tree has no label {label!r}")
    return node


def _resolve_fixups(base, overlay, last):
    """Point the overlay's references at base nodes; returns the last phandle."""
    fixups = overlay.root.children.get("__fixups__")
    for label, value in (fixups.props.items() if fixups else ()):
        target = _symbol_target(base, label)
        if target.phandle in NO_PHANDLES:
            last += 1
            target.set("phandle", u32(last))
        for entry in value.decode("utf-8", "replace").split("\0")[:-1]:
            _patch(*_fixup_location(overlay, entry), value=target.phandle)
    return last


def _relocate_local(overlay, increment):
    """Move the overlay's own phandles above those of the base."""
    for node in overlay.root.walk():
        for prop in PHANDLE_PROPS:
            if prop in node.props:
                _patch(node, prop, 0, add=increment)
    local = overlay.root.children.get("__local_fixups__")
    pairs = [(local, overlay.root)] if local else []
    while pairs:
        fix, node = pairs.pop()
        for prop, offsets in fix.props.items():
            for at in range(0, len(offsets) - 3, 4):
                offset = int.from_bytes(offsets[at:at + 4], "big")
                _patch(node, prop, offset, add=increment)
        for name, child in fix.children.items():
            if name not in node.children:
                raise FirmwareError(f"overlay __local_fixups__ names no node: {name}")
            pairs.append((child, node.children[name]))


def resolve(base, overlay):
    """Fix up both trees' phandles; returns the highest one in use afterwards."""
    base_last = base.max_phandle()
    overlay_last = overlay.max_phandle()
    base_last = _resolve_fixups(base, overlay, base_last)
    _relocate_local(overlay, base_last)
    return base_last + overlay_last


def _merge_node(target, source, depth=0):
    keep = depth > 0 or "dtoverlay,preserve-phandle" in source.props
    new = {}
    for name, value in source.props.items():
        if name in SKIPPED_PROPS or (not keep and name in PHANDLE_PROPS):
            continue
        old = target.props.get(name, b"")
        if name == "bootargs" and old.rstrip(b"\0"):
            value = old[:-1] + b" " + value
        if name in target.props or name in PHANDLE_PROPS:
            target.set(name, value)
        else:
            new[name] = value
    children = list(source.children.items())
    target.prepend(new, [n for n, _ in children if n not in target.children])
    for name, child in children:
        _merge_node(target.children[name], child, depth + 1)


def _fragments(overlay):
    return [n for name, n in overlay.root.children.items()
            if name.startswith(FRAGMENT_PREFIXES)]


def _target_of(tree, fragment):
    """The node in ``tree`` that ``fragment`` patches, or ``None``."""
    path = fragment.string("target-path")
    if path is not None:
        return tree.find(path)
    value = fragment.props.get("target", b"")
    return tree.by_phandle(int.from_bytes(value, "big")) if len(value) == 4 else None


def _check_size(tree):
    """Fragments copying into each other could otherwise grow without end."""
    if sum(1 for _ in itertools.islice(tree.root.walk(), MAX_NODES + 1)) > MAX_NODES:
        raise FirmwareError(f"overlay grows past {MAX_NODES} nodes")


def _merge_inside(overlay):
    """Apply the fragments that target a node of the overlay itself."""
    for fragment in _fragments(overlay):
        body = fragment.children.get("__overlay__")
        if body is None or "target-path" in fragment.props:
            continue
        target = _target_of(overlay, fragment)
        if target is not None:
            _merge_node(target, body.clone())
            body.rename("__dormant__")
            _check_size(overlay)


def _keep_exported_symbols(overlay):
    symbols = overlay.root.children.get("__symbols__")
    if symbols is None:
        return
    exports = overlay.root.children.get("__exports__")
    if exports is None:
        del overlay.root.children["__symbols__"]
        return
    symbols.props = {k: v for k, v in symbols.props.items() if k in exports.props}


def _rebase_paths(base, overlay, source, destination):
    """Copy label or alias paths, moving overlay paths to where they landed."""
    for name, value in source.props.items():
        parts = value.split(b"\0")[0].decode("utf-8", "replace").split("/", 3)
        if len(parts) < 3 or parts[0] or parts[2] != "__overlay__":
            destination.set(name, value)
            continue
        fragment = overlay.root.children.get(parts[1])
        target = _target_of(base, fragment) if fragment else None
        if target is None:
            continue
        rest = f"/{parts[3]}" if len(parts) > 3 else ""
        path = (target.path.rstrip("/") + rest) or "/"
        destination.set(name, path.encode() + b"\0")


def _merge_fragment(base, overlay, fragment):
    body = fragment.children.get("__overlay__")
    if body is None:
        return
    target = _target_of(base, fragment)
    if target is None:
        where = fragment.string("target-path") or "its target label"
        raise FirmwareError(f"overlay {fragment.name}: {where} is not in the base tree")
    if target.name == "aliases":
        _rebase_paths(base, overlay, body, target)
    else:
        _merge_node(target, body)


def merge(base, overlay):
    """Merge a resolved overlay into ``base``."""
    _keep_exported_symbols(overlay)
    _merge_inside(overlay)
    for name, node in list(overlay.root.children.items()):
        if name == "__symbols__":
            _rebase_paths(base, overlay, node, base.root.add("__symbols__"))
        elif name.startswith(FRAGMENT_PREFIXES):
            _merge_fragment(base, overlay, node)


def apply_params(base, params, warnings, overlay=None):
    """Apply each parameter to the overlay if it declares it, else to the base."""
    for name, value in params:
        tree = next((t for t in (overlay, base)
                     if t is not None and has_override(t, name)), None)
        if tree is None:
            warnings.append(f"unknown device tree parameter {name!r}")
            continue
        try:
            apply_override(tree, name, value)
        except FirmwareError as error:
            warnings.append(f"device tree parameter {name}={value}: {error}")


def apply_overlay(base, overlay, params=(), warnings=None):
    """A copy of ``base`` with ``overlay`` applied; ``base`` itself is unchanged."""
    result, overlay = base.clone(), overlay.clone()
    last = resolve(result, overlay)
    apply_params(result, params, [] if warnings is None else warnings, overlay)
    merge(result, overlay)
    if last > 0xFFFFFFFE:
        raise FirmwareError("overlay ran out of phandle numbers")
    return result
