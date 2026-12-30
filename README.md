<p align="center">
  <img src="assets/logo.png" alt="Scout" width="180">
</p>

<h1 align="center">Scout</h1>

<p align="center">
  <strong>A map of your codebase for any LLM, in about a thousand tokens.<br>Pure Python. Zero dependencies. Fully local.</strong>
</p>

<p align="center">
  <a href="#install">Install</a> &middot;
  <a href="#usage">Usage</a> &middot;
  <a href="#connect-your-ai-tool">Claude Code, Cursor, Copilot</a> &middot;
  <a href="#how-it-works">How it works</a> &middot;
  <a href="#benchmarks">Benchmarks</a>
</p>

---

AI coding tools either dump your whole repo into the prompt or need a vector database to find anything. Scout gives the model a table of contents instead: what's in each directory, and what you're working on right now. It can then ask for detail on the files that matter.

```bash
scout init .
scout context | pbcopy   # paste into any LLM
```

- **Small.** FastAPI (3,002 files) comes out at ~1.3K tokens. A full dump is ~6M.
- **Always current.** Scout checks git on every run and updates only what changed, even after a branch switch.
- **Knows what you're doing.** Your branch, edits and recent commits decide what gets shown in detail.
- **Works with anything.** The output is plain markdown.

## Install

Needs Python 3.10+ and git.

```bash
git clone https://github.com/hriprsd/scout.git
cd scout
bash install.sh
```

This installs into its own virtualenv at `~/.scout/env/` and links `scout` into `~/.local/bin/`.

| Option | |
|---|---|
| `--global` | Link into `/usr/local/bin` instead (needs sudo) |
| `--dir ~/bin` | Link into another directory |
| `--upgrade` | Reinstall over an existing install |
| `--agents` / `--no-agents` | Set up Claude Code and Cursor, or don't, without asking |

To remove it, run `bash uninstall.sh`. Add `--purge` to delete the indexed data too, or `--dry-run` to preview.

## Usage

| Command | What it does |
|---|---|
| `scout init [path...]` | Register one or more repos |
| `scout context` | Print the repo map and what you're working on. **The main command** |
| `scout card <file>` | Print one file's summary |
| `scout tree` | Print the repo map only |
| `scout ls <dir>` | List the cards in a directory |
| `scout status` | Show how much of the repo is covered |
| `scout warm` | Build all cards now. `--force` rebuilds them from scratch |
| `scout gc` | Remove cards of deleted files. `--dry-run` previews |

### Context

```bash
scout context                 # what you're working on + repo map
scout context --for "rate limit the login endpoint"   # start with the files that match a task
scout context --full          # full source of active files + cards for related ones
scout context --tree-only     # just the repo map
scout context --workset-only  # just what you're working on
```

`--for` is for work you haven't started yet, when git has nothing to go on. It lists up to 10 files whose names, functions, classes or imports match your words, and says why. It matches words, not meaning: "rate limit" finds `rateLimit()` but not `throttle()`.

### Cards

A card is a short summary of one file. Reading it is much cheaper than reading the file:

```
$ scout card src/auth/middleware.ts

# src/auth/middleware.ts
142 lines | typescript

## Purpose
Middleware for auth

## Public API
- validateToken
- requireRole
- refreshSession

## Functions
- validateToken(req, res, next)
- requireRole(...roles: string[]): Middleware
- refreshSession(req): Promise<Session>

## Imports
- import { verify } from "jsonwebtoken"
- import { findUser } from "../db/users"
```

### Many repos at once

```bash
scout init ~/projects --scan          # register every git repo under a folder
scout init ~/projects --scan --warm   # and build their cards now
```

## Connect your AI tool

**Claude Code and Cursor:** the installer offers to do this for you. To do it later:

```bash
bash agents.sh install      # or: uninstall
```

It adds two things for each tool it finds:

