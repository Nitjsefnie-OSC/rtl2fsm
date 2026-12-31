#!/usr/bin/env python3
"""Draw the state machines of a Verilog design as TikZ pictures.

The script runs Yosys to find and extract the state machines of a design and
writes one tikzpicture per machine. With --datapath it writes the registers
and operators around the controller instead, for netlistsvg to draw.

    rtl2fsm.py ctrl.v                         picture on standard output
    rtl2fsm.py ctrl.v --standalone -o ctrl.tex
    rtl2fsm.py top.sv --sv --top top --fsm state --layout dot

The pictures need only TikZ: the styles they use are written with them (see
STYLES below). With --styles package they use the rtl_state and
rtl_transition styles of the register-transfer-level LaTeX package instead.
With --format dot or --format mermaid the machines are written as Graphviz
or Mermaid state diagrams, for places where LaTeX is not available.

Yosys must be on the PATH (or given with --yosys). The passes that are run are

    read_verilog -pwires FILES; hierarchy; proc; opt_clean;
    fsm_detect -ignore-self-reset; fsm_extract; fsm_opt; opt_clean; fsm_opt;
    write_json

and a JSON file written by the same passes can be given with --json instead of
the source files, for example to use another Yosys front end.

Yosys is cautious about what it takes as a state register. The script
also takes the registers that Yosys refuses only because they have an
initial value (--strict turns that off), and --state NAME draws any other
register that it refused, for example one that is an output port of the
module or that has a single bit.

What the picture shows:

  * States have the names of the parameters or of the enum values that hold
    their codes, or S<code> if there are none.
  * A condition is written with the signals it reads: a named signal, or a
    comparison such as "a == b" for an unnamed one. "!" is not, "&" is and,
    "|" is or. With --else the longest condition out of a state is written
    "else" where the drawn transitions cover every case.
  * An output is a named signal that depends only on the state and on
    conditions. It is written in a state if it is set for all transitions
    that leave the state (Moore), and after a slash on a transition otherwise
    (Mealy). Outputs that are not listed are 0. An output with a condition
    of its own, which would split most transitions in two, is left out
    unless it is given with --outputs.
  * An output that is a register is written as "name <= value" where the
    machine loads it with a constant. Where it is not listed it keeps its
    value, or is loaded with 0 if it never keeps its value.
  * With --transfers the registers that are loaded with data are written in
    the same way, for example "a <= a - b": the register transfers of the
    datapath, in the state or on the transition where they happen.
  * A synchronous reset is drawn as the arrow into the reset state and not
    as a transition out of every state.
  * A transition that stays in its state and sets no output is not drawn
    (see --self-loops).

All states are boxes of one size. They are placed on a grid so that the edges
are short and cross little, and every edge is a straight line or one arc. If
the labels do not fit, the long ones are numbered and listed below.
"""

import argparse
import functools
import itertools
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile

__version__ = "0.7.0"

# -ignore-self-reset: older Yosys versions (seen with 0.52) otherwise refuse
# a state register with an asynchronous reset as "self-resetting"
PREPARE = "proc; opt_clean"
DETECT = "fsm_detect -ignore-self-reset"
EXTRACT = "fsm_extract"
FINISH = "fsm_opt; opt_clean; fsm_opt"
PASSES = "; ".join([PREPARE, DETECT, EXTRACT, FINISH])

# flip-flops that "proc" leaves in the netlist
FLIPFLOPS = {"$dff", "$adff"}
# value of a register that is not loaded
HOLD = "hold"

# cells that are evaluated when the outputs of a transition are worked out
BITWISE = {"$and": "&", "$or": "|", "$xor": "^", "$xnor": "~^"}
COMPARE = {"$eq": "==", "$ne": "!=", "$eqx": "==", "$nex": "!=",
           "$lt": "<", "$le": "<=", "$gt": ">", "$ge": ">="}
NEGATED = {"==": "!=", "!=": "==", "<": ">=", ">=": "<", ">": "<=", "<=": ">"}
# the operator after its two operands are swapped
MIRROR = {"==": "==", "!=": "!=", "<": ">", ">": "<", "<=": ">=", ">=": "<="}
HOLDS = {"==": lambda a, b: a == b, "!=": lambda a, b: a != b,
         "<": lambda a, b: a < b, ">": lambda a, b: a > b,
         "<=": lambda a, b: a <= b, ">=": lambda a, b: a >= b}
REDUCE = {"$logic_not", "$reduce_or", "$reduce_bool", "$reduce_and",
          "$logic_and", "$logic_or"}
EVALUATED = (set(BITWISE) | REDUCE | {"$eq", "$ne", "$eqx", "$nex", "$not",
                                      "$mux", "$pmux", "$pos", "$buf"})
BOOLEAN = set(COMPARE) | REDUCE
INFIX = dict(BITWISE, **COMPARE)
INFIX.update({"$logic_and": "&&", "$logic_or": "||", "$add": "+",
              "$sub": "-"})

# most rows of one machine: more cannot be read in a picture
MAX_SPLITS = 1024

# An output with conditions of its own is written in the states if it takes
# at most this many cases to work out, and this many products to write, per
# state. More does not fit into the box of a state.
MAX_CASES = 64
MAX_PRODUCTS = 4

# TikZ libraries and styles of the pictures written with --styles inline
LIBRARIES = "arrows.meta, shadows"
STYLES = r"""\tikzset{
	fsm_state/.style={draw, rounded corners=5pt, fill=green!8,
		inner sep=1pt, align=center, font=\sffamily\small, drop shadow},
	fsm_transition/.style={->, auto, align=center,
		font=\sffamily\scriptsize},
	fsm_init/.style={->, font=\sffamily\scriptsize, inner sep=2pt},
}"""
# side of the reset arrow: anchor of the state, shift to the start of the
# arrow, anchor of the text
INIT = {"left": ("west", "xshift=-0.6cm", "east"),
        "right": ("east", "xshift=0.6cm", "west"),
        "top": ("north", "yshift=0.6cm", "south"),
        "bottom": ("south", "yshift=-0.6cm", "north")}
COMPASS = {0: "east", 45: "north east", 90: "north", 135: "north west",
           180: "west", 225: "south west", 270: "south", 315: "south east"}


def warn(text):
    print("rtl2fsm: " + text, file=sys.stderr)


def fail(text):
    sys.exit("rtl2fsm: " + text)


# --------------------------------------------------------------------------
# Yosys
# --------------------------------------------------------------------------

# what fsm_detect says about a register that is fit to be a state register
# but that it does not want to encode again
INITIAL = "Register has an initialization value"
NO_GAIN = "Users of register don't seem to benefit from recoding"
LIKELY = r"state|fsm|(^|_)sm(_|$)"


class YosysError(Exception):
    pass


def yosys_script(files, top, sv, states):
    force = []
    for state in states:
        chosen = "w:" + state
        if "." in state:
            chosen = "%s/w:%s" % tuple(state.split("."))
        # a state register that is a port makes fsm_extract crash: the port
        # is taken away from the copy of the design that is drawn
        force.append("delete -output %s; setattr -set fsm_encoding \"auto\" %s"
                     % (chosen, chosen))
    # Yosys runs in a temporary folder and the logs have plain names: older
    # versions of "tee" do not take a quoted file name
    return "; ".join(
        ["read_verilog -pwires %s%s" % (
            "-sv " if sv else "",
            " ".join('"%s"' % os.path.abspath(name) for name in files)),
         "hierarchy " + ("-top " + top if top else "-auto-top"),
         PREPARE,
         "tee -o detect.log " + DETECT] + force +
        ["tee -o extract.log " + EXTRACT, FINISH,
         "write_json design.json"])


def yosys_once(exe, script):
    """(netlist, log of fsm_detect, log of fsm_extract)."""
    with tempfile.TemporaryDirectory() as tmp:
        run = subprocess.run([exe, "-q", "-p", script], capture_output=True,
                             text=True, cwd=tmp)
        if run.returncode != 0:
            raise YosysError((run.stderr or run.stdout).strip())
        with open(os.path.join(tmp, "design.json")) as handle:
            design = json.load(handle)
        logs = []
        for name in ("detect.log", "extract.log"):
            with open(os.path.join(tmp, name)) as handle:
                logs.append(handle.read())
    return design, logs[0], logs[1]


def lost_initial(cell):
    """The initial value of a state register if it is not one of the states
    of its machine, else None. fsm_extract finds the states in the values
    that the register is assigned: an initial state that the machine never
    returns to is not among them."""
    par = cell["parameters"]
    text = str(cell.get("attributes", {}).get("init", "")).strip()
    if not text or set(text) - set("01"):
        return None
    bits = number(par["STATE_BITS"])
    table = par["STATE_TABLE"].strip().rjust(bits * number(par["STATE_NUM"]),
                                             "0")
    codes = {table[i:i + bits] for i in range(0, len(table), bits)}
    return None if text.rjust(bits, "0") in codes else int(text, 2)


def machines_of(design):
    """(module, state register) of the machines in a netlist."""
    return {(plain(mname), plain(str(cell["parameters"]["NAME"]).strip()))
            for mname, module in design.get("modules", {}).items()
            for cell in module.get("cells", {}).values()
            if cell["type"] == "$fsm"}


def run_yosys(files, top, sv, yosys, states=(), strict=False):
    """Run Yosys and return the netlist.

    states are registers to take as state registers although Yosys does not:
    "NAME" or "MODULE.NAME". Unless strict is set, the registers that Yosys
    refuses only because they have an initial value, or because it sees no
    gain in encoding them again, are taken too; the second only if the name
    of the register says that it is a state. What Yosys said about the
    registers that are left is returned in the netlist under the key
    "rtl2fsm"."""
    exe = shutil.which(yosys)
    if exe is None:
        fail("cannot find '%s'; install Yosys or use --yosys or --json"
             % yosys)
    for name in files:
        if not os.path.isfile(name):
            fail("no such file: " + name)
    states = list(states)
    for state in states:
        if not re.match(r"^(\w+\.)?\w+$", state):
            fail("--state takes NAME or MODULE.NAME, not '%s'" % state)
    try:
        design, detect, extract = yosys_once(
            exe, yosys_script(files, top, sv, states))
    except YosysError as error:
        fail("Yosys failed:\n%s" % error)

    # what fsm_detect said about the registers that it did not take
    refused = []
    for found in re.finditer(
            r"Not marking (\S+?)\.(\S+) as FSM state register:\n"
            r"((?:[ \t]+\S.*\n)*)", detect):
        reasons = [line.strip().rstrip(".")
                   for line in found.group(3).splitlines()]
        refused.append([plain(found.group(1)), plain(found.group(2)),
                        reasons])
    for state in states:
        module, _, register = state.rpartition(".")
        if not any(r == register and module in ("", m)
                   for m, r in machines_of(design)):
            said = re.search(r"Extracting FSM `\\?%s'.*\n((?:[ \t]+\S.*\n)*)"
                             % re.escape(register), extract)
            fail("cannot take '%s' as a state register: %s" % (
                state, "Yosys said:\n" + said.group(1).rstrip() if said else
                "there is no register with this name"))

    more = []
    for module, register, reasons in refused:
        plain_names = re.match(r"^\w+$", module) and re.match(r"^\w+$",
                                                               register)
        likely = INITIAL in reasons or re.search(LIKELY, register, re.I)
        if (plain_names and likely and not strict and
                set(reasons) <= {INITIAL, NO_GAIN}):
            more.append("%s.%s" % (module, register))
    if more:
        # Yosys can fail on a register that it is made to take: then each
        # one is tried alone, and the ones that work are taken
        def attempt(extra):
            try:
                return yosys_once(exe, yosys_script(files, top, sv,
                                                    states + extra))[0]
            except YosysError:
                return None

        taken = attempt(more)
        if taken is None:
            more = [name for name in more if attempt([name]) is not None]
            taken = attempt(more) if more else None
        if taken is not None:
            # a machine that lost its initial state is not taken
            lost = {"%s.%s" % (plain(mname),
                               plain(str(cell["parameters"]["NAME"]).strip()))
                    for mname, module in taken.get("modules", {}).items()
                    for cell in module.get("cells", {}).values()
                    if cell["type"] == "$fsm" and
                    lost_initial(cell) is not None}
            if lost & set(more):
                more = [name for name in more if name not in lost]
                taken = attempt(more) if more else None
                for name in sorted(lost):
                    for entry in refused:
                        if "%s.%s" % (entry[0], entry[1]) == name:
                            entry[2].append(
                                "Its initial value is a state that it never "
                                "returns to, which Yosys does not extract")
        if taken is not None:
            design = taken
    if refused:
        design["rtl2fsm"] = {"refused": refused}
    return design


def number(text):
    """Value of a numeric cell parameter (a string of bits in Yosys JSON)."""
    if isinstance(text, int):
        return text
    return int(text.strip(), 2)


def plain(name):
    """A Yosys identifier without its leading backslash."""
    return name[1:] if name.startswith("\\") else name


def module_name(name):
    """Name of a module for the reader. Yosys calls a module with changed
    parameters "$paramod\\NAME\\W=s32'0100" or "$paramod$HASH\\NAME"."""
    found = re.match(r"^\$paramod(\$[0-9a-f]+)?\\([^\\]+)(.*)$", name)
    if not found:
        return plain(name)
    values = []
    for key, value in re.findall(r"\\(\w+)=([^\\]*)", found.group(3)):
        number_ = re.match(r"^s?\d+'([01]+)$", value)
        values.append("%s=%s" % (key, int(number_.group(1), 2) if number_
                                 else value))
    return found.group(2) + (" (%s)" % ", ".join(values) if values else "")


def instance_paths(design):
    """A function from the name of a module to the paths of its instances
    from the top module, such as "top.u_tx". The path of the top module is
    its name."""
    modules = design.get("modules", {})
    parents = {name: [] for name in modules}
    for name, module in modules.items():
        for cname, cell in module.get("cells", {}).items():
            if cell["type"] in parents:
                parents[cell["type"]].append((name, plain(cname)))

    @functools.cache
    def paths(name):
        if "top" in modules[name].get("attributes", {}) or not parents[name]:
            return [module_name(name).split()[0]]
        return sorted("%s.%s" % (path, instance)
                      for parent, instance in parents[name]
                      for path in paths(parent))

    return paths


def unnamed(name):
    """A short text for a net that has no name in the source. Yosys calls
    it after the cell that drives it, such as "$and$dir/file.v:12$7_Y":
    that becomes "and_L12_7"."""
    found = re.match(r"^\$(\w+)\$.*:(\d+)(?:\.\d+)?(?:-\d+\.\d+)?"
                     r"\$(\d+)(_\w+)?$", name)
    if found:
        kind, line, count, port = found.groups()
        return "%s_L%s_%s%s" % (kind, line, count,
                                port if port not in (None, "_Y") else "")
    name = re.sub(r"^\$(\w+\$)?", "", plain(name))
    return re.sub(r"[^A-Za-z0-9_\[\]]+", "_", name).strip("_")


def unextended(bits):
    """A word without the zeros that extend it at the top."""
    bits = list(bits)
    while bits and bits[-1] == "0":
        bits.pop()
    return bits


def constant(bits):
    """Value of a word of constant bits, or None."""
    if all(bit in ("0", "1") for bit in bits):
        return sum(1 << i for i, bit in enumerate(bits) if bit == "1")
    return None


# --------------------------------------------------------------------------
# Netlist of one module
# --------------------------------------------------------------------------

