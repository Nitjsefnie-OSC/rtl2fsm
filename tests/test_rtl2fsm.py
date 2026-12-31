"""Tests of rtl2fsm.py. Run them from the top folder:

    python3 -m unittest discover tests -v

Only Python is needed for the first groups. The others are skipped if the
tool they need is not installed:

  pictures     the pictures written from the netlists in tests/netlists are
               the ones in tests/expected, for TikZ, Graphviz and Mermaid
               (Python only; Graphviz to check that it accepts its files)
  simulation   every state and input combination of a design is simulated,
               and the next state and the outputs are the ones of the
               extracted transitions (Icarus Verilog; also Yosys for the
               variant that reads the Verilog source)
  latex        the pictures compile (pdflatex; Graphviz for the dot layout)

Set the environment variable YOSYS to use a Yosys that is not on the PATH.
"""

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
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import cases  # noqa: E402
import datapath  # noqa: E402
import rtl2fsm  # noqa: E402

SCRIPT = os.path.join(os.path.dirname(HERE), "rtl2fsm.py")
YOSYS = shutil.which(os.environ.get("YOSYS", "yosys"))
IVERILOG = shutil.which("iverilog") and shutil.which("vvp")
PDFLATEX = shutil.which("pdflatex")
DOT = shutil.which("dot")


def run(*args):
    """Run the script; returns (exit code, standard output, standard error)."""
    done = subprocess.run([sys.executable, SCRIPT] + list(args),
                          capture_output=True, text=True)
    return done.returncode, done.stdout, done.stderr


def design_path(name):
    return os.path.join(cases.DESIGNS, name)


class MergeCubes(unittest.TestCase):
    def test_keeps_the_function(self):
        """Merged cubes cover the same input combinations as before."""
        rng = random.Random(1)
        n = 5

        def table(cubes):
            return [any(all(point[k] == v for k, v in cube.items())
                        for cube in cubes)
                    for point in itertools.product((0, 1), repeat=n)]

        for _ in range(3000):
            cubes = [{v: rng.randint(0, 1)
                      for v in rng.sample(range(n), rng.randint(0, n))}
                     for _ in range(rng.randint(1, 6))]
            self.assertEqual(table(cubes), table(rtl2fsm.merge_cubes(cubes)),
                             cubes)


class Minimise(unittest.TestCase):
    def test_keeps_the_function(self):
        """The result is true in "on", false in "off", and not longer than
        the result of merge_cubes."""
        rng = random.Random(2)
        n = 5

        def inside(point, cubes):
            return any(all(point[k] == v for k, v in cube.items())
                       for cube in cubes)

        def leaves(cube, free, found):
            """Cubes that share no point: the leaves of a decision tree."""
            if not free or rng.random() < 0.3:
                found.append(cube)
                return
            rest = list(free)
            key = rest.pop(rng.randrange(len(rest)))
            for value in (0, 1):
                half = dict(cube)
                half[key] = value
                leaves(half, rest, found)

        shorter = 0
        for _ in range(2000):
            cubes = []
            leaves({}, list(range(n)), cubes)
            kind = [rng.choice(["on", "off", "free"]) for _ in cubes]
            on = [c for c, k in zip(cubes, kind) if k == "on"]
            off = [c for c, k in zip(cubes, kind) if k == "off"]
            got = rtl2fsm.minimise(on, off)
            for point in itertools.product((0, 1), repeat=n):
                if inside(point, on):
                    self.assertTrue(inside(point, got), (on, off, got))
                if inside(point, off):
                    self.assertFalse(inside(point, got), (on, off, got))
            merged = rtl2fsm.merge_cubes(on)
            self.assertLessEqual(
                (len(got), rtl2fsm.literals(got)),
                (len(merged), rtl2fsm.literals(merged)), (on, off))
            shorter += rtl2fsm.literals(got) < rtl2fsm.literals(merged)
        self.assertGreater(shorter, 500)

    def test_redundant_term(self):
        """a & b | !a & c | b & c: the last term is not needed."""
        on = [{0: 1, 1: 1}, {0: 0, 2: 1}, {1: 1, 2: 1}]
        off = [{0: 1, 1: 0}, {0: 0, 2: 0}]
        got = rtl2fsm.minimise(on, off)
        self.assertEqual(sorted(sorted(c.items()) for c in got),
                         [[(0, 0), (2, 1)], [(0, 1), (1, 1)]])

    def test_impossible_values_are_free(self):
        """Signals 0 and 1 are never both 1, so "!0 & 1" is just "1"."""
        got = rtl2fsm.minimise(
            [{0: 0, 1: 1}], [{0: 1}, {0: 0, 1: 0}],
            lambda cube: not (cube.get(0) == 1 and cube.get(1) == 1))
        self.assertEqual(got, [{1: 1}])


