#!/usr/bin/env python3
"""Random state machines, checked against a simulation.

    python3 tests/fuzz.py                     seeds 0 to 199
    python3 tests/fuzz.py --seeds 200 5000    other seeds
    python3 tests/fuzz.py --keep DIR          keep the Verilog files in DIR

Each seed gives a small Verilog module with a state machine: two to six
states, conditions on single inputs and on words that are compared with
constants and with each other, nested "if" and "case", outputs that depend
on the state (Moore) and on the transition (Mealy), registered outputs, and
two outputs with conditions of their own.
The script extracts the machine, and every state and input combination is
simulated and compared with the rows and with the labels of the picture
(see "simulate" in test_rtl2fsm.py).

A seed ends as one of
  ok      the simulation agrees
  none    Yosys found no state machine, or one state is left after it
          removed the states that cannot be reached
  FAIL    the script stopped, or the simulation does not agree: a bug

Needs Yosys and Icarus Verilog. Set the environment variable YOSYS to use
a Yosys that is not on the PATH.
"""

import argparse
import contextlib
import io
import os
import random
import shutil
import sys
import tempfile
import traceback
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import rtl2fsm  # noqa: E402
import test_rtl2fsm  # noqa: E402

COMPARISONS = ["==", "==", "!=", "<", "<=", ">", ">="]


def design(seed):
    """(Verilog text, {input: width}, (reset input, inactive level))."""
    rng = random.Random(seed)
    count = rng.randint(2, 6)
    width = max(1, (count - 1).bit_length()) + (rng.random() < 0.2)
    bits = ["i%d" % k for k in range(rng.randint(1, 3))]
    has_sel = rng.random() < 0.4          # a word of two bits
    has_n = rng.random() < 0.5            # a word that is compared
    has_k = has_n and rng.random() < 0.5  # a second word to compare it with
    asynchronous = rng.random() < 0.4
    low = rng.random() < 0.3
    reset = "rst_n" if low else "rst"
    one_process = rng.random() < 0.5
    mealy = 0 if one_process else rng.randint(0, 2)
    registers = [rng.choice([1, 1, 2, 3])
                 for _ in range(rng.randint(0, 2) if one_process else 0)]
    cleared = [rng.random() < 0.3 for _ in registers]
    moore = rng.randint(0, 2)
    if not (mealy or registers or moore):
        moore = 1                # a machine without outputs is removed
    codes = list(range(count))
    if rng.random() < 0.3:
        codes = rng.sample(range(1 << width), count)
    states = ["S%d" % k for k in range(count)]
    target = "state" if one_process else "nxt"
    assign = "<=" if one_process else "="

    def atom():
        chance = rng.random()
        if has_sel and chance < 0.3:
            return "sel %s 2'd%d" % (rng.choice(["==", "!="]),
                                     rng.randint(0, 3))
        if has_n and chance > 0.6:
            if has_k and rng.random() < 0.4:
                return "n %s k" % rng.choice(COMPARISONS)
            if rng.random() < 0.15:
                return rng.choice(["!n", "|n", "n[1]", "!n[0]"])
            return "n %s 3'd%d" % (rng.choice(COMPARISONS),
                                   rng.randint(0, 7))
        first = rng.choice(bits)
        if chance < 0.5:
            return first
        if chance < 0.7:
            return "!" + first
        return "%s %s %s" % (first, rng.choice("&|^"), rng.choice(bits))

    def leaf(indent):
        lines = ["%s%s %s %s;" % (indent, target, assign,
                                  rng.choice(states))]
        for k in range(mealy):
            if rng.random() < 0.4:
                lines.append("%sm%d = 1;" % (indent, k))
        for k, size in enumerate(registers):
            if rng.random() < 0.4:
                lines.append("%sr%d <= %d'd%d;" % (
                    indent, k, size, rng.randint(0, (1 << size) - 1)))
        return lines

    def case(word, size, depth, indent):
        lines = ["%scase (%s)" % (indent, word)]
        values = rng.sample(range(1 << size), rng.randint(1, size + 1))
        for value in values:
            lines.append("%s  %d'd%d: begin" % (indent, size, value))
            lines += tree(depth - 1, indent + "    ")
            lines.append(indent + "  end")
        lines.append(indent + "  default: begin")
        lines += tree(depth - 1, indent + "    ")
        return lines + [indent + "  end", indent + "endcase"]

    def tree(depth, indent):
        if depth == 0 or rng.random() < 0.3:
            return leaf(indent)
        if has_n and rng.random() < 0.2:
            return case("n", 3, depth, indent)
        if has_sel and rng.random() < 0.25:
            return case("sel", 2, depth, indent)
        lines = ["%sif (%s) begin" % (indent, atom())]
        lines += tree(depth - 1, indent + "  ")
        if rng.random() < 0.8:
            lines.append(indent + "end else begin")
            lines += tree(depth - 1, indent + "  ")
        return lines + [indent + "end"]

    ports = ["input clk", "input " + reset] + ["input " + b for b in bits]
    ports += ["input [1:0] sel"] * has_sel + ["input [2:0] n"] * has_n
    ports += ["input [2:0] k"] * has_k
    ports += ["output reg m%d" % k for k in range(mealy)]
    ports += ["output reg [%d:0] r%d" % (size - 1, k)
              for k, size in enumerate(registers)]
    ports += ["output mo%d" % k for k in range(moore)]
    text = ["module fuzz(%s);" % ", ".join(ports)]
    text += ["localparam %s = %d'd%d;" % (state, width, code)
             for state, code in zip(states, codes)]
    text.append("reg [%d:0] state%s;" % (width - 1,
                                        "" if one_process else ", nxt"))
    for k in range(moore):
        chosen = rng.sample(states, rng.randint(1, max(1, count - 1)))
        text.append("assign mo%d = %s;" % (k, " | ".join(
            "(state == %s)" % state for state in chosen)))
    clocked = "always @(posedge clk%s)" % (
        " or %s %s" % ("negedge" if low else "posedge", reset)
        if asynchronous else "")
    active = ("!" if low else "") + reset
    body = ["  case (state)"]
    for state in states:
        body.append("    %s: begin" % state)
        body += tree(rng.randint(1, 3), "      ")
        body.append("    end")
    if not one_process or rng.random() < 0.5:
        body.append("    default: %s %s %s;" % (target, assign, states[0]))
    body.append("  endcase")
    if rng.random() < 0.5:           # a transition that every state has
        body += ["  if (%s) begin" % atom()] + leaf("    ") + ["  end"]
    if one_process:
        text += [clocked, "  if (%s) begin" % active,
                 "    state <= %s;" % states[0]]
        text += ["    r%d <= 0;" % k for k in range(len(registers))]
        text.append("  end else begin")
        text += ["  r%d <= 0;" % k for k in range(len(registers))
                 if cleared[k]]
        text += body + ["  end"]
    else:
        text.append("always @(*) begin")
        text.append("  nxt = state;" + "".join(
            " m%d = 0;" % k for k in range(mealy)))
        text += body + ["end", clocked,
                        "  if (%s) state <= %s; else state <= nxt;" % (
                            active, states[0])]
    # outputs with conditions of their own, last: the seeds keep the rest
    text[0] = text[0][:-2] + ", output own, output reg flag);"
    text += ["assign own = (state == %s) & (%s) & (%s);" % (
                 rng.choice(states), atom(), atom()),
             clocked, "  if (%s) flag <= 0;" % active,
             "  else if (%s) flag <= 0;" % atom(),
             "  else if (state == %s) flag <= 1;" % rng.choice(states)]
    text.append("endmodule")
    inputs = {name: 1 for name in bits}
    inputs.update({"sel": 2} if has_sel else {})
    inputs.update({"n": 3} if has_n else {})
    inputs.update({"k": 3} if has_k else {})
    return "\n".join(text) + "\n", inputs, (reset, 1 if low else 0)


