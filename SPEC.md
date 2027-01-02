# Pyvor Language Specification

Version 0.1.x. This document describes the language as implemented by the
bootstrap compiler in `pyvor.py`. Where the spec and the compiler disagree,
the compiler wins — please file the discrepancy.

## 1. Overview

Pyvor is a statically typed, compiled language with Python-shaped syntax.
Programs compile to native code (via generated C and cc/gcc/clang, or via
LLVM IR with `--target llvm`), WebAssembly (emcc/clang + wasi-libc), and are
intended for both humans and AI coding agents.

The reference compiler is the native C++ implementation in `pyvor-cpp/`
(single `pyvorc` binary, no Python dependency, Linux + Windows). The
original Python bootstrap compiler (`pyvor.py`) is retained as a
behavioural oracle; both must produce identical program output. The
endgame is self-hosting: rewriting the C++ compiler in Pyvor itself once
the language surface is frozen, verified by stage1/stage2 rebuilds.

## 2. Lexical structure

- Source files use the `.pv` extension, UTF-8, indentation-based blocks.
- Keywords (17): `def return if elif else while for in break continue pass
  and or not import class needs`. `needs` and `as` (in `import x as y`) are
  contextual. `True`/`False` are boolean literals.
- Comments start with `#`. Strings use single or double quotes; f-strings
  (`f"...{expr}..."`) interpolate expressions.

## 3. Types

- `int` — signed 64-bit, unboxed. `float` — IEEE-754 double. `bool`.
  `str` — immutable (pointer, length) byte string; literals are views.
- `list[T]` — homogeneous contiguous array. `dict[K, V]` — hash map.
- `Result[T, E]` — Ok/Err value (see §8).
- Class types declared with `class Name:` (fields with optional defaults,
  methods with `self`; no inheritance in 0.1.x).
- `builder` — mutable string builder from `text.builder()` (see §7).
- `void` — no value.
- Types are inferred statically. Annotations are optional; a variable's
  type is fixed by its first assignment/declaration and cannot change.

## 4. Value semantics for containers

Lists and dicts are **value types**: assignment, return, and insertion
into another container **copy** the container (shallow copy of elements;
nested containers are copied when they are themselves assigned), so two
variables never share a backing buffer through assignment.
**Function parameters are the exception**: `list`/`dict`/`builder`
parameters are passed by reference, so callee mutations (`append`, `pop`,
`set`, index assignment) are visible to the caller when the argument is a
variable or object field, Python-style. Temporary arguments are
materialized copies (mutations to them are not visible). Strings are
immutable values, reference-counted and freed deterministically
(§12). Class instances are references (shared).

Loop variables over a list/dict iterate over a snapshot copy. The snapshot
clone is elided when the compiler proves the loop body cannot mutate or
escape the iterated container (direct appends/index-assignments/method
calls, or passing it to a by-reference container parameter); observable
snapshot semantics are unchanged either way.

## 5. Definite assignment

A variable may be read only if it is assigned on **every** path reaching
the read (definite-assignment analysis at compile time). Assigning inside
one `if` branch, inside a loop body, or merely declaring `x: int` without
a value does not make a variable readable afterwards. Violations are
compile errors (`may be used before assignment`).

## 6. Arithmetic semantics

- `/` always yields `float`. `//` floors toward −∞. `%` takes the divisor's
  sign. Division/modulo by zero is a runtime error.
- Comparisons may chain: `0 <= x < 10` means `(0 <= x) and (x < 10)` (the
  middle expression is evaluated twice).