class Relations(unittest.TestCase):
    def module(self, cells):
        return rtl2fsm.Module("m", {"cells": {
            "c%d" % i: {"type": kind, "parameters": {},
                        "port_directions": {"A": "input", "B": "input",
                                            "Y": "output"},
                        "connections": {"A": a, "B": b, "Y": [y]}}
            for i, (kind, a, b, y) in enumerate(cells)}})

    def test_word_and_constants(self):
        """Bits 2 and 3 are a word n; 10: n == 1, 11: n == 2, 12: n < 2."""
        module = self.module([("$eq", [2, 3], ["1", "0"], 10),
                              ("$eq", [2, 3], ["0", "1"], 11),
                              ("$lt", [2, 3], ["0", "1"], 12)])
        self.assertEqual(module.implied({10: 1}), {11: 0, 12: 1})
        self.assertEqual(module.implied({11: 1}), {10: 0, 12: 0})
        self.assertEqual(module.implied({12: 0, 11: 0}), {10: 0})
        self.assertEqual(module.implied({10: 0}), {})
        self.assertIsNone(module.implied({10: 1, 11: 1}))
        # a known bit of the word: n[1] = 1 leaves the values 2 and 3
        self.assertEqual(module.implied({3: 1}), {10: 0, 12: 0})
        self.assertEqual(module.implied({2: 1, 3: 0}), {10: 1, 11: 0, 12: 1})
        self.assertIsNone(module.implied({3: 1, 12: 1}))

    def test_two_words(self):
        """10: a == b, 11: a < b, 12: b <= a, for a = [2, 3], b = [4, 5]."""
        module = self.module([("$eq", [2, 3], [4, 5], 10),
                              ("$lt", [2, 3], [4, 5], 11),
                              ("$le", [4, 5], [2, 3], 12)])
        self.assertEqual(module.implied({10: 1}), {11: 0, 12: 1})
        self.assertEqual(module.implied({11: 1}), {10: 0, 12: 0})
        self.assertEqual(module.implied({12: 1}), {11: 0})
        self.assertEqual(module.implied({12: 1, 10: 0}), {11: 0})
        self.assertIsNone(module.implied({10: 1, 11: 1}))
        self.assertIsNone(module.implied({11: 0, 12: 0}))


