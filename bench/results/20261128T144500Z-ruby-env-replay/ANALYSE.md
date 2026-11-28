# Ruby: a learned file that changes ENV is kept (2026-11-28)

The open decision of level 2 for Ruby: refuse a learned file that changes the environment as it loads, or keep it and replay what it changed in each child, as the Python daemon does. Kept, from 1.2.0.

## rubocop, VPS

Debian 12, 2 vCPU, ruby 3.1.2, rubocop 1.92.1. [bench/ruby_warm.sh](../../ruby_warm.sh), 20 runs after 3 warm-ups, the daemon warm and done learning, `SPEEDRUNNER_REQUIRE_FAST=1`. `before/`: main (5520b84's daemon). `after/`: this branch. Same machine, same binary otherwise, an hour apart.

| Command | Native | Before | After |
|---|---:|---:|---:|
| `rubocop --version` | 428–446 ms | 198 ms (x2.2) | **109 ms (x4.1)** |
| `rubocop --cache false sample.rb` | 716–730 ms | 458 ms (x1.6) | **162 ms (x4.4)** |
| `rake --version` | 78–86 ms | 8.6 ms | 8.9 ms |
| `bundle --version` | 95–99 ms | 9.6 ms | 11.5 ms |
| `gem --version` | 106–108 ms | 8.5 ms | 8.3 ms |

Learned for rubocop after a lint: before, 357 files and 616 refused; after, 767 and none ([before/daemon-status.txt](before/daemon-status.txt), [after/daemon-status.txt](after/daemon-status.txt)). rake, bundle and gem change nothing: none of what they load changes the env.

Outputs, rubocop natively and served after learning, stdout, stderr, exit code, and the file `-a` corrects: `--version`, a clean file, an offending file (text, JSON and `-a`), `--show-cops Style/Documentation`, an unknown option. 7 out of 7 identical, timings in the JSON blanked.

## Why rubocop had fallen

R2 (2026-10-28) gave 141 and 191 ms with 3 files refused, among them `rubocop.rb`: it loads bundler, and `bundler.rb` copies the environment into `BUNDLER_ORIG_*` as it loads. Then 1.1.0 (brew B1) refused the files of a refused file's own directory with it, so that `openssl/digest.rb` is not preloaded without `openssl.rb`. With `rubocop.rb` refused, the whole of `rubocop/` was: 121 files refused after `--version`, 616 after a lint, each reloaded at every call. Kept, `rubocop.rb` no longer drags them.

## brew, Mac

MacBook Pro (Intel i7-9750H), macOS 26.7.3, Homebrew 7.0.11 on its portable Ruby 4.0.9. [bench/brew/served.py](../../brew/served.py), 10 runs alternated with the native ones after 2 warm-ups, medians; then [compare.sh](../../brew/compare.sh). [brew/before.txt](brew/before.txt): main. [brew/after.txt](brew/after.txt): this branch, with a cache of its own (key 3).

| Command | Native | Before | After |
|---|---:|---:|---:|
| `brew config` | 1188–1260 ms | 645 ms (x1.84) | 621 ms (x2.03) |
| `brew desc gh` | 1185–1281 ms | 618 ms (x2.07) | 581 ms (x2.04) |
| `brew deps gh` | 1205–1262 ms | 620 ms (x2.03) | 594 ms (x2.03) |
| `brew info gh` | 1237–1274 ms | 639 ms (x2.00) | 638 ms (x1.94) |
| `brew commands` | 1892–2085 ms | 1316 ms (x1.58) | 1034 ms (x1.83) |
| `brew --cache gh` | 1430–1551 ms | 1069 ms (x1.45) | 923 ms (x1.55) |
| `brew leaves` | 2056–2187 ms | 1512 ms (x1.36) | 1618 ms (x1.35) |
| `brew outdated` | 2138–2318 ms | 1713 ms (x1.25) | 1680 ms (x1.38) |
| `brew uses --installed openssl@3` | 2670–2904 ms | 2084 ms (x1.28) | 2335 ms (x1.24) |

Every file is now kept (602 learned, none refused; before, 234 and 13); the one variable a learned file sets is `PORTABLE_RUBY_SSL_CERT_FILE` (seen with a prototype that logged it). `brew commands` gains 280 ms and `--cache` 150 ms; the rest is within the noise, natives varying by 10 to 15 % from one pass to the next. What brew loses against B0's projection is not openssl. Outputs: 9 out of 9 identical, both passes. In the before pass, served.py saw `brew commands` differ once in 10 runs; compare.sh found it identical, and the after pass did not see it. Not looked into.

## What it costs

A variable that a learned file sets is there from the first line of the run, natively only from the moment that file loads. Code that reads it before then would see a difference; none of the outputs compared does. A client whose value differs on a key the file read or wrote runs natively: the same check as for level 1 (`import-time env differs`).

## Tests

- `Preload.test_learned_file_that_changes_the_env`: a fixture file sets a variable from another, changes one and deletes a third. It is learned, not refused. A served call shows the same values as natively in Ruby, through `getenv` and in a subprocess. A client with another value for any of the four keys runs natively. Restarting the daemon keeps it from the cache. On main's daemon, the test fails: the file is refused (`changes the env at load`).
- Ruby suite 103 tests, OK (3 skipped); scripts 27, OK; docs, OK. VPS.

The cache key goes from 2 to 3: a cache written before 1.2.0 refuses these files and what loads them, and is learned again.
