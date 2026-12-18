<!--
SPDX-FileCopyrightText: 2022 Konstantinos Thoukydidis <mail@dbzer0.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->
# AI-Horde Contributing Guide

## How to run AI Horde locally

Clone the repository, then follow [Docker Compose setup](README_docker.md#with-docker-compose) for the API,
PostgreSQL and Redis. Configure the copied environment file before starting: its example service addresses are
placeholders. Central Redis is required to initialize the fleet's image-model snapshot. The Docker guide includes
an API check and log commands for failures.

For host-side development tools, install Python 3.12 or 3.13 and uv, then run from the repository root:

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

You can install all the dev tools we're using by using `requirements.dev.txt` and then the pre-commit hook

```bash
uv sync --group dev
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

The `docs/` tree follows the [Haidra documentation standard](docs/haidra-assets/docs/meta/documentation.md), which
covers how a document is filed, what its front matter declares, and how each class of document is written.

Set `audience` on each tutorial and how-to. Choose an identifier from the comments in
[the guide index](docs/audiences.md). Use `order` to sort pages within a group.
After adding or changing a document, regenerate the indexes.

```bash
python docs/haidra-assets/tools/gen_doc_index.py docs
python docs/haidra-assets/tools/gen_adr_index.py docs/decisions
```

CI fails on a stale index. See [docs/haidra-assets/tools/README.md](docs/haidra-assets/tools/README.md) for the
checking modes these tools accept.

## Code of Conduct

We expect all contributors to follow the [Anarchist code of conduct](https://wiki.dbzer0.com/the-anarchist-code-of-conduct/). Do not drive away other contributors due to intended or unintended on bigotry.
