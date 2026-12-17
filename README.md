# super-apm

[![English](https://img.shields.io/badge/English-0969DA?style=flat&logo=googletranslate&logoColor=white)](README.md)
[![Русский](https://img.shields.io/badge/%D0%A0%D1%83%D1%81%D1%81%D0%BA%D0%B8%D0%B9-57606A?style=flat&logo=googletranslate&logoColor=white)](README.ru.md)

A wrapper for [Microsoft APM](https://github.com/microsoft/apm) to manage shared and local skills, MCP servers and hooks in Claude Code and Codex.

## Why use super-apm?

Have a personal skill, MCP server or hook you'd like to use in an APM (Agent Package Manager) project, but don't want it committed to Git or installed for everyone else on the project? Then Super-apm is for you!

Normally, adding an AI tool to a project's APM dependencies means it will be installed automatically for everyone working on that project.

Super-apm instead installs the tool (a skill, MCP server or hook) just for you. Your agent can use it in the project, while the tool's files and your personal settings stay out of Git.

Super-apm lets you install and update both team tools and your own additions with a single command.

- **Shared:** the package list in `apm.yml`, stored in Git with your project.
- **Local:** packages in `.apm-local/`, automatically excluded from Git along with their generated links and configuration.
- **Upstream snapshots:** a folder that the whole project uses from Git, refreshed only on your machine from a private source. Where the source lives stays in the repository's Git directory, so collaborators see the folder but not where it comes from.
- **Hidden dependencies:** skills that a package needs but no agent may discover, kept in the Git-ignored `.apm-hidden/` under a different file name.

## Install

Requires Python 3.11+, Git, uv, and APM on your PATH. Tested with APM 0.32.0.

```sh
uv tool install 'git+https://github.com/sagos95/super-apm.git@v0.15.0'
```

## Use

Run these from your project:

```sh
super-apm install owner/package          # add a shared package
super-apm install owner/package --local  # add a local package
super-apm install                        # install both scopes
super-apm update --yes                   # update both scopes
super-apm list                           # see all packages
super-apm status                         # check links and background refresh
```

Add `--shared` or `--local` to work with just one scope. No Git commits or pushes happen automatically.

## Share a tool from a private source

Bring a skill you maintain elsewhere into the project, so every collaborator gets it from Git, while only you can refresh it:

```sh
super-apm upstream add .apm/skills/my-skill --source ~/path/to/private-repo --subpath skills/my-skill
super-apm upstream sync    # copy the source's committed version into the snapshot
```

`--source` takes a local Git checkout or a Git URL. Only committed changes are copied. Commit the snapshot folder as usual; the source path and URL stay in `.git/super-apm/`, shared by every worktree of the repository and never tracked, and each worktree keeps its sync state in the Git-ignored `.apm-local/`. With session hooks installed, your snapshots refresh before each background install. A snapshot edited in the project is never overwritten.

## Hidden dependencies for router skills

A router skill chooses one of many methods and reads only that one. Installed as skills, the methods would add dozens of descriptions to the agent's skill list, which Claude Code and Codex cap at 1–2% of the context window. Instead, the router declares them in its own `apm.yml`:

```yaml
name: ux-router
version: 1.0.0
super-apm:
  hidden:
    destination: references/methods            # folder inside .apm-hidden/ux-router/
    rename: {SKILL.md: METHOD.md}              # the default; no file may stay SKILL.md
    dependencies:
      - emilkowalski/skills/skills/animate#64eb3de
      - {package: owner/repo/plugins/ux-strategy/skills/frame-problem, as: ux-strategy/frame-problem}
      - path: ../ux-check                      # relative to the package source
```

`super-apm install` places every method at `.apm-hidden/ux-router/references/methods/<name>/METHOD.md`; the rest of its folder stays as published. `update` and the daily session hooks refresh them together with ordinary packages, `list` shows their commits, `status` checks them, and uninstalling the router moves them to Trash. Entries use the usual APM formats, including private hosts and pinned `#ref`s; `as` picks the folder name, which defaults to the skill's own.

The router finds its methods by walking up from its own folder; a global install (`super-apm install -g`) keeps them in `~/.apm/.apm-hidden/`:

```python
from pathlib import Path

def hidden_dir(package: str) -> Path | None:
    for folder in Path(__file__).resolve().parents:
        if (folder / ".apm-hidden" / package).is_dir():
            return folder / ".apm-hidden" / package
    global_dir = Path.home() / ".apm" / ".apm-hidden" / package  # super-apm install -g
    return global_dir if global_dir.is_dir() else None
```

Why it works this way:

- **The list lives in the package's `apm.yml`.** APM 0.32 ignores the `super-apm` key, so the package keeps a single manifest and still installs with plain APM. The list is deliberately outside `dependencies.apm`, because APM would install those as visible skills.
- **The files go to `.apm-hidden/`, not into the installed package.** APM rewrites `.claude/skills/<package>` on every `apm install` and deletes any file it did not put there.
- **APM still downloads them.** super-apm runs `apm lock` in a private workspace: it resolves, downloads and pins packages without deploying anything into agent folders. The lockfile stays in `.apm-hidden/.super-apm/<package>/`.
- **Nothing from the package runs.** super-apm only downloads, copies and renames files.

Without super-apm, the router installs without its methods. The lock is per machine, so pin `#ref`s when every machine must get identical versions. [The advanced guide](docs/advanced.md#hidden-dependencies) lists the remaining rules.

## Automatic updates

`super-apm install` and `super-apm update` turn the automatic updates on by themselves. At the start of an agent session, packages and their hidden dependencies refresh in the background once per day.

The hook goes where the project keeps its packages. A project with a shared `apm.yml` gets it in `.claude/settings.json`, `.codex/hooks.json` and `.super-apm/bootstrap.py`; commit them so the whole team updates. A project with only local packages gets it in the Git-ignored `.claude/settings.local.json` and `.codex/config.toml`, which nobody else sees. A hook that is already there stays as it is.

To skip the hook, which should be rare, pass `--no-hooks` or set `SUPER_APM_NO_HOOKS=1`. To keep shared versions fixed, run `super-apm hooks install --shared-policy pinned`; local packages still update daily.

Approve the changed hooks in Codex and restart your agent session.

## When one package is broken

An author may delete a skill or close a repository. APM then fails the whole install. super-apm names the package and the reason, and finishes everything that does not depend on it:

- **Hidden dependencies** are installed for packages already on disk, first of all the project's own skills in `.apm/skills/`. Methods of a package that the failure left missing stay in place.
- **Local packages** install as usual.
- **The other shared packages** update if the broken one is already recorded in `apm.lock.yaml`. The broken one keeps working at its old version and is tried again a day later. By hand, this needs `super-apm update --yes`.

The exit code stays non-zero. The notice at session start, `super-apm status` and the log `.apm-local/super-apm-hook.log` show why a background refresh failed, without logins, tokens or URL parameters.

What super-apm cannot do:

- **There is no `apm.lock.yaml`, as in a fresh clone.** APM does not install part of the list, so no shared package is installed until the broken one leaves `apm.yml`. APM leaves the files of healthy skills on disk without recording them as its own. After the fix, run `super-apm install --shared --force`. It overwrites files with the same names, so save your edits to them first.
- **The unavailable package was just added and is not in `apm.lock.yaml`.** The other shared packages do not update either.

## Review of package updates

Daily updates bring other people's code to the agent without a human looking at it, so super-apm warns about every shared package whose installed version nobody has reviewed. This works in every project with no setup. Reviewed versions live in the committed `apm.reviewed.yaml`:

```sh
super-apm review                           # what needs review, with diff links
super-apm review approve owner/repo/skill  # after reading the diff; or --all
super-apm review trust 'my-org/*'          # never report your own organization
```

Commit `apm.reviewed.yaml` after approving so the warning clears for everyone. Until then every session start shows each unreviewed package with its old and new commits and a GitHub link, and the agent is told not to use the package until you confirm the review. An update that lands in the background mid-session is reported at the next prompt.

## More

[Advanced guide](docs/advanced.md): MCP and hook setup, additional commands, recovery, and development. Local MCP and hooks require Git-ignored project configuration files.

To upgrade super-apm itself, repeat the install command with `--force` and the desired version tag. A project records the release it requires in `.super-apm/bootstrap.py`. An older installed super-apm gets an update request at session start. Once a day super-apm also checks its source for a newer release and, when the project is behind, offers the commands that update both the installation and the project; nothing changes until you run them.

[MIT license](LICENSE).
