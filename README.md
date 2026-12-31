# rtl2fsm

Draws the state machines of a Verilog or SystemVerilog design as TikZ pictures for LaTeX, or as Graphviz or Mermaid diagrams.

It runs [Yosys](https://github.com/YosysHQ/yosys) to find and extract the state machines, then writes one diagram per machine: named states, transitions labelled with their conditions, and Moore and Mealy outputs. The TikZ output is ordinary code that you can paste into a paper or a slide and edit by hand.

With `--transfers` it also writes what each state does to the registers of the datapath, such as `a <= a - b`. With `--datapath` it prepares a [schematic of the datapath](#datapath).

## Example

[`tests/designs/ctrl.v`](tests/designs/ctrl.v) is the controller of an accumulator:

```verilog
localparam [1:0] IDLE = 2'd0, RUN = 2'd1, DONE = 2'd2;
...
case (state)
	IDLE: begin
		en = 1'b1;
		if (start) next = RUN;
	end
	RUN: begin
		if (eq) next = DONE;
		else begin en = 1'b1; sel = 1'b1; end
	end
	DONE: if (!start) next = IDLE;
endcase
```

```
python3 rtl2fsm.py tests/designs/ctrl.v --standalone -o ctrl.tex
pdflatex ctrl.tex
```

<img src="docs/ctrl.png" width="320" alt="State diagram with the states IDLE, RUN and DONE">

The picture is this code:

```latex
\begin{tikzpicture}[>=Stealth, thick, font=\sffamily,
	fsm_state/.append style={minimum width=1.5cm, minimum height=0.82cm}]
	\node[fsm_state] (idle) at (0,0) {IDLE\\\scriptsize en};
	\node[fsm_state] (run) at (2.9,0) {RUN};
	\node[fsm_state] (done) at (0,-2.52) {DONE};
	\draw[fsm_init] ([xshift=-0.6cm]idle.west) node[anchor=east] {rst} -- (idle.west);
	\path[fsm_transition]
	(idle) edge node {start} (run)
	(run) edge[out=60, in=30, loop] node[anchor=225] {!eq / en, sel} (run)
	(run) edge node {eq} (done)
	(done) edge node {!start} (idle);
\end{tikzpicture}
```

A larger machine, the UART receiver in [`tests/designs/uart.v`](tests/designs/uart.v):

<img src="docs/uart.png" width="520" alt="State diagram of a UART receiver with six states">

With `--format mermaid` the same machine is a diagram that GitHub and many wikis draw from text:

```mermaid
stateDiagram-v2
	s_idle : IDLE / en
	s_run : RUN
	s_done : DONE
	[*] --> s_idle : rst
	s_idle --> s_run : start
	s_run --> s_run : !eq / en, sel
	s_run --> s_done : eq
	s_done --> s_idle : !start
```

## Register transfers

[`tests/designs/gcd.v`](tests/designs/gcd.v) has its controller and its datapath in one module. With `--transfers` the registers that are loaded with data are written where they are loaded, in the state or on the transition:

```
python3 rtl2fsm.py tests/designs/gcd.v --transfers --standalone -o gcd.tex
```

<img src="docs/gcd.png" width="420" alt="State diagram of a GCD circuit with the register transfers a <= a - b and b <= b - a in its states">

## Datapath

With `--datapath` the script writes the hardware around the state machine, as a file for [netlistsvg](https://github.com/nturley/netlistsvg), which draws it (it needs Node.js):

```
python3 rtl2fsm.py tests/designs/gcd.v --datapath -o gcd.json
npx netlistsvg gcd.json -o gcd.svg
```

<img src="docs/gcd_datapath.png" width="480" alt="Schematic of the GCD circuit: the registers a and b, two subtractors, two comparators, two multiplexers and the controller">

The state machine and the logic around it are one box, the controller. For a register, `sel` chooses what it is loaded with and `en` says that it is loaded; the state diagram shows when. The multiplexers in front of a register are drawn as one. The clock is not drawn, unless there are several.

One module is drawn. If several have a state machine, `--fsm` chooses one; if none has, it is the top module. Large modules give a picture that is correct but hard to read.

## Install

The tool is one Python file with no Python dependencies. Copy `rtl2fsm.py` and run it with `python3`, or install the `rtl2fsm` command with pip:

```
pip install rtl2fsm
```

This gives the last release. `pip install git+https://github.com/GiuseppeDiGuglielmo/rtl2fsm` gives the current state of this repository, with the changes listed as unreleased in [CHANGELOG.md](CHANGELOG.md).

- **Python 3.10 or later** and **Yosys** are required.
- **Graphviz** is needed only for `--layout dot`, and to draw the files of `--format dot`.
- **LaTeX with TikZ** compiles the pictures.

It was developed with Python 3.12, Yosys 0.69 and TeX Live 2025, and the tests also pass with Yosys 0.33 and 0.52. The oldest versions that work are [not known yet](https://github.com/GiuseppeDiGuglielmo/rtl2fsm/issues/10).

## Use

```
python3 rtl2fsm.py [options] file.v ...
```

| Option | Meaning |
| --- | --- |
| `-o FILE` | Output file. The default is the standard output. |
| `--standalone` | Writes a complete document, not only the picture. |
| `--top MODULE` | Top module of the design. |
| `--sv` | Reads the files as SystemVerilog. |
| `--list` | Lists the state machines that were found, with the [instances](#machines-in-submodules) of a submodule, and stops. |
| `--state NAME` | Takes this register as a state register although Yosys does not. `NAME` or `MODULE.NAME`; can be given more than once. See [below](#when-no-state-machine-is-found). |
| `--strict` | Draws only the registers that Yosys takes on its own and the ones given with `--state`. |
| `--fsm NAME` | Draws only the machine with this state register. `NAME`, `MODULE.NAME`, or an [instance path](#machines-in-submodules) such as `top.u_tx.NAME` or the end of one. |
| `--outputs A,B` | Signals to draw as outputs. The default is every named signal that depends only on the state and on conditions. The ones given here are drawn at the transitions even if they have [conditions of their own](#what-the-picture-shows). |
| `--else` | Labels the transition with the longest condition out of a state `else`, where the drawn transitions of the state cover every case. |
| `--transfers` | Also writes the registers that are loaded with data, such as `a <= a - b`. |
| `--datapath` | Writes the [datapath](#datapath) for netlistsvg instead of the state machine. The options for pictures have no effect on it. |
| `--self-loops` | Also draws the transitions that stay in a state and set no output. |
| `--no-common` | Draws a transition that every state has once per state, not once as an arrow from "any state". |
| `--format NAME` | `tikz` (default), `dot` for a Graphviz file, or `mermaid` for a Mermaid state diagram. The three options below are for `tikz` only. |
| `--layout NAME` | `grid` (default), `circle`, `row`, `column` or `dot`. `grid` places the states so that the edges are short and cross little, and draws every edge as a straight line or one arc. `dot` leaves the placement to Graphviz. |
| `--styles NAME` | `inline` (default): the output defines the three styles it uses and needs only TikZ. `package`: the output uses the styles of the [register-transfer-level](https://github.com/lukasrumpel/register-transfer-level) LaTeX package. |
| `--json FILE` | Reads a netlist that Yosys already wrote and does not run Yosys. |
| `--yosys PATH` | Yosys executable, if it is not on the `PATH`. |
| `--version` | Prints the version. |

Without `--standalone` the output starts with the `\usetikzlibrary` and `\tikzset` lines that the pictures need. Put them in your preamble once.

## What the picture shows

- **States** have the name of the parameter or enum value that holds their code, or `S<code>` if there is none.
- **Conditions** are written with the signals they read: a named signal, or a comparison such as `a == b`. `!` is not, `&` is and, `|` is or. They are shortened with what the other transitions of the state leave free, and with what cannot happen: after `cmd == 1` nothing is said about `cmd == 2`.
- **Outputs** are written in a state if they are set on every transition that leaves it (Moore), and after a slash on the transition otherwise (Mealy). Outputs that are not listed are 0.
- **Registered outputs** are written as `name <= value` where the machine loads them with a constant. Where such a register is not listed it keeps its value; a register that is loaded in every cycle is listed only where the value is not 0.
- **Register transfers** (`--transfers`) are written in the same way for the registers that are loaded with data: a signal, an expression such as `a - b`, or a concatenation such as `{rx, data[7:1]}`. A machine with counters gets long labels; `--outputs A,B` chooses what is written.
- **Outputs with conditions of their own** are written in the state with their condition, such as `ack if valid & !full` or `seen <= 0 if clear`. At the transitions, a flag that an input clears in every state would split every transition in two, once with the flag and once without; `--outputs A,B` draws it that way. An output that needs more than four products in a state is left out, and the script names it.
- **Machines with too many signals**, such as the control state of a processor, are drawn with shorter conditions: these stop at the inputs of the state machine, and the logic behind them is left out. An input without a name is written with its place in the source, such as `logic_or_L25_21` for line 25. The script says when it does this, from 1024 combinations of state and condition on.
- **Reset**: a synchronous reset is the arrow into the reset state, not a transition out of every state.
- **Self-loops** that set no output are left out unless you ask for them.
- **Transitions that every state has**, such as "on `stop` go to IDLE", are drawn once, as an arrow labelled "any state". Like a reset, this arrow goes before the others: they apply only when its condition is false, and their labels do not repeat that. `--no-common` draws them once per state instead. Machines with fewer than four states are always drawn that way.
- **Long labels** that do not fit are replaced by a number such as `(1)`, and the full texts are listed below the picture.

The `grid`, `circle`, `row` and `column` layouts write edges such as `(idle) edge node {start} (run)` that are easy to change by hand. The `dot` layout writes fixed coordinates for the states and the curves.

## Machines in submodules

A machine is drawn once for each module, with the names that the module itself uses. `--list` says where the module is instantiated:

```
$ python3 rtl2fsm.py tests/designs/two_ports.v --list
state in module port_ctrl: 3 states
  two_ports.u_read
  two_ports.u_write.u_ctrl
```

`--fsm two_ports.u_read.state`, `--fsm u_read.state` and `--fsm port_ctrl.state` all draw this machine. If a module has several instances, the comment above the picture names them. Both name at most eight instances, then `...`.

## When no state machine is found

Yosys is cautious about what it takes as a state register. The most common case in FPGA designs is a register with an initial value, such as `reg [1:0] state = IDLE;`. The script takes those on its own, and also a register with `state` or `fsm` in its name for which Yosys sees no gain in a new encoding. `--strict` turns both off.

Yosys also refuses a register that is an output port of the module, and it does not look at a register of one bit. The script then says which register Yosys refused and why, and `--state NAME` draws it anyway:

```
python3 rtl2fsm.py tests/designs/port_state.v --state state
```

`--list` also names the registers that were refused.

## What is missing

These are known gaps. Each one has an issue with a description of the problem, where to look in the code, and how to tell that it is done.

- [#11](https://github.com/GiuseppeDiGuglielmo/rtl2fsm/issues/11) The datapath is not drawn as TikZ. `--datapath` needs netlistsvg, which writes an SVG file.
- [#6](https://github.com/GiuseppeDiGuglielmo/rtl2fsm/issues/6) VHDL is not supported directly.
- Conditions stop at the ports of a module: a label shows the name of the port, not what drives it in the parent module.
- [#8](https://github.com/GiuseppeDiGuglielmo/rtl2fsm/issues/8) There is no way to pin a state to a position. In the `column` layout a label can still touch an edge.
- [#13](https://github.com/GiuseppeDiGuglielmo/rtl2fsm/issues/13) An output with a condition of its own that is long is left out. A register that is loaded with a one-bit signal is drawn as two transitions, one for 0 and one for 1.
- [#10](https://github.com/GiuseppeDiGuglielmo/rtl2fsm/issues/10) The oldest Yosys and Python versions that work are not known.

## Contributing

Help is welcome, from people and from AI coding agents. Pick an issue, say on it that you are working on it, and open a pull request. [CONTRIBUTING.md](CONTRIBUTING.md) has the short version and [AGENTS.md](AGENTS.md) has the commands, the rules and a map of the code.

## How it works

1. Yosys reads the design and runs `proc; opt_clean; fsm_detect -ignore-self-reset; fsm_extract; fsm_opt`. Each state machine becomes one `$fsm` cell with a transition table, and the rest of the design stays as a netlist.
2. The script reads the transition table, and names the states from the parameters and enum values that Yosys keeps.
3. The inputs of the `$fsm` cell are internal nets. The script follows the netlist back from them to signals with names and to comparisons, and writes the conditions with those.
4. For the outputs it evaluates the netlist with 0, 1 and "unknown" for each state and condition, and keeps the signals whose value is then decided.
5. It places the states, routes the edges, places the labels so that they do not overlap, and writes the TikZ code.

## Tests

```
python3 -m unittest discover tests -v
```

The tests compare the TikZ, Graphviz and Mermaid output of twenty test cases with stored files. Thirteen of them are simulated with Icarus Verilog for every state and input combination, to check the extracted transitions, outputs, registered outputs and register transfers, and the labels that are written from them. Tests whose tools are not installed are skipped; the picture tests need only Python.

For `--datapath` the tests check that every register and output depends on the same signals in the drawing as in the design. They do not check which value the controller chooses. The same check was run on 247 modules of the open-source projects below and on 300 random designs, with no difference.

`python3 tests/fuzz.py` writes random state machines and checks each one against a simulation in the same way. For version 0.4.0, seeds 0 to 2399 were run with each of Yosys 0.33, 0.52 and 0.69: 2044 machines agreed with the simulation, none disagreed, and 356 seeds gave no machine to check.

The script was also run on every source file of fourteen open-source projects, among them the I2C, AXI-Stream and UART cores of Alex Forencich, the OpenCores I2C master, the nandland UART and SPI examples, PicoRV32 and its SPI flash controller, and the SD card controller of ZipCPU. It found state machines in 32 files, and their pictures compile. These pictures were not checked against a simulation. Three machines were too large to draw: two in PicoRV32 and one in an I2C master.

## Related

The tool started as a script for the [register-transfer-level](https://github.com/lukasrumpel/register-transfer-level) LaTeX package, which draws datapaths. With `--styles package` the state machine and a hand-drawn datapath share one look. That mode needs the state machine styles proposed for the package in [pull request 17](https://github.com/lukasrumpel/register-transfer-level/pull/17), which are not in a release yet.

## License

[MIT](LICENSE)
