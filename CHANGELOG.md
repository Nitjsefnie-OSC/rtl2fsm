# Changes

## Unreleased

- An output with a condition of its own is written in its states with that condition, such as `seen <= 0 if clear`, and no longer left out. The transitions keep their labels. One with a long condition is still left out and named in a message.
- A machine that depends on too many signals, such as `cpu_state` of PicoRV32, is drawn with conditions that stop at the inputs of the state machine. Before, it was not drawn.
- Fixed: a state that every other state enters on a condition such as `rst_n && fault` was drawn as the reset state, and its transitions were missing.

## 0.7.0

- States are drawn as boxes of one size in place of circles of different sizes.
- The new layout `grid` is the default. It draws every edge as a straight line or one arc and does not need Graphviz. `--layout circle` and `--layout dot` still place the states as before.
- Long labels that do not fit are numbered and listed below the picture.
- A transition that every state has, such as "on `stop` go to IDLE", is drawn once, as an arrow from "any state". It goes before the other transitions, whose labels no longer repeat its condition. `--no-common` turns this off.

## 0.6.0

- `--datapath` writes the registers, multiplexers and operators around the controller as a netlist that [netlistsvg](https://github.com/nturley/netlistsvg) draws.

## 0.5.0

- `--list` shows the instance paths of a machine in a submodule, and the comment above a picture names the instances if there are several.
- `--fsm` takes an instance path such as `top.u_tx.state`, or the end of one.

## 0.4.0

Fixed

- Several comparisons of one word, such as the `cmd == 1` and `cmd == 2` of a `case` statement, were taken as independent conditions. Labels listed combinations that cannot happen (`cmd == 3 & cmd == 1`), and some small machines failed with "depends on too many signals". Versions 0.1.0 to 0.3.0 have this fault.
- A state register of one bit with an asynchronous reset, drawn with `--state`, was shown as an input and an output of its own machine.
- A `--json` file that is missing or is not a netlist gave a Python traceback.
- A register whose next value depends on a mix of its own bits could be drawn as loaded with a constant, for example `p <= 1` for `if (p[0] ^ p[1]) p <= 2; else p <= 1;`. Versions 0.2.0 and 0.3.0 have this fault.
- A state register with an initial state that it never returns to loses that state in Yosys. The script now says so, and does not take such a register on its own.

Added

- State registers with an initial value are drawn without `--state`. `--strict` gives the old behaviour.
- Conditions are minimised. `--else` labels the longest condition out of a state `else`.
- Outputs with conditions of their own are left out and named in a message, so that designs with many of them can be drawn. `--outputs` draws them.
- A machine that cannot be drawn no longer stops the other machines of the design.
- `--fsm MODULE.NAME`.
- `tests/fuzz.py`: random state machines, checked against a simulation.

Changed

- Python 3.10 or later is required.
- Modules with changed parameters are named `sub (W=4)`.
- Nets without a name are written as `and_L12_7`: the cell type and the source line.
- `n <= 0` and `n > 0` of words without a sign are written `n == 0` and `n != 0`.
- The edges of the `row` and `column` layouts bend more the more states they pass.
- A machine with more than 1024 combinations of state and condition is not drawn (before: 4096).

## 0.3.0

- `--transfers` writes the register transfers of the datapath, such as `a <= a - b`.

## 0.2.0

- Registered outputs are drawn as `name <= value`.
- `--state NAME` draws a register that Yosys refuses.
- State registers with an asynchronous reset are found with older Yosys versions.

## 0.1.0

- First version: TikZ, Graphviz and Mermaid output, and the pip package.
