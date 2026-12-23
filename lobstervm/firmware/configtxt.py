"""``config.txt`` as a Raspberry Pi 5 Model B reads it.

Sources, under
https://github.com/raspberrypi/documentation/blob/master/documentation/asciidoc/computers/
* ``config_txt/what_is_config_txt.adoc``: file format, 98-character limit,
  ``include``
* ``config_txt/conditional.adoc``: conditional filters
* ``config_txt/boot.adoc``: ``kernel``, ``cmdline``, ``initramfs``,
  ``auto_initramfs``, the prefixes
* ``configuration/reference.adoc``: ``dtparam``, ``dtoverlay``, overlay scope

Not documented, so chosen here: ``[none]`` and unknown filters hold until
``[all]``; filters stay in force across an ``include``; ``include`` nesting is
limited, as is the number of them; an explicit ``initramfs`` beats
``auto_initramfs``.
"""
import re
from dataclasses import dataclass, field

from .errors import FirmwareError
from .overlay import split_params

LINE_LIMIT = 98
MAX_INCLUDE_DEPTH = 8
MAX_INCLUDES = 64
MAX_LINES = 10000
#: Board revision type 0x17 is the Raspberry Pi 5 Model B.
BOARD_TYPE_PI5 = 0x17
OTHER_MODELS = ("pi0", "pi0w", "pi02", "pi1", "pi2", "pi3", "pi3+", "pi4", "pi400",
                "pi500", "cm0", "cm1", "cm3", "cm3+", "cm4", "cm4s", "cm5")
BOOT_VARIABLES = re.compile(
    r"(boot_arg1|cust_otp[0-7]|bootvar0|boot_count|boot_partition|partition)"
    r"(=|<|>|&)(0x[0-9a-fA-F]+|[0-9]+)(?:=(0x[0-9a-fA-F]+|[0-9]+))?")
OVERLAY_KEYS = ("dtoverlay", "device_tree_overlay")
PARAM_KEYS = ("dtparam", "device_tree_param")
TEXT_KEYS = ("kernel", "cmdline", "device_tree", "os_prefix", "overlay_prefix")


@dataclass
class Step:
    """Parameters for the base tree (``overlay`` is ``None``) or one overlay."""
    overlay: str
    params: list = field(default_factory=list)


@dataclass
class ConfigTxt:
    kernel: str = ""
    cmdline: str = "cmdline.txt"
    #: ``None`` picks the board's default; empty asks for no device tree.
    device_tree: str = None
    os_prefix: str = ""
    overlay_prefix: str = "overlays/"
    auto_initramfs: bool = False
    initramfs: list = field(default_factory=list)
    steps: list = field(default_factory=list)
    #: ``(key, value)`` pairs that do not affect which files are booted.
    ignored: list = field(default_factory=list)
    warnings: list = field(default_factory=list)


def _number(text):
    return int(text, 16) if text.startswith("0x") else int(text, 10)


class _Filters:
    """The conditional filters in force; different kinds combine with AND."""

    def __init__(self, serial, partition):
        self.serial = serial
        self.variables = {"boot_partition": partition}
        self.state = {}
        #: Filters nothing here knows, in the order first seen.
        self.unknown = {}

    @property
    def active(self):
        return all(self.state.values())

    def select(self, name):
        lowered = name.lower()
        if lowered == "all":
            self.state = {}
        elif lowered == "none":
            self.state["none"] = False
        elif lowered in OTHER_MODELS or lowered == "pi5":
            self.state["model"] = lowered == "pi5"
        elif lowered.startswith("board-type="):
            self.state["model"] = lowered[11:] in (hex(BOARD_TYPE_PI5),
                                                   str(BOARD_TYPE_PI5))
        elif re.fullmatch("0x[0-9a-f]+", lowered):
            self.state["serial"] = self.serial == _number(lowered)
        else:
            self._select_other(name)

    def _select_other(self, name):
        match = BOOT_VARIABLES.fullmatch(name)
        if match:
            self.state["expression"] = self._evaluate(match)
        else:
            # tryboot is not set, no GPIO is driven and a Pi 5 has no EDID filter.
            kind = re.match(r"(gpio|EDID|tryboot)?", name).group() or "unknown"
            self.state[kind] = False
            if kind == "unknown":
                self.unknown[name] = None

    def _evaluate(self, match):
        variable, operator, first, second = match.groups()
        actual, value = self.variables.get(variable, 0), _number(first)
        if second is not None:
            return operator == "&" and actual & value == _number(second)
        return {"=": actual == value, "<": actual < value, ">": actual > value,
                "&": bool(actual & value)}[operator]


