---
name: python-code-style
description: Python code style, strict typing with basedpyright, and formatting conventions for uv-managed Python 3.10+ projects (ace-hosts).
---

# Python Code Style (`uv` + `basedpyright`)

Follow these standards for Python code in `ace-hosts/` (Python `>=3.10`, managed with **`uv`**, type-checked with **`basedpyright`**, tested with **`pytest`**).

## Tooling Rules

- **Always use `uv`:** run `uv run basedpyright`, `uv run pytest`, `uv sync`, `uv add <pkg>`. Never use bare `pip`, `mypy`, or global `python`.
- **Zero-error `basedpyright`:** `uv run basedpyright` must pass with **0 errors and 0 warnings**.
- **Python 3.10+ syntax:** use builtin generics (`list[str]`, `dict[str, int]`, `tuple[...]`) and `X | None` union syntax. Do **not** use syntax introduced in Python 3.11+ (e.g. `typing.Self`, `except*`, `type` statement from 3.12) since `requires-python = ">=3.10"`.

## Typing & Annotations

- Annotate all function parameters and return types, including `-> None`.
- Use `collections.abc` abstractions (`Iterable`, `Iterator`, `Sequence`, `Mapping`) for read-only parameters.
- Define typed `argparse.Namespace` subclasses for CLI arguments instead of untyped attribute access.
- Note: `reportUnusedCallResult = false` is intentionally set in `pyproject.toml` for `argparse` registration; do not disable other type checks globally.

## Structure & Reliability

- **Streaming I/O:** read large host/blocklist files line-by-line rather than loading entire files into memory.
- **Atomic writes:** use `utils.atomic_write_lines` for generated text files and stage downloads before `os.replace`.
- **Cross-platform paths:** use `pathlib.Path` and `resolve_input_files()` (Windows shells do not expand globs).
- **Docstrings:** use concise docstrings on public modules, classes, and functions explaining purpose and invariants.
