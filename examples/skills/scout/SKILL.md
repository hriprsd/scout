---
name: scout
description: Reference for the scout CLI, which prints a compact map of a codebase. Use when setting up scout in a repo, when its output looks stale, wrong or too long, when `scout context` fails, or when you need a scout command beyond `context` and `card`.
---

# Scout

Scout keeps a short card (purpose, signatures, exports, imports) for every source file and prints them as a map. It checks git on every run, so the output matches the working tree without a separate update step.

## Commands

| Command | Use it for |
|---|---|
| `scout context` | What is being worked on, plus one line per directory |
| `scout context --for "<task>"` | The same, starting with up to 10 files that match the task |
| `scout context --full` | Full source of changed files, plus cards of related files. Can be long |
| `scout context --tree-only` | Only the map |
| `scout context --workset-only` | Only the files being worked on |
| `scout card <file>` | One file's card |
| `scout ls <dir>` | Every card in a directory |
| `scout status` | How many files have a fresh card |
| `scout init <path>...` | Register repos. `--scan` finds every git repo under a folder |
| `scout warm --force` | Rebuild all cards |

## Getting good results from --for

It matches words in file names, functions, classes, exports and imports, not meaning.

- Use words the code is likely to use: "rate limit login", not "stop people hammering the sign-in page".
- `rateLimit`, `rate_limits` and "rate limiting" count as the same words. "auth" also finds `authentication`.
- Tests rank below the code they cover. Put "test" in the task to change that.
- If nothing fits, try a synonym or read the map below the matches.

## Problems

| Problem | Fix |
|---|---|
| "Repo not initialized" | `scout init .` |
| The first run in a big repo takes several seconds | It is building the cards. Later runs are fast |
| Out of date after changing sparse-checkout, `git submodule update --init`, or editing `assume-unchanged` files | `scout warm`. Git does not report these changes |
| A file is missing | It is ignored by git, or its type is not supported |
| Cards look wrong | `scout warm --force` |

Cards are a cache in `~/.scout/repos/`. Source files are never changed. `scout init` adds small git hooks that refresh cards in the background. They are optional.