class _Parser:
    def __init__(self, read, filters):
        self.read, self.filters = read, filters
        self.config = ConfigTxt()
        self.overlay_step = None
        self.lines = 0
        self.includes = 0

    def file(self, name, open_files=()):
        text = self.read(name)
        if text is None:
            self.config.warnings.append(f"included file {name} not found")
            return
        for line in text.splitlines():
            self.lines += 1
            if self.lines > MAX_LINES:
                self.config.warnings.append("config.txt is too long; rest ignored")
                return
            self.line(line.strip(), open_files + (name,))

    def line(self, line, open_files):
        if not line or line.startswith("#"):
            return
        if len(line) > LINE_LIMIT:
            self.config.warnings.append(f"line cut at {LINE_LIMIT} characters: "
                                        f"{line[:30]}...")
            line = line[:LINE_LIMIT].rstrip()
        if line.startswith("["):
            self.filters.select(line[1:].split("]")[0].strip())
        elif self.filters.active:
            self.statement(line, open_files)

    def statement(self, line, open_files):
        words = line.split()
        if words[0] == "include" and len(words) > 1:
            self.include(words[1], open_files)
        elif words[0] == "initramfs" and len(words) > 1:
            self.config.initramfs = [n for n in words[1].split(",") if n]
        else:
            key, equals, value = line.partition("=")
            if equals:
                self.setting(key.strip(), value.strip())
            else:
                self.config.warnings.append(f"line not understood: {line}")

    def include(self, name, open_files):
        self.includes += 1
        if self.includes > MAX_INCLUDES:
            raise FirmwareError(f"config.txt has more than {MAX_INCLUDES} include lines")
        if name in open_files or len(open_files) >= MAX_INCLUDE_DEPTH:
            self.config.warnings.append(f"include {name} skipped (loop or too deep)")
            return
        self.file(name, open_files)

    def setting(self, key, value):
        config = self.config
        if key in OVERLAY_KEYS:
            self.overlay(value)
        elif key in PARAM_KEYS:
            self.params(value)
        elif key in TEXT_KEYS:
            setattr(config, key, value)
        elif key == "auto_initramfs":
            config.auto_initramfs = value == "1"
        elif key == "ramfsfile":
            config.initramfs = [n for n in value.split(",") if n]
        else:
            config.ignored.append((key, value))

    def overlay(self, value):
        """``dtoverlay=name,params``; an empty one ends the current scope."""
        name, _, rest = value.strip('"').partition(",")
        self.overlay_step = Step(name.strip(), split_params(rest)) if name else None
        if self.overlay_step:
            self.config.steps.append(self.overlay_step)

    def params(self, value):
        pairs = split_params(value)
        if self.overlay_step:
            self.overlay_step.params += pairs
        elif pairs:
            steps = self.config.steps
            if not steps or steps[-1].overlay is not None:
                steps.append(Step(None))
            steps[-1].params += pairs


def parse_config(read, serial=None, partition=1):
    """Parse ``config.txt``; ``read(name)`` returns a file's text or ``None``."""
    parser = _Parser(read, _Filters(serial, partition))
    parser.file("config.txt")
    parser.config.warnings += [
        f"unknown filter [{name}] in config.txt: what follows it is skipped "
        "until [all]" for name in parser.filters.unknown]
    return parser.config
