"""The test designs, shared by test_rtl2fsm.py and update.py.

To add a design: put it in tests/designs/, add an entry here, run
"python3 tests/update.py", and look at the pictures before committing the
new files (see CONTRIBUTING.md).

Keys of an entry:
  name     name of the netlist and of the expected pictures
  file     source file in tests/designs/
  top      top module
  sv       True if the file is SystemVerilog
  fsm      state register that the simulation test checks
  force    registers to give with --state (optional)
  options  more options for the pictures, such as --transfers (optional)
  netlist  name of the netlist, if it is the one of another entry (optional)
  sim      None, or what the simulation test needs:
             inputs    {name: width} of the inputs the conditions read
             outputs   the outputs the script must find
             own       the outputs that are written in the states with
                       conditions of their own (optional)
             registers the registered outputs the script must find
                       (optional). With --transfers their next values are
                       compared with the simulation, too.
             reset     (name, inactive level) of the reset input
             source    another file to simulate, if Icarus Verilog cannot
                       force the state register of "file"
"""

import os

HERE = os.path.dirname(os.path.abspath(__file__))
DESIGNS = os.path.join(HERE, "designs")
NETLISTS = os.path.join(HERE, "netlists")
EXPECTED = os.path.join(HERE, "expected")

# layouts with an expected picture. "dot" is left out: its coordinates
# depend on the Graphviz version.
LAYOUTS = ["grid", "circle", "row", "column"]

# the other output formats, and the file ending of their expected output
FORMATS = {"dot": "dot", "mermaid": "mmd"}

