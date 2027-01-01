---
name: pyvor
description: Write, test, build and ship Pyvor (.pv) code. Use when a task touches .pv files, a pyvor.toml project, packages under .pyvor/packages, the Pyvor CLI (run/build/check/test/init/add/install/remove/list), built-in modules (math, fs, json, ...), needs {} capabilities, or Pyvor compiler diagnostics.
---

# Pyvor

Python-shaped, statically typed language that compiles to native code (and
WebAssembly / LLVM IR). Bootstrap compiler: own lexer/parser/type checker in
`pyvor.py`, emitting portable C, compiled by cc/gcc/clang. Made by AI, for AI
and humans. Full spec: `README.md`.

- **Before coding:** check the built-in modules in `README.md` (15 modules) and
  the examples in `examples/` before writing a helper. Run
  `./pyvor check <file>` first when unsure — errors are precise `file:line`.
- **Inner loop:** edit → `./pyvor run file.pv` (or `./pyvor test` in a project).
- **Finish:** `./pyvor check file.pv`, run the examples/tests,
  `./pyvor build file.pv -o out -O3` for a binary.

> **v0.1.0, pre-production:** breaking changes possible. No exceptions,
> generics, or inheritance yet. Intermediate strings/lists are not freed yet.

## Write this

| Write | Not |
|---|---|
| `x: int = 5`, or unannotated `x = 5` (inferred) | Python-style dynamic retyping (`x = "hi"` after `x = 5`) |
| `def f(n): ...` with optional `: int` / `-> int` annotations | annotations on every line (inference handles most code) |
| `xs: list[int] = [1, 2]`, `d: dict[str, int] = {"a": 1}` | mixed-type lists/dicts (homogeneous only) |
| `for x in xs:`, `[x * x for x in xs if x > 0]` | index loops when direct iteration works |
| `s.strip().upper()`, `s.split(",")`, `", ".join(parts)` | manual per-char string building |
| `print(f"value={x}")` | string concatenation for formatted output |
| `7 / 2` → `3.5`, `7 // 2` → `3`, `7 % 2` → `1` | assuming `/` is integer division |
| `d.get(k)`, `d.contains(k)`, `d.set(k, v)`, `d.remove(k)` | assuming dict keys exist — `d[k]` on a missing key aborts |
| `class Point:` + `def move(self, dx)` + `p = Point(3)` | structs/enums (not in v0.1) |
| `def f() -> void needs { io }:` declaring capabilities | undeclared side effects inside a `needs {}` function |
| `import math` then `math.sqrt(x)`; user pkgs `import strutil` | `from x import y` (not supported) |
| `assert(cond)`, `assert_eq(a, b)`, `assert_ne(a, b)` in `tests/test_*.pv` | `print` used as a test |
| `./pyvor check f.pv --json` for machine-readable errors | scraping human error text in scripts |

## Language core

- **Keywords (17):** `def return if elif else while for in break continue pass
  and or not import class` (+ contextual `needs`, `as`). `True`/`False`
  are literals.
- **Types:** `int` (i64, unboxed), `float` (f64), `bool` (1 byte),
  `str` (pointer+length, immutable), `list[T]`, `dict[K, V]`, class names,
  `void`. Types are inferred statically; annotations are optional.
- **Functions:** top level only. Functions cannot see top-level variables —
  pass values as parameters. Recursion works.
- **Classes:** fields with optional defaults (`y: int = 5`), positional
  construction `Point(3)`, methods with `self`, `print(p)` →
  `Point(x=7, y=5)`. No inheritance in v0.1.
- **Collections:** homogeneous `list[T]` (contiguous array; `append`, `pop`,
  `insert`, `remove`, `count`, `index`, `reserve(n)` preallocation, slicing `xs[1:4]`, `xs[::-1]`);
  `dict[K, V]` hash map (`set/get/contains/remove/keys/values`, `len`).
  Iteration over a dict yields keys.
- **Comprehensions:** `[expr for x in xs if cond]`.
- **Strings:** f-strings, `+` concatenation, indexing/slicing; methods
  `strip upper lower replace split join` etc. as in `examples/strings.pv`.