class Pictures(unittest.TestCase):
    maxDiff = None

    def test_expected_pictures(self):
        for case in cases.CASES:
            for layout in cases.LAYOUTS:
                with self.subTest(design=case["name"], layout=layout):
                    code, out, err = run("--json", cases.netlist(case),
                                         "--layout", layout,
                                         *case.get("options", []))
                    self.assertEqual(code, 0, err)
                    with open(cases.expected(case, layout)) as handle:
                        self.assertEqual(out, handle.read())

    def test_grid(self):
        """In the grid layout, read back from the TikZ text, the states do
        not touch, every edge is a line or one arc, and no edge runs through
        another state."""
        number = r"(-?[\d.]+)"
        for case in cases.CASES:
            with open(cases.expected(case, "grid")) as handle:
                pictures = handle.read().split(r"\begin{tikzpicture}")[1:]
            for text in pictures:
                size = re.search("minimum width=%scm, minimum height=%scm"
                                 % (number, number), text)
                width, height = map(float, size.groups())
                at = {name: (float(x), float(y)) for name, x, y in re.findall(
                    r"\\node\[fsm_state\] \((\w+)\) at \(%s,%s\)"
                    % (number, number), text)}
                for a, b in itertools.combinations(at.values(), 2):
                    self.assertTrue(abs(a[0] - b[0]) > width + 0.5 or
                                    abs(a[1] - b[1]) > height + 0.5)
                self.assertNotIn("controls", text)
                bends = {}
                for a, options, b in re.findall(
                        r"^\t\((\w+)\) edge(\[.*?\])? .*\((\w+)\);?$",
                        text, re.M):
                    if a == b:
                        continue
                    turn = re.search(r"bend (left|right)=(\d+)", options)
                    angle = int(turn.group(2)) if turn else 0
                    if turn and turn.group(1) == "right":
                        angle = -angle
                    bends[a, b] = angle
                    if (b, a) in bends:     # not on each other
                        self.assertGreaterEqual(angle + bends[b, a], 30)
                    (x1, y1), (x2, y2) = at[a], at[b]
                    # the highest point of the arc is at tan(angle / 2) / 2
                    # of its length; a parabola is close enough
                    top = math.tan(math.radians(angle) / 2) / 2
                    for i in range(1, 50):
                        t = i / 50
                        h = 4 * t * (1 - t) * top
                        x = x1 + t * (x2 - x1) - h * (y2 - y1)
                        y = y1 + t * (y2 - y1) + h * (x2 - x1)
                        for name, (cx, cy) in at.items():
                            if name not in (a, b):
                                self.assertFalse(
                                    abs(x - cx) < width / 2 and
                                    abs(y - cy) < height / 2,
                                    "%s: %s -> %s runs through %s"
                                    % (case["name"], a, b, name))

    def test_common_transitions(self):
        """A transition that every state has is drawn once, and the other
        labels do not repeat its condition."""
        case = [c for c in cases.CASES if c["name"] == "motor"][0]
        arguments = ["--json", cases.netlist(case), "--format", "mermaid"]
        code, out, err = run(*arguments)
        self.assertEqual(code, 0, err)
        self.assertEqual(re.findall(r"any_ --> (.*)", out), [
            "s_idle : stop #amp; !fault", "s_fail : fault"])
        self.assertEqual(out.count("stop"), 1)
        self.assertEqual(out.count("fault"), 2)
        code, out, err = run("--no-common", *arguments)
        self.assertEqual(code, 0, err)
        self.assertNotIn("any", out)
        self.assertGreater(out.count("fault"), 8)

    def test_outputs_with_conditions_of_their_own(self):
        """They have the values that --outputs draws at the transitions,
        whose labels stay without them."""
        with open(cases.netlist({"name": "init_state"})) as handle:
            design = json.load(handle)["modules"]["init_state"]
        module = rtl2fsm.Module("init_state", design)
        machine = rtl2fsm.Machine(module, next(
            name for name, cell in module.cells.items()
            if cell["type"] == "$fsm"))
        machine.find_sync_reset()
        diagram = rtl2fsm.Diagram(machine)
        self.assertEqual({name: diagram.own_lines(state)
                          for state, name in enumerate(diagram.names)}, {
            "STATE_IDLE": ["seen <= 0 if clear"],
            "STATE_BODY": ["seen <= 0 if clear"],
            "STATE_DONE": ["seen <= 1 if !clear", "seen <= 0 if clear"]})
        labels = sum(diagram.edges.values(), [])
        self.assertFalse([text for text in labels if "clear" in text])
        # a line of the text takes 11pt, and the first needs its own height
        lines = max(len(diagram.state_lines(state))
                    for state in range(len(diagram.names)))
        self.assertGreater(rtl2fsm.Shape(diagram).height,
                           lines * 11 * 2.54 / 72.27 + 0.4)
        forced = rtl2fsm.Diagram(machine, ["seen"], True)
        self.assertGreater(len(forced.rows), 2 * len(diagram.rows) - 2)
        for state, cube, _, values in forced.rows:
            free = sorted({b for own in diagram.own[state] for c in own[2]
                           for b in c} - set(cube))
            for bits in itertools.product((0, 1), repeat=len(free)):
                known = {**cube, **dict(zip(free, bits))}
                self.assertEqual(own_values(diagram, state, known.get),
                                 values)
        # one with more conditions than fit is left out and named
        with mock.patch.object(rtl2fsm, "MAX_PRODUCTS", 1), \
                mock.patch.object(rtl2fsm, "warn") as warn:
            diagram = rtl2fsm.Diagram(machine)
        self.assertEqual(sum(diagram.own.values(), []), [])
        self.assertIn("left out", warn.call_args[0][0])
        self.assertIn("seen", warn.call_args[0][0])

    def test_part_of_a_cube(self):
        def possible(cube):
            return True

        self.assertEqual(rtl2fsm.without({1: 0}, {1: 1}, possible), [{1: 0}])
        self.assertEqual(rtl2fsm.without({1: 1}, {1: 1}, possible), [])
        self.assertEqual(
            rtl2fsm.without({1: 1}, {2: 1, 3: 0}, possible),
            [{1: 1, 2: 0}, {1: 1, 2: 1, 3: 1}])

    def test_long_labels_are_numbered(self):
        edges = {(0, 1): ["go"], (1, 0): ["a & b & c & d & e"],
                 (1, 2): ["a & b & c & d & e"], (2, 0): ["x", "y"], (0, 2): []}
        short, listed = rtl2fsm.number_labels(edges)
        self.assertEqual(short, {(0, 1): ["go"], (1, 0): ["(1)"],
                                 (1, 2): ["(1)"], (2, 0): ["(2)"], (0, 2): []})
        self.assertEqual(listed, [["a & b & c & d & e"], ["x", "y"]])

    def test_expected_formats(self):
        for case in cases.CASES:
            for name in cases.FORMATS:
                with self.subTest(design=case["name"], format=name):
                    code, out, err = run("--json", cases.netlist(case),
                                         "--format", name,
                                         *case.get("options", []))
                    self.assertEqual(code, 0, err)
                    with open(cases.expected_format(case, name)) as handle:
                        self.assertEqual(out, handle.read())

    @unittest.skipUnless(DOT, "Graphviz is not installed")
    def test_graphviz_accepts_dot(self):
        for case in cases.CASES:
            with self.subTest(design=case["name"]):
                done = subprocess.run(
                    ["dot", "-Tsvg", cases.expected_format(case, "dot")],
                    capture_output=True, text=True)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(done.stderr, "")

    def test_escapes(self):
        self.assertEqual(rtl2fsm.dot_text('a "b" \\ c'),
                         '"a \\"b\\" \\\\ c"')
        self.assertEqual(rtl2fsm.mermaid_text("a < b & c: d"),
                         "a #lt; b #amp; c#58; d")

    def test_names(self):
        self.assertEqual(rtl2fsm.module_name("\\top"), "top")
        self.assertEqual(rtl2fsm.module_name(
            "$paramod\\sub\\W=s32'00000000000000000000000000000100"),
            "sub (W=4)")
        self.assertEqual(rtl2fsm.module_name("$paramod$1a2b3c\\fifo"),
                         "fifo")
        self.assertEqual(rtl2fsm.unnamed("$and$/some/dir/file.v:12$7_Y"),
                         "and_L12_7")
        self.assertEqual(rtl2fsm.unnamed("$eq$x.v:11.5-11.20$2_Y"),
                         "eq_L11_2")
        self.assertEqual(rtl2fsm.unnamed("$procmux$19_CMP"), "19_CMP")

    def test_bad_netlist_file(self):
        code, out, err = run("--json", "no_such_file.json")
        self.assertNotEqual(code, 0)
        self.assertIn("cannot read no_such_file.json", err)
        self.assertNotIn("Traceback", err)
        code, out, err = run("--json", SCRIPT)
        self.assertNotEqual(code, 0)
        self.assertIn("is not a JSON netlist", err)

    def test_version(self):
        code, out, err = run("--version")
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "rtl2fsm %s\n" % rtl2fsm.__version__)

    def test_package_styles(self):
        code, out, err = run("--json", cases.netlist(cases.CASES[0]),
                             "--styles", "package", "--standalone")
        self.assertEqual(code, 0, err)
        self.assertIn("\\usepackage{register-transfer-level}", out)
        self.assertIn("rtl_state_init={rst}", out)
        self.assertNotIn("fsm_state", out)

    def test_self_loops(self):
        netlist = cases.netlist(cases.CASES[0])
        without = run("--json", netlist)[1]
        with_loops = run("--json", netlist, "--self-loops")[1]
        self.assertEqual(without.count("loop]"), 1)
        self.assertEqual(with_loops.count("loop]"), 3)

    def test_list(self):
        code, out, err = run("--json", cases.netlist(cases.CASES[0]),
                             "--list")
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "state in module ctrl: 3 states\n")

    def test_unknown_machine(self):
        code, out, err = run("--json", cases.netlist(cases.CASES[0]),
                             "--fsm", "nope")
        self.assertNotEqual(code, 0)
        self.assertIn("no state machine named 'nope'", err)

    def test_machine_of_a_module(self):
        netlist = cases.netlist(cases.CASES[0])
        code, out, err = run("--json", netlist, "--fsm", "ctrl.state",
                             "--format", "mermaid")
        self.assertEqual(code, 0, err)
        self.assertIn("stateDiagram-v2", out)
        code, out, err = run("--json", netlist, "--fsm", "other.state")
        self.assertNotEqual(code, 0)

    def test_instances(self):
        """A machine in two instances is listed with both paths, and each
        path, its end and the module name find it."""
        netlist = os.path.join(cases.NETLISTS, "two_ports.json")
        code, out, err = run("--json", netlist, "--list")
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "state in module port_ctrl: 3 states\n"
                              "  two_ports.u_read\n"
                              "  two_ports.u_write.u_ctrl\n")
        picture = run("--json", netlist)[1]
        self.assertIn("% 2 instances: two_ports.u_read, "
                      "two_ports.u_write.u_ctrl.\n", picture)
        for name in ("state", "port_ctrl.state", "two_ports.u_read.state",
                     "u_read.state", "u_write.u_ctrl.state", "u_ctrl.state"):
            code, out, err = run("--json", netlist, "--fsm", name)
            self.assertEqual(code, 0, err)
            self.assertEqual(out, picture, name)
        for name in ("ctrl.state", "u_write.state", "two_ports.state",
                     "two_ports.u_ctrl.state"):
            code, out, err = run("--json", netlist, "--fsm", name)
            self.assertNotEqual(code, 0, name)

    def test_many_instances(self):
        """The list and the comment above a picture name eight instances of
        a machine, then "..."; --fsm also takes the path of another one."""
        with open(os.path.join(cases.NETLISTS, "two_ports.json")) as handle:
            design = json.load(handle)
        cells = design["modules"]["two_ports"]["cells"]
        for k in range(8):
            cells["u_z%d" % k] = cells["u_read"]
        with tempfile.TemporaryDirectory() as folder:
            netlist = os.path.join(folder, "many.json")
            with open(netlist, "w") as handle:
                json.dump(design, handle)
            listed = run("--json", netlist, "--list")[1].splitlines()[1:]
            picture = run("--json", netlist, "--fsm", "u_z7.state")[1]
        paths = ["two_ports.u_read", "two_ports.u_write.u_ctrl"] + [
            "two_ports.u_z%d" % k for k in range(6)] + ["..."]
        self.assertEqual(listed, ["  " + path for path in paths])
        self.assertIn("%% 10 instances: %s.\n" % ", ".join(paths), picture)

    def test_instance_paths(self):
        """Every path to a module, also of one with changed parameters and
        in a netlist that does not name its top module."""
        sub = "$paramod\\sub\\W=s32'0100"

        def cells(**types):
            return {"cells": {name: {"type": type_}
                              for name, type_ in types.items()}}

        design = {"modules": {
            "leaf": cells(x="$and"), sub: cells(l0="leaf", l1="leaf"),
            "top": cells(a=sub, b=sub, c="leaf", d="no_source")}}
        for attributes in ({}, {"top": "1"}):
            design["modules"]["top"]["attributes"] = attributes
            paths = rtl2fsm.instance_paths(design)
            self.assertEqual(paths("top"), ["top"])
            self.assertEqual(paths(sub), ["top.a", "top.b"])
            self.assertEqual(paths("leaf"), [
                "top.a.l0", "top.a.l1", "top.b.l0", "top.b.l1", "top.c"])

    def test_unknown_output_is_reported(self):
        code, out, err = run("--json", cases.netlist(cases.CASES[0]),
                             "--outputs", " en, nope")
        self.assertEqual(code, 0, err)
        self.assertIn("nope", err)
        self.assertIn("Outputs: en;", out)