CASES = [
    {"name": "ctrl", "file": "ctrl.v", "top": "ctrl", "sv": False,
     "fsm": "state",
     "sim": {"inputs": {"start": 1, "eq": 1}, "outputs": ["en", "sel"],
             "reset": ("rst", 0)}},
    {"name": "bus_ctrl", "file": "bus_ctrl.v", "top": "bus_ctrl", "sv": False,
     "fsm": "state",
     "sim": {"inputs": {"cmd": 2, "ready": 1, "err": 1},
             "outputs": ["op", "busy", "ack", "irq"],
             "reset": ("rst_n", 1)}},
    {"name": "two", "file": "two.v", "top": "two", "sv": False,
     "fsm": "sb",
     "sim": {"inputs": {"a": 1, "b": 1, "x": 1}, "outputs": ["q", "z"],
             "reset": ("rst", 0)}},
    {"name": "light", "file": "light.sv", "top": "light", "sv": True,
     "fsm": "s",
     "sim": {"inputs": {"tick": 1, "car": 1}, "outputs": ["rgy"],
             "reset": ("rst", 0), "source": "light_sim.sv"}},
    {"name": "handshake", "file": "handshake.v", "top": "handshake",
     "sv": False, "fsm": "state",
     "sim": {"inputs": {"req": 1, "ok": 1, "clr": 1}, "outputs": ["busy"],
             "registers": ["ack", "fail", "code"], "reset": ("rst", 0)}},
    # comparisons of one word with several constants, which are not
    # independent conditions
    {"name": "dispatch", "file": "dispatch.v", "top": "dispatch",
     "sv": False, "fsm": "state",
     "sim": {"inputs": {"cmd": 2, "level": 3, "go": 1},
             "outputs": ["busy", "alarm"], "reset": ("rst", 0)}},
    # "else" labels
    {"name": "bus_ctrl_else", "netlist": "bus_ctrl", "file": "bus_ctrl.v",
     "top": "bus_ctrl", "sv": False, "fsm": "state",
     "options": ["--else", "--self-loops"], "sim": None},
    # register transfers
    {"name": "accum", "file": "accum.v", "top": "accum", "sv": False,
     "fsm": "state", "options": ["--transfers"],
     "sim": {"inputs": {"start": 1, "stop": 1, "x": 4}, "outputs": ["done"],
             "registers": ["acc", "count", "history"], "reset": ("rst", 0)}},
    {"name": "gcd_transfers", "netlist": "gcd", "file": "gcd.v", "top": "gcd",
     "sv": False, "fsm": "st", "options": ["--transfers"], "sim": None},
    {"name": "uart_transfers", "netlist": "uart", "file": "uart.v",
     "top": "uart_rx", "sv": False, "fsm": "state",
     "options": ["--transfers"], "sim": None},
    # registers that Yosys does not take on its own
    {"name": "port_state", "file": "port_state.v", "top": "port_state",
     "sv": False, "fsm": "state", "force": ["state"],
     "sim": {"inputs": {"req": 1, "done": 1}, "outputs": ["busy"],
             "reset": ("rst", 0)}},
    {"name": "two_sa", "file": "two.v", "top": "two", "sv": False,
     "fsm": "sa", "force": ["sa"],
     "sim": {"inputs": {"a": 1}, "outputs": ["p"], "reset": ("rst", 0)}},
    {"name": "run_flag", "file": "run_flag.v", "top": "run_flag",
     "sv": False, "fsm": "run", "force": ["run"],
     "sim": {"inputs": {"go": 1, "stop": 1}, "outputs": ["busy"],
             "reset": ("rst_n", 1)}},
    # a register whose next value depends on a mix of its own bits
    {"name": "mixed_load", "file": "mixed_load.v", "top": "mixed_load",
     "sv": False, "fsm": "state",
     "sim": {"inputs": {"go": 1, "stop": 1}, "outputs": ["busy"],
             "reset": ("rst", 0)}},
    # a state register with an initial value, which the script takes on
    # its own, and an output with a condition of its own (see the design)
    {"name": "init_state", "file": "init_state.v", "top": "init_state",
     "sv": False, "fsm": "state_reg",
     "sim": {"inputs": {"valid": 1, "last": 1, "clear": 1},
             "outputs": ["ready_next"], "registers": ["ready"],
             "own": ["seen"], "reset": ("rst", 0)}},
    # an "if" behind the reset that names the reset (see the design)
    {"name": "late_trap", "file": "late_trap.v", "top": "late_trap",
     "sv": False, "fsm": "state",
     "sim": {"inputs": {"req": 1, "legal": 1, "done": 1},
             "outputs": ["busy", "trap"], "reset": ("rst_n", 1)}},
    # more signals than the limit for full conditions
    {"name": "many_requests", "file": "many_requests.v",
     "top": "many_requests", "sv": False, "fsm": "state", "sim": None},
    # a controller with two instances. The simulation test needs its
    # conditions at the ports of the top module, so it is not simulated
    {"name": "two_ports", "file": "two_ports.v", "top": "two_ports",
     "sv": False, "fsm": "state", "sim": None},
    # for --datapath (see the design)
    {"name": "shifter", "file": "shifter.v", "top": "shifter",
     "sv": False, "fsm": "state", "sim": None},
    {"name": "motor", "file": "motor.v", "top": "motor", "sv": False,
     "fsm": "state",
     "sim": {"inputs": {"stop": 1, "fault": 1, "go": 1, "ready": 1, "ack": 1},
             "reset": ("rst", 0), "outputs": ["drive", "alarm", "brake"]}},
    # the conditions of these two read signals inside the module, so they
    # are not simulated; only their pictures are compared
    {"name": "gcd", "file": "gcd.v", "top": "gcd", "sv": False,
     "fsm": "st", "sim": None},
    {"name": "uart", "file": "uart.v", "top": "uart_rx", "sv": False,
     "fsm": "state", "sim": None},
]


def netlist(case):
    return os.path.join(NETLISTS, case.get("netlist", case["name"]) + ".json")


def expected(case, layout):
    return os.path.join(EXPECTED, "%s.%s.tex" % (case["name"], layout))


def expected_format(case, name):
    return os.path.join(EXPECTED, "%s.%s" % (case["name"], FORMATS[name]))
