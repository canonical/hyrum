---
myst:
  html_meta:
    description: The repository layouts hyrum supports and the order in which its skip filters are applied.
---

# Charm discovery and filtering

Charm discovery handles these layouts:

- **Flat**: one charm per top-level directory (has `charmcraft.yaml` or `metadata.yaml`).
- **Bundle**: a `bundle.yaml` directory; charms are in `charms/` subdirectories.
- **Monorepo**: a directory containing charm subdirectories, heuristically detected.
- **Monorepo with a root harness**: a monorepo with a runner (a tox configuration or a `Makefile`) and a Python manifest at the root, and where none of the charms have both. The root is run in place of the charms. If some of the charms do have both, they're run on their own, and the others are skipped.
- **Examples only**: a repository with no charms except in a top-level `examples/` directory, such as `canonical/operator`. The example charms are run. Any runner and Python manifest at the root are ignored. In other repositories, `examples/` directories are skipped.

Filters are applied as a chain. Each filter either returns `None` (passes) or a skip reason string. The chain short-circuits on the first reason:

1. `not_legacy`: skip reactive/hooks-based charms (`hooks/`, or `src/reactive/` with `src/layer.yaml`).
2. `has_python`: skip charms with no Python source.
3. `regex_filter`: skip charms not matching `--repo`.
4. `ignore_filter`: skip charms listed in `hyrum.toml [ignore]`.
5. `has_runnable_target`: skip charms with neither a tox configuration (`tox.ini`, `tox.toml`, or `[tool.tox]` in `pyproject.toml`) nor a `Makefile`.
6. Framework filter (if `--framework` is set).