class Datapaths(unittest.TestCase):
    def test_same_dependencies(self):
        """What each register and output depends on is the same in the
        drawing and in the module it is made from."""
        for case in cases.CASES:
            with open(cases.netlist(case)) as handle:
                check_datapaths(self, json.load(handle), case["name"])

    def test_gcd(self):
        """The registers of the GCD design are loaded with the words that
        the state diagram shows."""
        code, out, err = run("--json", os.path.join(
            cases.NETLISTS, "gcd.json"), "--datapath")
        self.assertEqual(code, 0, err)
        cells = json.loads(out)["modules"]["gcd"]["cells"]
        with open(os.path.join(cases.NETLISTS, "gcd.json")) as handle:
            module = rtl2fsm.Module("gcd", json.load(handle)["modules"]["gcd"])
        muxes = {tuple(cell["connections"]["Y"]): cell["connections"]
                 for cell in cells.values() if cell["type"] == "$mux"}
        loaded = {}
        for cell in cells.values():
            if cell["type"] in ("a", "b"):
                mux = muxes[tuple(cell["connections"]["D"])]
                loaded[cell["type"]] = {module.word(mux[p]) for p in "AB"}
        self.assertEqual(loaded, {"a": {"a_in", "a - b"},
                                  "b": {"b_in", "b - a"}})
        self.assertEqual(set(cells["$controller"]["connections"]), {
            "rst", "go", "a == b", "a > b", "done",
            "a sel", "a en", "b sel", "b en"})

    def test_equal_names(self):
        """Two parts with one name are both in the drawing."""
        module = rtl2fsm.Module("m", {})
        drawing = rtl2fsm.Datapath(module, [])
        drawing.add("mux of a", "mux", {}, {})
        drawing.add("mux of a", "mux", {}, {})
        self.assertEqual(len(drawing.cells), 2)

    def test_choice_of_the_module(self):
        """Without a state machine the top module is drawn; with several
        modules one is chosen with --fsm."""
        with open(os.path.join(cases.NETLISTS, "two_ports.json")) as handle:
            design = json.load(handle)
        with tempfile.TemporaryDirectory() as folder:
            name = os.path.join(folder, "design.json")

            def drawn(*options):
                with open(name, "w") as handle:
                    json.dump(design, handle)
                return run("--json", name, "--datapath", *options)

            code, out, err = drawn()
            self.assertEqual(list(json.loads(out)["modules"]), ["port_ctrl"])
            design["modules"]["other"] = design["modules"]["port_ctrl"]
            self.assertNotEqual(drawn()[0], 0)
            code, out, err = drawn("--fsm", "other.state")
            self.assertEqual(list(json.loads(out)["modules"]), ["other"])
            del design["modules"]["other"], design["modules"]["port_ctrl"]
            code, out, err = drawn()
            self.assertEqual(list(json.loads(out)["modules"]), ["two_ports"])


