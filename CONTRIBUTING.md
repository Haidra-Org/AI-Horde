<!--
SPDX-FileCopyrightText: 2022 Konstantinos Thoukydidis <mail@dbzer0.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->
# AI-Horde Contributing Guide

**Working only on documentation?** [Preview and check the site](#documentation) with uv. You can skip Docker and the test setup.

## Run the unit and integration tests

Start Docker and open a terminal in the cloned repository (the folder containing `pyproject.toml`).
If you haven't used uv before, [install uv](#install-uv) first.

```bash
uv sync --group dev
uv run pytest tests/unit tests/integration
```

Pytest starts missing test services automatically. You can leave the API stopped.

**Working on code and docs?** Replace the first command with `uv sync --group dev --group docs`.
The `dev` group leaves out Zensical, which builds the documentation site.

[Many tests skipped?](#when-many-tests-skip) · [Docker permission denied?](#troubleshoot-docker-access) · [Run the API locally](#how-to-run-ai-horde-locally)

### Install uv

uv manages Python and the packages this project needs. Run **one** of these commands to install it.

| Platform | Command |
| --- | --- |
| Linux or macOS | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| macOS with Homebrew | `brew install uv` |
| Windows with WinGet | `winget install --id=astral-sh.uv -e` |

Open a new terminal and run `uv --version`. If it prints a version, return to the repository
and [run the two commands above](#run-the-unit-and-integration-tests). If your shell can't find
`uv`, see [uv's installation guide](https://docs.astral.sh/uv/getting-started/installation/).

### What the two commands do

- `uv sync --group dev` creates a project environment in `.venv` and installs the packages pinned in
  `uv.lock` for the project and the selected groups, including pytest and Testcontainers. This project uses Python 3.12
  or 3.13. By default, [uv downloads a compatible Python](https://docs.astral.sh/uv/guides/install-python/)
  if it can't find one on your machine.
- `uv run pytest tests/unit tests/integration` runs both suites inside that environment. You can leave
  `.venv` inactive and use `uv run` for other project commands too, such as `uv run python --version`.

**On later runs**, start Docker and repeat just the `uv run pytest` command with both paths.
[uv checks the environment](https://docs.astral.sh/uv/concepts/projects/sync/) before running the command,
including after you pull changes. Omit the paths to run only the unit suite, or give pytest one file
for a faster check.

```bash
uv run pytest tests/unit/test_dependency_runtime.py
```

### Which dependency groups do I need?

This repository defines separate groups in [pyproject.toml](pyproject.toml#L100). uv includes `dev`
by default. Naming it explicitly makes the test setup easier to recognize.

| Task | Command from the repository root |
| --- | --- |
| Run tests, lint or use pre-commit | `uv sync --group dev` |
| Work on both code and the documentation site | `uv sync --group dev --group docs` |
| Preview the site without installing the application | `uv run --locked --only-group docs zensical serve` |

`uv sync` makes the environment match your selection. Running `uv sync` or `uv sync --group dev`
after the combined setup can remove Zensical. Repeat the combined command to keep both groups.
For an occasional preview, the `uv run` command above installs missing docs tools on demand and
leaves existing development packages in place. The separate `telemetry-profiling` group is for
profiling deployments. You can leave it out of both workflows.

### How pytest starts services

Some unit tests use PostgreSQL too.
The first run can take longer while Docker downloads images.

During a test run, the shared fixtures
use `--test-deps=auto` by default. They try PostgreSQL at `localhost:5432/postgres` with the user and password
`postgres` unless you set `POSTGRES_URL` (in `host:port/database` form), `PGUSER` or `PGPASSWORD`.
If that connection fails, pytest tries to start a temporary PostgreSQL container. You don't need to install
PostgreSQL locally. Use a dedicated test database if you supply one. Tests create and drop schemas.

Most Redis tests use fakeredis. When a test needs a real Redis server or S3-compatible object storage,
the shared fixtures can start Redis or Garage if a suitable local service is unavailable.
To supply services yourself, use `--test-deps=external` or set `AI_HORDE_TEST_DEPS_MODE=external`.
This disables automatic startup in the shared fixtures. See [the optional test stack](tests/docker-compose.yml)
for service settings.

### When many tests skip

A successful exit can still mean that a service was unavailable. Look for **Missing test dependencies**
near the end of the output. It groups affected tests by cause. Use `-rs` to see all skip reasons.
To make missing dependencies fail the run as they do in CI, set `AI_HORDE_REQUIRE_TEST_DEPS=1`.
For a quick PostgreSQL check in Bash, run

```bash
AI_HORDE_REQUIRE_TEST_DEPS=1 uv run pytest --test-deps=auto -x tests/unit/test_wp_status_consistency.py
```

In PowerShell, set `$env:AI_HORDE_REQUIRE_TEST_DEPS = "1"` before running the same `uv run pytest` command.
Use `Remove-Item Env:AI_HORDE_REQUIRE_TEST_DEPS` to restore the default afterward.
The `-x` option stops at the first failure. Once the check passes, rerun both suites.

### Troubleshoot Docker access

If the error includes `Error while fetching server API version` and `Permission denied`, the Docker
client could not reach the daemon to start PostgreSQL. Run these checks in the same shell as pytest,
without `sudo`.

```bash
docker ps
docker context ls
uv run python -c "import docker; print(docker.from_env().ping())"
```

- **If `docker ps` fails**, check that Docker is running. On Linux with the standard system daemon,
  compare `id -nG` with the group shown by `ls -l /var/run/docker.sock`. If you recently gained group
  access, sign out and back in. Follow [Docker's Linux setup guide](https://docs.docker.com/engine/install/linux-postinstall/)
  if you need access. The `docker` group grants root-level privileges. Avoid running pytest with `sudo`
  or making the socket world-writable.
- **If `docker ps` works but the Python check fails**, compare `DOCKER_HOST` with the active context's
  endpoint. The test harness resolves local socket contexts automatically unless you set `DOCKER_HOST`.
  The standalone Python check uses the SDK's environment directly. In Bash, inspect the endpoint with
  `docker context inspect --format '{{.Endpoints.docker.Host}}'`. If it is the intended local socket,
  set `DOCKER_HOST` to that value and retry the Python check. See also
  [Docker's rootless setup tips](https://docs.docker.com/engine/security/rootless/tips/).
- **If the Python check prints `True`**, the SDK can reach Docker. For a PostgreSQL image pull error,
  try `docker pull ghcr.io/haidra-org/ai-horde-postgres:latest` and check the registry response.
  For a startup timeout, inspect the last connection error in the pytest summary.

When asking for help, include the failing command, your operating system, the dependency mode and the
relevant error. Remove passwords, tokens and connection strings before sharing logs.

## How to run AI Horde locally

Clone the repository, then follow [Docker Compose setup](README_docker.md#with-docker-compose) for the API,
PostgreSQL and Redis. Configure the copied environment file before starting: its example service addresses are
placeholders. Central Redis is required to initialize the fleet's image-model snapshot. The Docker guide includes
an API check and log commands for failures.

For host-side development tools, [install uv](#install-uv), then run the following from the repository root.

```bash
uv sync --group dev
```

This prepares the Python environment; it does not start the required services. To run the API on the host instead
of in Compose, configure `.env` with reachable database and Redis addresses and credentials before running
`uv run python server.py -vvvvi --horde stable`. Stop a container API already using port 7001 first.
Check `http://localhost:7001/api/v2/status/models?type=image` for a JSON model list. On failure, inspect the server
log for database or model-reference bootstrap errors before submitting work.

## How to contribute to the AI Horde code

We are happy you have ideas to improve this service and we welcome all contributors.

Once you have an idea you want to work on, we suggest you first open a [feature request](https://github.com/orgs/Haidra-Org/projects/14) as the AI Horde has a lot of moving pieces in multiple components which might need to be adjusted, such as the AI Horde API, the reGen worker or the horde-engine library.

Our codebase makes use of multiple tools to keep our work standardized. We typically use [pre-commit](https://pre-commit.com/) to ensure that all linting and code checking is performed.

To enable the pre-commit hook, run

```bash
uv run pre-commit install
```

This will ensure that the project will prevent you from commiting changes which will not pass our CI checks.

The tools we're using are the following

### ruff

We use ruff for linting and formatting.

To identify and fix (if possible) all files as necessary, simply run:


```bash
uv run ruff check . --fix
```

To format all files:

```bash
uv run ruff format .
```

Ruff might request extra manual fixes

### reuse

[Reuse](https://reuse.software/) ensures that all license and contribution info is maintained. You usually don't need to do anything about this unless you add a new file, or you make significant changes in an existing one.


#### New files

If you add a new file, you need to ensure that it has the copyright and license information with a command like this:

```bash
reuse annotate  --copyright db0 --license="AGPL-3.0-or-later"  horde/my_new_code.py
```

Simply replace the copyright with your own username and optionally email.

The license to choose is based on the file.

* For normal code contributions, use `AGPL-3.0-or-later`
* For non-GenAI art and other such creative contributions, use `CC-BY-SA-4.0`
* For trivial files such as .gitignore and Generative AI art, use `CC0-1.0`

#### Existing files

If you did some significant contributions to the code (i.e. not things like syntax, spelling. linting etc), then just add your own copyrights to an existing file. For example:

```bash
reuse annotate  --copyright db0 horde/existing_code.py
```

Simply replace the copyright with your own username and optionally email.

Note that the pre-commit will not complain if you forget to add your copyright notice to an existing file.

### .git-blame-ignore-revs

We use `.git-blame-ignore-revs` to ignore certain commits when using `git blame`. This is useful for commits that do a lot of formatting changes, or other non-functional changes. You can configure your git to ignore these commits by running the following command:

```bash
git config blame.ignoreRevsFile .git-blame-ignore-revs
```

### Peer instance contract version

A deployment may run several AI-Horde instances, including the chat front, against one database and Redis, and replace
them one at a time. `PEER_INSTANCE_CONTRACT_VERSION` in `horde/consts.py` lets the deployment check whether that is safe:
instances of two versions can serve together only when the values match. The value is in the heartbeat
(`/api/v2/status/heartbeat`) and in `/.well-known/serviceinfo`.

Bump it in the same change when the new version and the previous one must not serve at the same time. Examples:

- a schema change that the previous version cannot run against
- a changed format of values in the database or Redis that the previous version cannot read, or would overwrite
- a change to the native chat responses or chat Redis entries that the previous chat front cannot read

When the values differ, a deployment replaces every instance together instead of one at a time.

## Documentation

[Install uv](#install-uv), then run these commands from the repository root to preview the site.

```bash
git submodule update --init -- docs/haidra-assets
uv run --locked --only-group docs zensical serve
```

Open [the local preview](http://localhost:8000/) and save a change under `docs/` to see it refresh.
Press Ctrl+C to stop the server. The first command fetches the shared tools at the revision recorded
by this repository. Repeat it after pulling a change to the submodule or if the tools directory is empty.

`--only-group docs` selects the site builder without requiring the application or test packages.
`--locked` checks that `uv.lock` matches `pyproject.toml` and stops if the lockfile needs updating.
You can use the same preview command in a [combined development environment](#which-dependency-groups-do-i-need).

### Edit pages and regenerate indexes

The `docs/` tree follows the [Haidra documentation standard](docs/haidra-assets/docs/meta/documentation.md), which
covers how a document is filed, what its front matter declares, and how each class of document is written.

Set `audience` on each tutorial and how-to. Choose an identifier from the comments in
[the guide index](docs/audiences.md). Use `order` to sort pages within a group.
If you add, move or remove a page, update the navigation in [zensical.toml](zensical.toml).
After editing pages, regenerate the indexes and include any resulting changes in your pull request.

```bash
uv run --locked --only-group docs python docs/haidra-assets/tools/gen_doc_index.py docs
uv run --locked --only-group docs python docs/haidra-assets/tools/gen_adr_index.py docs/decisions
```

### Check the site before submitting

These commands check the indexes, page metadata and navigation without rewriting them, then build
the site in `site/` with warnings treated as errors.

```bash
uv run --locked --only-group docs python docs/haidra-assets/tools/gen_doc_index.py docs --check --nav zensical.toml
uv run --locked --only-group docs python docs/haidra-assets/tools/gen_adr_index.py docs/decisions --check
uv run --locked --only-group docs zensical build -s
```

See the [tooling guide](docs/haidra-assets/tools/README.md) for index rules and the
[documentation workflow](.github/workflows/docs.yml) for the remaining CI checks, including link validation.

## Code of Conduct

We expect all contributors to follow the [Anarchist code of conduct](https://wiki.dbzer0.com/the-anarchist-code-of-conduct/). Do not drive away other contributors due to intended or unintended on bigotry.