- **Semantics:** `/` always float, `//` floors, `%` takes divisor's sign,
  integer overflow **aborts by default** (`--overflow=wrap` to wrap),
  negative indices count from the end.
  Division by zero and out-of-bounds access abort with a runtime message.
  Lists/dicts are value types: assignment/pass/return **copy** them, so
  mutating a copy never affects the original. Variables must be assigned on
  every path before use (compile error otherwise). Build long strings with
  `text.builder()`/`text.push()`/`text.build()`, not `s = s + c` in a loop.
- **Errors:** `try:` / `except as e:` catches runtime errors (bounds, div0,
  overflow, missing keys) and binds the message; it is catch-all.
- **Generics:** `def f<T>(x: T) -> T:` — inferred per call, monomorphized.
- **Enums:** `enum E:` with payload variants; construct `E.V(args)`, match
  with exhaustive `match`/`case E.V(bindings)` plus `_` wildcard.
- **Traits:** `trait T:` signatures + `impl T for C:` methods; trait-typed
  params/returns dispatch to the implementing class.
- **FFI:** `extern fn name(params) -> ret` (= `"csymbol"` optional) calls C
  functions (int/float/bool/void only); `abs(x)` and `flush()` are builtins.
- **Threads:** `import thread`; `thread.spawn(fn, arg?)` (fn is a top-level
  function name, 0/1 args), `thread.join(t)`, `thread.done(t)`. Class
  objects are shared; scalar/list arguments are copied into the thread.
- **Effects:** `def f() -> void needs { io }:` — once a function declares
  `needs`, the compiler enforces the listed capabilities inside it
  (`io, fs, os, random, time`). `print`, `input`, `assert*` need `io`;
  `fs.*` needs `fs`; `os.*` needs `os`; `random.*` needs `random`;
  `time.*` needs `time`.

## Built-in modules (import at top level)

`math` (sqrt/sin/cos/tan/exp/log/pow/floor/ceil/abs/min/max, `pi/e/tau`,
list sum/min/max/mean) · `sort`, `search` (sorted copies, binary search,
contains/index-of) · `text` (incl. `builder/push/build/size`), `json`,
`base64` · `os` (incl. `args()`), `fs`, `time` ·
`random` (deterministic with `seed`), `bits`, `hash` (`fnv1a`), `log` ·
`http` (`get`, `status`), `net` (`listen/accept/read/write/close`).
Exact signatures: `README.md` → Built-in Modules, and `examples/modules.pv`.
Unknown module? `./pyvor check` lists what exists.

## Projects & packages

```bash
./pyvor init myapp            # scaffold pyvor.toml, main.pv, tests/
cd myapp
./pyvor add strutil           # bundled registry / local path / git URL → .pyvor/packages
./pyvor list                  # installed packages
./pyvor install               # install [dependencies] from pyvor.toml
./pyvor remove strutil
./pyvor run main.pv
./pyvor test                  # runs tests/test_*.pv and *_test.pv
```

Library modules contain only imports, classes and functions (no top-level
statements). Entry programs may use top-level statements freely.

## CLI

```
pyvor run FILE.pv
pyvor build FILE.pv [-o OUT] [-O0..3] [--emit-c F.c] [--emit-llvm F.ll]
pyvor build FILE.pv --target native|wasm|llvm
pyvor check FILE.pv [--json]
pyvor test [PATH...]
pyvor init [NAME] | add <name|path|git-url> | install | remove <name> | list
```

Backends: native via generated C + cc (`CC` env overrides compiler);
`--emit-llvm`/`--target llvm` via clang `-emit-llvm` from the same generated
C; `--target wasm` (WASI) via emcc, or clang + wasi-libc
(`apt install wasi-libc libclang-rt-<ver>-dev-wasm32`).
Speed flags: `--march=native` targets this CPU (AVX2 etc.); combine with
`CC=clang` or `--target llvm` for vectorizable numeric loops. Default
`cc` is fine for scalar code. Preallocate with `xs.reserve(n)` before
bulk `append`s.

## Pitfalls

- Reassigning a variable to a different type is a compile error (static types).
- `math.min/max/abs` — pass plain variables, not side-effecting calls.
- Dict iteration order is insertion-independent (hash order) — sort keys first if output must be deterministic.
- `fs.read_text` on a missing file aborts at runtime.
- Every `run` recompiles through Python + cc; use `build` for repeated runs.
- `print(1, 2, 3)` prints `1 2 3` (spaces between arguments).
- Hot numeric loops: checked overflow can cost up to ~2× with gcc; use `CC=clang` and/or `--overflow=wrap` when bounds are proven.