- **Integer overflow is checked by default**: `+`, `-`, `*`, unary `-`, and
  the `INT64_MIN / -1` cases abort with `integer overflow`. Opt out for a
  whole program with `--overflow=wrap` (two's-complement wrap, `-fwrapv`).
  Checked arithmetic costs performance in tight numeric loops (measured up
  to ~2× with gcc, less with clang); use `--overflow=wrap` for hot loops
  whose bounds you have proven.
- Indexing is bounds-checked; negative indices count from the end.
  Out-of-range access is a runtime error. Slicing clamps like Python.

## 7. Strings and building strings

Concatenating in a loop (`s = s + c`) copies the string every iteration
(quadratic). Use the builder for incremental construction:

```
import text
b = text.builder()
text.push(b, "chunk")     # statement form, b must be a variable
s = text.build(b)         # -> str
n = text.size(b)          # bytes so far
```

Building a 20,000-character string this way peaks at ~2 MB RSS, versus
~197 MB for naive concatenation.

## 8. Control flow and functions

- `if/elif/else`, `while`, `for x in iterable`, `break`, `continue`,
  comprehensions `[expr for x in xs if cond]`.
- Functions are top-level only and cannot read globals; pass data as
  parameters. Recursion is supported. List/dict/builder parameters are
  passed by reference (§4).
- `def f() -> void needs { io }:` declares capabilities. Once `needs` is
  declared, the compiler enforces it inside the function. Capabilities:
  `io` (print/input/assert/http/net), `fs`, `os`, `random`, `time`.
- **Error handling:** `try:` with one or more `except:` clauses
  (optionally `except Kind as e:` where Kind is `Overflow`, `DivZero`,
  `Bounds`, `Assert`, `Io`, or `Runtime`, and `e` binds the message)
  catches runtime errors (bounds, division, overflow, missing dict
  keys/files, failed asserts). Implemented with setjmp/longjmp; on the
  WASI target the body runs uncaught. Variables modified between
  `setjmp` and a caught error have the usual C caveat — do not rely on
  partially-updated locals in the handler.
- **Generic functions:** `def f<T>(x: T) -> T:` with type parameters
  inferred from arguments; the compiler monomorphizes one copy per
  distinct instantiation (including recursive instantiations).
- **Enums:** `enum Name:` with unit and payload variants, constructed as
  `Name.Variant(...)` / `Name.Unit`, matched with exhaustive
  `match`/`case` statements binding payload fields positionally, plus a
  `_` wildcard. `==`/`!=` compare tag and payload.
- **Traits:** `trait Name:` declares method signatures;
  `impl Trait for Class:` adds conforming methods to a class. A trait
  name may annotate parameters/variables/returns; values carry a class
  tag and method calls dispatch to the implementing class. Assigning a
  class that does not implement the trait is a compile error. Trait
  methods may declare type parameters (`def m<U>(self, x: U) -> U`); impls
  must repeat them, calls infer them from arguments (uninferred parameters
  default to `int`), and dispatch monomorphizes per implementing class.
  Generic methods on concrete classes work the same way.
- **Result types:** `Result[T, E]` annotations; construct with `Ok(v)` /
  `Err(e)`; test with `.is_ok()` / `.is_err()`, extract with `.ok()` /
  `.err()` / `.unwrap_or(default)`; the `?` operator (`expr?`) returns the
  Err from the enclosing Result-returning function early. `==`/`!=` compare
  tag and payload. `bool(result)` is `is_ok()`.
- **Async:** `async def f(...) -> T:` — calling an async function spawns a
  thread immediately and returns `Task[T]`; `await task` joins and yields
  the result (awaiting twice returns the cached result). `race(t1, t2, ...)`
  polls tasks and returns the first finisher's result (losers keep running
  detached unless inside a `scope:` block, which joins every task spawned
  inside it on every exit path — normal exit, `return`, `break`, and
  `continue` — via a compiler cleanup hook). Async parameters
  cannot be list/dict/builder in 0.1.x (arguments are copied into the task
  at spawn). On WASI, tasks run synchronously at spawn (no threads).
- **Inheritance:** `class Sub(Base):` — single inheritance with flattened
  fields (base fields first, constructor takes all fields positionally,
  defaults must trail across the whole chain), inherited methods callable
  on subclass values (self is cast to the defining base class), and
  same-signature method overrides. Subclass values may be assigned where
  the base type is expected (upcasting). Generic bases may be instantiated
  (`class Sub(Base[int])`), and generic subclasses may inherit with mapped
  type arguments (`class Wrap<U>(Box[U])`).
- **FFI:** `extern fn name(params) -> ret` (optionally `= "csymbol"`)
  declares a C function linked from libm/libc. Parameter/return types
  are restricted to `int`/`float`/`bool`/`void` in 0.1.x, and the C
  prototype must match those widths.

## 9. Output

`print(a, b, c)` writes the values separated by single spaces, then a
newline. Errors detected at compile time are reported as `file:line`
(process exit 1) or as JSON with `pyvor check --json`.

## 10. Modules

