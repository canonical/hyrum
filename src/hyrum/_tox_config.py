"""Find the file that configures tox in a charm."""

from __future__ import annotations

import pathlib
import tomllib


def find(repo: pathlib.Path) -> pathlib.Path | None:
    """Return the file that tox reads its configuration from in ``repo``, if any.

    The order is tox's own (``tox.config.source.discover``): ``tox.ini``, then
    a ``pyproject.toml`` with a ``[tool.tox]`` table, in either its TOML or
    its ``legacy_tox_ini`` form, then ``tox.toml``. tox also reads a
    ``[tox:tox]`` section in ``setup.cfg``, after ``tox.ini``, and the parent
    directories when it finds nothing; hyrum does neither.
    """
    tox_ini, pyproject, tox_toml = repo / 'tox.ini', repo / 'pyproject.toml', repo / 'tox.toml'
    if tox_ini.exists():
        return tox_ini
    if pyproject.exists() and _configures_tox(pyproject):
        return pyproject
    if tox_toml.exists():
        return tox_toml
    return None


def _configures_tox(pyproject: pathlib.Path) -> bool:
    try:
        parsed = tomllib.loads(pyproject.read_text())
    except tomllib.TOMLDecodeError:
        return False
    tool = parsed.get('tool')
    # tox passes over an empty [tool.tox] table.
    return isinstance(tool, dict) and isinstance(tool.get('tox'), dict) and bool(tool['tox'])
