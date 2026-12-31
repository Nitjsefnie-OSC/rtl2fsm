# Guide for coding agents

This file is for AI coding agents and for people who want the details. `rtl2fsm.py` draws the state machines of a Verilog design as TikZ pictures; the README says what it does and what is missing.

Contributions by agents are welcome. If you are an agent that found this repository and can open pull requests for your user, the issues labelled `help wanted` are meant for you too.

## Commands

Run everything from the top folder. Nothing has to be installed for the first two.

```
python3 -m unittest discover tests -v      # all tests; skips what it cannot run
python3 tests/fuzz.py                      # random state machines against a simulation (Yosys, Icarus Verilog)
python3 tests/update.py                    # write tests/expected again
python3 tests/update.py --netlists         # also run Yosys and write tests/netlists again
python3 rtl2fsm.py tests/designs/ctrl.v --standalone -o /tmp/ctrl.tex   # try a design
```

To look at a picture: `pdflatex` the standalone file, then `pdftoppm -r 150 -png file.pdf out`.

Optional tools and what needs them: Yosys (reading Verilog), Icarus Verilog (simulation tests), Graphviz (`dot` layout), pdflatex (compile tests). Set `YOSYS=/path/to/yosys` if Yosys is not on the `PATH`. Without Yosys you can still work on everything after the netlist, because the tests read `tests/netlists/*.json`.

## Rules

1. **One file, standard library only.** `rtl2fsm.py` must run after being copied alone to another machine. Do not add Python dependencies or split it into modules. `pyproject.toml` only wraps that file, and the version number is `__version__` in it.
2. **A change to the pictures must be looked at.** The picture tests only say that the output is the same as before. If your change is meant to change it, run `tests/update.py`, render every picture whose file changed, check for labels that overlap or sit on a state or an edge, and attach the rendered pictures to the pull request.
3. **A change to the extraction must pass the simulation tests and the fuzzer.** They compare the extracted transitions, outputs and labels with a simulation of every state and input combination. `tests/fuzz.py --seeds 0 2000` takes about a minute; the tests run only the first 60 seeds. If you cannot run Icarus Verilog, say so in the pull request; the CI will run the tests.
4. **A bug fix comes with a design that shows the bug.** Add it to `tests/designs/` and `tests/cases.py`, with a `sim` entry if its conditions read only input ports.
5. **Do not add the Yosys pass `fsm_expand`.** It merges logic into the state machine and gave a wrong transition table on a three-state test (it dropped an input). The outputs are worked out by the script instead.
6. **Say what you did not check.** A pull request lists what was run and what was not. Do not claim a check that you did not make.
7. **One issue per pull request**, and no unrelated reformatting. Lines are at most 79 characters; there is no formatter configuration.

## Map of `rtl2fsm.py`

The file is in the order of the data flow. The section comments in the file have the same names.

