# AGENTS.md

Guidance for AI coding agents (and humans) working on this repository.
Read this whole file before making changes.

## What this repo is

`novavision-cli` is a Python CLI (`novavision`), published to PyPI. It registers
a machine as a device in **NovaVision Suite**, downloads the server package Suite
builds for it, and runs that server and its apps locally with Docker Compose. It
also manages OS boot services, a host metrics agent, an update listener and camera
discovery.

Users install it with `pip` or `pipx` on **Windows, Linux and macOS**. All three
are first-class targets. CI runs the full suite on all three.

## Hard rules

1. **Cross-platform.** Every change must work on Windows, Linux and macOS. See
   [Cross-platform rules](#cross-platform-rules). If you cannot verify a platform
   locally, say so in your summary. Do not claim it works.
2. **Do not touch the Suite contract on your own.** Do not add, change or remove
   anything that talks to NovaVision Suite unless the user explicitly asked for
   that change. See [NovaVision Suite boundary](#novavision-suite-boundary).
3. **Python 3.8 compatible.** `python_requires=">=3.8"` and ruff targets `py38`.
   Do not use `match`, `list[str]` / `dict[str, int]` at runtime, `X | Y` type
   unions, `str.removeprefix`, parenthesised context managers, or other 3.9+
   features. Use `typing.List`, `Optional`, and similar.
4. **No new dependencies** without the user's approval. Runtime dependencies in
   [setup.py](setup.py) are pinned on purpose.
5. **Do not bump `__version__`** in [novavision/__init__.py](novavision/__init__.py)
   unless asked. Version bumps are separate `chore: version bump` commits. The
   publish workflow refuses a version that is already on PyPI.
6. **Never print, log or commit tokens.** User tokens, `NOVAVISION_TOKEN`, MQTT
   or Redis credentials and `ACCESS_TOKEN` values must not reach stdout, log files,
   test fixtures or commits.

## Repository layout

| Path | Purpose |
|---|---|
| [novavision/cli.py](novavision/cli.py) | argparse entry point (`novavision.cli:main`), command dispatch, masked secret prompt, global flags |
| [novavision/installer.py](novavision/installer.py) | `install` / `update` / `uninstall`: Suite API calls, workspace and device registration, package download |
| [novavision/docker_manager.py](novavision/docker_manager.py) | Docker Compose lifecycle: start/stop server and apps, networks, status, logs, list |
| [novavision/service_manager.py](novavision/service_manager.py) | Boot services: systemd (Linux), launchd (macOS), Task Scheduler (Windows) |
| [novavision/credentials.py](novavision/credentials.py) | `login` / `logout` / `whoami`, saved credentials, owner-only file permissions (chmod / icacls with SID) |
| [novavision/host_metrics.py](novavision/host_metrics.py) | Host metrics agent (`_metrics` internal command) and its publisher container |
| [novavision/update_listener.py](novavision/update_listener.py) | Background listener (`_listen`) for Suite-pushed update messages over Redis |
| [novavision/camera.py](novavision/camera.py) | `camera` discovery and registration through the local agent and Suite |
| [novavision/cli_update.py](novavision/cli_update.py) | PyPI update notice and `self-update` (pip or pipx) |
| [novavision/config.py](novavision/config.py) | `~/.novavision/config.json`, `DEFAULT_HOST`, logs dir |
| [novavision/logger.py](novavision/logger.py) | `ConsoleLogger` (rich): levels, prompts, tables, JSON mode, log file |
| [novavision/utils.py](novavision/utils.py) | Hardware and OS info sent at device registration |
| [tests/](tests/) | pytest suite. `conftest.py` provides `FakeLogger` and the `nv_home` fixture |
| [.github/workflows/ci.yml](.github/workflows/ci.yml) | CI on Linux (plus a live Suite install), Windows and macOS |
| [.github/workflows/publish.yml](.github/workflows/publish.yml) | Manual PyPI publish from `main` |

All user state lives under `Path.home() / ".novavision"`: `servers.json`,
`config.json`, credentials, `Server/<id>/`, `logs/`. Internal commands `_service`,
`_metrics` and `_listen` are invoked by services and background processes, not by
users. Keep their argv stable.

## Development workflow

```bash
python -m pip install -e ".[test]"

# Lint (same as CI)
python -m compileall -q novavision
ruff check novavision tests

# Unit tests (no Docker needed)
python -m pytest tests -m "not integration"

# Docker Compose integration tests (need a running Docker daemon)
python -m pytest tests -m integration
```

- Branches: work on a feature branch off `develop`. PRs go to `develop`, and
  `develop` is merged to `main`. CI runs on PRs to `main`.
- Commits use conventional prefixes, as in the history: `feat:`, `fix:`,
  `chore:`, `fix(test):`, `feat(camera):`.
- Keep diffs focused. Do not reformat unrelated code. The repo uses ruff with a
  minimal rule set, not a formatter.
- Do not commit `__pycache__/`, `*.pyc`, `dist/`, `build/`, coverage files or
  anything under a real `~/.novavision`.

## Cross-platform rules

Most past bugs in this repo were platform bugs: icacls principals, host gateway on
Windows, path separators in tests, Colima on macOS, sudo home on Linux. Assume any
change can break a platform you are not running on.

**Paths and files**
- Use `pathlib.Path` and `Path.home()`. Never hardcode `/`, `\\`, `~`, `/tmp`,
  `/home/...` or `C:\...`. Never build paths by string concatenation.
- On Windows the home dir is `%USERPROFILE%`, not `%APPDATA%`
  (see [tests/test_paths.py](tests/test_paths.py)).
- Always pass `encoding="utf-8"` to `open()`, `read_text()` and `write_text()`.
  The Windows default codepage is not UTF-8.
- Paths can contain spaces, for example `C:\Users\Selcuk Oz\...` or
  `C:\Program Files\...`. Quote them correctly.
- Windows locks open files. Close handles before you rename or delete, and prefer
  `Path.replace()` over `rename()` when overwriting.
- File permissions: `chmod` does nothing useful on Windows. Credentials use
  icacls with the user's SID there (see `_restrict_to_owner` in
  [credentials.py](novavision/credentials.py)). Keep both branches when you touch it.

**Processes and shell**
- Call `subprocess` with an argument list and `shell=False`. Avoid `shell=True`
  and shell-only syntax (pipes, `grep`, `&&`, `$VAR`) in new code. If you need a
  Windows command string, use `subprocess.list2cmdline`. On POSIX use
  `shlex.quote`.
- Find executables with `shutil.which()`. Do not assume `docker`, `docker compose`
  vs `docker-compose`, `sudo`, `systemctl`, `nvidia-smi` or `powershell` exist.
  Handle `FileNotFoundError` / `OSError`.
- `os.geteuid`, `pwd`, `grp`, `fcntl`, `signal.SIGKILL` and similar are POSIX-only.
  `winreg`, `ctypes.windll` and `msvcrt` are Windows-only. Guard them with a
  platform check, or `hasattr`, and import them inside the guarded branch.
- Privileges differ: Linux service setup needs root (watch for `SUDO_USER` home
  remapping), Windows needs admin, and macOS uses per-user LaunchAgents.
- Background processes: detaching works differently on Windows
  (creation flags) and POSIX (`start_new_session`). Mirror the existing pattern in
  [host_metrics.py](novavision/host_metrics.py).

**Platform detection**
- The codebase uses `platform.system()` (`"Linux"`, `"Darwin"`, `"Windows"`),
  `sys.platform == "win32"` and `os.name == "nt"`. Follow the style of the module
  you are editing. Always handle every OS: no silent fall-through where one OS
  does nothing by accident.

**Terminal output**
- The Windows console may not support ANSI or Unicode. Do not add emoji or
  box-drawing characters to output without an ASCII fallback (see
  `_stdout_can_encode_status_marks` in
  [docker_manager.py](novavision/docker_manager.py)).
- Line endings: do not compare raw output against `"\n"`-joined strings without
  normalising `\r\n`.

**Docker**
- Docker Desktop (Windows, macOS) and native Docker (Linux) behave differently:
  `host.docker.internal` / host-gateway, networking, GPU runtime, startup on boot.
  CI on macOS uses Colima, and Windows CI has no Linux-container engine.

**Tests for platform code**
- Use the `nv_home` fixture so tests never touch the real home directory. It
  patches `HOME`, `USERPROFILE` and `Path.home()`.
- When logic branches on OS, test every branch by monkeypatching
  `platform.system` / `sys.platform` / `os.name`, and make sure the test itself
  still runs on all three OSes (for example, do not hit real `ctypes.windll` on
  Linux).
- Compare paths as `Path` objects, not strings with `/`.
- Use `pytest.mark.skipif(platform.system() != ...)` only for behaviour that
  truly cannot be simulated.

## NovaVision Suite boundary

This CLI is a client of NovaVision Suite (`DEFAULT_HOST = https://suite.novavision.ai`,
plus environments such as `alfa.suite.novavision.ai`). The Suite API is owned by
another team and is not in this repo. You cannot see what the server accepts.

**Only make Suite-facing changes the user explicitly asked for.** This includes:

- adding, renaming or removing an endpoint (`{host}api/...`)
- changing HTTP methods, query parameters (`expand=...`, paging), headers,
  request payload fields or how responses are parsed
- changing auth (token header format, `api/auth/default/profile` verification)
- changing hosts, `DEFAULT_HOST`, host canonicalisation, or adding Suite
  environments
- changing the Redis/MQTT topics, channels or message formats used by the update
  listener, or env keys read from the server package `.env`
- changing the contents or layout of server packages, or the hardware info sent at
  registration ([utils.py](novavision/utils.py))
- adding calls to any new external service

If a task seems to need one of these, **stop and ask the user**. Say what you
think is needed and why. Do not guess endpoint names, field names or response
shapes, do not "fix" an endpoint that looks wrong, and do not add fallbacks to
alternative URLs. When the user provides the contract, implement exactly that.

Never run commands that create, change or delete real devices, workspaces or
servers in Suite (`novavision install`, `uninstall`, `update`, `camera --register`
against a real host) unless the user asks for it. In tests, mock `requests`. Never
call a real Suite host from unit tests.

## CLI conventions

Follow these existing patterns and general CLI good practice:

- **Exit codes:** 0 on success, non-zero on failure. Errors raise
  `SystemExit(1)` and are caught at the top of `run()` / `main()`. Do not let raw
  tracebacks reach users, and do not call `sys.exit()` deep in library code when
  returning a failure is possible.
- **Output goes through the logger.** Use `ConsoleLogger` methods (`info`,
  `success`, `warning`, `error`, `note`, `table`, `emit_json`, `loading`), not bare
  `print()`, so `--quiet`, `--json`, `--no-color` / `NO_COLOR` and log files keep
  working.
- **`--json` output must stay machine-readable.** Nothing except the JSON payload
  on stdout in JSON mode. Treat JSON field names as a public API.
- **Non-interactive mode:** every prompt must have a flag equivalent
  (`--yes`, `--non-interactive`, `--id`, `--workspace`, `--port`). When stdin is not
  a TTY, fail with a clear message instead of hanging on a prompt.
- **Destructive actions** (uninstall, delete device, remove folders) need a
  confirmation prompt or `--yes`.
- **Backward compatibility:** do not rename or remove commands, flags, env vars
  (`NOVAVISION_TOKEN`) or on-disk files (`servers.json`, `config.json`) without the
  user's approval. Add new options in a backward-compatible way.
- **Help text:** every new command and flag gets an argparse `help=`. Update
  [README.md](README.md) when user-facing behaviour changes.
- **Error messages** say what went wrong and what the user can do next, for
  example "Run 'sudo systemctl enable docker' before enabling the NovaVision
  service."
- **Network calls** need timeouts and must handle `requests.exceptions.*`
  gracefully.
- **Startup speed:** keep import-time work light. The update check runs in a
  background thread and must never block or break a command.
- **Secrets:** read tokens from the masked prompt, the `--token` flag,
  `NOVAVISION_TOKEN` or saved credentials. Never echo them.

## Testing expectations

- Every bug fix or feature comes with tests in [tests/](tests/) that mirror the
  module (`test_<module>.py`).
- Use `FakeLogger` and `nv_home` from [tests/conftest.py](tests/conftest.py).
  Inject dependencies (`post=`, `get=`, `ask=`, `sleep=`) as existing code does,
  instead of patching globals where possible.
- Mark anything that needs a real Docker daemon with `@pytest.mark.integration`.
- Before you finish, run lint and the unit tests. If your change touches
  platform-specific code, say which platforms you tested and which only CI will
  cover.

## Manual preview

Pytest does not show the CLI a person sees. Before a user-visible change is
finished (a table, message, prompt, or flag), run that command and put the
full output in your reply. That is the check before anyone publishes. Do not
publish, and do not bump `__version__`.

Use the editable install of this repository (`python -m pip install -e ".[test]"`
from the repository root, the directory that contains `setup.py`). A copy
installed from PyPI will not show the change. Run `novavision` with `HOME` and
`USERPROFILE` set to a new empty temporary directory for that command only.
Windows uses `USERPROFILE` as the home directory, so set both. Never use a
developer's real home, and never read or write their `~/.novavision`. Delete
the temporary directory when you have the output.

Do not run `install`, `update`, `uninstall`, or `camera --register` for a
preview. Those talk to Suite. Pass flags that skip prompts (`--id`, `--yes`,
`--non-interactive`). A preview must not sit waiting for input. If the
command needs a running server, Docker, or Suite to show the interesting
state, say which part you did not run. Do not start or stop a developer's
real server to get the picture.

## Before you finish a task

- [ ] Works on Windows, Linux and macOS, or the gaps are stated clearly
- [ ] No Suite-facing change the user did not ask for
- [ ] Python 3.8 compatible, no new dependencies
- [ ] `ruff check novavision tests` and `pytest -m "not integration"` pass
- [ ] Tests added or updated, README updated for user-facing changes
- [ ] User-visible CLI output rendered from the editable install of this
      repository against a temporary home, and the rendered text included in
      the reply
- [ ] No secrets, no `__pycache__`, no version bump unless asked
- [ ] Smallest complete change (see [Ponytail](#ponytail-smallest-complete-change)),
      and skipped work or risks named in your reply

## Ponytail: smallest complete change

Adapted from the
[ponytail skill](https://github.com/DietrichGebert/ponytail/blob/main/skills/ponytail/SKILL.md)
(MIT). Work like a lazy senior developer: solve the whole problem with the least
new code. The best code is code never written.

**Before you write**, read the task and the code it touches. List every place the
change must reach: callers, tests, fixtures, argparse wiring, README, all three OS
branches. Check what it could break for users: data in `~/.novavision` it could
destroy, tokens it could expose, scripts that call the CLI and stop working. That
is the scope. Extra features are not.

**Take the first option that fully works:**

1. Does it need to exist? Skip features, flags and flexibility nobody asked for,
   and name them in one line in your reply.
2. Is it already in this codebase? Reuse it the way the surrounding code does:
   `Installer.request_to_endpoint`, `ConsoleLogger`, `config.load_config`,
   `DockerManager.run_docker_compose`, `FakeLogger` / `nv_home` in tests.
3. Is it in the standard library? Use it (`pathlib`, `shutil.which`, `subprocess`,
   `json`, `argparse`).
4. Is it in an installed dependency (`requests`, `rich`, `psutil`, `pyyaml`,
   `docker`, `redis`, `packaging`)? Use it. Never add a dependency for a few lines.
5. Otherwise, write the minimum code that works and reads at a glance.

**Rules**
- Be lazy about the solution, never about finishing it: update every caller,
  test and fixture the change breaks.
- No abstraction, wrapper, option, config key or "for later" code nobody asked
  for. Prefer deleting code to adding it. Keep the existing module structure and
  conventions.
- Bug fix: before editing, grep every caller of the function you touch, then fix
  the root cause once, in the shared code.
- Code you move or merge keeps its error handling and validation.
- Between two options of equal size, take the one that is correct on edge cases,
  and in this repo on every OS.
- New non-trivial logic (a branch, loop, parser, path or permission handling,
  anything security-related) gets at least one small test. Trivial changes need
  none.
- A shortcut with a known limit gets a comment:
  `# shortcut: <the limit>, <when to upgrade>`.
- Comment only the why the code cannot show, in one line.

**Never cut:** validation of user input and Suite responses, error handling that
prevents data loss, secret handling and file permissions, the code path for any of
the three OSes, or anything the user asked for.

**End your reply** with one or two lines: what you skipped or did not check (for
example "not tested on macOS"), and any risk the user must know about.
