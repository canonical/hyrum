# Hyrum

```{toctree}
:hidden:
:maxdepth: 2

tutorial/index
howto/index
reference/index
explanation/index
```

Hyrum bulk-runs a check (typically lint or unit tests) across many charm repositories, optionally patching one of their dependencies first.

The primary use case is pointing every charm's `ops` dependency at a development branch of the [operator](https://github.com/canonical/operator) repository to find out which charms break before shipping the change. Named after [Hyrum's Law](https://www.hyrumslaw.com/): once you have enough users, every observable behaviour of your code is depended on by somebody.

```{warning}
Hyrum executes third-party code on your machine. Unit tests — and, in principle, even lint hooks — run with your user's privileges: anything you can do, a test can do. Charm test suites may not mock every side effect, so a test may write or delete files anywhere your user can reach, install packages, modify `crontab`, download arbitrary content, or reach out to the network.

**Always run hyrum in an isolated VM** (for example, [Multipass](https://canonical.com/multipass) or an LXD virtual machine): create a throwaway instance, install hyrum inside it, and dispose of the instance when you are done. Alternatively, [run hyrum in the repository's workshop](#run-hyrum-in-a-workshop), which runs the checks in a container as a user that cannot modify the host. Do not run checks on your workstation, laptop, or any host holding data you care about.
```

## Install

```text
uv tool install --prerelease=allow hyrum
```

## Quick start

```text
# Clone every repository listed in ./charms.csv into ~/.cache/hyrum/charms:
hyrum get-charms

# Run tox -e unit across every charm, with ops patched to a development branch:
hyrum check unit --patch 'ops @ canonical:fix/my-change' --workers 8

# Run without patching any dependency (test charms as they are pinned):
hyrum check unit --no-patch

# Diff the last two runs to see what the patch changed:
hyrum compare ~/.cache/hyrum/results/unit.auto.prev.json \
              ~/.cache/hyrum/results/unit.auto.json

# Print a saved run again, without rerunning it:
hyrum show ~/.cache/hyrum/results/unit.auto.json

# Remove the build artefacts the runs left behind, keeping the checkouts:
hyrum clean
```

## In this documentation

### Get started

{doc}`Tutorial <tutorial/first-run>` — A hands-on introduction to Hyrum

### Use Hyrum

````{domain} Use Hyrum
```{slice} CLI
{doc}`Overview <explanation/hyrums-law>` slice
{doc}`Install <howto/install>`
{doc}`Command reference <reference/cli>`
{doc}`Configuration <reference/configuration>`
{doc}`Reclaim disk space <howto/reclaim-disk-space>`
```

```{slice} Patching
{doc}`Overview <explanation/design>` slice
{doc}`Run Hyrum <howto/run-charm-list>`
{doc}`Patch ops <howto/patch-ops-branch>`
{doc}`Patch other dependencies <howto/patch-other-dependency>`
{doc}`Supported charms <reference/supported-charms>`
```

```{slice} Charm selection
{doc}`Filter a run <howto/filter-a-run>`
{doc}`Charm discovery and filters <reference/charm-discovery>`
```

```{slice} Results
{doc}`Triage a run <howto/triage-a-run>`
{doc}`Compare runs <howto/compare-runs>`
{doc}`Suppress results <howto/suppress-results>`
{doc}`Output reference <reference/output>`
```
````

## How this documentation is organised

This documentation uses the [Diátaxis documentation structure](https://diataxis.fr/).

- {doc}`Tutorial <tutorial/index>`
- {doc}`How-to guides <howto/index>`
- {doc}`Reference <reference/index>`
- {doc}`Explanation <explanation/index>`

## Project and community

Hyrum is an open source project ([Apache 2.0 license](https://www.apache.org/licenses/LICENSE-2.0)) maintained by the Canonical Charm Tech team.

- [Report a bug](https://github.com/canonical/hyrum/issues)
- [Contribute](https://github.com/canonical/hyrum/blob/main/CONTRIBUTING.md)
- [Charm Development on Matrix](https://matrix.to/#/#charmhub-charmdev:ubuntu.com)
- [Discourse forum](https://discourse.charmhub.io/)
- [Code of conduct](https://ubuntu.com/community/docs/ethos/code-of-conduct)