def check_datapaths(test, design, what):
    for name, data in design["modules"].items():
        module = rtl2fsm.Module(name, data)
        machines = [rtl2fsm.Machine(module, cname) for cname, cell in
                    module.cells.items() if cell["type"] == "$fsm"]
        (drawing,) = rtl2fsm.Datapath(
            module, machines).netlist()["modules"].values()
        test.assertEqual(datapath.check(data, drawing, [
            bit for m in machines for bit in m.state_bits]), [],
            "%s, module %s" % (what, name))


@unittest.skipUnless(YOSYS, "Yosys is not installed")
class WithYosys(unittest.TestCase):
    def test_datapath_of_loops_and_next_states(self):
        """A register that is assigned bit by bit is one register with one
        multiplexer, and a next state that is read by other logic stays in
        the controller."""
        source = """
            module serial (input clk, input rst, input go, input last,
                           input rx, output reg [3:0] r, output early);
              localparam IDLE = 2'd0, MOVE = 2'd1, DONE = 2'd2;
              reg [1:0] state, next;
              integer i;
              assign early = next == DONE;
              always @(*) case (state)
                IDLE: next = go ? MOVE : IDLE;
                MOVE: next = last ? DONE : MOVE;
                default: next = IDLE;
              endcase
              always @(posedge clk) state <= rst ? IDLE : next;
              always @(posedge clk)
                if (rst) r <= 4'd0;
                else if (state == MOVE) begin
                  r[3] <= rx;
                  for (i = 0; i < 3; i = i + 1) r[i] <= r[i + 1];
                end
            endmodule"""
        with tempfile.TemporaryDirectory() as folder:
            name = os.path.join(folder, "serial.v")
            with open(name, "w") as handle:
                handle.write(source)
            design = rtl2fsm.run_yosys([name], None, False, YOSYS)
            code, out, err = run("--yosys", YOSYS, "--datapath", name)
        check_datapaths(self, design, "serial")
        cells = json.loads(out)["modules"]["serial"]["cells"]
        self.assertEqual(sorted(cell["type"] for cell in cells.values()),
                         ["$mux", "controller (state)", "r"])
        self.assertEqual(set(cells["$controller"]["connections"]), {
            "rst", "go", "last", "early", "r sel", "r en"})

    def test_datapath_of_random_machines(self):
        import fuzz
        with tempfile.TemporaryDirectory() as folder:
            name = os.path.join(folder, "design.v")
            for seed in range(20):
                with open(name, "w") as handle:
                    handle.write(fuzz.design(seed)[0])
                check_datapaths(self, rtl2fsm.run_yosys(
                    [name], None, False, YOSYS), "seed %d" % seed)

    def test_no_state_machine(self):
        code, out, err = run(design_path("none.v"), "--yosys", YOSYS)
        self.assertNotEqual(code, 0)
        self.assertIn("found no state machine", err)

    def test_refused_register_is_named(self):
        code, out, err = run(design_path("port_state.v"), "--yosys", YOSYS)
        self.assertNotEqual(code, 0)
        self.assertIn("did not take register 'state'", err)
        self.assertIn("--state state", err)

    def test_initial_value(self):
        """A state register with an initial value is taken, unless
        --strict is given; an output with a condition of its own is written
        in the states."""
        code, out, err = run(design_path("init_state.v"), "--yosys", YOSYS,
                             "--format", "mermaid")
        self.assertEqual(code, 0, err)
        self.assertNotIn("left out", err)
        self.assertIn("seen #lt;= 0 if clear", out)
        self.assertFalse([line for line in out.split("\n")
                          if "-->" in line and "seen" in line])
        code, out, err = run(design_path("init_state.v"), "--yosys", YOSYS,
                             "--outputs", "seen", "--format", "mermaid")
        self.assertEqual(code, 0, err)
        self.assertIn("clear / seen", out)
        code, out, err = run(design_path("init_state.v"), "--yosys", YOSYS,
                             "--strict")
        self.assertNotEqual(code, 0)
        self.assertIn("--state state_reg", err)

    def test_lost_initial_state(self):
        """A machine that would lose its initial state is not taken on its
        own, and comes with a warning if it is asked for."""
        code, out, err = run(design_path("lost_init.v"), "--yosys", YOSYS)
        self.assertNotEqual(code, 0)
        self.assertIn("never returns to", err)
        code, out, err = run(design_path("lost_init.v"), "--yosys", YOSYS,
                             "--state", "state", "--format", "mermaid")
        self.assertEqual(code, 0, err)
        self.assertIn("are missing in the picture", err)

    def test_state_that_is_no_register(self):
        code, out, err = run(design_path("two.v"), "--yosys", YOSYS,
                             "--state", "nope")
        self.assertNotEqual(code, 0)
        self.assertIn("cannot take 'nope' as a state register", err)

    def test_same_states_as_the_netlists(self):
        """The netlists in the repository are from one Yosys version; the
        installed one must find the same machines and states."""
        for case in cases.CASES:
            with self.subTest(design=case["name"]):
                args = ["--list"] + (["--sv"] if case["sv"] else [])
                for name in case.get("force", ()):
                    args += ["--state", name]
                live = run(design_path(case["file"]), "--top", case["top"],
                           "--yosys", YOSYS, *args)
                stored = run("--json", cases.netlist(case), "--list")
                self.assertEqual(live[0], 0, live[2])
                self.assertEqual(live[1], stored[1])


