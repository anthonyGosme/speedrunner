# speedrunner user guide

Everything you can do with speedrunner, what it does behind your back, and how to
undo it. For what it gains, see the [README](../README.md); for how it is built,
[ARCHITECTURE.md](ARCHITECTURE.md).

- [The idea in one minute](#the-idea-in-one-minute)
- [Calling a tool](#calling-a-tool)
- [Your shell: wrappers and warm-up while you type](#your-shell-wrappers-and-warm-up-while-you-type)
- [Scripts: `exec` and `activate`](#scripts-exec-and-activate)
- [pre-commit and git hooks](#pre-commit-and-git-hooks)
- [Other commands](#other-commands)
- [Forcing a native run](#forcing-a-native-run)
- [Why did a call run natively?](#why-did-a-call-run-natively)
- [Environment variables](#environment-variables)
- [Where things live](#where-things-live)
- [Platforms and runtimes](#platforms-and-runtimes)
- [aws v2](#aws-v2)
- [Java and the JVM](#java-and-the-jvm)
- [Launchers: az, gcloud](#launchers-az-gcloud)
- [python -m](#python--m)
- [uv run and uvx](#uv-run-and-uvx)
- [Known limits](#known-limits)
- [Stopping every daemon](#stopping-every-daemon)
- [Uninstall](#uninstall)
- [What 1.0 promises](#what-10-promises)

## The idea in one minute

A Python, Ruby, PHP or Node tool spends most of a short call starting its
interpreter and loading its code. speedrunner keeps one daemon per tool, with that
code already loaded, and forks it for each call. The forked child gets your
arguments, current directory, environment, umask, terminal and standard streams,
runs the tool, and hands back its exit code.

Two rules hold whatever happens:

- **Before the tool starts**, any problem (no daemon yet, the tool was upgraded, an
  environment the daemon cannot honour) sends the call to the real tool, natively.
  You see the same output, only slower.
- **Once the tool has started**, speedrunner never runs it again, whatever dies. If
  the client loses track of the child, it says so and exits with 125:
  `speedrunner: lost track of aws (pid 4242) after it started; not re-running it`.

## Calling a tool

`srr` is a prefix, like `time` or `nice`. It works for any tool, with nothing to
set up, in a terminal or in a script:

```bash
srr aws s3 ls
srr black --check src/
srr rubocop app/models/user.rb
srr ./manage.py migrate        # a script by path: one daemon per project
srr php artisan route:list     # `php script`: the script gets a daemon of its own
srr python3 -m pytest -q       # `python -m module`: see [python -m](#python--m)
srr uv run black --check src/  # through uv: see [uv run](#uv-run-and-uvx)
```

`srr` is a link to `speedrunner`. The long form is the same thing:

```bash
speedrunner run aws -- s3 ls   # the `--` is required
```

The first call runs natively while the tool's daemon starts beside it: it is a
little slower than native (15 to 40 ms for aws). The gain starts with the second
call. What `srr` gets that is not a script of a runtime speedrunner serves (`ls`,
a Go or Rust binary) is simply executed: there is nothing to preload.

## Your shell: wrappers and warm-up while you type

Add one line to your shell's startup file:

```bash
eval "$(speedrunner init zsh)"     # in ~/.zshrc  (zsh 5.3 or later)
eval "$(speedrunner init bash)"    # in ~/.bashrc (bash 4.2 or later)
```

Then enroll the tools you want served without a prefix:

```bash
speedrunner enroll aws black rubocop
aws s3 ls                          # now served
speedrunner enroll                 # lists the enrolled tools
```

- `enroll` writes the names to `~/.config/speedrunner/tools`
  (`$XDG_CONFIG_HOME/speedrunner/tools`), one per line. To unenroll a tool, delete
  its line; the change applies to new shells.
- The hook defines a function per enrolled tool:
  `aws() { command speedrunner run aws -- "$@" }`. An alias or function of your own
  with the same name is left alone.
- After `speedrunner enroll`, the current shell gets the new wrapper at once.
- `enroll` refuses what it cannot serve:
  `speedrunner: ls: cannot be preloaded (no shebang); left native`.

**Warm-up while you type.** As soon as you have typed an enrolled tool's name and a
space, the hook runs `speedrunner prewarm <tool>` in the background. That starts
the daemon if needed, so that even the first call of the day is fast, provided
the rest of the line takes you a few hundred milliseconds to type. It also works after the prefix:
`srr ansible ` warms up ansible, enrolled or not. Leading `VAR=value` words are
skipped. It costs a couple of microseconds per keystroke and one background
process per command line.

In bash the warm-up is bound to the space key, in the emacs and vi-insert keymaps.
If your space key already does something else (`magic-space`), the hook leaves it
alone and you lose only the warm-up. macOS ships bash 3.2: the bash hook then says
`speedrunner: the bash hook needs bash 4.2 or later` and sets nothing up; `srr`
works as is, and so does zsh, the default shell.

## Scripts: `exec` and `activate`

Scripts do not see your shell's functions. Two ways to serve every tool a script
calls, without editing each line: `exec`, which also works as a shebang, and
`activate`.

```bash
speedrunner exec ./nightly.sh          # run the script under speedrunner
```

```bash
#!/usr/bin/env -S speedrunner exec bash
# the same, as the script's own shebang (env -S: coreutils 8.30+, macOS, BSD)
```

```bash
#!/bin/bash
eval "$(speedrunner activate)"         # first line of the script: no prefix after it
aws s3 ls
black --check .
```

Both put first on `PATH` a private directory of links named after tools, all
pointing to the client. `aws` in the script then finds the link, and the client
serves the real `aws` further down the `PATH`. `PATH` is inherited, so
subprocesses are covered too: `xargs`, `make` (for a recipe marked as
recursive, see [Known limits](#known-limits)), a script the script runs.

**Auto mode** (no tool named): a link for every Python, Ruby, PHP and Node script
on your `PATH`, plus `php` itself, for `php script` calls. The directory is
rebuilt only when a `PATH` directory changes: a few milliseconds the first time,
next to nothing after. Daemons start:

- at once for enrolled tools;
- at once for the tools the script will call more than once, in the order it
  first calls them. speedrunner reads the script to guess this: a tool in a loop
  (its condition included), in a function called more than once, from a loop or
  recursively, run by `xargs` or `find -exec`, or written twice. Files read by
  `source` or `.` with a literal path are followed;
- for any other tool, at its second call. This catches what the reading cannot
  see (`eval`, a command name in a variable). A tool called once costs nothing.

At most one daemon preloads per CPU at a time; the next starts as soon as one is
ready (`SPEEDRUNNER_START_JOBS` changes the limit). A tool the script reaches
before its daemon is ready runs natively. A wrong guess never changes the output,
only when a daemon starts.

**Naming tools**: `speedrunner exec -t aws -t black ./deploy.sh` or
`eval "$(speedrunner activate aws black)"` links only those tools (plus the
enrolled ones) and starts their daemons at once.

**`--eager`** (`exec --eager …`, `activate --eager`), in auto mode: start the daemon
of every tool the script mentions, even once. Worth it when that single call comes late in the
script, once the daemon is ready; useless if it comes first. Each daemon costs
memory (below) and the CPU of its preload.

A daemon outlives the script: the next run finds it warm, for 4 hours by default.

## pre-commit and git hooks

```bash
speedrunner exec git commit
```

git runs pre-commit's hook by its path, and the hook starts Python by its absolute
path: neither goes through `PATH`. Only the hook's `#!/usr/bin/env bash` does. So
when pre-commit is on `PATH` (auto mode) or named (`-t pre-commit`), `exec` and
`activate` also put a `bash` link next to pre-commit's. Called as `bash` on a hook
written by `pre-commit install`, the client follows it as a
[launcher](#launchers-az-gcloud) and serves pre-commit itself. Any other `bash`
call goes straight to the real bash, at the cost of one more client start (about
4 ms). Nothing in your repository changes.

pre-commit's default hooks run from environments of its own, by absolute path:
they stay native. Hooks declared `language: system` run the tools from your `PATH`
and are served too: black, isort, flake8 and mypy on a changed file, 1.11 s →
0.31 s per commit
([measurements](../bench/results/20261031T214045Z-precommit-hook-docker/ANALYSE.md),
in French).

In auto mode the hook's daemon starts at pre-commit's second call;
`speedrunner exec -t pre-commit git commit`, or enrolling pre-commit, starts it at
the first. That daemon (pre-commit run as `python -m pre_commit`) is not the one
`speedrunner status pre-commit` reports, which serves the `pre-commit` command; it
stops after 4 hours unused, or with the [stop-everything loop](#stopping-every-daemon).

## Other commands

| Command | What it does | Exit code |
|---|---|---|
| `speedrunner demo [--runs N]` | Measures the gain on this machine, with the tools it has (see below). | 0 |
| `speedrunner status <tool>` | Prints the daemon's state: `ready …`, `disabled: <reason>` or `down`. | 0 if ready, else 1 |
| `speedrunner stop <tool>` | Stops the daemon (`stopping`), or prints `down`. | 0 if one stopped, else 1 |
| `speedrunner prewarm <tool>` | Starts the daemon if none is up, or replaces one the tool's upgrade made stale. Returns at once. | 0, 1 if it cannot start one |
| `speedrunner enroll [<tool>…]` | Enrolls tools; with no argument, lists them. | 0, 1 or 127 if refused |
| `speedrunner init zsh\|bash` | Prints the shell hook, for `eval`. | 0 |
| `speedrunner --version`, `speedrunner version`, `-V`, `srr --version` | Prints the version, as `speedrunner 1.2.3`. | 0 |
| `speedrunner --help`, `speedrunner help`, `-h`, `srr --help` | Prints the usage. | 0 |

All of them exit with 127 for a tool not found on `PATH`, and 2 on a usage error.
`status`, `stop` and `prewarm` also take `php <script>`
(`speedrunner status php artisan`) and `python -m <module>`
(`speedrunner stop python3 -m pytest`), and wait up to 3 s for a daemon that is still
starting rather than answer `down`.

**`demo`** runs only a fixed list of well-known tools (aws, pip, ansible, black,
poetry, mypy, pytest, rubocop, rspec, rake, bundle, gem, rails, composer,
phpunit, phpstan, npm, eslint, prettier, jest and some more), and only with
`--version`: never whatever else is on your `PATH`. For each one installed, it
times the native call and the served call (median of `--runs`, 3 by default),
compares their outputs, and stops the daemons it started. On an Intel Mac:

```text
speedrunner demo: 8 tools found here, 3 runs each, median time

  command                     native  speedrunner    gain  same output
  pip3 --version              404 ms        27 ms   15.2x  yes
  rake --version              258 ms        25 ms   10.2x  yes
  gem --version               153 ms        16 ms    9.9x  yes
  rails --version             170 ms runs natively here
  npm --version               228 ms        79 ms    2.9x  yes
  …
```

(`rails` there is macOS's own, on Ruby 2.6, which speedrunner does not serve.)

**`status`** of a ready daemon:

```text
ready pid=53935 preload_ms=369 modules=345 levels=1,2,3 learned=1 blacklisted=0 memo=0 gen=1 tty_read=-
```

`preload_ms` is how long the daemon took to load the tool; `modules`, how many
modules it holds; `levels`, the [preload levels](#environment-variables) in use;
`learned`, the modules it added after watching calls; `blacklisted`, those it
refused (they print, start a thread, take a file lock, change the environment,
leave an object with a finalizer, or fail as they load); `memo`, data files kept
parsed (botocore); `gen`, how many times the
preload grew; `tty_read`, which of fds 0 to 2 the tool asked "is this a terminal?"
as it loaded. `learning=N`, when present, means modules are still being vetted.

## Forcing a native run

When a call matters too much to take any risk, or to rule speedrunner out while
chasing a bug, ask for the tool itself:

```bash
srr --native aws s3 rm s3://bucket/key            # this call
SPEEDRUNNER_NATIVE=1 aws s3 rm s3://bucket/key    # the same, without the prefix
SPEEDRUNNER_NATIVE=1 ./deploy.sh                  # everything it runs
```

The client then replaces itself with the tool, as `exec` does: no daemon is asked
or started, and a launcher is not followed. A daemon already up stays up, and
unused.

- `--native` goes before the tool's name: after it, it is the tool's own argument.
  The long form is `speedrunner run --native <tool> -- [args...]`.
- It covers one process. If that tool calls other tools through the links of
  `exec` or `activate`, they are served; `SPEEDRUNNER_NATIVE`, inherited, covers them.
- `srr --native` also works for a tool you enrolled, or that a script's links
  serve: it finds the real tool past them.
- A client older than 0.4.6 ignores `SPEEDRUNNER_NATIVE` and serves the call as
  usual, without a word, while it stops on `--native` (`command not found`) and
  runs nothing. When it matters and the version is in doubt, use `--native`.
- Typing either form warms nothing up in zsh or bash.
- `speedrunner prewarm` refuses to start a daemon under `SPEEDRUNNER_NATIVE`, and
  `speedrunner demo` ignores the variable, since it measures the gain.

## Why did a call run natively?

Ask:

```console
$ SPEEDRUNNER_DEBUG=1 srr pip3 --version
speedrunner: running pip3 natively: connect: No such file or directory (os error 2)
pip 24.3.1 from /usr/local/lib/python3.13/site-packages/pip (python 3.13)
```

Or make a slow call an error, in a benchmark or a test:

```console
$ SPEEDRUNNER_REQUIRE_FAST=1 LANG=C srr pip3 --version
speedrunner: fast path unavailable: startup env differs: LANG
$ echo $?
124
```

With `SPEEDRUNNER_REQUIRE_FAST=1`, the client exits with 124 instead of running
the tool natively, so nothing runs at all.

Each daemon writes a log next to its socket, `<tool>-<hash>.log` in the
[runtime directory](#where-things-live): what started it, how long its preload
took, what it learned or refused, and why it exited.

```console
$ cat /run/user/1000/speedrunner/pip3-*.log
speedrunner[53935] preloaded pip3 in 369 ms, started by run pid=53933; ready pid=53935 …
speedrunner[53935] learned in 65 ms; ready pid=53935 … learned=1 … gen=1 tty_read=-
```

The reasons you can meet, and what to do:

| Reason | Meaning | What to do |
|---|---|---|
| `connect: No such file or directory` | No daemon yet; this call started one. | Nothing: the next call is served. |
| `connect: Connection refused` | The daemon died; this call started another. | Nothing. |
| `runtime dir: …` | The [runtime directory](#where-things-live) is missing (the very first call) or is not yours with mode 0700. | If it persists, check `ls -ld` on it. |
| `not a script of a runtime speedrunner serves` | A native binary, or a script for another interpreter. | Nothing to gain. |
| `` the interpreter itself: only `-m module` is served `` | `python3` given a script, `-c`, `-` or nothing. | See [python -m](#python--m). |
| `stale: installed files changed` | The tool, a module it loaded, or its interpreter changed. The daemon exits and a new one starts. | Nothing. |
| `startup env differs: LANG` | A variable the interpreter reads as it starts differs from the daemon's: `PYTHON*`, `LANG`, `LC_ALL`, `LC_CTYPE` (Python); `RUBY*`, `GEM_*` and the same locale variables (Ruby); `PHPRC`, `PHP_INI_SCAN_DIR` (PHP); `NODE_*`, `UV_THREADPOOL_SIZE`, `LANG`, `LC_ALL`, `LC_MESSAGES` (Node). | `speedrunner stop <tool>`: the next call starts a daemon with your current environment. |
| `import-time env differs: KEY` | The tool read `KEY` as it loaded, and kept its value. Yours differs from the daemon's. | Same. |
| `import-time env keys differ`, `import-time flag check: --x` (Node) | A module listed the environment's keys, or looked for a flag on the command line, as it loaded. | Same, or live with it. |
| `import-time terminal state differs: fd 1` | The tool asked whether stdout was a terminal as it loaded. The daemon was started from a terminal and this call is piped (`tool \| less`), or the reverse. | Natural; the daemon keeps the state it started with. |
| `import-time terminal state differs: fd 1, and the load printed on both streams` | The tool printed on stdout and stderr as it loaded, both go to the same place here, and the daemon was started from a terminal and this call is not on one (`tool 2>&1 \| less`), or the reverse. | Natural; the two streams would come out in the wrong order. |
| `import-time terminal state differs: fd 1, and the load printed on it, then replaced it` | The tool printed as it loaded, then put a `sys.stdout` of its own, and only one of the two, the daemon or this call, is on a terminal. | Natural; what it printed first would come out at the wrong time. |
| `the load left output in a stream of its own` | The tool put a `sys.stdout` of its own as it loaded, and printed on it without flushing. | Natural. |
| `gem version chosen on the command line` (Ruby) | A RubyGems binstub was called with `_1.2.3_` to pick a gem version. | Nothing. |
| `credentials differ from the daemon's` | Your group or supplementary groups differ (`newgrp`, `sg`). | Nothing: it would run with the wrong groups. |
| `fd 0 is closed` | One of your standard streams is closed. | Nothing. |
| `the cwd is deleted`, `the cwd has its own json` | A tool run as `python -m module` (az, `python3 -m pytest`) would import from the current directory. | Nothing: it would see other code natively. |
| `preload failed: …`, `threads running after preload`, `threads appeared in the daemon`, `spare children keep dying` | The daemon cannot fork this tool safely, and `status` shows `disabled: …`. Every call runs natively. | Read the log. `speedrunner stop <tool>` frees its memory. |
| `cannot follow the launcher: …`, `the launcher execs no script or module` | See [launchers](#launchers-az-gcloud). | |
| `uv: …`, `uv run: …` | A uv call the client does not step into. | See [uv run](#uv-run-and-uvx). |
| `handshake: …` | The daemon did not answer within 3 s: still preloading a slow tool, or a machine under heavy load. | |

The daemon takes its environment from the client that started it. The variables
above are the only ones it compares; every other variable is passed to each call
as you have it.

`SPEEDRUNNER_DEBUG` also tells you when a daemon cannot even start:
`speedrunner: cannot start eslint daemon: this build has no Node addon for this libc`.

## Environment variables

Read by the client, on each call:

| Variable | Default | Effect |
|---|---|---|
| `SPEEDRUNNER_DEBUG` | unset | Any value: say on stderr why a call runs natively, or why a daemon cannot start. |
| `SPEEDRUNNER_NATIVE` | unset | Any value but empty or `0`: run the tool natively, sub-processes included, and start no daemon. Outranks `SPEEDRUNNER_REQUIRE_FAST`. See [Forcing a native run](#forcing-a-native-run). |
| `SPEEDRUNNER_REQUIRE_FAST` | unset | `1`: exit with 124 instead of running the tool natively. |
| `SPEEDRUNNER_NO_AUTOSTART` | unset | Any value: `run`, `srr`, `exec` and `activate` never start a daemon. `prewarm` and `demo` still do. |
| `SPEEDRUNNER_START_JOBS` | CPUs available | How many daemons `exec` and `activate` let preload at once. |
| `SPEEDRUNNER_DAEMON` | unset | For development: the path of a daemon file. The daemons are looked for in its directory, instead of next to the binary, in `../share/speedrunner`, or the copy built into the binary. |

Read by a daemon when it starts, from the environment of the call that started it.
To change them, stop the daemon and start it again with the new value:

| Variable | Default | Effect |
|---|---|---|
| `SPEEDRUNNER_FOLLOW_AFTER` | `30` | Seconds the daemon's directory must go unused before it follows a client elsewhere, for a tool that keeps the current directory it loaded in. |
| `SPEEDRUNNER_IDLE_TIMEOUT` | `14400` (4 h) | Seconds without a call before the daemon exits. All runtimes. |
| `SPEEDRUNNER_PTY_WAIT` | `2` | Seconds to wait for what a tool printed as it loaded, when the daemon stands in a pty for a terminal. Past that, it restarts and calls run natively. Python and Ruby. |
| `SPEEDRUNNER_PRELOAD_RETRY` | `60` | Seconds before a daemon whose load failed exits, so that the next call starts a fresh one. Calls run natively meanwhile. Python and Ruby. |
| `SPEEDRUNNER_PRELOAD` | `1,2,3` | Preload levels. 1: the modules the tool's script imports. 2: the modules earlier calls loaded later on, learned. 3: botocore's data files, kept parsed. Python reads all three, Ruby 1 and 2. PHP and Node have no levels. |
| `SPEEDRUNNER_MEMO_MB` | `16` | Python, level 3: megabytes of source JSON kept parsed. |

```bash
SPEEDRUNNER_IDLE_TIMEOUT=600 speedrunner prewarm aws    # this aws daemon exits after 10 idle minutes
```

Read by `install.sh`: `SPEEDRUNNER_VERSION` (a tag such as `v0.4.6`; the latest
release by default), `SPEEDRUNNER_BIN_DIR` (where to install),
`SPEEDRUNNER_NO_MODIFY_PATH=1` (leave your shell's startup files alone) and
`SPEEDRUNNER_BASE_URL` (where to download from, for tests). When building the
client from source, `SPEEDRUNNER_NODE_ADDONS` names a directory of prebuilt Node
addons.

The client sets `SPEEDRUNNER_LAUNCH_ENV` and `SPEEDRUNNER_OBJC_ADDED` for the
daemons it starts on macOS, which remove them at once. Do not set them yourself.

The standard `XDG_RUNTIME_DIR`, `XDG_CONFIG_HOME`, `XDG_CACHE_HOME` and
`XDG_DATA_HOME` move the directories below.

## Where things live

| What | Where |
|---|---|
| Sockets, locks, logs, link directories | `$XDG_RUNTIME_DIR/speedrunner/`, else `/tmp/speedrunner-<uid>/` (the usual case on macOS, under `sudo` and in containers, and when `$XDG_RUNTIME_DIR` is too deep for a socket path: 104 bytes on macOS, 108 on Linux) |
| Enrolled tools | `$XDG_CONFIG_HOME/speedrunner/tools`, else `~/.config/speedrunner/tools` |
| What daemons learned | `$XDG_CACHE_HOME/speedrunner/`, else `~/.cache/speedrunner/`: one `<tool>-<hash>.json` per tool and installed version |
| The daemons themselves | `$XDG_DATA_HOME/speedrunner/daemons/<hash>/`, else `~/.local/share/speedrunner/daemons/<hash>/` |

**The runtime directory** holds, per tool, `<tool>-<hash>.sock` (the daemon's Unix
socket, mode 0600), `.sock.lock` (so that only one daemon starts however many calls
race), `.log`, and for a launcher a `.target` file. The `bin-<hash>/` and
`bin-auto-<hash>/` directories are the links of `exec` and `activate`. The
`<hash>` tells two tools of the same name apart, such as `pip` in two virtual
environments: each has its own daemon.

Before using that directory, the client and the daemons check that it is a real
directory (not a symbolic link), owned by you, with mode exactly 0700. Otherwise a
daemon refuses to start and every call runs natively. Once connected, the client
also checks that the daemon runs as your user, and the daemon checks the same of
the client. speedrunner never listens on a TCP port.

**The daemons** are built into the binary. The client writes them out the first
time it needs them, into a directory named after their content, so an upgraded
speedrunner never runs an older daemon file. After an upgrade, the old directory
can be deleted.

**Memory.** One daemon per tool, while you use it: 28 to 40 MB for a typical
Python, Ruby or PHP tool (median PSS, shared pages split fairly), about 60 MB for a
Node tool, up to 200 MB for the largest. A daemon exits after 4 hours without a
call (`SPEEDRUNNER_IDLE_TIMEOUT`), or with `speedrunner stop <tool>`.

**Upgrading a tool.** `pip install -U awscli`, `gem update`, `npm update`: the
daemon notices. Its fingerprint covers the interpreter, the tool's script, the
installed packages' directories and records, and every module file it loaded,
watched with inotify on Linux and kqueue on macOS. On a change, the call runs
natively, the old daemon exits, and a new one starts in the background. With the
shell hook, typing `aws ` is enough to restart it. PHP tools also rely on OPcache,
which recompiles a changed file.

**Upgrading speedrunner.** A daemon already running keeps serving until it exits.
To switch every tool to the new daemons at once, [stop them all](#stopping-every-daemon).

## Platforms and runtimes

**Linux**, x86_64 and aarch64, any distribution: the binary is static (musl).
Tested with the whole regression suite on Debian 12, Ubuntu 22.04 and 24.04,
Alpine 3.20 and Fedora 42, as root and as an unprivileged user.

**macOS** 11 or later, Intel and Apple Silicon: one universal binary, tested on macOS 15 (Intel) and macOS 26 (Apple Silicon) on every release. Python, Ruby,
PHP and Node tools are served, and launchers are followed. What differs:

- a tool module that uses CoreFoundation as it loads (proxy detection, a run
  loop) is not preloaded: forked children could not use it. It loads again on each
  call, so that tool gains less;
- module files are watched with kqueue, which misses a change of attributes alone
  (`touch`, `chmod`); a change of content is seen;
- macOS's own Ruby 2.6 is not served (its tools run natively, see below); Homebrew's or another Ruby 3 is;
- a Node built without its internal code cache (Homebrew's `node@22`) is served,
  with a smaller gain;
- the bash hook needs bash 4.2 or later (Homebrew's bash); macOS's bash 3.2 gets
  nothing from it. zsh has no such limit.

**Windows** is not planned.

**Runtimes.** Each daemon runs on the tool's own interpreter, the one its shebang
names: nothing else to install.

| Runtime | Versions | Notes |
|---|---|---|
| Python | 3.9 or later (3.9 to 3.14 tested) | Preload levels 1, 2 and 3. |
| Ruby | 3.0 or later (3.0 to 3.4 tested) | Levels 1 and 2. A binstub's `_x.y.z_` version argument runs natively. |
| PHP | 8.1 or later (8.1 to 8.6 tested) | Needs the FFI, pcntl and posix extensions; uses OPcache. Without them, tools run natively. |
| Node | 22 or later (22 and 24 tested) | Learning what a tool loads needs Node 22.15 or later; before that, only Node's own start is saved. |

**An older interpreter** cannot run its daemon: its tools simply run natively,
as without speedrunner. The first call asks the interpreter its version, in the
background, and notes it in `~/.cache/speedrunner/interpreters` (per interpreter
file: a new one is asked again); later calls start nothing. To see why a tool
is not served:

```bash
speedrunner status mytool
# down: python 3.7 is older than 3.9, the oldest speedrunner serves
```

`SPEEDRUNNER_DEBUG=1` prints the same reason on each call.

Node tools run in a daemon started with `--single-threaded`, so that V8 can be
forked: a tool that computes a lot can be slower than natively, and a tool whose
modules start threads as they load (vite) is slower served.

## aws v2

AWS's official install is a PyInstaller bundle: an executable, with the Python inside it.
speedrunner serves it like any Python tool, with nothing to set up, on Linux: x4.6 to x9.7
([measured](../bench/results/20261106T220000Z-aws-v1-v2-vps/ANALYSE.md)). A small launcher,
built into `speedrunner`, starts the daemon on the bundle's own Python.

- Only an executable named `aws`, from a bundle in one directory. Other PyInstaller tools
  run natively: they have not been compared with their native run.
- Not on macOS yet, where it runs natively.
- If the launcher cannot run (a data directory mounted `noexec`, a libc it does not suit),
  aws runs natively.
- The daemon's Python starts with `-S -B`, so `sys.flags` can differ from a native run's.

## Java and the JVM

Tools that run on the JVM are not served, and speedrunner does nothing to them:
it runs them natively. The JVM cannot fork, which is what the speedups rest on,
and what is left falls short of the x3 this project aims for. Measured on 49
commands from 33 CLIs, on JDK 25: the JDK's AOT cache gives a median of x1.58 and
none reaches x3; CRaC gives x1.69, and x3.31 at best, on a special JDK.
[The analysis](../bench/results/20261106T190000Z-jvm-j0-docker/ANALYSE.md) has
every command.

You can use the AOT cache yourself, on JDK 24 or later. Run the command once to
train it, which takes a few seconds more, then pass the cache:

```bash
java -XX:AOTCacheOutput=tool.aot -jar tool.jar --version
java -XX:AOTCache=tool.aot -jar tool.jar --version
```

- It suits the JDK's own tools best (`javac`, `jshell`: about x2.3) and build
  tools least (about x1.2). Some gain nothing: `pmd` here.
- If the jar moves or changes, the tool still runs, but the JVM prints errors on
  stderr: train it again.
- For a tool behind a launcher script, `JAVA_TOOL_OPTIONS` takes the same options,
  and the JVM then prints `Picked up JAVA_TOOL_OPTIONS` on stderr.
- A launcher may pass options that exclude the cache. JRuby's does, and the JVM
  then refuses to start: remove the options if that happens.

## Launchers: az, gcloud

Some tools are a script that prepares an environment, then `exec`s Python or Ruby
on the real tool: gcloud is a shell script ending in `exec "$CLOUDSDK_PYTHON" …
gcloud.py`, az (from pip) a Python script ending in `os.execl(sys.executable, …,
"-m", "azure.cli", …)`, and brew a bash script that runs `env -i … bash -p brew.sh`,
which ends in `exec` of Ruby on `brew.rb`. Preloading the launcher would gain
nothing.

So the client runs the launcher natively, under ptrace, and stops it the instant
it `exec`s the Python or Ruby interpreter, before a single instruction of the tool
runs.
It then serves what the launcher was about to run, with the environment, umask
and ignored signals the launcher set up, by a daemon of its own. The launcher's
preamble runs once per call, as natively (6.6 ms for gcloud, 7.5 ms for az,
about 240 ms for brew's, which runs git and Xcode's tools).

```bash
srr gcloud config list
srr brew info gh                     # 1.07 s → 0.57 s on an Intel Mac
speedrunner enroll gcloud az brew    # and the shell wrappers serve them too
```

Limits:

- Only a launcher whose last command is an `exec` of Python or Ruby is followed.
  wp-cli and drush go through two shell scripts and then PHP: they run natively.
- Ruby is served on a script named by a plain absolute path (as `brew.rb` is),
  with options that change nothing per call: `-W…`, `-w`, `-U`, `--disable…`,
  `--enable…`, encodings, `-r`, an absolute `-I`. Anything else (`-e`, `-n`,
  `-C`, a relative script) runs natively.
- ptrace must be allowed. In a container without it, or with Yama
  `ptrace_scope` set to 3, the client says `cannot follow the launcher: ptrace
  unavailable` and runs the launcher natively, once.
- In scripts, name shell launchers: `speedrunner exec -t gcloud …`,
  `activate gcloud`, or enroll them. Auto mode links only Python, Ruby, PHP and
  Node scripts, so az is linked and gcloud, a shell script, is not. Once a call
  has been followed, naming the launcher also starts its daemon, as `prewarm`
  does.
- `prewarm` of a launcher does nothing until one call has been followed. After
  that, it runs the launcher's preamble without arguments to find its target.
- On macOS, a launcher written in Python on a framework build of Python (az
  installed by pip on python.org's or Apple's Python) runs natively; shell
  launchers (gcloud, Homebrew's az, brew) are followed. macOS does not let one
  process read another's umask: the launcher, and every script a shell runs on
  its way (brew.sh), is read for `umask` commands, and one that may change yours
  runs the call natively. brew.sh's `umask go-w` changes nothing to the usual
  022. SIGCHLD, SIGWINCH, SIGURG, SIGIO and SIGINFO, if the launcher leaves
  them ignored, are served as left at their default: macOS reports both the same
  way once the interpreter is execed.

## python -m

`python3 -m pytest` runs a module through the interpreter, a native binary. The
client recognises this form: the module gets a daemon of its own, for that
interpreter and its options, and each call is served as natively, with the same
`sys.argv` and `sys.orig_argv`, and the current directory first on `sys.path`.

```bash
srr python3 -m pytest -q tests/
srr .venv/bin/python -m mypy src/       # another interpreter or venv: another daemon
speedrunner enroll python3              # zsh and bash: `python3 -m ...` itself is served
speedrunner exec -t python3 make test   # a script or a Makefile that calls python3 -m
speedrunner status python3 -m pytest    # status, stop and prewarm take the same form
```

In a Linux container, with the tools in a venv, medians of 20 runs
([measurements](../bench/results/20261108T173000Z-python-m-docker/ANALYSE.md)):

| Call | Native | Served | Gain |
|---|---:|---:|---:|
| `python3 -m pip --version` | 304 ms | 18 ms | x17 |
| `python3 -m black --version` | 243 ms | 16 ms | x15 |
| `python3 -m black -q --check fmt.py` | 224 ms | 20 ms | x11 |
| `python3 -m mypy --version` | 212 ms | 20 ms | x11 |
| `python3 -m pytest -q test_one.py` | 339 ms | 96 ms | x3.5 |

Same output as native in every case. `python3 -m pytest` gains what `pytest`
called directly gains: the form costs nothing.

The interpreter's own options (`-s`, `-I`, `-X dev`, `-W error`) are passed on,
and each set of them gets its own daemon; `-mpytest`, written as one word, is the
same as `-m pytest`. The call runs natively when:

- it names no module: a script (`python3 build.py`), `-c`, `-`, or the REPL. A
  script given to the interpreter is often a one-off; a daemon for each would cost
  more than it saves. A script with a shebang, called by its name, is served as
  any tool;
- a file or package in the current directory has the name of a module the daemon
  holds (`json.py`): natively, `python -m` would import that one
  (`the cwd has its own json`);
- the interpreter is older than 3.9.

Enrolled, `python3` gets a wrapper like a tool, so each of its other calls goes
through the client first, which then runs it natively (about 1 ms: `python3 -c pass` 17 → 18 ms). Typing
`python3 ` does not warm anything up: the module is not known yet. The first call
of a module starts its daemon.

## uv run and uvx

`uv run black` syncs the project's environment, then runs black from it. uv is a
native binary, so `srr` in front of it would only see uv, with black running
natively behind it. Instead the client steps into `uv run`: it puts itself in the
command's place, so uv does everything it does (sync, environment variables,
`PATH`), then starts the client, which serves the command.

```bash
srr uv run black --check src/     # runs: uv run <speedrunner> run black -- --check src/
speedrunner enroll uv             # zsh and bash: `uv run black` itself is served
speedrunner exec -t uv make lint  # a script or a Makefile that calls uv run
```

With black 24.10.0 and uv 0.13.7 in a Linux container, `uv run black --version`
takes 293 ms natively and 32 ms served (x9.2). black called directly goes from 288
to 18 ms (x16): the rest is uv's own preparation, about 14 ms, which still runs on
each call ([measurements](../bench/results/20261108T120700Z-uv-run-docker/ANALYSE.md)).
Enrolled, every other uv command (`uv sync`, `uv add`) costs one more client start.

The call is left to uv as it is when:

- it is not `uv run`: `uv sync`, `uv pip …`, `uv tool run`;
- the command is not a script of a runtime speedrunner serves (`uv run ruff`,
  `uv run python script.py`), or is not installed yet. `uv run python -m pytest`
  is served: the client takes `python`'s place and serves the module, as
  [`python -m`](#python--m). A command that uv's first
  sync or a `--with` package installs runs natively this once: the client would
  not find it, and its error would not be uv's;
- uv runs a file, not a command: `uv run script.py`, a URL, `-`, `--module`,
  `--script`;
- `--directory` or `--project` is given, or an option `uv run` did not document as
  of uv 0.13: the client could not tell where the command is.

`uvx black` (`uv tool run`) is not stepped into: the client cannot know beforehand
whether the package provides a command of that name, and when it does not, the
error would not be uv's. Write it out instead, 251 → 32 ms (x7.9):

```bash
uvx --from black srr black --check src/
```

A tool installed with `uv tool install` is an ordinary script on `PATH`, served
as any other.

## Known limits

What a fork from a daemon cannot make identical to a native run. Each is known,
and none runs a command twice.

- **The first call** of a tool runs natively, a little slower than without
  speedrunner, while its daemon starts. Use the shell hook or `exec` to start
  daemons early.
- **No controlling terminal.** The served tool has your terminal on its standard
  streams, but not as its controlling terminal. Python and Ruby tools that open
  `/dev/tty` themselves (a password prompt through `getpass`) are given yours.
  A subprocess the tool starts that opens `/dev/tty` (ssh, sudo, git asking for a
  password) fails, where natively it would find the terminal. Node tools get no
  `/dev/tty` at all.
- **Ctrl-Z** suspends the client, not the tool, which runs on. Ctrl-C, Ctrl-\,
  `kill`, terminal resizes and SIGHUP reach the tool as they would natively. A job
  already in the background with the terminal on its stdin runs natively.
- **What a tool makes as it loads is every call's.** A random generator seeded at
  load (`random.Random()`, Ruby's `Random.new`, a token, numpy's global one) gives
  the same values to each call; only the runtime's own global generators are
  reseeded. State read from a file at load is the daemon's copy: a tool that loads
  a history as it starts and saves it at exit loses what earlier calls added, and
  the file ends up with the last call's version. A log file opened at load keeps
  writing to the same file after a rotation. stdin read at load finds nothing.
- **Interpreter internals show.** Ruby's `Process.argv0`, stack frames of the
  daemon below the tool's, and a crash's backtrace in Ruby can tell the difference.
- **Limits only some can follow.** The tool runs in its daemon's cgroup, not the
  caller's: `systemd-run --scope -p MemoryMax=…` does not apply to it. A Linux
  Landlock ruleset cannot be seen either. `ulimit`, `nice`, `taskset`, namespaces,
  capabilities, seccomp and `no_new_privs` are followed: each different one gets a
  daemon of its own, started in that context, so a one-off `nice -n 19 tool` leaves
  a daemon idle for up to 4 h. `LD_PRELOAD`, `DYLD_INSERT_LIBRARIES`, a macOS sandbox
  and any open file descriptor above 2 (`<(…)`, `3>file`) run natively.
- **`make -j`, and a recipe marked as recursive.** macOS's make 3.81 gives its
  jobserver's file descriptors to every recipe under `-j`: those calls are served,
  without them. A tool there that runs a sub-make through a shell (`os.system`,
  PHP's `exec`), and would natively share the jobserver, gets `jobserver
  unavailable: using -j1` on stderr. Python's `subprocess` closes them natively
  too, so it gets that warning either way. make 4.3 gives them only to a recipe
  marked as recursive (`+`): such a call runs natively, and only
  `SPEEDRUNNER_DEBUG=1` says so (`fd 3 is open`). The same goes for any program
  that leaves another descriptor open for what it starts. make 4.4.1 uses a named
  pipe, with no descriptor to inherit: its calls are served.
- **A launcher that execs a setuid program named in a variable** loses its
  privileges under ptrace: `exec "$SUDO" …`. Named as is (`exec sudo …`), it is not
  followed.
- **The environment of the first call stays in the daemon's memory** and its
  `/proc/<pid>/environ` until it exits, at most 4 h after its last call. Only your
  own user's processes can read it.
- **The tool's parent** is the daemon: `getppid()` differs, and the tool leads its
  own process group.
- **`PYTHONHASHSEED`**: every call of a Python tool shares the daemon's hash seed,
  where native runs each draw one. The order of a `set` of strings is then the same
  from call to call. `random` and `uuid` stay random. More generally, an output whose
  order varies from one native run to the next comes out in the same order at each
  served call: `llm plugins` with several plugins, for one
  ([run](../bench/results/20261108T205000Z-llm-docker/ANALYSE.md)).
- **Values frozen at load.** The daemon checks what a tool reads as it loads: the
  environment variables, whether its streams are terminals, the files it opens or
  looks for, the directories it lists, and the current directory. A call that
  would see something else runs natively, and a file that changed gets the daemon
  restarted. It cannot see reads made in C (`getenv`, a native extension opening a
  file), nor the terminal's size read at load. A clock read at load is the
  daemon's (rspec's load time is corrected).
- **Variables set as a tool loads are there from the start.** A module or file
  that sets, changes or removes environment variables as it loads (bundler
  copies the environment into `BUNDLER_ORIG_*`, Homebrew's openssl sets a
  certificate path) has done so once, in the daemon; each call replays it before
  the tool runs. The tool sees the same variables natively, from the moment that
  file loads; served, from its first line. A call whose environment differs on
  one of those variables, or on one the file read, runs natively.
- **A tool that keeps the current directory it loaded in** (prettier, az, bundler)
  is served only from the directory its daemon started in: anywhere else it runs
  natively, with the right result. Once that directory has gone unused for 30 s
  (`SPEEDRUNNER_FOLLOW_AFTER`), the next call elsewhere still runs natively and
  restarts the daemon there. A script going back and forth between directories
  stays on the first. ansible is served elsewhere, unless that directory has its
  own `ansible.cfg`.
- **Learned modules are shared.** A module one command loaded is preloaded for all
  commands of that tool. Only code that inspects the list of loaded modules can
  tell. For Node, a module that patches Node's globals as it loads (`graceful-fs`,
  `signal-exit`) has that effect on every command.
- **Teardown can happen after you get your prompt back.** The client returns as
  soon as the tool's output is flushed and its exit code known; the interpreter's
  teardown goes on unseen, and a `flock` the tool holds is released at the very
  end. For a Python tool, this only holds when teardown has no code of the tool's
  to run: with a live object that has a `__del__`, or a suspended generator, the
  client waits for the end of teardown, as natively. Not looked for, and so not
  waited for: a weakref callback, and what a C extension does as it frees its
  objects. Not run at all: a generator suspended since the tool loaded, and any
  `__del__` after an uncaught Ctrl-C.
- **What a tool does as it loads happens once, in the daemon.** Writing to a file
  there, or keeping the process id or the time, is not done again for each call,
  and nothing detects it. A file lock is the exception, in Python and Ruby: a module
  that takes one as it loads is left to each call, and so holds as in a native run.
- **A directory made as a tool loads is shared.** A temporary directory, or one the
  tool makes itself, belongs to the daemon: all calls use the same one, where
  natively each has its own. A call finds it, or makes it again if it is gone; what
  the tool's exit handlers do to it is left for the daemon, which runs them as it
  exits. ansible's temporary directory is an example. In Python this also holds for
  a temporary file (`mkstemp`). Not covered: a temporary file in Ruby
  (`Tempfile.create`) removed by an exit handler, which later calls find gone; a
  directory removed by a subprocess (`rm -rf`) or, in Node, by an asynchronous call,
  which calls running at that moment find gone.
- **The daemon's own state**: if a daemon is started from a terminal and the tool
  checks for a terminal as it loads, later piped calls run natively, and the
  reverse.
- **Root and other users**: each user has their own daemons; one never serves
  another.

## Stopping every daemon

One tool: `speedrunner stop aws`.

There is no single command for all of them. This loop asks each running daemon to
stop; a call in progress finishes first:

```sh
dir=${XDG_RUNTIME_DIR:+$XDG_RUNTIME_DIR/speedrunner}
for lock in "${dir:-/tmp/speedrunner-$(id -u)}"/*.sock.lock; do
  read -r state pid < "$lock" || continue
  [ "$state" = running ] || continue
  ps -p "$pid" -o command= | grep -q speedrunner_daemon && kill "$pid"
done
```

Each lock file holds `running <pid>` while its daemon runs; the `ps` check skips a
pid left behind by a daemon that crashed. (BusyBox's `ps` has no `-p`; on Alpine,
check `/proc/$pid/cmdline` instead.)

## Uninstall

First [stop every daemon](#stopping-every-daemon), and remove the
`eval "$(speedrunner init …)"` lines from `~/.zshrc` and `~/.bashrc`. Then, by how
you installed it:

**install.sh**

```bash
rm ~/.local/bin/speedrunner ~/.local/bin/srr
```

That is where it installs them for a user, unless `~/bin` was already on your
`PATH` (then there), or `SPEEDRUNNER_BIN_DIR` said otherwise; as root, in
`/usr/local/bin`. `command -v srr` shows which. If it added that directory to your
`PATH`, it left a line ending in `# added by the speedrunner installer` in
`~/.profile`, `~/.bashrc` and `~/.zshrc`: delete it if nothing else needs it.

**Homebrew**

```bash
brew uninstall speedrunner
brew untap anthonyGosme/speedrunner
```

**Debian, Ubuntu**

```bash
sudo apt remove speedrunner
sudo rm /etc/apt/sources.list.d/speedrunner.sources /etc/apt/keyrings/speedrunner.asc   # the APT repository, if you added it
```

**Arch Linux** (built with `makepkg -si` in [packaging/aur](../packaging/aur))

```bash
sudo pacman -R speedrunner-bin
```

**What speedrunner wrote in your home**, the same for every method:

```bash
rm -rf ~/.config/speedrunner ~/.cache/speedrunner ~/.local/share/speedrunner
rm -rf "/tmp/speedrunner-$(id -u)"
[ -n "$XDG_RUNTIME_DIR" ] && rm -rf "$XDG_RUNTIME_DIR/speedrunner"
```

(with your `XDG_*` directories instead, if you set them). No package manager
removes these: they belong to your user, not to the package.

## What 1.0 promises

From 1.0 on, what follows changes in a way that breaks a script or a setup only
with a 2.0. Versions 1.x may add commands, options, variables and fields, never
take one away or change what it means:

- the commands and options in this guide: `srr`, `run`, `exec` (and its shebang
  form), `activate`, `enroll`, `prewarm`, `status`, `stop`, `init`, `demo`,
  `--native`, `version` and `help`, with their exit codes (2 for a usage error,
  124, 125, 127, and the tool's own code otherwise);
- the `SPEEDRUNNER_*` variables in [Environment variables](#environment-variables),
  those of `install.sh` included, apart from the three internal ones named below;
- the shell hooks that `speedrunner init zsh|bash` prints: the wrappers they
  define and the warm-up while you type;
- the directories in [Where things live](#where-things-live), the format of the
  enrolled-tools file (one tool per line), and the `running <pid>` line of each
  `.sock.lock`, which [Stopping every daemon](#stopping-every-daemon) reads;
- `status`'s three answers: `ready …`, `disabled: <reason>` and `down`.

Free to change in any version:

- the fields after `ready` in `status`, the messages of `SPEEDRUNNER_DEBUG`, and
  the text `demo` prints;
- the names and content of the files inside those directories, other than the two
  above: sockets, logs, link directories, what daemons learned, the daemons
  themselves;
- the protocol between the client and the daemons, which ship together in the
  binary;
- `SPEEDRUNNER_DAEMON`, `SPEEDRUNNER_LAUNCH_ENV` and `SPEEDRUNNER_OBJC_ADDED`,
  which are for development and for the client's own use;
- which tools are served and which run natively: a later version may serve more,
  or send a tool natively once it finds that a served call differs from a native
  one. Either way the output is the native one.
