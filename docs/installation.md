# Installation


Ideally you should install `textual-debugger` in a Python virtual environment,
also known as a venv.
This isolates the package from your system Python installation and avoids
conflicts with other Python setups you may have.

## Make a virtual environment

You can create a venv called `try-tdb` in the current directory with:

```bash
python -m venv try-tdb
   # or
uv venv try-tdb
```

Next you'll need to activate the venv before you can do anything with it. On Linux or macOS, run:

```bash
source try-tdb/bin/activate
```

or on Windows in a PowerShell terminal with

```pwsh
.\try-tdb\Scripts\Activate.ps1
```

## Install `textual-debugger`

With the venv activated, you can install `textual-debugger` with:

```bash
pip install textual-debugger
```

or (better):

```bash
uv pip install textual-debugger
```

Alternatively, run it without installing:

```
uvx --from textual-debugger tdb  my_program.py
```

The MCP server (`tdb-mcp`, `tdb --mcp`) is an optional extra because its
`mcp` dependency requires the `cryptography` package, which cannot be
installed on every platform. Add it with:

```bash
pip install "textual-debugger[mcp]"
```

## Installation location

After installing `textual-debugger`, you may find the command `tdb` does not work.
The reason is the installation location is not in your `PATH`. You can find the installation location with:

```bash
python -m tdb --info
  # or
uv run python -m tdb --info
```

The output will resemble

```
textual-debugger v0.3.4
by Al Danial (with Claude Code and Codex)
Copyright (c) 2026

A TUI debugger for many languages based on textual and the Debug Adapter Protocol.

GitHub: https://github.com/AlDanial/tdb
PyPI  : https://pypi.org/project/textual-debugger/
RTD   : https://textual-debugger.readthedocs.io/

textual-debugger
    tdb executable           : /home/al/work/src/tdb
    version                  : 0.3.4
    config dir               : /home/al/.config/tdb
    config file              : /home/al/.config/tdb/config.json
    breakpoints file         : /home/al/.config/tdb/breakpoints.json
    log file                 : /home/al/.config/tdb/tdb.log [29823 KB]
    examples dir             : /home/al/projects/tdbg/work/examples
    MCP server               : available (mcp 2.2.0)

Python
    python executable        : /home/al/venvs/work/bin/python
    version                  : 3.14.10
                 [...]
```

Look for the `tdb executable` line, which shows the full path to the `tdb` command
then add its parent directory to your `PATH`.
