<div align="center">

# P.Y.V.O.R

### Python-shaped. Native-speed. Built in.

**The compiled language with Python's simplicity, C-class speed, and its standard library built in.**

[![Version](https://img.shields.io/badge/version-0.1.0-blue?style=flat-square)](#)
[![License](https://img.shields.io/badge/license-MIT-green?style=flat-square)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-linux%20%7C%20macOS-lightgrey?style=flat-square)](#build-from-source)
[![Examples](https://img.shields.io/badge/examples-9%20passing-brightgreen?style=flat-square)](#examples)
[![Modules](https://img.shields.io/badge/built--in%20modules-15-orange?style=flat-square)](#built-in-modules)

</div>

---

## Run it in 10 seconds

No installer, no package manager, no dependencies beyond a C/C++ compiler (the native `pyvorc` binary is built once with g++/clang++; the original Python bootstrap compiler in `pyvor.py` is retained as a reference oracle):

```bash
./pyvor run examples/hello.pv
./pyvor build examples/benchmark.pv -o benchmark -O3
```

---

## Why Pyvor?

**~94x faster than Python on recursive fib(35)** — measured on this machine (53 ms vs 4,951 ms). Pyvor compiles to a native binary, not interpreted bytecode. See [Benchmarks](#benchmarks) for the honest table, including where Pyvor still trails C.

**15 built-in modules, zero packages** — math, random, time, os, files, JSON, base64, text, sort, search, bits, hashing, logging, http, net (sockets). `import math` and you are done; nothing to `pip install`.

**17 keywords** — learn the whole core language in an afternoon. Types are inferred statically, so most programs need no annotations at all.

**Made by AI, for AI and humans** — one small grammar, precise `file:line` errors (also as `--json`), and a ready-made agent skill ([`SKILL.md`](SKILL.md)) that coding agents read before writing Pyvor.

**A real ecosystem, still tiny** — classes, dicts, comprehensions, declared effects (`needs { io }`), user modules, a package manager (`init/add/install/remove/list`), a test runner, and native / WebAssembly / LLVM-IR backends.

---

## Benchmarks

Measured on this machine (December 2026), Pyvor `-O3` vs gcc `-O3` vs CPython, median of 7 runs (15 for the sieve), process startup included:

| Benchmark | Pyvor | C (gcc -O3) | CPython |
|---|---|---|---|
| Fibonacci(35), recursive | **53 ms** | 56 ms | 4,951 ms |
| Sum 0..10M loop | **4 ms** | 5 ms | 3,227 ms |
| Sieve of Eratosthenes to 5M | 59 ms | **40 ms** | 3,140 ms |
| Peak RAM (sieve) | 6.8 MB | 6.6 MB | — |

Pyvor matches C on fib/sum (same optimizer class). On the 5M sieve above it trails gcc C by ~1.5x (repeated `append` growth + bounds-checked indexing; `examples/benchmark.pv` now calls `reserve`). For vectorizable numeric loops, `--march=native` with clang (`CC=clang pyvor build ... --march=native` or `--target llvm --march=native`) is measurably faster — on a 50M-integer loop benchmark it cut Linux time from ~118 ms (gcc) to ~76 ms (LLVM). Always re-measure your own workload.

---

## Quick Examples

### Hello World — Python-shaped, no ceremony

```pyvor
def greet(name: str) -> str:
    return "Hello, " + name + "!"

print(greet("world"))
print(f"Pyvor runs {2 + 3} examples")
```

### No annotations needed — types are inferred

```pyvor
def fib_loop(n):
    a = 0
    b = 1
    for _ in range(n):
        t = a + b
        a = b
        b = t
    return a

print(fib_loop(50))   # 12586269025
```

### Built-in modules — imports are free

```pyvor
import math
import sort
import search

print(math.sqrt(144.0))                       # 12.0
print(math.pi > 3.14)                         # True
xs = sort.sort_ints([5, 2, 9, 1])             # [1, 2, 5, 9]
print(search.binary_ints(xs, 9))              # 3
```

### Files, JSON, base64 — in the standard library

```pyvor
import fs
import json
import base64

fs.write_text("note.txt", "stored")
print(fs.read_text("note.txt"))
print(json.encode_str_list(["a", "b"]))       # ["a", "b"]
print(base64.decode(base64.encode("Pyvor")))  # Pyvor
```

### Lists that cost like C++ vectors

```pyvor
xs: list[int] = [10, 20, 30]
xs.append(40)
print(xs)          # [10, 20, 30, 40]
print(xs[-1])      # 40
```

### Classes, dicts, comprehensions — the grown-up core

```pyvor
class Point:
    x: int
    y: int = 5
    def dist2(self) -> int:
        return self.x * self.x + self.y * self.y

p = Point(3)
print(p.dist2())                              # 34
print(p)                                      # Point(x=3, y=5)

d: dict[str, int] = {"a": 1, "b": 2}
d.set("a", 10)
print(d.get("b"), d.contains("a"), len(d))    # 2 True 2

vals = [10, 20, 30, 40, 50]
print(vals[::-1])                             # [50, 40, 30, 20, 10]
print([x * x for x in range(5) if x % 2 == 0])  # [0, 4, 16]

def needs_io() -> void needs { io }:
    print("declared")
needs_io()
```

### Projects, packages and tests

```bash
./pyvor init myapp                 # pyvor.toml + main.pv + tests/
cd myapp
./pyvor add strutil                # bundled registry package (or a path / git URL)
./pyvor list                       # strutil@0.1.0  <- strutil
./pyvor run main.pv                # import strutil works like a built-in
./pyvor test                       # PASS test_hello / 1/1 tests passed
```

Library modules contain only imports, classes and functions; entry programs
may use top-level statements freely. See [`examples/features.pv`](examples/features.pv).

For AI coding agents: read [`SKILL.md`](SKILL.md) first — write-this/write-that
table, capabilities, pitfalls, and the edit → `run`/`test` → `check` loop.

---

## Language Comparison

| Feature | Pyvor | Python | Rust | C++ |
|---|---|---|---|---|
| Python-shaped syntax | Yes | Yes | No | No |
| Compiles to a native binary | Yes | No | Yes | Yes |
| Static types, inferred | Yes | No (dynamic) | No (annotated) | No (annotated) |
| String interpolation | Yes (f-strings) | Yes (f-strings) | No | No |
| Built-in modules beyond std core | 15 | stdlib | crates | libraries |
| WebAssembly output | Yes (via C backend) | No | Yes | Yes (clang) |
| LLVM IR output | Yes (`--emit-llvm`, `--target llvm`) | No | Yes | Yes |
| Classes / dicts / comprehensions | Yes | Yes | structs/maps/iterators | classes/maps |
| User packages | Yes (`pyvor add/install`) | Yes | crates | packages |
| Declared side effects | Yes (`needs { io }`) | No | partial | No |
| Interpreter/GC in core | No | Yes | No | No |

---

## Full Feature List

- **Python-shaped syntax** — indentation, `def`, comprehensions-style loops, f-strings, `for x in xs`
- **Static type inference** — annotations optional; mismatches are compile errors with `file:line` messages
- **Unboxed primitives** — `int` is signed 64-bit, `float` is f64, `bool` is 1 byte; no boxing in the core
- **Homogeneous lists** — contiguous arrays like Rust `Vec` / C++ `vector`, not object lists (`list[bool]` = 1 byte/element); `xs.reserve(n)` preallocates capacity before bulk `append`s, and bounds checks compile to a single unsigned compare with a cold failure path
- **Owned strings** — immutable `(pointer, length)` values; literals are zero-allocation views
- **15 built-in modules** — see the table below; `import` them at the top level, no packages
- **Deterministic errors** — bounds/divide-by-zero abort with a clear runtime message; type errors never reach runtime
- **Exact integer semantics defined by Pyvor** — `/` always yields float, `//` floors, `%` takes the divisor's sign, **integer overflow is checked by default** (runtime error; `--overflow=wrap` opts out — see [SPEC.md](SPEC.md))
- **Safe containers** — lists/dicts are value types: assignment and argument passing copy them, so no aliasing/use-after-free; variables must be definitely assigned before use (compile error otherwise); build long strings with `text.builder()` instead of repeated concatenation
- **Classes** — fields with defaults, methods with `self`, readable `print(p)` → `Point(x=7, y=5)`
- **Dicts** — `dict[str, int]` hash maps: `set/get/contains/remove/keys/values`, `len`, iteration yields keys
- **Comprehensions & slicing** — `[x * x for x in xs if x % 2 == 0]`, `xs[1:4]`, `xs[::-1]`, string slices too
- **Declared effects** — `def f() -> void needs { io }:`; once declared, the compiler enforces the capabilities inside the function (`io, fs, os, random, time`)
- **User modules & packages** — `import strutil` (dotted paths and `as` aliases supported); `pyvor.toml` projects with `init/add/install/remove/list`, packages installed under `.pyvor/packages` from the bundled registry, a local path, a single `.pv` file, or a git URL
- **Test framework** — `pyvor test` runs `tests/test_*.pv` / `*_test.pv` with `assert`, `assert_eq`, `assert_ne`
- **Agent-ready diagnostics** — `pyvor check file.pv --json` emits machine-readable `{"file", "line", "error"}`
- **Native + WebAssembly + LLVM IR** — one portable C backend compiled by cc/gcc/clang (emcc/clang for WASM); `--emit-llvm FILE.ll` and `--target llvm` go through clang's LLVM emitter from the same generated C
- **Error handling** — `try:`/`except:` (optional `as e` message) catches runtime errors instead of aborting
- **Modern type features** — generic functions (`def id<T>(x: T) -> T`, monomorphized), enums with payloads + exhaustive `match`, traits with `impl Trait for Class`, trait-typed dispatch, and generic trait methods (`def convert<U>(self, x: U) -> U`, monomorphized per impl)
- **C interop** — `extern fn` declarations call C library functions directly
- **Tooling** — `pyvor fmt` formatter, all compile errors reported at once, `pyvor.lock` lockfiles, machine-readable `--json` diagnostics; see [SPEC.md](SPEC.md)

Not yet in v0.1: class inheritance, threads/async. See [Limitations & roadmap](#limitations--roadmap).

---

## Built-in Modules

Import at the top level: `import math`, then call `math.sqrt(x)`.

| Category | Modules and functions |
|---|---|
| **Math** | `math`: `sqrt sin cos tan exp log pow floor ceil abs min max pi e tau`, `sum_ints sum_floats mean_floats min_ints max_ints min_floats max_floats` |
| **Algorithms** | `sort`: `sort_ints sort_floats sort_strs sort_bools` · `search`: `binary_ints binary_floats contains_int contains_str index_of_int index_of_str` |
| **Text & data** | `text`: `repeat reverse contains starts_with ends_with count builder push build size` · `json`: `encode_str encode_int encode_float encode_bool encode_str_list` · `base64`: `encode decode` |
| **System** | `os`: `getenv setenv cwd system exit args` · `fs`: `read_text write_text exists` · `time`: `now clock sleep` |
| **Network** | `http`: `get status` (curl-backed, native only) · `net`: `listen accept read write close` (TCP sockets, native only) |
| **Tools** | `random`: `seed randint randbelow randfloat` (deterministic with `seed`) · `bits`: `band bor bxor shl shr bnot popcount` · `hash`: `fnv1a` · `log`: `info warn error` (to stderr) |

Notes: `math.min/max/abs` evaluate each argument once only if it is a plain value — pass variables, not side-effecting calls. `text.reverse` is byte-wise. `fs.read_text` aborts with a runtime error if the file cannot be opened.

---

## CLI Commands

```
pyvor run <file.pv> [-- USERARGS...]  Compile and run (args after -- go to the program)
pyvor build <file.pv> [-o OUT]         Compile to a native binary (default -O2)
pyvor build <file.pv> --emit-c FILE.c  Only emit the generated C backend
pyvor build <file.pv> --emit-llvm F.ll Emit LLVM IR (via clang -emit-llvm)
pyvor build <file.pv> --target llvm    Native binary built through LLVM IR
pyvor build <file.pv> --march=native   Tune for this CPU (pair with CC=clang / --target llvm)
pyvor build <file.pv> --overflow=wrap  Wrap on integer overflow (default: check and abort)
pyvor build <file.pv> --target wasm    WebAssembly (WASI) via emcc or clang + wasi-libc
pyvor build <file.pv> -O3              Optimization level 0-3
pyvor check <file.pv> [--json]         Parse + type-check only (JSON diagnostics)
pyvor fmt [--check] <file.pv>...       Format source in place (AST-based; comments dropped)
pyvor test [PATH...]                   Run tests/test_*.pv / *_test.pv files
pyvor repl                             Interactive REPL (blank line ends a block)
pyvor debug <file.pv> [-- USERARGS...] Breakpoint debugger (b <line>, s, c, p <var>, q)
pyvor init [NAME]                    Scaffold a project (pyvor.toml)
pyvor add <name|path|git-url>        Install a package into .pyvor/packages
pyvor install | remove <name> | list Install deps / remove / list packages
pyvor publish <pkgdir> <regdir>        Publish a package to a registry directory (fetch remotely via PYVOR_REGISTRY_URL, name@^x.y.z supported)
pyvor --help / --version               Show usage / version
```

---

## Build from Source

The reference compiler is now the native C++ implementation in `pyvor-cpp/` (Linux + Windows, no Python):

```bash
# Requirements: g++ or clang++ (C++17), plus gcc/clang to link generated C
cd pyvor-cpp && g++ -std=c++17 -O2 -o pyvorc main.cc
./pyvorc run examples/hello.pv
```

It emits byte-for-byte identical program behaviour to the Python bootstrap compiler (`pyvor.py`, kept as oracle) across the full test suite. Both translate Pyvor to portable C and invoke `cc`/`gcc`/`clang` (override with the `CC` environment variable; probed in that order). The LLVM backend (`--emit-llvm`, `--target llvm`) feeds that same generated C through `clang -emit-llvm`. Roadmap: direct LLVM emission, then self-hosting — rewriting the compiler in Pyvor itself, verified by stage1/stage2 rebuilds.

---

## The 17 Keywords

```
def  return  if  elif  else  while  for  in  break  continue  pass
and  or  not  import  class  needs
```

(`True` and `False` are boolean literals; `needs` and `as` in `import x as y` are contextual.)

---

## Examples

| File | Shows |
|---|---|
| [examples/hello.pv](examples/hello.pv) | functions, f-strings, `len` |
| [examples/fibonacci.pv](examples/fibonacci.pv) | recursion + loop, inference without annotations |
| [examples/sum_list.pv](examples/sum_list.pv) | homogeneous lists, `append`, negative indexing |
| [examples/strings.pv](examples/strings.pv) | string methods, split/join, conversions |
| [examples/control.pv](examples/control.pv) | `if/elif/else`, `while`, `continue` |
| [examples/primes.pv](examples/primes.pv) | sieve, `list[bool]`, nested loops |
| [examples/modules.pv](examples/modules.pv) | built-in modules in one program |
| [examples/benchmark.pv](examples/benchmark.pv) | 5,000,000 sieve for timing vs C |
| [examples/features.pv](examples/features.pv) | classes, dicts, comprehensions, slicing, `needs { io }`, asserts |

---

## Limitations & roadmap

- Functions cannot see top-level variables; pass values as parameters.
- Strings are reference-counted and freed; lists/dicts are freed at scope exit, on reassignment, and as discarded statement/print/nested-expression temporaries.
- Async tasks spawn threads (synchronous fallback on WASI); `scope:` blocks join tasks spawned inside them on every exit path and `race(...)` returns the first finisher, but the debugger supports breakpoints, step, print, watchpoints (`w <var>`), and backtraces (`bt`). Task boxes are freed after `await`/scope exit; don't await a task after its scope has exited. Single + generic class inheritance exist (with upcasting). `pyvor lsp` provides diagnostics, hover, and completion (name-based, no scope resolution).
- WebAssembly output needs `emcc`, or `clang` + `wasi-libc` (+ wasm32 compiler-rt builtins); verified with clang 21 + wasi-libc on Linux, run via a WASI runtime (Node's `--experimental-wasi-unstable-preview1` works). The LLVM backend needs `clang`. Test-mode `setjmp` recovery is native-only (assert failures abort under WASI).
- Dict iteration order is hash order — sort keys first if output must be deterministic.
- The `simd` module uses explicit 128-bit vector intrinsics (GCC/Clang `vector_size` → SSE/AVX/NEON) for `vadd/vmul/vadd_scalar/vmul_scalar/vdot`.
- Host a registry with `pyvor registry serve <regdir> [--port N]` after `pyvor publish`; install with `PYVOR_REGISTRY_URL` and `pyvor add name[@version]`.
- Roadmap: direct (non-C) LLVM emission and self-hosting, WASM `http`/`net`/`thread`, richer LSP/debugger, per-module incremental checking.

---

## License

MIT License — see [LICENSE](LICENSE).

<div align="center">

*Why write annotations when the compiler can infer them?*
*Why install packages when the language has them built in?*

**[Run an example](examples/hello.pv)** &bull; **[See the built-in modules](#built-in-modules)**

</div>