class Module:
    def __init__(self, name, data, paths=()):
        self.name = name
        self.paths = paths      # of its instances, see instance_paths
        self.cells = data.get("cells", {})
        self.stops = set()  # bits that are always taken as inputs
        self.driver = {}    # bit -> (cell name, index in the output port)
        self.readers = {}   # bit -> names of the cells that read it
        for cname, cell in self.cells.items():
            directions = cell.get("port_directions", {})
            for port, bits in cell.get("connections", {}).items():
                for index, bit in enumerate(bits):
                    if not isinstance(bit, int):
                        continue
                    if directions.get(port) == "output":
                        self.driver[bit] = (cname, port, index)
                    elif directions.get(port) == "input":
                        self.readers.setdefault(bit, []).append(cname)

        ports = data.get("ports", {})
        self.constants = []  # (name, value, width, source line)
        self.nets = {}       # public name -> bits
        self.hidden = {}     # bit -> name of a net without a public name
        for nname, net in data.get("netnames", {}).items():
            bits = net["bits"]
            attributes = net.get("attributes", {})
            if "localparam" in attributes or "parameter" in attributes:
                if all(bit in ("0", "1") for bit in bits):
                    value = sum(1 << i for i, bit in enumerate(bits)
                                if bit == "1")
                    line = re.search(r":(\d+)", attributes.get("src", ""))
                    self.constants.append((nname, value, len(bits),
                                           int(line.group(1)) if line else 0))
                continue
            if net.get("hide_name"):
                for bit in bits:
                    if isinstance(bit, int):
                        self.hidden.setdefault(bit, nname)
            else:
                self.nets[nname] = bits
        # public name of each bit: ports first, then the shortest name
        self.public = {}     # bit -> (name, index, width)
        order = sorted(self.nets, key=lambda n: (n not in ports, len(n), n))
        for nname in order:
            bits = self.nets[nname]
            for index, bit in enumerate(bits):
                if isinstance(bit, int):
                    self.public.setdefault(bit, (nname, index, len(bits)))
        self.ports = ports
        self.relate()

    # ---- comparisons that depend on each other ---------------------------

    def relate(self):
        """Group the comparisons that read the same words.

        "n == 1" and "n == 2", or "a < b" and "a == b", are not independent
        conditions: not every combination of their values can happen. A
        group is about one word that is compared with constants, or about
        one pair of words. It splits the values of the word (or the order of
        the pair) into classes that no comparison of the group tells apart,
        and holds for each comparison the classes in which it is true."""
        found = {}               # words -> [(bit, operator, constant)]
        for cell in self.cells.values():
            kind, conn = cell["type"], cell["connections"]
            par = cell.get("parameters", {})
            if kind in COMPARE:
                op, a, b = COMPARE[kind], conn["A"], conn["B"]
                signed = (number(par.get("A_SIGNED", 0)) and
                          number(par.get("B_SIGNED", 0)))
                if signed and (op not in ("==", "!=") or len(a) != len(b)):
                    continue     # the order of signed words is not worked out
            elif kind == "$logic_not":
                op, a, b = "==", conn["A"], ["0"]
            elif kind in ("$reduce_or", "$reduce_bool"):
                op, a, b = "!=", conn["A"], ["0"]
            else:
                continue
            bit = conn["Y"][0]
            a, b = unextended(a), unextended(b)
            if constant(a) is not None:
                a, b, op = b, a, MIRROR[op]
            if not isinstance(bit, int) or constant(a) is not None:
                continue
            if constant(b) is not None:
                if all(isinstance(x, int) for x in a):
                    found.setdefault((tuple(a),), []).append(
                        (bit, op, constant(b)))
            else:
                if str(a) > str(b):
                    a, b, op = b, a, MIRROR[op]
                found.setdefault((tuple(a), tuple(b)), []).append(
                    (bit, op, None))
        # (word or None, classes as (lowest, highest), {bit: its classes})
        self.groups = []
        for words, members in found.items():
            if len(words) == 2:
                if len(members) < 2:
                    continue
                # the difference of the two words: below, equal, above
                word, classes = None, [(-1, -1), (0, 0), (1, 1)]
            else:
                word = words[0]
                top = (1 << len(word)) - 1
                classes, low = [], 0
                for point in sorted({c for _, _, c in members if c <= top}):
                    if point > low:
                        classes.append((low, point - 1))
                    classes.append((point, point))
                    low = point + 1
                if low <= top:
                    classes.append((low, top))
            true = {bit: {i for i, (low, _) in enumerate(classes)
                          if HOLDS[op](low, c or 0)}
                    for bit, op, c in members}
            self.groups.append((word, classes, true))

    def implied(self, env):
        """The comparisons whose values follow from the values in env, as
        {bit: value}, or None if the values in env cannot happen together."""
        result = {}
        for word, classes, true in self.groups:
            given = [bit for bit in true if bit in env]
            known = [(i, env[bit]) for i, bit in enumerate(word or ())
                     if bit in env]
            if not given and not known:
                continue
            feasible = set(range(len(classes)))
            for bit in given:
                feasible = (feasible & true[bit] if env[bit]
                            else feasible - true[bit])
            if known and len(word) <= 10:
                # the classes with a value that has the known bits
                feasible = {
                    i for i in feasible if any(
                        all((value >> k) & 1 == want for k, want in known)
                        for value in range(classes[i][0], classes[i][1] + 1))}
            if not feasible:
                return None
            for bit, ones in true.items():
                if bit in env:
                    continue
                if feasible <= ones:
                    result[bit] = 1
                elif not feasible & ones:
                    result[bit] = 0
        return result

    def possible(self, cube):
        """True if the values of a cube can happen together."""
        return self.implied(cube) is not None

    # ---- names -----------------------------------------------------------

    def signal(self, bits, depth=2):
        """Text for a list of bits, or None if there is no short one."""
        bits = list(bits)
        while len(bits) > 1 and bits[-1] == "0":     # zero extension
            bits.pop()
        if all(bit in ("0", "1") for bit in bits):
            return str(sum(1 << i for i, bit in enumerate(bits) if bit == "1"))
        if not all(isinstance(bit, int) for bit in bits):
            return None
        names = [self.public.get(bit) for bit in bits]
        if all(names) and len({n[0] for n in names}) == 1:
            name, low, width = names[0]
            if [n[1] for n in names] == list(range(low, low + len(bits))):
                if len(bits) == width:
                    return name
                if len(bits) == 1:
                    return "%s[%d]" % (name, low)
                return "%s[%d:%d]" % (name, low + len(bits) - 1, low)
        drivers = [self.driver.get(bit) for bit in bits]
        if depth and all(drivers) and len({d[0] for d in drivers}) == 1:
            if [d[2] for d in drivers] == list(range(len(bits))):
                text = self.expression(drivers[0][0], depth - 1)
                if text:
                    return "(%s)" % text[0]
        return None

    def word(self, bits):
        """Text for a word that a register is loaded with: a signal, an
        expression, or a concatenation of them. "?" stands for a part
        without a short text."""
        text = self.signal(bits)
        if text:
            if text.startswith("(") and text.endswith(")"):
                text = text[1:-1]
            return text
        parts, low = [], 0
        while low < len(bits):
            piece = None
            for high in range(len(bits), low, -1):
                part = bits[low:high]
                if all(bit in ("0", "1") for bit in part):
                    piece = "%d'd%d" % (len(part), sum(
                        1 << i for i, bit in enumerate(part) if bit == "1"))
                elif part[-1] != "0":      # no zero extension inside a word
                    piece = self.signal(part)
                if piece:
                    break
            if not piece:
                piece, high = "?", low + 1
            parts.append(piece)
            low = high
        return "{%s}" % ", ".join(reversed(parts))

    def expression(self, cname, depth=2):
        """(text, negated text) for the output of a cell, or None."""
        cell = self.cells[cname]
        kind = cell["type"]
        conn = cell["connections"]
        a = self.signal(conn["A"], depth) if "A" in conn else None
        b = self.signal(conn["B"], depth) if "B" in conn else None
        if kind in INFIX and a and b:
            op = INFIX[kind]
            text = "%s %s %s" % (a, op, b)
            if op in NEGATED:
                return text, "%s %s %s" % (a, NEGATED[op], b)
            return text, "!(%s)" % text
        if a and kind == "$logic_not":
            if len(conn["A"]) == 1:
                return "!" + a, a
            return a + " == 0", a + " != 0"
        if a and kind in ("$reduce_or", "$reduce_bool"):
            if len(conn["A"]) == 1:
                return a, "!" + a
            return a + " != 0", a + " == 0"
        if a and kind == "$reduce_and":
            return "&" + a, "!&" + a
        if a and kind == "$not":
            return "~" + a, a
        return None

    def comparison(self, bit):
        """(left, operator, right) if a bit is the result of a comparison."""
        if bit in self.public or bit not in self.driver:
            return None
        cname, _, index = self.driver[bit]
        cell = self.cells[cname]
        if cell["type"] not in COMPARE or index:
            return None
        a = self.signal(cell["connections"]["A"])
        b = self.signal(cell["connections"]["B"])
        op = COMPARE[cell["type"]]
        par = cell.get("parameters", {})
        if b == "0" and not (number(par.get("A_SIGNED", 0)) and
                             number(par.get("B_SIGNED", 0))):
            # a word without a sign is never below 0
            op = {"<=": "==", ">": "!="}.get(op, op)
        return (a, op, b) if a and b else None

    def literal(self, bit):
        """(text, negated text) for one bit used as a condition."""
        if bit in self.public:
            name, index, width = self.public[bit]
            text = name if width == 1 else "%s[%d]" % (name, index)
            return text, "!" + text
        if bit in self.driver:
            text = self.expression(self.driver[bit][0])
            if text and self.driver[bit][2] == 0:
                return text
        name = unnamed(self.hidden.get(bit, "n%d" % bit))
        return name, "!" + name

    def narrow(self, bit):
        """True if a bit is a condition and not one bit of a data word."""
        if bit in self.public:
            return self.public[bit][2] == 1
        if bit in self.driver:
            cname, _, index = self.driver[bit]
            return self.cells[cname]["type"] in BOOLEAN and index == 0
        return False

    # ---- evaluation with unknowns ---------------------------------------

    def fanout(self, bits):
        """Evaluated cells that depend on the given bits."""
        found, todo = set(), list(bits)
        while todo:
            for cname in self.readers.get(todo.pop(), ()):
                cell = self.cells[cname]
                if cname in found or cell["type"] not in EVALUATED:
                    continue
                found.add(cname)
                for port, way in cell.get("port_directions", {}).items():
                    if way == "output":
                        todo.extend(b for b in cell["connections"][port]
                                    if isinstance(b, int))
        return found

    def support(self, bit, wanted):
        """The bits of "wanted" that a bit depends on through evaluated
        cells."""
        found, seen, todo = set(), set(), [bit]
        while todo:
            bit = todo.pop()
            if not isinstance(bit, int) or bit in seen:
                continue
            seen.add(bit)
            if bit in wanted:
                found.add(bit)
            elif bit in self.driver:
                cell = self.cells[self.driver[bit][0]]
                if cell["type"] in EVALUATED:
                    for port, way in cell["port_directions"].items():
                        if way == "input":
                            todo.extend(cell["connections"][port])
        return found

    def is_leaf(self, bit, cone):
        """True if the evaluation stops at a bit and takes it as an input.

        Inside the cone of the state machine all cells are evaluated. Outside
        it, the evaluation stops at signals with a name and at comparisons of
        data words."""
        if bit not in self.driver or bit in self.stops:
            return True
        cname = self.driver[bit][0]
        if cname in cone:
            return False
        cell = self.cells[cname]
        if bit in self.public or cell["type"] not in EVALUATED:
            return True
        if cell["type"] in BOOLEAN:
            inputs = [bits for port, bits in cell["connections"].items()
                      if cell["port_directions"].get(port) == "input"]
            if any(len(bits) > 1 for bits in inputs):
                return True
            # a comparison of two signals reads better than its expansion
            return cell["type"] in COMPARE and all(
                isinstance(bits[0], int) for bits in inputs)
        return False

    def leaves(self, bits, cone, known):
        """Free bits that the given bits depend on, through the cone."""
        found, seen, todo = set(), set(), list(bits)
        while todo:
            bit = todo.pop()
            if not isinstance(bit, int) or bit in seen or bit in known:
                continue
            seen.add(bit)
            if not self.is_leaf(bit, cone):
                cell = self.cells[self.driver[bit][0]]
                for port, way in cell["port_directions"].items():
                    if way == "input":
                        todo.extend(cell["connections"][port])
            else:
                found.add(bit)
        return found

    def value(self, bit, env, cone, memo, touched):
        """0, 1 or None (unknown) for one bit."""
        if not isinstance(bit, int):
            return {"0": 0, "1": 1}.get(bit)
        if bit in env:
            return env[bit]
        if bit in memo:
            return memo[bit]
        if self.is_leaf(bit, cone):
            touched.add(bit)
            return None
        memo[bit] = None                                 # stops a loop
        cname, _, index = self.driver[bit]
        memo[bit] = self.cell_value(self.cells[cname], index, env, cone, memo,
                                    touched)
        return memo[bit]

    def cell_value(self, cell, index, env, cone, memo, touched):
        kind = cell["type"]
        conn = cell["connections"]
        par = cell.get("parameters", {})

        def get(bit):
            return self.value(bit, env, cone, memo, touched)

        def operand(port, i):
            bits = conn[port]
            if i < len(bits):
                return get(bits[i])
            if bits and number(par.get(port + "_SIGNED", "0")):
                return get(bits[-1])
            return 0

        def any_of(values):
            values = list(values)
            if 1 in values:
                return 1
            return None if None in values else 0

        def all_of(values):
            values = list(values)
            if 0 in values:
                return 0
            return None if None in values else 1

        def invert(value):
            return None if value is None else 1 - value

        def same(values):
            values = list(values)
            first = values[0]
            return first if all(v == first for v in values) else None

        if kind in ("$pos", "$buf"):
            return operand("A", index)
        if kind == "$not":
            return invert(operand("A", index))
        if kind in BITWISE:
            a, b = operand("A", index), operand("B", index)
            if kind == "$and":
                return all_of([a, b])
            if kind == "$or":
                return any_of([a, b])
            if a is None or b is None:
                return None
            return a ^ b if kind == "$xor" else 1 - (a ^ b)
        if kind == "$mux":
            select = get(conn["S"][0])
            if select is None:
                return same([get(conn["A"][index]), get(conn["B"][index])])
            return get(conn["B" if select else "A"][index])
        if kind == "$pmux":
            width = len(conn["A"])
            selects = [get(bit) for bit in conn["S"]]
            options = [conn["B"][k * width + index]
                       for k, s in enumerate(selects) if s != 0]
            if 1 not in selects:
                options.append(conn["A"][index])
            elif selects.count(1) > 1:
                return None
            return same([get(bit) for bit in options])
        if index > 0:                    # the cells below have a 1-bit result
            return 0
        if kind == "$logic_not":
            return invert(any_of(get(bit) for bit in conn["A"]))
        if kind in ("$reduce_or", "$reduce_bool"):
            return any_of(get(bit) for bit in conn["A"])
        if kind == "$reduce_and":
            return all_of(get(bit) for bit in conn["A"])
        if kind in ("$logic_and", "$logic_or"):
            a = any_of(get(bit) for bit in conn["A"])
            b = any_of(get(bit) for bit in conn["B"])
            return all_of([a, b]) if kind == "$logic_and" else any_of([a, b])
        if kind in ("$eq", "$ne", "$eqx", "$nex"):
            width = max(len(conn["A"]), len(conn["B"]))
            pairs = [(operand("A", i), operand("B", i)) for i in range(width)]
            if any(a is not None and b is not None and a != b
                   for a, b in pairs):
                equal = 0
            elif any(a is None or b is None for a, b in pairs):
                equal = None
            else:
                equal = 1
            return equal if kind in ("$eq", "$eqx") else invert(equal)
        return None


# --------------------------------------------------------------------------
# State machine
# --------------------------------------------------------------------------

def ternary(text):
    """Bits of a table entry, least significant first; None is a don't care."""
    return [{"0": 0, "1": 1}.get(char) for char in reversed(text)]