OPERATORS = {"==": lambda a, b: a == b, "!=": lambda a, b: a != b,
             "<": lambda a, b: a < b, ">": lambda a, b: a > b,
             "<=": lambda a, b: a <= b, ">=": lambda a, b: a >= b}


def own_values(diagram, state, value):
    """The values of the outputs with conditions of their own in a state,
    where value(bit) is the value of a signal."""
    found = {}
    for name, result, cubes in diagram.own[state]:
        if any(all(value(b) == v for b, v in cube.items())
               for cube in cubes):
            assert name not in found, name     # one value at a time
            found[name] = result
    return found


def simulate(test, case, design, table=False):
    """Compare the extracted transitions of a design with a simulation of
    every state and every input combination. With table=True the machine
    counts as one that depends on too many signals."""
    if table:
        with mock.patch.object(rtl2fsm.Diagram, "make_rows",
                               side_effect=rtl2fsm.TooMany), \
                mock.patch.object(rtl2fsm, "warn"):
            return simulate_machine(test, case, design, False)
    return simulate_machine(test, case, design, True)


def simulate_machine(test, case, design, complete):
    sim = case["sim"]
    top, register = case["top"], case["fsm"]
    module = rtl2fsm.Module(top, design["modules"][top])
    machine = [rtl2fsm.Machine(module, name)
               for name, cell in module.cells.items()
               if cell["type"] == "$fsm" and rtl2fsm.plain(
                   cell["parameters"]["NAME"].strip()) == register][0]
    machine.find_sync_reset()
    transfers = "--transfers" in case.get("options", [])
    diagram = rtl2fsm.Diagram(machine, None, True, transfers)
    # the rows of the diagram before they are merged into edges
    rows = diagram.rows
    # the same machine with "else" labels, and without the loops that the
    # pictures leave out
    variants = [diagram,
                rtl2fsm.Diagram(machine, None, True, transfers, True),
                rtl2fsm.Diagram(machine, None, False, transfers, True),
                rtl2fsm.Diagram(machine, None, True, transfers, common=False)]
    names = [name for name, _ in diagram.targets]
    registers = list(diagram.registered)
    # the outputs with conditions of their own are simulated with the others
    drawn_once = names + registers
    own = {name for cases_ in diagram.own.values() for name, _, _ in cases_}
    if complete:
        test.assertEqual((set(names), set(registers), own), (
            set(sim["outputs"]), set(sim.get("registers", [])),
            set(sim.get("own", []))))
    names = names + sorted(own - diagram.registers)
    registers = registers + sorted(own & diagram.registers)
    sizes = {name: len(diagram.signals[name][0]) for name in registers}

    def leaf(bit, env):
        if bit in env:
            return env[bit]
        if bit in module.public:
            name, index, _ = module.public[bit]
            return (env[name] >> index) & 1
        found = re.match(r"^(\w+) (\S+) (\w+)$", module.literal(bit)[0])
        if found and found.group(2) in OPERATORS:
            a, op, b = found.groups()

            def value(text):
                return int(text) if text.isdigit() else env[text]
            return int(OPERATORS[op](value(a), value(b)))
        # an input of the machine with logic behind it
        cell = module.cells[module.driver[bit][0]]
        known = {b: leaf(b, env)
                 for port, bits in cell["connections"].items()
                 if cell["port_directions"][port] == "input"
                 for b in bits if isinstance(b, int)}
        return module.cell_value(cell, module.driver[bit][2], known, set(),
                                 {}, rtl2fsm.Touched())

    widths = list(sim["inputs"].items())
    vectors = list(itertools.product(*[range(1 << w) for _, w in widths]))
    reset = sim["reset"]
    bench = ["`timescale 1ns/1ps", "module tb;", "reg clk = 0;"]
    bench += ["reg [%d:0] %s = 0;" % (w - 1, n) for n, w in widths]
    bench += ["reg %s = %d;" % reset]
    bench += ["wire [%d:0] %s;" % (len(diagram.signals[n]) - 1, n)
              for n in names]
    inside = [n for n in names if "\\" + n not in module.ports and
              n not in module.ports]
    bench += ["assign %s = dut.%s;" % (n, n) for n in inside]
    bench += ["wire [%d:0] %s;" % (sizes[n] - 1, n) for n in registers]
    bench += ["reg [%d:0] e_%s;" % (sizes[n] - 1, n) for n in registers]

    def given(state, vector):
        """Names of the inputs, and bits that the state or the reset gives,
        with their values."""
        columns = zip(*[t[3] for t in machine.transitions if t[0] == state])
        steady = {bit: column[0]
                  for bit, column in zip(machine.outputs, columns)
                  if len(set(column)) == 1}
        return {**{n: x for (n, _), x in zip(widths, vector)}, **steady,
                **machine.fixed, **machine.state_env(state)}

    def row_for(state, vector):
        env = given(state, vector)
        match = [row for row in rows if row[0] == state and
                 all(leaf(b, env) == v for b, v in row[1].items())]
        test.assertEqual(len(match), 1, (diagram.names[state], env))
        source, cube, target, values = match[0]
        return source, cube, target, {
            **values, **own_values(diagram, state, lambda bit: leaf(bit, env))}

    def check_arcs(state, vector, row):
        """The arc that the labels of the picture choose for an input has
        the target and the outputs of the row."""
        env = given(state, vector)
        for variant in variants:
            where = (diagram.names[state], env)
            full = {name: row[3][name] for name in drawn_once
                    if variant.shown(name, row[3][name])}
            # the arrows from "any state" go before the others
            first = [arc for arc in variant.common if any(
                all(leaf(b, env) == v for b, v in cube.items())
                for cube in arc[2])]
            if first:
                target, outputs, _ = first[0]
                test.assertEqual((len(first), target), (1, row[2]), where)
                drawn = {name: value for name, value in
                         variant.moore[state].items()
                         if variant.shown(name, value)}
                test.assertEqual({**drawn, **dict(outputs)}, full, where)
                continue
            mine = [arc for arc in variant.arcs if arc[0] == state]
            match = [arc for arc in mine if arc[3] is not None and any(
                all(leaf(b, env) == v for b, v in cube.items())
                for cube in arc[3])]
            if not match:
                match = [arc for arc in mine if arc[3] is None]
            test.assertEqual(len(match), 1, where)
            mealy = tuple(
                (name, row[3][name]) for name in drawn_once
                if name not in variant.moore[state] and
                variant.shown(name, row[3][name]))
            test.assertEqual(tuple(match[0][1:3]), (row[2], mealy), where)

    def expected(name, loaded):
        """Verilog text for the value that a register must have after the
        clock edge, worked out in the test bench before the edge."""
        if loaded == rtl2fsm.HOLD:
            return "dut." + name
        if isinstance(loaded, tuple):       # a transfer: names of the module
            test.assertNotIn("?", loaded[1])
            return re.sub(r"(?<![\w.'])([A-Za-z_]\w*)", r"dut.\1", loaded[1])
        return str(loaded)
    ports = ", ".join(".%s(%s)" % (n, n) for n in ["clk", reset[0]] +
                      list(sim["inputs"]) + registers +
                      [n for n in names if n not in inside])
    bench += ["%s dut(%s);" % (top, ports), "initial begin"]
    # what the registered outputs hold before the clock edge: all zeros for
    # one input combination, all ones for the next
    before = {}
    # an "always @*" block runs once something that it reads changes, so a
    # state register with an initial value has to leave it first
    bench.append("force dut.%s = %d; #1;" % (register, machine.codes[-1]))
    for state, code in enumerate(machine.codes):
        for k, vector in enumerate(vectors):
            before[code, vector] = {n: (k % 2) * ((1 << sizes[n]) - 1)
                                    for n in registers}
            row = row_for(state, vector)
            for name in [register] + registers:
                bench.append("force dut.%s = %d; #1; release dut.%s;" % (
                    name, code if name == register else
                    before[code, vector][name], name))
            bench += ["%s = %d;" % (n, x)
                      for (n, _), x in zip(widths, vector)]
            bench.append("#1; $write(\"%d " + " ".join("%d" for _ in names) +
                         "\", %d%s);" % (code, "".join(", " + n
                                                       for n in names)))
            bench += ["e_%s = %s;" % (n, expected(n, row[3][n]))
                      for n in registers]
            bench.append("clk = 1; #1; $display(\" %d" +
                         " %d" * (2 * len(registers)) + "\", dut." + register +
                         "".join(", " + n for n in registers) +
                         "".join(", e_" + n for n in registers) +
                         "); clk = 0; #1;")
    bench += ["$finish; end", "endmodule"]

    with tempfile.TemporaryDirectory() as folder:
        source = os.path.join(folder, "tb.v")
        binary = os.path.join(folder, "tb.vvp")
        with open(source, "w") as handle:
            handle.write("\n".join(bench))
        subprocess.run(["iverilog", "-g2012", "-o", binary, source,
                        design_path(sim.get("source", case["file"]))],
                       check=True)
        lines = subprocess.run(["vvp", "-n", binary], capture_output=True,
                               text=True, check=True).stdout.split("\n")
    seen = [list(map(int, line.split())) for line in lines
            if re.match(r"^\s*\d", line)]
    test.assertEqual(len(seen), len(machine.codes) * len(vectors))
    k = 0
    for state, code in enumerate(machine.codes):
        for vector in vectors:
            row = row_for(state, vector)
            check_arcs(state, vector, row)
            where = (diagram.names[state], dict(zip(sim["inputs"], vector)))
            want = ([code] + [row[3][n] for n in names] +
                    [machine.codes[row[2]]])
            count = len(registers)
            got, worked_out = seen[k][-2 * count:-count], seen[k][-count:]
            if count:
                # the registers have what the test bench worked out, and
                # that is the constant or the old value where one is known
                test.assertEqual(got, worked_out, where)
                seen[k] = seen[k][:-2 * count]
            for name, value in zip(registers, got):
                loaded = row[3][name]
                if loaded == rtl2fsm.HOLD:
                    test.assertEqual(value, before[code, vector][name], where)
                elif not isinstance(loaded, tuple):
                    test.assertEqual(value, loaded, where)
            test.assertEqual(seen[k], want, where)
            k += 1