class Checks(unittest.TestCase):
    """Only here for the assert methods that "simulate" calls."""

    def runTest(self):
        pass


def check(seed, yosys, folder):
    """("ok", "none" or "FAIL", details) for one seed."""
    text, inputs, reset = design(seed)
    path = os.path.join(folder, "fuzz%d.v" % seed)
    with open(path, "w") as handle:
        handle.write(text)
    said = io.StringIO()
    try:
        with contextlib.redirect_stderr(said):
            netlist = rtl2fsm.run_yosys([path], "fuzz", False, yosys)
            if "rtl2fsm" in netlist:
                # Yosys refused the register (it has one bit): force it
                try:
                    netlist = rtl2fsm.run_yosys([path], "fuzz", False,
                                                yosys, ["state"])
                except SystemExit:
                    return "none", "refused"
            module = rtl2fsm.Module("fuzz", netlist["modules"]["fuzz"])
            cells = [name for name, cell in module.cells.items()
                     if cell["type"] == "$fsm"]
            if not cells:
                return "none", ""
            machine = rtl2fsm.Machine(module, cells[0])
            if len(machine.codes) < 2:
                return "none", "one state"
            machine.find_sync_reset()
            diagram = rtl2fsm.Diagram(machine, None, True)
            case = {"name": "fuzz", "file": path, "top": "fuzz",
                    "sv": False, "fsm": "state",
                    "sim": {"inputs": inputs, "reset": reset,
                            "outputs": [n for n, _ in diagram.targets],
                            "registers": list(diagram.registered),
                            "own": [own[0] for own in diagram.own[0]]}}
            for table in (False, True):
                test_rtl2fsm.simulate(Checks(), case, netlist, table)
    except (Exception, SystemExit, rtl2fsm.Skip):
        return "FAIL", traceback.format_exc() + said.getvalue()
    return "ok", "%d states" % len(machine.codes)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--seeds", nargs=2, type=int, default=[0, 200],
                        metavar=("FIRST", "END"),
                        help="seeds FIRST to END - 1 (default: 0 200)")
    parser.add_argument("--keep", metavar="DIR",
                        help="keep the Verilog files in this folder")
    parser.add_argument("--yosys", default=os.environ.get("YOSYS", "yosys"),
                        help="Yosys executable")
    args = parser.parse_args()
    yosys = shutil.which(args.yosys)
    if not yosys or not shutil.which("iverilog"):
        sys.exit("fuzz.py needs Yosys and Icarus Verilog")
    folder = args.keep or tempfile.mkdtemp()
    os.makedirs(folder, exist_ok=True)
    counts = {}
    for seed in range(*args.seeds):
        kind, details = check(seed, yosys, folder)
        counts[kind] = counts.get(kind, 0) + 1
        if kind == "FAIL":
            print("seed %d: FAIL\n%s" % (seed, details), flush=True)
    if not args.keep:
        shutil.rmtree(folder)
    print(", ".join("%d %s" % (n, kind) for kind, n in sorted(
        counts.items())))
    sys.exit(1 if "FAIL" in counts else 0)


if __name__ == "__main__":
    main()