class Machine:
    def __init__(self, module, cname):
        cell = module.cells[cname]
        par = cell["parameters"]
        self.module = module
        self.name = plain(str(par.get("NAME", cname)).strip())
        self.inputs = cell["connections"]["CTRL_IN"]
        self.outputs = cell["connections"]["CTRL_OUT"]
        nin, nout = len(self.inputs), len(self.outputs)
        bits = number(par["STATE_BITS"])
        count = number(par["STATE_NUM"])
        log2 = number(par["STATE_NUM_LOG2"])

        table = par["STATE_TABLE"].strip()
        table = table.rjust(bits * count, "0")
        self.codes = []
        for i in range(count):
            end = len(table) - i * bits
            self.codes.append(int(table[end - bits:end].replace("x", "0"), 2))
        self.width = bits

        self.reset = number(par["STATE_RST"])
        if not 0 <= self.reset < count:
            self.reset = None

        # one entry is, from the most significant bit: state_in, ctrl_in,
        # state_out, ctrl_out
        size = 2 * log2 + nin + nout
        table = par["TRANS_TABLE"].strip().rjust(
            size * number(par["TRANS_NUM"]), "0")
        self.transitions = []          # (source, {input bit: value}, target,
        for i in range(number(par["TRANS_NUM"])):      # [output values])
            end = len(table) - i * size
            entry = table[end - size:end]
            source = int(entry[:log2] or "0", 2)
            target = int(entry[log2 + nin:2 * log2 + nin] or "0", 2)
            cube = {bit: value for bit, value in
                    zip(self.inputs, ternary(entry[log2:log2 + nin]))
                    if value is not None and isinstance(bit, int)}
            outs = ternary(entry[2 * log2 + nin:])
            self.transitions.append((source, cube, target, outs))
        self.transitions.reverse()
        self.transitions.sort(key=lambda t: t[0])
        self.find_state_bits()

        self.enum = {}                 # state code -> name of an enum value
        for key, value in cell.get("attributes", {}).items():
            if key.startswith("enum_value_") and isinstance(value, str):
                code = key[len("enum_value_"):]
                if code and set(code) <= set("01"):
                    self.enum[int(code, 2)] = plain(value.strip())

        self.lost = lost_initial(cell)
        self.reset_label = None
        self.fixed = {}                # bits with a known value (no reset)
        self.cone = module.fanout(b for b in self.outputs
                                  if isinstance(b, int))
        arst = cell["connections"].get("ARST", ["0"])[0]
        if isinstance(arst, int):
            high = number(par.get("ARST_POLARITY", "1"))
            self.reset_label = module.literal(arst)[0 if high else 1]
            self.fixed[arst] = 0 if high else 1

    def find_state_bits(self):
        """Yosys can leave a copy of the state register beside the machine,
        and let the machine read it as an input (seen with a register of one
        bit). Such an input is not a condition: its value is a bit of the
        code of the state."""
        module = self.module
        self.state_bits = {}           # bit -> index in the state code
        for cell in module.cells.values():
            if cell["type"] not in FLIPFLOPS:
                continue
            pairs = zip(cell["connections"]["D"], cell["connections"]["Q"])
            for d, q in pairs:
                if not (isinstance(d, int) and isinstance(q, int) and
                        d in self.outputs):
                    continue
                column = self.outputs.index(d)
                for index in range(self.width):
                    wanted = [((self.codes[t[2]] >> index) & 1, t[3][column])
                              for t in self.transitions]
                    if all(got in (None, want) for want, got in wanted) and \
                            any(got is not None for _, got in wanted):
                        self.state_bits[q] = index
                        break
        kept = []
        for source, cube, target, outs in self.transitions:
            if any(value != (self.codes[source] >> self.state_bits[bit]) & 1
                   for bit, value in cube.items() if bit in self.state_bits):
                continue               # cannot happen in this state
            cube = {bit: value for bit, value in cube.items()
                    if bit not in self.state_bits}
            kept.append((source, cube, target, outs))
        self.transitions = kept

    def state_env(self, state):
        return {bit: (self.codes[state] >> index) & 1
                for bit, index in self.state_bits.items()}

    def happens(self, cube):
        """False if the inputs of the machine cannot have these values
        together, because one of them is worked out from others."""
        for bit, want in cube.items():
            others = {b: v for b, v in cube.items() if b != bit}
            if self.module.value(bit, {**self.fixed, **others}, self.cone,
                                 {}, Touched()) == 1 - want:
                return False
        return True

    def find_sync_reset(self):
        """An input that sends every state to the same one is a reset."""
        states = {t[0] for t in self.transitions}
        candidates = []
        for bit in self.inputs:
            if not isinstance(bit, int):
                continue
            for level in (1, 0):
                active = [t for t in self.transitions
                          if t[1].get(bit, level) == level and
                          self.happens({**t[1], bit: level})]
                targets = {t[2] for t in active}
                if len(targets) != 1 or {t[0] for t in active} != states:
                    continue
                if not any(bit in t[1] for t in self.transitions):
                    continue
                target = targets.pop()
                name = self.module.literal(bit)[0]
                likely = re.search(r"rst|reset|clr|clear|init", name, re.I)
                named = bit in self.module.public
                # without an asynchronous reset, the reset state of Yosys is
                # a guess: a signal with the name of a reset knows better
                doubt = self.reset not in (None, target)
                if doubt and not (likely and named):
                    continue
                candidates.append((not likely, not named, doubt, bit, level,
                                   target))
        if not candidates or self.reset_label:
            return
        *_, bit, level, target = min(candidates)
        self.reset = target
        self.reset_label = self.module.literal(bit)[1 - level]
        self.fixed[bit] = 1 - level
        kept = []
        for source, cube, target, outs in self.transitions:
            if cube.get(bit, 1 - level) == level:
                continue
            cube = {b: v for b, v in cube.items() if b != bit}
            kept.append((source, cube, target, outs))
        self.transitions = kept

    def state_names(self):
        """Names of the states from an enum or from the parameters of the
        module."""
        if all(code in self.enum for code in self.codes):
            return [self.enum[code] for code in self.codes]
        constants = self.module.constants
        names = {}
        for round_ in (0, 1):
            sure = [line for name, (_, line) in names.items()]
            middle = sorted(sure)[len(sure) // 2] if sure else None
            for state, code in enumerate(self.codes):
                if state in names:
                    continue
                found = [c for c in constants if c[1] == code]
                exact = [c for c in found if c[2] == self.width]
                found = exact or found
                if len(found) == 1 or (round_ and found):
                    if middle is not None:
                        found.sort(key=lambda c: abs(c[3] - middle))
                    names[state] = (plain(found[0][0]), found[0][3])
        result = []
        for state, code in enumerate(self.codes):
            result.append(names[state][0] if state in names else "S%d" % code)
        if len(set(result)) != len(result):
            result = ["S%d" % code for code in self.codes]
        return result


# --------------------------------------------------------------------------
# Outputs and labels
# --------------------------------------------------------------------------

def pack(items, width):
    """The items joined with commas into lines of about the given width."""
    lines = []
    for item in items:
        if lines and len(lines[-1]) + len(item) + 2 <= width:
            lines[-1] += ", " + item
        else:
            lines.append(item)
    return lines


def merge_cubes(cubes):
    """Simplify a sum of products given as a list of {bit: value}."""
    cubes = [dict(c) for c in {tuple(sorted(c.items())) for c in cubes}]
    changed = True
    while changed:
        changed = False
        for a in cubes:
            for b in cubes:
                if a is b:
                    continue
                if all(b.get(k) == v for k, v in a.items()):
                    cubes.remove(b)                   # a covers b
                    changed = True
                    break
                differ = [k for k in a if k in b and a[k] != b[k]]
                if len(differ) != 1:
                    continue
                rest = {k: v for k, v in a.items() if k != differ[0]}
                if all(b.get(k) == v for k, v in rest.items()):
                    del b[differ[0]]                  # x + !x y = x + y
                    changed = True
                    break
            if changed:
                break
    return cubes


class Touched(dict):
    """The signals that an evaluation ran into, in that order."""

    def add(self, bit):
        self.setdefault(bit, True)


class TooMany(Exception):
    """A machine has more rows than the limit."""


class Skip(Exception):
    """A machine cannot be drawn; the text says why."""


def literals(cubes):
    return sum(len(cube) for cube in cubes)


def covered(cube, cubes, possible):
    """True if every point of a cube that can happen is in one of the
    cubes."""
    if not possible(cube):
        return True
    if any(all(cube.get(k) == v for k, v in other.items())
           for other in cubes):
        return True
    for other in cubes:
        if all(cube.get(k, v) == v for k, v in other.items()):
            # they share points: look at the two halves of the cube
            key = min(k for k in other if k not in cube)
            halves = []
            for value in (0, 1):
                half = dict(cube)
                half[key] = value
                halves.append(half)
            return all(covered(half, cubes, possible) for half in halves)
    return False


def minimise(on, off, possible=lambda cube: True):
    """A short sum of products that is true in the cubes of "on" and false
    in the cubes of "off". Where neither says anything, and where
    possible(cube) is False, it can be either.

    Each cube of "on" is grown: a signal is dropped from it as long as the
    cube stays clear of "off". Then the grown cubes that the others make
    up for are dropped, the longest first."""
    def clear(cube):
        for other in off:
            if all(cube.get(k, v) == v for k, v in other.items()):
                both = dict(other)
                both.update(cube)
                if possible(both):
                    return False
        return True

    merged = merge_cubes(on)
    if not all(clear(cube) for cube in on):
        return merged                 # "on" and "off" overlap: not for here
    grown = {}
    for cube in on:
        for keys in (sorted(cube), sorted(cube, reverse=True)):
            wide = dict(cube)
            for key in keys:
                trial = {k: v for k, v in wide.items() if k != key}
                if clear(trial):
                    wide = trial
            grown[tuple(sorted(wide.items()))] = wide
    chosen = sorted(grown.values(), key=lambda c: (-len(c), sorted(c.items())))
    for cube in list(chosen):
        rest = [c for c in chosen if c is not cube]
        if all(covered(c, rest, possible) for c in on):
            chosen = rest
    chosen.reverse()
    if (len(merged), literals(merged)) < (len(chosen), literals(chosen)):
        return merged
    return chosen


def meet(a, b, possible):
    """True if two cubes can be true together."""
    if any(a.get(k, v) != v for k, v in b.items()):
        return False
    return possible({**a, **b})


def without(cube, taken, possible):
    """The part of a cube where another cube is false, as separate cubes."""
    if not meet(cube, taken, possible):
        return [cube]
    parts, rest = [], dict(cube)
    for bit, value in taken.items():
        if bit not in rest:
            part = {**rest, bit: 1 - value}
            if possible(part):
                parts.append(part)
            rest[bit] = value
    return parts


class Diagram:
    """States, labels and edges of one machine, ready to be drawn."""

    def __init__(self, machine, wanted=None, self_loops=False,
                 transfers=False, otherwise=False, common=True):
        module = machine.module
        module.stops = set()     # nothing is left from another machine
        self.possible = module.possible     # table_rows knows more
        self.machine = machine
        self.data = set()        # registers that are loaded with data
        self.names = machine.state_names()
        self.cone = machine.cone
        known = (set(machine.outputs) | set(machine.fixed) |
                 set(machine.state_bits))
        self.targets = self.choose_targets(known, wanted)
        self.registered = self.choose_registers(known, wanted, transfers)
        if wanted is not None:
            for short in wanted:
                if (short not in [t[0] for t in self.targets] and
                        short not in self.registered):
                    warn("no usable signal named '%s'" % short)
        self.input_bits = set()
        self.unknown = set()

        # an input of the machine that depends on its own outputs cannot be
        # traced back any further, unless these outputs depend only on the
        # state: self.loops has the outputs that each such input reads
        outputs = {bit for bit in machine.outputs if isinstance(bit, int)}
        self.loops = {}
        for bit in machine.inputs:
            if bit in module.driver and module.driver[bit][0] in self.cone:
                self.loops[bit] = module.support(bit, outputs)

        rows = self.fit(transfers, wanted is None)
        for name in sorted(self.unknown):
            warn("cannot work out '%s' in all states; unknown values are "
                 "drawn as 0" % name)
        self.drop_next_state(rows)
        # a register that never keeps its value is loaded in every cycle:
        # only its values other than 0 are drawn, as for the other outputs
        self.holds = {name: any(r[3][name] == HOLD for r in rows)
                      for name in self.registered}
        own = [case for cases in self.own.values() for case in cases]
        for name, value, _ in own:
            self.holds[name] = self.holds.get(name, False) or value == HOLD
        for name, value, cubes in own:
            if self.shown(name, value):
                self.input_bits.update(bit for cube in cubes for bit in cube)
        names = [name for name, _ in self.targets] + list(self.registered)

        # Moore outputs: the same value on all transitions out of a state
        self.moore = {}
        for state in range(len(self.names)):
            mine = [r[3] for r in rows if r[0] == state]
            self.moore[state] = {
                name: mine[0][name] for name in names
                if mine and all(r[name] == mine[0][name] for r in mine)}

        # a transition that every state has is drawn once, and goes before
        # the others: [target, outputs, cubes]
        self.rows = rows
        self.common = self.find_common(names) if common else []
        for _, _, cubes in self.common:
            for cube in cubes:
                rows = [(row[0], part) + row[2:] for row in rows
                        for part in without(row[1], cube, self.possible)]

        # the transitions out of a state with the same target and the same
        # outputs become one arc: [source, target, outputs, cubes, drawn].
        # The cubes are None for the arc that is labelled "else".
        self.arcs = []
        for state in range(len(self.names)):
            groups = {}
            for source, cube, target, values in rows:
                if source != state:
                    continue
                mealy = self.mealy(source, values, names)
                groups.setdefault((target, mealy), []).append(cube)
            blocked = [cube for source, cube in self.nomatch
                       if source == state]
            arcs = []
            for key, cubes in groups.items():
                off = blocked + [cube for other, more in groups.items()
                                 if other != key for cube in more]
                drawn = key[0] != state or bool(key[1]) or self_loops
                arcs.append([state, key[0], key[1],
                             minimise(cubes, off, self.possible), drawn])
            if (otherwise and len(arcs) > 1 and not blocked and
                    all(arc[4] for arc in arcs)):
                # the arc with the longest condition is the "else" one, if
                # that condition is more than one signal
                longest = max(arcs, key=lambda arc: len(
                    self.condition(arc[3])))
                if literals(longest[3]) > 1:
                    longest[3] = None
            self.arcs.extend(arcs)

        self.edges = {}          # (source, target) -> label lines
        for source, target, mealy, cubes, drawn in self.arcs:
            if not drawn:
                continue
            self.edges.setdefault((source, target), []).extend(
                self.label(cubes, mealy))
        self.anywhere = {}       # target -> label lines of self.common
        for target, mealy, cubes in self.common:
            self.anywhere.setdefault(target, []).extend(
                self.label(cubes, mealy))

    def mealy(self, state, values, names):
        """The outputs that are written on a transition out of a state."""
        return tuple((name, values[name]) for name in names
                     if name not in self.moore[state] and
                     self.shown(name, values[name]))

    def find_common(self, names):
        """The transitions that every state has: [target, outputs, cubes].

        A condition counts if in every state it leads to the same target,
        and sets the same outputs apart from those that the state shows.
        It must make at least three edges unnecessary."""
        possible = self.possible
        states = range(len(self.names))
        if len(states) < 4:
            return []

        def outputs(cube, target):
            """The outputs of a condition that counts, or None."""
            if not cube or any(meet(cube, other, possible)
                               for _, other in self.nomatch):
                return None
            hits = [row for row in self.rows if meet(cube, row[1], possible)]
            if ({row[0] for row in hits} != set(states) or
                    any(row[2] != target for row in hits)):
                return None
            found = {}
            for source, _, _, values in hits:
                found.update(self.mealy(source, values, names))
            if any(values[name] != value for _, _, _, values in hits
                   for name, value in found.items()):
                return None
            return tuple((n, found[n]) for n in names if n in found)

        common = []
        for target in states:
            tried = []
            for source in states:
                on = [r[1] for r in self.rows
                      if r[0] == source and r[2] == target]
                off = [r[1] for r in self.rows
                       if r[0] == source and r[2] != target]
                off += [cube for state, cube in self.nomatch
                        if state == source]
                for cube in minimise(on, off, possible) if on else []:
                    if cube in tried or outputs(cube, target) is None:
                        continue
                    tried.append(cube)
                    for bit in sorted(cube):     # as general as possible
                        wide = {k: v for k, v in cube.items() if k != bit}
                        if outputs(wide, target) is not None:
                            cube = wide
                    mealy = outputs(cube, target)
                    same = [c for c in common if c[:2] == [target, mealy]]
                    if any(meet(cube, other, possible) for c in common
                           if c not in same for other in c[2]):
                        continue
                    if not same:
                        common.append([target, mealy, [cube]])
                    elif cube not in same[0][2]:
                        same[0][2].append(cube)
        return common

    def label(self, cubes, mealy):
        """The lines of a label; the cubes are None for "else"."""
        if cubes is None:
            condition = "else"
        else:
            for cube in cubes:
                self.input_bits.update(cube)
            condition = self.condition(cubes)
        outputs = [self.output_text(n, v) for n, v in mealy]
        text = condition + (" / " + ", ".join(outputs) if outputs else "")
        if outputs and len(text.split("\n")[-1]) > 40:
            # a long label: the outputs go below the condition
            text = condition + " /\n" + ",\n".join(pack(outputs, 40))
        return text.split("\n")

    def condition(self, cubes):
        """Text of a sum of products, with one product per line if it is
        long."""
        terms = sorted(self.cube_text(cube) for cube in cubes)
        text = " | ".join(terms)
        if len(text) > 30:
            text = " |\n".join(terms)
        return text

    def make_rows(self, transfers, limit):
        """The rows of the machine: (source, cube, target, {output: value}).
        Raises TooMany if there are more of them than the limit."""
        self.limit = limit
        # a register whose next value cannot be worked out is loaded with
        # data (a shift, a sum): it is left out, or written as a transfer,
        # and the rows are made again
        while True:
            rows = []
            self.nomatch = []    # (source, cube) without a transition
            self.undecided = set()
            self.unknown = set()
            for state in range(len(self.names)):
                self.split(self.enter(state), {}, rows)
            if not self.undecided:
                return rows
            for name in self.undecided:
                if transfers and name not in self.data:
                    self.data.add(name)    # a shift or a sum of its own bits
                else:
                    del self.registered[name]

    def enter(self, state):
        """The transitions of a state. Sets what the evaluation has to know
        about the state."""
        machine = self.machine
        mine = [t for t in machine.transitions if t[0] == state]
        # the outputs of the machine with one value in this state
        self.steady = {
            bit: mine[0][3][column]
            for column, bit in enumerate(machine.outputs)
            if mine and isinstance(bit, int) and
            mine[0][3][column] is not None and
            all(t[3][column] == mine[0][3][column] for t in mine)}
        machine.module.stops = {bit for bit, read in self.loops.items()
                                if not read <= set(self.steady)}
        return mine

    def fit(self, transfers, choose):
        """The rows of the machine, for the outputs that fit.

        An output with conditions of its own, such as a flag that is
        cleared by an input in every state, splits every transition in two.
        A few of them make more rows than a picture can show. If the
        outputs were not given with --outputs, an output is left out if it
        alone makes half as many rows again as the transitions have, and
        the others are taken, the cheapest first, as long as the rows stay
        below twice the rows of the transitions. An output that is left out
        here is written in the states with its conditions (self.own)."""
        targets, registered = list(self.targets), dict(self.registered)
        data = set(self.data)
        self.signals = {**dict(targets), **registered}
        self.registers = set(registered)
        self.own = {state: [] for state in range(len(self.names))}
        everything = [name for name, _ in targets] + list(registered)

        def attempt(names, limit):
            self.targets = [t for t in targets if t[0] in names]
            self.registered = {name: value
                               for name, value in registered.items()
                               if name in names}
            self.data = set(data)
            try:
                return self.make_rows(transfers, limit)
            except TooMany:
                return None

        rows = None if choose else attempt(everything, MAX_SPLITS)
        if rows is not None:
            return rows
        alone = attempt([], MAX_SPLITS)
        if alone is None:
            self.targets, self.registered = targets, registered
            rows = self.table_rows()
            return self.write_own(everything, rows, transfers, "")
        if not choose:
            raise Skip("its outputs depend on too many signals; choose "
                       "fewer of them with --outputs")
        rows = attempt(everything, len(alone))
        if rows is not None:
            return rows
        cost = {}
        for name in everything:
            rows = attempt([name], len(alone) * 3 // 2)
            if rows is not None:
                cost[name] = len(rows)
        kept = []
        for name in sorted(cost, key=lambda n: (cost[n], everything.index(n))):
            limit = min(2 * len(alone) + 8, MAX_SPLITS)
            if attempt(kept + [name], limit) is not None:
                kept.append(name)
        rows = attempt(kept, MAX_SPLITS)
        return self.write_own(everything, rows, transfers)

    def write_own(self, everything, rows, transfers,
                  hint=". Draw them with --outputs"):
        """Write the outputs that the rows leave out in the states, with
        their conditions, or name them. Returns the rows."""
        kept = [name for name, _ in self.targets] + list(self.registered)
        left = []
        for name in everything:
            if name in kept:
                continue
            found = self.find_own(name, transfers)
            if found is None:
                left.append(name)
            for state, cases in enumerate(found or []):
                self.own[state].extend(cases)
        if left:
            warn("left out the outputs with conditions of their own, which "
                 "would split the transitions too often: %s%s" % (
                     ", ".join(left), hint))
        return rows

    def table_rows(self):
        """The rows of a machine that depends on too many signals: the
        transitions as Yosys has them. A condition reads the inputs of the
        machine, and not the logic behind them. An output is only here if it
        has one value in each state."""
        machine, rows, self.nomatch = self.machine, [], []

        def possible(cube):
            return (machine.module.possible({**machine.fixed, **cube}) and
                    machine.happens(cube))
        self.possible = possible
        kept = {name for name, _ in self.targets} | set(self.registered)
        for state in range(len(self.names)):
            mine = self.enter(state)
            seen, memo = {}, {}
            always = self.environment(mine, {})
            for _, cube, target, outs in mine:
                # an input can read what the state decides
                told = {bit: machine.module.value(bit, always, self.cone,
                                                  memo, Touched())
                        for bit in cube}
                cube = {bit: want for bit, want in cube.items()
                        if told[bit] != want}
                env = self.environment(mine, cube)
                if (env is None or not possible(cube) or
                        any(told[bit] is not None for bit in cube)):
                    continue
                env, known = self.taken(env, outs), {}
                for name in sorted(kept):
                    value = self.output_value(name, env, known, Touched())
                    if value is None or seen.setdefault(name, value) != value:
                        kept.discard(name)
                rows.append((state, cube, target, seen))
        if len(rows) > MAX_SPLITS:
            raise Skip("it has more than %d transitions" % MAX_SPLITS)
        warn("'%s' of module '%s' depends on too many signals: its "
             "conditions stop at the inputs of the state machine, and the "
             "logic behind them is left out" % (
                 machine.name, module_name(machine.module.name)))
        self.targets = [t for t in self.targets if t[0] in kept]
        self.registered = {name: value for name, value in
                           self.registered.items() if name in kept}
        return [row[:3] + ({name: row[3][name] for name in kept},)
                for row in rows]

    def find_own(self, name, transfers):
        """The values of an output and when it has them, for each state:
        [(name, value, cubes)]. None if that takes too many conditions or
        cannot be worked out."""
        possible = self.machine.module.possible
        states = []
        for state in range(len(self.names)):
            cases = []
            try:
                self.split_own(name, self.enter(state), {}, cases)
            except TooMany:
                return None
            groups = {}
            for value, cube in cases:
                groups.setdefault(value, []).append(cube)
            if None in groups:
                if transfers and name in self.registers - self.data:
                    self.data.add(name)     # as in make_rows
                    return self.find_own(name, transfers)
                return None
            blocked = [cube for source, cube in self.nomatch
                       if source == state]
            found = []
            for value, cubes in groups.items():
                off = blocked + [cube for other, more in groups.items()
                                 if other != value for cube in more]
                found.append((name, value, minimise(cubes, off, possible)))
            if sum(len(cubes) for _, value, cubes in found
                   if value != HOLD) > MAX_PRODUCTS:
                return None
            states.append(found)
        return states

    def split_own(self, name, mine, cube, cases):
        """The values of one output in a state, as (value, cube). Unlike
        "split" this does not ask which transition is taken, as long as the
        output has the same value on all that are left."""
        env = self.environment(mine, cube)
        if env is None:
            return
        touched, read = Touched(), Touched()
        left = self.matching(mine, env, touched)
        if not left:
            return
        values = {self.output_value(name, self.taken(env, t[3]), {}, read)
                  for t, _ in left}
        ahead = list(read if None in values else ()) + list(touched)
        if (len(values) > 1 or None in values) and ahead:
            if len(cases) > MAX_CASES:
                raise TooMany()
            for level in (0, 1):
                self.split_own(name, mine, {**cube, ahead[0]: level}, cases)
            return
        cases.append((values.pop() if len(values) == 1 else None, cube))

    def choose_targets(self, known, wanted):
        """Public signals that the machine controls: (name, bits)."""
        module, machine = self.machine.module, self.machine
        inputs = set(machine.inputs)
        targets, seen = [], set()
        def declared(name):
            bits = [b for b in module.nets[name] if isinstance(b, int)]
            return (name not in module.ports, min(bits or [0]), name)

        for name in sorted(module.nets, key=declared):
            bits = module.nets[name]
            short = plain(name)
            if wanted is not None and short not in wanted:
                continue
            if tuple(bits) in seen:
                continue
            driven = all(isinstance(b, int) and (
                b in machine.outputs or b in machine.state_bits or
                (b in module.driver and module.driver[b][0] in self.cone))
                for b in bits)
            if not driven:
                continue
            free = module.leaves(bits, self.cone, known)
            wide = [b for b in free
                    if b not in inputs and not module.narrow(b)]
            if wanted is None and (wide or len(free - inputs) > 6):
                continue
            seen.add(tuple(bits))
            targets.append((short, bits))
        return targets

    def choose_registers(self, known, wanted, transfers):
        """Named registers that the machine loads with constants, and with
        transfers also the ones that it loads with data:
        name -> (bits of the register, bits of its next value)."""
        module, machine = self.machine.module, self.machine
        inputs = set(machine.inputs)
        next_bit = {}
        for cell in module.cells.values():
            if cell["type"] in FLIPFLOPS:
                next_bit.update(zip(cell["connections"]["Q"],
                                    cell["connections"]["D"]))

        def declared(name):
            bits = [b for b in module.nets[name] if isinstance(b, int)]
            return (name not in module.ports, min(bits or [0]), name)

        registers, seen = {}, set()
        for name in sorted(module.nets, key=declared):
            bits = module.nets[name]
            short = plain(name)
            if wanted is not None and short not in wanted:
                continue
            if tuple(bits) in seen or not all(
                    isinstance(b, int) and b in next_bit and
                    b not in machine.state_bits for b in bits):
                continue
            following = [next_bit[b] for b in bits]
            if not any(d in machine.outputs or (
                    d in module.driver and module.driver[d][0] in self.cone)
                    for d in following):
                continue               # the machine has no say in its value
            free = module.leaves(following, self.cone, known | set(bits))
            wide = [b for b in free
                    if b not in inputs and not module.narrow(b)]
            if wide or len(free - inputs) > 6:
                if not transfers:
                    continue           # loaded with data, not with constants
                self.data.add(short)
            seen.add(tuple(bits))
            registers[short] = (bits, following)
        return registers

    def split(self, mine, cube, rows):
        """Rows for the transitions of one state under a condition.

        The condition is a value for some of the signals that the machine and
        its outputs depend on. It is split in two on one more signal as long
        as it does not decide the transition that is taken or the value of an
        output."""
        env = self.environment(mine, cube)
        if env is None:
            return                     # these values cannot happen together
        touched = Touched()
        possible = self.matching(mine, env, touched)
        sure = all(match for _, match in possible)
        if not possible:
            if mine:
                self.nomatch.append((mine[0][0], cube))
            return
        values = {}
        if len(possible) == 1 or not touched:
            source, _, target, outs = possible[0][0]
            env, memo = self.taken(env, outs), {}
            for name in [name for name, _ in self.targets] + list(
                    self.registered):
                values[name] = self.output_value(name, env, memo, touched)
            sure = (sure or not touched) and None not in values.values()
        if (len(possible) > 1 or not sure) and touched:
            if len(rows) > self.limit:
                raise TooMany()
            # the signal that was met first: for a chain of "if" and
            # "else if" that is the condition that is tested first
            bit = next(iter(touched))
            for level in (0, 1):
                wider = dict(cube)
                wider[bit] = level
                self.split(mine, wider, rows)
            return
        for name, value in values.items():
            if value is None and name in self.registered:
                self.undecided.add(name)
            elif value is None:
                self.unknown.add(name)
        rows.append((source, cube, target,
                     {n: (HOLD if n in self.registered else 0)
                      if v is None else v for n, v in values.items()}))

    def environment(self, mine, cube):
        """The values that are known in a state under a condition, or None
        if they cannot happen together."""
        env = dict(self.machine.fixed)
        env.update(self.steady)
        if mine:
            env.update(self.machine.state_env(mine[0][0]))
        env.update(cube)
        implied = self.machine.module.implied(env)
        return None if implied is None else {**env, **implied}

    def matching(self, mine, env, touched):
        """The transitions that can be taken: [(transition, sure)]."""
        memo, found = {}, []
        for transition in mine:
            match = True
            for bit, want in transition[1].items():
                got = self.machine.module.value(bit, env, self.cone, memo,
                                                touched)
                if got is None:
                    match = None
                elif got != want:
                    match = False
                    break
            if match is not False:
                found.append((transition, match))
        return found

    def taken(self, env, outs):
        """The known values once a transition with these outputs is taken."""
        return {**env, **{bit: value or 0 for bit, value in
                          zip(self.machine.outputs, outs)
                          if isinstance(bit, int)}}

    def output_value(self, name, env, memo, touched):
        """The value of an output, or None if it is not decided."""
        if name in self.registers:
            work = self.transfer if name in self.data else self.next_value
            return work(*self.signals[name], env, touched)
        got = [self.machine.module.value(bit, env, self.cone, memo, touched)
               for bit in self.signals[name]]
        return (None if None in got else
                sum(v << i for i, v in enumerate(got)))

    def next_value(self, bits, following, env, touched):
        """What a register is loaded with: a number, HOLD if it keeps its
        value, or None if that is not decided."""
        module = self.machine.module
        # the next value is worked out for a register of zeros, of ones, and
        # of two mixed patterns: a bit that follows the register is kept, a
        # bit that does not is loaded with a constant
        patterns = [[0] * len(bits), [1] * len(bits),
                    [i % 2 for i in range(len(bits))],
                    [1 - i % 2 for i in range(len(bits))]]
        got = []
        for pattern in patterns:
            trial = dict(env)
            trial.update(zip(bits, pattern))
            memo = {}
            got.append([module.value(d, trial, self.cone, memo, touched)
                        for d in following])
        if any(None in values for values in got):
            return None
        if got == patterns:
            return HOLD
        if all(values == got[0] for values in got):
            # a constant, if it is one for every value of the register:
            # where that is not decided, the bits of the register are met
            # as signals, and the condition is split on them
            memo = {}
            now = [module.value(d, env, self.cone, memo, touched)
                   for d in following]
            if None in now:
                return None
            return sum(v << i for i, v in enumerate(now))
        return None

    def transfer(self, bits, following, env, touched):
        """What a register is loaded with, for a register that is loaded with
        data: a number, HOLD, ("=", text of the word), or None if that is
        not decided."""
        source = self.source(list(following), env, {}, touched, 0)
        if source is None:
            return None
        if source == list(bits):
            return HOLD
        if all(bit in ("0", "1") for bit in source):
            return sum(1 << i for i, bit in enumerate(source) if bit == "1")
        return ("=", self.machine.module.word(source))

    def source(self, bits, env, memo, touched, depth):
        """The word that reaches a register through the multiplexers in front
        of it, or None if a select is not decided."""
        module = self.machine.module
        drivers = [module.driver.get(bit) if isinstance(bit, int) else None
                   for bit in bits]
        if depth > 64 or not all(drivers) or len({d[0] for d in drivers}) != 1:
            return bits
        cell = module.cells[drivers[0][0]]
        conn = cell["connections"]
        if cell["type"] not in ("$mux", "$pmux") or (
                [d[2] for d in drivers] != list(range(len(conn["Y"])))):
            return bits

        def get(bit):
            return module.value(bit, env, self.cone, memo, touched)

        if cell["type"] == "$mux":
            select = get(conn["S"][0])
            if select is None:
                return None
            chosen = conn["B" if select else "A"]
        else:
            width = len(conn["A"])
            selects = [get(bit) for bit in conn["S"]]
            if None in selects or selects.count(1) > 1:
                return None
            chosen = conn["A"]
            if 1 in selects:
                k = selects.index(1)
                chosen = conn["B"][k * width:(k + 1) * width]
        return self.source(list(chosen), env, memo, touched, depth + 1)

    def shown(self, name, value):
        """True if an output with this value is written in the picture."""
        if isinstance(value, tuple):
            return True
        if name in self.registers:
            return value != HOLD and (value != 0 or self.holds[name])
        return bool(value)

    def drop_next_state(self, rows):
        """A signal that always holds the code of the next state is not an
        output."""
        codes = self.machine.codes
        for name, bits in list(self.targets):
            if len(codes) > 1 and all(r[3][name] == codes[r[2]] for r in rows):
                self.targets.remove((name, bits))

    def cube_text(self, cube):
        module = self.machine.module
        order = {bit: i for i, bit in enumerate(self.machine.inputs)}
        parts, used = [], set()
        # comparisons of the same two operands, to drop what another implies
        compared = {}
        for bit in cube:
            found = module.comparison(bit)
            if found:
                op = found[1] if cube[bit] else NEGATED[found[1]]
                compared.setdefault((found[0], found[2]), set()).add(op)
        equal = {left for (left, right), ops in compared.items()
                 if "==" in ops and right.isdigit()}
        for bit in sorted(cube, key=lambda b: (order.get(b, len(order)), b)):
            if bit in used:
                continue
            found = module.comparison(bit)
            if found:
                left, op, right = found
                if not cube[bit]:
                    op = NEGATED[op]
                ops = compared[(left, right)]
                if op == "!=" and (ops & {"<", ">", "<=", ">="} or (
                        left in equal and right.isdigit())):
                    continue          # implied by another condition
                if op in ("<=", ">=") and "!=" in ops:
                    op = op[0]
                parts.append("%s %s %s" % (left, op, right))
                continue
            if bit in module.public and module.public[bit][2] > 1:
                name = module.public[bit][0]
                bits = module.nets[name]
                if all(b in cube for b in bits):     # the whole word is given
                    used.update(bits)
                    value = sum(cube[b] << i for i, b in enumerate(bits))
                    parts.append("%s=%d" % (plain(name), value))
                    continue
            parts.append(plain(module.literal(bit)[1 - cube[bit]]))
        if len(parts) > 1:
            parts = ["(%s)" % part if re.search(r" [&|^]+ ", part) and
                     not part.startswith("!(") else part for part in parts]
        return " & ".join(parts)

    def output_text(self, name, value):
        if isinstance(value, tuple):
            return "%s <= %s" % (name, value[1])
        number = value if value < 10 else hex(value)
        if name in self.registers:
            return "%s <= %s" % (name, number)
        if len(self.signals[name]) == 1:
            return name
        return "%s=%s" % (name, number)

    def state_label(self, state):
        outputs = [self.output_text(name, value) for name, value in
                   self.moore[state].items() if self.shown(name, value)]
        return self.names[state], ", ".join(outputs)

    def state_lines(self, state):
        """The outputs of a state in lines that fit into its box."""
        outputs = [self.output_text(name, value) for name, value in
                   self.moore[state].items() if self.shown(name, value)]
        return pack(outputs, 16) + self.own_lines(state)

    def own_lines(self, state):
        """The outputs with conditions of their own, in a state."""
        lines = []
        for name, value, cubes in self.own[state]:
            if self.shown(name, value):
                text = self.output_text(name, value)
                if {} not in cubes:
                    text += " if " + self.condition(cubes)
                lines.extend(text.split("\n"))
        return lines

    def order(self):
        """States in breadth-first order from the reset state."""
        start = self.machine.reset if self.machine.reset is not None else 0
        seen, queue = [start], [start]
        while queue:
            state = queue.pop(0)
            for source, _, target, _ in self.machine.transitions:
                if source == state and target not in seen:
                    seen.append(target)
                    queue.append(target)
        seen.extend(s for s in range(len(self.names)) if s not in seen)
        return seen


# --------------------------------------------------------------------------
# Layout
# --------------------------------------------------------------------------

def place(diagram, layout, radius):
    """Coordinates in centimetres for each state."""
    states = diagram.order()
    count = len(states)
    # distance between two states: room for the longest label
    longest = max([text_box(lines, 0.14, 0.3)[0]
                   for edge, lines in diagram.edges.items()
                   if edge[0] != edge[1]] or [0])
    step = max(3.4, 2 * max(radius.values()) + 0.8 * longest + 0.6)
    if layout == "circle" and count == 2:
        layout = "row"
    if layout == "row":
        return {s: (step * i, 0.0) for i, s in enumerate(states)}
    if layout == "column":
        return {s: (0.0, -2.8 * i) for i, s in enumerate(states)}
    if count == 1:
        return {states[0]: (0.0, 0.0)}
    states = circle_order(diagram, states)
    size = step / (2 * math.sin(math.pi / count))
    positions = {}
    for i, state in enumerate(states):
        angle = math.radians(90 - 360.0 * i / count)
        positions[state] = (size * math.cos(angle), size * math.sin(angle))
    return positions


def circle_order(diagram, states):
    """Order on the circle that keeps connected states close together."""
    if not 3 < len(states) <= 8:
        return states
    count = len(states)
    edges = [e for e in diagram.edges if e[0] != e[1]]
    best, best_cost = states, None
    for rest in itertools.permutations(states[1:]):
        index = {s: i for i, s in enumerate((states[0],) + rest)}
        cost = 0
        for source, target in edges:
            step = (index[target] - index[source]) % count
            cost += min(step, count - step)
        if best_cost is None or cost < best_cost:
            best, best_cost = [states[0]] + list(rest), cost
    return best


def place_dot(diagram, shape):
    """Layout by Graphviz: positions of the states, the route of each edge
    as the points of a Bezier spline, and the place of each label."""
    if shutil.which("dot") is None:
        return None

    def inch(value):
        return "%.3f" % (value / 2.54)

    lines = ["digraph fsm {", "nodesep=0.45; ranksep=0.5; splines=true;",
             "node [shape=box, fixedsize=true, label=\"\", width=%s, "
             "height=%s];" % (inch(shape.width), inch(shape.height)),
             "edge [arrowhead=none, fontname=\"Courier\", fontsize=6.6];"]
    for state in diagram.order():
        lines.append("s%d;" % state)
    for edge, text in diagram.edges.items():
        # a label of the same size, for dot to make room for it
        label = "\\n".join("x" * (len(line) + 1) for line in text)
        lines.append("s%d -> s%d [label=\"%s\"];" % (edge + (label,)))
    lines.append("}")
    run = subprocess.run(["dot", "-Tplain"], input="\n".join(lines),
                         capture_output=True, text=True)
    if run.returncode != 0:
        return None
    positions, routes, places = {}, {}, {}
    for line in run.stdout.splitlines():
        part = line.split()
        if not part:
            continue
        if part[0] == "node":
            positions[int(part[1][1:])] = (2.54 * float(part[2]),
                                           2.54 * float(part[3]))
        elif part[0] == "edge":
            edge = (int(part[1][1:]), int(part[2][1:]))
            count = int(part[3])
            numbers = [2.54 * float(v) for v in part[4:4 + 2 * count]]
            routes[edge] = list(zip(numbers[0::2], numbers[1::2]))
            if diagram.edges[edge] != [""]:      # label text, then its place
                places[edge] = (2.54 * float(part[5 + 2 * count]),
                                2.54 * float(part[6 + 2 * count]))
    if (len(positions) != len(diagram.order()) or
            len(routes) != len(diagram.edges)):
        return None
    left = min(x for x, _ in positions.values())
    top = max(y for _, y in positions.values())

    def move(point):
        return point[0] - left, point[1] - top

    return ({s: move(p) for s, p in positions.items()},
            {e: [move(p) for p in route] for e, route in routes.items()},
            {e: move(p) for e, p in places.items()})


def gap(a, b):
    """Smallest difference between two angles in degrees."""
    return abs((a - b + 180) % 360 - 180)


def free_direction(state, positions, taken, choices):
    """The choice that is farthest from the used directions of a state."""
    x, y = positions[state]
    cx = sum(p[0] for p in positions.values()) / len(positions)
    cy = sum(p[1] for p in positions.values()) / len(positions)
    if math.hypot(x - cx, y - cy) > 1e-6:
        outward = math.degrees(math.atan2(y - cy, x - cx))
    else:
        outward = choices[0]

    def score(angle):
        room = min([gap(angle, t) for t in taken] or [180])
        return (-min(room, 90), round(gap(angle, outward)),
                choices.index(angle))

    return min(choices, key=score)


def bend(source, target, positions, radius, edges):
    """Bend of an edge in degrees (left is positive): around a state on the
    way, or to keep clear of the reverse edge."""
    if (target, source) in edges:
        return 15
    (x1, y1), (x2, y2) = positions[source], positions[target]
    dx, dy = x2 - x1, y2 - y1
    length = math.hypot(dx, dy)
    # the states on the way: the edge bends away from the first one, and
    # more for each further one, so that the edges of a row or a column lie
    # inside each other
    way, away = 0, 0
    for other, (x, y) in positions.items():
        if other in (source, target):
            continue
        along = ((x - x1) * dx + (y - y1) * dy) / (length * length)
        if not 0 < along < 1:
            continue
        side = (dx * (y - y1) - dy * (x - x1)) / length
        if abs(side) < radius[other] + 0.3:
            away = away or (-1 if side > 1e-6 else 1)
            way += 1
    return away * min(30 + 10 * way, 70)


def unit(angle):
    return math.cos(math.radians(angle)), math.sin(math.radians(angle))


class Shape:
    """The box of a state; all states of a picture have the same one."""

    def __init__(self, diagram):
        self.width, self.height = 1.5, 0.8
        for state in diagram.order():
            name, lines = diagram.state_label(state)[0], \
                diagram.state_lines(state)
            self.width = max([self.width, 0.2 * len(name) + 0.4] +
                             [0.14 * len(line) + 0.4 for line in lines])
            self.height = max(self.height, 0.43 + 0.39 * len(lines))

    def reach(self, angle):
        """Distance from the centre to the border in a direction."""
        x, y = unit(angle)
        return min(self.width / 2 / max(abs(x), 1e-6),
                   self.height / 2 / max(abs(y), 1e-6))

    def box(self, centre, margin=0.0):
        x, y = self.width / 2 + margin, self.height / 2 + margin
        return centre[0] - x, centre[1] - y, centre[0] + x, centre[1] + y


def crossing(a, b, c, d):
    """True if two line segments cross."""
    def side(p, q, r):
        return ((q[0] - p[0]) * (r[1] - p[1]) -
                (q[1] - p[1]) * (r[0] - p[0]))

    return (side(a, b, c) * side(a, b, d) < -1e-9 and
            side(c, d, a) * side(c, d, b) < -1e-9)


def line_hits_box(a, b, box):
    """True if a line segment touches a box."""
    corners = [(box[0], box[1]), (box[2], box[1]),
               (box[2], box[3]), (box[0], box[3])]
    return (box[0] <= a[0] <= box[2] and box[1] <= a[1] <= box[3] or
            box[0] <= b[0] <= box[2] and box[1] <= b[1] <= box[3] or
            crossing(a, b, corners[0], corners[2]) or
            crossing(a, b, corners[1], corners[3]))


# the least space between the columns and between the rows of the grid
GAP = (1.4, 1.7)


def place_grid(diagram, shape):
    """state -> (column, row): the cells of a grid where the edges are short,
    cross little, do not run through other states, and lead downwards.

    Pairs of cells are swapped at random, and a swap that makes the picture
    worse is kept less and less often (simulated annealing). The numbers are
    always the same ones, and so is the picture."""
    order = diagram.order()
    rank = {state: i for i, state in enumerate(order)}
    edges = sorted({tuple(sorted(edge, key=rank.get))
                    for edge in diagram.edges if edge[0] != edge[1]})
    pairs = list(itertools.combinations(edges, 2))
    columns = max(2, math.ceil(math.sqrt(len(order))))
    if len(order) == 1:
        return {order[0]: (0, 0)}
    rows = math.ceil(len(order) / columns) + 1
    cells = [(x, y) for y in range(rows) for x in range(columns)]
    # the box of a state in cells, when the columns and rows are closest
    wide = (shape.width / 2 + 0.12) / (shape.width + GAP[0])
    high = (shape.height / 2 + 0.12) / (shape.height + GAP[1])
    known = {}

    def blocks(p, q, s):
        """True if the line from cell p to cell q runs through cell s."""
        key = q[0] - p[0], q[1] - p[1], s[0] - p[0], s[1] - p[1]
        if key not in known:
            known[key] = line_hits_box((0, 0), key[:2], (
                key[2] - wide, key[3] - high, key[2] + wide, key[3] + high))
        return known[key]

    def cost(slots):
        at = {state: cells[i] for i, state in enumerate(slots)
              if state is not None}
        # the first state is at the top: there is room for the reset arrow
        total = 10 * at[order[0]][1]
        for a, b in edges:
            p, q = at[a], at[b]
            total += math.sqrt((p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2)
            total += 0.3 * (p[1] > q[1])
            total += 5 * sum(blocks(p, q, at[s]) for s in order
                             if s != a and s != b)
        return total + 3 * sum(
            crossing(at[a], at[b], at[c], at[d]) for (a, b), (c, d) in pairs)

    steps = min(2500, 1500000 // (len(pairs) + len(edges) * len(order) + 1))
    best = None
    for seed in range(3):
        draw_number = random.Random(seed).random
        slots = order + [None] * (len(cells) - len(order))
        now, heat = cost(slots), 3.0
        for _ in range(steps):
            best = min(best or (now, slots[:]), (now, slots[:]),
                       key=lambda entry: entry[0])
            i, j = (int(draw_number() * len(slots)) for _ in range(2))
            if slots[i] == slots[j]:
                continue
            slots[i], slots[j] = slots[j], slots[i]
            new = cost(slots)
            if new <= now or draw_number() < math.exp((now - new) / heat):
                now = new
            else:
                slots[i], slots[j] = slots[j], slots[i]
            heat *= 0.01 ** (1 / steps)
    return {state: cells[i] for i, state in enumerate(best[1])
            if state is not None}


def grid_bends(edges, positions, shape):
    """The bend of each edge of the grid: straight if nothing is in the way,
    else the flattest arc that keeps clear of the states and crosses few
    other edges. An edge and its reverse edge bend apart."""
    boxes = {state: shape.box(p, 0.12) for state, p in positions.items()}
    bends = {edge: 18 if edge[::-1] in edges else 0 for edge in edges}

    def path(edge, angle):
        curve = Curve(positions[edge[0]], positions[edge[1]], shape, angle)
        return curve.samples()[::3]

    def around(points):
        xs, ys = [x for x, _ in points], [y for _, y in points]
        return min(xs), min(ys), max(xs), max(ys)

    paths = {edge: path(edge, bends[edge]) for edge in edges}
    areas = {edge: around(points) for edge, points in paths.items()}

    def cost(edge, angle):
        points = path(edge, angle)
        area = around(points)
        total = 0.03 * abs(angle)
        # an edge and its reverse edge must not lie on each other
        if edge[::-1] in bends and angle + bends[edge[::-1]] < 30:
            total += 1000
        for state, box in boxes.items():
            if state not in edge and boxes_overlap(area, box):
                total += 20 * any(line_hits_box(p, q, box)
                                  for p, q in zip(points, points[1:]))
        for other, line in paths.items():
            if other != edge and boxes_overlap(area, areas[other]):
                total += 3 * sum(
                    crossing(a, b, c, d) for a, b in zip(points, points[1:])
                    for c, d in zip(line, line[1:]))
        return total

    for _ in range(2):
        for edge in edges:
            choices = ([18, 32, 48, -18, -32] if edge[::-1] in edges else
                       [0, 20, -20, 35, -35, 50, -50, 65, -65])
            bends[edge] = min(choices, key=lambda a: cost(edge, a))
            paths[edge] = path(edge, bends[edge])
            areas[edge] = around(paths[edge])
    return bends


class Curve:
    """The path of an edge between the borders of two states, as TikZ draws
    it for 'bend left'."""

    def __init__(self, a, b, shape, angle):
        self.points = None
        phi = math.degrees(math.atan2(b[1] - a[1], b[0] - a[0]))
        out, back = unit(phi + angle), unit(phi + 180 - angle)
        near, far = shape.reach(phi + angle), shape.reach(phi + 180 - angle)
        self.p0 = (a[0] + near * out[0], a[1] + near * out[1])
        self.p3 = (b[0] + far * back[0], b[1] + far * back[1])
        reach = math.hypot(self.p3[0] - self.p0[0], self.p3[1] - self.p0[1])
        reach *= 0.3915 if angle else 1 / 3.0
        self.p1 = (self.p0[0] + reach * out[0], self.p0[1] + reach * out[1])
        self.p2 = (self.p3[0] + reach * back[0], self.p3[1] + reach * back[1])

    def point(self, t):
        u = 1 - t
        w = (u ** 3, 3 * u * u * t, 3 * u * t * t, t ** 3)
        pts = (self.p0, self.p1, self.p2, self.p3)
        return (sum(k * p[0] for k, p in zip(w, pts)),
                sum(k * p[1] for k, p in zip(w, pts)))

    def normal(self, t):
        """Unit vector to the left of the direction of travel."""
        x1, y1 = self.point(max(t - 0.01, 0))
        x2, y2 = self.point(min(t + 0.01, 1))
        length = math.hypot(x2 - x1, y2 - y1) or 1
        return -(y2 - y1) / length, (x2 - x1) / length

    def samples(self):
        if self.points is None:
            self.points = [self.point(i / 24.0) for i in range(25)]
        return self.points


def text_box(lines, char, line):
    """Rough width and height in centimetres of a few lines of text."""
    return (max(len(text) for text in lines) * char + 0.16,
            len(lines) * line + 0.16)


def box_beside(point, direction, size):
    """A box of the given size that touches a point, on one side of it."""
    reach = (abs(direction[0]) * size[0] + abs(direction[1]) * size[1]) / 2
    x, y = point[0] + direction[0] * reach, point[1] + direction[1] * reach
    return (x - size[0] / 2, y - size[1] / 2, x + size[0] / 2, y + size[1] / 2)


def box_auto(point, normal, size):
    """The box of a label that TikZ places with 'auto' at a point of a path.

    TikZ anchors the label at a corner, or at the middle of a side where the
    path is horizontal or vertical."""
    dx = 0 if abs(normal[0]) < 0.05 else math.copysign(size[0] / 2, normal[0])
    dy = 0 if abs(normal[1]) < 0.05 else math.copysign(size[1] / 2, normal[1])
    x, y = point[0] + dx, point[1] + dy
    return (x - size[0] / 2, y - size[1] / 2, x + size[0] / 2, y + size[1] / 2)


def boxes_overlap(a, b, margin=0.04):
    return (a[0] < b[2] + margin and b[0] < a[2] + margin and
            a[1] < b[3] + margin and b[1] < a[3] + margin)


def box_hits_circle(box, centre, radius):
    x = min(max(centre[0], box[0]), box[2])
    y = min(max(centre[1], box[1]), box[3])
    return math.hypot(x - centre[0], y - centre[1]) < radius


class Labels:
    """Places the labels of the edges where they overlap nothing else."""

    CHOICES = [(0.5, 1), (0.5, -1), (0.38, 1), (0.62, 1), (0.38, -1),
               (0.62, -1), (0.27, 1), (0.73, 1), (0.27, -1), (0.73, -1),
               (0.17, 1), (0.83, 1), (0.17, -1), (0.83, -1)]

    def __init__(self):
        self.circles = []       # (centre, radius): states and loops
        self.boxes = []         # labels and the reset arrow
        self.curves = {}        # edge -> Curve
        self.cost = 0           # overlaps of the labels that were placed

    def penalty(self, box, own):
        count = 10 * sum(box_hits_circle(box, c, r) for c, r in self.circles)
        count += 10 * sum(boxes_overlap(box, other) for other in self.boxes)
        for edge, curve in self.curves.items():
            # a label touches its own edge, and must not lie across it
            room = 0.03 if edge != own else -0.08
            if any(box[0] - room < x < box[2] + room and
                   box[1] - room < y < box[3] + room
                   for x, y in curve.samples()):
                count += 5
        return count

    def place(self, edge, size):
        """(position on the edge, side) for a label of the given size."""
        curve = self.curves[edge]
        best = None
        for index, (t, side) in enumerate(self.CHOICES):
            nx, ny = curve.normal(t)
            box = box_auto(curve.point(t), (side * nx, side * ny), size)
            cost = (self.penalty(box, edge), index)
            if best is None or cost < best[0]:
                best = (cost, t, side, box)
            if cost[0] == 0:
                break
        self.boxes.append(best[3])
        self.cost += best[0][0]
        return best[1], best[2]


# --------------------------------------------------------------------------
# Graphviz and Mermaid
# --------------------------------------------------------------------------

def edge_labels(lines):
    """The labels of the transitions between two states: one per group of
    outputs. A line that ends in "|", "/" or "," goes on in the next line."""
    labels, parts = [], []
    for line in lines:
        parts.append(line)
        if not line.endswith((" |", " /", ",")):
            labels.append(parts)
            parts = []
    if parts:
        labels.append(parts)
    return labels


def shortened(paths):
    """At most eight paths, then "..."."""
    return paths[:8] + ["..."] if len(paths) > 8 else paths


def header(diagram, source_name, mark):
    machine = diagram.machine
    paths = machine.module.paths
    lines = ["%s Generated by rtl2fsm.py from %s: state register" % (
                 mark, source_name),
             "%s '%s' of module '%s'." % (mark, machine.name,
                                          module_name(machine.module.name))]
    if len(paths) > 1:
        lines.append("%s %d instances: %s." % (
            mark, len(paths), ", ".join(shortened(paths))))
    return lines


def dot_text(text):
    return '"%s"' % text.replace("\\", "\\\\").replace('"', '\\"')


def write_dot(diagram, source_name):
    machine = diagram.machine
    nodes = node_names(diagram.names)
    order = diagram.order()
    graph = re.sub(r"[\W_]+", "_", "%s_%s" % (
        module_name(machine.module.name), machine.name)).strip("_")
    out = header(diagram, source_name, "//")
    out += ["digraph %s {" % graph,
            "\tnode [shape=ellipse, style=filled, fillcolor=\"#ebf5eb\", "
            "fontname=\"Helvetica\"];",
            "\tedge [fontname=\"Helvetica\", fontsize=10];"]
    for state in order:
        name, moore = diagram.state_label(state)
        lines = [name] + [moore] * bool(moore) + diagram.own_lines(state)
        out.append("\t%s [label=\"%s\"];" % (
            nodes[state], "\\n".join(dot_text(line)[1:-1]
                                     for line in lines)))
    if machine.reset is not None:
        out.append("\treset_ [shape=point, style=invis];")
        out.append("\treset_ -> %s%s;" % (
            nodes[machine.reset], " [label=%s]" % dot_text(
                machine.reset_label) if machine.reset_label else ""))
    for edge in sorted(diagram.edges, key=lambda e: (order.index(e[0]),
                                                     order.index(e[1]))):
        for parts in edge_labels(diagram.edges[edge]):
            label = "\\n".join(dot_text(part)[1:-1] for part in parts)
            out.append("\t%s -> %s%s;" % (
                nodes[edge[0]], nodes[edge[1]],
                ' [label="%s"]' % label if label else ""))
    if diagram.anywhere:
        out.append("\tany_ [label=\"any state\", shape=plaintext, "
                   "style=\"\"];")
    for target, lines in sorted(diagram.anywhere.items()):
        out.append("\tany_ -> %s [label=\"%s\"];" % (
            nodes[target], "\\n".join(dot_text(line)[1:-1]
                                      for line in lines)))
    out.append("}")
    return "\n".join(out)


# characters that Mermaid would read as syntax, written as entity codes
MERMAID = {"#": "#35;", ";": "#59;", ":": "#58;", "<": "#lt;", ">": "#gt;",
           '"': "#quot;", "&": "#amp;"}


def mermaid_text(text):
    return "".join(MERMAID.get(char, char) for char in text)


def write_mermaid(diagram, source_name):
    machine = diagram.machine
    # the prefix keeps a state named "state" or "note" from being read as a
    # Mermaid keyword
    nodes = {state: "s_" + name
             for state, name in node_names(diagram.names).items()}
    order = diagram.order()
    out = header(diagram, source_name, "%%")
    out.append("stateDiagram-v2")
    for state in order:
        name, moore = diagram.state_label(state)
        texts = [name, moore] + diagram.own_lines(state)
        out.append("\t%s : %s" % (nodes[state], mermaid_text(
            " / ".join(text for text in texts if text))))
    if machine.reset is not None:
        out.append("\t[*] --> %s%s" % (
            nodes[machine.reset], " : " + mermaid_text(machine.reset_label)
            if machine.reset_label else ""))
    for edge in sorted(diagram.edges, key=lambda e: (order.index(e[0]),
                                                     order.index(e[1]))):
        for parts in edge_labels(diagram.edges[edge]):
            label = mermaid_text(" ".join(parts))
            out.append("\t%s --> %s%s" % (nodes[edge[0]], nodes[edge[1]],
                                          " : " + label if label else ""))
    if diagram.anywhere:
        out.append("\tany_ : any state")
    for target, lines in sorted(diagram.anywhere.items()):
        out.append("\tany_ --> %s : %s" % (
            nodes[target], mermaid_text(" ".join(lines))))
    return "\n".join(out)


# --------------------------------------------------------------------------
# TikZ
# --------------------------------------------------------------------------

TEX = {"\\": r"\textbackslash{}", "_": r"\_", "&": r"\&", "%": r"\%",
       "#": r"\#", "$": r"\$", "{": r"\{", "}": r"\}",
       "~": r"\textasciitilde{}", "^": r"\textasciicircum{}",
       "<": r"\textless{}", ">": r"\textgreater{}", "|": r"\textbar{}"}


def tex(text):
    return "".join(TEX.get(char, char) for char in text)


def coordinate(value):
    text = "%.2f" % value
    text = text.rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def node_names(names):
    result, used = {}, set()
    for state, name in enumerate(names):
        base = re.sub(r"[^a-z0-9]", "", name.lower()) or "s"
        if base[0].isdigit():
            base = "s" + base
        short, n = base, 2
        while short in used:
            short, n = "%s%d" % (base, n), n + 1
        used.add(short)
        result[state] = short
    return result


def draw(diagram, layout, source_name, inline=True):
    """The TikZ picture of a machine. If labels overlap something, the
    states are moved apart. If that does not help, the long labels are
    numbered and listed below the picture."""
    best, found = None, {}
    cells = None
    if layout in ("auto", "grid"):
        cells = place_grid(diagram, Shape(diagram))
    for numbered, sizes in ((False, (1, 1.15, 1.3, 1.5)),
                            (True, (1, 1.2, 1.4, 1.7, 2))):
        for grow in sizes:
            text, cost = draw_once(diagram, layout, source_name, inline,
                                   grow, numbered, cells, found)
            if not cost:
                return text
            if best is None or cost < best[0]:
                best = (cost, text)
    return best[1]


def number_labels(edges):
    """(labels, list): the labels with a number in the place of a long text,
    and the texts of the numbers."""
    short, listed = {}, []
    for edge, lines in edges.items():
        if len(lines) == 1 and len(lines[0]) <= 14 or not lines:
            short[edge] = lines
            continue
        if lines not in listed:
            listed.append(lines)
        short[edge] = ["(%d)" % (listed.index(lines) + 1)]
    return short, listed


def draw_once(diagram, layout, source_name, inline, grow, numbered, cells,
              found):
    machine = diagram.machine
    nodes = node_names(diagram.names)
    module = machine.module
    order = diagram.order()

    shape = Shape(diagram)
    # half of the size that counts between two states of a row or a column
    radius = dict.fromkeys(order, (
        shape.height if layout == "column" else shape.width) / 2)
    texts, listed = {**diagram.edges, **{
        (None, target): lines
        for target, lines in diagram.anywhere.items()}}, []
    if numbered:
        texts, listed = number_labels(texts)

    routes = places = None
    if layout == "auto":
        layout = "grid"
    if layout == "dot":
        routed = place_dot(diagram, shape)
        if routed:
            positions, routes, places = routed
        else:
            warn("cannot run Graphviz 'dot'; using the grid layout")
            layout = "grid"
            cells = place_grid(diagram, shape)
    if layout == "grid":
        widths = sorted(text_box(texts[edge], 0.14, 0.3)[0]
                        for edge in diagram.edges if edge[0] != edge[1] and
                        texts[edge]) or [0]
        across = shape.width + max(GAP[0], min(
            widths[len(widths) * 3 // 4], 3.2))
        positions = {state: (grow * across * x,
                             -grow * (shape.height + GAP[1]) * y)
                     for state, (x, y) in cells.items()}
    elif routes is None:
        positions = {state: (grow * x, grow * y) for state, (x, y) in
                     place(diagram, layout, radius).items()}
    labels = Labels()
    for state in order:
        labels.boxes.append(shape.box(positions[state]))

    # edges between different states, and the directions they use
    bends = {}
    if layout == "grid":
        # a larger picture only gives the edges more room, so bends that are
        # clear of all states stay good
        edges = [e for e in diagram.edges if e[0] != e[1]]
        bends = found.get(numbered) or grid_bends(edges, positions, shape)
        through = 0
        for edge in edges:
            points = Curve(positions[edge[0]], positions[edge[1]], shape,
                           bends[edge]).samples()
            through += sum(
                any(line_hits_box(p, q, shape.box(positions[state], 0.05))
                    for p, q in zip(points[::3], points[3::3]))
                for state in order if state not in edge)
        labels.cost += 10 * through
        if not through:
            found[numbered] = bends
    else:
        # the size that lies across the edges
        radius = dict.fromkeys(order, (
            shape.height if layout == "row" else shape.width) / 2)
    taken = {s: [] for s in positions}
    for edge in diagram.edges:
        source, target = edge
        if routes is not None:        # directions of the two ends of a route
            for state, near in ((source, routes[edge][1]),
                                (target, routes[edge][-2])):
                taken[state].append(math.degrees(math.atan2(
                    near[1] - positions[state][1],
                    near[0] - positions[state][0])))
            continue
        if source == target:
            continue
        if edge not in bends:
            bends[edge] = bend(source, target, positions, radius,
                               diagram.edges)
        (x1, y1), (x2, y2) = positions[source], positions[target]
        angle = math.degrees(math.atan2(y2 - y1, x2 - x1))
        taken[source].append(angle + bends[edge])
        taken[target].append(angle + 180 - bends[edge])
        labels.curves[edge] = Curve(positions[source], positions[target],
                                    shape, bends[edge])

    def beside(state, angle, distance, size):
        x, y = positions[state]
        dx, dy = unit(angle)
        reach = shape.reach(angle) + distance
        return box_beside((x + reach * dx, y + reach * dy), (dx, dy), size)

    side = None
    if machine.reset is not None:
        angle = free_direction(machine.reset, positions, taken[machine.reset],
                               [180, 90, 0, 270])
        taken[machine.reset].append(angle)
        side = {180: "left", 90: "top", 0: "right", 270: "bottom"}[angle]
        labels.boxes.append(beside(machine.reset, angle, 0, (0.3, 0.3)))
        labels.boxes.append(beside(machine.reset, angle, 0.3, (0.3, 0.3)))
        if machine.reset_label:
            labels.boxes.append(beside(machine.reset, angle, 0.6, text_box(
                [machine.reset_label], 0.14, 0.3)))

    # loops go where a state has room; their labels are at the far end
    loops = {}
    for edge in diagram.edges:
        source, target = edge
        if source != target or routes is not None:
            continue
        angle = free_direction(source, positions, taken[source],
                               [90, 0, 270, 180, 45, 135, 315, 225])
        loops[source] = angle
        taken[source].append(angle)
        dx, dy = unit(angle)
        box = beside(source, angle, 0.85, text_box(texts[edge], 0.14, 0.3))
        labels.cost += labels.penalty(box, edge)
        reach = shape.reach(angle) + 0.4
        labels.circles.append(((positions[source][0] + reach * dx,
                                positions[source][1] + reach * dy), 0.45))
        labels.boxes.append(box)

    # the arrows of the transitions that every state has: into a side or a
    # corner of the target, where they overlap least
    entries = {}
    for target in diagram.anywhere:
        lines = texts[None, target]
        lines = (["any state: " + lines[0]] if len(lines) == 1 else
                 ["any state:"] + lines)
        best = None
        for angle in (90, 180, 0, 270, 135, 45, 225, 315):
            dx, dy = (round(1.4 * v) for v in unit(angle))
            x, y = positions[target]
            tip = x + dx * shape.width / 2, y + dy * shape.height / 2
            scale = 0.6 if angle % 90 == 0 else 0.45
            tail = tip[0] + scale * dx, tip[1] + scale * dy
            size = text_box(lines, 0.14, 0.3)
            box = (tail[0] + (dx - 1) * size[0] / 2,
                   tail[1] + (dy - 1) * size[1] / 2,
                   tail[0] + (dx + 1) * size[0] / 2,
                   tail[1] + (dy + 1) * size[1] / 2)
            middle = (tip[0] + tail[0]) / 2, (tip[1] + tail[1]) / 2
            arrow = (min(middle[0], tail[0]) - 0.05,
                     min(middle[1], tail[1]) - 0.05,
                     max(middle[0], tail[0]) + 0.05,
                     max(middle[1], tail[1]) + 0.05)
            cost = (labels.penalty(box, None) + labels.penalty(arrow, None))
            if best is None or cost < best[0]:
                best = cost, angle, tail, (box, arrow)
        cost, angle, tail, boxes = best
        labels.cost += cost
        labels.boxes.extend(boxes)
        entries[target] = angle, tail, lines

    inputs = sorted({plain(module.literal(b)[0]) for b in diagram.input_bits})
    outputs = [name for name, _ in diagram.targets] + list(diagram.registered)
    outputs += sorted({name for cases in diagram.own.values()
                       for name, _, _ in cases})
    out = header(diagram, source_name, "%")
    if inputs:
        out.append("% Inputs: " + ", ".join(inputs) + ".")
    if outputs:
        out.append("% Outputs: " + ", ".join(outputs) +
                   "; outputs that are not listed are 0.")
    state_style = "fsm_state" if inline else "rtl_state"
    out.append(r"\begin{tikzpicture}[>=Stealth, thick, font=\sffamily,")
    out.append("\t%s/.append style={%sminimum width=%scm, "
               "minimum height=%scm}]" % (
                   state_style, "" if inline else
                   "rectangle, rounded corners=5pt, ",
                   coordinate(shape.width), coordinate(shape.height)))
    edge_style = "fsm_transition" if inline else "rtl_transition"
    for state in order:
        name, moore = diagram.state_label(state)
        style = state_style
        if state == machine.reset and not inline:
            style = "rtl_state_init"
            if machine.reset_label:
                style += "={%s}" % tex(machine.reset_label)
            if side != "left":
                style += ", rtl_init_from=" + side
        text = r"\\".join([tex(name)] + [
            r"\scriptsize " + tex(line)
            for line in diagram.state_lines(state)])
        x, y = positions[state]
        out.append("\t\\node[%s] (%s) at (%s,%s) {%s};" % (
            style, nodes[state], coordinate(x), coordinate(y), text))
    if inline and machine.reset is not None:
        anchor, shift, text_anchor = INIT[side]
        text = ""
        if machine.reset_label:
            text = " node[anchor=%s] {%s}" % (text_anchor,
                                              tex(machine.reset_label))
        out.append("\t\\draw[fsm_init] ([%s]%s.%s)%s -- (%s.%s);" % (
            shift, nodes[machine.reset], anchor, text, nodes[machine.reset],
            anchor))

    for target, (angle, tail, lines) in entries.items():
        out.append("\t\\draw[%s] (%s,%s) node[anchor=%s] {%s} -- (%s.%s);" % (
            edge_style, coordinate(tail[0]), coordinate(tail[1]),
            COMPASS[(angle + 180) % 360],
            r"\\".join(tex(line) for line in lines), nodes[target],
            COMPASS[angle]))

    if diagram.edges and routes is not None:
        def at(point):
            return "(%s,%s)" % (coordinate(point[0]), coordinate(point[1]))

        for edge in sorted(diagram.edges, key=lambda e: (order.index(e[0]),
                                                         order.index(e[1]))):
            route = routes[edge]
            path = "(%s)" % nodes[edge[0]]
            for i in range(1, len(route) - 2, 3):
                last = i + 2 == len(route) - 1
                path += " .. controls %s and %s .. %s" % (
                    at(route[i]), at(route[i + 1]),
                    "(%s)" % nodes[edge[1]] if last else at(route[i + 2]))
            out.append("\t\\draw[%s] %s;" % (edge_style, path))
            if edge in places:
                out.append("\t\\node[%s, auto=false] at %s {%s};"
                           % (edge_style, at(places[edge]), r"\\".join(
                               tex(line) for line in texts[edge])))
    elif diagram.edges:
        # short edges have the least room for a label: place those first
        placed = {}
        for edge in sorted(labels.curves, key=lambda e: math.hypot(
                positions[e[0]][0] - positions[e[1]][0],
                positions[e[0]][1] - positions[e[1]][1])):
            placed[edge] = labels.place(edge, text_box(texts[edge], 0.14,
                                                       0.3))
        out.append("\t\\path[%s]" % edge_style)
        ordered = sorted(diagram.edges, key=lambda e: (order.index(e[0]),
                                                       order.index(e[1])))
        for edge in ordered:
            source, target = edge
            label = r"\\".join(tex(line) for line in texts[edge])
            if source == target:
                angle = loops[source]
                options = "out=%d, in=%d, loop" % (angle + 15, angle - 15)
                node = ["anchor=%d" % ((angle + 180) % 360)]
            else:
                options = ""
                if bends[edge]:
                    options = "bend %s=%d" % (
                        "left" if bends[edge] > 0 else "right",
                        abs(bends[edge]))
                t, where = placed[edge]
                node = (["swap"] if where < 0 else []) + (
                    ["pos=%s" % coordinate(t)] if t != 0.5 else [])
            if label:
                label = "node%s {%s} " % (
                    "[%s]" % ", ".join(node) if node else "", label)
            out.append("\t(%s) edge%s %s(%s)" % (
                nodes[source], "[%s]" % options if options else "", label,
                nodes[target]))
        out[-1] += ";"
    if listed:
        lines = []
        for index, texts in enumerate(listed):
            lines += [("(%d) " % (index + 1) if first else r"\quad ") +
                      tex(line) for first, line in
                      zip([True] + [False] * len(texts), texts)]
        out.append("\t\\node[anchor=north west, align=left, "
                   "font=\\sffamily\\scriptsize, yshift=-0.4cm]")
        out.append("\t\tat (current bounding box.south west) {%s};"
                   % (r"\\" + "\n\t\t").join(lines))
    out.append(r"\end{tikzpicture}")
    return "\n".join(out), labels.cost


# --------------------------------------------------------------------------
# Datapath
# --------------------------------------------------------------------------

# text in the box of a cell that netlistsvg has no symbol for
SYMBOLS = {"$ne": "!=", "$eqx": "==", "$nex": "!=", "$mul": "*",
           "$div": "/", "$mod": "%", "$pow": "**", "$shl": "<<",
           "$sshl": "<<<", "$shr": ">>", "$sshr": ">>>", "$neg": "-",
           "$logic_not": "!", "$reduce_or": "|", "$reduce_bool": "|",
           "$reduce_and": "&"}
# cells that netlistsvg draws with a symbol
DRAWN = {"$add", "$sub", "$and", "$or", "$xor", "$xnor", "$not", "$eq",
         "$lt", "$le", "$gt", "$ge", "$logic_and", "$logic_or", "$mux",
         "$pmux", "$reduce_xor", "$reduce_xnor"}
MUXES = {"$mux", "$pmux"}


class Datapath:
    """The netlist of a module as a person draws it: the state machines and
    the logic around them are one box, the controller; the multiplexers in
    front of a register are one; and the registers have their names.

    The controller is a box without a function: its inputs are the signals
    that its outputs depend on. "sel" of a register chooses what it is loaded
    with and "en" says that it is loaded."""

    def __init__(self, module, machines):
        self.module = module
        self.known = set()          # bits that the machines drive
        self.machines = machines
        for machine in machines:
            self.known |= {b for b in machine.outputs if isinstance(b, int)}
            self.known |= set(machine.state_bits)
        self.cells = {}             # the cells that are drawn
        self.asked = []             # bits that decide the controller outputs
        self.outputs = {}           # output port of the controller -> bits
        self.next_bit = 1 + max(itertools.chain(
            module.driver, module.readers, module.public, [1]))
        self.registers = {cname: cell for cname, cell in module.cells.items()
                          if cell["type"] in FLIPFLOPS}
        self.find_directions()
        self.find_control()
        self.build()

    def find_directions(self):
        """Yosys does not know the directions of the ports of a module whose
        source it did not read: a bit that nothing else drives is taken as an
        output."""
        module = self.module
        given = {bit for port in module.ports.values()
                 if port["direction"] != "output" for bit in port["bits"]}
        for cname, cell in module.cells.items():
            ways = cell.setdefault("port_directions", {})
            for port, bits in cell["connections"].items():
                if port in ways:
                    continue
                wires = [bit for bit in bits if isinstance(bit, int)]
                ways[port] = "input" if not wires or any(
                    bit in given or bit in module.driver
                    for bit in wires) else "output"
                for index, bit in enumerate(bits):
                    if not isinstance(bit, int):
                        continue
                    if ways[port] == "output":
                        module.driver[bit] = (cname, port, index)
                    else:
                        module.readers.setdefault(bit, []).append(cname)

    def new_bits(self, count):
        self.next_bit += count
        return list(range(self.next_bit - count, self.next_bit))

    def whole(self, bits, kinds):
        """The cell whose complete output is the given word, or None."""
        found = self.module.driver.get(bits[0]) if bits else None
        if not found:
            return None
        cname, port, _ = found
        cell = self.module.cells[cname]
        if cell["type"] in kinds and cell["connections"][port] == bits:
            return cname
        return None

    def front(self, bits):
        """The multiplexers whose outputs, one after the other, are the
        given word, or None. There are several if a loop in the source
        assigns the bits one by one."""
        cells, low = [], 0
        while low < len(bits):
            cname = self.module.driver.get(bits[low], (None,))[0]
            cell = self.module.cells.get(cname, {"type": None})
            if cell["type"] not in MUXES:
                return None
            word = cell["connections"]["Y"]
            if bits[low:low + len(word)] != word:
                return None
            cells.append(cname)
            low += len(word)
        return cells

    def tree(self, front):
        """(sources, select bits, cells) of multiplexers that give the parts
        of one word, taken together with the ones in front of them that
        nothing else reads; None if the parts have different selects."""
        parts = [self.branches(cname) for cname in front]
        if any(len(words) != len(parts[0][0]) or selects != parts[0][1]
               for words, selects, _ in parts):
            return None
        sources = []
        for pieces in zip(*(words for words, _, _ in parts)):
            word = [bit for piece in pieces for bit in piece]
            if word not in sources and set(word) != {"x"}:
                sources.append(word)
        return sources, parts[0][1], [c for part in parts for c in part[2]]

    def branches(self, cname):
        words, selects, cells, todo = [], [], [], [cname]
        while todo:
            name = todo.pop()
            cells.append(name)
            conn = self.module.cells[name]["connections"]
            selects += conn["S"]
            width = len(conn["A"])
            for word in [conn["A"]] + [conn["B"][i:i + width] for i in
                                       range(0, len(conn["B"]), width)]:
                inner = self.whole(word, MUXES)
                if inner and inner not in cells and not any(
                        bit in self.module.public or
                        set(self.module.readers.get(bit, ())) != {name}
                        for bit in word):
                    todo.append(inner)
                else:
                    words.append(word)
        return words, selects, cells

    def find_control(self):
        """Cells that depend on a state and give a condition, or a word that
        is chosen from constants. The multiplexers of a register that is
        loaded with data are not among them."""
        module, data = self.module, set()
        for cell in self.registers.values():
            front = self.front(cell["connections"]["D"])
            found = self.tree(front) if front else None
            if found and any(
                    set(word) - {"0", "1", "x"} for word in found[0]
                    if word != cell["connections"]["Q"]):
                data |= set(found[2])
        self.control, self.controlled = set(), set(self.known)
        chosen = set()              # bits that are chosen from constants
        size = -1
        while size != len(self.controlled) + len(chosen):
            size = len(self.controlled) + len(chosen)
            for cname, cell in module.cells.items():
                if (cname in self.control or cname in data or
                        cell["type"] not in EVALUATED):
                    continue
                conn = cell["connections"]
                constants = cell["type"] in MUXES and all(
                    not isinstance(bit, int) or bit in chosen or
                    bit in self.controlled for bit in conn["A"] + conn["B"])
                if constants:
                    chosen.update(conn["Y"])
                if (constants or len(conn["Y"]) == 1) and any(
                        bit in self.controlled for port, bits in conn.items()
                        if port != "Y" for bit in bits):
                    self.control.add(cname)
                    self.controlled.update(conn["Y"])

    def ask(self, name, bits, reasons):
        """An output of the controller that depends on the bits "reasons"."""
        while name in self.outputs and self.outputs[name] != bits:
            name += "'"
        self.outputs[name] = bits
        self.asked += reasons
        return bits

    def choose(self, name, sources, selects):
        """The word that the controller chooses from several ones."""
        if len(sources) == 1:
            return sources[0]
        bits = {bit for word in sources for bit in word
                if isinstance(bit, int)}
        if bits <= self.controlled:
            # only constants and conditions: the controller gives the value
            return self.ask(name, self.new_bits(len(sources[0])),
                            selects + sorted(bits))
        select = self.ask(name + " sel", self.new_bits(
            (len(sources) - 1).bit_length()), selects)
        out = self.new_bits(len(sources[0]))
        ports = (["A", "B"] if len(sources) == 2 else
                 [str(i) for i in range(len(sources))])
        self.add("mux of " + name, "$mux" if len(sources) == 2 else "mux",
                 dict(zip(ports, sources), S=select), {"Y": out})
        return out

    def add(self, name, kind, inputs, outputs):
        while name in self.cells:
            name += "'"
        directions = dict.fromkeys(inputs, "input")
        directions.update(dict.fromkeys(outputs, "output"))
        self.cells[name] = {
            "type": kind, "parameters": {}, "attributes": {},
            "port_directions": directions,
            "connections": {port: list(bits) for port, bits in
                            itertools.chain(inputs.items(),
                                            outputs.items())}}

    def add_register(self, cname):
        conn = self.registers[cname]["connections"]
        name = self.module.word(conn["Q"])
        inputs = {"D": conn["D"]}
        front = self.front(conn["D"])
        found = self.tree(front) if front else None
        if found:
            sources, selects, _ = found
            loaded = [word for word in sources if word != conn["Q"]]
            if loaded and self.controlled & set(itertools.chain(
                    selects, *loaded)):
                inputs["D"] = self.choose(name, loaded, selects)
                if len(loaded) < len(sources):
                    inputs["EN"] = self.ask(name + " en", self.new_bits(1),
                                            selects)
        for port in ("ARST",) + (("CLK",) if self.clocks > 1 else ()):
            if port in conn:
                inputs[port] = conn[port]
        self.add(cname, name, inputs, {"Q": conn["Q"]})

    def add_cell(self, cname):
        """Draw the cell that drives a bit."""
        module = self.module
        cell = module.cells[cname]
        kind = cell["type"]
        if cname in self.registers:
            self.add_register(cname)
            return
        ways = cell["port_directions"]
        inputs = {port: bits for port, bits in cell["connections"].items()
                  if ways[port] == "input"}
        outputs = {port: bits for port, bits in cell["connections"].items()
                   if ways[port] != "input"}
        if kind in MUXES:
            sources, selects, _ = self.tree([cname])
            if sources and self.controlled & set(selects):
                out = outputs["Y"]
                name = module.signal(out, 0) or unnamed(
                    module.hidden.get(out[0], "mux"))
                chosen = self.choose(name, sources, selects)
                self.same.update(zip(out, chosen))
                return
        elif kind not in DRAWN:
            if kind.startswith("$") and not kind.startswith("$paramod"):
                kind = SYMBOLS.get(kind, kind[1:])
            else:
                kind = "%s: %s" % (plain(cname), module_name(kind))
        self.add(cname, kind, inputs, outputs)

    def build(self):
        module = self.module
        self.clocks = len({cell["connections"]["CLK"][0] for cell in
                           module.cells.values()
                           if "CLK" in cell.get("connections", {})})
        self.same = {}              # bit -> bit that is drawn in its place
        self.inputs = {}            # input port of the controller -> bits
        done, seen = set(), 0
        for machine in self.machines:
            self.asked += machine.inputs + [
                bit for bit in machine.fixed if isinstance(bit, int)]
        # a cell that has side effects is drawn although nothing reads it
        todo = [bit for port in module.ports.values()
                if port["direction"] != "input" for bit in port["bits"]]
        for cname, cell in module.cells.items():
            if cell["type"] != "$fsm" and not any(
                    way == "output" and cell["connections"][port]
                    for port, way in cell["port_directions"].items()):
                self.add_cell(cname)
                done.add(cname)
        while True:
            for cell in list(self.cells.values())[seen:]:
                for port, way in cell["port_directions"].items():
                    if way == "input":
                        todo += cell["connections"][port]
            seen = len(self.cells)
            if not todo:
                leaves = module.leaves(self.asked, self.control, self.known)
                self.asked, todo = [], sorted(leaves - set(
                    itertools.chain(*self.inputs.values())))
                self.name_inputs(todo)
                if not todo:
                    break
            bit = todo.pop()
            if not isinstance(bit, int) or bit not in module.driver:
                continue
            cname = module.driver[bit][0]
            if bit in self.controlled:
                if not any(bit in bits for bits in self.outputs.values()):
                    word = [bit]
                    if cname in self.control:
                        word = module.cells[cname]["connections"]["Y"]
                    self.ask(self.output_name(word), word, word)
            elif cname not in done:
                done.add(cname)
                before = len(self.same)
                self.add_cell(cname)
                if len(self.same) != before:
                    todo += [self.same[b] for b in
                             module.cells[cname]["connections"]["Y"]]
        for machine in self.machines[:1]:
            names = ", ".join(m.name for m in self.machines)
            for name in set(self.inputs) & set(self.outputs):
                # a cell cannot have two ports with one name
                self.outputs[name + " next"] = self.outputs.pop(name)
            self.add("$controller", "controller (%s)" % names, self.inputs,
                     self.outputs)
        for cell in self.cells.values():
            for port, bits in cell["connections"].items():
                if cell["port_directions"][port] == "input":
                    cell["connections"][port] = self.drawn(bits)

    def drawn(self, bits):
        out = []
        for bit in bits:
            while bit in self.same:
                bit = self.same[bit]
            out.append("x" if bit == "z" else bit)
        return out

    def output_name(self, word):
        """Name of a controller output: the signal, or what it is for."""
        module = self.module
        if word[0] not in module.public:
            for cell in self.registers.values():
                conn = cell["connections"]
                if word[0] in conn["D"]:
                    low = conn["D"].index(word[0])
                    return module.word(conn["Q"][low:low + len(word)])
        if len(word) == 1:
            return module.literal(word[0])[0]
        return module.signal(word, 0) or unnamed(
            module.hidden.get(word[0], "word"))

    def name_inputs(self, bits):
        """Input ports of the controller; the bits of a word are one port."""
        words = {}
        for bit in bits:
            name = (self.module.public[bit][0] if bit in self.module.public
                    else self.module.literal(bit)[0])
            words.setdefault(name, []).append(bit)
        for name, word in words.items():
            word.sort(key=lambda b: self.module.public.get(b, (0, 0))[1])
            while name in self.inputs:
                name += "'"
            self.inputs[name] = word

    def netlist(self):
        """The drawing as a JSON netlist for netlistsvg."""
        ports, read = {}, set()
        for cell in self.cells.values():
            for port, bits in cell["connections"].items():
                if cell["port_directions"][port] == "input":
                    read.update(bits)
        for name, port in self.module.ports.items():
            bits = port["bits"]
            if port["direction"] == "input":
                if not read & set(bits):    # such as the clock
                    continue
            else:
                bits = self.drawn(bits)
            # netlistsvg has no port of both directions
            ports[name] = {"direction": "input" if port["direction"] ==
                           "input" else "output", "bits": bits}
        name = module_name(self.module.name)
        return {"creator": "rtl2fsm " + __version__, "modules": {
            name: {"attributes": {"top": 1}, "ports": ports,
                   "cells": self.cells, "netnames": {}}}}


# --------------------------------------------------------------------------

def write(name, text):
    """Write to a file, or to the standard output without a name."""
    if name:
        with open(name, "w") as handle:
            handle.write(text)
    else:
        sys.stdout.write(text)


def main():
    parser = argparse.ArgumentParser(
        description="Draw the state machines of a Verilog design as TikZ "
                    "pictures.",
        epilog="Yosys passes: read_verilog -pwires; hierarchy; " + PASSES +
               "; write_json")
    parser.add_argument("files", nargs="*", help="Verilog source files")
    parser.add_argument("--json", metavar="FILE",
                        help="read a Yosys JSON netlist and do not run Yosys")
    parser.add_argument("--top", metavar="MODULE", help="top module")
    parser.add_argument("--sv", action="store_true",
                        help="read the files as SystemVerilog")
    parser.add_argument("--state", metavar="NAME", action="append",
                        default=[],
                        help="take this register as a state register "
                             "although Yosys does not (NAME or MODULE.NAME; "
                             "can be given more than once)")
    parser.add_argument("--strict", action="store_true",
                        help="draw only the registers that Yosys takes as "
                             "state registers on its own, and the ones "
                             "given with --state")
    parser.add_argument("--fsm", metavar="NAME",
                        help="draw only the machine with this state register "
                             "(NAME, MODULE.NAME, or the path of an instance "
                             "such as top.u_tx.NAME, or the end of one)")
    parser.add_argument("--list", action="store_true",
                        help="list the state machines and stop")
    parser.add_argument("--outputs", metavar="A,B",
                        help="signals to draw as outputs (default: the "
                             "signals that depend only on the state and on "
                             "conditions)")
    parser.add_argument("--transfers", action="store_true",
                        help="also write the registers that are loaded with "
                             "data, such as 'a <= a - b'")
    parser.add_argument("--datapath", action="store_true",
                        help="write the registers, multiplexers and operators "
                             "of the module around its controller, as a JSON "
                             "netlist that netlistsvg draws, and not the "
                             "state machine. --fsm chooses the module")
    parser.add_argument("--else", dest="otherwise", action="store_true",
                        help="label the transition with the longest "
                             "condition out of a state 'else', where the "
                             "drawn transitions of the state cover every "
                             "case")
    parser.add_argument("--self-loops", action="store_true",
                        help="draw the transitions that stay in a state and "
                             "set no output")
    parser.add_argument("--no-common", dest="common", action="store_false",
                        help="draw a transition that every state has once "
                             "for each state, and not once as an arrow from "
                             "'any state'")
    parser.add_argument("--layout", default="auto",
                        choices=["auto", "grid", "circle", "row", "column",
                                 "dot"],
                        help="placement of the states. dot uses Graphviz for "
                             "the states and the routes of the edges. "
                             "Default: grid")
    parser.add_argument("--format", default="tikz",
                        choices=["tikz", "dot", "mermaid"],
                        help="tikz (default): TikZ pictures for LaTeX. dot: "
                             "Graphviz digraphs. mermaid: Mermaid state "
                             "diagrams. --layout, --styles and --standalone "
                             "are for tikz only")
    parser.add_argument("--version", action="version",
                        version="rtl2fsm " + __version__)
    parser.add_argument("--styles", default="inline",
                        choices=["inline", "package"],
                        help="inline (default): the output defines the "
                             "styles it uses and needs only TikZ. package: "
                             "the output uses the styles of the "
                             "register-transfer-level LaTeX package")
    parser.add_argument("--standalone", action="store_true",
                        help="write a complete document, not only the picture")
    parser.add_argument("--yosys", default="yosys", metavar="PATH",
                        help="Yosys executable")
    parser.add_argument("-o", "--output", metavar="FILE",
                        help="output file (default: standard output)")
    args = parser.parse_args()

    if args.json:
        if args.state or args.strict:
            parser.error("--state and --strict need the Verilog files, not "
                         "--json")
        try:
            with open(args.json) as handle:
                design = json.load(handle)
        except OSError as error:
            fail("cannot read %s: %s" % (args.json, error.strerror))
        except ValueError:
            fail("%s is not a JSON netlist of Yosys" % args.json)
        source_name = os.path.basename(args.json)
    elif args.files:
        design = run_yosys(args.files, args.top, args.sv, args.yosys,
                           args.state, args.strict)
        source_name = ", ".join(os.path.basename(f) for f in args.files)
    else:
        parser.error("give Verilog files or --json")

    machines = []
    paths = instance_paths(design)
    for mname, data in design.get("modules", {}).items():
        module = Module(mname, data, paths(mname))
        for cname, cell in module.cells.items():
            if cell["type"] == "$fsm":
                machines.append(Machine(module, cname))
    # registers that Yosys looked at and did not take
    refused = []
    for mname, register, reasons in design.get("rtl2fsm", {}).get(
            "refused", []):
        if not any(m.name == register and plain(m.module.name) == mname
                   for m in machines):
            refused.append("Yosys did not take register '%s' of module '%s' "
                           "as a state register (%s)." % (
                               register, mname, "; ".join(reasons)) + (
                               " Draw it with --state " + register
                               if re.match(r"^\w+$", register) else ""))
    if not machines and not args.datapath:
        fail("Yosys found no state machine. " + (
            "\n".join(refused) if refused else
            "It looks for a register that is only compared with constants "
            "and assigned constants. If the design has one, name it with "
            "--state NAME."))
    if args.list:
        for machine in machines:
            print("%s in module %s: %d states" % (
                machine.name, module_name(machine.module.name),
                len(machine.codes)))
            for path in shortened(machine.module.paths):
                if "." in path:         # not the top module
                    print("  " + path)
        for text in refused:
            warn(text)
        return
    every = machines
    if args.fsm:
        where, _, register = args.fsm.rpartition(".")
        machines = [m for m in machines if m.name == register and (
            where in ("", plain(m.module.name),
                      module_name(m.module.name).split()[0]) or
            any(("." + path).endswith("." + where)
                for path in m.module.paths))]
        if not machines:
            fail("no state machine named '%s' (see --list)" % args.fsm)

    if args.datapath:
        modules = {m.module.name: m.module for m in machines}
        if len(modules) > 1:
            fail("there are state machines in several modules; choose one "
                 "with --fsm (see --list)")
        if not modules:
            modules = {name: Module(name, data) for name, data in
                       design.get("modules", {}).items()
                       if "top" in data.get("attributes", {})}
            if not modules:
                fail("the netlist has no top module")
        (name, module), = modules.items()
        machines = [m for m in every if m.module.name == name]
        write(args.output, json.dumps(Datapath(module, machines).netlist(),
                                      indent=1) + "\n")
        return

    wanted = None
    if args.outputs is not None:
        wanted = [name.strip() for name in args.outputs.split(",")
                  if name.strip()]
    inline = args.styles == "inline"
    pictures = []
    for machine in machines:
        if machine.lost is not None:
            warn("the initial value %d of '%s' is a state that the machine "
                 "never returns to. Yosys does not extract such a state: "
                 "it and its transitions are missing in the picture"
                 % (machine.lost, machine.name))
        machine.find_sync_reset()
        try:
            diagram = Diagram(machine, wanted, args.self_loops,
                              args.transfers, args.otherwise,
                              args.common)
        except Skip as reason:
            warn("cannot draw '%s' of module '%s': %s" % (
                machine.name, module_name(machine.module.name), reason))
            continue
        if args.format == "dot":
            pictures.append(write_dot(diagram, source_name))
        elif args.format == "mermaid":
            pictures.append(write_mermaid(diagram, source_name))
        else:
            pictures.append(draw(diagram, args.layout, source_name, inline))
    if not pictures:
        sys.exit(1)
    text = "\n\n".join(pictures) + "\n"
    if args.format != "tikz":
        pass
    elif inline:
        setup = "\\usetikzlibrary{%s}\n%s\n" % (LIBRARIES, STYLES)
    else:
        setup = "\\usepackage{register-transfer-level}\n"
    if args.format != "tikz":
        pass
    elif args.standalone:
        text = ("\\documentclass[tikz, border=10pt]{standalone}\n" + setup +
                "\n\\begin{document}\n\n" + text + "\n\\end{document}\n")
    elif inline:
        text = ("% The pictures need \\usepackage{tikz} and the lines below, "
                "once per document.\n" + setup + "\n" + text)
    write(args.output, text)


if __name__ == "__main__":
    main()