@unittest.skipUnless(IVERILOG, "Icarus Verilog is not installed")
class Simulation(unittest.TestCase):
    def test_netlists(self):
        for case in cases.CASES:
            if case["sim"]:
                with self.subTest(design=case["name"]):
                    with open(cases.netlist(case)) as handle:
                        simulate(self, case, json.load(handle))

    def test_transition_tables(self):
        """The same for the conditions that a machine with too many signals
        gets."""
        for case in cases.CASES:
            if case["sim"]:
                with self.subTest(design=case["name"]):
                    with open(cases.netlist(case)) as handle:
                        simulate(self, case, json.load(handle), True)

    @unittest.skipUnless(YOSYS, "Yosys is not installed")
    def test_random_machines(self):
        """The first seeds of tests/fuzz.py; run that script for more."""
        import fuzz
        with tempfile.TemporaryDirectory() as folder:
            results = [fuzz.check(seed, YOSYS, folder) for seed in range(60)]
        for seed, (kind, details) in enumerate(results):
            self.assertNotEqual(kind, "FAIL", "seed %d\n%s" % (seed, details))
        self.assertGreater([kind for kind, _ in results].count("ok"), 30)

    @unittest.skipUnless(YOSYS, "Yosys is not installed")
    def test_sources(self):
        for case in cases.CASES:
            if case["sim"]:
                with self.subTest(design=case["name"]):
                    simulate(self, case, rtl2fsm.run_yosys(
                        [design_path(case["file"])], case["top"], case["sv"],
                        YOSYS, case.get("force", ())))


@unittest.skipUnless(PDFLATEX, "pdflatex is not installed")
class Latex(unittest.TestCase):
    def compile(self, *args):
        with tempfile.TemporaryDirectory() as folder:
            code, out, err = run("--standalone", "-o",
                                 os.path.join(folder, "p.tex"), *args)
            self.assertEqual(code, 0, err)
            done = subprocess.run(
                ["pdflatex", "-interaction=nonstopmode", "-halt-on-error",
                 "p.tex"], cwd=folder, capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stdout[-2000:])

    def test_pictures_compile(self):
        for case in cases.CASES:
            for layout in ["grid", "circle"] + (["dot"] if DOT else []):
                with self.subTest(design=case["name"], layout=layout):
                    self.compile("--json", cases.netlist(case),
                                 "--layout", layout,
                                 *case.get("options", []))


if __name__ == "__main__":
    unittest.main()