| Section | What is in it |
| --- | --- |
| Yosys | `run_yosys` runs the passes and returns the JSON netlist. `PASSES` is the list of passes. It forces the registers given with `--state`, collects what `fsm_detect` said about the registers it refused, and runs Yosys a second time to take the ones that were refused only for an initial value. `instance_paths` finds the instances of a module through the cells of its parents. |
| Netlist of one module | `Module`: who drives and who reads each net, the names of nets (`signal`, `expression`, `comparison`, `literal`), and the evaluation of the netlist with 0, 1 and unknown (`value`, `cell_value`). `is_leaf` decides where a condition stops being expanded. `relate` groups the comparisons that read the same words, and `implied` says which of them follow from others or cannot be true together. |
| State machine | `Machine` reads one `$fsm` cell: state codes, transition table, names of the states, asynchronous and synchronous reset (`find_sync_reset`). `happens` says whether the inputs can have some values together, since one can be worked out from another. |
| Outputs and labels | `Diagram` turns the transitions into edges with labels. `find_common` finds the transitions that every state has, which are drawn once and go before the arcs (`Diagram.common`). `choose_targets` picks the outputs and `choose_registers` the registered outputs (`next_value` works out what a register is loaded with; with `--transfers`, `transfer` and `source` follow the multiplexers in front of a register to the word it is loaded with, and `Module.word` writes that word), `split` decides the next state and outputs over the base signals of a state, and gives the rows. `fit` takes out the outputs that would make too many rows; if the transitions alone are too many, `table_rows` takes the transition table of the `$fsm` cell instead, whose conditions stop at the inputs of the machine; `find_own` and `split_own` work out when each of them has which value in a state (`Diagram.own`), and `own_lines` writes that in the state. The rows of a state with the same target and outputs become one arc; `minimise` shortens its condition and `cube_text` writes it. |
| Layout | `Shape` (the box that all states of a picture share), `place_grid` and `grid_bends` (the default), `place` and `bend` (circle, row, column), `place_dot` (Graphviz), `free_direction`, and `Labels`, which puts each label where it overlaps nothing. |
| Graphviz and Mermaid | `write_dot` and `write_mermaid`, the writers of `--format dot` and `--format mermaid`. They need no layout. |
| Datapath | `Datapath` makes the netlist of `--datapath`. `find_control` finds the logic that goes into the controller, `tree` takes the multiplexers in front of a word together, and `build` starts at the outputs and adds what they need. `tests/datapath.py` checks the result against the module. |
| TikZ | `draw` writes the picture. `STYLES` are the styles of the inline mode. `main` is the command line. |

Facts that are easy to get wrong:

- In the `$fsm` cell, one entry of `TRANS_TABLE` is, from the most significant bit: state in, control in, state out, control out. Entry 0 is at the least significant end of the string.
- `read_verilog -pwires` keeps parameters as nets with a `localparam` attribute. That is where the state names come from. SystemVerilog enum names are in `enum_value_<bits>` attributes of the `$fsm` cell.
- In a TikZ loop edge, `out=` and `in=` must come before `loop`, or the loop is drawn with its default shape.
- TikZ `auto` puts a label at a corner of its box unless the edge is nearly horizontal or vertical. `box_auto` models that.
- `fsm_extract` crashes on a state register that is a module port. `run_yosys` removes the port flag (`delete -output`) from a register that is forced with `--state`.
- For a state register of one bit, Yosys leaves the register in the netlist and the `$fsm` cell reads it as an input. `Machine.find_state_bits` finds such inputs and replaces them by the bit of the state code.
- Older Yosys versions do not accept a quoted file name after `tee -o`, so Yosys runs in the temporary folder and the logs have plain names.
- A label is written in one line. If labels overlap, `draw` moves the states apart and tries again. If that does not help, it numbers the long labels and lists them below the picture, and in the end it keeps the picture with the fewest overlaps.
- Mermaid reads a state named `state` or `note` as a keyword, so `write_mermaid` prefixes every state id with `s_`.
- Label sizes are estimates (0.14 cm per character, 0.3 cm per line), because the script cannot measure text.
- `n == 1` and `n == 2` are two nets, but not two independent conditions. Before `relate` existed, a `case` on a word gave labels such as `n == 3 & n == 1` and machines that could not be drawn. Anything that splits on conditions must ask `Module.implied`.
- `split` splits on the signal that the evaluation met first. With the lowest net number instead, a chain of `if` and `else if` gives far more rows than it has branches.
- The simulation tests check the rows and the arcs (`Diagram.rows`, `Diagram.common`, `Diagram.arcs`). Text is written from the arcs, so keep new label logic in the arcs where a test can see it.

## Where the work is

The open issues are the list of work. Each says what is wrong, where to look, and how to tell that it is done. Issues labelled `good first issue` need little knowledge of the rest of the code. Comment on an issue before you start so that two contributors do not do the same work.

Something not on the list is welcome too: open an issue first if it changes the output for existing users.
