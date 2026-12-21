from __future__ import annotations

import pathlib

import pytest

from hyrum import _tox_config

_TOOL_TOX = '[tool.tox.env.unit]\n'
_LEGACY = '[tool.tox]\nlegacy_tox_ini = """\n[testenv:unit]\n"""\n'


@pytest.mark.parametrize(
    ('files', 'expected'),
    [
        ({'tox.ini': '', 'pyproject.toml': _TOOL_TOX, 'tox.toml': ''}, 'tox.ini'),
        ({'pyproject.toml': _TOOL_TOX, 'tox.toml': ''}, 'pyproject.toml'),
        ({'pyproject.toml': _LEGACY, 'tox.toml': ''}, 'pyproject.toml'),
        # tox passes over these, so tox.toml is what it reads.
        ({'pyproject.toml': '[tool.tox]\n', 'tox.toml': ''}, 'tox.toml'),
        ({'pyproject.toml': '[project]\nname = "c"\n', 'tox.toml': ''}, 'tox.toml'),
        ({'pyproject.toml': '[tool.tox\n', 'tox.toml': ''}, 'tox.toml'),
        ({'pyproject.toml': '[project]\nname = "c"\n'}, None),
        ({}, None),
    ],
)
def test_find_follows_tox_precedence(
    tmp_path: pathlib.Path, files: dict[str, str], expected: str | None
):
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    found = _tox_config.find(tmp_path)
    assert found == (tmp_path / expected if expected else None)