- **A short rule** that is always loaded, so the assistant checks Scout before it opens files.
- **A skill** with the full reference, loaded only when needed.

In `~/.claude/CLAUDE.md` it only touches its own marked block.

**GitHub Copilot:** copy [`copilot-instructions.md`](examples/copilot-instructions.md) to `.github/copilot-instructions.md` in your repo.

To set up a single project instead, copy the files from [`examples/`](examples/).

## How it works

Context comes in three levels, so the model only pays for the detail it needs:

| Level | What | Typical size |
|---|---|---|
| **Working set** | Cards for up to 40 files you're changing, or full source with `--full` | 1-10K tokens |
| **Repo map** | One line per directory | 0.5-2K tokens |
| **File cards** | Signatures, exports, imports and types | ~50 tokens or more per file |

1. **List** the repo's files with git, so `.gitignore` is respected.
2. **Parse** each file with regexes into a card. Files are hashed, so only changed content is parsed again.
3. **Store** the cards in one SQLite file per repo, `~/.scout/repos/<repo>/cards.db`. It's only a cache: delete it and Scout rebuilds it.
4. **Check** git on every run and refresh whatever changed since the last one.

`scout init` also adds small git hooks that refresh cards in the background after a commit, checkout or merge. They're optional and only make things faster. If you use `core.hooksPath` (husky, for example), Scout leaves that folder alone and works without them.

**When to run `scout warm` yourself:** only after changes that `git status` doesn't report, such as sparse-checkout settings, `git submodule update --init`, or edits to `assume-unchanged` files.

**Languages:** Python, TypeScript, JavaScript, JSX, TSX, Go, Rust, Java, Kotlin, Ruby, PHP, C, C++, C#, Swift, Scala, Shell, Lua, R, SQL, Terraform/HCL, YAML, TOML, JSON, HTML, CSS, SCSS, Vue, Svelte, Zig, Elixir, Erlang, Clojure, Dart, Markdown.

## Benchmarks

Against [Repomix](https://github.com/yamadashy/repomix), a popular repo-to-prompt tool, on an Apple M4 Pro:

| Repo | Scout | Repomix | Repomix `--compress` | Scout is smaller by |
|---|--:|--:|--:|--:|
| **Flask** (265 files) | ~680 tokens | ~296K | ~227K | **436x** |
| **Express** (242 files) | ~686 tokens | ~181K | ~58K | **264x** |
| **FastAPI** (3,002 files) | ~1.3K tokens | ~6.0M | ~4.8M | **~4,500x** |

| Time | Scout | Repomix | Scout, 1 file changed | Repomix, 1 file changed |
|---|--:|--:|--:|--:|
| **Flask** | 0.33s | 8.00s | 0.32s | 1.17s |
| **Express** | 0.29s | 1.14s | 0.28s | 1.07s |
| **FastAPI** | 0.92s | 3.04s | 1.13s | 1.52s |

The two do different jobs. Repomix gives the model all of the code, Scout tells it where to look. See the [functional comparison](benchmarks/functional-comparison.md) for examples and [`benchmarks/`](benchmarks/) for the method and how to reproduce it.

## Roadmap

- [ ] `scout mcp`: MCP server for direct tool integration
- [ ] `scout watch`: update cards as files change
- [ ] `scout diff`: what changed since the last session
- [ ] Reverse imports: who uses this file
- [ ] Tree-sitter parsing for better accuracy
- [ ] Configurable card fields

## Learn more

On Medium: [700x fewer tokens than dumping your repo](https://medium.com/@hriprsd/i-built-a-codebase-indexer-that-uses-700x-fewer-tokens-than-dumping-your-repo-9c8314f86a23), [regex parsers, content addressing and zero dependencies](https://medium.com/@hriprsd/building-scout-part-2-regex-parsers-content-addressing-and-zero-dependencies-cc976eaac339).

## License

MIT. The logo is a German Shorthaired Pointer. They find things.