Built-in: `math`, `random`, `time`, `os` (incl. `os.args()` — program
arguments excluding argv[0]), `fs`, `json`, `base64`, `text` (incl.
builder), `sort`, `search`, `bits`, `hash`, `log`, `http`
(`http.get(url)`, `http.status(url)` — curl-backed, native targets only),
`net` (`listen/accept/read/write/close` — native targets only),
`simd` (`vadd`, `vmul`, `vadd_scalar`, `vmul_scalar`, `vdot`, `vsum`,
`vmin`, `vmax` on `list[float]`; auto-vectorizes with clang/`--march=native`).
User modules/packages install under `.pyvor/packages` via
`pyvor init/add/install/remove/list`; see README. Packages can be published
to a registry directory with `pyvor publish <pkgdir> <registrydir>`
(index at `<registry>/<name>/index.json`) and fetched over HTTP when
`PYVOR_REGISTRY_URL` is set: `pyvor add name`, `name@x.y.z` (exact), or
`name@^x.y.z` (caret: highest version with the same major, with the usual
0.x rules) selects from the registry index.

## 11. CLI

`run`, `build` (`-O0..3`, `--march=native`, `--overflow=check|wrap`,
`--emit-c`, `--emit-llvm`, `--target native|wasm|llvm`), `check [--json]`
(reports all collected type errors at once), `test`,
`init`, `add`, `install`, `remove`, `list`, `publish`, `fmt [--check] FILE...`
(AST-based formatter; comments are dropped). Package installs record `name version source`
entries in `pyvor.lock`, `lsp` (diagnostics language server over stdio). `CC` env
var selects the C compiler (otherwise
`cc`, `gcc`, `clang` are probed in order). `pyvor run FILE.pv -- USERARGS...`
forwards everything after `--` to the program (see also `os.args()` in built
binaries). `pyvor repl` is an interactive REPL: history is recompiled per
entry, bare expressions auto-print, a blank line ends a block.
`pyvor debug FILE.pv` runs a source debugger (commands: `c`, `s`,
`b <line>`, `p <var>`, `w <var>`, `bt`, `q`). `pyvor publish <pkgdir> <regdir>`
writes a registry and `pyvor registry serve <regdir> [--port N]` hosts it
over HTTP for `PYVOR_REGISTRY_URL` installs.

## 12. Limitations (0.1.x)

Typed errors use `Result[T, E]`
(§8); `try/except` remains catch-all with optional error kind filters
(`Overflow`, `DivZero`, `Bounds`, `Assert`, `Io`, `Runtime`).
Threads exist via the `thread` module (`spawn` by function name with 0/1
arguments, `join`, `done`; class-object arguments are shared, scalar/list
arguments are copied). The LSP (`pyvor lsp`) provides diagnostics, hover, and completion
(name-based: builtin/user definitions, module members after `.`, generic
methods otherwise; no scope resolution or signature help); the debugger
supports breakpoints, step, print, watchpoints (`w <var>`), and a call
backtrace (`bt`) — no conditional breakpoints or source navigation. `fmt` is AST-based but drops comments. Builds
cache generated C and the compiled binary by source hash: unchanged programs
skip type-checking, code generation, and C compilation (parsing still runs to
resolve imports), but there is no per-module incremental re-checking.
Strings are reference-counted and freed (including
temporaries at assignment, return, print, and loop-variable rebinding);
lists/dicts are freed at scope exit and on reassignment, and discarded
statement, print-argument, and nested-expression container temporaries are
freed.
HTTP/net/thread modules are native-only. Task boxes are reference-counted
(first fields `done/refs/scoped`) and freed when the last reference drops:
after `await` of a fresh spawn, for a discarded spawn statement (joined,
then freed), and at `scope:` exit. A task handle retained past its scope
without having been awaited inside keeps its box (and vice versa:
awaiting it after the scope is unsupported); `race()` loser boxes are
retained until process exit. Joined thread slots are reused (up to 512
concurrent threads), and a task spawn that cannot get a thread runs
synchronously instead. The C++ compiler is not yet
self-hosted (see §1).

## 13. Versioning policy

Pyvor is pre-1.0: **no stability guarantee**. Minor version bumps may
change syntax or semantics (each change is listed in the README changelog
when adopted). Once 1.0 ships, breaking changes will require a major
version bump. Programs pinned to a version should record it in
`pyvor.toml`.
