#!/usr/bin/env python3
"""Pyvor compiler (bootstrap v0.1).

Pyvor is its own language: own lexer, parser, static type inference and
semantics.  This bootstrap compiler (written in Python, to be rewritten in
Pyvor itself later) translates Pyvor to portable C, which is then compiled
to native machine code with cc/gcc/clang at -O2/-O3.  The same generated C
can be taken to WebAssembly with emcc/clang when those tools are present.

Design goals (see README.md):
  * Python-shaped syntax, functions and indentation.
  * Static type inference: no annotations required in most code.
  * Unboxed int (i64) / float (f64) / bool (1 byte), owned strings as
    (pointer, length) views, homogeneous dynamic lists as contiguous vecs.
  * No interpreter, no boxing, no GC or runtime type lookup in the core.
  * Deterministic, structured errors for humans and AI agents.
"""

import copy as _copy
import hashlib
import json as _json
import os
import re
import shutil
import subprocess
import sys
import tempfile

VERSION = "0.1.0"


class PvError(Exception):
    def __init__(self, msg, line=0):
        super().__init__(msg)
        self.msg = msg
        self.line = line


# --------------------------------------------------------------------------
# Lexer
# --------------------------------------------------------------------------

class Tok:
    __slots__ = ("type", "val", "line")

    def __init__(self, type_, val, line):
        self.type = type_
        self.val = val
        self.line = line

    def __repr__(self):
        return f"<{self.type} {self.val!r} @{self.line}>"


_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NUM_RE = re.compile(r"\d[\d_]*(\.\d[\d_]*)?([eE][+-]?\d+)?")
_OPS = [
    "//=", "==", "!=", "<=", ">=", "//", "+=", "-=", "*=", "/=", "%=", "->",
    "+", "-", "*", "/", "%", "<", ">", "=", "(", ")", "[", "]", ",", ":", ".", "{", "}", "?",
]
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", "'": "'", '"': '"'}


def _scan_string(line_text, i, lineno):
    """Scan a string starting at i. Returns ((is_fstring, text), next_i)."""
    is_f = False
    if line_text[i] in "fF" and i + 1 < len(line_text) and line_text[i + 1] in "\"'":
        is_f = True
        i += 1
    quote = line_text[i]
    i += 1
    out = []
    while i < len(line_text):
        c = line_text[i]
        if c == "\\" and i + 1 < len(line_text):
            nxt = line_text[i + 1]
            out.append(_ESCAPES.get(nxt, nxt))
            i += 2
        elif c == quote:
            return (is_f, "".join(out)), i + 1
        else:
            out.append(c)
            i += 1
    raise PvError("unterminated string literal", lineno)


def lex(src):
    toks = []
    stack = [0]
    depth = 0          # bracket nesting: >0 suppresses NEWLINE/indent (continuation)
    lines = src.splitlines()
    for lineno, raw in enumerate(lines, 1):
        line = raw.expandtabs(4)
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if depth == 0:
            indent = len(line) - len(line.lstrip(" "))
            if indent > stack[-1]:
                stack.append(indent)
                toks.append(Tok("INDENT", "INDENT", lineno))
            elif indent < stack[-1]:
                while stack and indent < stack[-1]:
                    stack.pop()
                    toks.append(Tok("DEDENT", "DEDENT", lineno))
                if not stack or indent != stack[-1]:
                    raise PvError("inconsistent indentation (unindent does not match any outer level)", lineno)
        i = 0
        line_toks = 0
        while i < len(line):
            c = line[i]
            if c == " ":
                i += 1
                continue
            if c == "#":
                break
            if c in "\"'" or (c in "fF" and i + 1 < len(line) and line[i + 1] in "\"'"):
                val, i = _scan_string(line, i, lineno)
                toks.append(Tok("STRING", val, lineno))
                line_toks += 1
                continue
            m = _NAME_RE.match(line, i)
            if m:
                toks.append(Tok("NAME", m.group(0), lineno))
                i = m.end()
                line_toks += 1
                continue
            if c.isdigit():
                m = _NUM_RE.match(line, i)
                text = m.group(0).replace("_", "")
                if "." in text or "e" in text or "E" in text:
                    toks.append(Tok("FLOAT", float(text), lineno))
                else:
                    toks.append(Tok("INT", int(text), lineno))
                i = m.end()
                line_toks += 1
                continue
            matched = None
            for op in _OPS:
                if line.startswith(op, i):
                    matched = op
                    break
            if matched:
                toks.append(Tok("OP", matched, lineno))
                if matched in ("(", "[", "{"):
                    depth += 1
                elif matched in (")", "]", "}"):
                    depth -= 1
                i += len(matched)
                line_toks += 1
                continue
            raise PvError(f"unexpected character {c!r}", lineno)
        if line_toks and depth <= 0:
            toks.append(Tok("NEWLINE", "\n", lineno))
    while len(stack) > 1:
        stack.pop()
        toks.append(Tok("DEDENT", "DEDENT", len(lines) or 1))
    toks.append(Tok("EOF", "", len(lines) or 1))
    return toks


# --------------------------------------------------------------------------
# Parser (recursive descent). AST nodes are dicts with 'k' (kind) + 'line'.
# --------------------------------------------------------------------------

def nd(kind, line, **kw):
    d = {"k": kind, "line": line}
    d.update(kw)
    return d


class Parser:
    def __init__(self, toks):
        self.toks = toks
        self.pos = 0

    def peek(self, off=0):
        i = min(self.pos + off, len(self.toks) - 1)
        return self.toks[i]

    def at(self, val):
        return self.peek().val == val

    def at_name(self, val):
        t = self.peek()
        return t.type == "NAME" and t.val == val

    def advance(self):
        t = self.peek()
        if self.pos < len(self.toks) - 1:
            self.pos += 1
        return t

    def accept(self, val):
        if self.at(val):
            self.advance()
            return True
        return False

    def accept_name(self, val):
        if self.at_name(val):
            self.advance()
            return True
        return False

    def expect(self, val):
        if not self.at(val):
            t = self.peek()
            raise PvError(f"expected '{val}' but found '{t.val}'", t.line)
        return self.advance()

    def expect_name(self, what="a name"):
        t = self.peek()
        if t.type != "NAME":
            raise PvError(f"expected {what} but found '{t.val}'", t.line)
        return self.advance()

    def expect_newline(self):
        if self.accept("\n"):
            return
        t = self.peek()
        if t.type in ("EOF", "DEDENT"):
            return
        raise PvError(f"expected end of line but found '{t.val}'", t.line)

    # -- program / statements ------------------------------------------------

    def parse_program(self):
        stmts = []
        while self.peek().type != "EOF":
            if self.accept("\n"):
                continue
            stmts.append(self.parse_stmt(top=True))
        return stmts

    def parse_type(self):
        t = self.expect_name("a type name")
        name = t.val
        if name == "list":
            self.expect("[")
            inner = self.parse_type()
            self.expect("]")
            return ("list", inner)
        if name == "dict":
            self.expect("[")
            kt = self.parse_type()
            self.expect(",")
            vt = self.parse_type()
            self.expect("]")
            return ("dict", kt, vt)
        if name == "Result":
            self.expect("[")
            okt = self.parse_type()
            self.expect(",")
            errt = self.parse_type()
            self.expect("]")
            return ("result", okt, errt)
        if name == "Task":
            self.expect("[")
            inner = self.parse_type()
            self.expect("]")
            return ("task", inner)
        if name in ("int", "float", "bool", "str", "void") and not self.at("."):
            return (name,)
        parts = [name]
        while self.accept("."):
            parts.append(self.expect_name("a type name after '.'").val)
        if self.at("["):
            self.advance()
            targs = []
            while True:
                targs.append(self.parse_type())
                if not self.accept(","):
                    break
            self.expect("]")
            return ("generic", parts, targs)
        if len(parts) == 1:
            return ("class", parts[0])
        return ("qclass", parts)

    def parse_suite(self):
        if self.accept("\n"):
            if self.peek().type != "INDENT":
                raise PvError("expected an indented block", self.peek().line)
            self.advance()
            body = []
            while self.peek().type not in ("DEDENT", "EOF"):
                if self.accept("\n"):
                    continue
                body.append(self.parse_stmt(top=False))
            if self.peek().type == "DEDENT":
                self.advance()
            return body
        return [self.parse_simple_stmt()]

    def parse_stmt(self, top):
        t = self.peek()
        if self.at_name("async"):
            if not top:
                raise PvError("async functions must be defined at the top level", t.line)
            self.advance()
            if not self.at_name("def"):
                raise PvError("expected 'def' after 'async'", t.line)
            fd = self.parse_funcdef()
            fd["async"] = True
            return fd
        if self.at_name("scope"):
            self.advance()
            self.expect(":")
            body = self.parse_suite()
            return nd("scope", t.line, body=body)
        if self.at_name("def"):
            if not top:
                raise PvError("Pyvor v0.1: functions must be defined at the top level", t.line)
            return self.parse_funcdef()
        if self.at_name("trait"):
            if not top:
                raise PvError("traits must be defined at the top level", t.line)
            return self.parse_traitdef()
        if self.at_name("impl"):
            if not top:
                raise PvError("impl blocks must be at the top level", t.line)
            return self.parse_impldef()
        if self.at_name("enum"):
            if not top:
                raise PvError("enums must be defined at the top level", t.line)
            return self.parse_enumdef()
        if self.at_name("extern"):
            if not top:
                raise PvError("extern declarations must be at the top level", t.line)
            return self.parse_externdef()
        if self.at_name("class"):
            if not top:
                raise PvError("Pyvor v0.1: classes must be defined at the top level", t.line)
            return self.parse_classdef()
        if self.at_name("import"):
            if not top:
                raise PvError("Pyvor v0.1: imports must be at the top level", t.line)
            self.advance()
            parts = [self.expect_name("a module name after 'import'").val]
            while self.accept("."):
                parts.append(self.expect_name("a module name after '.'").val)
            alias = None
            if self.accept_name("as"):
                alias = self.expect_name("an import alias after 'as'").val
            self.expect_newline()
            return nd("import", t.line, name=".".join(parts), alias=alias)
        if self.at_name("try"):
            return self.parse_try()
        if self.at_name("match"):
            return self.parse_match()
        if self.at_name("if"):
            return self.parse_if()
        if self.at_name("while"):
            self.advance()
            cond = self.parse_expr()
            self.expect(":")
            body = self.parse_suite()
            return nd("while", t.line, cond=cond, body=body)
        if self.at_name("for"):
            self.advance()
            var = self.expect_name("a loop variable")
            if not self.accept_name("in"):
                raise PvError("expected 'in' in for statement", self.peek().line)
            it = self.parse_expr()
            self.expect(":")
            body = self.parse_suite()
            return nd("for", t.line, var=var.val, varline=var.line, it=it, body=body)
        return self.parse_simple_stmt()

    def parse_try(self):
        t = self.advance()  # 'try'
        self.expect(":")
        body = self.parse_suite()
        handlers = []
        while self.at_name("except"):
            et = self.advance()
            var = None
            kind = None
            if self.accept_name("as"):
                var = self.expect_name("an exception variable name after 'as'").val
            elif self.peek().type == "NAME":
                kind = self.advance().val
                if self.accept_name("as"):
                    var = self.expect_name("an exception variable name after 'as'").val
            self.expect(":")
            handlers.append((kind, var, self.parse_suite(), et.line))
        if not handlers:
            raise PvError("try must have at least one except clause", t.line)
        return nd("try", t.line, body=body, handlers=handlers)

    def parse_enumdef(self):
        t = self.advance()  # 'enum'
        name = self.expect_name("an enum name")
        self.expect(":")
        if not self.accept("\n"):
            raise PvError("enum body must be an indented block", self.peek().line)
        if self.peek().type != "INDENT":
            raise PvError("expected an indented enum body", self.peek().line)
        self.advance()
        variants = []
        while self.peek().type not in ("DEDENT", "EOF"):
            if self.accept("\n"):
                continue
            vtok = self.expect_name("a variant name")
            fields = []
            if self.accept(":"):
                if not self.accept("\n"):
                    raise PvError("enum variant payload must be an indented block", self.peek().line)
                if self.peek().type != "INDENT":
                    raise PvError("expected an indented payload block", self.peek().line)
                self.advance()
                while self.peek().type not in ("DEDENT", "EOF"):
                    if self.accept("\n"):
                        continue
                    item = self.parse_simple_stmt()
                    if item["k"] != "annassign" or item["expr"] is not None:
                        raise PvError("enum payload fields are declarations (name: type)", item["line"])
                    fields.append((item["name"], item["ann"], item["line"]))
                if self.peek().type == "DEDENT":
                    self.advance()
            else:
                if self.peek().type == "NEWLINE":
                    self.advance()
            variants.append((vtok.val, fields, vtok.line))
        if self.peek().type == "DEDENT":
            self.advance()
        return nd("enumdef", t.line, name=name.val, nameline=name.line, variants=variants)

    def _parse_sig_params(self):
        self.expect("(")
        params = []
        if not self.at(")"):
            while True:
                p = self.expect_name("a parameter name")
                ann = None
                if self.accept(":"):
                    ann = self.parse_type()
                params.append((p.val, ann, p.line))
                if not self.accept(","):
                    break
        self.expect(")")
        return params

    def parse_traitdef(self):
        t = self.advance()  # 'trait'
        name = self.expect_name("a trait name")
        self.expect(":")
        if not self.accept("\n"):
            raise PvError("trait body must be an indented block", self.peek().line)
        if self.peek().type != "INDENT":
            raise PvError("expected an indented trait body", self.peek().line)
        self.advance()
        methods = []
        while self.peek().type not in ("DEDENT", "EOF"):
            if self.accept("\n"):
                continue
            if not self.accept_name("def"):
                raise PvError("trait body may only contain method signatures", self.peek().line)
            mname = self.expect_name("a method name")
            mtparams = []
            if self.accept("<"):
                while True:
                    mtparams.append(self.expect_name("a type parameter name").val)
                    if not self.accept(","):
                        break
                self.expect(">")
            params = self._parse_sig_params()
            retann = None
            if self.accept("->"):
                retann = self.parse_type()
            self.expect_newline()
            methods.append(nd("traitsig", mname.line, name=mname.val, nameline=mname.line,
                               params=params, retann=retann, tparams=mtparams))
        if self.peek().type == "DEDENT":
            self.advance()
        return nd("traitdef", t.line, name=name.val, nameline=name.line, methods=methods)

    def parse_impldef(self):
        t = self.advance()  # 'impl'
        trait_parts = [self.expect_name("a trait name").val]
        while self.accept("."):
            trait_parts.append(self.expect_name("a trait name after '.'").val)
        if not self.accept_name("for"):
            raise PvError("expected 'for' in impl declaration", self.peek().line)
        class_parts = [self.expect_name("a class name").val]
        while self.accept("."):
            class_parts.append(self.expect_name("a class name after '.'").val)
        self.expect(":")
        if not self.accept("\n"):
            raise PvError("impl body must be an indented block", self.peek().line)
        if self.peek().type != "INDENT":
            raise PvError("expected an indented impl body", self.peek().line)
        self.advance()
        body = []
        while self.peek().type not in ("DEDENT", "EOF"):
            if self.accept("\n"):
                continue
            if not self.at_name("def"):
                raise PvError("impl body may only contain methods", self.peek().line)
            body.append(self.parse_funcdef())
        if self.peek().type == "DEDENT":
            self.advance()
        return nd("impldef", t.line, trait=".".join(trait_parts), cls=".".join(class_parts), body=body)

    def parse_pattern(self):
        if self.accept_name("_"):
            return ("wild", None, [])
        parts = [self.expect_name("a pattern").val]
        while self.accept("."):
            parts.append(self.expect_name("a variant name after '.'").val)
        bindings = []
        if self.accept("("):
            if not self.at(")"):
                while True:
                    bindings.append(self.expect_name("a binding name").val)
                    if not self.accept(","):
                        break
            self.expect(")")
        return ("variant", parts, bindings)

    def parse_match(self):
        t = self.advance()  # 'match'
        expr = self.parse_expr()
        self.expect(":")
        if not self.accept("\n"):
            raise PvError("match body must be an indented block", self.peek().line)
        if self.peek().type != "INDENT":
            raise PvError("expected an indented match body", self.peek().line)
        self.advance()
        cases = []
        while self.peek().type not in ("DEDENT", "EOF"):
            if self.accept("\n"):
                continue
            if not self.accept_name("case"):
                raise PvError("expected 'case' in match body", self.peek().line)
            pat = self.parse_pattern()
            self.expect(":")
            body = self.parse_suite()
            cases.append((pat, body))
        if self.peek().type == "DEDENT":
            self.advance()
        return nd("match", t.line, expr=expr, cases=cases)

    def parse_if(self):
        t = self.advance()  # 'if'
        cases = []
        cond = self.parse_expr()
        self.expect(":")
        cases.append((cond, self.parse_suite()))
        orelse = None
        while self.at_name("elif"):
            self.advance()
            c = self.parse_expr()
            self.expect(":")
            cases.append((c, self.parse_suite()))
        if self.accept_name("else"):
            self.expect(":")
            orelse = self.parse_suite()
        return nd("if", t.line, cases=cases, orelse=orelse)

    def parse_funcdef(self):
        t = self.advance()  # 'def'
        name = self.expect_name("a function name")
        tparams = []
        if self.accept("<"):
            while True:
                tparams.append(self.expect_name("a type parameter name").val)
                if not self.accept(","):
                    break
            self.expect(">")
        self.expect("(")
        params = []
        if not self.at(")"):
            while True:
                p = self.expect_name("a parameter name")
                ann = None
                if self.accept(":"):
                    ann = self.parse_type()
                params.append((p.val, ann, p.line))
                if not self.accept(","):
                    break
        self.expect(")")
        retann = None
        if self.accept("->"):
            retann = self.parse_type()
        needs = []
        if self.accept_name("needs"):
            self.expect("{")
            if not self.at("}"):
                while True:
                    needs.append(self.expect_name("a capability name (io, fs, os, random, time)").val)
                    if not self.accept(","):
                        break
            self.expect("}")
        self.expect(":")
        body = self.parse_suite()
        return nd("funcdef", t.line, name=name.val, nameline=name.line,
                  params=params, retann=retann, needs=needs, body=body, tparams=tparams)

    def parse_externdef(self):
        t = self.advance()  # 'extern'
        if not self.accept_name("fn"):
            raise PvError("expected 'fn' after 'extern'", self.peek().line)
        name = self.expect_name("a function name")
        self.expect("(")
        params = []
        if not self.at(")"):
            while True:
                p = self.expect_name("a parameter name")
                ann = None
                if self.accept(":"):
                    ann = self.parse_type()
                params.append((p.val, ann, p.line))
                if not self.accept(","):
                    break
        self.expect(")")
        retann = None
        if self.accept("->"):
            retann = self.parse_type()
        symbol = name.val
        if self.accept("="):
            tok = self.peek()
            if tok.type != "STRING":
                raise PvError("expected a C symbol string after '=' in extern declaration", tok.line)
            self.advance()
            symbol = tok.val[1]
        self.expect_newline()
        return nd("externdef", t.line, name=name.val, nameline=name.line,
                  params=params, retann=retann, symbol=symbol)

    def parse_classdef(self):
        t = self.advance()  # 'class'
        name = self.expect_name("a class name")
        tparams = []
        if self.accept("<"):
            while True:
                tparams.append(self.expect_name("a type parameter name").val)
                if not self.accept(","):
                    break
            self.expect(">")
        base = None
        base_targs = []
        if self.accept("("):
            parts = [self.expect_name("a base class name").val]
            while self.accept("."):
                parts.append(self.expect_name("a base class name after '.'").val)
            if self.accept("["):
                while True:
                    base_targs.append(self.parse_type())
                    if not self.accept(","):
                        break
                self.expect("]")
            self.expect(")")
            base = parts
        self.expect(":")
        if not self.accept("\n"):
            raise PvError("class body must be an indented block", self.peek().line)
        if self.peek().type != "INDENT":
            raise PvError("expected an indented class body", self.peek().line)
        self.advance()
        body = []
        while self.peek().type not in ("DEDENT", "EOF"):
            if self.accept("\n"):
                continue
            if self.at_name("def"):
                body.append(self.parse_funcdef())
            else:
                item = self.parse_simple_stmt()
                if item["k"] != "annassign":
                    raise PvError("class body may only contain field declarations (name: type [= value]) and methods", item["line"])
                body.append(item)
        if self.peek().type == "DEDENT":
            self.advance()
        return nd("classdef", t.line, name=name.val, nameline=name.line, body=body, tparams=tparams, base=base, base_targs=base_targs)

    def parse_simple_stmt(self):
        t = self.peek()
        if self.at_name("return"):
            self.advance()
            if self.at("\n") or self.peek().type in ("EOF", "DEDENT"):
                self.accept("\n")
                return nd("return", t.line, expr=None)
            e = self.parse_expr()
            self.expect_newline()
            return nd("return", t.line, expr=e)
        if self.at_name("break"):
            self.advance()
            self.expect_newline()
            return nd("break", t.line)
        if self.at_name("continue"):
            self.advance()
            self.expect_newline()
            return nd("continue", t.line)
        if self.at_name("pass"):
            self.advance()
            self.expect_newline()
            return nd("pass", t.line)
        # Annotated assignment/declaration:  name: type [= expr]
        if t.type == "NAME" and self.peek(1).val == ":" and t.val not in (
                "if", "while", "for", "def", "return", "elif", "else", "in", "and", "or", "not"):
            name_tok = self.advance()
            self.advance()  # ':'
            ann = self.parse_type()
            expr = None
            if self.accept("="):
                expr = self.parse_expr()
            self.expect_newline()
            return nd("annassign", t.line, name=name_tok.val, ann=ann, expr=expr)
        e = self.parse_expr()
        if self.at("=") or self.peek().val in ("+=", "-=", "*=", "/=", "%=", "//="):
            op_tok = self.advance()
            val = self.parse_expr()
            self.expect_newline()
            if op_tok.val == "=":
                if e["k"] == "name":
                    return nd("assign", t.line, name=e["id"], expr=val)
                if e["k"] == "index":
                    return nd("indexassign", t.line, obj=e["obj"], idx=e["idx"], expr=val)
                if e["k"] == "attr":
                    return nd("attrassign", t.line, obj=e["obj"], name=e["name"], expr=val)
                raise PvError("invalid assignment target", t.line)
            if e["k"] == "name":
                return nd("augassign", t.line, name=e["id"], op=op_tok.val[:-1], expr=val)
            if e["k"] in ("attr", "index"):
                return nd("augassign", t.line, target=e, op=op_tok.val[:-1], expr=val)
            raise PvError("augmented assignment target must be a variable, attribute or index", t.line)
        self.expect_newline()
        return nd("exprstmt", t.line, expr=e)

    # -- expressions ---------------------------------------------------------

    def parse_expr(self):
        return self.parse_or()

    def parse_or(self):
        left = self.parse_and()
        while self.at_name("or"):
            t = self.advance()
            right = self.parse_and()
            left = nd("binop", t.line, op="or", l=left, r=right)
        return left

    def parse_and(self):
        left = self.parse_not()
        while self.at_name("and"):
            t = self.advance()
            right = self.parse_not()
            left = nd("binop", t.line, op="and", l=left, r=right)
        return left

    def parse_not(self):
        if self.at_name("not"):
            t = self.advance()
            operand = self.parse_not()
            return nd("unary", t.line, op="not", e=operand)
        return self.parse_comparison()

    def parse_comparison(self):
        import copy as _copy
        left = self.parse_add()
        result = None
        prev = left
        while self.peek().val in ("==", "!=", "<", "<=", ">", ">="):
            t = self.advance()
            right = self.parse_add()
            node = nd("binop", t.line, op=t.val, l=prev, r=right)
            result = node if result is None else nd("binop", t.line, op="and", l=result, r=node)
            prev = _copy.deepcopy(right)
        return result if result is not None else left

    def parse_add(self):
        left = self.parse_mul()
        while self.at("+") or self.at("-"):
            t = self.advance()
            right = self.parse_mul()
            left = nd("binop", t.line, op=t.val, l=left, r=right)
        return left

    def parse_mul(self):
        left = self.parse_unary()
        while self.peek().val in ("*", "/", "//", "%"):
            t = self.advance()
            right = self.parse_unary()
            left = nd("binop", t.line, op=t.val, l=left, r=right)
        return left

    def parse_unary(self):
        if self.at_name("await"):
            t = self.advance()
            return nd("await", t.line, e=self.parse_unary())
        if self.at("-"):
            t = self.advance()
            return nd("unary", t.line, op="-", e=self.parse_unary())
        if self.at("+"):
            self.advance()
            return self.parse_unary()
        return self.parse_postfix()

    def parse_postfix(self):
        e = self.parse_atom()
        while True:
            t = self.peek()
            if self.at("("):
                args = self.parse_args()
                e = nd("call", t.line, fn=e, args=args)
            elif self.at("["):
                self.advance()
                if self.at(":"):
                    start = None
                else:
                    start = self.parse_expr()
                if self.accept(":"):
                    stop = None
                    if not self.at(":") and not self.at("]"):
                        stop = self.parse_expr()
                    step = None
                    if self.accept(":") and not self.at("]"):
                        step = self.parse_expr()
                    self.expect("]")
                    e = nd("slice", t.line, obj=e, start=start, stop=stop, step=step)
                else:
                    self.expect("]")
                    e = nd("index", t.line, obj=e, idx=start)
            elif self.at("."):
                self.advance()
                meth = self.expect_name("a method name after '.'")
                if self.at("("):
                    args = self.parse_args()
                    e = nd("method", t.line, obj=e, name=meth.val, args=args)
                else:
                    e = nd("attr", t.line, obj=e, name=meth.val)
            elif self.at("?"):
                qt = self.advance()
                e = nd("tryop", qt.line, e=e)
            else:
                break
        return e

    def parse_args(self):
        self.expect("(")
        args = []
        if not self.at(")"):
            while True:
                args.append(self.parse_expr())
                if not self.accept(","):
                    break
        self.expect(")")
        return args

    def parse_atom(self):
        t = self.peek()
        if t.type == "INT":
            self.advance()
            return nd("int", t.line, val=t.val)
        if t.type == "FLOAT":
            self.advance()
            return nd("float", t.line, val=t.val)
        if t.type == "STRING":
            self.advance()
            is_f, text = t.val
            if not is_f:
                return nd("str", t.line, val=text)
            parts = []
            pos = 0
            for m in re.finditer(r"\{([^{}]*)\}", text):
                if m.start() > pos:
                    parts.append(text[pos:m.start()])
                parts.append(self._parse_fragment(m.group(1), t.line))
                pos = m.end()
            if pos < len(text):
                parts.append(text[pos:])
            return nd("fstr", t.line, parts=parts)
        if t.type == "NAME":
            if t.val == "True":
                self.advance()
                return nd("bool", t.line, val=True)
            if t.val == "False":
                self.advance()
                return nd("bool", t.line, val=False)
            if t.val == "None":
                raise PvError("None is not part of Pyvor v0.1; use a typed value instead", t.line)
            self.advance()
            return nd("name", t.line, id=t.val)
        if self.accept("("):
            e = self.parse_expr()
            self.expect(")")
            return e
        if self.at("{"):
            ht = self.advance()
            pairs = []
            if not self.at("}"):
                while True:
                    kk = self.parse_expr()
                    self.expect(":")
                    vv = self.parse_expr()
                    pairs.append((kk, vv))
                    if not self.accept(","):
                        break
                    if self.at("}"):
                        break
            self.expect("}")
            return nd("dictlit", ht.line, pairs=pairs)
        if self.accept("["):
            if self.accept("]"):
                return nd("list", t.line, elems=[])
            first = self.parse_expr()
            if self.accept_name("for"):
                var = self.expect_name("a comprehension variable")
                if not self.accept_name("in"):
                    raise PvError("expected 'in' in comprehension", self.peek().line)
                it = self.parse_expr()
                cond = None
                if self.accept_name("if"):
                    cond = self.parse_expr()
                self.expect("]")
                return nd("compr", t.line, expr=first, var=var.val, varline=var.line, it=it, cond=cond)
            elems = [first]
            while self.accept(","):
                if self.at("]"):
                    break
                elems.append(self.parse_expr())
            self.expect("]")
            return nd("list", t.line, elems=elems)
        raise PvError(f"expected an expression but found '{t.val}'", t.line)

    def _parse_fragment(self, text, line):
        sub = Parser(lex(text + "\n"))
        e = sub.parse_expr()
        return e


def parse_source(src):
    return Parser(lex(src)).parse_program()


# --------------------------------------------------------------------------
# Types: simple unification-based inference (Hindley-Milner-lite).
# --------------------------------------------------------------------------

def san_name(s):
    return re.sub(r"[^0-9A-Za-z_]", "_", s)


class Ty:
    __slots__ = ("kind", "elem", "val", "cls", "link")

    def __init__(self, kind, elem=None, val=None, cls=None):
        self.kind = kind      # int|float|bool|str|list|dict|class|void|var|range
        self.elem = elem      # list element / dict key
        self.val = val        # dict value
        self.cls = cls        # qualified class name for kind == class
        self.link = None      # for var


def T(kind, elem=None, val=None, cls=None):
    return Ty(kind, elem, val, cls)


def deref(t):
    while t.kind == "var" and t.link is not None:
        t = t.link
    return t


def copy_ty(t):
    d = deref(t)
    if d.kind == "var":
        return T("var")
    if d.kind == "list":
        return T("list", copy_ty(d.elem))
    if d.kind == "dict":
        return T("dict", copy_ty(d.elem), copy_ty(d.val))
    if d.kind == "class":
        return T("class", cls=d.cls)
    if d.kind == "enum":
        return T("enum", cls=d.cls)
    if d.kind == "trait":
        return T("trait", cls=d.cls)
    if d.kind == "tparam":
        return T("tparam", cls=d.cls)
    return T(d.kind)


def show_ty(t):
    d = deref(t)
    if d.kind == "var":
        return "unknown"
    if d.kind == "list":
        return f"list[{show_ty(d.elem)}]"
    if d.kind == "dict":
        return f"dict[{show_ty(d.elem)}, {show_ty(d.val)}]"
    if d.kind == "result":
        return f"Result[{show_ty(d.elem)}, {show_ty(d.val)}]"
    if d.kind == "class":
        return d.cls.split(".")[-1].split("$")[0] if d.cls else "class"
    if d.kind == "enum":
        return d.cls.split(".")[-1].split("$")[0] if d.cls else "enum"
    if d.kind == "trait":
        return d.cls.split(".")[-1].split("$")[0] if d.cls else "trait"
    if d.kind == "task":
        return f"Task[{show_ty(d.elem)}]"
    return d.kind


def resolve_ty(t, fallback="int"):
    d = deref(t)
    if d.kind == "var":
        return T(fallback)
    if d.kind == "list":
        return T("list", resolve_ty(d.elem, fallback))
    if d.kind == "dict":
        return T("dict", resolve_ty(d.elem, fallback), resolve_ty(d.val, fallback))
    if d.kind == "result":
        return T("result", resolve_ty(d.elem, fallback), resolve_ty(d.val, fallback))
    if d.kind == "class":
        return T("class", cls=d.cls)
    if d.kind == "enum":
        return T("enum", cls=d.cls)
    if d.kind == "trait":
        return T("trait", cls=d.cls)
    if d.kind == "task":
        return T("task", resolve_ty(d.elem, fallback), cls=d.cls)
    return T(d.kind)


def ann_to_ty(ann):
    # Fallback for scalar/list/dict annotations without checker context.
    # Class annotations need Checker._ann_ty (name resolution); see there.
    if ann[0] == "list":
        return T("list", ann_to_ty(ann[1]))
    if ann[0] == "dict":
        return T("dict", ann_to_ty(ann[1]), ann_to_ty(ann[2]))
    if ann[0] in ("class", "qclass"):
        return T("var")
    return T(ann[0])


_NUMERIC = ("int", "float")


MODULES = ("math", "random", "time", "os", "fs", "json", "base64",
           "text", "sort", "search", "bits", "hash", "log", "http", "net", "thread", "simd")

MODULE_CONSTANTS = {
    "math": {
        "pi": "3.14159265358979323846",
        "e": "2.71828182845904523536",
        "tau": "6.28318530717958647693",
    },
}


class Checker:
    BUILTINS = ("print", "len", "int", "float", "bool", "str", "input", "range", "abs", "flush")

    def __init__(self):
        self.funcs = {}          # name -> dict with node, param_tys, ret_ty
        self.env = {}
        self.global_env = self.env
        self.cur_func = None
        self.cur_node = None
        self.cur_ret_ty = None
        self.cur_needs = None
        self.definite = set()   # names definitely assigned on every path to here
        self.errors = []        # collected (line, msg) compile errors, reported together
        self.enums = {}         # qualname -> {"node":..., "variants":[(name,[(field,ty)...])]}
        self.traits = {}        # qualname -> {"node":..., "methods":{name:{param_tys,ret_ty}}}
        self.trait_impls = {}   # trait qual -> [class quals in registration order]
        self.class_templates = {}  # qualname -> generic class template
        self.class_instantiations = {}
        self.templates = {}     # qualname -> generic function template
        self.instantiations = {}  # (qual, type-key) -> instantiated qualname
        self.instantiated_quals = []
        self.cur_subst = {}
        self._cur_tparams = set()
        self.modules = set()
        self.classes = {}        # qualified name -> dict(node, prefix, fields, methods)
        self.files = []
        self.cur_prefix = ""
        self.cur_aliases = {}

    # -- unification helpers -------------------------------------------------

    def unify(self, a, b, line, ctx="type mismatch"):
        a, b = deref(a), deref(b)
        if a is b:
            return a
        if a.kind == "var":
            a.link = b
            return b
        if b.kind == "var":
            b.link = a
            return a
        if a.kind == "trait" or b.kind == "trait":
            tq = a if a.kind == "trait" else b
            cq_ty = b if a.kind == "trait" else a
            if cq_ty.kind == "trait":
                if a.cls != b.cls:
                    raise PvError(f"{ctx}: expected {show_ty(a)}, got {show_ty(b)}", line)
            elif cq_ty.kind == "class":
                impls = self.trait_impls.get(tq.cls, [])
                q = cq_ty.cls
                ok = False
                seen_t = set()
                while q and q not in seen_t:
                    seen_t.add(q)
                    if q in impls:
                        ok = True
                        break
                    ci = self.classes.get(q)
                    q = ci.get("base") if ci else None
                if not ok:
                    raise PvError(f"{ctx}: class '{show_ty(cq_ty)}' does not implement trait '{show_ty(tq)}'", line)
            else:
                raise PvError(f"{ctx}: expected {show_ty(a)}, got {show_ty(b)}", line)
            return a
        if a.kind == "class" and b.kind == "class" and a.cls != b.cls:
            # Upcasting: a subclass value where a base is expected.
            q = b.cls
            seen = set()
            while q and q not in seen:
                seen.add(q)
                if q == a.cls:
                    return a
                ci = self.classes.get(q)
                q = ci.get("base") if ci else None
            raise PvError(f"{ctx}: expected {show_ty(a)}, got {show_ty(b)}", line)
        if a.kind != b.kind:
            raise PvError(f"{ctx}: expected {show_ty(a)}, got {show_ty(b)}", line)
        if a.kind == "list":
            self.unify(a.elem, b.elem, line, ctx)
        elif a.kind == "dict":
            self.unify(a.elem, b.elem, line, ctx)
            self.unify(a.val, b.val, line, ctx)
        elif a.kind == "result":
            self.unify(a.elem, b.elem, line, ctx)
            self.unify(a.val, b.val, line, ctx)
        elif a.kind == "task":
            self.unify(a.elem, b.elem, line, ctx)
            if not a.cls:
                a.cls = b.cls
            elif not b.cls:
                b.cls = a.cls
            elif a.cls != b.cls:
                raise PvError(f"{ctx}: expected {show_ty(a)}, got {show_ty(b)}", line)
        elif a.kind == "class" and a.cls != b.cls:
            raise PvError(f"{ctx}: expected {show_ty(a)}, got {show_ty(b)}", line)
        elif a.kind == "enum" and a.cls != b.cls:
            raise PvError(f"{ctx}: expected {show_ty(a)}, got {show_ty(b)}", line)
        elif a.kind == "trait" or b.kind == "trait":
            tq = a if a.kind == "trait" else b
            cq_ty = b if a.kind == "trait" else a
            if cq_ty.kind == "trait":
                if a.cls != b.cls:
                    raise PvError(f"{ctx}: expected {show_ty(a)}, got {show_ty(b)}", line)
            elif cq_ty.kind == "class":
                impls = self.trait_impls.get(tq.cls, [])
                q = cq_ty.cls
                ok = False
                seen_t = set()
                while q and q not in seen_t:
                    seen_t.add(q)
                    if q in impls:
                        ok = True
                        break
                    ci = self.classes.get(q)
                    q = ci.get("base") if ci else None
                if not ok:
                    raise PvError(f"{ctx}: class '{show_ty(cq_ty)}' does not implement trait '{show_ty(tq)}'", line)
            else:
                raise PvError(f"{ctx}: expected {show_ty(a)}, got {show_ty(b)}", line)
        return a

    def unify_numeric(self, a, b, line):
        """Unify two numeric operands; int/float mixing promotes to float."""
        a, b = deref(a), deref(b)
        if a.kind == "var" and b.kind != "var":
            a.link = b
            return
        if b.kind == "var" and a.kind != "var":
            b.link = a
            return
        if a.kind == "var" and b.kind == "var":
            a.link = b
            return
        if a.kind == "bool" or b.kind == "bool":
            if a.kind == b.kind == "bool":
                return
            raise PvError("bool values cannot be used as numbers in Pyvor", line)
        if a.kind in _NUMERIC and b.kind in _NUMERIC:
            return
        if a.kind == "list" and b.kind == "list":
            self.unify(a.elem, b.elem, line)
            return
        if a.kind == b.kind:
            return
        raise PvError(f"incompatible operand types {show_ty(a)} and {show_ty(b)}", line)

    def numeric_result(self, a, b):
        ka, kb = deref(a).kind, deref(b).kind
        if "float" in (ka, kb):
            return T("float")
        if "int" in (ka, kb):
            return T("int")
        return T("var")

    def define(self, name, ty, line, definite=True):
        if name in self.env:
            self.unify(self.env[name], ty, line, f"type mismatch for '{name}'")
        else:
            self.env[name] = ty
        if definite:
            self.definite.add(name)

    def lookup(self, name, line):
        if name in self.env:
            if name not in self.definite:
                raise PvError(
                    f"variable '{name}' may be used before assignment "
                    f"(not assigned on every path)", line)
            return self.env[name]
        raise PvError(f"undefined name '{name}'", line)

    # -- program -------------------------------------------------------------

    def _qual(self, prefix, name):
        return f"{prefix}.{name}" if prefix else name

    def _ann_ty(self, ann, line):
        if ann is None:
            return T("var")
        if ann[0] == "list":
            return T("list", self._ann_ty(ann[1], line))
        if ann[0] == "dict":
            return T("dict", self._ann_ty(ann[1], line), self._ann_ty(ann[2], line))
        if ann[0] == "result":
            return T("result", self._ann_ty(ann[1], line), self._ann_ty(ann[2], line))
        if ann[0] == "task":
            return T("task", self._ann_ty(ann[1], line), cls="")
        if ann[0] == "class":
            name = ann[1]
            if name in self.cur_subst:
                return copy_ty(self.cur_subst[name])
            if name in self._cur_tparams:
                return T("tparam", cls=name)
            for cand in (self._qual(self.cur_prefix, name), name):
                if cand in self.classes:
                    return T("class", cls=cand)
                if cand in self.enums:
                    return T("enum", cls=cand)
                if cand in self.traits:
                    return T("trait", cls=cand)
            raise PvError(f"unknown type '{name}'", line)
        if ann[0] == "generic":
            parts, targs = ann[1], ann[2]
            tq = None
            if len(parts) == 1:
                for cand in (self._qual(self.cur_prefix, parts[0]), parts[0]):
                    if cand in self.class_templates:
                        tq = cand
                        break
            else:
                _t = self.cur_aliases.get(parts[0])
                if _t and _t[0] == "user":
                    cand = _t[1] + "." + ".".join(parts[1:])
                    if cand in self.class_templates:
                        tq = cand
                if tq is None and ".".join(parts) in self.class_templates:
                    tq = ".".join(parts)
            if tq is None:
                _disp = ".".join(parts)
                raise PvError(f"unknown generic type '{_disp}'", line)
            tpl = self.class_templates[tq]
            if len(targs) != len(tpl["tparams"]):
                raise PvError(f"generic type '{parts[-1]}' takes {len(tpl['tparams'])} type argument(s), got {len(targs)}", line)
            arg_tys = [self._ann_ty(a, line) for a in targs]
            conc = self._instantiate_class(tq, arg_tys, line)
            return T("class", cls=conc)
        if ann[0] == "qclass":
            parts = ann[1]
            target = self.cur_aliases.get(parts[0])
            if target and target[0] == "user":
                qual = target[1] + "." + ".".join(parts[1:])
                if qual in self.classes:
                    return T("class", cls=qual)
            raise PvError(f"unknown type '{'.'.join(parts)}'", line)
        return T(ann[0])

    def _validate_needs(self, node):
        needs = node.get("needs") or []
        for c in needs:
            if c not in ("io", "fs", "os", "random", "time"):
                raise PvError(f"unknown capability '{c}' in needs (allowed: io, fs, os, random, time)", node["line"])
        node["needs_set"] = set(needs) if needs else None

    def _require_cap(self, cap, line, what):
        if self.cur_needs is not None and cap not in self.cur_needs:
            allowed = ", ".join(sorted(self.cur_needs)) or "nothing"
            raise PvError(
                f"function '{self.cur_func}' uses {what} but does not declare capability '{cap}' "
                f"in needs {{ {allowed} }}", line)

    def check_program(self, entry_stmts, files=None):
        if files is None:
            aliases = {}
            for s in entry_stmts:
                if s["k"] == "import":
                    if s["name"] not in MODULES:
                        raise PvError(
                            f"unknown module '{s['name']}' (built-in modules: {', '.join(MODULES)}; "
                            f"user modules need a project entry file)", s["line"])
                    aliases[s.get("alias") or s["name"]] = ("builtin", s["name"])
            files = [{"stmts": entry_stmts, "prefix": "", "aliases": aliases, "path": "<entry>"}]
        self.files = files
        # Phase A: collect function/class names across all files.
        for f in files:
            prefix = f["prefix"]
            for s in f["stmts"]:
                if s["k"] in ("funcdef", "externdef"):
                    qual = self._qual(prefix, s["name"])
                    s["qualname"] = qual
                    if qual in self.funcs or qual in self.templates:
                        raise PvError(f"duplicate function '{s['name']}'", s["nameline"])
                    if s.get("tparams"):
                        self.templates[qual] = {"node": s, "tparams": list(s["tparams"]),
                                                 "param_tys": [], "ret_ty": T("var"), "prefix": prefix}
                    else:
                        self.funcs[qual] = {"node": s, "param_tys": [], "ret_ty": T("var"), "prefix": prefix}
                elif s["k"] == "classdef":
                    qual = self._qual(prefix, s["name"])
                    s["qualname"] = qual
                    if qual in self.classes or qual in self.class_templates:
                        raise PvError(f"duplicate class '{s['name']}'", s["nameline"])
                    if s.get("tparams"):
                        self.class_templates[qual] = {"node": s, "prefix": prefix,
                                                       "tparams": list(s["tparams"]), "fields": []}
                    else:
                        self.classes[qual] = {"node": s, "prefix": prefix, "fields": [], "methods": {},
                                              "base": None, "own_fields": [], "fields_ready": False}
                elif s["k"] == "enumdef":
                    qual = self._qual(prefix, s["name"])
                    s["qualname"] = qual
                    if qual in self.enums:
                        raise PvError(f"duplicate enum '{s['name']}'", s["nameline"])
                    self.enums[qual] = {"node": s, "prefix": prefix, "variants": []}
                elif s["k"] == "traitdef":
                    qual = self._qual(prefix, s["name"])
                    s["qualname"] = qual
                    if qual in self.traits:
                        raise PvError(f"duplicate trait '{s['name']}'", s["nameline"])
                    self.traits[qual] = {"node": s, "prefix": prefix, "methods": {}}
        # Phase B: resolve signatures (annotations may reference later classes).
        for f in files:
            self.cur_prefix = f["prefix"]
            self.cur_aliases = f["aliases"]
            for s in f["stmts"]:
                if s["k"] == "funcdef" and s.get("tparams"):
                    tpl = self.templates[s["qualname"]]
                    self._cur_tparams = set(s["tparams"])
                    tpl["param_tys"] = [self._ann_ty(a, pl) if a else T("var") for (_n, a, pl) in s["params"]]
                    tpl["ret_ty"] = self._ann_ty(s["retann"], s["line"]) if s["retann"] else T("var")
                    self._cur_tparams = set()
                    self._validate_needs(s)
                elif s["k"] == "funcdef":
                    info = self.funcs[s["qualname"]]
                    info["param_tys"] = [self._ann_ty(a, pl) if a else T("var") for (_n, a, pl) in s["params"]]
                    info["ret_ty"] = self._ann_ty(s["retann"], s["line"]) if s["retann"] else T("var")
                    s["cname"] = "pv_fn_" + san_name(s["qualname"])
                    self._validate_needs(s)
                elif s["k"] == "externdef":
                    info = self.funcs[s["qualname"]]
                    info["param_tys"] = [self._ann_ty(a, pl) if a else T("var") for (_n, a, pl) in s["params"]]
                    info["ret_ty"] = self._ann_ty(s["retann"], s["line"]) if s["retann"] else T("void")
                    s["cname"] = s["symbol"]
                    s["extern"] = True
                    s["env"] = {}
                    s["has_retval"] = False
                    for pt in info["param_tys"]:
                        if deref(pt).kind not in ("int", "float", "bool"):
                            raise PvError(
                                f"extern parameter types must be int, float or bool in Pyvor v0.1, got {show_ty(pt)}",
                                s["line"])
                    if deref(info["ret_ty"]).kind not in ("int", "float", "bool", "void"):
                        raise PvError(
                            f"extern return type must be int, float, bool or void in Pyvor v0.1, got {show_ty(info['ret_ty'])}",
                            s["line"])
                elif s["k"] == "classdef" and s.get("tparams"):
                    tpl = self.class_templates[s["qualname"]]
                    self._cur_tparams = set(s["tparams"])
                    fields = []
                    for item in s["body"]:
                        if item["k"] == "annassign":
                            fields.append((item["name"], self._ann_ty(item["ann"], item["line"]), item["expr"]))
                    self._cur_tparams = set()
                    tpl["fields"] = fields
                elif s["k"] == "classdef":
                    self._register_class_fields(s)
                elif s["k"] == "enumdef":
                    einfo = self.enums[s["qualname"]]
                    seen = set()
                    resolved = []
                    for vname, fields, vline in s["variants"]:
                        if vname in seen:
                            raise PvError(f"duplicate variant '{vname}' in enum '{s['name']}'", vline)
                        seen.add(vname)
                        resolved.append((vname, [(fn, self._ann_ty(ann, fl)) for fn, ann, fl in fields]))
                    einfo["variants"] = resolved
                elif s["k"] == "traitdef":
                    tinfo = self.traits[s["qualname"]]
                    for msig in s["methods"]:
                        if not msig["params"]:
                            raise PvError(f"trait method '{msig['name']}' needs a first parameter (usually 'self')", msig["line"])
                        _saved_tp = self._cur_tparams
                        self._cur_tparams = set(msig.get("tparams") or [])
                        ptys = [self._ann_ty(a, pl) if a else T("var") for (_n, a, pl) in msig["params"][1:]]
                        rt = self._ann_ty(msig["retann"], msig["line"]) if msig["retann"] else T("var")
                        self._cur_tparams = _saved_tp
                        tinfo["methods"][msig["name"]] = {"param_tys": ptys, "ret_ty": rt, "tparams": list(msig.get("tparams") or [])}
        # Resolve inheritance: effective (flattened) fields per class, then
        # validate method overrides against base signatures.
        for qual in list(self.classes.keys()):
            self._effective_fields(qual, set())
        for qual, cinfo in self.classes.items():
            if not cinfo.get("base"):
                continue
            for mname, minfo in cinfo["methods"].items():
                found = self._lookup_method(cinfo["base"], mname)
                if not found:
                    continue
                _owner, binfo = found
                if len(binfo["param_tys"]) != len(minfo["param_tys"]):
                    raise PvError(f"override of '{mname}' must take the same number of arguments as the base method", minfo["node"]["line"])
                for bp, mp in zip(binfo["param_tys"], minfo["param_tys"]):
                    self.unify(bp, mp, minfo["node"]["line"], f"override of '{mname}' parameter type mismatch")
                self.unify(binfo["ret_ty"], minfo["ret_ty"], minfo["node"]["line"], f"override of '{mname}' return type mismatch")
        # Register impl blocks: add their methods to the target class.
        for f in files:
            self.cur_prefix = f["prefix"]
            self.cur_aliases = f["aliases"]
            for s in f["stmts"]:
                if s["k"] != "impldef":
                    continue
                tq = self._resolve_named(s["trait"], self.traits)
                cq = self._resolve_named(s["cls"], self.classes)
                if tq is None:
                    raise PvError(f"impl of unknown trait '{s['trait']}'", s["line"])
                if cq is None:
                    raise PvError(f"impl for unknown class '{s['cls']}'", s["line"])
                tmethods = self.traits[tq]["methods"]
                for mnode in s["body"]:
                    if mnode["name"] not in tmethods:
                        raise PvError(f"trait '{tq.split('.')[-1]}' has no method '{mnode['name']}'", mnode["line"])
                    if not mnode["params"]:
                        raise PvError(f"method '{mnode['name']}' needs a first parameter (usually 'self')", mnode["line"])
                    _saved_tp = self._cur_tparams
                    self._cur_tparams = set(mnode.get("tparams") or [])
                    ptys = [self._ann_ty(a, pl) if a else T("var") for (_n, a, pl) in mnode["params"][1:]]
                    rt = self._ann_ty(mnode["retann"], mnode["line"]) if mnode["retann"] else T("var")
                    self._cur_tparams = _saved_tp
                    want = tmethods[mnode["name"]]
                    if list(mnode.get("tparams") or []) != list(want.get("tparams") or []):
                        raise PvError(f"impl method '{mnode['name']}' type parameters do not match trait '{tq.split('.')[-1]}'", mnode["line"])
                    if [show_ty(p) for p in ptys] != [show_ty(p) for p in want["param_tys"]] or show_ty(rt) != show_ty(want["ret_ty"]):
                        raise PvError(f"impl method '{mnode['name']}' signature does not match trait '{tq.split('.')[-1]}'", mnode["line"])
                    mnode["qualname"] = f"{cq}.{mnode['name']}"
                    mnode["clsqual"] = cq
                    mnode["cname"] = "pv_mth_" + san_name(cq) + "_" + mnode["name"]
                    self._validate_needs(mnode)
                    self.classes[cq]["methods"][mnode["name"]] = {"node": mnode, "param_tys": ptys, "ret_ty": rt}
                lst = self.trait_impls.setdefault(tq, [])
                if cq not in lst:
                    lst.append(cq)
        # Phase C: check bodies.
        self.global_env = {}
        self.global_conc = {}
        self.definite = set()
        for idx, f in enumerate(files):
            self.cur_prefix = f["prefix"]
            self.cur_aliases = f["aliases"]
            self.modules = {a for a, t in f["aliases"].items() if t[0] == "builtin"}
            is_entry = idx == 0
            if is_entry:
                self.env = self.global_env
                self.cur_func = None
                self.cur_node = None
                self.cur_ret_ty = None
                self.cur_needs = None
                self.definite = set()
            for s in f["stmts"]:
                if s["k"] == "funcdef" and s.get("tparams"):
                    pass  # template bodies are checked per instantiation
                elif s["k"] == "funcdef":
                    self._check_function(s)
                elif s["k"] == "classdef" and s.get("tparams"):
                    pass  # generic class templates are checked per instantiation
                elif s["k"] == "classdef":
                    self._check_class_body(s)
                elif s["k"] == "externdef":
                    pass
                elif s["k"] == "enumdef":
                    pass
                elif s["k"] in ("traitdef", "impldef"):
                    pass
                elif is_entry:
                    try:
                        self.check_stmt(s)
                    except PvError as err:
                        entry = (err.line or 0, err.msg)
                        if entry not in self.errors:
                            self.errors.append(entry)
        if self.errors:
            joined = "\n".join(f"line {ln}: {msg}" for ln, msg in self.errors)
            raise PvError(f"{len(self.errors)} compile error(s):\n{joined}", self.errors[0][0])
        # Finalize concrete signatures/locals for code generation.
        for qual, info in self.funcs.items():
            node = info["node"]
            ret_fb = "void" if not node.get("has_retval") else "int"
            node["sig"] = ([resolve_ty(p, "int") for p in info["param_tys"]],
                           resolve_ty(info["ret_ty"], ret_fb))
            node["locals_conc"] = {k: resolve_ty(v, "int") for k, v in node["env"].items()}
        for qual, cinfo in self.classes.items():
            cinfo["fields_conc"] = [(n, resolve_ty(t, "int"), d) for (n, t, d) in cinfo["fields"]]
            for mname, minfo in cinfo["methods"].items():
                mnode = minfo["node"]
                ret_fb = "void" if not mnode.get("has_retval") else "int"
                mnode["sig"] = ([T("class", cls=qual)] + [resolve_ty(p, "int") for p in minfo["param_tys"]],
                                resolve_ty(minfo["ret_ty"], ret_fb))
                mnode["locals_conc"] = {k: resolve_ty(v, "int") for k, v in mnode.get("env", {}).items()}
        self.global_conc = {k: resolve_ty(v, "int") for k, v in self.global_env.items()}

    def _effective_fields(self, qual, seen):
        cinfo = self.classes[qual]
        if cinfo.get("fields_ready"):
            return cinfo["fields"]
        if qual in seen:
            raise PvError(f"cyclic class inheritance involving '{qual.split('.')[-1]}'", cinfo["node"]["line"])
        seen = seen | {qual}
        fields = []
        bq = cinfo.get("base")
        if bq:
            if bq not in self.classes:
                raise PvError(f"unknown base class '{bq.split('.')[-1]}'", cinfo["node"]["line"])
            fields = list(self._effective_fields(bq, seen))
        inherited = {n for n, _t, _d in fields}
        seen_default = any(d is not None for _n, _t, d in fields)
        for n, t, d in cinfo.get("own_fields", []):
            if n in inherited:
                raise PvError(f"field '{n}' is already defined in a base class of '{qual.split('.')[-1]}'", cinfo["node"]["line"])
            if d is None and seen_default:
                raise PvError("fields with defaults must come last in a class (including inherited fields)", cinfo["node"]["line"])
            if d is not None:
                seen_default = True
            fields.append((n, t, d))
            inherited.add(n)
        cinfo["fields"] = fields
        cinfo["fields_ready"] = True
        return fields

    def _lookup_method(self, qual, name):
        seen = set()
        while qual and qual not in seen:
            seen.add(qual)
            cinfo = self.classes.get(qual)
            if cinfo is None:
                return None
            if name in cinfo["methods"]:
                return (qual, cinfo["methods"][name])
            qual = cinfo.get("base")
        return None

    def _register_class_fields(self, node):
        qual = node["qualname"]
        cinfo = self.classes[qual]
        if node.get("base"):
            bq = ".".join(node["base"])
            if node.get("base_targs"):
                if node.get("tparams"):
                    raise PvError("generic subclass inheritance is not supported yet", node["line"])
                tq = self._resolve_named(bq, self.class_templates)
                if tq is None:
                    raise PvError(f"unknown generic base class '{bq}'", node["line"])
                tpl = self.class_templates[tq]
                if len(node["base_targs"]) != len(tpl["tparams"]):
                    raise PvError(f"generic base '{bq}' takes {len(tpl['tparams'])} type argument(s), got {len(node['base_targs'])}", node["line"])
                arg_tys = [self._ann_ty(a, node["line"]) for a in node["base_targs"]]
                bq = self._instantiate_class(tq, arg_tys, node["line"])
            else:
                if node.get("tparams"):
                    raise PvError("generic classes cannot inherit yet", node["line"])
                bq = self._resolve_named(bq, self.classes)
                if bq is None:
                    raise PvError(f"unknown base class '{'.'.join(node['base'])}'", node["line"])
            if bq == qual:
                raise PvError("a class cannot inherit from itself", node["line"])
            cinfo["base"] = bq
        fields = []
        methods = {}
        seen_default = False
        for item in node["body"]:
            if item["k"] == "annassign":
                if any(n == item["name"] for n, _t, _d in fields):
                    raise PvError(f"duplicate field '{item['name']}' in class '{node['name']}'", item["line"])
                fty = self._ann_ty(item["ann"], item["line"])
                if item["expr"] is not None:
                    seen_default = True
                elif seen_default:
                    raise PvError("fields with defaults must come last in a class", item["line"])
                fields.append((item["name"], fty, item["expr"]))
            elif item["k"] == "funcdef":
                mname = item["name"]
                if mname in methods:
                    raise PvError(f"duplicate method '{mname}' in class '{node['name']}'", item["nameline"])
                if not item["params"]:
                    raise PvError(f"method '{mname}' needs a first parameter (usually 'self')", item["nameline"])
                _saved_tp = self._cur_tparams
                self._cur_tparams = set(item.get("tparams") or [])
                ptys = [self._ann_ty(a, pl) if a else T("var") for (_n, a, pl) in item["params"][1:]]
                rt = self._ann_ty(item["retann"], item["line"]) if item["retann"] else T("var")
                self._cur_tparams = _saved_tp
                item["qualname"] = f"{qual}.{mname}"
                item["clsqual"] = qual
                item["cname"] = "pv_mth_" + san_name(qual) + "_" + mname
                self._validate_needs(item)
                methods[mname] = {"node": item, "param_tys": ptys, "ret_ty": rt}
        cinfo["own_fields"] = fields
        cinfo["methods"] = methods

    def _check_function(self, node):
        info = self.funcs[node["qualname"]]
        saved = (self.env, self.cur_func, self.cur_node, self.cur_ret_ty, self.cur_needs, self.definite)
        env = {}
        for (pname, _ann, pline), pty in zip(node["params"], info["param_tys"]):
            if pname in env:
                raise PvError(f"duplicate parameter '{pname}'", pline)
            env[pname] = pty
        self.env = env
        self.definite = set(env.keys())
        self.cur_func = node["qualname"]
        self.cur_node = node
        self.cur_ret_ty = info["ret_ty"]
        self.cur_needs = node.get("needs_set")
        node["env"] = env
        node["has_retval"] = False
        self.check_block(node["body"])
        (self.env, self.cur_func, self.cur_node, self.cur_ret_ty, self.cur_needs, self.definite) = saved

    def _check_class_body(self, node):
        qual = node["qualname"]
        cinfo = self.classes[qual]
        saved_env = self.env
        saved_def = self.definite
        self.env = {}
        self.definite = set()
        for fname, fty, dexpr in cinfo["fields"]:
            if dexpr is not None:
                self.unify(fty, self.check_expr(dexpr), dexpr["line"], f"field '{fname}' default type mismatch")
        self.env = saved_env
        self.definite = saved_def
        for mname, minfo in cinfo["methods"].items():
            mnode = minfo["node"]
            if mnode.get("tparams"):
                continue  # generic methods are checked per instantiation
            saved = (self.env, self.cur_func, self.cur_node, self.cur_ret_ty, self.cur_needs, self.definite)
            env = {}
            selfname = mnode["params"][0][0]
            env[selfname] = T("class", cls=qual)
            for (pname, _ann, pline), pty in zip(mnode["params"][1:], minfo["param_tys"]):
                if pname in env:
                    raise PvError(f"duplicate parameter '{pname}'", pline)
                env[pname] = pty
            self.env = env
            self.definite = set(env.keys())
            self.cur_func = mnode["qualname"]
            self.cur_node = mnode
            self.cur_ret_ty = minfo["ret_ty"]
            self.cur_needs = mnode.get("needs_set")
            mnode["env"] = env
            mnode["has_retval"] = False
            self.check_block(mnode["body"])
            (self.env, self.cur_func, self.cur_node, self.cur_ret_ty, self.cur_needs, self.definite) = saved

    def _template_fields(self, qual, seen=None):
        # Effective fields of a class template: instantiated-base fields (base
        # type arguments mapped through this template's type parameters)
        # followed by its own fields. Used for constructor inference.
        tpl = self.class_templates[qual]
        node = tpl["node"]
        seen = (seen or set()) | {qual}
        fields = []
        if node.get("base"):
            bparts = node["base"]
            if node.get("base_targs"):
                btq = self._resolve_named(".".join(bparts), self.class_templates)
                if btq is not None and btq not in seen:
                    btpl = self.class_templates[btq]
                    _saved_tp = self._cur_tparams
                    self._cur_tparams = set(tpl["tparams"])
                    subst_b = {}
                    for tp, ann in zip(btpl["tparams"], node["base_targs"]):
                        subst_b[tp] = self._ann_ty(ann, node["line"])
                    self._cur_tparams = _saved_tp
                    for (fn, ft, fd) in self._template_fields(btq, seen):
                        fields.append((fn, self._subst_ty(ft, subst_b), fd))
            else:
                bq = self._resolve_named(".".join(bparts), self.classes)
                if bq:
                    fields = list(self._effective_fields(bq, set()))
        fields += list(tpl["fields"])
        return fields

    def _check_construct(self, qual, args, line, call_node=None):
        if qual in self.class_templates:
            tpl = self.class_templates[qual]
            tfields = self._template_fields(qual)
            required = sum(1 for _n, _t, d in tfields if d is None)
            if not (required <= len(args) <= len(tfields)):
                span = f"{required}" if required == len(tfields) else f"{required}..{len(tfields)}"
                raise PvError(f"{qual.split('.')[-1]}() takes {span} argument(s), got {len(args)}", line)
            subst = {}
            for a, (fname, fty, _d) in zip(args, tfields):
                self._solve_tparam(fty, self.check_expr(a), subst, a["line"])
            for tp in tpl["tparams"]:
                if tp not in subst:
                    raise PvError(f"cannot infer type parameter '{tp}' for '{qual.split('.')[-1]}'", line)
            conc = self._instantiate_class(qual, [subst[tp] for tp in tpl["tparams"]], line)
            if call_node is not None:
                call_node["inst_qual"] = conc
            return T("class", cls=conc)
        fields = self.classes[qual]["fields"]
        required = sum(1 for _n, _t, d in fields if d is None)
        if not (required <= len(args) <= len(fields)):
            span = f"{required}" if required == len(fields) else f"{required}..{len(fields)}"
            raise PvError(f"{qual.split('.')[-1]}() takes {span} argument(s), got {len(args)}", line)
        for a, (fname, fty, _d) in zip(args, fields):
            self.unify(fty, self.check_expr(a), a["line"], f"constructor argument '{fname}' type mismatch")
        return T("class", cls=qual)

    def _solve_tparam(self, ann, actual, subst, line):
        ann_d = ann
        if ann_d.kind == "tparam":
            name = ann_d.cls
            if name in subst:
                self.unify(subst[name], actual, line, "generic argument type mismatch")
            else:
                subst[name] = actual
            return
        if ann_d.kind == "list":
            act = deref(actual)
            if act.kind == "list":
                self._solve_tparam(ann_d.elem, act.elem, subst, line)
                return
            self.unify(ann_d, actual, line, "generic argument type mismatch")
            return
        if ann_d.kind == "dict":
            act = deref(actual)
            if act.kind == "dict":
                self._solve_tparam(ann_d.elem, act.elem, subst, line)
                self._solve_tparam(ann_d.val, act.val, subst, line)
                return
            self.unify(ann_d, actual, line, "generic argument type mismatch")
            return
        if ann_d.kind == "result":
            act = deref(actual)
            if act.kind == "result":
                self._solve_tparam(ann_d.elem, act.elem, subst, line)
                self._solve_tparam(ann_d.val, act.val, subst, line)
                return
            self.unify(ann_d, actual, line, "generic argument type mismatch")
            return
        if ann_d.kind == "task":
            act = deref(actual)
            if act.kind == "task":
                self._solve_tparam(ann_d.elem, act.elem, subst, line)
                return
            self.unify(ann_d, actual, line, "generic argument type mismatch")
            return
        self.unify(ann_d, actual, line, "generic argument type mismatch")

    def _subst_ty(self, ty, subst):
        d = ty
        if d.kind == "tparam":
            return copy_ty(subst[d.cls])
        if d.kind == "list":
            return T("list", self._subst_ty(d.elem, subst))
        if d.kind == "dict":
            return T("dict", self._subst_ty(d.elem, subst), self._subst_ty(d.val, subst))
        if d.kind == "result":
            return T("result", self._subst_ty(d.elem, subst), self._subst_ty(d.val, subst))
        if d.kind == "task":
            return T("task", self._subst_ty(d.elem, subst), cls=d.cls)
        return copy_ty(d)

    def _call_generic(self, qual, args, line, call_node=None):
        tpl = self.templates[qual]
        if len(args) != len(tpl["param_tys"]):
            raise PvError(f"function '{qual.split('.')[-1]}' takes {len(tpl['param_tys'])} argument(s), got {len(args)}", line)
        subst = {}
        for a, pt in zip(args, tpl["param_tys"]):
            aty = self.check_expr(a)
            self._solve_tparam(pt, aty, subst, a["line"])
        for tp in tpl["tparams"]:
            if tp not in subst:
                raise PvError(f"cannot infer type parameter '{tp}' for call to '{qual.split('.')[-1]}'", line)
        key = (qual, tuple(show_ty(subst[tp]) for tp in tpl["tparams"]))
        ret_ty = self._subst_ty(tpl["ret_ty"], subst)
        if call_node is not None:
            call_node["inst_qual"] = self.instantiations.get(key)
        if key in self.instantiations:
            if call_node is not None:
                call_node["inst_qual"] = self.instantiations[key]
            return ret_ty
        suffix = "_".join(san_name(show_ty(subst[tp])) for tp in tpl["tparams"])
        iqual = qual + "$" + suffix
        self.instantiations[key] = iqual
        if call_node is not None:
            call_node["inst_qual"] = iqual
        node_copy = _copy.deepcopy(tpl["node"])
        node_copy["qualname"] = iqual
        node_copy["tparams"] = []
        node_copy["cname"] = "pv_fn_" + san_name(iqual)
        self.funcs[iqual] = {"node": node_copy,
                             "param_tys": [self._subst_ty(p, subst) for p in tpl["param_tys"]],
                             "ret_ty": self._subst_ty(tpl["ret_ty"], subst),
                             "prefix": tpl["prefix"]}
        self.instantiated_quals.append(iqual)
        saved_subst = self.cur_subst
        self.cur_subst = subst
        try:
            self._check_function(node_copy)
        finally:
            self.cur_subst = saved_subst
        return ret_ty

    def _resolve_named(self, dotted, registry):
        parts = dotted.split(".")
        if len(parts) == 1:
            for cand in (self._qual(self.cur_prefix, dotted), dotted):
                if cand in registry:
                    return cand
            return None
        target = self.cur_aliases.get(parts[0])
        if target and target[0] == "user":
            cand = target[1] + "." + ".".join(parts[1:])
            if cand in registry:
                return cand
        if dotted in registry:
            return dotted
        return None

    def _resolve_enum_name(self, name):
        for cand in (self._qual(self.cur_prefix, name), name):
            if cand in self.enums:
                return cand
        target = self.cur_aliases.get(name)
        if target and target[0] == "user" and target[1] in self.enums:
            return target[1]
        return None

    def _resolve_enum_parts(self, parts):
        """Pattern parts -> (enum qual, variant name) or (None, last part)."""
        if len(parts) == 1:
            return None, parts[0]
        if len(parts) == 2:
            return self._resolve_enum_name(parts[0]), parts[1]
        if len(parts) == 3:
            target = self.cur_aliases.get(parts[0])
            if target and target[0] == "user":
                cand = target[1] + "." + parts[1]
                if cand in self.enums:
                    return cand, parts[2]
            return None, parts[2]
        return None, parts[-1]

    def _instantiate_class(self, tq, arg_tys, line):
        tpl = self.class_templates[tq]
        key = (tq, tuple(show_ty(a) for a in arg_tys))
        if key in self.class_instantiations:
            return self.class_instantiations[key]
        subst = {tp: at for tp, at in zip(tpl["tparams"], arg_tys)}
        conc = tq + "$" + "_".join(san_name(show_ty(a)) for a in arg_tys)
        self.class_instantiations[key] = conc
        node_copy = _copy.deepcopy(tpl["node"])
        node_copy["qualname"] = conc
        node_copy["tparams"] = []
        saved_prefix = self.cur_prefix
        self.cur_prefix = tpl["prefix"]
        saved_subst = self.cur_subst
        self.cur_subst = subst
        try:
            base_qual = None
            fields = []
            if node_copy.get("base"):
                bparts = node_copy["base"]
                if node_copy.get("base_targs"):
                    btq = self._resolve_named(".".join(bparts), self.class_templates)
                    if btq is None:
                        raise PvError(f"unknown generic base class '{'.'.join(bparts)}'", line)
                    btpl = self.class_templates[btq]
                    if len(node_copy["base_targs"]) != len(btpl["tparams"]):
                        raise PvError(f"generic base '{'.'.join(bparts)}' takes {len(btpl['tparams'])} type argument(s), got {len(node_copy['base_targs'])}", line)
                    barg_tys = [self._ann_ty(a, line) for a in node_copy["base_targs"]]
                    base_qual = self._instantiate_class(btq, barg_tys, line)
                else:
                    base_qual = self._resolve_named(".".join(bparts), self.classes)
                    if base_qual is None:
                        if self._resolve_named(".".join(bparts), self.class_templates) is not None:
                            raise PvError(f"generic base '{'.'.join(bparts)}' needs type arguments (e.g. {bparts[-1]}[int])", line)
                        raise PvError(f"unknown base class '{'.'.join(bparts)}'", line)
                if base_qual == conc:
                    raise PvError("a class cannot inherit from itself", line)
                fields = list(self._effective_fields(base_qual, set()))
            inherited = {n for n, _t, _d in fields}
            seen_default = any(d is not None for _n, _t, d in fields)
            for item in node_copy["body"]:
                if item["k"] == "annassign":
                    if item["name"] in inherited:
                        raise PvError(f"field '{item['name']}' is already defined in a base class of '{conc.split('.')[-1]}'", item["line"])
                    if item["expr"] is None and seen_default:
                        raise PvError("fields with defaults must come last in a class (including inherited fields)", item["line"])
                    if item["expr"] is not None:
                        seen_default = True
                    fields.append((item["name"], self._ann_ty(item["ann"], item["line"]), item["expr"]))
                    inherited.add(item["name"])
            cinfo = {"node": node_copy, "prefix": tpl["prefix"], "fields": fields, "methods": {},
                     "base": base_qual, "own_fields": fields, "fields_ready": True}
            self.classes[conc] = cinfo
            for item in node_copy["body"]:
                if item["k"] == "funcdef":
                    if not item["params"]:
                        raise PvError(f"method '{item['name']}' needs a first parameter (usually 'self')", item["nameline"])
                    ptys = [self._ann_ty(a, pl) if a else T("var") for (_n, a, pl) in item["params"][1:]]
                    rt = self._ann_ty(item["retann"], item["line"]) if item["retann"] else T("var")
                    item["qualname"] = f"{conc}.{item['name']}"
                    item["clsqual"] = conc
                    item["cname"] = "pv_mth_" + san_name(conc) + "_" + item["name"]
                    self._validate_needs(item)
                    cinfo["methods"][item["name"]] = {"node": item, "param_tys": ptys, "ret_ty": rt}
            if base_qual:
                for mname, minfo in cinfo["methods"].items():
                    found = self._lookup_method(base_qual, mname)
                    if not found:
                        continue
                    _owner, binfo = found
                    if len(binfo["param_tys"]) != len(minfo["param_tys"]):
                        raise PvError(f"override of '{mname}' must take the same number of arguments as the base method", minfo["node"]["line"])
                    for bp, mp in zip(binfo["param_tys"], minfo["param_tys"]):
                        self.unify(bp, mp, minfo["node"]["line"], f"override of '{mname}' parameter type mismatch")
                    self.unify(binfo["ret_ty"], minfo["ret_ty"], minfo["node"]["line"], f"override of '{mname}' return type mismatch")
            self._check_class_body(node_copy)
        finally:
            self.cur_subst = saved_subst
            self.cur_prefix = saved_prefix
        return conc

    def _instantiate_trait_method(self, cq, mname, tps, subst, line):
        impl = self.classes[cq]["methods"].get(mname)
        if impl is None:
            raise PvError(f"class '{cq.split('.')[-1]}' has no method '{mname}'", line)
        suffix = "_".join(san_name(show_ty(subst[tp])) for tp in tps)
        iqual = f"{cq}.{mname}$" + suffix
        if iqual in self.funcs:
            return iqual
        node_copy = _copy.deepcopy(impl["node"])
        node_copy["qualname"] = iqual
        node_copy["tparams"] = []
        node_copy["clsqual"] = cq
        node_copy["cname"] = "pv_mth_" + san_name(iqual)
        self.funcs[iqual] = {"node": node_copy,
                             "param_tys": [T("class", cls=cq)] + [self._subst_ty(p, subst) for p in impl["param_tys"]],
                             "ret_ty": self._subst_ty(impl["ret_ty"], subst),
                             "prefix": self.classes[cq]["prefix"]}
        self.instantiated_quals.append(iqual)
        saved_subst = self.cur_subst
        self.cur_subst = subst
        try:
            self._check_function(node_copy)
        finally:
            self.cur_subst = saved_subst
        return iqual

    def _check_user_member(self, modqual, member, args, line, call_node=None):
        fkey = f"{modqual}.{member}"
        if fkey in self.classes or fkey in self.class_templates:
            return self._check_construct(fkey, args, line, call_node)
        if fkey in self.templates:
            return self._call_generic(fkey, args, line, call_node)
        if fkey in self.funcs:
            info = self.funcs[fkey]
            if len(args) != len(info["param_tys"]):
                raise PvError(f"function '{member}' takes {len(info['param_tys'])} argument(s), got {len(args)}", line)
            for a, pt in zip(args, info["param_tys"]):
                self.unify(pt, self.check_expr(a), a["line"], f"argument type mismatch in call to '{member}'")
            return info["ret_ty"]
        raise PvError(f"module '{modqual}' has no function or class '{member}'", line)

    # -- statements ----------------------------------------------------------

    def check_block(self, body):
        for s in body:
            try:
                self.check_stmt(s)
            except PvError as err:
                entry = (err.line or 0, err.msg)
                if entry not in self.errors:
                    self.errors.append(entry)

    def check_stmt(self, s):
        k = s["k"]
        if k == "import":
            s["ty"] = T("void")
        elif k == "annassign":
            aty = self._ann_ty(s["ann"], s["line"])
            if s["expr"] is not None:
                ety = self.check_expr(s["expr"])
                self.unify(aty, ety, s["line"], f"type mismatch in declaration of '{s['name']}'")
            self.define(s["name"], aty, s["line"], definite=s["expr"] is not None)
            s["ty"] = aty
        elif k == "assign":
            ety = self.check_expr(s["expr"])
            self.define(s["name"], ety, s["line"])
            s["ty"] = ety
        elif k == "augassign":
            tgt = s.get("target")
            if tgt is not None and tgt["k"] == "attr":
                ot = deref(self.check_expr(tgt["obj"]))
                if ot.kind != "class":
                    raise PvError(f"field augmented assignment requires an object, got {show_ty(ot)}", s["line"])
                fields = {n: t for n, t, _d in self.classes[ot.cls]["fields"]}
                if tgt["name"] not in fields:
                    raise PvError(f"class '{show_ty(ot)}' has no field '{tgt['name']}'", s["line"])
                cur = fields[tgt["name"]]
            elif tgt is not None and tgt["k"] == "index":
                oty = deref(self.check_expr(tgt["obj"]))
                ity = self.check_expr(tgt["idx"])
                if oty.kind == "list":
                    self.unify(ity, T("int"), s["line"], "list index must be int")
                    cur = oty.elem
                elif oty.kind == "dict":
                    self.unify(oty.elem, ity, s["line"], "dict key type mismatch")
                    cur = oty.val
                else:
                    raise PvError(f"index augmented assignment requires a list or dict, got {show_ty(oty)}", s["line"])
            else:
                cur = self.lookup(s["name"], s["line"])
            ety = self.check_expr(s["expr"])
            rty = self._binop_type(s["op"], cur, ety, s["line"])
            self.unify(cur, rty, s["line"], f"type mismatch in '{s['op']}=' assignment")
            s["ty"] = rty
        elif k == "attrassign":
            ot = deref(self.check_expr(s["obj"]))
            if ot.kind != "class":
                raise PvError(f"field assignment requires an object, got {show_ty(ot)}", s["line"])
            fields = {n: t for n, t, _d in self.classes[ot.cls]["fields"]}
            if s["name"] not in fields:
                raise PvError(f"class '{show_ty(ot)}' has no field '{s['name']}'", s["line"])
            self.unify(fields[s["name"]], self.check_expr(s["expr"]), s["line"],
                       f"field '{s['name']}' type mismatch")
            s["ty"] = T("void")
        elif k == "indexassign":
            oty = deref(self.check_expr(s["obj"]))
            ity = self.check_expr(s["idx"])
            vty = self.check_expr(s["expr"])
            if oty.kind == "list":
                self.unify(ity, T("int"), s["line"], "list index must be int")
                self.unify(oty.elem, vty, s["line"], "list element type mismatch")
            elif oty.kind == "dict":
                self.unify(oty.elem, ity, s["line"], "dict key type mismatch")
                self.unify(oty.val, vty, s["line"], "dict value type mismatch")
            else:
                raise PvError(f"index assignment requires a list or dict, got {show_ty(oty)}", s["line"])
            s["ty"] = T("void")
        elif k == "exprstmt":
            s["ty"] = self.check_expr(s["expr"])
        elif k == "if":
            before = set(self.definite)
            results = []
            for cond, body in s["cases"]:
                self.definite = set(before)
                self.unify(self.check_expr(cond), T("bool"), cond["line"], "condition must be bool")
                self.check_block(body)
                results.append(set(self.definite))
            if s["orelse"]:
                self.definite = set(before)
                self.check_block(s["orelse"])
                results.append(set(self.definite))
            else:
                results.append(set(before))
            joined = results[0] if results else set(before)
            for r in results[1:]:
                joined = joined & r
            self.definite = joined
            s["ty"] = T("void")
        elif k == "try":
            before = set(self.definite)
            self.check_block(s["body"])
            body_def = set(self.definite)
            if s["handlers"]:
                _ERROR_KINDS = ("Overflow", "DivZero", "Bounds", "Assert", "Io", "Runtime")
                joined = set(body_def)
                _all_vars = set()
                for _hi, (kind, var, hbody, _hl) in enumerate(s["handlers"]):
                    if kind is not None and kind not in _ERROR_KINDS:
                        raise PvError(f"unknown error kind '{kind}' (expected one of {', '.join(_ERROR_KINDS)})", _hl)
                    if kind is None and _hi != len(s["handlers"]) - 1:
                        raise PvError("catch-all except clause must be the last handler", _hl)
                    self.definite = set(before)
                    if var:
                        self.define(var, T("str"), s["line"])
                        _all_vars.add(var)
                    self.check_block(hbody)
                    joined &= set(self.definite)
                self.definite = (joined | before) - (_all_vars - before)
            s["ty"] = T("void")
        elif k == "match":
            mt = deref(self.check_expr(s["expr"]))
            if mt.kind != "enum":
                raise PvError(f"match requires an enum value, got {show_ty(mt)}", s["line"])
            einfo = self.enums[mt.cls]
            vmap = {vn: (i, f) for i, (vn, f) in enumerate(einfo["variants"])}
            before = set(self.definite)
            covered = set()
            has_wild = False
            case_defs = []
            resolved = []
            all_bindings = set()
            for pat, body in s["cases"]:
                self.definite = set(before)
                if pat[0] == "wild":
                    has_wild = True
                    resolved.append(None)
                else:
                    parts, bindings = pat[1], pat[2]
                    eq, vname = self._resolve_enum_parts(parts)
                    if eq is None and len(parts) == 1:
                        eq = mt.cls
                    if eq != mt.cls:
                        raise PvError(f"pattern enum mismatch: matching {show_ty(mt)} but pattern is for a different enum", s["line"])
                    if vname not in vmap:
                        raise PvError(f"enum '{show_ty(mt)}' has no variant '{vname}'", s["line"])
                    idx, fields = vmap[vname]
                    covered.add(vname)
                    if len(bindings) != len(fields):
                        raise PvError(f"pattern for variant '{vname}' binds {len(bindings)} name(s), variant takes {len(fields)}", s["line"])
                    for bname, (_fn, fty) in zip(bindings, fields):
                        self.define(bname, copy_ty(fty), s["line"])
                        all_bindings.add(bname)
                    resolved.append({"idx": idx, "fields": fields, "bindings": bindings})
                self.check_block(body)
                case_defs.append(set(self.definite))
            if not has_wild and covered != set(vmap.keys()):
                missing = ", ".join(sorted(set(vmap.keys()) - covered))
                raise PvError(f"non-exhaustive match: missing variant(s) {missing} (add cases or a '_' wildcard)", s["line"])
            joined = set.intersection(*case_defs) if case_defs else set(before)
            self.definite = (joined | before) - (all_bindings - before)
            s["resolved"] = resolved
            s["ty"] = T("void")
        elif k == "scope":
            self.check_block(s["body"])
            s["ty"] = T("void")
        elif k == "while":
            self.unify(self.check_expr(s["cond"]), T("bool"), s["cond"]["line"], "while condition must be bool")
            before = set(self.definite)
            self.check_block(s["body"])
            self.definite = before
            s["ty"] = T("void")
        elif k == "for":
            ety = self._check_iter(s)
            before = set(self.definite)
            self.define(s["var"], ety, s["varline"])
            self.check_block(s["body"])
            self.definite = before
            s["ty"] = T("void")
        elif k == "return":
            if s["expr"] is not None:
                ety = self.check_expr(s["expr"])
                s["ty"] = ety
                if self.cur_func is not None:
                    self.cur_node["has_retval"] = True
                    self.unify(self.cur_ret_ty, ety, s["line"],
                               f"return type mismatch in '{self.cur_func}'")
            else:
                s["ty"] = T("void")
        elif k in ("break", "continue", "pass"):
            s["ty"] = T("void")
        else:
            raise PvError(f"internal: unknown statement {k}", s["line"])

    def _iter_elem(self, it, line):
        if it["k"] == "call" and it["fn"]["k"] == "name" and it["fn"]["id"] == "range":
            args = it["args"]
            if not (1 <= len(args) <= 3):
                raise PvError("range() takes 1 to 3 arguments", it["line"])
            for a in args:
                self.unify(self.check_expr(a), T("int"), a["line"], "range() arguments must be int")
            it["ty"] = T("range")
            return T("int")
        ty = deref(self.check_expr(it))
        if ty.kind == "list":
            return ty.elem
        if ty.kind == "dict":
            return ty.elem
        if ty.kind == "str":
            return T("str")
        if ty.kind == "var":
            elem = T("var")
            ty.link = T("list", elem)
            return elem
        raise PvError(f"cannot iterate over {show_ty(ty)}", line)

    def _check_iter(self, s):
        return self._iter_elem(s["it"], s["line"])

    # -- expressions ---------------------------------------------------------

    def _binop_type(self, op, lt, rt, line):
        dl, dr = deref(lt), deref(rt)
        if op in ("and", "or"):
            self.unify(lt, T("bool"), line, f"'{op}' operands must be bool")
            self.unify(rt, T("bool"), line, f"'{op}' operands must be bool")
            return T("bool")
        if op in ("==", "!=", "<", "<=", ">", ">="):
            if dl.kind == "void" or dr.kind == "void":
                raise PvError("cannot compare a value with no result", line)
            if dl.kind in ("list", "dict", "class", "enum", "result") or dr.kind in ("list", "dict", "class", "enum", "result"):
                if op not in ("==", "!="):
                    raise PvError(f"{show_ty(lt)} values only support == and != comparisons", line)
                self.unify(lt, rt, line, "comparison of different types")
            else:
                self.unify_numeric(lt, rt, line)
            return T("bool")
        if op == "+":
            if dl.kind == "str" or dr.kind == "str":
                self.unify(lt, T("str"), line, "string concatenation requires str operands")
                self.unify(rt, T("str"), line, "string concatenation requires str operands")
                return T("str")
            if dl.kind == "list" or dr.kind == "list":
                self.unify(lt, rt, line, "list concatenation requires the same element type")
                return lt
            self.unify_numeric(lt, rt, line)
            return self.numeric_result(lt, rt)
        if op in ("-", "*"):
            if dl.kind in ("str", "list") or dr.kind in ("str", "list"):
                raise PvError(f"'{op}' is not supported for {show_ty(lt)} and {show_ty(rt)} in Pyvor v0.1", line)
            self.unify_numeric(lt, rt, line)
            return self.numeric_result(lt, rt)
        if op == "/":
            self.unify_numeric(lt, rt, line)
            return T("float")
        if op in ("//", "%"):
            self.unify_numeric(lt, rt, line)
            return self.numeric_result(lt, rt)
        raise PvError(f"unknown operator '{op}'", line)

    def check_expr(self, e):
        k = e["k"]
        result = None
        if k == "int":
            result = T("int")
        elif k == "float":
            result = T("float")
        elif k == "bool":
            result = T("bool")
        elif k == "str":
            result = T("str")
        elif k == "fstr":
            for part in e["parts"]:
                if not isinstance(part, str):
                    pt = deref(self.check_expr(part))
                    if pt.kind in ("void", "range"):
                        raise PvError("f-string part has no printable value", part["line"])
            result = T("str")
        elif k == "name":
            result = self.lookup(e["id"], e["line"])
        elif k == "dictlit":
            kt = T("var")
            vt = T("var")
            for kk, vv in e["pairs"]:
                self.unify(kt, self.check_expr(kk), kk["line"], "dict key type mismatch")
                self.unify(vt, self.check_expr(vv), vv["line"], "dict value type mismatch")
            result = T("dict", kt, vt)
        elif k == "compr":
            elem = self._iter_elem(e["it"], e["line"])
            before = set(self.definite)
            self.define(e["var"], elem, e["varline"])
            et = self.check_expr(e["expr"])
            if e.get("cond") is not None:
                self.unify(self.check_expr(e["cond"]), T("bool"), e["cond"]["line"], "comprehension condition must be bool")
            self.definite = before
            result = T("list", et)
        elif k == "list":
            elem = T("var")
            for el in e["elems"]:
                self.unify(elem, self.check_expr(el), el["line"], "list elements must all have the same type")
            result = T("list", elem)
        elif k == "unary":
            et = self.check_expr(e["e"])
            if e["op"] == "not":
                self.unify(et, T("bool"), e["line"], "'not' requires a bool operand")
                result = T("bool")
            else:
                if deref(et).kind in ("str", "list", "bool"):
                    raise PvError("unary '-' requires a numeric operand", e["line"])
                result = et
        elif k == "tryop":
            et = deref(self.check_expr(e["e"]))
            if et.kind != "result":
                raise PvError("'?' requires a Result value", e["line"])
            if self.cur_ret_ty is None:
                raise PvError("'?' may only be used inside a function returning Result[...]", e["line"])
            rt = deref(self.cur_ret_ty)
            if rt.kind != "result":
                raise PvError("'?' requires the enclosing function to return Result[...]", e["line"])
            self.unify(rt.elem, et.elem, e["line"], "'?' Ok type does not match the function Result type")
            self.unify(rt.val, et.val, e["line"], "'?' Err type does not match the function Result type")
            result = et.elem
        elif k == "await":
            et = deref(self.check_expr(e["e"]))
            if et.kind != "task":
                raise PvError("'await' requires a task value (call an async function first)", e["line"])
            result = et.elem
        elif k == "binop":
            lt = self.check_expr(e["l"])
            rt = self.check_expr(e["r"])
            result = self._binop_type(e["op"], lt, rt, e["line"])
        elif k == "slice":
            ot = deref(self.check_expr(e["obj"]))
            for partname in ("start", "stop", "step"):
                part = e.get(partname)
                if part is not None:
                    self.unify(self.check_expr(part), T("int"), part["line"], "slice bounds must be int")
            if ot.kind == "list":
                result = T("list", ot.elem)
            elif ot.kind == "str":
                result = T("str")
            elif ot.kind == "var":
                elem = T("var")
                ot.link = T("list", elem)
                result = T("list", elem)
            else:
                raise PvError(f"value of type {show_ty(ot)} cannot be sliced", e["line"])
        elif k == "index":
            ot = deref(self.check_expr(e["obj"]))
            ity = self.check_expr(e["idx"])
            if ot.kind == "dict":
                self.unify(ot.elem, ity, e["line"], "dict key type mismatch")
                result = ot.val
            elif ot.kind == "list":
                self.unify(ity, T("int"), e["line"], "index must be int")
                result = ot.elem
            elif ot.kind == "str":
                self.unify(ity, T("int"), e["line"], "index must be int")
                result = T("str")
            elif ot.kind == "var":
                self.unify(ity, T("int"), e["line"], "index must be int")
                elem = T("var")
                ot.link = T("list", elem)
                result = elem
            else:
                raise PvError(f"value of type {show_ty(ot)} is not indexable", e["line"])
        elif k == "attr":
            obj = e["obj"]
            _eq = self._resolve_enum_name(obj["id"]) if obj["k"] == "name" else None
            if _eq is not None:
                vmap = {vn: (i, f) for i, (vn, f) in enumerate(self.enums[_eq]["variants"])}
                if e["name"] not in vmap:
                    raise PvError(f"enum '{show_ty(T('enum', cls=_eq))}' has no variant '{e['name']}'", e["line"])
                _idx, _fields = vmap[e["name"]]
                if _fields:
                    raise PvError(f"variant '{e['name']}' takes {len(_fields)} payload value(s); construct it as {_eq.split('.')[-1]}.{e['name']}(...)", e["line"])
                e["enum_unit"] = (_eq, _idx)
                result = T("enum", cls=_eq)
            elif obj["k"] == "name" and obj["id"] in self.cur_aliases:
                target = self.cur_aliases[obj["id"]]
                if target[0] == "builtin":
                    consts = MODULE_CONSTANTS.get(target[1], {})
                    if e["name"] in consts:
                        result = T("float")
                    else:
                        raise PvError(f"module '{target[1]}' has no constant '{e['name']}'", e["line"])
                else:
                    raise PvError(f"module '{target[1]}' has no constant '{e['name']}' (call it as {obj['id']}.{e['name']}(...))", e["line"])
            else:
                ot = deref(self.check_expr(obj))
                if ot.kind != "class":
                    raise PvError(f"attribute access requires an object, got {show_ty(ot)} (module constants like math.pi are the exception)", e["line"])
                fields = {n: t for n, t, _d in self.classes[ot.cls]["fields"]}
                if e["name"] not in fields:
                    raise PvError(f"class '{show_ty(ot)}' has no field '{e['name']}'", e["line"])
                result = fields[e["name"]]
        elif k == "method":
            result = self._check_method(e)
        elif k == "call":
            result = self._check_call(e)
        else:
            raise PvError(f"internal: unknown expression {k}", e["line"])
        e["ty"] = result
        return result

    def _check_method(self, e):
        obj = e["obj"]
        _eq = None
        _vname = None
        if obj["k"] == "name":
            _eq = self._resolve_enum_name(obj["id"])
            _vname = e["name"]
        elif obj["k"] == "attr" and obj["obj"]["k"] == "name":
            _eq, _vname = self._resolve_enum_parts([obj["obj"]["id"], obj["name"], e["name"]])
        if _eq is not None:
            vmap = {vn: (i, f) for i, (vn, f) in enumerate(self.enums[_eq]["variants"])}
            if _vname not in vmap:
                raise PvError(f"enum '{_eq.split('.')[-1]}' has no variant '{_vname}'", e["line"])
            _idx, _fields = vmap[_vname]
            if len(e["args"]) != len(_fields):
                raise PvError(f"variant '{_vname}' takes {len(_fields)} argument(s), got {len(e['args'])}", e["line"])
            for a, (_fn, fty) in zip(e["args"], _fields):
                self.unify(fty, self.check_expr(a), a["line"], f"payload type mismatch in variant '{_vname}'")
            e["enum_variant"] = (_eq, _idx)
            return T("enum", cls=_eq)
        if obj["k"] == "name" and obj["id"] in self.cur_aliases:
            target = self.cur_aliases[obj["id"]]
            if target[0] == "builtin":
                return self._check_module_method(target[1], e["name"], e["args"], e["line"])
            return self._check_user_member(target[1], e["name"], e["args"], e["line"], e)
        ot = deref(self.check_expr(e["obj"]))
        name = e["name"]
        line = e["line"]

        def arity(n):
            if len(e["args"]) != n:
                raise PvError(f"method '{name}' takes {n} argument(s), got {len(e['args'])}", line)

        if ot.kind == "trait":
            tmethods = self.traits[ot.cls]["methods"]
            if name not in tmethods:
                raise PvError(f"trait '{show_ty(ot)}' has no method '{name}'", line)
            minfo = tmethods[name]
            if len(e["args"]) != len(minfo["param_tys"]):
                raise PvError(f"method '{name}' takes {len(minfo['param_tys'])} argument(s), got {len(e['args'])}", line)
            _tps = minfo.get("tparams") or []
            if _tps:
                subst = {}
                for a, pt in zip(e["args"], minfo["param_tys"]):
                    aty = self.check_expr(a)
                    self._solve_tparam(pt, aty, subst, a["line"])
                for tp in _tps:
                    if tp not in subst:
                        subst[tp] = T("int")
                e["trait_insts"] = {}
                for cq in self.trait_impls.get(ot.cls, []):
                    e["trait_insts"][cq] = self._instantiate_trait_method(cq, name, _tps, subst, line)
                return self._subst_ty(minfo["ret_ty"], subst)
            for a, pt in zip(e["args"], minfo["param_tys"]):
                self.unify(copy_ty(pt), self.check_expr(a), a["line"], f"argument type mismatch in method '{name}'")
            return copy_ty(minfo["ret_ty"])
        if ot.kind == "result":
            if name in ("is_ok", "is_err"):
                arity(0)
                return T("bool")
            if name == "ok":
                arity(0)
                return ot.elem
            if name == "err":
                arity(0)
                return ot.val
            if name == "unwrap_or":
                arity(1)
                self.unify(ot.elem, self.check_expr(e["args"][0]), line, "unwrap_or default type mismatch")
                return ot.elem
            raise PvError(f"unknown Result method '{name}' (supported: is_ok, is_err, ok, err, unwrap_or)", line)
        if ot.kind == "class":
            found = self._lookup_method(ot.cls, name)
            if found is None:
                raise PvError(f"class '{show_ty(ot)}' has no method '{name}'", line)
            _owner, minfo = found
            if len(e["args"]) != len(minfo["param_tys"]):
                raise PvError(f"method '{name}' takes {len(minfo['param_tys'])} argument(s), got {len(e['args'])}", line)
            _mtps = minfo["node"].get("tparams") or []
            if _mtps:
                subst = {}
                for a, pt in zip(e["args"], minfo["param_tys"]):
                    aty = self.check_expr(a)
                    self._solve_tparam(pt, aty, subst, a["line"])
                for tp in _mtps:
                    if tp not in subst:
                        subst[tp] = T("int")
                e["trait_insts"] = {_owner: self._instantiate_trait_method(_owner, name, _mtps, subst, line)}
                return self._subst_ty(minfo["ret_ty"], subst)
            for a, pt in zip(e["args"], minfo["param_tys"]):
                self.unify(pt, self.check_expr(a), a["line"], f"argument type mismatch in method '{name}'")
            return minfo["ret_ty"]
        if ot.kind == "dict":
            if name == "get":
                arity(1)
                self.unify(ot.elem, self.check_expr(e["args"][0]), line, "dict.get key type mismatch")
                return ot.val
            if name == "contains":
                arity(1)
                self.unify(ot.elem, self.check_expr(e["args"][0]), line, "dict.contains key type mismatch")
                return T("bool")
            if name == "remove":
                arity(1)
                self.unify(ot.elem, self.check_expr(e["args"][0]), line, "dict.remove key type mismatch")
                return T("bool")
            if name == "keys":
                arity(0)
                return T("list", ot.elem)
            if name == "values":
                arity(0)
                return T("list", ot.val)
            if name == "set":
                arity(2)
                self.unify(ot.elem, self.check_expr(e["args"][0]), line, "dict.set key type mismatch")
                self.unify(ot.val, self.check_expr(e["args"][1]), line, "dict.set value type mismatch")
                return T("void")
            raise PvError(f"unknown dict method '{name}' (supported: get, contains, remove, keys, values, set)", line)
        if ot.kind == "list" and name in ("pop", "insert", "remove", "index", "count", "reserve"):
            if name == "reserve":
                arity(1)
                self.unify(T("int"), self.check_expr(e["args"][0]), line, "reserve capacity must be int")
                return T("void")
            if name == "pop":
                arity(0)
                return ot.elem
            if name == "insert":
                arity(2)
                self.unify(self.check_expr(e["args"][0]), T("int"), line, "insert index must be int")
                self.unify(ot.elem, self.check_expr(e["args"][1]), line, "insert value type mismatch")
                return T("void")
            if name == "remove":
                arity(1)
                self.unify(ot.elem, self.check_expr(e["args"][0]), line, "remove value type mismatch")
                return T("bool")
            if name == "index":
                arity(1)
                self.unify(ot.elem, self.check_expr(e["args"][0]), line, "index value type mismatch")
                return T("int")
            if name == "count":
                arity(1)
                self.unify(ot.elem, self.check_expr(e["args"][0]), line, "count value type mismatch")
                return T("int")
        if name == "append":
            arity(1)
            aty = self.check_expr(e["args"][0])
            if ot.kind == "var":
                elem = T("var")
                ot.link = T("list", elem)
                ot = deref(ot)
            if ot.kind != "list":
                raise PvError(f"'append' is only for lists, got {show_ty(ot)}", line)
            self.unify(ot.elem, aty, line, "appended value type mismatch")
            return T("void")
        if name in ("upper", "lower", "strip"):
            arity(0)
            self.unify(ot, T("str"), line, f"'{name}' is only for str")
            return T("str")
        if name == "replace":
            arity(2)
            self.unify(ot, T("str"), line, "'replace' is only for str")
            for a in e["args"]:
                self.unify(self.check_expr(a), T("str"), a["line"], "'replace' arguments must be str")
            return T("str")
        if name == "split":
            arity(1)
            self.unify(ot, T("str"), line, "'split' is only for str")
            self.unify(self.check_expr(e["args"][0]), T("str"), line, "'split' separator must be str")
            return T("list", T("str"))
        if name == "join":
            arity(1)
            self.unify(ot, T("str"), line, "'join' separator must be str")
            aty = deref(self.check_expr(e["args"][0]))
            if aty.kind == "var":
                aty.link = T("list", T("str"))
            else:
                self.unify(aty, T("list", T("str")), line, "'join' argument must be list[str]")
            return T("str")
        raise PvError(f"unknown method '{name}' (supported: append, upper, lower, strip, replace, split, join)", line)

    def _check_module_method(self, mod, name, args, line):
        cap = {"fs": "fs", "os": "os", "random": "random", "time": "time", "log": "io",
               "http": "io", "net": "io"}.get(mod)
        if cap:
            self._require_cap(cap, line, f"{mod}.{name}()")

        def arity(n):
            if len(args) != n:
                raise PvError(f"{mod}.{name}() takes {n} argument(s), got {len(args)}", line)

        def aty(i):
            return deref(self.check_expr(args[i]))

        def num(i, force_float=True):
            t = aty(i)
            if t.kind == "var":
                if force_float:
                    t.link = T("float")
                return t
            if t.kind not in ("int", "float"):
                raise PvError(f"{mod}.{name}() argument must be a number, got {show_ty(t)}", args[i]["line"])
            return t

        def integer(i):
            t = self.check_expr(args[i])
            self.unify(t, T("int"), args[i]["line"], f"{mod}.{name}() argument must be int")
            return deref(t)

        def string(i):
            t = self.check_expr(args[i])
            self.unify(t, T("str"), args[i]["line"], f"{mod}.{name}() argument must be str")
            return deref(t)

        def boolean(i):
            t = self.check_expr(args[i])
            self.unify(t, T("bool"), args[i]["line"], f"{mod}.{name}() argument must be bool")
            return deref(t)

        def listof(i, elemkind):
            t = self.check_expr(args[i])
            target = T("list", T(elemkind))
            self.unify(t, target, args[i]["line"], f"{mod}.{name}() argument must be list[{elemkind}]")
            return target

        def unknown():
            raise PvError(f"module '{mod}' has no function '{name}()'", line)

        if mod == "math":
            if name in ("sqrt", "sin", "cos", "tan", "exp", "log"):
                arity(1); num(0); return T("float")
            if name == "pow":
                arity(2); num(0); num(1); return T("float")
            if name in ("floor", "ceil"):
                arity(1); num(0); return T("int")
            if name == "abs":
                arity(1); return num(0, force_float=False)
            if name in ("min", "max"):
                arity(2)
                lt, rt = self.check_expr(args[0]), self.check_expr(args[1])
                self.unify_numeric(lt, rt, line)
                return T("float") if "float" in (deref(lt).kind, deref(rt).kind) else T("int")
            if name == "sum_ints":
                arity(1); listof(0, "int"); return T("int")
            if name == "sum_floats":
                arity(1); listof(0, "float"); return T("float")
            if name == "mean_floats":
                arity(1); listof(0, "float"); return T("float")
            if name in ("min_ints", "max_ints"):
                arity(1); listof(0, "int"); return T("int")
            if name in ("min_floats", "max_floats"):
                arity(1); listof(0, "float"); return T("float")
            unknown()
        if mod == "random":
            if name == "seed":
                arity(1); integer(0); return T("void")
            if name == "randint":
                arity(2); integer(0); integer(1); return T("int")
            if name == "randbelow":
                arity(1); integer(0); return T("int")
            if name == "randfloat":
                arity(0); return T("float")
            unknown()
        if mod == "time":
            if name in ("now", "clock"):
                arity(0); return T("float")
            if name == "sleep":
                arity(1); num(0); return T("void")
            unknown()
        if mod == "os":
            if name == "getenv":
                arity(1); string(0); return T("str")
            if name == "setenv":
                arity(2); string(0); string(1); return T("void")
            if name == "cwd":
                arity(0); return T("str")
            if name == "system":
                arity(1); string(0); return T("int")
            if name == "exit":
                arity(1); integer(0); return T("void")
            if name == "args":
                arity(0); return T("list", T("str"))
            unknown()
        if mod == "fs":
            if name == "read_text":
                arity(1); string(0); return T("str")
            if name == "write_text":
                arity(2); string(0); string(1); return T("bool")
            if name == "exists":
                arity(1); string(0); return T("bool")
            unknown()
        if mod == "json":
            if name == "encode_str":
                arity(1); string(0); return T("str")
            if name == "encode_int":
                arity(1); integer(0); return T("str")
            if name == "encode_float":
                arity(1); num(0); return T("str")
            if name == "encode_bool":
                arity(1); boolean(0); return T("str")
            if name == "encode_str_list":
                arity(1); listof(0, "str"); return T("str")
            unknown()
        if mod == "base64":
            if name in ("encode", "decode"):
                arity(1); string(0); return T("str")
            unknown()
        if mod == "text":
            if name == "builder":
                arity(0); return T("builder")
            if name == "push":
                arity(2)
                self.unify(T("builder"), self.check_expr(args[0]), args[0]["line"], "text.push target must be a builder")
                string(1); return T("void")
            if name == "build":
                arity(1)
                self.unify(T("builder"), self.check_expr(args[0]), args[0]["line"], "text.build argument must be a builder")
                return T("str")
            if name == "size":
                arity(1)
                self.unify(T("builder"), self.check_expr(args[0]), args[0]["line"], "text.size argument must be a builder")
                return T("int")
            if name == "repeat":
                arity(2); string(0); integer(1); return T("str")
            if name == "reverse":
                arity(1); string(0); return T("str")
            if name in ("contains", "starts_with", "ends_with"):
                arity(2); string(0); string(1); return T("bool")
            if name == "count":
                arity(2); string(0); string(1); return T("int")
            unknown()
        if mod == "sort":
            if name == "sort_ints":
                arity(1); return listof(0, "int")
            if name == "sort_floats":
                arity(1); return listof(0, "float")
            if name == "sort_strs":
                arity(1); return listof(0, "str")
            if name == "sort_bools":
                arity(1); return listof(0, "bool")
            unknown()
        if mod == "search":
            if name == "binary_ints":
                arity(2); listof(0, "int"); integer(1); return T("int")
            if name == "binary_floats":
                arity(2); listof(0, "float"); num(1); return T("int")
            if name == "contains_int":
                arity(2); listof(0, "int"); integer(1); return T("bool")
            if name == "contains_str":
                arity(2); listof(0, "str"); string(1); return T("bool")
            if name == "index_of_int":
                arity(2); listof(0, "int"); integer(1); return T("int")
            if name == "index_of_str":
                arity(2); listof(0, "str"); string(1); return T("int")
            unknown()
        if mod == "bits":
            if name in ("band", "bor", "bxor", "shl", "shr"):
                arity(2); integer(0); integer(1); return T("int")
            if name in ("bnot", "popcount"):
                arity(1); integer(0); return T("int")
            unknown()
        if mod == "hash":
            if name == "fnv1a":
                arity(1); string(0); return T("int")
            unknown()
        if mod == "log":
            if name in ("info", "warn", "error"):
                arity(1); string(0); return T("void")
            unknown()
        if mod == "http":
            if name == "get":
                arity(1); string(0); return T("str")
            if name == "status":
                arity(1); string(0); return T("int")
            unknown()
        if mod == "simd":
            if name in ("vadd", "vmul", "vdot"):
                arity(2); listof(0, "float"); listof(1, "float")
                return T("float") if name == "vdot" else T("list", T("float"))
            if name in ("vadd_scalar", "vmul_scalar"):
                arity(2); listof(0, "float"); num(1); return T("list", T("float"))
            if name in ("vsum", "vmin", "vmax"):
                arity(1); listof(0, "float"); return T("float")
            unknown()
        if mod == "thread":
            if name == "spawn":
                if len(args) not in (1, 2):
                    raise PvError("thread.spawn() takes a function and optionally one argument", line)
                fn_node = args[0]
                qual = None
                if fn_node["k"] == "name":
                    for cand in (self._qual(self.cur_prefix, fn_node["id"]), fn_node["id"]):
                        if cand in self.funcs:
                            qual = cand
                            break
                elif fn_node["k"] == "attr" and fn_node["obj"]["k"] == "name":
                    _t = self.cur_aliases.get(fn_node["obj"]["id"])
                    if _t and _t[0] == "user":
                        cand = _t[1] + "." + fn_node["name"]
                        if cand in self.funcs:
                            qual = cand
                if qual is None:
                    raise PvError("thread.spawn() first argument must be a top-level function name", line)
                _fd = self.funcs[qual]
                _nparams = len(_fd["param_tys"])
                if _nparams == 0 and len(args) != 1:
                    raise PvError(f"thread worker '{qual.split('.')[-1]}' takes no arguments; spawn it with thread.spawn(fn)", line)
                if _nparams == 1 and len(args) != 2:
                    raise PvError(f"thread worker '{qual.split('.')[-1]}' takes one argument; spawn it with thread.spawn(fn, arg)", line)
                if _nparams > 1:
                    raise PvError("thread workers take at most one argument in Pyvor v0.1", line)
                if len(args) == 2:
                    self.unify(_fd["param_tys"][0], self.check_expr(args[1]), args[1]["line"],
                               f"argument type mismatch for thread worker '{qual.split('.')[-1]}'")
                return T("thread")
            if name == "join":
                arity(1)
                self.unify(T("thread"), self.check_expr(args[0]), args[0]["line"], "thread.join() argument must be a thread")
                return T("void")
            if name == "done":
                arity(1)
                self.unify(T("thread"), self.check_expr(args[0]), args[0]["line"], "thread.done() argument must be a thread")
                return T("bool")
            unknown()
        if mod == "net":
            if name == "listen":
                arity(1); integer(0); return T("int")
            if name == "accept":
                arity(1); integer(0); return T("int")
            if name == "read":
                arity(2); integer(0); integer(1); return T("str")
            if name == "write":
                arity(2); integer(0); string(1); return T("int")
            if name == "close":
                arity(1); integer(0); return T("void")
            unknown()
        raise PvError(f"unknown module '{mod}'", line)

    def _check_call(self, e):
        fn = e["fn"]
        line = e["line"]
        if fn["k"] != "name":
            # Enum construction: Enum.Variant(...) or module.Enum.Variant(...)
            _eq = None
            _vname = None
            if fn["k"] == "attr" and fn["obj"]["k"] == "name":
                _eq = self._resolve_enum_name(fn["obj"]["id"])
                _vname = fn["name"]
            elif fn["k"] == "attr" and fn["obj"]["k"] == "attr" and fn["obj"]["obj"]["k"] == "name":
                _parts = [fn["obj"]["obj"]["id"], fn["obj"]["name"], fn["name"]]
                _eq, _vname = self._resolve_enum_parts(_parts)
            if _eq is not None:
                vmap = {vn: (i, f) for i, (vn, f) in enumerate(self.enums[_eq]["variants"])}
                if _vname not in vmap:
                    raise PvError(f"enum '{_eq.split('.')[-1]}' has no variant '{_vname}'", line)
                _idx, _fields = vmap[_vname]
                if len(e["args"]) != len(_fields):
                    raise PvError(f"variant '{_vname}' takes {len(_fields)} argument(s), got {len(e['args'])}", line)
                for a, (_fn, fty) in zip(e["args"], _fields):
                    self.unify(fty, self.check_expr(a), a["line"], f"payload type mismatch in variant '{_vname}'")
                e["enum_variant"] = (_eq, _idx)
                return T("enum", cls=_eq)
            if fn["k"] == "attr" and fn["obj"]["k"] == "name" and fn["obj"]["id"] in self.cur_aliases:
                target = self.cur_aliases[fn["obj"]["id"]]
                if target[0] == "user":
                    return self._check_user_member(target[1], fn["name"], e["args"], line, e)
                raise PvError("a module constant cannot be called", line)
            self.check_expr(fn)
            raise PvError("only named functions and module functions can be called in Pyvor", line)
        name = fn["id"]
        if name == "assert":
            if not (1 <= len(e["args"]) <= 2):
                raise PvError("assert() takes 1 or 2 arguments", line)
            self._require_cap("io", line, "assert()")
            self.unify(self.check_expr(e["args"][0]), T("bool"), e["args"][0]["line"], "assert() condition must be bool")
            if len(e["args"]) == 2:
                self.unify(self.check_expr(e["args"][1]), T("str"), e["args"][1]["line"], "assert() message must be str")
            return T("void")
        if name in ("assert_eq", "assert_ne"):
            if len(e["args"]) != 2:
                raise PvError(f"{name}() takes exactly 2 arguments", line)
            self._require_cap("io", line, f"{name}()")
            lt = self.check_expr(e["args"][0])
            rt = self.check_expr(e["args"][1])
            self.unify_numeric(lt, rt, line)
            return T("void")
        if name == "flush":
            if e["args"]:
                raise PvError("flush() takes no arguments", line)
            return T("void")
        if name == "abs":
            if len(e["args"]) != 1:
                raise PvError("abs() takes exactly 1 argument", line)
            at = deref(self.check_expr(e["args"][0]))
            if at.kind == "float":
                return T("float")
            if at.kind in ("int", "var"):
                return T("int")
            raise PvError(f"abs() argument must be int or float, got {show_ty(at)}", line)
        if name in ("Ok", "Err"):
            if len(e["args"]) != 1:
                raise PvError(f"{name}() takes exactly 1 argument", line)
            at = self.check_expr(e["args"][0])
            if deref(at).kind in ("void", "range"):
                raise PvError(f"{name}() argument has no value", line)
            if name == "Ok":
                return T("result", at, T("var"))
            return T("result", T("var"), at)
        if name == "race":
            if len(e["args"]) < 1:
                raise PvError("race() takes at least 1 task argument", line)
            elem = None
            for a in e["args"]:
                at = deref(self.check_expr(a))
                if at.kind != "task":
                    raise PvError("race() arguments must be tasks (call an async function first)", a["line"])
                if elem is None:
                    elem = at.elem
                else:
                    self.unify(elem, at.elem, a["line"], "race() task result types must match")
            return elem
        if name == "print":
            self._require_cap("io", line, "print()")
            for a in e["args"]:
                at = deref(self.check_expr(a))
                if at.kind in ("void", "range"):
                    raise PvError("print() argument has no value", a["line"])
            return T("void")
        if name == "len":
            if len(e["args"]) != 1:
                raise PvError("len() takes exactly 1 argument", line)
            at = deref(self.check_expr(e["args"][0]))
            if at.kind == "var":
                at.link = T("list", T("var"))
            elif at.kind not in ("str", "list", "dict"):
                raise PvError(f"len() is only for str, list and dict, got {show_ty(at)}", line)
            return T("int")
        if name == "range":
            raise PvError("range() may only be used directly in a for loop:  for i in range(n):", line)
        if name in ("int", "float", "bool", "str"):
            if len(e["args"]) != 1:
                raise PvError(f"{name}() takes exactly 1 argument", line)
            at = deref(self.check_expr(e["args"][0]))
            if at.kind in ("void", "range"):
                raise PvError(f"{name}() argument has no value", line)
            return T(name)
        if name == "input":
            if len(e["args"]) > 1:
                raise PvError("input() takes 0 or 1 arguments", line)
            if e["args"]:
                self.unify(T("str"), self.check_expr(e["args"][0]), e["args"][0]["line"], "input() prompt must be str")
            self._require_cap("io", line, "input()")
            return T("str")
        qual = self._qual(self.cur_prefix, name)
        if qual in self.classes or qual in self.class_templates:
            return self._check_construct(qual, e["args"], line, e)
        if qual in self.templates:
            return self._call_generic(qual, e["args"], line, e)
        if qual in self.funcs:
            f = self.funcs[qual]
            if len(e["args"]) != len(f["param_tys"]):
                raise PvError(f"function '{name}' takes {len(f['param_tys'])} argument(s), got {len(e['args'])}", line)
            for a, pt in zip(e["args"], f["param_tys"]):
                self.unify(pt, self.check_expr(a), a["line"], f"argument type mismatch in call to '{name}'")
            if f["node"].get("async"):
                for pt in f["param_tys"]:
                    if deref(pt).kind in ("list", "dict", "builder"):
                        raise PvError(f"async function '{name}' cannot take list/dict/builder parameters yet", line)
                return T("task", f["ret_ty"], cls=qual)
            return f["ret_ty"]
        if name in self.env:
            raise PvError(f"'{name}' is a value, not a function", line)
        raise PvError(f"undefined function '{name}'", line)


# --------------------------------------------------------------------------
# C code generation
# --------------------------------------------------------------------------

def type_key(t):
    if t.kind == "list":
        return ("list", type_key(t.elem))
    if t.kind == "dict":
        return ("dict", type_key(t.elem), type_key(t.val))
    if t.kind == "result":
        return ("result", type_key(t.elem), type_key(t.val))
    if t.kind == "task":
        return ("task", t.cls, type_key(t.elem))
    if t.kind == "class":
        return ("class", t.cls)
    return (t.kind,)


def type_depth(t):
    if t.kind == "list":
        return 1 + type_depth(t.elem)
    if t.kind == "dict":
        return 1 + max(type_depth(t.elem), type_depth(t.val))
    if t.kind == "result":
        return 1 + max(type_depth(t.elem), type_depth(t.val))
    if t.kind == "task":
        return 1 + type_depth(t.elem)
    return 0


def suffix(t):
    if t.kind == "int":
        return "i64"
    if t.kind == "float":
        return "f64"
    if t.kind == "bool":
        return "bool"
    if t.kind == "str":
        return "str"
    if t.kind == "list":
        return "vec_" + suffix(t.elem)
    if t.kind == "dict":
        return f"map_{suffix(t.elem)}_{suffix(t.val)}"
    if t.kind == "result":
        return f"result_{suffix(t.elem)}_{suffix(t.val)}"
    if t.kind == "task":
        return "task_" + san_name(t.cls or "anon")
    if t.kind == "class":
        return "cls_" + san_name(t.cls or "anon")
    if t.kind == "enum":
        return "enum_" + san_name(t.cls or "anon")
    if t.kind == "trait":
        return "trait_" + san_name(t.cls or "anon")
    if t.kind == "builder":
        return "builder"
    if t.kind == "thread":
        return "thread"
    return "void"


def cls_struct(qual):
    return "PvCls_" + san_name(qual)


def map_type_name(t):
    return f"PvMap_{suffix(t.elem)}_{suffix(t.val)}"


def map_prefix(t):
    return f"pv_map_{suffix(t.elem)}_{suffix(t.val)}_"


def result_type_name(t):
    return f"PvResult_{suffix(t.elem)}_{suffix(t.val)}"


def result_prefix(t):
    return f"pv_result_{suffix(t.elem)}_{suffix(t.val)}_"


def c_type(t):
    if t.kind == "int":
        return "int64_t"
    if t.kind == "float":
        return "double"
    if t.kind == "bool":
        return "bool"
    if t.kind == "str":
        return "PvStr"
    if t.kind == "list":
        return "PvVec_" + suffix(t.elem)
    if t.kind == "dict":
        return map_type_name(t)
    if t.kind == "result":
        return result_type_name(t)
    if t.kind == "task":
        return "PvTask_" + san_name(t.cls or "anon")
    if t.kind == "class":
        return cls_struct(t.cls or "anon") + "*"
    if t.kind == "enum":
        return "PvEnum_" + san_name(t.cls or "anon")
    if t.kind == "trait":
        return "PvTrait_" + san_name(t.cls or "anon")
    if t.kind == "builder":
        return "PvBuilder"
    if t.kind == "thread":
        return "int64_t"
    return "void"


def print_fn(t):
    return "pv_print_" + suffix(t)


def tostr_fn(t):
    return "pv_tostr_" + suffix(t)


def vec_prefix(elem_ty):
    return "pv_vec_" + suffix(elem_ty) + "_"


def c_escape(s):
    out = []
    for b in s.encode("utf-8"):
        if b == 34:
            out.append('\\"')
        elif b == 92:
            out.append("\\\\")
        elif b == 10:
            out.append("\\n")
        elif b == 9:
            out.append("\\t")
        elif b == 13:
            out.append("\\r")
        elif 32 <= b < 127:
            out.append(chr(b))
        else:
            out.append(f"\\x{b:02x}")
    return "".join(out)


def zero_expr(t):
    if t.kind == "int":
        return "0"
    if t.kind == "float":
        return "0.0"
    if t.kind == "bool":
        return "0"
    if t.kind == "str":
        return "((PvStr){0,0})"
    if t.kind == "list":
        return f"(({c_type(t)}){{0,0,0}})"
    if t.kind == "dict":
        return f"(({c_type(t)}){{0,0,0,0,0}})"
    if t.kind == "builder":
        return "((PvBuilder){0,0,0})"
    if t.kind == "enum":
        return f"(({c_type(t)}){{0}})"
    if t.kind == "trait":
        return f"(({c_type(t)}){{0,0}})"
    if t.kind == "result":
        return f"(({c_type(t)}){{0}})"
    if t.kind == "task":
        return f"(({c_type(t)}){{0,0}})"
    if t.kind == "class":
        return "NULL"
    return "0"


_SCALAR_AND_STR_HELPERS = r'''
#if defined(__GNUC__) || defined(__clang__)
typedef double pv_f64x2 __attribute__((vector_size(16)));
#else
typedef double pv_f64x2[2];
#endif
static inline void pv_simd_vadd(const double* a, const double* b, double* r, int64_t n) {
#if defined(__GNUC__) || defined(__clang__)
    int64_t i = 0;
    for (; i + 2 <= n; i += 2) {
        pv_f64x2 va, vb, vr;
        __builtin_memcpy(&va, a + i, sizeof va);
        __builtin_memcpy(&vb, b + i, sizeof vb);
        vr = va + vb;
        __builtin_memcpy(r + i, &vr, sizeof vr);
    }
    for (; i < n; i++) r[i] = a[i] + b[i];
#else
    for (int64_t i = 0; i < n; i++) r[i] = a[i] + b[i];
#endif
}
static inline void pv_simd_vmul(const double* a, const double* b, double* r, int64_t n) {
#if defined(__GNUC__) || defined(__clang__)
    int64_t i = 0;
    for (; i + 2 <= n; i += 2) {
        pv_f64x2 va, vb, vr;
        __builtin_memcpy(&va, a + i, sizeof va);
        __builtin_memcpy(&vb, b + i, sizeof vb);
        vr = va * vb;
        __builtin_memcpy(r + i, &vr, sizeof vr);
    }
    for (; i < n; i++) r[i] = a[i] * b[i];
#else
    for (int64_t i = 0; i < n; i++) r[i] = a[i] * b[i];
#endif
}
static inline void pv_simd_vadd_scalar(const double* a, double s, double* r, int64_t n) {
#if defined(__GNUC__) || defined(__clang__)
    int64_t i = 0;
    pv_f64x2 vs = {s, s};
    for (; i + 2 <= n; i += 2) {
        pv_f64x2 va, vr;
        __builtin_memcpy(&va, a + i, sizeof va);
        vr = va + vs;
        __builtin_memcpy(r + i, &vr, sizeof vr);
    }
    for (; i < n; i++) r[i] = a[i] + s;
#else
    for (int64_t i = 0; i < n; i++) r[i] = a[i] + s;
#endif
}
static inline void pv_simd_vmul_scalar(const double* a, double s, double* r, int64_t n) {
#if defined(__GNUC__) || defined(__clang__)
    int64_t i = 0;
    pv_f64x2 vs = {s, s};
    for (; i + 2 <= n; i += 2) {
        pv_f64x2 va, vr;
        __builtin_memcpy(&va, a + i, sizeof va);
        vr = va * vs;
        __builtin_memcpy(r + i, &vr, sizeof vr);
    }
    for (; i < n; i++) r[i] = a[i] * s;
#else
    for (int64_t i = 0; i < n; i++) r[i] = a[i] * s;
#endif
}
static inline double pv_simd_vdot(const double* a, const double* b, int64_t n) {
    double s = 0.0;
#if defined(__GNUC__) || defined(__clang__)
    pv_f64x2 acc = {0.0, 0.0};
    int64_t i = 0;
    for (; i + 2 <= n; i += 2) {
        pv_f64x2 va, vb;
        __builtin_memcpy(&va, a + i, sizeof va);
        __builtin_memcpy(&vb, b + i, sizeof vb);
        acc += va * vb;
    }
    double lanes[2];
    __builtin_memcpy(lanes, &acc, sizeof acc);
    s = lanes[0] + lanes[1];
    for (; i < n; i++) s += a[i] * b[i];
#else
    for (int64_t i = 0; i < n; i++) s += a[i] * b[i];
#endif
    return s;
}

#define PV_STR_MAGIC ((int64_t)0x5056535452524343LL)
static PvStr pv_str_alloc(int64_t n) {
    char* base = (char*)malloc((size_t)n + 17);
    int64_t* hdr = (int64_t*)base;
    hdr[0] = 1; hdr[1] = PV_STR_MAGIC;
    PvStr s; s.p = base + 16; s.n = n; s.owned = 1;
    s.p[n] = '\0';
    return s;
}
static int pv_str_is_owned(PvStr s) {
    return s.owned && s.p && ((int64_t*)s.p)[-1] == PV_STR_MAGIC;
}
static void pv_str_incref(PvStr s) { if (pv_str_is_owned(s)) ((int64_t*)s.p)[-2]++; }
static PvStr pv_str_retain(PvStr s) { pv_str_incref(s); return s; }
static const char* pv_error_kind_name(void) {
#ifdef __wasi__
    return "Runtime";
#else
    const char* m = pv_error_msg ? pv_error_msg : "";
    if (strstr(m, "overflow")) return "Overflow";
    if (strstr(m, "division by zero") || strstr(m, "modulo by zero")) return "DivZero";
    if (strstr(m, "assert")) return "Assert";
    if (strstr(m, "cannot open file")) return "Io";
    if (strstr(m, "out of range") || strstr(m, "not found") || strstr(m, "empty list") ||
        strstr(m, "step cannot be zero") || strstr(m, "index")) return "Bounds";
    return "Runtime";
#endif
}
static void pv_str_decref(PvStr s) {
    if (!pv_str_is_owned(s)) return;
    int64_t* hdr = (int64_t*)s.p;
    if (--hdr[-2] <= 0) free((char*)hdr - 16);
}
static PvStr pv_scopy(const char* p, int64_t n) {
    PvStr s = pv_str_alloc(n);
    if (n > 0 && p) memcpy(s.p, p, (size_t)n);
    return s;
}
static PvStr pv_slit(const char* p) { return pv_scopy(p, (int64_t)strlen(p)); }
static PvStr pv_scat(PvStr a, PvStr b) {
    PvStr s = pv_str_alloc(a.n + b.n);
    if (a.n > 0 && a.p) memcpy(s.p, a.p, (size_t)a.n);
    if (b.n > 0 && b.p) memcpy(s.p + a.n, b.p, (size_t)b.n);
    s.p[s.n] = '\0';
    return s;
}
static int pv_scmp(PvStr a, PvStr b) {
    int64_t m = a.n < b.n ? a.n : b.n;
    int c = m > 0 ? memcmp(a.p, b.p, (size_t)m) : 0;
    if (c) return c;
    return a.n < b.n ? -1 : (a.n > b.n ? 1 : 0);
}
static int pv_sidx(PvStr s, int64_t i) {
    if (i < 0) i += s.n;
    if (i < 0 || i >= s.n) pv_bounds_fail("string index out of range");
    return (unsigned char)s.p[i];
}
static PvStr pv_sidx_str(PvStr s, int64_t i) {
    PvStr r = pv_str_alloc(1);
    r.p[0] = (char)pv_sidx(s, i); r.p[1] = '\0';
    return r;
}
static PvStr pv_supper(PvStr s) {
    PvStr r = pv_scopy(s.p, s.n);
    for (int64_t i = 0; i < r.n; i++) r.p[i] = (char)toupper((unsigned char)r.p[i]);
    return r;
}
static PvStr pv_slower(PvStr s) {
    PvStr r = pv_scopy(s.p, s.n);
    for (int64_t i = 0; i < r.n; i++) r.p[i] = (char)tolower((unsigned char)r.p[i]);
    return r;
}
static int pv_is_space(char c) { return c == ' ' || c == '\t' || c == '\n' || c == '\r'; }
static PvStr pv_sstrip(PvStr s) {
    int64_t a = 0, b = s.n;
    while (a < b && pv_is_space(s.p[a])) a++;
    while (b > a && pv_is_space(s.p[b - 1])) b--;
    return pv_scopy(s.p + a, b - a);
}
static PvStr pv_sreplace(PvStr s, PvStr oldv, PvStr newv) {
    if (oldv.n == 0) return pv_scopy(s.p, s.n);
    int64_t count = 0;
    for (int64_t i = 0; i + oldv.n <= s.n; ) {
        if (memcmp(s.p + i, oldv.p, (size_t)oldv.n) == 0) { count++; i += oldv.n; }
        else i++;
    }
    PvStr r = pv_str_alloc(s.n + count * (newv.n - oldv.n));
    int64_t w = 0;
    for (int64_t i = 0; i < s.n; ) {
        if (i + oldv.n <= s.n && memcmp(s.p + i, oldv.p, (size_t)oldv.n) == 0) {
            if (newv.n > 0) memcpy(r.p + w, newv.p, (size_t)newv.n);
            w += newv.n; i += oldv.n;
        } else r.p[w++] = s.p[i++];
    }
    r.p[w] = '\0'; r.n = w;
    return r;
}
static PvVec_str pv_ssplit(PvStr s, PvStr sep);
static PvStr pv_sjoin(PvStr sep, PvVec_str xs);
static int64_t pv_to_i64(PvStr s) {
    char* tmp = (char*)malloc((size_t)s.n + 1);
    if (s.n > 0) memcpy(tmp, s.p, (size_t)s.n);
    tmp[s.n] = '\0';
    int64_t v = (int64_t)strtoll(tmp, NULL, 10);
    free(tmp);
    return v;
}
static double pv_to_f64(PvStr s) {
    char* tmp = (char*)malloc((size_t)s.n + 1);
    if (s.n > 0) memcpy(tmp, s.p, (size_t)s.n);
    tmp[s.n] = '\0';
    double v = strtod(tmp, NULL);
    free(tmp);
    return v;
}
static PvStr pv_read_line(void) {
#ifdef _WIN32
    /* MinGW-w64 has no POSIX getline: read byte-wise instead. */
    char* buf = NULL; size_t cap = 0, got = 0; int ch;
    while ((ch = fgetc(stdin)) != EOF) {
        if (got + 1 >= cap) { cap = cap ? cap * 2 : 128; buf = (char*)realloc(buf, cap); }
        buf[got++] = (char)ch;
        if (ch == '\n') break;
    }
    if (got == 0) { free(buf); return (PvStr){0,0}; }
    while (got > 0 && (buf[got - 1] == '\n' || buf[got - 1] == '\r')) got--;
    PvStr s = pv_scopy(buf, (int64_t)got);
    free(buf);
    return s;
#else
    char* buf = NULL; size_t cap = 0;
    ssize_t got = getline(&buf, &cap, stdin);
    if (got < 0) { free(buf); return (PvStr){0,0}; }
    while (got > 0 && (buf[got - 1] == '\n' || buf[got - 1] == '\r')) got--;
    PvStr s = pv_scopy(buf, got);
    free(buf);
    return s;
#endif
}
static PvStr pv_i64_str(int64_t x) {
    char tmp[32];
    snprintf(tmp, sizeof tmp, "%lld", (long long)x);
    return pv_slit(tmp);
}
static PvStr pv_f64_str(double x) {
    char tmp[80];
    snprintf(tmp, sizeof tmp, "%.15g", x);
    if (isfinite(x) && !strchr(tmp, '.') && !strchr(tmp, 'e') && !strchr(tmp, 'E')) {
        size_t l = strlen(tmp);
        if (l + 2 < sizeof tmp) { tmp[l] = '.'; tmp[l + 1] = '0'; tmp[l + 2] = '\0'; }
    }
    return pv_slit(tmp);
}
static void pv_print_i64(int64_t x) { printf("%lld", (long long)x); }
static void pv_print_f64(double x) { PvStr s = pv_f64_str(x); if (s.n > 0) fwrite(s.p, 1, (size_t)s.n, stdout); }
static void pv_print_bool(int64_t x) { fputs(x ? "True" : "False", stdout); }
static void pv_print_str(PvStr s) { if (s.n > 0 && s.p) fwrite(s.p, 1, (size_t)s.n, stdout); }
static void pv_print_thread(int64_t x) { pv_print_i64(x); }
static PvStr pv_tostr_thread(int64_t x) { return pv_i64_str(x); }
static PvStr pv_tostr_i64(int64_t x) { return pv_i64_str(x); }
static PvStr pv_tostr_f64(double x) { return pv_f64_str(x); }
static PvStr pv_tostr_bool(int64_t x) { return x ? (PvStr){"True", 4} : (PvStr){"False", 5}; }
static PvStr pv_tostr_str(PvStr s) { return s; }
static inline int64_t pv_abs_i64(int64_t a) { if (a == INT64_MIN) pv_bounds_fail("integer overflow in 'abs'"); return a >= 0 ? a : -a; }
static inline int64_t pv_add_i64(int64_t a, int64_t b) { int64_t r; if (__builtin_add_overflow(a, b, &r)) pv_bounds_fail("integer overflow in '+'"); return r; }
static inline int64_t pv_sub_i64(int64_t a, int64_t b) { int64_t r; if (__builtin_sub_overflow(a, b, &r)) pv_bounds_fail("integer overflow in '-'"); return r; }
static inline int64_t pv_mul_i64(int64_t a, int64_t b) { int64_t r; if (__builtin_mul_overflow(a, b, &r)) pv_bounds_fail("integer overflow in '*'"); return r; }
static inline int64_t pv_neg_i64(int64_t a) { int64_t r; if (__builtin_sub_overflow((int64_t)0, a, &r)) pv_bounds_fail("integer overflow in unary '-'"); return r; }
static int64_t pv_idiv_floor(int64_t a, int64_t b) {
    if (b == 0) pv_bounds_fail("integer division by zero");
    if (a == INT64_MIN && b == -1) pv_bounds_fail("integer overflow in '/'");
    int64_t q = a / b, r = a % b;
    if (r != 0 && ((r < 0) != (b < 0))) q--;
    return q;
}
static int64_t pv_imod_floor(int64_t a, int64_t b) {
    if (b == 0) pv_bounds_fail("integer modulo by zero");
    if (a == INT64_MIN && b == -1) pv_bounds_fail("integer overflow in '%'");
    int64_t r = a % b;
    if (r != 0 && ((r < 0) != (b < 0))) r += b;
    return r;
}
static double pv_fdiv_floor(double a, double b) { return floor(a / b); }
static double pv_fmod_floor(double a, double b) {
    double r = fmod(a, b);
    if (r != 0 && ((r < 0) != (b < 0))) r += b;
    return r;
}
static char* pv_cstr(PvStr s) {
    char* p = (char*)malloc((size_t)s.n + 1);
    if (s.n > 0 && s.p) memcpy(p, s.p, (size_t)s.n);
    p[s.n] = '\0';
    return p;
}
static PvStr pv_json_quote(PvStr s) {
    char* out = (char*)malloc((size_t)s.n * 6 + 3);
    int64_t w = 0;
    out[w++] = '"';
    for (int64_t i = 0; i < s.n; i++) {
        unsigned char c = (unsigned char)s.p[i];
        if (c == '"') { out[w++] = '\\'; out[w++] = '"'; }
        else if (c == '\\') { out[w++] = '\\'; out[w++] = '\\'; }
        else if (c == '\n') { out[w++] = '\\'; out[w++] = 'n'; }
        else if (c == '\r') { out[w++] = '\\'; out[w++] = 'r'; }
        else if (c == '\t') { out[w++] = '\\'; out[w++] = 't'; }
        else if (c < 0x20) { w += (int64_t)snprintf(out + w, 7, "\\u%04x", c); }
        else out[w++] = (char)c;
    }
    out[w++] = '"'; out[w] = '\0';
    PvStr r = pv_scopy(out, w);
    free(out);
    return r;
}
static PvStr pv_json_encode_str_list(PvVec_str xs) {
    PvStr r = (PvStr){"[", 1};
    for (int64_t i = 0; i < xs.n; i++) {
        if (i) r = pv_scat(r, (PvStr){", ", 2});
        r = pv_scat(r, pv_json_quote(xs.d[i]));
    }
    return pv_scat(r, (PvStr){"]", 1});
}
static const char pv_b64tab[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
static PvStr pv_b64_encode(PvStr s) {
    int64_t olen = ((s.n + 2) / 3) * 4;
    PvStr r = pv_str_alloc(olen);
    int64_t w = 0;
    for (int64_t i = 0; i < s.n; i += 3) {
        int rem = (int)(s.n - i);
        unsigned int v = ((unsigned int)(unsigned char)s.p[i]) << 16;
        if (rem > 1) v |= ((unsigned int)(unsigned char)s.p[i + 1]) << 8;
        if (rem > 2) v |= (unsigned int)(unsigned char)s.p[i + 2];
        r.p[w++] = pv_b64tab[(v >> 18) & 63];
        r.p[w++] = pv_b64tab[(v >> 12) & 63];
        r.p[w++] = rem > 1 ? pv_b64tab[(v >> 6) & 63] : '=';
        r.p[w++] = rem > 2 ? pv_b64tab[v & 63] : '=';
    }
    r.p[w] = '\0'; r.n = w;
    return r;
}
static int pv_b64val(int c) {
    if (c >= 'A' && c <= 'Z') return c - 'A';
    if (c >= 'a' && c <= 'z') return c - 'a' + 26;
    if (c >= '0' && c <= '9') return c - '0' + 52;
    if (c == '+') return 62;
    if (c == '/') return 63;
    return -1;
}
static PvStr pv_b64_decode(PvStr s) {
    char* out = (char*)malloc((size_t)s.n + 1);
    int64_t w = 0;
    unsigned int acc = 0;
    int nbits = 0;
    for (int64_t i = 0; i < s.n; i++) {
        unsigned char c = (unsigned char)s.p[i];
        if (c == '=' || c == ' ' || c == '\n' || c == '\r' || c == '\t') continue;
        int v = pv_b64val(c);
        if (v < 0) { free(out); return pv_scopy("", 0); }
        acc = (acc << 6) | (unsigned int)v;
        nbits += 6;
        if (nbits >= 8) { nbits -= 8; out[w++] = (char)((acc >> nbits) & 255); }
    }
    out[w] = '\0';
    PvStr r = pv_scopy(out, w);
    free(out);
    return r;
}
static PvStr pv_srepeat(PvStr s, int64_t n) {
    if (n <= 0 || s.n == 0) return pv_scopy("", 0);
    PvStr r = pv_str_alloc(s.n * n);
    memcpy(r.p, s.p, (size_t)s.n);
    int64_t filled = s.n;
    while (filled < r.n) {
        int64_t chunk = filled < r.n - filled ? filled : r.n - filled;
        memcpy(r.p + filled, r.p, (size_t)chunk);
        filled += chunk;
    }
    r.p[r.n] = '\0';
    return r;
}
static PvStr pv_sreverse(PvStr s) {
    PvStr r = pv_scopy(s.p, s.n);
    for (int64_t i = 0, j = s.n - 1; i < j; i++, j--) { char t = r.p[i]; r.p[i] = r.p[j]; r.p[j] = t; }
    return r;
}
static int pv_scontains(PvStr s, PvStr sub) {
    if (sub.n == 0) return 1;
    if (sub.n > s.n) return 0;
    if (sub.n == 1) return memchr(s.p, sub.p[0], (size_t)s.n) != NULL;
    for (int64_t i = 0; i + sub.n <= s.n; i++)
        if (memcmp(s.p + i, sub.p, (size_t)sub.n) == 0) return 1;
    return 0;
}
static int pv_sstartswith(PvStr s, PvStr pre) {
    return pre.n <= s.n && (pre.n == 0 || memcmp(s.p, pre.p, (size_t)pre.n) == 0);
}
static int pv_sendswith(PvStr s, PvStr suf) {
    return suf.n <= s.n && (suf.n == 0 || memcmp(s.p + s.n - suf.n, suf.p, (size_t)suf.n) == 0);
}
static int64_t pv_scount(PvStr s, PvStr sub) {
    if (sub.n == 0) return 0;
    if (sub.n == 1) {
        /* Plain byte loop: gcc/clang auto-vectorize this reduction, while
           per-hit memchr calls dominate when matches are dense. */
        int64_t cnt = 0;
        unsigned char c = (unsigned char)sub.p[0];
        for (int64_t i = 0; i < s.n; i++) cnt += ((unsigned char)s.p[i] == c);
        return cnt;
    }
    int64_t cnt = 0;
    for (int64_t i = 0; i + sub.n <= s.n; ) {
        if (memcmp(s.p + i, sub.p, (size_t)sub.n) == 0) { cnt++; i += sub.n; }
        else i++;
    }
    return cnt;
}
static uint64_t pv_fnv1a(PvStr s) {
    uint64_t h = 1469598103934665603ULL;
    for (int64_t i = 0; i < s.n; i++) { h ^= (uint64_t)(unsigned char)s.p[i]; h *= 1099511628211ULL; }
    return h;
}
static int64_t pv_popcount64(int64_t x) {
    uint64_t v = (uint64_t)x;
    int64_t c = 0;
    while (v) { c += (int64_t)(v & 1ULL); v >>= 1; }
    return c;
}
static uint64_t pv_rand_state = 88172645463325252ULL;
static uint64_t pv_rand_next(void) {
    uint64_t x = pv_rand_state;
    x ^= x >> 12; x ^= x << 25; x ^= x >> 27;
    pv_rand_state = x;
    return x * 2685821657736338717ULL;
}
static void pv_rand_seed(int64_t s) {
    pv_rand_state = s == 0 ? 88172645463325252ULL : (uint64_t)s * 2685821657736338717ULL + 1ULL;
}
static int64_t pv_rand_range(int64_t lo, int64_t hi) {
    if (hi <= lo) return lo;
    uint64_t span = (uint64_t)(hi - lo) + 1ULL;
    return lo + (int64_t)(pv_rand_next() % span);
}
static int64_t pv_rand_below(int64_t n) {
    if (n <= 0) return 0;
    return (int64_t)(pv_rand_next() % (uint64_t)n);
}
static double pv_rand_float(void) {
    return (double)(pv_rand_next() >> 11) * (1.0 / 9007199254740992.0);
}
static double pv_now_seconds(void) {
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}
static void pv_sleep_seconds(double s) {
    if (s <= 0) return;
    struct timespec ts;
    ts.tv_sec = (time_t)s;
    ts.tv_nsec = (long)((s - (double)ts.tv_sec) * 1e9);
    nanosleep(&ts, NULL);
}
static PvStr pv_getenv_str(PvStr name) {
    const char* v = getenv(pv_cstr(name));
    return v ? pv_slit(v) : pv_scopy("", 0);
}
static void pv_setenv_str(PvStr name, PvStr val) {
#ifdef _WIN32
    (void)_putenv_s(pv_cstr(name), pv_cstr(val));
#else
    setenv(pv_cstr(name), pv_cstr(val), 1);
#endif
}
static PvStr pv_cwd_str(void) {
    char buf[4096];
    return getcwd(buf, sizeof buf) ? pv_slit(buf) : pv_scopy("", 0);
}
static int64_t pv_system_str(PvStr cmd) {
#if defined(__wasi__)
    (void)cmd;
    return -1;
#elif defined(_WIN32)
    return (int64_t)system(pv_cstr(cmd));
#else
    int rc = system(pv_cstr(cmd));
    return WIFEXITED(rc) ? (int64_t)WEXITSTATUS(rc) : -1;
#endif
}
static PvStr pv_read_text_file(const char* path) {
    FILE* f = fopen(path, "rb");
    if (!f) { fprintf(stderr, "Pyvor runtime error: cannot open file for reading\n"); abort(); }
    size_t cap = 4096, len = 0;
    char* buf = (char*)malloc(cap);
    for (;;) {
        if (len == cap) { cap *= 2; buf = (char*)realloc(buf, cap); }
        size_t got = fread(buf + len, 1, cap - len, f);
        if (got == 0) break;
        len += got;
    }
    fclose(f);
    PvStr r = pv_scopy(buf, (int64_t)len);
    free(buf);
    return r;
}
static int pv_write_text_file(const char* path, PvStr content) {
    FILE* f = fopen(path, "wb");
    if (!f) return 0;
    size_t wrote = content.n > 0 ? fwrite(content.p, 1, (size_t)content.n, f) : 0;
    int ok = fclose(f) == 0 && wrote == (size_t)content.n;
    return ok;
}
static int pv_path_exists(const char* path) { return access(path, F_OK) == 0; }
static double pv_clock_seconds(void) {
#ifdef _WIN32
    static int64_t freq = 0;
    if (!freq) { LARGE_INTEGER f; QueryPerformanceFrequency(&f); freq = f.QuadPart; }
    LARGE_INTEGER c; QueryPerformanceCounter(&c);
    return (double)c.QuadPart / (double)freq;
#else
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
#endif
}
static void pv_log_line(const char* level, PvStr s) {
    fprintf(stderr, "[%s] ", level);
    if (s.n > 0 && s.p) fwrite(s.p, 1, (size_t)s.n, stderr);
    fputc('\n', stderr);
}
static void pv_sb_push(PvBuilder* b, PvStr s) {
    if (s.n <= 0) return;
    if (b->n + s.n > b->cap) {
        int64_t nc = b->cap ? b->cap * 2 : 64;
        while (nc < b->n + s.n) nc *= 2;
        b->p = (char*)realloc(b->p, (size_t)nc);
        b->cap = nc;
    }
    memcpy(b->p + b->n, s.p, (size_t)s.n);
    b->n += s.n;
}
static PvStr pv_sb_build(PvBuilder b) { return pv_scopy(b.p ? b.p : "", b.n); }
static PvBuilder pv_sb_clone(PvBuilder b) { PvBuilder r; r.n = b.n; r.cap = b.n; r.p = NULL; if (b.n > 0) { r.p = (char*)malloc((size_t)b.n); memcpy(r.p, b.p, (size_t)b.n); } return r; }
static void pv_print_builder(PvBuilder b) { if (b.n > 0 && b.p) fwrite(b.p, 1, (size_t)b.n, stdout); }
static PvStr pv_tostr_builder(PvBuilder b) { return pv_sb_build(b); }
static PvVec_str pv_os_args(void) {
    PvVec_str v; v.d = NULL; v.n = 0; v.cap = 0;
    for (int i = 1; i < pv_argc; i++) pv_vec_str_push(&v, pv_slit(pv_argv[i]));
    return v;
}
#ifdef _WIN32
typedef SOCKET pv_sock_t;
static int pv_net_ready(void) {
    static int done = 0;
    if (!done) { WSADATA wsa; if (WSAStartup(MAKEWORD(2, 2), &wsa) != 0) return 0; done = 1; }
    return 1;
}
#define pv_popen _popen
#define pv_pclose _pclose
#else
typedef int pv_sock_t;
static int pv_net_ready(void) { return 1; }
#define pv_popen popen
#define pv_pclose pclose
#endif
static void pv_http_check_url(const char* u) {
    if (!u || !*u) pv_bounds_fail("http: empty URL");
#ifdef _WIN32
    if (strchr(u, '"') || strchr(u, '%') || strchr(u, '\n') || strchr(u, '\r'))
        pv_bounds_fail("http: URL contains a character not allowed on Windows");
#else
    if (strchr(u, 39) || strchr(u, '\n') || strchr(u, '\r'))
        pv_bounds_fail("http: URL contains a quote or newline");
#endif
}
static PvStr pv_http_fetch(const char* url, int status_only) {
#ifdef __wasi__
    (void)url; (void)status_only;
    pv_bounds_fail("http module is not available on the WASI target (native only)");
    return pv_scopy("", 0);
#else
    pv_http_check_url(url);
    char* cmd = (char*)malloc(strlen(url) + 160);
    if (!cmd) pv_bounds_fail("http: out of memory");
#ifdef _WIN32
    if (status_only)
        sprintf(cmd, "curl -sL --max-time 30 -o NUL -w \"%%{http_code}\" \"%s\"", url);
    else
        sprintf(cmd, "curl -sL --max-time 30 -A \"PyvorBrowser/0.1\" \"%s\"", url);
#else
    if (status_only)
        sprintf(cmd, "curl -sL --max-time 30 -o /dev/null -w \"%%{http_code}\" '%s'", url);
    else
        sprintf(cmd, "curl -sL --max-time 30 -A \"PyvorBrowser/0.1\" '%s'", url);
#endif
    FILE* f = pv_popen(cmd, "r");
    free(cmd);
    if (!f) pv_bounds_fail("http.get/status requires curl on PATH");
    char* buf = NULL; size_t cap = 0, len = 0; char chunk[8192]; size_t got;
    while ((got = fread(chunk, 1, sizeof chunk, f)) > 0) {
        if (len + got + 1 > cap) { cap = (len + got) * 2 + 8192; buf = (char*)realloc(buf, cap); }
        memcpy(buf + len, chunk, got); len += got;
    }
    pv_pclose(f);
    PvStr s = pv_scopy(buf ? buf : "", (int64_t)len);
    free(buf);
    return s;
#endif
}
static PvStr pv_http_get(PvStr url) { return pv_http_fetch(pv_cstr(url), 0); }
static int64_t pv_http_status(PvStr url) {
    PvStr s = pv_http_fetch(pv_cstr(url), 1);
    char* t = pv_cstr(s);
    int64_t code = (int64_t)atoi(t);
    free(t);
    return code;
}
static int64_t pv_net_listen(int64_t port) {
#ifdef __wasi__
    (void)port; pv_bounds_fail("net module is not available on the WASI target (native only)"); return -1;
#else
    if (!pv_net_ready()) return -1;
    pv_sock_t s = socket(AF_INET, SOCK_STREAM, 0);
    if (s == (pv_sock_t)-1) return -1;
    int one = 1;
    setsockopt(s, SOL_SOCKET, SO_REUSEADDR, (const char*)&one, sizeof one);
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof addr);
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    addr.sin_port = htons((uint16_t)port);
    if (bind(s, (struct sockaddr*)&addr, sizeof addr) != 0 || listen(s, 16) != 0) {
#ifdef _WIN32
        closesocket(s);
#else
        close(s);
#endif
        return -1;
    }
    return (int64_t)s;
#endif
}
static int64_t pv_net_accept(int64_t fd) {
#ifdef __wasi__
    (void)fd; return -1;
#else
    pv_sock_t s = accept((pv_sock_t)fd, NULL, NULL);
    return (int64_t)s;
#endif
}
static PvStr pv_net_read(int64_t fd, int64_t maxbytes) {
#ifdef __wasi__
    (void)fd; (void)maxbytes; return pv_scopy("", 0);
#else
    if (maxbytes <= 0) maxbytes = 65536;
    if (maxbytes > 16 * 1024 * 1024) maxbytes = 16 * 1024 * 1024;
    char* buf = (char*)malloc((size_t)maxbytes + 1);
    int got = recv((pv_sock_t)fd, buf, (int)maxbytes, 0);
    if (got < 0) got = 0;
    PvStr s = pv_scopy(buf, (int64_t)got);
    free(buf);
    return s;
#endif
}
static int64_t pv_net_write(int64_t fd, PvStr data) {
#ifdef __wasi__
    (void)fd; (void)data; return 0;
#else
    pv_sock_t s = (pv_sock_t)fd;
    int64_t sent = 0;
    while (sent < data.n) {
        int n = send(s, data.p + sent, (int)(data.n - sent), 0);
        if (n <= 0) return sent;
        sent += n;
    }
    return sent;
#endif
}
static void pv_net_close(int64_t fd) {
#ifdef __wasi__
    (void)fd;
#else
#ifdef _WIN32
    closesocket((pv_sock_t)fd);
#else
    close((int)fd);
#endif
#endif
}
#ifndef __wasi__
typedef struct { int64_t id; void* data; } PvThrBox;
static pthread_t pv_thr_handles[512];
static volatile int pv_thr_done[512];
static int pv_thr_state[512];
static pthread_mutex_t pv_thr_lock = PTHREAD_MUTEX_INITIALIZER;
static int64_t pv_thread_start(void* (*fn)(void*), void* data) {
    int slot = -1;
    pthread_mutex_lock(&pv_thr_lock);
    for (int i = 0; i < 512; i++) if (pv_thr_state[i] == 0 || pv_thr_state[i] == 2) { slot = i; break; }
    if (slot >= 0) pv_thr_state[slot] = 1;
    pthread_mutex_unlock(&pv_thr_lock);
    if (slot < 0) return -1;
    PvThrBox* box = (PvThrBox*)malloc(sizeof(PvThrBox));
    box->id = slot;
    box->data = data;
    pv_thr_done[slot] = 0;
    if (pthread_create(&pv_thr_handles[slot], NULL, fn, box) != 0) {
        free(box);
        pthread_mutex_lock(&pv_thr_lock); pv_thr_state[slot] = 0; pthread_mutex_unlock(&pv_thr_lock);
        return -1;
    }
    return slot;
}
static void pv_thread_join(int64_t id) {
    if (id < 0 || id >= 512) return;
    pthread_mutex_lock(&pv_thr_lock);
    if (pv_thr_state[id] != 1) { pthread_mutex_unlock(&pv_thr_lock); return; }
    pv_thr_state[id] = 3;
    pthread_t h = pv_thr_handles[id];
    pthread_mutex_unlock(&pv_thr_lock);
    pthread_join(h, NULL);
    pthread_mutex_lock(&pv_thr_lock); pv_thr_state[id] = 2; pthread_mutex_unlock(&pv_thr_lock);
}
static int64_t pv_thread_done(int64_t id) {
    if (id < 0 || id >= 512) return 1;
    pthread_mutex_lock(&pv_thr_lock);
    int st = pv_thr_state[id];
    pthread_mutex_unlock(&pv_thr_lock);
    if (st == 2) return 1;
    return pv_thr_done[id] ? 1 : 0;
}
#else
static int64_t pv_thread_start(void* (*fn)(void*), void* data) { (void)fn; free(data); pv_bounds_fail("threads are not available on the WASI target"); return -1; }
static void pv_thread_join(int64_t id) { (void)id; }
static int64_t pv_thread_done(int64_t id) { (void)id; return 1; }
#endif
typedef struct PvScopeEnt { int64_t tid; volatile int* done; void* box; struct PvScopeEnt* next; } PvScopeEnt;
typedef struct { volatile int done; int refs; int scoped; } PvTaskBoxBase;
static _Thread_local PvScopeEnt** pv_scope_cur_slot = NULL;
static void pv_scope_register(int64_t tid, volatile int* done, void* boxv) {
    if (!pv_scope_cur_slot) return;
    PvScopeEnt* e = (PvScopeEnt*)malloc(sizeof(PvScopeEnt));
    e->tid = tid; e->done = done; e->box = boxv; e->next = *pv_scope_cur_slot; *pv_scope_cur_slot = e;
    if (boxv) { PvTaskBoxBase* b = (PvTaskBoxBase*)boxv; b->refs++; b->scoped = 1; }
}
typedef struct PvScopeHolder { PvScopeEnt* list; PvScopeEnt** prev; } PvScopeHolder;
static void pv_scope_cleanup(PvScopeHolder** pp) {
    PvScopeHolder* h = *pp;
    if (!h) return;
    PvScopeEnt* e = h->list;
    while (e) {
        PvScopeEnt* nx = e->next;
        pv_thread_join(e->tid);
        if (e->box) { PvTaskBoxBase* b = (PvTaskBoxBase*)e->box; if (b->refs > 0) b->refs--; if (b->refs == 0) free(b); }
        free(e);
        e = nx;
    }
    pv_scope_cur_slot = h->prev;
    free(h);
    *pp = NULL;
}
static PvScopeHolder* pv_scope_enter(void) {
    PvScopeHolder* h = (PvScopeHolder*)malloc(sizeof(PvScopeHolder));
    h->list = NULL; h->prev = pv_scope_cur_slot;
    pv_scope_cur_slot = &h->list;
    return h;
}
static int pv_dbg_breaks[100000];
static int pv_dbg_step = 1;
static char pv_dbg_cmd[256];
static char pv_dbg_watch[16][64];
static char pv_dbg_wval[16][512];
static int pv_dbg_nwatch = 0;
static const char* pv_dbg_frames[256];
static int pv_dbg_depth = 0;
static void pv_dbg_enter(const char* name) {
    if (pv_dbg_depth < 256) pv_dbg_frames[pv_dbg_depth++] = name;
}
static void pv_dbg_leave(void) { if (pv_dbg_depth > 0) pv_dbg_depth--; }
#if defined(__GNUC__) || defined(__clang__)
static void pv_dbg_anchor_cleanup(void* p) { (void)p; pv_dbg_leave(); }
#endif
static int pv_dbg_should_stop(int line) {
    if (pv_dbg_step) return 1;
    return line >= 0 && line < 100000 && pv_dbg_breaks[line];
}
static void pv_dbg_prompt(void) {
    printf("debug> "); fflush(stdout);
    if (!fgets(pv_dbg_cmd, sizeof pv_dbg_cmd, stdin)) { strcpy(pv_dbg_cmd, "q"); return; }
    pv_dbg_cmd[strcspn(pv_dbg_cmd, "\n")] = '\0';
}
static void pv_dbg_backtrace(void) {
    for (int i = pv_dbg_depth - 1; i >= 0; i--)
        printf("  #%d %s\n", pv_dbg_depth - 1 - i, pv_dbg_frames[i]);
    if (pv_dbg_depth == 0) printf("  (no frames)\n");
}
static const char* pv_dbg_str(PvStr s, char* buf, size_t cap) {
    int64_t n = s.n < (int64_t)cap - 1 ? s.n : (int64_t)cap - 1;
    if (n > 0 && s.p) memcpy(buf, s.p, (size_t)n);
    buf[n] = '\0';
    return buf;
}
static void pv_dbg_set_watch(const char* name, const char* val) {
    for (int i = 0; i < pv_dbg_nwatch; i++)
        if (!strcmp(pv_dbg_watch[i], name)) { strcpy(pv_dbg_wval[i], val); printf("watching %s\n", name); return; }
    if (pv_dbg_nwatch >= 16) { printf("too many watchpoints\n"); return; }
    strncpy(pv_dbg_watch[pv_dbg_nwatch], name, 63);
    pv_dbg_watch[pv_dbg_nwatch][63] = '\0';
    strncpy(pv_dbg_wval[pv_dbg_nwatch], val, 511);
    pv_dbg_wval[pv_dbg_nwatch][511] = '\0';
    pv_dbg_nwatch++;
    printf("watching %s\n", name);
}
#ifndef __wasi__
static jmp_buf pv_test_jmp;
static int pv_test_active = 0;
#endif
static void pv_assert_fail(const char* msg) {
#ifndef __wasi__
    pv_error_msg = msg;
    if (pv_jmp_depth > 0) longjmp(pv_jmp_stack[pv_jmp_depth - 1], 1);
    if (pv_test_active) longjmp(pv_test_jmp, 1);
#endif
    fprintf(stderr, "Pyvor assertion failed: %s\n", msg);
    abort();
}
static uint64_t pv_hash_i64(int64_t x) {
    uint64_t z = (uint64_t)x + 0x9e3779b97f4a7c15ULL;
    z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9ULL;
    z = (z ^ (z >> 27)) * 0x94d049bb133111ebULL;
    return z ^ (z >> 31);
}
static uint64_t pv_hash_f64(double x) { uint64_t u; memcpy(&u, &x, sizeof u); return pv_hash_i64((int64_t)u); }
static PvStr pv_str_slice(PvStr s, int64_t lo, int64_t hi, int64_t step, int has_lo, int has_hi) {
    if (step == 0) pv_bounds_fail("slice step cannot be zero");
    int64_t n = s.n, start, stop;
    if (step > 0) {
        start = has_lo ? lo : 0; stop = has_hi ? hi : n;
        if (start < 0) start += n; if (stop < 0) stop += n;
        if (start < 0) start = 0; if (start > n) start = n;
        if (stop < 0) stop = 0; if (stop > n) stop = n;
    } else {
        start = has_lo ? lo : n - 1; stop = has_hi ? hi : -1;
        if (start < 0) start += n; if (has_hi && stop < 0) stop += n;
        if (start >= n) start = n - 1; if (start < -1) start = -1;
        if (stop >= n) stop = n - 1; if (stop < -1) stop = -1;
    }
    PvStr r = pv_str_alloc(n);
    int64_t w = 0;
    if (step > 0) { for (int64_t i = start; i < stop; i += step) r.p[w++] = s.p[i]; }
    else { for (int64_t i = start; i > stop; i += step) { if (i < 0 || i >= n) break; r.p[w++] = s.p[i]; } }
    r.p[w] = '\0'; r.n = w;
    return r;
}
'''


class Gen:
    def __init__(self, stmts, checker, files=None, test_mode=False, overflow_check=True, debug_mode=False):
        self.stmts = stmts
        self.checker = checker
        self.files = files if files is not None else checker.files
        self.test_mode = test_mode
        self.overflow_check = overflow_check
        self.debug_mode = debug_mode
        self.thread_wrappers = {}
        self.cur_ptr_params = set()   # list/dict/builder params of current function (passed by pointer)
        self.funcdefs = [s for s in stmts if s["k"] == "funcdef"]
        self.vec_types = {}   # type_key -> concrete list Ty
        self.map_types = {}   # type_key -> concrete dict Ty
        self.result_types = {}   # type_key -> concrete result Ty
        self.task_types = {}   # type_key -> concrete task Ty
        self.counter = 0
        self.cur_prefix = ""
        self.cur_aliases = {}

    def fresh(self, prefix):
        self.counter += 1
        return f"_pv_{prefix}{self.counter}"

    def cty(self, ty):
        return resolve_ty(ty, "int")

    def node_ty(self, node):
        return resolve_ty(node.get("ty") or T("int"), "int")

    # -- collection of needed vec types --------------------------------------

    def _add_type(self, t):
        t = resolve_ty(t, "int")
        if t.kind == "list":
            self.vec_types[type_key(t)] = t
            self._add_type(t.elem)
        elif t.kind == "dict":
            self.map_types[type_key(t)] = t
            self._add_type(t.elem)
            self._add_type(t.val)
            # keys()/values() helpers return list[K] / list[V]: register those
            # vec types too, or dict-only programs fail C compilation with
            # "unknown type name 'PvVec_<K>'".
            self._add_type(T("list", t.elem))
            self._add_type(T("list", t.val))
        elif t.kind == "result":
            self.result_types[type_key(t)] = t
            self._add_type(t.elem)
            self._add_type(t.val)
        elif t.kind == "task":
            self.task_types[type_key(t)] = t
            self._add_type(t.elem)

    def collect(self):
        # list[str] backs the split/join string helpers, so always generate it.
        self._add_type(T("list", T("str")))
        nodes = [info["node"] for info in self.checker.funcs.values()]
        for cinfo in self.checker.classes.values():
            for _n, ft, _d in cinfo["fields_conc"]:
                self._add_type(ft)
            for _mn, minfo in cinfo["methods"].items():
                nodes.append(minfo["node"])
        for fd in nodes:
            params, ret = fd["sig"]
            for p in params:
                self._add_type(p)
            self._add_type(ret)
            for lt in fd["locals_conc"].values():
                self._add_type(lt)
        for lt in self.checker.global_conc.values():
            self._add_type(lt)

        def walk(o):
            if isinstance(o, dict):
                if "ty" in o and isinstance(o.get("ty"), Ty):
                    self._add_type(o["ty"])
                for v in o.values():
                    walk(v)
            elif isinstance(o, (list, tuple)):
                for v in o:
                    walk(v)

        for f in self.files:
            walk(f["stmts"])

    # -- header / helpers ------------------------------------------------------

    def header(self):
        lines = []
        lines.append("#define _POSIX_C_SOURCE 200809L")
        lines.append("#include <ctype.h>")
        lines.append("#include <math.h>")
        lines.append("#include <stdbool.h>")
        lines.append("#include <stdint.h>")
        lines.append("#include <stdio.h>")
        lines.append("#include <stdlib.h>")
        lines.append("#include <string.h>")
        lines.append("#if !defined(__wasi__) && !defined(_WIN32)")
        lines.append("#include <sys/wait.h>")
        lines.append("#endif")
        lines.append("#include <time.h>")
        lines.append("#include <unistd.h>")
        lines.append("#include <sched.h>")
        lines.append("#ifndef __wasi__")
        lines.append("#ifdef _WIN32")
        lines.append("#include <winsock2.h>")
        lines.append("#include <ws2tcpip.h>")
        lines.append("#include <windows.h>")
        lines.append("#else")
        lines.append("#include <sys/socket.h>")
        lines.append("#include <netinet/in.h>")
        lines.append("#include <arpa/inet.h>")
        lines.append("#endif")
        lines.append("#include <pthread.h>")
        lines.append("#endif")
        lines.append("#ifndef __wasi__")
        lines.append("#include <setjmp.h>")
        lines.append("#endif")
        lines.append("typedef struct { char* p; int64_t n; int64_t owned; } PvStr;")
        lines.append("typedef struct { char* p; int64_t n; int64_t cap; } PvBuilder;")
        lines.append("static int pv_argc = 0;")
        lines.append("static char** pv_argv = NULL;")
        lines.append("#ifndef __wasi__")
        lines.append("static jmp_buf pv_jmp_stack[64];")
        lines.append("static int pv_jmp_depth = 0;")
        lines.append("static const char* pv_error_msg = \"\";")
        lines.append("#endif")
        _bounds_body = ("{\n"
                        "#ifndef __wasi__\n"
                        "    pv_error_msg = what;\n"
                        "    if (pv_jmp_depth > 0) longjmp(pv_jmp_stack[pv_jmp_depth - 1], 1);\n"
                        "#endif\n"
                        "    fprintf(stderr, \"Pyvor runtime error: %s\\n\", what); abort(); }")
        lines.append("#if defined(__GNUC__) || defined(__clang__)")
        lines.append("__attribute__((noreturn, cold)) static void pv_bounds_fail(const char* what) " + _bounds_body)
        lines.append("#else")
        lines.append("static void pv_bounds_fail(const char* what) " + _bounds_body)
        lines.append("#endif")
        vecs = sorted(self.vec_types.values(), key=type_depth)
        for vt in vecs:
            lines.append(f"typedef struct {{ {c_type(vt.elem)}* d; int64_t n; int64_t cap; }} {c_type(vt)};")
        maps = sorted(self.map_types.values(), key=type_depth)
        for mt in maps:
            lines.append(f"typedef struct {{ {c_type(mt.elem)}* keys; {c_type(mt.val)}* vals; unsigned char* used; int64_t cap; int64_t n; }} {map_type_name(mt)};")
        for rt in sorted(self.result_types.values(), key=type_depth):
            lines.append(f"typedef struct {{ int64_t tag; union {{ {c_type(rt.elem)} ok; {c_type(rt.val)} err; }} u; }} {result_type_name(rt)};")
        for _qual, _info in sorted(self.checker.funcs.items()):
            _fd = _info["node"]
            if not _fd.get("async"):
                continue
            _params, _ret = _fd["sig"]
            _san = san_name(_qual)
            _fields = "volatile int done; int refs; int scoped; " + " ".join(f"{c_type(p)} p{i};" for i, p in enumerate(_params))
            _fields += (f" {c_type(_ret)} result;" if _ret.kind != "void" else " int _pv_unused;")
            lines.append(f"typedef struct {{ {_fields} }} PvTaskBox_{_san};")
            lines.append(f"typedef struct {{ PvTaskBox_{_san}* box; int64_t tid; }} PvTask_{_san};")
        for qual in sorted(self.checker.classes.keys()):
            lines.append(f"typedef struct {cls_struct(qual)} {cls_struct(qual)};")
        for qual in sorted(self.checker.classes.keys()):
            cinfo = self.checker.classes[qual]
            field_lines = [f"{c_type(ft)} {fname};" for fname, ft, _d in cinfo["fields_conc"]] or ["int _pv_empty;"]
            lines.append(f"struct {cls_struct(qual)} {{ " + " ".join(field_lines) + " };")
        for qual in sorted(self.checker.enums.keys()):
            einfo = self.checker.enums[qual]
            vparts = []
            for _idx, (_vn, vfields) in enumerate(einfo["variants"]):
                fdecl = "; ".join(f"{c_type(ft)} {fn}" for fn, ft in vfields) or "int _pv_unused"
                vparts.append(f"struct {{ {fdecl} }} v{_idx}")
            _union = ("union { " + "; ".join(vparts) + "; }") if vparts else "union { int _pv_unused; }"
            lines.append(f"typedef struct {{ int64_t tag; {_union} u; }} PvEnum_{san_name(qual)};")
            lines.append(f"static void pv_print_enum_{san_name(qual)}(PvEnum_{san_name(qual)});")
            lines.append(f"static PvStr pv_tostr_enum_{san_name(qual)}(PvEnum_{san_name(qual)});")
            lines.append(f"static int pv_enum_{san_name(qual)}_eq(PvEnum_{san_name(qual)}, PvEnum_{san_name(qual)});")
        for qual in sorted(self.checker.traits.keys()):
            lines.append(f"typedef struct {{ int64_t tag; void* obj; }} PvTrait_{san_name(qual)};")
            lines.append(f"static void pv_print_trait_{san_name(qual)}(PvTrait_{san_name(qual)});")
            lines.append(f"static PvStr pv_tostr_trait_{san_name(qual)}(PvTrait_{san_name(qual)});")
        # prototypes: PvStr helpers that mention vec types
        lines.append("static PvStr pv_scat(PvStr,PvStr);")
        lines.append("static int pv_scmp(PvStr,PvStr);")
        lines.append("static PvStr pv_supper(PvStr);")
        lines.append("static PvStr pv_slower(PvStr);")
        lines.append("static PvStr pv_sstrip(PvStr);")
        lines.append("static PvStr pv_sreplace(PvStr,PvStr,PvStr);")
        for vt in vecs:
            et = vt.elem
            vtname = c_type(vt)
            etname = c_type(et)
            pre = vec_prefix(et)
            lines.append(f"static inline {vtname} {pre}from(const {etname}*, int64_t);")
            lines.append(f"static inline void {pre}push({vtname}*, {etname});")
            lines.append(f"static inline void {pre}reserve({vtname}*, int64_t);")
            lines.append(f"static inline {vtname} {pre}clone({vtname});")
            lines.append(f"static inline void {pre}free({vtname});")
            lines.append(f"static inline {etname} {pre}get({vtname}, int64_t);")
            lines.append(f"static inline void {pre}set({vtname}, int64_t, {etname});")
            lines.append(f"static inline {vtname} {pre}cat({vtname}, {vtname});")
            lines.append(f"static inline int {pre}eq({vtname}, {vtname});")
            if et.kind == "int":
                lines.append(f"static inline int64_t {pre}sum({vtname});")
                lines.append(f"static inline int64_t {pre}min({vtname});")
                lines.append(f"static inline int64_t {pre}max({vtname});")
            if et.kind == "float":
                lines.append(f"static inline double {pre}sum({vtname});")
                lines.append(f"static inline double {pre}min({vtname});")
                lines.append(f"static inline double {pre}max({vtname});")
                lines.append(f"static inline double {pre}mean({vtname});")
                lines.append(f"static inline {vtname} {pre}vadd({vtname}, {vtname});")
                lines.append(f"static inline {vtname} {pre}vmul({vtname}, {vtname});")
                lines.append(f"static inline {vtname} {pre}vadd_scalar({vtname}, double);")
                lines.append(f"static inline {vtname} {pre}vmul_scalar({vtname}, double);")
                lines.append(f"static inline double {pre}vdot({vtname}, {vtname});")
                lines.append(f"static inline double {pre}vsum({vtname});")
                lines.append(f"static inline double {pre}vmin({vtname});")
                lines.append(f"static inline double {pre}vmax({vtname});")
            if et.kind in ("int", "float", "bool", "str"):
                lines.append(f"static inline {vtname} {pre}sort({vtname});")
                lines.append(f"static inline int64_t {pre}indexof({vtname}, {etname});")
            if et.kind in ("int", "float"):
                lines.append(f"static inline int64_t {pre}binary({vtname}, {etname});")
            lines.append(f"static inline {etname} {pre}pop({vtname}*);")
            lines.append(f"static inline void {pre}insert({vtname}*, int64_t, {etname});")
            lines.append(f"static inline int {pre}remove({vtname}*, {etname});")
            lines.append(f"static inline {vtname} {pre}slice({vtname}, int64_t, int64_t, int64_t, int, int);")
            if et.kind in ("int", "float", "bool", "str"):
                lines.append(f"static inline int64_t {pre}count({vtname}, {etname});")
            lines.append(f"static void pv_print_{suffix(vt)}({vtname});")
            lines.append(f"static PvStr pv_tostr_{suffix(vt)}({vtname});")
        for mt in maps:
            mpre = map_prefix(mt)
            mtname = map_type_name(mt)
            ktname = c_type(mt.elem)
            vtname2 = c_type(mt.val)
            lines.append(f"static inline void {mpre}set({mtname}*, {ktname}, {vtname2});")
            lines.append(f"static inline {mtname} {mpre}clone({mtname});")
            lines.append(f"static inline void {mpre}free({mtname});")
            lines.append(f"static inline {vtname2} {mpre}get_or_abort({mtname}, {ktname});")
            lines.append(f"static inline int {mpre}contains({mtname}, {ktname});")
            lines.append(f"static inline int {mpre}remove({mtname}*, {ktname});")
            lines.append(f"static inline {c_type(T('list', mt.elem))} {mpre}keys({mtname});")
            lines.append(f"static inline {c_type(T('list', mt.val))} {mpre}values({mtname});")
            lines.append(f"static inline int {mpre}eq({mtname}, {mtname});")
            lines.append(f"static void pv_print_{suffix(mt)}({mtname});")
            lines.append(f"static PvStr pv_tostr_{suffix(mt)}({mtname});")
        for rt in sorted(self.result_types.values(), key=type_depth):
            rpre = result_prefix(rt)
            rtname = result_type_name(rt)
            lines.append(f"static inline {rtname} {rpre}ok({c_type(rt.elem)});")
            lines.append(f"static inline {rtname} {rpre}err({c_type(rt.val)});")
            lines.append(f"static inline int {rpre}is_ok({rtname});")
            lines.append(f"static inline {c_type(rt.elem)} {rpre}unwrap_ok({rtname});")
            lines.append(f"static inline {c_type(rt.val)} {rpre}unwrap_err({rtname});")
            lines.append(f"static inline int {rpre}eq({rtname}, {rtname});")
            lines.append(f"static void pv_print_{suffix(rt)}({rtname});")
            lines.append(f"static PvStr pv_tostr_{suffix(rt)}({rtname});")
        for _qual, _info in sorted(self.checker.funcs.items()):
            _fd = _info["node"]
            if not _fd.get("async"):
                continue
            _params, _ret = _fd["sig"]
            _san = san_name(_qual)
            _ps = ", ".join(f"{self._param_ctype(p)} v_p{i}" for i, p in enumerate(_params))
            lines.append(f"static void* pv_task_thread_{_san}(void*);")
            lines.append(f"static PvTask_{_san} pv_task_spawn_{_san}({_ps or 'void'});")
        for qual in sorted(self.checker.classes.keys()):
            cinfo = self.checker.classes[qual]
            lines.append(f"static void pv_print_{suffix(T('class', cls=qual))}({cls_struct(qual)}*);")
            lines.append(f"static PvStr pv_tostr_{suffix(T('class', cls=qual))}({cls_struct(qual)}*);")
            ps = ", ".join(f"{c_type(ft)} v_{fn}" for fn, ft, _d in cinfo["fields_conc"])
            lines.append(f"static {cls_struct(qual)}* pv_new_{san_name(qual)}({ps or 'void'});")
        lines.append("static PvVec_str pv_ssplit(PvStr,PvStr);")
        lines.append("static PvStr pv_sjoin(PvStr,PvVec_str);")
        for qual, info in self.checker.funcs.items():
            fd = info["node"]
            params, ret = fd["sig"]
            ps = ", ".join(f"{self._param_ctype(p)} v_{pname}" for (pname, _a, _l), p in zip(fd["params"], params))
            if fd.get("extern"):
                lines.append(f"{c_type(ret)} {fd['cname']}({ps or 'void'});")
            else:
                lines.append(f"static {c_type(ret)} {fd['cname']}({ps or 'void'});")
        for qual, cinfo in self.checker.classes.items():
            for mname, minfo in cinfo["methods"].items():
                mnode = minfo["node"]
                if mnode.get("tparams"):
                    continue
                params, ret = mnode["sig"]
                ps = ", ".join(f"{self._param_ctype(p)} v_{pname}" for (pname, _a, _l), p in zip(mnode["params"], params))
                lines.append(f"static {c_type(ret)} {mnode['cname']}({ps});")
        for _tq in getattr(self, "thread_wrappers", {}):
            lines.append(f"static void* {self._thr_name(_tq)}(void*);")
        return "\n".join(lines) + "\n"

    def vec_helper_defs(self):
        out = []
        vecs = sorted(self.vec_types.values(), key=type_depth)
        for vt in vecs:
            et = vt.elem
            vtname = c_type(vt)
            etname = c_type(et)
            pre = vec_prefix(et)
            out.append(
                f"static inline {vtname} {pre}from(const {etname}* a, int64_t n) {{\n"
                f"    {vtname} v; v.n = n; v.cap = n; v.d = NULL;\n"
                f"    if (n > 0) {{ v.d = ({etname}*)malloc((size_t)n * sizeof({etname})); memcpy(v.d, a, (size_t)n * sizeof({etname})); }}\n"
                f"    return v;\n}}"
            )
            out.append(
                f"static inline {vtname} {pre}clone({vtname} v) {{\n"
                f"    {vtname} r; r.d = NULL; r.n = 0; r.cap = 0;\n"
                f"    for (int64_t i = 0; i < v.n; i++) {pre}push(&r, {self._clone_elem_expr('v.d[i]', et)});\n"
                f"    return r;\n}}"
            )
            out.append(
                f"static inline void {pre}free({vtname} v) {{\n"
                f"    for (int64_t i = 0; i < v.n; i++) {{ {self._elem_free_stmt('v.d[i]', et)} }}\n"
                f"    free(v.d);\n}}"
            )
            out.append(
                f"static inline void {pre}push({vtname}* v, {etname} x) {{\n"
                f"    if (__builtin_expect(v->n >= v->cap, 0)) {{ int64_t nc = v->cap ? v->cap * 2 : 4; v->d = ({etname}*)realloc(v->d, (size_t)nc * sizeof({etname})); v->cap = nc; }}\n"
                f"    v->d[v->n++] = x;\n}}"
            )
            out.append(
                f"static inline void {pre}reserve({vtname}* v, int64_t want) {{\n"
                f"    if (want > v->cap) {{ v->d = ({etname}*)realloc(v->d, (size_t)want * sizeof({etname})); v->cap = want; }}\n}}"
            )
            out.append(
                f"static inline {etname} {pre}get({vtname} v, int64_t i) {{\n"
                f"    if (i < 0) i += v.n;\n"
                f"    if (__builtin_expect((uint64_t)i >= (uint64_t)v.n, 0)) pv_bounds_fail(\"list index out of range\");\n"
                f"    return v.d[i];\n}}"
            )
            out.append(
                f"static inline void {pre}set({vtname} v, int64_t i, {etname} x) {{\n"
                f"    if (i < 0) i += v.n;\n"
                f"    if (__builtin_expect((uint64_t)i >= (uint64_t)v.n, 0)) pv_bounds_fail(\"list index out of range\");\n"
                f"    v.d[i] = x;\n}}"
            )
            out.append(
                f"static inline {vtname} {pre}cat({vtname} a, {vtname} b) {{\n"
                f"    {vtname} v; v.n = a.n + b.n; v.cap = v.n; v.d = NULL;\n"
                f"    if (v.n > 0) {{ v.d = ({etname}*)malloc((size_t)v.n * sizeof({etname})); if (a.n > 0) memcpy(v.d, a.d, (size_t)a.n * sizeof({etname})); if (b.n > 0) memcpy(v.d + a.n, b.d, (size_t)b.n * sizeof({etname})); }}\n"
                f"    return v;\n}}"
            )
            eqexpr = self._elem_eq("a.d[i]", "b.d[i]", et)
            out.append(
                f"static inline int {pre}eq({vtname} a, {vtname} b) {{\n"
                f"    if (a.n != b.n) return 0;\n"
                f"    for (int64_t i = 0; i < a.n; i++) {{ if (!({eqexpr})) return 0; }}\n"
                f"    return 1;\n}}"
            )
            if et.kind in ("int", "float", "bool", "str"):
                cmpfn = f"pv_vec_cmp_{suffix(et)}"
                if et.kind == "str":
                    cmpexpr = "return pv_scmp(*(const PvStr*)a, *(const PvStr*)b);"
                else:
                    cmpexpr = (f"return (*(const {etname}*)a > *(const {etname}*)b)"
                               f" - (*(const {etname}*)a < *(const {etname}*)b);")
                out.append(f"static int {cmpfn}(const void* a, const void* b) {{ {cmpexpr} }}")
                out.append(
                    f"static inline {vtname} {pre}sort({vtname} v) {{\n"
                    f"    {vtname} r = {pre}from(v.d, v.n);\n"
                    f"    if (r.n > 1) qsort(r.d, (size_t)r.n, sizeof({etname}), {cmpfn});\n"
                    f"    return r;\n}}"
                )
                eqx = self._elem_eq("v.d[i]", "x", et)
                out.append(
                    f"static inline int64_t {pre}indexof({vtname} v, {etname} x) {{\n"
                    f"    for (int64_t i = 0; i < v.n; i++) {{ if ({eqx}) return i; }}\n"
                    f"    return -1;\n}}"
                )
            if et.kind in ("int", "float"):
                zero = "0" if et.kind == "int" else "0.0"
                out.append(
                    f"static inline {etname} {pre}sum({vtname} v) {{\n"
                    f"    {etname} s = {zero};\n"
                    f"    for (int64_t i = 0; i < v.n; i++) s += v.d[i];\n"
                    f"    return s;\n}}"
                )
                out.append(
                    f"static inline {etname} {pre}min({vtname} v) {{\n"
                    f"    if (v.n == 0) return {zero};\n"
                    f"    {etname} m = v.d[0];\n"
                    f"    for (int64_t i = 1; i < v.n; i++) if (v.d[i] < m) m = v.d[i];\n"
                    f"    return m;\n}}"
                )
                out.append(
                    f"static inline {etname} {pre}max({vtname} v) {{\n"
                    f"    if (v.n == 0) return {zero};\n"
                    f"    {etname} m = v.d[0];\n"
                    f"    for (int64_t i = 1; i < v.n; i++) if (v.d[i] > m) m = v.d[i];\n"
                    f"    return m;\n}}"
                )
                out.append(
                    f"static inline int64_t {pre}binary({vtname} v, {etname} x) {{\n"
                    f"    int64_t lo = 0, hi = v.n - 1;\n"
                    f"    while (lo <= hi) {{ int64_t mid = lo + (hi - lo) / 2;\n"
                    f"        if (v.d[mid] == x) return mid;\n"
                    f"        if (v.d[mid] < x) lo = mid + 1; else hi = mid - 1; }}\n"
                    f"    return -1;\n}}"
                )
            if et.kind == "float":
                out.append(
                    f"static inline double {pre}mean({vtname} v) {{\n"
                    f"    if (v.n == 0) return 0.0;\n"
                    f"    return {pre}sum(v) / (double)v.n;\n}}"
                )
                out.append(
                    f"static inline {vtname} {pre}vadd({vtname} a, {vtname} b) {{\n"
                    f"    if (a.n != b.n) pv_bounds_fail(\"simd operands must have the same length\");\n"
                    f"    {vtname} r; r.n = a.n; r.cap = a.n; r.d = NULL;\n"
                    f"    if (a.n > 0) {{ r.d = (double*)malloc((size_t)a.n * sizeof(double)); pv_simd_vadd(a.d, b.d, r.d, a.n); }}\n"
                    f"    return r;\n}}"
                )
                out.append(
                    f"static inline {vtname} {pre}vmul({vtname} a, {vtname} b) {{\n"
                    f"    if (a.n != b.n) pv_bounds_fail(\"simd operands must have the same length\");\n"
                    f"    {vtname} r; r.n = a.n; r.cap = a.n; r.d = NULL;\n"
                    f"    if (a.n > 0) {{ r.d = (double*)malloc((size_t)a.n * sizeof(double)); pv_simd_vmul(a.d, b.d, r.d, a.n); }}\n"
                    f"    return r;\n}}"
                )
                out.append(
                    f"static inline {vtname} {pre}vadd_scalar({vtname} a, double s) {{\n"
                    f"    {vtname} r; r.n = a.n; r.cap = a.n; r.d = NULL;\n"
                    f"    if (a.n > 0) {{ r.d = (double*)malloc((size_t)a.n * sizeof(double)); pv_simd_vadd_scalar(a.d, s, r.d, a.n); }}\n"
                    f"    return r;\n}}"
                )
                out.append(
                    f"static inline {vtname} {pre}vmul_scalar({vtname} a, double s) {{\n"
                    f"    {vtname} r; r.n = a.n; r.cap = a.n; r.d = NULL;\n"
                    f"    if (a.n > 0) {{ r.d = (double*)malloc((size_t)a.n * sizeof(double)); pv_simd_vmul_scalar(a.d, s, r.d, a.n); }}\n"
                    f"    return r;\n}}"
                )
                out.append(
                    f"static inline double {pre}vdot({vtname} a, {vtname} b) {{\n"
                    f"    if (a.n != b.n) pv_bounds_fail(\"simd operands must have the same length\");\n"
                    f"    double s = 0.0;\n"
                    f"    s = pv_simd_vdot(a.d, b.d, a.n);\n"
                    f"    return s;\n}}"
                )
                out.append(
                    f"static inline double {pre}vsum({vtname} v) {{\n"
                    f"    double s = 0.0;\n"
                    f"    for (int64_t i = 0; i < v.n; i++) s += v.d[i];\n"
                    f"    return s;\n}}"
                )
                out.append(
                    f"static inline double {pre}vmin({vtname} v) {{\n"
                    f"    if (v.n == 0) return 0.0;\n"
                    f"    double m = v.d[0];\n"
                    f"    for (int64_t i = 1; i < v.n; i++) if (v.d[i] < m) m = v.d[i];\n"
                    f"    return m;\n}}"
                )
                out.append(
                    f"static inline double {pre}vmax({vtname} v) {{\n"
                    f"    if (v.n == 0) return 0.0;\n"
                    f"    double m = v.d[0];\n"
                    f"    for (int64_t i = 1; i < v.n; i++) if (v.d[i] > m) m = v.d[i];\n"
                    f"    return m;\n}}"
                )
            out.append(
                f"static inline {etname} {pre}pop({vtname}* v) {{\n"
                f"    if (v->n == 0) pv_bounds_fail(\"pop from empty list\");\n"
                f"    return v->d[--v->n];\n}}"
            )
            out.append(
                f"static inline void {pre}insert({vtname}* v, int64_t i, {etname} x) {{\n"
                f"    if (i < 0) i += v->n;\n"
                f"    if (i < 0) i = 0;\n"
                f"    if (i > v->n) i = v->n;\n"
                f"    if (v->n >= v->cap) {{ int64_t nc = v->cap ? v->cap * 2 : 4; v->d = ({etname}*)realloc(v->d, (size_t)nc * sizeof({etname})); v->cap = nc; }}\n"
                f"    memmove(v->d + i + 1, v->d + i, (size_t)(v->n - i) * sizeof({etname}));\n"
                f"    v->d[i] = x; v->n++;\n}}"
            )
            eqx = self._elem_eq("v->d[i]", "x", et)
            out.append(
                f"static inline int {pre}remove({vtname}* v, {etname} x) {{\n"
                f"    for (int64_t i = 0; i < v->n; i++) {{ if ({eqx}) {{ memmove(v->d + i, v->d + i + 1, (size_t)(v->n - i - 1) * sizeof({etname})); v->n--; return 1; }} }}\n"
                f"    return 0;\n}}"
            )
            if et.kind in ("int", "float", "bool", "str"):
                out.append(
                    f"static inline int64_t {pre}count({vtname} v, {etname} x) {{\n"
                    f"    int64_t c = 0;\n"
                    f"    for (int64_t i = 0; i < v.n; i++) {{ if ({self._elem_eq('v.d[i]', 'x', et)}) c++; }}\n"
                    f"    return c;\n}}"
                )
            out.append(
                f"static inline {vtname} {pre}slice({vtname} v, int64_t lo, int64_t hi, int64_t step, int has_lo, int has_hi) {{\n"
                f"    if (step == 0) pv_bounds_fail(\"slice step cannot be zero\");\n"
                f"    int64_t n = v.n, start, stop;\n"
                f"    if (step > 0) {{\n"
                f"        start = has_lo ? lo : 0; stop = has_hi ? hi : n;\n"
                f"        if (start < 0) start += n; if (stop < 0) stop += n;\n"
                f"        if (start < 0) start = 0; if (start > n) start = n;\n"
                f"        if (stop < 0) stop = 0; if (stop > n) stop = n;\n"
                f"    }} else {{\n"
                f"        start = has_lo ? lo : n - 1; stop = has_hi ? hi : -1;\n"
                f"        if (start < 0) start += n; if (has_hi && stop < 0) stop += n;\n"
                f"        if (start >= n) start = n - 1; if (start < -1) start = -1;\n"
                f"        if (stop >= n) stop = n - 1; if (stop < -1) stop = -1;\n"
                f"    }}\n"
                f"    {vtname} r; r.d = NULL; r.n = 0; r.cap = 0;\n"
                f"    if (step > 0) {{ for (int64_t i = start; i < stop; i += step) {pre}push(&r, v.d[i]); }}\n"
                f"    else {{ for (int64_t i = start; i > stop; i += step) {{ if (i < 0 || i >= n) break; {pre}push(&r, v.d[i]); }} }}\n"
                f"    return r;\n}}"
            )
            out.append(
                f"static void pv_print_{suffix(vt)}({vtname} v) {{\n"
                f"    putchar('[');\n"
                f"    for (int64_t i = 0; i < v.n; i++) {{ if (i) fputs(\", \", stdout); {print_fn(et)}(v.d[i]); }}\n"
                f"    putchar(']');\n}}"
            )
            out.append(
                f"static PvStr pv_tostr_{suffix(vt)}({vtname} v) {{\n"
                f"    PvStr r = (PvStr){{\"[\", 1}};\n"
                f"    for (int64_t i = 0; i < v.n; i++) {{ if (i) r = pv_scat(r, (PvStr){{\", \", 2}}); r = pv_scat(r, {tostr_fn(et)}(v.d[i])); }}\n"
                f"    return pv_scat(r, (PvStr){{\"]\", 1}});\n}}"
            )
        return "\n".join(out) + "\n"

    def _elem_eq(self, a, b, et):
        if et.kind == "str":
            return f"pv_scmp({a}, {b}) == 0"
        if et.kind == "list":
            return f"{vec_prefix(et.elem)}eq({a}, {b})"
        if et.kind == "dict":
            return f"{map_prefix(et)}eq({a}, {b})"
        if et.kind == "result":
            return f"{result_prefix(et)}eq({a}, {b})"
        return f"({a} == {b})"

    def _map_hash_expr(self, kt, keyexpr):
        if kt.kind == "str":
            return f"pv_fnv1a({keyexpr})"
        if kt.kind == "int":
            return f"pv_hash_i64({keyexpr})"
        if kt.kind == "float":
            return f"pv_hash_f64({keyexpr})"
        if kt.kind == "bool":
            return f"((uint64_t)({keyexpr}) + 0x9e3779b97f4a7c15ULL)"
        if kt.kind == "class":
            return f"((uint64_t)(uintptr_t)({keyexpr}))"
        return f"pv_hash_i64((int64_t)({keyexpr}))"

    def map_helper_defs(self):
        out = []
        for mt in sorted(self.map_types.values(), key=type_depth):
            pre = map_prefix(mt)
            mtname = map_type_name(mt)
            kt = mt.elem
            vt = mt.val
            ktname = c_type(kt)
            vtname = c_type(vt)
            eqk = self._elem_eq("m->keys[idx]", "k", kt)
            eqk_v = self._elem_eq("m.keys[idx]", "k", kt)
            out.append(
                f"static inline void {pre}set({mtname}* m, {ktname} k, {vtname} v) {{\n"
                f"    if (m->cap == 0 || (m->n + 1) * 10 > m->cap * 7) {{\n"
                f"        int64_t ncap = m->cap ? m->cap * 2 : 16;\n"
                f"        {ktname}* nk = ({ktname}*)malloc((size_t)ncap * sizeof({ktname}));\n"
                f"        {vtname}* nv = ({vtname}*)malloc((size_t)ncap * sizeof({vtname}));\n"
                f"        unsigned char* nu = (unsigned char*)calloc((size_t)ncap, 1);\n"
                f"        for (int64_t i = 0; i < m->cap; i++) {{\n"
                f"            if (m->used[i] != 1) continue;\n"
                f"            uint64_t h = {self._map_hash_expr(kt, 'm->keys[i]')};\n"
                f"            int64_t idx = (int64_t)(h & (uint64_t)(ncap - 1));\n"
                f"            while (nu[idx]) idx = (idx + 1) & (ncap - 1);\n"
                f"            nk[idx] = m->keys[i]; nv[idx] = m->vals[i]; nu[idx] = 1;\n"
                f"        }}\n"
                f"        free(m->keys); free(m->vals); free(m->used);\n"
                f"        m->keys = nk; m->vals = nv; m->used = nu; m->cap = ncap;\n"
                f"    }}\n"
                f"    uint64_t h = {self._map_hash_expr(kt, 'k')};\n"
                f"    int64_t mask = m->cap - 1;\n"
                f"    int64_t idx = (int64_t)(h & (uint64_t)mask);\n"
                f"    int64_t tomb = -1;\n"
                f"    for (;;) {{\n"
                f"        if (m->used[idx] == 0) {{ if (tomb >= 0) idx = tomb; m->keys[idx] = k; m->vals[idx] = v; m->used[idx] = 1; m->n++; return; }}\n"
                f"        if (m->used[idx] == 2 && tomb < 0) tomb = idx;\n"
                f"        if (m->used[idx] == 1 && ({eqk})) {{ m->vals[idx] = v; return; }}\n"
                f"        idx = (idx + 1) & mask;\n"
                f"    }}\n}}"
            )
            out.append(
                f"static inline {mtname} {pre}clone({mtname} m) {{\n"
                f"    {mtname} r = {{0, 0, 0, 0, 0}};\n"
                f"    for (int64_t i = 0; i < m.cap; i++) if (m.used[i] == 1) {pre}set(&r, {self._clone_elem_expr('m.keys[i]', kt)}, {self._clone_elem_expr('m.vals[i]', vt)});\n"
                f"    return r;\n}}"
            )
            out.append(
                f"static inline void {pre}free({mtname} m) {{\n"
                f"    for (int64_t i = 0; i < m.cap; i++) if (m.used[i] == 1) {{ {self._elem_free_stmt('m.keys[i]', kt)} {self._elem_free_stmt('m.vals[i]', vt)} }}\n"
                f"    free(m.keys); free(m.vals); free(m.used);\n}}"
            )
            out.append(
                f"static inline {vtname} {pre}get_or_abort({mtname} m, {ktname} k) {{\n"
                f"    if (m.cap == 0) pv_bounds_fail(\"dict key not found\");\n"
                f"    uint64_t h = {self._map_hash_expr(kt, 'k')};\n"
                f"    int64_t mask = m.cap - 1;\n"
                f"    int64_t idx = (int64_t)(h & (uint64_t)mask);\n"
                f"    for (;;) {{\n"
                f"        if (m.used[idx] == 0) pv_bounds_fail(\"dict key not found\");\n"
                f"        if (m.used[idx] == 1 && ({eqk_v})) return m.vals[idx];\n"
                f"        idx = (idx + 1) & mask;\n"
                f"    }}\n}}"
            )
            out.append(
                f"static inline int {pre}contains({mtname} m, {ktname} k) {{\n"
                f"    if (m.cap == 0) return 0;\n"
                f"    uint64_t h = {self._map_hash_expr(kt, 'k')};\n"
                f"    int64_t mask = m.cap - 1;\n"
                f"    int64_t idx = (int64_t)(h & (uint64_t)mask);\n"
                f"    for (;;) {{\n"
                f"        if (m.used[idx] == 0) return 0;\n"
                f"        if (m.used[idx] == 1 && ({eqk_v})) return 1;\n"
                f"        idx = (idx + 1) & mask;\n"
                f"    }}\n}}"
            )
            out.append(
                f"static inline int {pre}remove({mtname}* m, {ktname} k) {{\n"
                f"    if (m->cap == 0) return 0;\n"
                f"    uint64_t h = {self._map_hash_expr(kt, 'k')};\n"
                f"    int64_t mask = m->cap - 1;\n"
                f"    int64_t idx = (int64_t)(h & (uint64_t)mask);\n"
                f"    for (;;) {{\n"
                f"        if (m->used[idx] == 0) return 0;\n"
                f"        if (m->used[idx] == 1 && ({eqk})) {{ m->used[idx] = 2; m->n--; return 1; }}\n"
                f"        idx = (idx + 1) & mask;\n"
                f"    }}\n}}"
            )
            out.append(
                f"static inline {c_type(T('list', kt))} {pre}keys({mtname} m) {{\n"
                f"    {c_type(T('list', kt))} r; r.d = NULL; r.n = 0; r.cap = 0;\n"
                f"    for (int64_t i = 0; i < m.cap; i++) if (m.used[i] == 1) {vec_prefix(kt)}push(&r, m.keys[i]);\n"
                f"    return r;\n}}"
            )
            out.append(
                f"static inline {c_type(T('list', vt))} {pre}values({mtname} m) {{\n"
                f"    {c_type(T('list', vt))} r; r.d = NULL; r.n = 0; r.cap = 0;\n"
                f"    for (int64_t i = 0; i < m.cap; i++) if (m.used[i] == 1) {vec_prefix(vt)}push(&r, m.vals[i]);\n"
                f"    return r;\n}}"
            )
            out.append(
                f"static inline int {pre}eq({mtname} a, {mtname} b) {{\n"
                f"    if (a.n != b.n) return 0;\n"
                f"    for (int64_t i = 0; i < a.cap; i++) {{ if (a.used[i] == 1 && !{pre}contains(b, a.keys[i])) return 0; }}\n"
                f"    return 1;\n}}"
            )
            out.append(
                f"static void pv_print_{suffix(mt)}({mtname} m) {{\n"
                f"    putchar('{{');\n"
                f"    int first = 1;\n"
                f"    for (int64_t i = 0; i < m.cap; i++) {{\n"
                f"        if (m.used[i] != 1) continue;\n"
                f"        if (!first) fputs(\", \", stdout);\n"
                f"        first = 0;\n"
                f"        {print_fn(kt)}(m.keys[i]);\n"
                f"        fputs(\": \", stdout);\n"
                f"        {print_fn(vt)}(m.vals[i]);\n"
                f"    }}\n"
                f"    putchar('}}');\n}}"
            )
            out.append(
                f"static PvStr pv_tostr_{suffix(mt)}({mtname} m) {{\n"
                f"    PvStr r = (PvStr){{\"{{\", 1}};\n"
                f"    int first = 1;\n"
                f"    for (int64_t i = 0; i < m.cap; i++) {{\n"
                f"        if (m.used[i] != 1) continue;\n"
                f"        if (!first) r = pv_scat(r, (PvStr){{\", \", 2}});\n"
                f"        first = 0;\n"
                f"        r = pv_scat(r, {tostr_fn(kt)}(m.keys[i]));\n"
                f"        r = pv_scat(r, (PvStr){{\": \", 2}});\n"
                f"        r = pv_scat(r, {tostr_fn(vt)}(m.vals[i]));\n"
                f"    }}\n"
                f"    return pv_scat(r, (PvStr){{\"typeof_placeholder\", 1}});\n}}".replace("typeof_placeholder", "}")
            )
        return "\n".join(out) + "\n"

    def enum_helper_defs(self):
        out = []
        for qual in sorted(self.checker.enums.keys()):
            einfo = self.checker.enums[qual]
            etname = f"PvEnum_{san_name(qual)}"
            short = qual.split(".")[-1]
            # equality
            lines = [f"static int pv_enum_{san_name(qual)}_eq({etname} a, {etname} b) {{",
                     "    if (a.tag != b.tag) return 0;"]
            for idx, (vname, fields) in enumerate(einfo["variants"]):
                for fname, fty in fields:
                    eq = self._elem_eq(f"a.u.v{idx}.{fname}", f"b.u.v{idx}.{fname}", fty)
                    lines.append(f"    if (a.tag == {idx} && !({eq})) return 0;")
            lines.append("    return 1;")
            lines.append("}")
            out.append("\n".join(lines))
            # print helper
            lines = [f"static void pv_print_enum_{san_name(qual)}({etname} v) {{",
                     "    switch (v.tag) {"]
            for idx, (vname, fields) in enumerate(einfo["variants"]):
                if fields:
                    fargs = ", ".join(f"{fn}=" for fn, _t in fields)
                    lines.append(f"        case {idx}: fputs(\"{short}.{vname}(\", stdout);")
                    for fi, (fname, fty) in enumerate(fields):
                        if fi:
                            lines.append("            fputs(\", \", stdout);")
                        lines.append(f"            fputs(\"{fname}=\", stdout); {print_fn(fty)}(v.u.v{idx}.{fname});")
                    lines.append("            fputc(')', stdout); break;")
                else:
                    lines.append(f"        case {idx}: fputs(\"{short}.{vname}\", stdout); break;")
            lines.append("        default: fputs(\"<unknown variant>\", stdout); break;")
            lines.append("    }")
            lines.append("}")
            out.append("\n".join(lines))
            # tostr helper via builder (buffer intentionally leaked per call via build copy is freed below)
            lines = [f"static PvStr pv_tostr_enum_{san_name(qual)}({etname} v) {{",
                     f"    PvBuilder b = {{0,0,0}};",
                     "    switch (v.tag) {"]
            for idx, (vname, fields) in enumerate(einfo["variants"]):
                if fields:
                    lines.append(f"        case {idx}: pv_sb_push(&b, (PvStr){{\"{short}.{vname}(\", {len(short)+len(vname)+2}}});")
                    for fi, (fname, fty) in enumerate(fields):
                        if fi:
                            lines.append("            pv_sb_push(&b, (PvStr){\", \", 2});")
                        lines.append(f"            pv_sb_push(&b, (PvStr){{\"{fname}=\", {len(fname)+1}}}); (void)0;")
                        lines.append(f"            {{ PvStr _pv_tf = {tostr_fn(fty)}(v.u.v{idx}.{fname}); pv_sb_push(&b, _pv_tf); pv_str_decref(_pv_tf); }}")
                    lines.append("            pv_sb_push(&b, (PvStr){\")\", 1}); break;")
                else:
                    lines.append(f"        case {idx}: pv_sb_push(&b, (PvStr){{\"{short}.{vname}\", {len(short)+len(vname)+1}}}); break;")
            lines.append("        default: pv_sb_push(&b, (PvStr){\"<unknown>\", 9}); break;")
            lines.append("    }")
            lines.append("    PvStr r = pv_sb_build(b); free(b.p); return r;")
            lines.append("}")
            out.append("\n".join(lines))
        return "\n".join(out) + ("\n" if out else "")

    def trait_helper_defs(self):
        out = []
        for qual in sorted(self.checker.traits.keys()):
            ttname = f"PvTrait_{san_name(qual)}"
            impls = self.checker.trait_impls.get(qual, [])
            lines = [f"static void pv_print_trait_{san_name(qual)}({ttname} v) {{",
                     "    switch (v.tag) {"]
            for idx, cq in enumerate(impls):
                lines.append(f"        case {idx}: {print_fn(T('class', cls=cq))}(({cls_struct(cq)}*)v.obj); break;")
            lines.append("        default: fputs(\"<trait: none>\", stdout); break;")
            lines.append("    }")
            lines.append("}")
            out.append("\n".join(lines))
            lines = [f"static PvStr pv_tostr_trait_{san_name(qual)}({ttname} v) {{",
                     "    switch (v.tag) {"]
            for idx, cq in enumerate(impls):
                lines.append(f"        case {idx}: return {tostr_fn(T('class', cls=cq))}(({cls_struct(cq)}*)v.obj);")
            lines.append("        default: return pv_scopy(\"<trait: none>\", 13);")
            lines.append("    }")
            lines.append("}")
            out.append("\n".join(lines))
        return "\n".join(out) + ("\n" if out else "")

    def class_helper_defs(self):
        out = []
        for qual in sorted(self.checker.classes.keys()):
            cinfo = self.checker.classes[qual]
            short = qual.split(".")[-1]
            sname = cls_struct(qual)
            fields = cinfo["fields_conc"]
            # print
            lines = [f"static void pv_print_{suffix(T('class', cls=qual))}({sname}* o) {{"]
            lines.append(f"    if (!o) {{ fputs(\"None\", stdout); return; }}")
            lines.append(f"    fputs(\"{c_escape(short)}(\", stdout);")
            for i, (fname, ft, _d) in enumerate(fields):
                if i:
                    lines.append("    fputs(\", \", stdout);")
                lines.append(f"    fputs(\"{c_escape(fname)}=\", stdout);")
                lines.append(f"    {print_fn(ft)}(o->{fname});")
            lines.append("    putchar(')');")
            lines.append("}")
            out.append("\n".join(lines))
            # tostr
            lines = [f"static PvStr pv_tostr_{suffix(T('class', cls=qual))}({sname}* o) {{"]
            lines.append("    if (!o) return (PvStr){\"None\", 4};")
            lines.append(f"    PvStr r = pv_slit(\"{c_escape(short)}(\");")
            for i, (fname, ft, _d) in enumerate(fields):
                if i:
                    lines.append("    r = pv_scat(r, (PvStr){\", \", 2});")
                lines.append(f"    r = pv_scat(r, pv_slit(\"{c_escape(fname)}=\"));")
                lines.append(f"    r = pv_scat(r, {tostr_fn(ft)}(o->{fname}));")
            lines.append("    return pv_scat(r, (PvStr){\")\", 1});")
            lines.append("}")
            out.append("\n".join(lines))
            # constructor
            ps = ", ".join(f"{c_type(ft)} v_{fn}" for fn, ft, _d in fields)
            lines = [f"static {sname}* pv_new_{san_name(qual)}({ps or 'void'}) {{"]
            lines.append(f"    {sname}* o = ({sname}*)malloc(sizeof({sname}));")
            for fn, _ft, _d in fields:
                lines.append(f"    o->{fn} = v_{fn};")
            lines.append("    return o;")
            lines.append("}")
            out.append("\n".join(lines))
        return "\n".join(out) + "\n"

    def task_helper_defs(self):
        out = []
        for _qual, _info in sorted(self.checker.funcs.items()):
            _fd = _info["node"]
            if not _fd.get("async"):
                continue
            _params, _ret = _fd["sig"]
            _san = san_name(_qual)
            _callargs = ", ".join(f"b->p{i}" for i in range(len(_params)))
            _real = _fd["cname"]
            if _ret.kind == "void":
                out.append(
                    f"static void* pv_task_thread_{_san}(void* data) {{\n"
                    f"    PvTaskBox_{_san}* b = (PvTaskBox_{_san}*)((PvThrBox*)data)->data;\n"
                    f"    (void){_real}({_callargs});\n"
                    f"    b->done = 1;\n"
                    f"    free(data);\n"
                    f"    return NULL;\n}}"
                )
            else:
                out.append(
                    f"static void* pv_task_thread_{_san}(void* data) {{\n"
                    f"    PvTaskBox_{_san}* b = (PvTaskBox_{_san}*)((PvThrBox*)data)->data;\n"
                    f"    b->result = {_real}({_callargs});\n"
                    f"    b->done = 1;\n"
                    f"    free(data);\n"
                    f"    return NULL;\n}}"
                )
            _ps = ", ".join(f"{self._param_ctype(p)} v_p{i}" for i, p in enumerate(_params))
            _assigns = "".join(f"    b->p{i} = v_p{i};\n" for i in range(len(_params)))
            out.append(
                f"static PvTask_{_san} pv_task_spawn_{_san}({_ps or 'void'}) {{\n"
                f"    PvTaskBox_{_san}* b = (PvTaskBox_{_san}*)malloc(sizeof(PvTaskBox_{_san}));\n"
                + _assigns +
                f"    b->done = 0; b->refs = 1; b->scoped = 0;\n"
                f"#ifndef __wasi__\n"
                f"    PvTask_{_san} t; t.box = b; t.tid = pv_thread_start(pv_task_thread_{_san}, b); if (t.tid < 0) {{ {'(void)' if _ret.kind == 'void' else 'b->result = '}{_real}({_callargs}); b->done = 1; }} pv_scope_register(t.tid, &b->done, b); return t;\n"
                f"#else\n"
                + (f"    (void){_real}({_callargs});\n" if _ret.kind == "void" else f"    b->result = {_real}({_callargs});\n")
                + f"    b->done = 1;\n"
                f"    pv_scope_register(-1, &b->done, b);\n"
                f"    PvTask_{_san} t; t.box = b; t.tid = -1; return t;\n"
                f"#endif\n}}"
            )
        return "\n".join(out) + "\n" if out else ""

    def result_helper_defs(self):
        out = []
        for rt in sorted(self.result_types.values(), key=type_depth):
            pre = result_prefix(rt)
            rtname = result_type_name(rt)
            et = rt.elem
            vt = rt.val
            out.append(f"static inline {rtname} {pre}ok({c_type(et)} v) {{ {rtname} r; r.tag = 1; r.u.ok = v; return r; }}")
            out.append(f"static inline {rtname} {pre}err({c_type(vt)} v) {{ {rtname} r; r.tag = 0; r.u.err = v; return r; }}")
            out.append(f"static inline int {pre}is_ok({rtname} r) {{ return r.tag != 0; }}")
            out.append(f"static inline {c_type(et)} {pre}unwrap_ok({rtname} r) {{ if (!r.tag) pv_bounds_fail(\"ok() called on Err\"); return r.u.ok; }}")
            out.append(f"static inline {c_type(vt)} {pre}unwrap_err({rtname} r) {{ if (r.tag) pv_bounds_fail(\"err() called on Ok\"); return r.u.err; }}")
            okeq = self._elem_eq("a.u.ok", "b.u.ok", et)
            erreq = self._elem_eq("a.u.err", "b.u.err", vt)
            out.append(
                f"static inline int {pre}eq({rtname} a, {rtname} b) {{\n"
                f"    if (a.tag != b.tag) return 0;\n"
                f"    return a.tag ? ({okeq}) : ({erreq});\n}}"
            )
            out.append(
                f"static void pv_print_{suffix(rt)}({rtname} r) {{\n"
                f"    if (r.tag) {{ fputs(\"Ok(\", stdout); {print_fn(et)}(r.u.ok); }} else {{ fputs(\"Err(\", stdout); {print_fn(vt)}(r.u.err); }}\n"
                f"    putchar(')');\n}}"
            )
            out.append(
                f"static PvStr pv_tostr_{suffix(rt)}({rtname} r) {{\n"
                f"    if (r.tag) return pv_scat(pv_slit(\"Ok(\"), pv_scat({tostr_fn(et)}(r.u.ok), pv_slit(\")\")));\n"
                f"    return pv_scat(pv_slit(\"Err(\"), pv_scat({tostr_fn(vt)}(r.u.err), pv_slit(\")\")));\n}}"
            )
        return "\n".join(out) + "\n" if out else ""

    def split_join_defs(self):
        return r'''
static PvVec_str pv_ssplit(PvStr s, PvStr sep) {
    PvVec_str v; v.d = NULL; v.n = 0; v.cap = 0;
    if (sep.n == 0) { pv_vec_str_push(&v, pv_scopy(s.p, s.n)); return v; }
    int64_t start = 0;
    for (int64_t i = 0; i + sep.n <= s.n; i++) {
        if (memcmp(s.p + i, sep.p, (size_t)sep.n) == 0) {
            pv_vec_str_push(&v, pv_scopy(s.p + start, i - start));
            i += sep.n - 1; start = i + 1;
        }
    }
    pv_vec_str_push(&v, pv_scopy(s.p + start, s.n - start));
    return v;
}
static PvStr pv_sjoin(PvStr sep, PvVec_str xs) {
    PvStr r = (PvStr){0,0};
    for (int64_t i = 0; i < xs.n; i++) {
        if (i) r = pv_scat(r, sep);
        r = pv_scat(r, xs.d[i]);
    }
    return r;
}
'''

    # -- expressions ---------------------------------------------------------

    def gen_expr(self, e):
        k = e["k"]
        ty = self.node_ty(e)
        if k == "int":
            v = e["val"]
            if v < -(2 ** 63) or v > 2 ** 63 - 1:
                raise PvError("integer literal out of signed 64-bit range", e["line"])
            return str(v), ty
        if k == "float":
            r = repr(e["val"])
            if "e" not in r and "E" not in r and "." not in r:
                r += ".0"
            return r, ty
        if k == "bool":
            return ("1" if e["val"] else "0"), ty
        if k == "str":
            raw = e["val"].encode("utf-8")
            return f'((PvStr){{"{c_escape(e["val"])}", {len(raw)}}})', ty
        if k == "fstr":
            # Build via PvBuilder so intermediate parts are freed (a scat
            # chain leaked one allocation per part per evaluation).
            uid = self.counter
            self.counter += 1
            bname = f"_pv_fb{uid}"
            rname = f"_pv_fr{uid}"
            stmts = ["PvBuilder " + bname + " = {0,0,0};"]
            for part in e["parts"]:
                if isinstance(part, str):
                    raw = part.encode("utf-8")
                    lit = '((PvStr){"' + c_escape(part) + '", ' + str(len(raw)) + '})'
                    stmts.append(f"pv_sb_push(&{bname}, {lit});")
                else:
                    pc, pt = self.gen_expr(part)
                    if self._is_temp_owned(part, pt):
                        _ptmp = self.fresh("ft")
                        stmts.append(f"{c_type(deref(pt))} {_ptmp} = {pc};")
                        pc = _ptmp
                    else:
                        _ptmp = None
                    tmp = self.fresh("fp")
                    stmts.append(f"PvStr {tmp} = {tostr_fn(pt)}({pc});")
                    stmts.append(f"pv_sb_push(&{bname}, {tmp});")
                    stmts.append(f"pv_str_decref({tmp});")
                    if _ptmp is not None:
                        stmts.append(self._elem_free_stmt(_ptmp, pt))
            stmts.append(f"PvStr {rname} = pv_sb_build({bname});")
            stmts.append(f"free({bname}.p);")
            stmts.append(f"{rname};")
            return "({ " + " ".join(stmts) + " })", ty
        if k == "name":
            if e["id"] in self.cur_ptr_params:
                return f"(*v_{e['id']})", ty
            return f"v_{e['id']}", ty
        if k == "dictlit":
            tmp = self.fresh("d")
            if not e["pairs"]:
                return zero_expr(ty), ty
            stmts = []
            for kk, vv in e["pairs"]:
                kc, _kt = self.gen_expr(kk)
                vc, _vt = self.gen_expr(vv)
                kc = self._copy_for_assign(kc, _kt, kk)
                vc = self._copy_for_assign(vc, _vt, vv)
                kc = self._retain_if_borrowed_str(kc, _kt, kk)
                vc = self._retain_if_borrowed_str(vc, _vt, vv)
                stmts.append(f"{map_prefix(ty)}set(&{tmp}, {kc}, {vc});")
            body = "\n".join(stmts)
            return f"({{ {c_type(ty)} {tmp} = {zero_expr(ty)};\n{body}\n{tmp}; }})", ty
        if k == "compr":
            uid = self.counter
            self.counter += 1
            tmp = f"_pv_c{uid}"
            lines = [f"({{ {c_type(ty)} {tmp} = {zero_expr(ty)};"]
            ec_code, _et2 = self.gen_expr(e["expr"])
            ec_code = self._copy_for_assign(ec_code, _et2, e["expr"])
            ec_code = self._retain_if_borrowed_str(ec_code, _et2, e["expr"])
            cond_code = None
            if e.get("cond") is not None:
                cond_code = self.gen_expr(e["cond"])[0]
            push = (f"if (({cond_code}) != 0) " if cond_code else "") + f"{vec_prefix(ty.elem)}push(&{tmp}, {ec_code});"
            it = e["it"]
            if it["k"] == "call" and it["fn"]["k"] == "name" and it["fn"]["id"] == "range":
                codes = [self.gen_expr(a)[0] for a in it["args"]]
                if len(codes) == 1:
                    lo, hi, step = "0", codes[0], "1"
                elif len(codes) == 2:
                    lo, hi, step = codes[0], codes[1], "1"
                else:
                    lo, hi, step = codes[0], codes[1], codes[2]
                lines.append(f"int64_t _pv_lo{uid} = {lo}; int64_t _pv_hi{uid} = {hi}; int64_t _pv_step{uid} = {step};")
                lines.append(f"if (_pv_step{uid} == 0) pv_bounds_fail(\"range step cannot be zero\");")
                lines.append(f"for (int64_t _pv_i{uid} = _pv_lo{uid}; _pv_step{uid} > 0 ? _pv_i{uid} < _pv_hi{uid} : _pv_i{uid} > _pv_hi{uid}; _pv_i{uid} += _pv_step{uid}) {{ v_{e['var']} = _pv_i{uid}; {push} }}")
            else:
                oc, ot = self.gen_expr(it)
                if ot.kind == "list":
                    _target = it["id"] if it["k"] == "name" else None
                    _may = _target is None or self._body_may_mutate([e["expr"], e.get("cond")], _target)
                    if self._is_temp_container(it):
                        # Owned temporary: iterate it in place and free it
                        # afterwards (no snapshot clone needed).
                        _snap = oc
                        _may = True
                    else:
                        _snap = self._clone_if(oc, ot) if _may else oc
                    _vget = self._clone_if(f"_pv_v{uid}.d[_pv_i{uid}]", ot.elem)
                    _free = f"{vec_prefix(ot.elem)}free(_pv_v{uid});" if _may else ""
                    lines.append(f"{{ {c_type(ot)} _pv_v{uid} = {_snap}; for (int64_t _pv_i{uid} = 0; _pv_i{uid} < _pv_v{uid}.n; _pv_i{uid}++) {{ v_{e['var']} = {_vget}; {push} }} {_free} }}")
                elif ot.kind == "dict":
                    _keys_free = f"free(_pv_v{uid}.d);"
                    if self._is_temp_container(it):
                        lines.append(f"{{ {c_type(ot)} _pv_d{uid} = {oc}; {c_type(T('list', ot.elem))} _pv_v{uid} = {map_prefix(ot)}keys(_pv_d{uid}); for (int64_t _pv_i{uid} = 0; _pv_i{uid} < _pv_v{uid}.n; _pv_i{uid}++) {{ v_{e['var']} = _pv_v{uid}.d[_pv_i{uid}]; {push} }} {_keys_free} {self._elem_free_stmt('_pv_d' + str(uid), ot)} }}")
                    else:
                        lines.append(f"{{ {c_type(T('list', ot.elem))} _pv_v{uid} = {map_prefix(ot)}keys({oc}); for (int64_t _pv_i{uid} = 0; _pv_i{uid} < _pv_v{uid}.n; _pv_i{uid}++) {{ v_{e['var']} = _pv_v{uid}.d[_pv_i{uid}]; {push} }} {_keys_free} }}")
                elif ot.kind == "str":
                    _sfree = f"pv_str_decref(_pv_s{uid});" if self._is_temp_str(it) else ""
                    lines.append(f"{{ PvStr _pv_s{uid} = {oc}; for (int64_t _pv_i{uid} = 0; _pv_i{uid} < _pv_s{uid}.n; _pv_i{uid}++) {{ pv_str_decref(v_{e['var']}); v_{e['var']} = pv_sidx_str(_pv_s{uid}, _pv_i{uid}); {push} }} {_sfree} }}")
                else:
                    raise PvError("codegen: unsupported comprehension iterable", e["line"])
            lines.append(f"{tmp}; }})")
            return "\n".join(lines), ty
        if k == "list":
            et = ty.elem
            if not e["elems"]:
                return zero_expr(ty), ty
            parts = []
            for el in e["elems"]:
                ec, _et = self.gen_expr(el)
                ec = self._copy_for_assign(ec, _et, el)
                ec = self._retain_if_borrowed_str(ec, _et, el)
                parts.append(ec)
            arr = f'({c_type(et)}[]){{' + ", ".join(parts) + "}"
            return f"{vec_prefix(et)}from({arr}, {len(parts)})", ty
        if k == "unary":
            ec, et = self.gen_expr(e["e"])
            if e["op"] == "not":
                return f"(({ec}) == 0)", T("bool")
            if self.overflow_check and deref(et).kind == "int":
                return f"pv_neg_i64({ec})", et
            return f"(-({ec}))", et
        if k == "tryop":
            rt = self.node_ty(e["e"])
            pre = result_prefix(rt)
            tmp = self.fresh("r")
            ec, _et = self.gen_expr(e["e"])
            return f"({{ {c_type(rt)} {tmp} = {ec}; if (!{pre}is_ok({tmp})) return {tmp}; {tmp}.u.ok; }})", rt.elem
        if k == "await":
            ec, et = self.gen_expr(e["e"])
            _san = san_name(et.cls or "anon")
            tmp = self.fresh("task")
            _is_spawn = e["e"]["k"] == "call"
            _dec = f"if ({tmp}.box->refs > 0) {tmp}.box->refs--; "
            _free = f"if ({tmp}.box->refs == 0 && !{tmp}.box->scoped) free({tmp}.box); " if _is_spawn else ""
            if deref(et.elem).kind == "void":
                return f"({{ PvTask_{_san} {tmp} = {ec}; pv_thread_join({tmp}.tid); {_dec}{_free}0; }})", et.elem
            _rv = self.fresh("tr")
            return (f"({{ PvTask_{_san} {tmp} = {ec}; pv_thread_join({tmp}.tid); "
                    f"{c_type(et.elem)} {_rv} = {tmp}.box->result; {_dec}{_free}{_rv}; }})"), et.elem
        if k == "binop":
            return self.gen_binop_expr(e)
        if k == "slice":
            oc, ot = self.gen_expr(e["obj"])

            def bound(partname):
                part = e.get(partname)
                if part is None:
                    return "0", 0
                pc = self.gen_expr(part)[0]
                return pc, 1

            sc, has_lo = bound("start")
            spc, has_hi = bound("stop")
            stepc = self.gen_expr(e["step"])[0] if e.get("step") is not None else "1"
            if ot.kind == "str":
                _code = f"pv_str_slice({oc}, {sc}, {spc}, {stepc}, {has_lo}, {has_hi})"
                if self._is_temp_owned(e["obj"], ot):
                    _tmp = self.fresh("base")
                    return self._wrap_temp_result([f"PvStr {_tmp} = {oc};"], [f"pv_str_decref({_tmp});"],
                                                   f"pv_str_slice({_tmp}, {sc}, {spc}, {stepc}, {has_lo}, {has_hi})", T("str"))
                return _code, T("str")
            if ot.kind == "list":
                if self._is_temp_owned(e["obj"], ot):
                    _tmp = self.fresh("base")
                    # slice() copies element structs shallowly: freeing the
                    # base backing array transfers the elements to the slice
                    # (elements skipped by partial/stepped slices leak). For
                    # scalar elements this is a complete free.
                    return self._wrap_temp_result([f"{c_type(ot)} {_tmp} = {oc};"], [f"free({_tmp}.d);"],
                                                   f"{vec_prefix(ot.elem)}slice({_tmp}, {sc}, {spc}, {stepc}, {has_lo}, {has_hi})", ot)
                return f"{vec_prefix(ot.elem)}slice({oc}, {sc}, {spc}, {stepc}, {has_lo}, {has_hi})", ot
            raise PvError("codegen: slice of non-list/non-str value", e["line"])
        if k == "index":
            oc, ot = self.gen_expr(e["obj"])
            ic, _it = self.gen_expr(e["idx"])
            if ot.kind == "str":
                if self._is_temp_owned(e["obj"], ot):
                    _tmp = self.fresh("base")
                    return self._wrap_temp_result([f"PvStr {_tmp} = {oc};"], [f"pv_str_decref({_tmp});"],
                                                   f"pv_sidx_str({_tmp}, {ic})", T("str"))
                return f"pv_sidx_str({oc}, {ic})", T("str")
            if ot.kind == "list":
                if self._is_temp_owned(e["obj"], ot):
                    _tmp = self.fresh("base")
                    _decls = [f"{c_type(ot)} {_tmp} = {oc};"]
                    _frees = [self._elem_free_stmt(_tmp, ot)]
                    _ic = ic
                    if self._is_temp_owned(e["idx"], _it):
                        _itmp = self.fresh("idx")
                        _decls.append(f"{c_type(deref(_it))} {_itmp} = {ic};")
                        _frees.append(self._elem_free_stmt(_itmp, _it))
                        _ic = _itmp
                    # Clone the element so it stays valid after the base
                    # temporary is freed (ownership transfers to the result).
                    _res = self._clone_elem_expr(f"{vec_prefix(ot.elem)}get({_tmp}, {_ic})", ot.elem)
                    return self._wrap_temp_result(_decls, _frees, _res, ot.elem)
                return f"{vec_prefix(ot.elem)}get({oc}, {ic})", ot.elem
            if ot.kind == "dict":
                _decls, _frees = [], []
                _oc, _ic = oc, ic
                if self._is_temp_owned(e["obj"], ot):
                    _tmp = self.fresh("base")
                    _decls.append(f"{c_type(ot)} {_tmp} = {oc};")
                    _frees.append(self._elem_free_stmt(_tmp, ot))
                    _oc = _tmp
                if self._is_temp_owned(e["idx"], _it):
                    _itmp = self.fresh("idx")
                    _decls.append(f"{c_type(deref(_it))} {_itmp} = {ic};")
                    _frees.append(self._elem_free_stmt(_itmp, _it))
                    _ic = _itmp
                _res = f"{map_prefix(ot)}get_or_abort({_oc}, {_ic})"
                if _decls and self._is_temp_owned(e["obj"], ot):
                    _res = self._clone_elem_expr(_res, ot.val)
                return self._wrap_temp_result(_decls, _frees, _res, ot.val)
            raise PvError("codegen: index of non-list/non-str/non-dict value", e["line"])
        if k == "attr":
            if e.get("enum_unit") is not None:
                _eq, _idx = e["enum_unit"]
                return f"(({c_type(ty)}){{{_idx}}})", ty
            obj = e["obj"]
            if obj["k"] == "name" and obj["id"] in self.cur_aliases and self.cur_aliases[obj["id"]][0] == "builtin":
                cname = self.cur_aliases[obj["id"]][1]
                consts = MODULE_CONSTANTS.get(cname, {})
                if e["name"] in consts:
                    return consts[e["name"]], T("float")
                raise PvError(f"codegen: no constant '{e['name']}' in module '{cname}'", e["line"])
            oc, ot = self.gen_expr(obj)
            if ot.kind == "class":
                return f"(({oc})->{e['name']})", ty
            raise PvError("codegen: attribute access on non-object", e["line"])
        if k == "call":
            return self.gen_call(e)
        if k == "method":
            return self.gen_method(e)
        raise PvError(f"codegen: unsupported expression {k}", e["line"])

    def _clone_if(self, code, ty):
        """Deep-copy list/dict values at ownership-transfer points.

        Lists/dicts are value types on assignment/return/container
        insertion: those copy, so no two variables ever share a backing
        buffer that a later append/set could realloc out from under the
        other (use-after-free). Function *parameters* are the exception:
        they are passed by pointer (_emit_call) so callee mutations are
        visible to the caller, Python-style."""
        ty = resolve_ty(ty, "int") if ty is not None else ty
        if ty is None:
            return code
        if ty.kind == "list":
            return f"{vec_prefix(ty.elem)}clone({code})"
        if ty.kind == "dict":
            return f"{map_prefix(ty)}clone({code})"
        if ty.kind == "builder":
            return f"pv_sb_clone({code})"
        return code

    _PTR_KINDS = ("list", "dict", "builder")

    def _param_ctype(self, t):
        t = deref(t)
        return c_type(t) + "*" if t.kind in self._PTR_KINDS else c_type(t)

    def _addr_of(self, name):
        """C lvalue-address expression for a variable that may be a pointer param."""
        return f"v_{name}" if name in self.cur_ptr_params else f"&v_{name}"

    def _cast_class(self, code, from_ty, to_ty):
        if from_ty is None or to_ty is None:
            return code
        f, t = deref(from_ty), deref(to_ty)
        if f.kind == "class" and t.kind == "class" and f.cls != t.cls:
            return f"(({c_type(t)})({code}))"
        return code

    def _emit_call(self, callee, prefix_codes, args, param_tys, ret_ty):
        """Call callee passing list/dict/builder args by pointer.

        Name arguments pass their address (or the pointer itself when the
        caller is itself a pointer param), so callee mutations (append/pop/
        set/push) are visible to the caller. Non-name arguments are
        materialised into a cloned temporary whose address is passed.
        """
        codes = list(prefix_codes)
        decls = []
        decl_frees = []
        for idx, a in enumerate(args):
            pty = param_tys[idx] if idx < len(param_tys) else None
            ac, at = self.gen_expr(a)
            if pty is not None and deref(pty).kind in self._PTR_KINDS:
                if a["k"] == "name":
                    codes.append(f"v_{a['id']}" if a["id"] in self.cur_ptr_params else f"&v_{a['id']}")
                elif a["k"] == "attr" and a["obj"]["k"] == "name":
                    oc, _ot = self.gen_expr(a["obj"])
                    codes.append(f"&({oc}->{a['name']})")
                else:
                    tmp = self.fresh("arg")
                    decls.append(f"{c_type(deref(pty))} {tmp} = {self._copy_for_assign(ac, pty, a)};")
                    _fs = self._elem_free_stmt(tmp, pty)
                    if _fs:
                        decl_frees.append(_fs)
                    codes.append(f"&{tmp}")
            elif pty is not None and deref(pty).kind == "str" and not self._is_temp_str(a):
                # Borrowed string arg: callee takes its own reference and
                # releases it on return.
                codes.append(f"pv_str_retain({ac})")
            elif pty is not None and deref(pty).kind == "trait":
                codes.append(self._trait_wrap(ac, at, pty))
            else:
                codes.append(self._cast_class(ac, at, pty) if pty is not None else ac)
        call = f"{callee}({', '.join(codes)})"
        if not decls:
            return call
        body = " ".join(decls)
        frees = " ".join(decl_frees)
        if ret_ty is None or deref(ret_ty).kind == "void":
            return "({ " + body + f" {call}; {frees} 0; }})"
        rtmp = self.fresh("ret")
        return "({ " + body + f" {c_type(deref(ret_ty))} {rtmp} = {call}; {frees} {rtmp}; }})"

    def _is_temp_str(self, node):
        """True if evaluating node yields a fresh owned string (rc=1) whose
        single reference the caller must release or transfer."""
        if node is None:
            return False
        k = node.get("k")
        try:
            if k == "fstr":
                return True
            if k == "binop":
                return node.get("op") == "+"
            if k == "slice":
                return deref(self.node_ty(node["obj"])).kind == "str"
            if k == "index":
                return deref(self.node_ty(node["obj"])).kind == "str"
            if k == "call":
                fn = node["fn"]
                if fn["k"] == "name":
                    nm = fn["id"]
                    if nm == "input":
                        return True
                    if nm == "str":
                        return False
                    qual = f"{self.cur_prefix}.{nm}" if self.cur_prefix else nm
                    info = self.checker.funcs.get(qual)
                    if info is not None:
                        return deref(info["sig"][1]).kind == "str"
                    return False
                if fn["k"] == "attr":
                    obj = fn["obj"]
                    if obj["k"] == "name" and obj["id"] in self.cur_aliases:
                        target = self.cur_aliases[obj["id"]]
                        if target[0] == "builtin":
                            mod, nm = target[1], fn["name"]
                            if mod == "http" and nm == "get":
                                return True
                            if mod == "os" and nm == "getenv":
                                return True
                            if mod == "fs" and nm == "read_text":
                                return True
                            if mod == "text" and nm == "build":
                                return True
                            if mod in ("json", "base64"):
                                return True
                            return False
                        qual = f"{target[1]}.{fn['name']}"
                        info = self.checker.funcs.get(qual)
                        if info is not None:
                            return deref(info["sig"][1]).kind == "str"
                        return False
                    ot = deref(self.node_ty(obj))
                    if ot.kind == "class":
                        minfo = self.checker.classes[ot.cls]["methods"].get(fn["name"])
                        if minfo is not None:
                            return deref(minfo["node"]["sig"][1]).kind == "str"
                    return False
                return False
            if k == "method":
                nm = node["name"]
                if nm in ("upper", "lower", "strip", "replace", "join"):
                    return True
                ot = deref(self.node_ty(node["obj"]))
                if ot.kind == "class":
                    minfo = self.checker.classes[ot.cls]["methods"].get(nm)
                    if minfo is not None:
                        return deref(minfo["node"]["sig"][1]).kind == "str"
                return False
        except Exception:
            return False
        return False

    def _retain_if_borrowed_str(self, code, ty, node):
        if deref(ty).kind == "str" and not self._is_temp_str(node):
            return f"pv_str_retain({code})"
        return code

    def _str_local_names(self, fd):
        return [n for n, t in fd.get("locals_conc", {}).items() if deref(t).kind == "str"]

    def _clone_elem_expr(self, code, ty):
        """C expression producing a deep-cloned/retained copy of a value."""
        ty = deref(ty)
        if ty.kind == "str":
            return f"pv_str_retain({code})"
        if ty.kind == "list":
            return f"{vec_prefix(ty.elem)}clone({code})"
        if ty.kind == "dict":
            return f"{map_prefix(ty)}clone({code})"
        if ty.kind == "builder":
            return f"pv_sb_clone({code})"
        return code

    def _is_temp_container(self, node):
        """True if node yields a freshly-owned list/dict (transferable)."""
        if node is None:
            return False
        k = node.get("k")
        try:
            if deref(self.node_ty(node)).kind not in ("list", "dict"):
                return False
            if k in ("list", "dictlit", "compr"):
                return True
            if k == "binop" and node.get("op") == "+" and deref(self.node_ty(node)).kind == "list":
                return True
            if k == "slice" and deref(self.node_ty(node)).kind == "list":
                return True
            if k == "call":
                fn = node["fn"]
                if fn["k"] == "name":
                    qual = f"{self.cur_prefix}.{fn['id']}" if self.cur_prefix else fn["id"]
                    return qual in self.checker.funcs
                if fn["k"] == "attr":
                    obj = fn["obj"]
                    if obj["k"] == "name" and obj["id"] in self.cur_aliases:
                        target = self.cur_aliases[obj["id"]]
                        if target[0] == "builtin":
                            return target[1] == "os" and fn["name"] == "args"
                        return f"{target[1]}.{fn['name']}" in self.checker.funcs
                    ot = deref(self.node_ty(obj))
                    if ot.kind == "class":
                        return self.checker._lookup_method(ot.cls, fn["name"]) is not None
                    return False
                return False
            if k == "method":
                if node["name"] == "split":
                    return True
                ot = deref(self.node_ty(node["obj"]))
                if ot.kind == "class":
                    return self.checker._lookup_method(ot.cls, node["name"]) is not None
                return False
        except Exception:
            return False
        return False

    def _copy_for_assign(self, code, ty, node):
        if deref(ty).kind in ("list", "dict", "builder") and not self._is_temp_container(node):
            return self._clone_if(code, ty)
        return code

    def _is_temp_owned(self, node, ty):
        """True if evaluating node yields a fresh owned str/list/dict whose
        single ownership the consuming context must release after use
        (unless it transfers it onward)."""
        if node is None or ty is None:
            return False
        k = deref(ty).kind
        if k in ("list", "dict"):
            return self._is_temp_container(node)
        if k == "str":
            return self._is_temp_str(node)
        return False

    def _wrap_temp_result(self, decls, frees, code, ty):
        """Wrap a C expression computing `code` (type ty) so that the
        materialised temporaries in decls are freed before the value is
        yielded. decls: 'T tmp = expr;' strings; frees: free statements."""
        if not decls:
            return code, ty
        body = " ".join(decls)
        fr = " ".join(frees)
        if ty is None or deref(ty).kind == "void":
            return "({ " + body + f" {code}; {fr} 0; }})", ty
        rtmp = self.fresh("tr")
        return "({ " + body + f" {c_type(deref(ty))} {rtmp} = {code}; {fr} {rtmp}; }})", ty

    def _elem_free_stmt(self, code, ty):
        """C statement (with semicolon) freeing a value of type ty in place.
        Used inside generated vec/map free helpers."""
        ty = deref(ty)
        if ty.kind == "str":
            return f"pv_str_decref({code});"
        if ty.kind == "list":
            return f"{vec_prefix(ty.elem)}free({code});"
        if ty.kind == "dict":
            return f"{map_prefix(ty)}free({code});"
        if ty.kind == "builder":
            return f"free(({code}).p);"
        return ""

    def _free_value_lines(self, ind, code, ty):
        stmt = self._elem_free_stmt(code, ty)
        return [f"{ind}{stmt}"] if stmt else []

    def _free_local_lines(self, ind, fd):
        """Free list/dict/builder locals (never parameters) at scope exit."""
        pnames = {p[0] for p in fd["params"]}
        lines = []
        for n, t in fd.get("locals_conc", {}).items():
            if n in pnames:
                continue
            t = deref(t)
            if t.kind == "list":
                lines.append(f"{ind}{vec_prefix(t.elem)}free(v_{n});")
            elif t.kind == "dict":
                lines.append(f"{ind}{map_prefix(t)}free(v_{n});")
            elif t.kind == "builder":
                lines.append(f"{ind}free(v_{n}.p);")
        return lines

    def _deref_name(self, name):
        return f"(*v_{name})" if name in self.cur_ptr_params else f"v_{name}"

    def _trait_wrap(self, code, src_ty, dst_ty):
        if dst_ty is None or src_ty is None:
            return code
        dst = deref(dst_ty)
        src = deref(src_ty)
        if dst.kind == "trait" and src.kind == "class":
            impls = self.checker.trait_impls.get(dst.cls, [])
            if src.cls in impls:
                tag = impls.index(src.cls)
                return f"(({c_type(dst)}){{{tag}, (void*)({code})}})"
        return code

    def _promote(self, code, from_ty, to_ty):
        if to_ty.kind == "float" and from_ty.kind in ("int", "bool"):
            return f"((double)({code}))"
        if to_ty.kind == "int" and from_ty.kind == "float":
            return f"((int64_t)({code}))"
        return code

    def gen_binop(self, op, lc, lt, rc, rt, line):
        rt_res = rt
        if op in ("and", "or"):
            sym = "&&" if op == "and" else "||"
            return f"((({lc}) != 0) {sym} (({rc}) != 0))", T("bool")
        if op in ("==", "!=", "<", "<=", ">", ">="):
            if lt.kind == "str" and rt.kind == "str":
                sym = {"==": "== 0", "!=": "!= 0", "<": "< 0", "<=": "<= 0", ">": "> 0", ">=": ">= 0"}[op]
                return f"(pv_scmp({lc}, {rc}) {sym})", T("bool")
            if lt.kind == "dict" and rt.kind == "dict":
                eq = f"{map_prefix(lt)}eq({lc}, {rc})"
                if op == "==":
                    return f"({eq})", T("bool")
                if op == "!=":
                    return f"(!({eq}))", T("bool")
                raise PvError("dicts only support == and != comparisons", line)
            if lt.kind == "enum" and rt.kind == "enum":
                eqfn = f"pv_enum_{san_name(lt.cls)}_eq"
                if op == "==":
                    return f"({eqfn}({lc}, {rc}))", T("bool")
                if op == "!=":
                    return f"(!{eqfn}({lc}, {rc}))", T("bool")
                raise PvError("enums only support == and != comparisons", line)
            if lt.kind == "result" and rt.kind == "result":
                eq = f"{result_prefix(lt)}eq({lc}, {rc})"
                if op == "==":
                    return f"({eq})", T("bool")
                if op == "!=":
                    return f"(!({eq}))", T("bool")
                raise PvError("Results only support == and != comparisons", line)
            if lt.kind == "list" and rt.kind == "list":
                eq = f"{vec_prefix(lt.elem)}eq({lc}, {rc})"
                if op == "==":
                    return f"({eq})", T("bool")
                if op == "!=":
                    return f"(!({eq}))", T("bool")
                raise PvError("lists only support == and != comparisons", line)
            if lt.kind == "float" or rt.kind == "float":
                lc = self._promote(lc, lt, T("float"))
                rc = self._promote(rc, rt, T("float"))
            return f"(({lc}) {op} ({rc}))", T("bool")
        if op == "+" and lt.kind == "str":
            return f"pv_scat({lc}, {rc})", T("str")
        if op == "+" and lt.kind == "list":
            return f"{vec_prefix(lt.elem)}cat({lc}, {rc})", lt
        if op == "/":
            return f"(((double)({lc})) / ((double)({rc})))", T("float")
        if op == "//":
            if lt.kind == "float" or rt.kind == "float":
                return f"pv_fdiv_floor({self._promote(lc, lt, T('float'))}, {self._promote(rc, rt, T('float'))})", T("float")
            return f"pv_idiv_floor({lc}, {rc})", T("int")
        if op == "%":
            if lt.kind == "float" or rt.kind == "float":
                return f"pv_fmod_floor({self._promote(lc, lt, T('float'))}, {self._promote(rc, rt, T('float'))})", T("float")
            return f"pv_imod_floor({lc}, {rc})", T("int")
        # + - * numeric
        if lt.kind == "float" or rt.kind == "float":
            lc = self._promote(lc, lt, T("float"))
            rc = self._promote(rc, rt, T("float"))
            return f"(({lc}) {op} ({rc}))", T("float")
        if self.overflow_check and op in ("+", "-", "*"):
            fn = {"+": "pv_add_i64", "-": "pv_sub_i64", "*": "pv_mul_i64"}[op]
            return f"{fn}({lc}, {rc})", T("int")
        return f"(({lc}) {op} ({rc}))", T("int")

    def _gen_binop_with_temps(self, op, lnode, lc, lt, rnode, rc, rt, line):
        decls, frees = [], []

        def _mat(node, code, ty):
            if not self._is_temp_owned(node, ty):
                return code
            tmp = self.fresh("op")
            decls.append(f"{c_type(deref(ty))} {tmp} = {code};")
            if op == "+" and deref(ty).kind == "list":
                # vec cat copies element structs shallowly: release only
                # the backing array, transferring the elements.
                frees.append(f"free({tmp}.d);")
            else:
                frees.append(self._elem_free_stmt(tmp, ty))
            return tmp

        lc2 = _mat(lnode, lc, lt)
        rc2 = _mat(rnode, rc, rt)
        code, rty = self.gen_binop(op, lc2, lt, rc2, rt, line)
        return self._wrap_temp_result(decls, frees, code, rty)

    def gen_binop_expr(self, e):
        lc, lt = self.gen_expr(e["l"])
        rc, rt = self.gen_expr(e["r"])
        if e["op"] in ("and", "or"):
            return self.gen_binop(e["op"], lc, lt, rc, rt, e["line"])
        return self._gen_binop_with_temps(e["op"], e["l"], lc, lt, e["r"], rc, rt, e["line"])

    def gen_construct(self, qual, args, e):
        fields = self.checker.classes[qual]["fields_conc"]
        codes = []
        for idx, a in enumerate(args):
            ac, at = self.gen_expr(a)
            codes.append(self._copy_for_assign(ac, fields[idx][1] if idx < len(fields) else at, a))
        for i in range(len(codes), len(fields)):
            _fn, ft, dexpr = fields[i]
            codes.append(self.gen_expr(dexpr)[0] if dexpr is not None else zero_expr(ft))
        return f"pv_new_{san_name(qual)}({', '.join(codes)})", T("class", cls=qual)

    def gen_user_member_call(self, e):
        if e["k"] == "method":
            modname = e["obj"]["id"]
            member = e["name"]
        else:
            modname = e["fn"]["obj"]["id"]
            member = e["fn"]["name"]
        target = self.cur_aliases[modname][1]
        args = e["args"]
        qual = e.get("inst_qual") or f"{target}.{member}"
        if qual in self.checker.classes:
            return self.gen_construct(qual, args, e)
        if qual in self.checker.funcs:
            fd = self.checker.funcs[qual]["node"]
            params, ret = fd["sig"]
            return self._emit_call(fd['cname'], [], args, params, ret), ret
        raise PvError(f"codegen: unknown member '{member}' in module '{target}'", e["line"])

    def _gen_enum_construct(self, e):
        _eq, _idx = e["enum_variant"]
        _vname, _fields = self.checker.enums[_eq]["variants"][_idx]
        _etname = f"PvEnum_{san_name(_eq)}"
        if not _fields:
            return f"(({_etname}){{{_idx}}})", T("enum", cls=_eq)
        _codes = []
        for a, (_fn, fty) in zip(e["args"], _fields):
            ac, at = self.gen_expr(a)
            ac = self._copy_for_assign(ac, at, a)
            ac = self._retain_if_borrowed_str(ac, at, a)
            _codes.append(ac)
        return f"(({_etname}){{{_idx}, {{.v{_idx} = {{{', '.join(_codes)}}}}}}})", T("enum", cls=_eq)

    def gen_method(self, e):
        if e.get("enum_variant") is not None:
            return self._gen_enum_construct(e)
        obj = e["obj"]
        if obj["k"] == "name" and obj["id"] in self.cur_aliases:
            return self._gen_method_inner(e)
        try:
            ot = deref(self.node_ty(obj))
        except Exception:
            return self._gen_method_inner(e)
        if ot.kind not in ("str", "list", "dict"):
            return self._gen_method_inner(e)
        decls, frees = [], []
        oc_override = None
        obj_temp = self._is_temp_owned(obj, ot)
        if obj_temp:
            _oc, _ot = self.gen_expr(obj)
            _tmp = self.fresh("mobj")
            decls.append(f"{c_type(ot)} {_tmp} = {_oc};")
            oc_override = _tmp
            if e["name"] not in ("keys", "values"):
                frees.append(self._elem_free_stmt(_tmp, ot))
        arg_overrides = None
        if e["name"] != "set":
            arg_overrides = [None] * len(e["args"])
            for _idx, _a in enumerate(e["args"]):
                _at = self.node_ty(_a)
                if self._is_temp_owned(_a, _at):
                    _ac, _t2 = self.gen_expr(_a)
                    _tmp = self.fresh("marg")
                    decls.append(f"{c_type(deref(_at))} {_tmp} = {_ac};")
                    frees.append(self._elem_free_stmt(_tmp, _at))
                    arg_overrides[_idx] = _tmp
        code, ty = self._gen_method_inner(e, oc_override, arg_overrides)
        if e["name"] == "get" and ot.kind == "dict" and obj_temp:
            code = self._clone_elem_expr(code, ty)
        return self._wrap_temp_result(decls, frees, code, ty)

    def gen_call(self, e):
        if e.get("enum_variant") is not None:
            return self._gen_enum_construct(e)
        if e["fn"]["k"] == "attr":
            return self.gen_user_member_call(e)
        name = e["fn"]["id"]
        if name in ("assert", "assert_eq", "assert_ne"):
            return "0", T("void")
        arg_tys = [self.node_ty(a) for a in e["args"]]
        arg_codes = [self.gen_expr(a)[0] for a in e["args"]]
        if name in ("Ok", "Err"):
            rt = self.node_ty(e)
            fn = f"{result_prefix(rt)}{'ok' if name == 'Ok' else 'err'}"
            return f"{fn}({self._copy_for_assign(arg_codes[0], arg_tys[0], e['args'][0])})", rt
        if name == "race":
            _decls = []
            _tmps = []
            for _ac, _at in zip(arg_codes, arg_tys):
                _tmp = self.fresh("race")
                _decls.append(f"PvTask_{san_name(_at.cls)} {_tmp} = {_ac};")
                _tmps.append(_tmp)
            _rt = arg_tys[0].elem
            _cond = " || ".join(f"{_t}.box->done" for _t in _tmps)
            _body = " ".join(_decls)
            if deref(_rt).kind == "void":
                _body += f"while (!({_cond})) sched_yield();"
                for _t in _tmps:
                    _body += f"if ({_t}.box->done) {{ pv_thread_join({_t}.tid); break; }}"
                _body += " 0;"
            else:
                _rv = self.fresh("rr")
                _body += f"{c_type(_rt)} {_rv} = {zero_expr(_rt)};"
                _body += f"while (!({_cond})) sched_yield();"
                for _i, _t in enumerate(_tmps):
                    _kw = "if" if _i == 0 else "else if"
                    _body += f"{_kw} ({_t}.box->done) {{ pv_thread_join({_t}.tid); {_rv} = {_t}.box->result; }}"
                _body += f" {_rv};"
            return f"({{ {_body} }})", _rt
        if name == "print":
            return "0", T("void")
        if name == "len":
            at = arg_tys[0]
            if at.kind in ("str", "list", "dict"):
                if self._is_temp_owned(e["args"][0], at):
                    _tmp = self.fresh("t")
                    return self._wrap_temp_result([f"{c_type(deref(at))} {_tmp} = {arg_codes[0]};"],
                                                   [self._elem_free_stmt(_tmp, at)],
                                                   f"({_tmp}).n", T("int"))
                return f"({arg_codes[0]}).n", T("int")
            raise PvError("codegen: len() of non-string/non-list/non-dict", e["line"])
        if name == "int":
            at = arg_tys[0]
            if at.kind == "str":
                if self._is_temp_owned(e["args"][0], at):
                    _tmp = self.fresh("t")
                    return self._wrap_temp_result([f"PvStr {_tmp} = {arg_codes[0]};"],
                                                   [f"pv_str_decref({_tmp});"],
                                                   f"pv_to_i64({_tmp})", T("int"))
                return f"pv_to_i64({arg_codes[0]})", T("int")
            if at.kind == "float":
                return f"((int64_t)({arg_codes[0]}))", T("int")
            return f"((int64_t)({arg_codes[0]}))", T("int")
        if name == "float":
            at = arg_tys[0]
            if at.kind == "str":
                if self._is_temp_owned(e["args"][0], at):
                    _tmp = self.fresh("t")
                    return self._wrap_temp_result([f"PvStr {_tmp} = {arg_codes[0]};"],
                                                   [f"pv_str_decref({_tmp});"],
                                                   f"pv_to_f64({_tmp})", T("float"))
                return f"pv_to_f64({arg_codes[0]})", T("float")
            return f"((double)({arg_codes[0]}))", T("float")
        if name == "bool":
            at = arg_tys[0]
            if at.kind in ("str", "list", "dict"):
                if self._is_temp_owned(e["args"][0], at):
                    _tmp = self.fresh("t")
                    return self._wrap_temp_result([f"{c_type(deref(at))} {_tmp} = {arg_codes[0]};"],
                                                   [self._elem_free_stmt(_tmp, at)],
                                                   f"({_tmp}).n != 0", T("bool"))
                return f"(({arg_codes[0]}).n != 0)", T("bool")
            if at.kind == "result":
                return f"{result_prefix(at)}is_ok({arg_codes[0]})", T("bool")
            if at.kind == "class":
                return f"(({arg_codes[0]}) != NULL)", T("bool")
            return f"(({arg_codes[0]}) != 0)", T("bool")
        if name == "str":
            at = arg_tys[0]
            if self._is_temp_owned(e["args"][0], at):
                _tmp = self.fresh("t")
                return self._wrap_temp_result([f"{c_type(deref(at))} {_tmp} = {arg_codes[0]};"],
                                               [self._elem_free_stmt(_tmp, at)],
                                               f"{tostr_fn(at)}({_tmp})", T("str"))
            return f"{tostr_fn(at)}({arg_codes[0]})", T("str")
        if name == "flush":
            return "(fflush(stdout), 0)", T("void")
        if name == "abs":
            if arg_tys[0].kind == "float":
                return f"fabs({arg_codes[0]})", T("float")
            return f"pv_abs_i64({arg_codes[0]})", T("int")
        if name == "input":
            if arg_codes:
                return f"(pv_print_str({arg_codes[0]}), fflush(stdout), pv_read_line())", T("str")
            return "pv_read_line()", T("str")
        qual = e.get("inst_qual") or (f"{self.cur_prefix}.{name}" if self.cur_prefix else name)
        if qual in self.checker.classes:
            return self.gen_construct(qual, e["args"], e)
        if qual in self.checker.funcs:
            fd = self.checker.funcs[qual]["node"]
            _params, ret = fd["sig"]
            if fd.get("async"):
                _codes = []
                for _idx, _a in enumerate(e["args"]):
                    _ac, _at = self.gen_expr(_a)
                    _pty = _params[_idx] if _idx < len(_params) else _at
                    if deref(_pty).kind == "str" and not self._is_temp_str(_a):
                        _ac = f"pv_str_retain({_ac})"
                    else:
                        _ac = self._copy_for_assign(_ac, _at, _a)
                    _codes.append(_ac)
                return f"pv_task_spawn_{san_name(qual)}({', '.join(_codes)})", T("task", ret, cls=qual)
            return self._emit_call(fd['cname'], [], e["args"], _params, ret), ret
        raise PvError(f"codegen: unknown function '{name}'", e["line"])

    def gen_module_method(self, mod, name, args, e):
        decls, frees, overrides = [], [], {}
        for idx, a in enumerate(args):
            if mod == "thread" and name == "spawn":
                continue
            at = self.node_ty(a)
            if mod == "sort" and deref(at).kind == "list" and deref(deref(at).elem).kind == "str":
                continue
            if self._is_temp_owned(a, at):
                ac, _t = self.gen_expr(a)
                tmp = self.fresh("marg")
                decls.append(f"{c_type(deref(at))} {tmp} = {ac};")
                frees.append(self._elem_free_stmt(tmp, at))
                overrides[idx] = tmp
        code, ty = self._gen_module_method_inner(mod, name, args, e, overrides if overrides else None)
        return self._wrap_temp_result(decls, frees, code, ty)

    def _gen_module_method_inner(self, mod, name, args, e, code_overrides=None):
        codes = []
        tys = []
        for _idx, a in enumerate(args):
            if code_overrides is not None and _idx in code_overrides:
                codes.append(code_overrides[_idx])
                tys.append(self.node_ty(a))
            else:
                c, t = self.gen_expr(a)
                codes.append(c)
                tys.append(t)

        def dbl(i):
            return f"((double)({codes[i]}))"

        if mod == "math":
            if name in ("sqrt", "sin", "cos", "tan", "exp", "log"):
                return f"{name}({dbl(0)})", T("float")
            if name == "pow":
                return f"pow({dbl(0)}, {dbl(1)})", T("float")
            if name == "floor":
                return f"((int64_t)floor({dbl(0)}))", T("int")
            if name == "ceil":
                return f"((int64_t)ceil({dbl(0)}))", T("int")
            if name == "abs":
                if tys[0].kind == "float":
                    return f"fabs({codes[0]})", T("float")
                c = codes[0]
                return f"(({c}) >= 0 ? ({c}) : -({c}))", T("int")
            if name in ("min", "max"):
                fn = "fmin" if name == "min" else "fmax"
                sym = "<" if name == "min" else ">"
                if tys[0].kind == "float" or tys[1].kind == "float":
                    return f"{fn}({dbl(0)}, {dbl(1)})", T("float")
                return f"(({codes[0]}) {sym} ({codes[1]}) ? ({codes[0]}) : ({codes[1]}))", T("int")
            if name == "sum_ints":
                return f"{vec_prefix(T('int'))}sum({codes[0]})", T("int")
            if name == "sum_floats":
                return f"{vec_prefix(T('float'))}sum({codes[0]})", T("float")
            if name == "mean_floats":
                return f"{vec_prefix(T('float'))}mean({codes[0]})", T("float")
            if name == "min_ints":
                return f"{vec_prefix(T('int'))}min({codes[0]})", T("int")
            if name == "max_ints":
                return f"{vec_prefix(T('int'))}max({codes[0]})", T("int")
            if name == "min_floats":
                return f"{vec_prefix(T('float'))}min({codes[0]})", T("float")
            if name == "max_floats":
                return f"{vec_prefix(T('float'))}max({codes[0]})", T("float")
        if mod == "random":
            if name == "seed":
                return f"pv_rand_seed({codes[0]})", T("void")
            if name == "randint":
                return f"pv_rand_range({codes[0]}, {codes[1]})", T("int")
            if name == "randbelow":
                return f"pv_rand_below({codes[0]})", T("int")
            if name == "randfloat":
                return "pv_rand_float()", T("float")
        if mod == "time":
            if name == "now":
                return "pv_now_seconds()", T("float")
            if name == "clock":
                return "pv_clock_seconds()", T("float")
            if name == "sleep":
                return f"pv_sleep_seconds({dbl(0)})", T("void")
        if mod == "os":
            if name == "getenv":
                return f"pv_getenv_str({codes[0]})", T("str")
            if name == "setenv":
                return f"pv_setenv_str({codes[0]}, {codes[1]})", T("void")
            if name == "cwd":
                return "pv_cwd_str()", T("str")
            if name == "system":
                return f"pv_system_str({codes[0]})", T("int")
            if name == "exit":
                return f"exit((int)({codes[0]}))", T("void")
            if name == "args":
                return "pv_os_args()", T("list", T("str"))
        if mod == "fs":
            if name == "read_text":
                return f"pv_read_text_file(pv_cstr({codes[0]}))", T("str")
            if name == "write_text":
                return f"pv_write_text_file(pv_cstr({codes[0]}), {codes[1]})", T("bool")
            if name == "exists":
                return f"pv_path_exists(pv_cstr({codes[0]}))", T("bool")
        if mod == "json":
            if name == "encode_str":
                return f"pv_json_quote({codes[0]})", T("str")
            if name == "encode_int":
                return f"pv_i64_str({codes[0]})", T("str")
            if name == "encode_float":
                return f"pv_f64_str({dbl(0)})", T("str")
            if name == "encode_bool":
                return f"pv_tostr_bool((int64_t)({codes[0]}))", T("str")
            if name == "encode_str_list":
                return f"pv_json_encode_str_list({codes[0]})", T("str")
        if mod == "base64":
            if name == "encode":
                return f"pv_b64_encode({codes[0]})", T("str")
            if name == "decode":
                return f"pv_b64_decode({codes[0]})", T("str")
        if mod == "text":
            if name == "builder":
                return "((PvBuilder){0,0,0})", T("builder")
            if name == "push":
                if args[0]["k"] != "name":
                    raise PvError("text.push() target must be a builder variable in Pyvor", e["line"])
                return f"pv_sb_push({self._addr_of(args[0]['id'])}, {codes[1]})", T("void")
            if name == "build":
                return f"pv_sb_build({codes[0]})", T("str")
            if name == "size":
                return f"(({codes[0]}).n)", T("int")
            if name == "repeat":
                return f"pv_srepeat({codes[0]}, {codes[1]})", T("str")
            if name == "reverse":
                return f"pv_sreverse({codes[0]})", T("str")
            if name == "contains":
                return f"pv_scontains({codes[0]}, {codes[1]})", T("bool")
            if name == "starts_with":
                return f"pv_sstartswith({codes[0]}, {codes[1]})", T("bool")
            if name == "ends_with":
                return f"pv_sendswith({codes[0]}, {codes[1]})", T("bool")
            if name == "count":
                return f"pv_scount({codes[0]}, {codes[1]})", T("int")
        if mod == "sort":
            if name in ("sort_ints", "sort_floats", "sort_strs", "sort_bools"):
                return f"{vec_prefix(tys[0].elem)}sort({codes[0]})", tys[0]
        if mod == "search":
            if name in ("binary_ints", "binary_floats"):
                return f"{vec_prefix(tys[0].elem)}binary({codes[0]}, {codes[1]})", T("int")
            if name in ("contains_int", "contains_str"):
                return f"({vec_prefix(tys[0].elem)}indexof({codes[0]}, {codes[1]}) >= 0)", T("bool")
            if name in ("index_of_int", "index_of_str"):
                return f"{vec_prefix(tys[0].elem)}indexof({codes[0]}, {codes[1]})", T("int")
        if mod == "bits":
            if name == "band":
                return f"(({codes[0]}) & ({codes[1]}))", T("int")
            if name == "bor":
                return f"(({codes[0]}) | ({codes[1]}))", T("int")
            if name == "bxor":
                return f"(({codes[0]}) ^ ({codes[1]}))", T("int")
            if name == "shl":
                return f"(({codes[0]}) << (({codes[1]}) & 63))", T("int")
            if name == "shr":
                return f"(({codes[0]}) >> (({codes[1]}) & 63))", T("int")
            if name == "bnot":
                return f"~({codes[0]})", T("int")
            if name == "popcount":
                return f"pv_popcount64({codes[0]})", T("int")
        if mod == "hash":
            if name == "fnv1a":
                return f"((int64_t)pv_fnv1a({codes[0]}))", T("int")
        if mod == "log":
            if name in ("info", "warn", "error"):
                return f"pv_log_line(\"{name.upper()}\", {codes[0]})", T("void")
        if mod == "http":
            if name == "get":
                return f"pv_http_get({codes[0]})", T("str")
            if name == "status":
                return f"pv_http_status({codes[0]})", T("int")
        if mod == "simd":
            _pre = vec_prefix(T("float"))
            if name in ("vadd", "vmul"):
                return f"{_pre}{name}({codes[0]}, {codes[1]})", T("list", T("float"))
            if name in ("vadd_scalar", "vmul_scalar"):
                return f"{_pre}{name}({codes[0]}, {dbl(1)})", T("list", T("float"))
            if name == "vdot":
                return f"{_pre}vdot({codes[0]}, {codes[1]})", T("float")
            if name in ("vsum", "vmin", "vmax"):
                return f"{_pre}{name}({codes[0]})", T("float")
        if mod == "thread":
            if name == "spawn":
                fn_node = args[0]
                qual = None
                if fn_node["k"] == "name":
                    for cand in (f"{self.cur_prefix}.{fn_node['id']}" if self.cur_prefix else fn_node["id"], fn_node["id"]):
                        if cand in self.checker.funcs:
                            qual = cand
                            break
                elif fn_node["k"] == "attr" and fn_node["obj"]["k"] == "name":
                    _t = self.cur_aliases.get(fn_node["obj"]["id"])
                    if _t and _t[0] == "user":
                        cand = _t[1] + "." + fn_node["name"]
                        if cand in self.checker.funcs:
                            qual = cand
                if qual is None:
                    raise PvError("codegen: thread.spawn() first argument must be a function name", e["line"])
                self.thread_wrappers[qual] = True
                _fd = self.checker.funcs[qual]["node"]
                _params, _ret = _fd["sig"]
                wname = self._thr_name(qual)
                if not _params:
                    _tid = self.fresh("tid")
                    return f"({{ int64_t {_tid} = pv_thread_start({wname}, NULL); pv_scope_register({_tid}, &pv_thr_done[{_tid}], NULL); {_tid}; }})", T("thread")
                pty = deref(_params[0])
                ac = codes[1]
                at = tys[1]
                if pty.kind == "class":
                    _tid = self.fresh("tid")
                    return f"({{ int64_t {_tid} = pv_thread_start({wname}, (void*)({ac})); pv_scope_register({_tid}, &pv_thr_done[{_tid}], NULL); {_tid}; }})", T("thread")
                ac = self._copy_for_assign(ac, at, args[1])
                ac = self._retain_if_borrowed_str(ac, at, args[1])
                bt = self.fresh("box")
                _tid = self.fresh("tid")
                return ("({ " + f"{c_type(pty)}* {bt} = ({c_type(pty)}*)malloc(sizeof({c_type(pty)})); "
                        f"*{bt} = {ac}; int64_t {_tid} = pv_thread_start({wname}, {bt}); pv_scope_register({_tid}, &pv_thr_done[{_tid}], NULL); {_tid}; }})"), T("thread")
            if name == "join":
                return f"pv_thread_join({codes[0]})", T("void")
            if name == "done":
                return f"pv_thread_done({codes[0]})", T("bool")
        if mod == "net":
            if name == "listen":
                return f"pv_net_listen({codes[0]})", T("int")
            if name == "accept":
                return f"pv_net_accept({codes[0]})", T("int")
            if name == "read":
                return f"pv_net_read({codes[0]}, {codes[1]})", T("str")
            if name == "write":
                return f"pv_net_write({codes[0]}, {codes[1]})", T("int")
            if name == "close":
                return f"pv_net_close({codes[0]})", T("void")
        raise PvError(f"codegen: unknown module function {mod}.{name}()", e["line"])

    def _gen_method_inner(self, e, oc_override=None, arg_overrides=None):
        name = e["name"]
        if e["obj"]["k"] == "name" and e["obj"]["id"] in self.cur_aliases:
            target = self.cur_aliases[e["obj"]["id"]]
            if target[0] == "builtin":
                return self.gen_module_method(target[1], name, e["args"], e)
            return self.gen_user_member_call(e)
        if oc_override is not None:
            oc, ot = oc_override, deref(self.node_ty(e["obj"]))
        else:
            oc, ot = self.gen_expr(e["obj"])
        arg_codes = []
        for _idx, _a in enumerate(e["args"]):
            if arg_overrides is not None and arg_overrides[_idx] is not None:
                arg_codes.append(arg_overrides[_idx])
            else:
                arg_codes.append(self.gen_expr(_a)[0])
        if ot.kind == "trait":
            tinfo = self.checker.traits[ot.cls]
            minfo = tinfo["methods"][name]
            ret_ty = self.node_ty(e) if e.get("trait_insts") else minfo["ret_ty"]
            ptys = minfo["param_tys"]
            arg_codes = [self._copy_for_assign(c, ptys[idx] if idx < len(ptys) else self.node_ty(a), a)
                         for idx, (c, a) in enumerate(zip(arg_codes, e["args"]))]
            tv = self.fresh("tv")
            stmts = [f"{c_type(ot)} {tv} = {oc};"]
            if deref(ret_ty).kind != "void":
                rv = self.fresh("tr")
                stmts.append(f"{c_type(deref(ret_ty))} {rv} = {zero_expr(deref(ret_ty))};")
            else:
                rv = None
            cases = []
            for idx, cq in enumerate(self.checker.trait_impls.get(ot.cls, [])):
                cinfo = self.checker.classes[cq]
                cnode = cinfo["methods"][name]["node"]
                _cn = self.checker.funcs[e["trait_insts"][cq]]["node"]['cname'] if cq in e.get("trait_insts", {}) else cnode['cname']
                call = f"{_cn}(({cls_struct(cq)}*){tv}.obj" + (", " + ", ".join(arg_codes) if arg_codes else "") + ")"
                if rv is not None:
                    cases.append(f"case {idx}: {rv} = {call}; break;")
                else:
                    cases.append(f"case {idx}: {call}; break;")
            stmts.append("switch (" + tv + ".tag) { " + " ".join(cases) + " }")
            stmts.append(f"{rv};" if rv else "0;")
            return "({ " + " ".join(stmts) + " })", ret_ty
        if ot.kind == "result":
            pre = result_prefix(ot)
            if name == "is_ok":
                return f"{pre}is_ok({oc})", T("bool")
            if name == "is_err":
                return f"(!{pre}is_ok({oc}))", T("bool")
            if name == "ok":
                return f"{pre}unwrap_ok({oc})", ot.elem
            if name == "err":
                return f"{pre}unwrap_err({oc})", ot.val
            if name == "unwrap_or":
                tmp = self.fresh("r")
                return f"({{ {c_type(ot)} {tmp} = {oc}; {tmp}.tag ? {tmp}.u.ok : ({arg_codes[0]}); }})", ot.elem
            raise PvError(f"codegen: unknown Result method '{name}'", e["line"])
        if ot.kind == "class":
            _owner = None
            minfo = None
            _q = ot.cls
            _seen = set()
            while _q and _q not in _seen:
                _seen.add(_q)
                _ci = self.checker.classes.get(_q)
                if _ci is None:
                    break
                if name in _ci["methods"]:
                    _owner = _q
                    minfo = _ci["methods"][name]
                    break
                _q = _ci.get("base")
            if minfo is None:
                raise PvError(f"codegen: class has no method '{name}'", e["line"])
            mnode = minfo["node"]
            self_code = oc if _owner == ot.cls else f"(({cls_struct(_owner)}*)({oc}))"
            if _owner in e.get("trait_insts", {}):
                _fd = self.checker.funcs[e["trait_insts"][_owner]]["node"]
                return self._emit_call(_fd['cname'], [self_code], e["args"], _fd["sig"][0][1:], _fd["sig"][1]), _fd["sig"][1]
            return self._emit_call(mnode['cname'], [self_code], e["args"], mnode["sig"][0][1:], mnode["sig"][1]), mnode["sig"][1]
        if ot.kind == "dict":
            pre = map_prefix(ot)
            if name == "get":
                return f"{pre}get_or_abort({oc}, {arg_codes[0]})", ot.val
            if name == "contains":
                return f"{pre}contains({oc}, {arg_codes[0]})", T("bool")
            if name == "keys":
                return f"{pre}keys({oc})", T("list", ot.elem)
            if name == "values":
                return f"{pre}values({oc})", T("list", ot.val)
            if name == "remove":
                if e["obj"]["k"] != "name":
                    raise PvError("dict.remove() target must be a dict variable in Pyvor", e["line"])
                return f"{pre}remove({self._addr_of(e['obj']['id'])}, {arg_codes[0]})", T("bool")
            if name == "set":
                if e["obj"]["k"] != "name":
                    raise PvError("dict.set() target must be a dict variable in Pyvor", e["line"])
                kc = self._copy_for_assign(arg_codes[0], ot.elem, e["args"][0])
                vc = self._copy_for_assign(arg_codes[1], ot.val, e["args"][1])
                kc = self._retain_if_borrowed_str(kc, ot.elem, e["args"][0])
                vc = self._retain_if_borrowed_str(vc, ot.val, e["args"][1])
                return f"{pre}set({self._addr_of(e['obj']['id'])}, {kc}, {vc})", T("void")
            raise PvError(f"codegen: unknown dict method '{name}'", e["line"])
        if ot.kind == "list" and name in ("pop", "remove", "index", "count", "insert", "reserve"):
            pre = vec_prefix(ot.elem)
            if name == "reserve":
                if e["obj"]["k"] != "name":
                    raise PvError("reserve() target must be a list variable in Pyvor", e["line"])
                return f"{pre}reserve({self._addr_of(e['obj']['id'])}, {arg_codes[0]})", T("void")
            if name == "index":
                return f"{pre}indexof({oc}, {arg_codes[0]})", T("int")
            if name == "count":
                return f"{pre}count({oc}, {arg_codes[0]})", T("int")
            if e["obj"]["k"] != "name":
                raise PvError(f"{name}() target must be a list variable in Pyvor", e["line"])
            if name == "pop":
                return f"{pre}pop({self._addr_of(e['obj']['id'])})", ot.elem
            if name == "remove":
                return f"{pre}remove({self._addr_of(e['obj']['id'])}, {arg_codes[0]})", T("bool")
            raise PvError("insert() can only be used as a statement on a list variable", e["line"])
        if name == "append":
            raise PvError("append() can only be used as a statement on a list variable", e["line"])
        if name == "upper":
            return f"pv_supper({oc})", T("str")
        if name == "lower":
            return f"pv_slower({oc})", T("str")
        if name == "strip":
            return f"pv_sstrip({oc})", T("str")
        if name == "replace":
            return f"pv_sreplace({oc}, {arg_codes[0]}, {arg_codes[1]})", T("str")
        if name == "split":
            return f"pv_ssplit({oc}, {arg_codes[0]})", T("list", T("str"))
        if name == "join":
            return f"pv_sjoin({oc}, {arg_codes[0]})", T("str")
        raise PvError(f"codegen: unknown method '{name}'", e["line"])

    # -- statements ----------------------------------------------------------

    def gen_expr_stmt_lines(self, e, ind):
        if e["k"] == "call" and e["fn"]["k"] == "name" and e["fn"]["id"] == "print":
            lines = []
            temps = []
            for idx, a in enumerate(e["args"]):
                ac, at = self.gen_expr(a)
                if idx > 0:
                    lines.append(f"{ind}putchar(' ');")
                if deref(at).kind == "str" and self._is_temp_str(a):
                    tmp = self.fresh("p")
                    lines.append(f"{ind}PvStr {tmp} = {ac};")
                    lines.append(f"{ind}{print_fn(at)}({tmp});")
                    temps.append(f"pv_str_decref({tmp});")
                elif deref(at).kind in ("list", "dict") and self._is_temp_container(a):
                    tmp = self.fresh("c")
                    lines.append(f"{ind}{c_type(at)} {tmp} = {ac};")
                    lines.append(f"{ind}{print_fn(at)}({tmp});")
                    if deref(at).kind == "list":
                        temps.append(f"{vec_prefix(deref(at).elem)}free({tmp});")
                    else:
                        temps.append(f"{map_prefix(deref(at))}free({tmp});")
                else:
                    lines.append(f"{ind}{print_fn(at)}({ac});")
            lines.append(f"{ind}putchar('\\n');")
            for t in temps:
                lines.append(f"{ind}{t}")
            return lines
        if (e["k"] == "method" and e["name"] == "exit" and e["obj"]["k"] == "name"
                and e["obj"]["id"] == "os"):
            ac, _t = self.gen_expr(e["args"][0])
            return [f"{ind}exit((int)({ac}));"]
        if e["k"] == "call" and e["fn"]["k"] == "name" and e["fn"]["id"] in ("assert", "assert_eq", "assert_ne"):
            nm = e["fn"]["id"]
            line = e["line"]
            if nm == "assert":
                cc, _ct = self.gen_expr(e["args"][0])
                cond = f"(({cc}) == 0)"
                if len(e["args"]) == 2:
                    mc, _mt = self.gen_expr(e["args"][1])
                    msg = f"pv_cstr({mc})"
                else:
                    msg = f"\"assertion failed at line {line}\""
            else:
                lc, lt = self.gen_expr(e["args"][0])
                rc, rt = self.gen_expr(e["args"][1])
                eqc, _et = self._gen_binop_with_temps("==", e["args"][0], lc, lt, e["args"][1], rc, rt, line)
                cond = f"({eqc})" if nm == "assert_ne" else f"(!({eqc}))"
                msg = f"\"{nm} failed at line {line}\""
            return [f"{ind}if ({cond}) pv_assert_fail({msg});"]
        if e["k"] == "method" and e["name"] == "set" and e["obj"]["k"] == "name":
            ot = deref(self.node_ty(e["obj"]))
            if ot.kind == "dict":
                kc, _kt = self.gen_expr(e["args"][0])
                vc, _vt = self.gen_expr(e["args"][1])
                kc = self._retain_if_borrowed_str(kc, _kt, e["args"][0])
                vc = self._retain_if_borrowed_str(vc, _vt, e["args"][1])
                addr = self._addr_of(e["obj"]["id"])
                lines = []
                _olds = self._elem_free_stmt(f"{map_prefix(ot)}get_or_abort(*{addr}, {kc})", ot.val)
                if _olds:
                    lines.append(f"{ind}if ({map_prefix(ot)}contains(*{addr}, {kc})) {_olds}")
                lines.append(f"{ind}{map_prefix(ot)}set({addr}, {kc}, {vc});")
                return lines
        if e["k"] == "method" and e["name"] == "insert":
            obj = e["obj"]
            if obj["k"] != "name":
                raise PvError("insert() target must be a list variable in Pyvor", e["line"])
            ot = self.node_ty(obj)
            ic, _it = self.gen_expr(e["args"][0])
            vc, _vt = self.gen_expr(e["args"][1])
            vc = self._copy_for_assign(vc, _vt, e["args"][1])
            vc = self._retain_if_borrowed_str(vc, _vt, e["args"][1])
            return [f"{ind}{vec_prefix(ot.elem)}insert({self._addr_of(obj['id'])}, {ic}, {vc});"]
        if e["k"] == "method" and e["name"] == "append":
            obj = e["obj"]
            if obj["k"] != "name":
                raise PvError("append() target must be a list variable in Pyvor v0.1", e["line"])
            ot = self.node_ty(obj)
            vc, _vt = self.gen_expr(e["args"][0])
            vc = self._copy_for_assign(vc, _vt, e["args"][0])
            vc = self._retain_if_borrowed_str(vc, _vt, e["args"][0])
            return [f"{ind}{vec_prefix(ot.elem)}push({self._addr_of(obj['id'])}, {vc});"]
        ec, et = self.gen_expr(e)
        if deref(et).kind == "str" and self._is_temp_str(e):
            tmp = self.fresh("s")
            return [f"{ind}PvStr {tmp} = {ec};", f"{ind}pv_str_decref({tmp});"]
        if deref(et).kind in ("list", "dict") and self._is_temp_container(e):
            tmp = self.fresh("t")
            if deref(et).kind == "list":
                freefn = f"{vec_prefix(deref(et).elem)}free({tmp});"
            else:
                freefn = f"{map_prefix(deref(et))}free({tmp});"
            return [f"{ind}{{ {c_type(et)} {tmp} = {ec}; {freefn} }}"]
        if deref(et).kind == "task" and e["k"] == "call":
            tmp = self.fresh("task")
            return [f"{ind}{{ PvTask_{san_name(deref(et).cls or 'anon')} {tmp} = {ec}; pv_thread_join({tmp}.tid); if ({tmp}.box->refs > 0) {tmp}.box->refs--; if ({tmp}.box->refs == 0 && !{tmp}.box->scoped) free({tmp}.box); }}"]
        if et.kind == "void":
            return [f"{ind}{ec};"]
        return [f"{ind}(void)({ec});"]

    def _debug_hook_lines(self, s, ind, funcdef):
        if funcdef is not None:
            params, _ret = funcdef["sig"]
            var_tys = {}
            for (pname, _a, _l), pty in zip(funcdef["params"], params):
                var_tys[pname] = pty
            var_tys.update(funcdef["locals_conc"])
        else:
            var_tys = dict(self.checker.global_conc)
        line = s["line"]
        out = [f"{ind}{{ if (pv_dbg_should_stop({line})) {{",
               f"{ind}    printf(\"stop at line {line}\\n\");",
               f"{ind}    for (;;) {{",
               f"{ind}        pv_dbg_prompt();",
               f"{ind}        if (!strcmp(pv_dbg_cmd, \"c\")) {{ pv_dbg_step = 0; break; }}",
               f"{ind}        else if (!strcmp(pv_dbg_cmd, \"s\")) {{ pv_dbg_step = 1; break; }}",
               f"{ind}        else if (!strncmp(pv_dbg_cmd, \"b \", 2)) {{ int _l = atoi(pv_dbg_cmd + 2); if (_l >= 0 && _l < 100000) pv_dbg_breaks[_l] = 1; printf(\"breakpoint at %d\\n\", _l); }}"]
        out.append(f"{ind}        else if (!strncmp(pv_dbg_cmd, \"p \", 2)) {{")
        first = True
        for vname, vty in var_tys.items():
            kw = "if" if first else "else if"
            first = False
            out.append(f"{ind}            {kw} (!strcmp(pv_dbg_cmd + 2, \"{vname}\")) {{ {print_fn(vty)}(v_{vname}); putchar('\\n'); }}")
        if var_tys:
            out.append(f"{ind}            else printf(\"no such variable\\n\");")
        else:
            out.append(f"{ind}            printf(\"no such variable\\n\");")
        out.append(f"{ind}        }}")
        out.append(f"{ind}        else if (!strcmp(pv_dbg_cmd, \"bt\")) {{ pv_dbg_backtrace(); }}")
        out.append(f"{ind}        else if (!strncmp(pv_dbg_cmd, \"w \", 2)) {{")
        _wfirst = True
        for vname, vty in var_tys.items():
            _kw = "if" if _wfirst else "else if"
            _wfirst = False
            out.append(f"{ind}            {_kw} (!strcmp(pv_dbg_cmd + 2, \"{vname}\")) {{"
                       f" char _pv_wb[512]; pv_dbg_set_watch(\"{vname}\", "
                       f"pv_dbg_str({tostr_fn(vty)}(v_{vname}), _pv_wb, sizeof _pv_wb)); }}")
        out.append(f"{ind}            else printf(\"no such variable\\n\");")
        out.append(f"{ind}        }}")
        out.append(f"{ind}        else if (pv_dbg_cmd[0] == 'q') exit(0);")
        out.append(f"{ind}        else printf(\"commands: c continue, s step, b <line>, p <var>, w <var>, bt, q quit\\n\");")
        out.append(f"{ind}    }}")
        out.append(f"{ind}}} }}")
        # Watchpoint check: runs at every hook, even when not stopping, so a
        # watched variable changing between breakpoints forces a stop.
        if var_tys:
            wlines = [f"{ind}if (!pv_dbg_step && pv_dbg_nwatch > 0) {{",
                      f"{ind}    char _pv_dbuf[512];"]
            for vname, vty in var_tys.items():
                wlines.append(f"{ind}    {{ char _pv_wb[512]; snprintf(_pv_dbuf, sizeof _pv_dbuf, \"%s\", "
                              f"pv_dbg_str({tostr_fn(vty)}(v_{vname}), _pv_wb, sizeof _pv_wb));")
                wlines.append(f"{ind}        for (int _pv_wi = 0; _pv_wi < pv_dbg_nwatch; _pv_wi++) {{")
                wlines.append(f"{ind}            if (!strcmp(pv_dbg_watch[_pv_wi], \"{vname}\") && strcmp(pv_dbg_wval[_pv_wi], _pv_dbuf)) {{")
                wlines.append(f"{ind}                strcpy(pv_dbg_wval[_pv_wi], _pv_dbuf);")
                wlines.append(f"{ind}                printf(\"watch {vname} changed to %s\\n\", _pv_dbuf);")
                wlines.append(f"{ind}                pv_dbg_step = 1;")
                wlines.append(f"{ind}            }}")
                wlines.append(f"{ind}        }}")
                wlines.append(f"{ind}    }}")
            wlines.append(f"{ind}}}")
            out += wlines
        return out

    def gen_stmts(self, stmts, level, funcdef=None):
        lines = []
        ind = "    " * level
        for s in stmts:
            if self.debug_mode and s["k"] not in ("funcdef", "classdef", "enumdef", "traitdef", "impldef", "externdef", "import"):
                lines.extend(self._debug_hook_lines(s, ind, funcdef))
            lines.extend(self.gen_stmt(s, level, funcdef))
        return lines

    def gen_stmt(self, s, level, funcdef=None):
        ind = "    " * level
        k = s["k"]
        if k == "import":
            return [f"{ind}/* import {s['name']} */"]
        if k == "externdef":
            return [f"{ind}/* extern {s['name']} -> {s['symbol']} */"]
        if k == "enumdef":
            return [f"{ind}/* enum {s['name']} */"]
        if k in ("traitdef", "impldef"):
            return [f"{ind}/* {k} {s.get('name', s.get('trait',''))} */"]
        if k == "annassign":
            if s["expr"] is not None:
                ec, et = self.gen_expr(s["expr"])
                at = resolve_ty(s["ty"], "int")
                ec = self._promote(ec, et, at)
                ec = self._copy_for_assign(ec, at, s["expr"])
                if at.kind == "str":
                    tmp = self.fresh("s")
                    init = ec if self._is_temp_str(s["expr"]) else f"pv_str_retain({ec})"
                    return [f"{ind}PvStr {tmp} = {init};",
                            f"{ind}pv_str_decref(v_{s['name']});",
                            f"{ind}v_{s['name']} = {tmp};"]
                if deref(at).kind in ("list", "dict", "builder"):
                    tmp = self.fresh("c")
                    lines = [f"{ind}{c_type(at)} {tmp} = {ec};"]
                    if s["name"] not in self.cur_ptr_params:
                        lines += self._free_value_lines(ind, f"v_{s['name']}", at)
                    lines.append(f"{ind}{self._deref_name(s['name'])} = {tmp};")
                    return lines
                ec = self._cast_class(ec, et, at)
                ec = self._trait_wrap(ec, et, at)
                return [f"{ind}v_{s['name']} = {ec};"]
            at = resolve_ty(s["ty"], "int")
            return [f"{ind}v_{s['name']} = {zero_expr(at)};"]
        if k == "assign":
            ec, et = self.gen_expr(s["expr"])
            ec = self._copy_for_assign(ec, et, s["expr"])
            if deref(et).kind == "str":
                tmp = self.fresh("s")
                init = ec if self._is_temp_str(s["expr"]) else f"pv_str_retain({ec})"
                return [f"{ind}PvStr {tmp} = {init};",
                        f"{ind}pv_str_decref(v_{s['name']});",
                        f"{ind}v_{s['name']} = {tmp};"]
            if deref(et).kind in ("list", "dict", "builder"):
                tmp = self.fresh("c")
                lines = [f"{ind}{c_type(deref(et))} {tmp} = {ec};"]
                if s["name"] not in self.cur_ptr_params:
                    lines += self._free_value_lines(ind, f"v_{s['name']}", et)
                lines.append(f"{ind}{self._deref_name(s['name'])} = {tmp};")
                return lines
            ec = self._cast_class(ec, et, self._var_ty(s["name"], funcdef))
            ec = self._trait_wrap(ec, et, self._var_ty(s["name"], funcdef))
            return [f"{ind}v_{s['name']} = {ec};"]
        if k == "augassign" and s.get("target") is not None:
            tgt = s["target"]
            vc, vt = self.gen_expr(s["expr"])
            if tgt["k"] == "attr":
                oc, ot = self.gen_expr(tgt["obj"])
                fty = {n: t for n, t, _d in self.checker.classes[ot.cls]["fields_conc"]}[tgt["name"]]
                otmp = self.fresh("o")
                lines = [f"{ind}{c_type(ot)} {otmp} = {oc};"]
                cur = f"({otmp}->{tgt['name']})"
                code, _rt = self.gen_binop(s["op"], cur, fty, vc, vt, s["line"])
                if deref(fty).kind == "str":
                    tmp = self.fresh("s")
                    lines.append(f"{ind}PvStr {tmp} = {code};")
                    lines.append(f"{ind}pv_str_decref({cur});")
                    lines.append(f"{ind}({otmp})->{tgt['name']} = {tmp};")
                else:
                    lines.append(f"{ind}({otmp})->{tgt['name']} = {code};")
                return lines
            # index target
            oc, ot = self.gen_expr(tgt["obj"])
            ic, _it = self.gen_expr(tgt["idx"])
            lines = []
            if ot.kind == "list":
                curty = ot.elem
                otmp = self.fresh("o")
                itmp = self.fresh("i")
                lines = [f"{ind}{c_type(ot)} {otmp} = {oc};",
                         f"{ind}int64_t {itmp} = {ic};"]
                cur = f"{vec_prefix(curty)}get({otmp}, {itmp})"
                code, _rt = self.gen_binop(s["op"], cur, curty, vc, vt, s["line"])
                if deref(curty).kind == "str":
                    tmp = self.fresh("s")
                    lines.append(f"{ind}PvStr {tmp} = {code};")
                    lines.append(f"{ind}pv_str_decref({cur});")
                    lines.append(f"{ind}{vec_prefix(curty)}set({otmp}, {itmp}, {tmp});")
                else:
                    lines.append(f"{ind}{vec_prefix(curty)}set({otmp}, {itmp}, {code});")
                return lines
            if ot.kind == "dict":
                curty = ot.val
                if tgt["obj"]["k"] == "name":
                    addr = self._addr_of(tgt["obj"]["id"])
                    occ = oc
                elif tgt["obj"]["k"] == "attr":
                    occ, _ot2 = self.gen_expr(tgt["obj"])
                    addr = f"&({occ}->{tgt['obj']['name']})"
                    occ = f"(({occ})->{tgt['obj']['name']})"
                else:
                    otmp = self.fresh("o")
                    lines.append(f"{ind}{c_type(ot)} {otmp} = {oc};")
                    addr = f"&{otmp}"
                    occ = otmp
                    lines = lines
                cur = f"{map_prefix(ot)}get_or_abort({occ}, {ic})"
                code, _rt = self.gen_binop(s["op"], cur, curty, vc, vt, s["line"])
                if deref(curty).kind == "str":
                    tmp = self.fresh("s")
                    lines.append(f"{ind}PvStr {tmp} = {code};")
                    lines.append(f"{ind}if ({map_prefix(ot)}contains({occ}, {ic})) pv_str_decref({cur});")
                    lines.append(f"{ind}{map_prefix(ot)}set({addr}, {ic}, {tmp});")
                else:
                    lines.append(f"{ind}{map_prefix(ot)}set({addr}, {ic}, {code});")
                return lines
            raise PvError("codegen: unsupported augmented assignment target", s["line"])
        if k == "augassign":
            # current variable type: from node left name type stored by checker via env;
            # recover from the resolved local maps of the enclosing function/main.
            lt = self._var_ty(s["name"], funcdef)
            ec, et = self.gen_expr(s["expr"])
            tgt_code = self._deref_name(s["name"])
            code, rt = self.gen_binop(s["op"], tgt_code, lt, ec, et, s["line"])
            if deref(lt).kind == "str":
                tmp = self.fresh("s")
                return [f"{ind}PvStr {tmp} = {code};",
                        f"{ind}pv_str_decref({tgt_code});",
                        f"{ind}{tgt_code} = {tmp};"]
            return [f"{ind}{tgt_code} = {code};"]
        if k == "attrassign":
            oc, _ot = self.gen_expr(s["obj"])
            vc, _vt = self.gen_expr(s["expr"])
            vc = self._copy_for_assign(vc, _vt, s["expr"])
            vc = self._retain_if_borrowed_str(vc, _vt, s["expr"])
            lines = self._free_value_lines(ind, f"(({oc})->{s['name']})", _vt)
            lines.append(f"{ind}({oc})->{s['name']} = {vc};")
            return lines
        if k == "indexassign":
            oc, ot = self.gen_expr(s["obj"])
            ic, _it = self.gen_expr(s["idx"])
            vc, _vt = self.gen_expr(s["expr"])
            vc = self._copy_for_assign(vc, _vt, s["expr"])
            vc = self._retain_if_borrowed_str(vc, _vt, s["expr"])
            lines = []
            if ot.kind == "dict":
                if s["obj"]["k"] not in ("name", "attr"):
                    raise PvError("dict assignment target must be a variable or object field in Pyvor", s["line"])
                _old_stmt = self._elem_free_stmt(f"{map_prefix(ot)}get_or_abort({oc}, {ic})", ot.val)
                if _old_stmt:
                    lines.append(f"{ind}if ({map_prefix(ot)}contains({oc}, {ic})) {_old_stmt}")
                lines.append(f"{ind}{map_prefix(ot)}set(&({oc}), {ic}, {vc});")
                return lines
            lines += self._free_value_lines(ind, f"{vec_prefix(ot.elem)}get({oc}, {ic})", ot.elem)
            lines.append(f"{ind}{vec_prefix(ot.elem)}set({oc}, {ic}, {vc});")
            return lines
        if k == "exprstmt":
            return self.gen_expr_stmt_lines(s["expr"], ind)
        if k == "try":
            uid = self.counter
            self.counter += 1
            lines = [f"{ind}{{", f"{ind}    jmp_buf _pv_try{uid};",
                     f"{ind}    int _pv_sv{uid} = pv_jmp_depth;",
                     f"{ind}    if (setjmp(pv_jmp_stack[pv_jmp_depth++]) == 0) {{"]
            lines.extend(self.gen_stmts(s["body"], level + 2, funcdef))
            lines.append(f"{ind}    }} else {{")
            _first = True
            for kind, var, hbody, _hl in s["handlers"]:
                if kind is None:
                    if _first:
                        lines.append(f"{ind}        if (1) {{")
                    else:
                        lines.append(f"{ind}        else {{")
                elif _first:
                    lines.append(f"{ind}        if (strcmp(pv_error_kind_name(), \"{kind}\") == 0) {{")
                else:
                    lines.append(f"{ind}        else if (strcmp(pv_error_kind_name(), \"{kind}\") == 0) {{")
                if var:
                    lines.append(f"{ind}            v_{var} = pv_scopy(pv_error_msg, (int64_t)strlen(pv_error_msg));")
                lines.extend(self.gen_stmts(hbody, level + 3, funcdef))
                lines.append(f"{ind}        }}")
                _first = False
            if s["handlers"][-1][0] is not None:
                lines.append(f"{ind}        else {{ pv_jmp_depth = _pv_sv{uid}; pv_bounds_fail(pv_error_msg); }}")
            lines.append(f"{ind}    }}")
            lines.append(f"{ind}    pv_jmp_depth = _pv_sv{uid};")
            lines.append(f"{ind}}}")
            # setjmp is unavailable on the WASI target: run the body bare there.
            wasi_lines = self.gen_stmts(s["body"], level, funcdef)
            return [f"{ind}#ifndef __wasi__"] + lines + [f"{ind}#else"] + wasi_lines + [f"{ind}#endif"]
        if k == "match":
            ec, et = self.gen_expr(s["expr"])
            tmp = self.fresh("m")
            lines = [f"{ind}{{", f"{ind}    {c_type(et)} {tmp} = {ec};"]
            first = True
            for (pat, body), resolved in zip(s["cases"], s["resolved"]):
                kw = "if" if first else "else if"
                if resolved is None:
                    lines.append(f"{ind}    else {{")
                else:
                    lines.append(f"{ind}    {kw} (({tmp}.tag == {resolved['idx']})) {{")
                    for bname, (fname, fty) in zip(resolved["bindings"], resolved["fields"]):
                        _bc = f"{tmp}.u.v{resolved['idx']}.{fname}"
                        _bc = self._copy_for_assign(_bc, fty, {"k": "name"})
                        _bc = self._retain_if_borrowed_str(_bc, fty, {"k": "name"})
                        lines.append(f"{ind}        v_{bname} = {_bc};")
                lines.extend(self.gen_stmts(body, level + 2, funcdef))
                lines.append(f"{ind}    }}")
                first = False
            lines.append(f"{ind}}}")
            return lines
        if k == "if":
            lines = []
            first = True
            for cond, body in s["cases"]:
                cc, _ct = self.gen_expr(cond)
                kw = "if" if first else "else if"
                lines.append(f"{ind}{kw} (({cc}) != 0) {{")
                lines.extend(self.gen_stmts(body, level + 1, funcdef))
                lines.append(f"{ind}}}")
                first = False
            if s["orelse"]:
                lines.append(f"{ind}else {{")
                lines.extend(self.gen_stmts(s["orelse"], level + 1, funcdef))
                lines.append(f"{ind}}}")
            return lines
        if k == "while":
            cc, _ct = self.gen_expr(s["cond"])
            lines = [f"{ind}while (({cc}) != 0) {{"]
            lines.extend(self.gen_stmts(s["body"], level + 1, funcdef))
            lines.append(f"{ind}}}")
            return lines
        if k == "scope":
            uid = self.counter
            self.counter += 1
            lines = [f"{ind}{{",
                     f"{ind}    PvScopeHolder* _pv_h{uid} __attribute__((cleanup(pv_scope_cleanup))) = pv_scope_enter();"]
            lines.extend(self.gen_stmts(s["body"], level + 1, funcdef))
            lines.append(f"{ind}}}")
            return lines
        if k == "for":
            return self.gen_for(s, level, funcdef)
        if k == "return":
            if funcdef is None:
                lines = []
                if s["expr"] is not None:
                    ec, _et = self.gen_expr(s["expr"])
                    lines.append(f"{ind}(void)({ec});")
                lines.append(f"{ind}return 0;")
                return lines
            _params, ret = funcdef["sig"]
            decs = [f"{ind}pv_str_decref(v_{n});" for n in self._str_local_names(funcdef)] + \
                   self._free_local_lines(ind, funcdef)
            if s["expr"] is None:
                if ret.kind == "void":
                    return decs + [f"{ind}return;"]
                return decs + [f"{ind}return {zero_expr(ret)};"]
            ec, et = self.gen_expr(s["expr"])
            if ret.kind == "void":
                if deref(et).kind == "str" and self._is_temp_str(s["expr"]):
                    tmp = self.fresh("s")
                    return [f"{ind}PvStr {tmp} = {ec};"] + decs + \
                           [f"{ind}pv_str_decref({tmp});", f"{ind}return;"]
                if decs:
                    tmp = self.fresh("r")
                    return [f"{ind}{c_type(deref(et))} {tmp} = {ec};"] + decs + [f"{ind}return;"]
                return [f"{ind}(void)({ec});", f"{ind}return;"]
            ec = self._promote(ec, et, ret)
            ec = self._copy_for_assign(ec, ret, s["expr"])
            ec = self._cast_class(ec, et, ret)
            ec = self._trait_wrap(ec, et, ret)
            if deref(ret).kind == "str" and not self._is_temp_str(s["expr"]):
                ec = f"pv_str_retain({ec})"
            if decs:
                # Evaluate the return value BEFORE releasing locals: the
                # expression may read them (e.g. return f(local)).
                tmp = self.fresh("r")
                return [f"{ind}{c_type(deref(ret))} {tmp} = {ec};"] + decs + \
                       [f"{ind}return {tmp};"]
            return [f"{ind}return {ec};"]
        if k == "break":
            return [f"{ind}break;"]
        if k == "continue":
            return [f"{ind}continue;"]
        if k == "pass":
            return [f"{ind}(void)0;"]
        raise PvError(f"codegen: unsupported statement {k}", s["line"])

    def _var_ty(self, name, funcdef):
        if funcdef is not None:
            params, _ret = funcdef["sig"]
            for (pname, _a, _l), pt in zip(funcdef["params"], params):
                if pname == name:
                    return pt
            if name in funcdef["locals_conc"]:
                return funcdef["locals_conc"][name]
        else:
            if name in self.checker.global_conc:
                return self.checker.global_conc[name]
        return T("int")

    def _root_name(self, e):
        while isinstance(e, dict) and e.get("k") in ("index", "attr", "slice"):
            e = e.get("obj")
        if isinstance(e, dict) and e.get("k") == "name":
            return e["id"]
        return None

    def _body_may_mutate(self, body, target):
        # Conservative scan: may `body` mutate or escape `target`?
        # Plain rebinding (assign/annassign to target) is safe: the shallow
        # temp still snapshots the old buffer, exactly like the clone path.
        # Assignment *copies* containers (value semantics), so aliasing via
        # assignment cannot mutate the original either. Function calls are
        # the unsafe case (container params are by-reference), as are direct
        # mutations (append/pop/index-assign/augassign/method calls).
        hit = []

        def walk(o):
            if hit:
                return
            if isinstance(o, dict):
                kk = o.get("k")
                if kk == "augassign" and o.get("name") == target:
                    hit.append(1)
                    return
                if kk in ("indexassign", "attrassign") and (
                        self._root_name(o.get("obj")) == target or self._root_name(o.get("expr")) == target):
                    hit.append(1)
                    return
                if kk == "method":
                    if self._root_name(o.get("obj")) == target:
                        hit.append(1)
                        return
                    for a in o.get("args", []):
                        if self._root_name(a) == target:
                            hit.append(1)
                            return
                if kk == "call":
                    for a in o.get("args", []):
                        if self._root_name(a) == target:
                            hit.append(1)
                            return
                for v in o.values():
                    walk(v)
            elif isinstance(o, (list, tuple)):
                for v in o:
                    walk(v)

        walk(body)
        return bool(hit)

    def gen_for(self, s, level, funcdef):
        ind = "    " * level
        uid = self.counter
        self.counter += 1
        it = s["it"]
        var = f"v_{s['var']}"
        lines = []
        if it["k"] == "call" and it["fn"]["k"] == "name" and it["fn"]["id"] == "range":
            codes = [self.gen_expr(a)[0] for a in it["args"]]
            if len(codes) == 1:
                lo, hi, step = "0", codes[0], "1"
            elif len(codes) == 2:
                lo, hi, step = codes[0], codes[1], "1"
            else:
                lo, hi, step = codes[0], codes[1], codes[2]
            lines.append(f"{ind}{{")
            lines.append(f"{ind}    int64_t _pv_lo{uid} = {lo};")
            lines.append(f"{ind}    int64_t _pv_hi{uid} = {hi};")
            lines.append(f"{ind}    int64_t _pv_step{uid} = {step};")
            lines.append(f"{ind}    if (_pv_step{uid} == 0) pv_bounds_fail(\"range step cannot be zero\");")
            lines.append(f"{ind}    for (int64_t _pv_i{uid} = _pv_lo{uid}; _pv_step{uid} > 0 ? _pv_i{uid} < _pv_hi{uid} : _pv_i{uid} > _pv_hi{uid}; _pv_i{uid} += _pv_step{uid}) {{")
            lines.append(f"{ind}        {var} = _pv_i{uid};")
            lines.extend(self.gen_stmts(s["body"], level + 2, funcdef))
            lines.append(f"{ind}    }}")
            lines.append(f"{ind}}}")
            return lines
        oc, ot = self.gen_expr(it)
        if ot.kind == "list":
            target = it["id"] if it["k"] == "name" else None
            may_mutate = target is None or self._body_may_mutate(s["body"], target)
            if self._is_temp_container(it):
                snap = oc
                may_mutate = True
            else:
                snap = self._clone_if(oc, ot) if may_mutate else oc
            lines.append(f"{ind}{{")
            lines.append(f"{ind}    {c_type(ot)} _pv_v{uid} = {snap};")
            lines.append(f"{ind}    for (int64_t _pv_i{uid} = 0; _pv_i{uid} < _pv_v{uid}.n; _pv_i{uid}++) {{")
            lines.append(f"{ind}        {var} = {self._clone_if(f'_pv_v{uid}.d[_pv_i{uid}]', ot.elem)};")
            lines.extend(self.gen_stmts(s["body"], level + 2, funcdef))
            lines.append(f"{ind}    }}")
            if may_mutate:
                lines.append(f"{ind}    {vec_prefix(ot.elem)}free(_pv_v{uid});")
            lines.append(f"{ind}}}")
            return lines
        if ot.kind == "dict":
            _dict_temp = self._is_temp_container(it)
            lines.append(f"{ind}{{")
            if _dict_temp:
                lines.append(f"{ind}    {c_type(ot)} _pv_d{uid} = {oc};")
                lines.append(f"{ind}    {c_type(T('list', ot.elem))} _pv_v{uid} = {map_prefix(ot)}keys(_pv_d{uid});")
            else:
                lines.append(f"{ind}    {c_type(T('list', ot.elem))} _pv_v{uid} = {map_prefix(ot)}keys({oc});")
            lines.append(f"{ind}    for (int64_t _pv_i{uid} = 0; _pv_i{uid} < _pv_v{uid}.n; _pv_i{uid}++) {{")
            lines.append(f"{ind}        {var} = _pv_v{uid}.d[_pv_i{uid}];")
            lines.extend(self.gen_stmts(s["body"], level + 2, funcdef))
            lines.append(f"{ind}    }}")
            lines.append(f"{ind}    free(_pv_v{uid}.d);")
            if _dict_temp:
                lines.append(f"{ind}    {self._elem_free_stmt('_pv_d' + str(uid), ot)}")
            lines.append(f"{ind}}}")
            return lines
        if ot.kind == "str":
            lines.append(f"{ind}{{")
            lines.append(f"{ind}    PvStr _pv_s{uid} = {oc};")
            lines.append(f"{ind}    for (int64_t _pv_i{uid} = 0; _pv_i{uid} < _pv_s{uid}.n; _pv_i{uid}++) {{")
            lines.append(f"{ind}        pv_str_decref({var});")
            lines.append(f"{ind}        {var} = pv_sidx_str(_pv_s{uid}, _pv_i{uid});")
            lines.extend(self.gen_stmts(s["body"], level + 2, funcdef))
            lines.append(f"{ind}    }}")
            if self._is_temp_str(it):
                lines.append(f"{ind}    pv_str_decref(_pv_s{uid});")
            lines.append(f"{ind}}}")
            return lines
        raise PvError("codegen: unsupported for-loop iterable", s["line"])

    # -- functions / program ---------------------------------------------------

    def gen_function(self, fd):
        params, ret = fd["sig"]
        self.cur_ptr_params = {pname for (pname, _a, _l), p in zip(fd["params"], params)
                                if deref(p).kind in self._PTR_KINDS}
        ps = ", ".join(f"{self._param_ctype(p)} v_{pname}" for (pname, _a, _l), p in zip(fd["params"], params))
        cname = fd.get("cname") or ("pv_fn_" + fd["name"])
        lines = [f"static {c_type(ret)} {cname}({ps or 'void'}) {{"]
        if self.debug_mode:
            lines.append(f"    pv_dbg_enter(\"{c_escape(fd.get('qualname') or fd['name'])}\");")
            lines.append("#if defined(__GNUC__) || defined(__clang__)")
            lines.append("    __attribute__((cleanup(pv_dbg_anchor_cleanup))) int _pv_dbg_anchor = 0; (void)_pv_dbg_anchor;")
            lines.append("#endif")
        pnames = {p[0] for p in fd["params"]}
        for lname, lty in fd["locals_conc"].items():
            if lname in pnames:
                continue
            lines.append(f"    {c_type(lty)} v_{lname} = {zero_expr(lty)};")
        lines.extend(self.gen_stmts(fd["body"], 1, fd))
        for n in self._str_local_names(fd):
            lines.append(f"    pv_str_decref(v_{n});")
        lines.extend(self._free_local_lines("    ", fd))
        if ret.kind != "void":
            lines.append(f"    return {zero_expr(ret)};")
        lines.append("}")
        return "\n".join(lines) + "\n"

    def _file_for_prefix(self, prefix):
        for f in self.files:
            if f["prefix"] == prefix:
                return f
        return self.files[0]

    def _thr_name(self, qual):
        return "pv_thr_" + san_name(qual)

    def _gen_thread_wrapper(self, qual):
        fd = self.checker.funcs[qual]["node"]
        params, _ret = fd["sig"]
        lines = [f"static void* {self._thr_name(qual)}(void* _pv_boxv) {{",
                 "    PvThrBox* _pv_box = (PvThrBox*)_pv_boxv;"]
        if params:
            pty = deref(params[0])
            at = c_type(pty)
            if pty.kind in self._PTR_KINDS:
                argc = f"(({at}*)_pv_box->data)"
            elif pty.kind == "class":
                argc = f"(({at})_pv_box->data)"
            else:
                argc = f"(*(({at}*)_pv_box->data))"
            lines.append(f"    (void){fd['cname']}({argc});")
            if pty.kind != "class":
                if pty.kind in self._PTR_KINDS:
                    _vfree = self._elem_free_stmt(f"(*(({at}*)_pv_box->data))", pty)
                    if _vfree:
                        lines.append(f"    {_vfree}")
                lines.append("    free(_pv_box->data);")
        else:
            lines.append(f"    (void){fd['cname']}();")
        lines.append("    pv_thr_done[_pv_box->id] = 1;")
        lines.append("    free(_pv_box);")
        lines.append("    return NULL;")
        lines.append("}")
        return "\n".join(lines) + "\n"

    def generate(self):
        self.collect()
        self.thread_wrappers = {}
        body_parts = []
        for f in self.files:
            self.cur_prefix = f["prefix"]
            self.cur_aliases = f["aliases"]
            for s in f["stmts"]:
                if s["k"] == "funcdef" and not s.get("tparams"):
                    body_parts.append(self.gen_function(s))
        for iqual in self.checker.instantiated_quals:
            info = self.checker.funcs[iqual]
            self.cur_prefix = info["prefix"]
            _f = self._file_for_prefix(info["prefix"])
            self.cur_aliases = _f["aliases"]
            body_parts.append(self.gen_function(info["node"]))
        for qual, cinfo in self.checker.classes.items():
            f = self._file_for_prefix(cinfo["prefix"])
            self.cur_prefix = f["prefix"]
            self.cur_aliases = f["aliases"]
            for _mn, minfo in cinfo["methods"].items():
                if minfo["node"].get("tparams"):
                    continue  # generic methods are generated per instantiation
                body_parts.append(self.gen_function(minfo["node"]))
        entry = self.files[0]
        self.cur_prefix = entry["prefix"]
        self.cur_aliases = entry["aliases"]
        self.cur_ptr_params = set()
        lines = ["int main(int argc, char** argv) {", "    pv_argc = argc; pv_argv = argv;"]
        if self.debug_mode:
            lines.append('    pv_dbg_enter("main");')
        if self.test_mode:
            tests = [s for s in self.funcdefs if s["name"].startswith("test_") and not s["params"]]
            lines.append("    volatile int fails = 0;")
            lines.append("    pv_test_active = 1;")
            for t in tests:
                lines.append(
                    f"    if (setjmp(pv_test_jmp) == 0) {{ {t['cname']}(); printf(\"PASS %s\\n\", \"{t['name']}\"); }} "
                    f"else {{ fails++; printf(\"FAIL %s\\n\", \"{t['name']}\"); }}"
                )
            lines.append("    pv_test_active = 0;")
            lines.append(f"    printf(\"%d/%d tests passed\\n\", {len(tests)} - fails, {len(tests)});")
            lines.append("    return fails ? 1 : 0;")
            lines.append("}")
            main_part = "\n".join(lines) + "\n"
            wrapper_parts = [self._gen_thread_wrapper(q) for q in self.thread_wrappers]
            parts = [self.header(), _SCALAR_AND_STR_HELPERS, self.vec_helper_defs(),
                     self.map_helper_defs(), self.result_helper_defs(), self.task_helper_defs(), self.split_join_defs(), self.class_helper_defs(),
                     self.enum_helper_defs(), self.trait_helper_defs()]
            return "".join(parts + body_parts + wrapper_parts + [main_part])
        for lname, lty in self.checker.global_conc.items():
            lines.append(f"    {c_type(lty)} v_{lname} = {zero_expr(lty)};")
        top = [s for s in self.stmts if s["k"] not in ("funcdef", "classdef", "import")]
        if not top:
            main_info = self.checker.funcs.get("main")
            if main_info is not None and not main_info["node"]["params"]:
                lines.append(f"    {main_info['node']['cname']}();")
        else:
            lines.extend(self.gen_stmts(top, 1, None))
        lines.append("    return 0;")
        lines.append("}")
        main_part = "\n".join(lines) + "\n"
        wrapper_parts = [self._gen_thread_wrapper(q) for q in self.thread_wrappers]
        parts = [self.header(), _SCALAR_AND_STR_HELPERS, self.vec_helper_defs(),
                 self.map_helper_defs(), self.result_helper_defs(), self.task_helper_defs(), self.split_join_defs(), self.class_helper_defs(),
                 self.enum_helper_defs(), self.trait_helper_defs()]
        return "".join(parts + body_parts + wrapper_parts + [main_part])


# --------------------------------------------------------------------------
# Multi-file loader, project manifest and package manager
# --------------------------------------------------------------------------

def find_project_root(start_dir):
    d = os.path.abspath(start_dir)
    while True:
        if os.path.isfile(os.path.join(d, "pyvor.toml")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def _module_candidates(name, importer_dir, entry_dir, project_root):
    parts = name.split(".")
    roots = []
    for r in (importer_dir, entry_dir, project_root):
        if r and r not in roots:
            roots.append(r)
    cands = []
    for r in roots:
        cands.append(os.path.join(r, *parts) + ".pv")
        cands.append(os.path.join(r, ".pyvor", "packages", *parts) + ".pv")
        cands.append(os.path.join(r, ".pyvor", "packages", parts[0], *(parts if len(parts) == 1 else parts[1:])) + ".pv")
        cands.append(os.path.join(r, ".pyvor", "packages", parts[0], "src", *parts[1:]) + ".pv")
        cands.append(os.path.join(r, parts[0], "src", *parts[1:]) + ".pv")
    return cands


def resolve_module(name, importer_dir, entry_dir, project_root, line=0):
    if "." not in name and name in MODULES:
        return ("builtin", name, None)
    for cand in _module_candidates(name, importer_dir, entry_dir, project_root):
        if os.path.isfile(cand):
            return ("user", name, os.path.abspath(cand))
    where = entry_dir + (f" and project {project_root}" if project_root else "")
    raise PvError(f"unknown module '{name}' (searched {where})", line)


def load_program(entry_path):
    entry_abs = os.path.abspath(entry_path)
    if not os.path.isfile(entry_abs):
        raise PvError(f"cannot read file '{entry_path}'")
    entry_dir = os.path.dirname(entry_abs)
    project_root = find_project_root(entry_dir)
    files = []
    by_qualified = {}
    queue = [(entry_abs, "")]
    seen_paths = {}
    while queue:
        path, prefix = queue.pop(0)
        real = os.path.realpath(path)
        if real in seen_paths:
            continue
        seen_paths[real] = prefix
        try:
            with open(path, encoding="utf-8") as fh:
                src = fh.read()
        except OSError as e:
            raise PvError(f"cannot read file '{path}' ({e.strerror or e})")
        stmts = parse_source(src)
        if prefix:
            for s in stmts:
                if s["k"] not in ("funcdef", "classdef", "import"):
                    raise PvError(
                        f"module '{prefix}' may only contain imports, classes and functions", s["line"])
        finfo = {"stmts": stmts, "prefix": prefix, "aliases": {}, "path": path}
        files.append(finfo)
        if prefix:
            by_qualified[prefix] = finfo
        importer_dir = os.path.dirname(path)
        for s in stmts:
            if s["k"] != "import":
                continue
            kind, qual, mpath = resolve_module(s["name"], importer_dir, entry_dir, project_root, s["line"])
            alias = s.get("alias") or s["name"].split(".")[-1]
            if alias in finfo["aliases"]:
                raise PvError(f"duplicate import alias '{alias}'", s["line"])
            if kind == "builtin":
                finfo["aliases"][alias] = ("builtin", qual)
            else:
                finfo["aliases"][alias] = ("user", qual)
                if qual not in by_qualified and all(q != qual for _p, q in queue):
                    queue.append((mpath, qual))
    return {"files": files, "entry_dir": entry_dir, "project_root": project_root, "entry_path": entry_abs}


def check_entry(entry_path):
    prog = load_program(entry_path)
    checker = Checker()
    checker.check_program(prog["files"][0]["stmts"], prog["files"])
    return checker


def compile_entry(entry_path, test_mode=False, overflow_check=True, debug_mode=False):
    prog = load_program(entry_path)
    # Frontend cache: identical loaded sources + flags -> reuse generated C
    # (build_c then reuses the compiled binary from its own cache too).
    cache_path = None
    try:
        h = hashlib.sha256()
        h.update(b"pyvor-src-v15-simd")
        h.update(b"test" if test_mode else b"prog")
        h.update(b"check" if overflow_check else b"wrap")
        h.update(b"debug" if debug_mode else b"nodebug")
        for f in prog["files"]:
            h.update(f["path"].encode())
            h.update(b"\0")
            with open(f["path"], "rb") as fh:
                h.update(fh.read())
            h.update(b"\0")
        cache_dir = _pyvor_cache_dir()
        cache_path = os.path.join(cache_dir, "src_" + h.hexdigest() + ".c")
        if os.path.isfile(cache_path):
            with open(cache_path, encoding="utf-8") as fh:
                return fh.read()
    except OSError:
        cache_path = None
    checker = Checker()
    entry_stmts = prog["files"][0]["stmts"]
    checker.check_program(entry_stmts, prog["files"])
    gen = Gen(entry_stmts, checker, prog["files"], test_mode=test_mode,
              overflow_check=overflow_check, debug_mode=debug_mode)
    code = gen.generate()
    if cache_path:
        try:
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            tmp = cache_path + f".tmp{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(code)
            os.replace(tmp, cache_path)
        except OSError:
            pass
    return code


def load_manifest(root):
    path = os.path.join(root, "pyvor.toml")
    if not os.path.isfile(path):
        return {}
    try:
        import tomllib
        with open(path, "rb") as fh:
            return tomllib.load(fh)
    except Exception:
        manifest = {}
        section = "root"
        deps = {}
        with open(path, encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("[") and line.endswith("]"):
                    section = line[1:-1].strip()
                    continue
                m = re.match(r'^([A-Za-z0-9_-]+)\s*=\s*"(.*)"\s*$', line)
                if not m:
                    continue
                if section == "dependencies":
                    deps[m.group(1)] = m.group(2)
                elif section == "root":
                    manifest[m.group(1)] = m.group(2)
        if deps:
            manifest["dependencies"] = deps
        return manifest


def find_project_for_cli():
    root = find_project_root(os.getcwd())
    if root is None:
        raise PvError("not inside a Pyvor project (no pyvor.toml found upward; run 'pyvor init <name>' first)")
    return root


def _version_tuple(v):
    parts = str(v).split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        raise PvError(f"invalid package version '{v}' (expected x.y.z)")
    return tuple(int(p) for p in parts)


def _pick_version(versions, spec):
    if not versions:
        raise PvError("registry package has no versions")
    vs = sorted(versions, key=_version_tuple)
    if spec is None:
        return vs[-1]
    if spec.startswith("^"):
        base = _version_tuple(spec[1:])

        def ok(v):
            t = _version_tuple(v)
            if t < base:
                return False
            if base[0] > 0:
                return t[0] == base[0]
            if base[1] > 0:
                return t[0] == 0 and t[1] == base[1]
            return t == base

        cand = [v for v in vs if ok(v)]
        if not cand:
            raise PvError(f"no version satisfying '^{spec[1:]}' (available: {', '.join(vs)})")
        return cand[-1]
    _version_tuple(spec)
    if spec in vs:
        return spec
    raise PvError(f"version '{spec}' not found in registry (available: {', '.join(vs)})")


def _fetch_remote_package(name, spec):
    import urllib.request
    base = os.environ["PYVOR_REGISTRY_URL"].rstrip("/")
    index_url = f"{base}/{name}/index.json"
    try:
        with urllib.request.urlopen(index_url, timeout=15) as r:
            index = _json.loads(r.read().decode())
    except Exception as e:
        raise PvError(f"cannot fetch registry index {index_url}: {e}")
    versions = index.get("versions") or {}
    ver = _pick_version(list(versions.keys()), spec)
    rels = (versions.get(ver) or {}).get("files") or []
    if not rels:
        raise PvError(f"registry package '{name}@{ver}' lists no files")
    tmpbase = _pyvor_tmpdir()
    tmpdir = tempfile.mkdtemp(prefix="pyvor_reg_", dir=tmpbase)
    files = []
    for rel in rels:
        url = f"{base}/{name}/{ver}/{rel}"
        dest = os.path.join(tmpdir, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        try:
            with urllib.request.urlopen(url, timeout=15) as r, open(dest, "wb") as fh:
                fh.write(r.read())
        except Exception as e:
            raise PvError(f"cannot download {url}: {e}")
        files.append((rel, dest))
    return name, ver, sorted(files)


def _read_package_source(source):
    if os.path.isdir(source):
        manifest = load_manifest(source) if os.path.isfile(os.path.join(source, "pyvor.toml")) else {}
        name = manifest.get("name") or os.path.basename(os.path.abspath(source))
        version = str(manifest.get("version", "0.1.0"))
        srcdir = os.path.join(source, "src") if os.path.isdir(os.path.join(source, "src")) else source
        files = []
        for dirpath, _dirs, fns in os.walk(srcdir):
            for fn in fns:
                if fn.endswith(".pv"):
                    full = os.path.join(dirpath, fn)
                    files.append((os.path.relpath(full, srcdir), full))
        if not files:
            raise PvError(f"package '{source}' contains no .pv modules")
        return name, version, sorted(files)
    if os.path.isfile(source) and source.endswith(".pv"):
        return os.path.splitext(os.path.basename(source))[0], "0.1.0", [(os.path.basename(source), source)]
    if re.match(r"^(https?://|git@)", source):
        tmpbase = _pyvor_tmpdir()
        tmpdir = tempfile.mkdtemp(prefix="pyvor_pkg_", dir=tmpbase)
        dest = os.path.join(tmpdir, "pkg")
        r = subprocess.run(["git", "clone", "--quiet", "--depth", "1", source, dest],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise PvError(f"git clone failed for '{source}': {(r.stderr or '').strip()[:300]}")
        return _read_package_source(dest)
    _m = re.fullmatch(r"([A-Za-z0-9_.-]+)(?:@(\^?\d+\.\d+\.\d+))?", source)
    if _m and os.environ.get("PYVOR_REGISTRY_URL"):
        return _fetch_remote_package(_m.group(1), _m.group(2))
    registry = os.environ.get("PYVOR_REGISTRY") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "registry")
    cand = os.path.join(registry, source)
    if os.path.isdir(cand):
        return _read_package_source(cand)
    raise PvError(f"cannot find package '{source}' (not a local path, git URL, or registry entry in {registry})")


def _update_manifest_deps(root, name, source):
    path = os.path.join(root, "pyvor.toml")
    text = ""
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    lines = text.splitlines()
    out = []
    in_dep = False
    replaced = False
    saw_section = False
    for ln in lines:
        stripped = ln.strip()
        if stripped.startswith("["):
            if in_dep and not replaced:
                out.append(f'{name} = "{source}"')
                replaced = True
            in_dep = stripped == "[dependencies]"
            saw_section = saw_section or in_dep
            out.append(ln)
            continue
        if in_dep and re.match(rf"^{re.escape(name)}\s*=", stripped):
            out.append(f'{name} = "{source}"')
            replaced = True
            continue
        out.append(ln)
    if in_dep and not replaced:
        out.append(f'{name} = "{source}"')
        replaced = True
    if not saw_section:
        if out and out[-1].strip():
            out.append("")
        out.append("[dependencies]")
        out.append(f'{name} = "{source}"')
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out) + "\n")


def cmd_publish(args):
    if len(args) != 2:
        print("usage: pyvor publish <package-dir> <registry-dir>", file=sys.stderr)
        return 2
    pkgdir, regdir = args
    if not os.path.isdir(pkgdir):
        raise PvError(f"package directory not found: {pkgdir}")
    manifest = load_manifest(pkgdir) if os.path.isfile(os.path.join(pkgdir, "pyvor.toml")) else {}
    name = manifest.get("name") or os.path.basename(os.path.abspath(pkgdir))
    version = str(manifest.get("version", "0.1.0"))
    _version_tuple(version)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
        raise PvError(f"invalid package name '{name}'")
    srcdir = os.path.join(pkgdir, "src") if os.path.isdir(os.path.join(pkgdir, "src")) else pkgdir
    rels = []
    for dirpath, _dirs, fns in os.walk(srcdir):
        for fn in fns:
            if fn.endswith(".pv"):
                rels.append(os.path.relpath(os.path.join(dirpath, fn), srcdir))
    if not rels:
        raise PvError(f"package '{pkgdir}' contains no .pv modules")
    rels.sort()
    dest = os.path.join(regdir, name, version)
    for rel in rels:
        target = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copyfile(os.path.join(srcdir, rel), target)
    pkg_reg = os.path.join(regdir, name)
    index_path = os.path.join(pkg_reg, "index.json")
    index = {"name": name, "versions": {}}
    if os.path.isfile(index_path):
        try:
            with open(index_path, encoding="utf-8") as fh:
                old = _json.load(fh)
            if isinstance(old, dict) and isinstance(old.get("versions"), dict):
                index = old
        except Exception:
            pass
    index.setdefault("versions", {})[version] = {"files": rels}
    with open(index_path, "w", encoding="utf-8") as fh:
        _json.dump(index, fh, indent=2, sort_keys=True)
        fh.write("\n")
    print(f"published {name}@{version} ({len(rels)} file(s)) to {os.path.join(regdir, name)}")
    return 0


def cmd_registry(args):
    """Host a registry directory over HTTP: pyvor registry serve DIR [--port N].

    Serves the layout written by `pyvor publish` (<name>/index.json and
    <name>/<version>/<file>) so other users can run
    PYVOR_REGISTRY_URL=http://host:port pyvor add <name>[@version]."""
    if not args or args[0] != "serve":
        print("usage: pyvor registry serve <registry-dir> [--port N]", file=sys.stderr)
        return 2
    regdir = None
    port = 8787
    i = 1
    while i < len(args):
        if args[i] == "--port" and i + 1 < len(args):
            try:
                port = int(args[i + 1])
            except ValueError:
                raise PvError("registry --port must be an integer")
            i += 2
        elif regdir is None:
            regdir = args[i]
            i += 1
        else:
            raise PvError(f"unexpected registry argument '{args[i]}'")
    if not regdir or not os.path.isdir(regdir):
        raise PvError(f"registry directory not found: {regdir}")
    root = os.path.realpath(regdir)
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import unquote, urlsplit

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            rel = unquote(urlsplit(self.path).path).lstrip("/")
            target = os.path.realpath(os.path.join(root, rel))
            if not (target == root or target.startswith(root + os.sep)) or not os.path.isfile(target):
                self.send_error(404, "not found")
                return
            ctype = "application/json" if target.endswith(".json") else "text/plain; charset=utf-8"
            with open(target, "rb") as fh:
                data = fh.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt, *args_):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"Pyvor registry serving {root} at http://127.0.0.1:{port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


def install_package(source, update_manifest=True, project_root=None):
    root = project_root or find_project_for_cli()
    name, version, files = _read_package_source(source)
    dest = os.path.join(root, ".pyvor", "packages", name)
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    for rel, full in files:
        target = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copyfile(full, target)
    lock_path = os.path.join(root, "pyvor.lock")
    lock = {}
    if os.path.isfile(lock_path):
        try:
            with open(lock_path, encoding="utf-8") as fh:
                lock = _json.load(fh)
        except Exception:
            lock = {}
    lock.setdefault("packages", {})[name] = {
        "source": source, "version": version, "files": [rel for rel, _f in files]}
    with open(lock_path, "w", encoding="utf-8") as fh:
        _json.dump(lock, fh, indent=2)
        fh.write("\n")
    if update_manifest:
        _update_manifest_deps(root, name, source)
    print(f"installed {name}@{version} ({len(files)} module file(s)) -> .pyvor/packages/{name}")
    return name


def remove_package(name):
    root = find_project_for_cli()
    dest = os.path.join(root, ".pyvor", "packages", name)
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    lock_path = os.path.join(root, "pyvor.lock")
    if os.path.isfile(lock_path):
        try:
            with open(lock_path, encoding="utf-8") as fh:
                lock = _json.load(fh)
        except Exception:
            lock = {}
        if "packages" in lock:
            lock["packages"].pop(name, None)
        with open(lock_path, "w", encoding="utf-8") as fh:
            _json.dump(lock, fh, indent=2)
            fh.write("\n")
    mpath = os.path.join(root, "pyvor.toml")
    if os.path.isfile(mpath):
        with open(mpath, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        out = []
        in_dep = False
        for ln in lines:
            stripped = ln.strip()
            if stripped.startswith("["):
                in_dep = stripped == "[dependencies]"
            if in_dep and re.match(rf"^{re.escape(name)}\s*=", stripped):
                continue
            out.append(ln)
        with open(mpath, "w", encoding="utf-8") as fh:
            fh.write("\n".join(out) + "\n")
    print(f"removed {name}")


def list_packages():
    root = find_project_for_cli()
    lock_path = os.path.join(root, "pyvor.lock")
    installed = {}
    if os.path.isfile(lock_path):
        try:
            with open(lock_path, encoding="utf-8") as fh:
                installed = _json.load(fh).get("packages", {})
        except Exception:
            installed = {}
    deps = load_manifest(root).get("dependencies", {})
    names = sorted(set(list(installed.keys()) + list(deps.keys())))
    if not names:
        print("no packages (see 'pyvor add <name-or-path>')")
        return
    for n in names:
        info = installed.get(n)
        if info:
            print(f"{n}@{info.get('version', '?')}  <- {info.get('source', '')}")
        else:
            print(f"{n}  (declared in pyvor.toml, not installed; run 'pyvor install')")


_FMT_PREC = {"or": 1, "and": 2, "==": 4, "!=": 4, "<": 4, "<=": 4, ">": 4, ">=": 4,
             "+": 5, "-": 5, "*": 6, "/": 6, "//": 6, "%": 6}
_FMT_DEF_KINDS = ("funcdef", "classdef", "enumdef", "traitdef", "impldef", "externdef")


def _fmt_ann(ann):
    if ann is None:
        return None
    k = ann[0]
    if k == "list":
        return f"list[{_fmt_ann(ann[1])}]"
    if k == "dict":
        return f"dict[{_fmt_ann(ann[1])}, {_fmt_ann(ann[2])}]"
    if k == "result":
        return f"Result[{_fmt_ann(ann[1])}, {_fmt_ann(ann[2])}]"
    if k == "task":
        return f"Task[{_fmt_ann(ann[1])}]"
    if k == "generic":
        return ".".join(ann[1]) + "[" + ", ".join(_fmt_ann(a) for a in ann[2]) + "]"
    if k == "qclass":
        return ".".join(ann[1])
    if k == "class":
        return ann[1]
    return k


def _fmt_str(s):
    out = []
    for ch in s:
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\r":
            out.append("\\r")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _fmt_float(v):
    import math as _math
    if _math.isinf(v):
        return "1e999" if v > 0 else "-1e999"
    if _math.isnan(v):
        return "1e999"
    r = repr(v)
    if "e" in r or "E" in r:
        return r
    if "." not in r:
        r += ".0"
    return r


def _fmt_expr(e, min_prec=0):
    k = e["k"]
    if k == "int":
        return str(e["val"])
    if k == "float":
        return _fmt_float(e["val"])
    if k == "bool":
        return "True" if e["val"] else "False"
    if k == "str":
        return _fmt_str(e["val"])
    if k == "name":
        return e["id"]
    if k == "fstr":
        parts = []
        for p in e["parts"]:
            if isinstance(p, str):
                parts.append(_fmt_str(p)[1:-1])
            else:
                parts.append("{" + _fmt_expr(p) + "}")
        return 'f"' + "".join(parts) + '"'
    if k == "list":
        return "[" + ", ".join(_fmt_expr(x) for x in e["elems"]) + "]"
    if k == "dictlit":
        return "{" + ", ".join(_fmt_expr(kk) + ": " + _fmt_expr(vv) for kk, vv in e["pairs"]) + "}"
    if k == "compr":
        s = "[" + _fmt_expr(e["expr"]) + " for " + e["var"] + " in " + _fmt_expr(e["it"])
        if e.get("cond") is not None:
            s += " if " + _fmt_expr(e["cond"])
        return s + "]"
    if k == "index":
        return _fmt_expr(e["obj"], 8) + "[" + _fmt_expr(e["idx"]) + "]"
    if k == "slice":
        def bound(nm):
            v = e.get(nm)
            return _fmt_expr(v) if v is not None else ""
        s = _fmt_expr(e["obj"], 8) + "[" + bound("start") + ":" + bound("stop")
        if e.get("step") is not None:
            s += ":" + bound("step")
        return s + "]"
    if k == "attr":
        return _fmt_expr(e["obj"], 8) + "." + e["name"]
    if k == "call":
        return _fmt_expr(e["fn"], 8) + "(" + ", ".join(_fmt_expr(a) for a in e["args"]) + ")"
    if k == "method":
        return _fmt_expr(e["obj"], 8) + "." + e["name"] + "(" + ", ".join(_fmt_expr(a) for a in e["args"]) + ")"
    if k == "await":
        return "await " + _fmt_expr(e["e"], 8)
    if k == "tryop":
        return _fmt_expr(e["e"], 8) + "?"
    if k == "unary":
        if e["op"] == "not":
            s = "not " + _fmt_expr(e["e"], 3)
            return f"({s})" if min_prec > 3 else s
        s = "-" + _fmt_expr(e["e"], 7)
        return f"({s})" if min_prec > 7 else s
    if k == "binop":
        p = _FMT_PREC[e["op"]]
        s = _fmt_expr(e["l"], p) + " " + e["op"] + " " + _fmt_expr(e["r"], p + 1)
        return f"({s})" if p < min_prec else s
    raise PvError(f"fmt: unsupported expression '{k}'", e.get("line", 0))


def _fmt_pattern(pat):
    kind, parts, bindings = pat
    if kind == "wild":
        return "_"
    s = ".".join(parts)
    if bindings:
        s += "(" + ", ".join(bindings) + ")"
    return s


def _fmt_params(params):
    parts = []
    for (name, ann, _line) in params:
        parts.append(name + (": " + _fmt_ann(ann) if ann else ""))
    return ", ".join(parts)


def _fmt_suite(body, ind):
    if not body:
        return [ind + "pass"]
    lines = []
    for st in body:
        lines.extend(_fmt_stmt(st, ind))
    return lines


def _fmt_funcdef(s, ind, prefix=""):
    tps = s.get("tparams") or []
    head = f"{prefix}def {s['name']}"
    if tps:
        head += "<" + ", ".join(tps) + ">"
    head += "(" + _fmt_params(s["params"]) + ")"
    if s.get("retann"):
        head += " -> " + _fmt_ann(s["retann"])
    if s.get("needs"):
        head += " needs { " + ", ".join(s["needs"]) + " }"
    head += ":"
    return [ind + head] + _fmt_suite(s["body"], ind + "    ")


def _fmt_stmt(s, ind):
    k = s["k"]
    if k == "import":
        line = ind + "import " + s["name"]
        if s.get("alias"):
            line += " as " + s["alias"]
        return [line]
    if k == "annassign":
        line = ind + s["name"] + ": " + _fmt_ann(s["ann"])
        if s["expr"] is not None:
            line += " = " + _fmt_expr(s["expr"])
        return [line]
    if k == "assign":
        return [ind + s["name"] + " = " + _fmt_expr(s["expr"])]
    if k == "augassign":
        tgt = s.get("target")
        tstr = _fmt_expr(tgt) if tgt is not None else s["name"]
        return [ind + tstr + " " + s["op"] + "= " + _fmt_expr(s["expr"])]
    if k == "attrassign":
        return [ind + _fmt_expr(s["obj"]) + "." + s["name"] + " = " + _fmt_expr(s["expr"])]
    if k == "indexassign":
        return [ind + _fmt_expr(s["obj"]) + "[" + _fmt_expr(s["idx"]) + "] = " + _fmt_expr(s["expr"])]
    if k == "exprstmt":
        return [ind + _fmt_expr(s["expr"])]
    if k == "if":
        lines = []
        for idx, (cond, body) in enumerate(s["cases"]):
            kw = "if" if idx == 0 else "elif"
            lines.append(f"{ind}{kw} {_fmt_expr(cond)}:")
            lines.extend(_fmt_suite(body, ind + "    "))
        if s["orelse"]:
            lines.append(f"{ind}else:")
            lines.extend(_fmt_suite(s["orelse"], ind + "    "))
        return lines
    if k == "while":
        return [f"{ind}while {_fmt_expr(s['cond'])}:"] + _fmt_suite(s["body"], ind + "    ")
    if k == "for":
        return [f"{ind}for {s['var']} in {_fmt_expr(s['it'])}:"] + _fmt_suite(s["body"], ind + "    ")
    if k == "scope":
        return [f"{ind}scope:"] + _fmt_suite(s["body"], ind + "    ")
    if k == "try":
        lines = [f"{ind}try:"]
        lines.extend(_fmt_suite(s["body"], ind + "    "))
        for (kind, var, body, _ln) in s["handlers"]:
            h = ind + "except"
            if kind:
                h += " " + kind
            if var:
                h += " as " + var if kind else " as " + var
            lines.append(h + ":")
            lines.extend(_fmt_suite(body, ind + "    "))
        return lines
    if k == "match":
        lines = [f"{ind}match {_fmt_expr(s['expr'])}:"]
        for (pat, body) in s["cases"]:
            lines.append(f"{ind}    case {_fmt_pattern(pat)}:")
            lines.extend(_fmt_suite(body, ind + "        "))
        return lines
    if k == "return":
        return [ind + "return" + ((" " + _fmt_expr(s["expr"])) if s["expr"] is not None else "")]
    if k in ("break", "continue", "pass"):
        return [ind + k]
    if k == "funcdef":
        return _fmt_funcdef(s, ind, "async " if s.get("async") else "")
    if k == "externdef":
        head = f"{ind}extern fn {s['name']}({_fmt_params(s['params'])})"
        if s.get("retann"):
            head += " -> " + _fmt_ann(s["retann"])
        if s.get("symbol") and s["symbol"] != s["name"]:
            head += " = " + _fmt_str(s["symbol"])
        return [head]
    if k == "classdef":
        head = f"{ind}class {s['name']}"
        if s.get("tparams"):
            head += "<" + ", ".join(s["tparams"]) + ">"
        if s.get("base"):
            head += "(" + ".".join(s["base"])
            if s.get("base_targs"):
                head += "[" + ", ".join(_fmt_ann(a) for a in s["base_targs"]) + "]"
            head += ")"
        head += ":"
        lines = [head]
        for item in s["body"]:
            lines.extend(_fmt_stmt(item, ind + "    "))
        return lines
    if k == "enumdef":
        lines = [f"{ind}enum {s['name']}:"]
        for (vname, fields, _vl) in s["variants"]:
            if fields:
                lines.append(f"{ind}    {vname}:")
                for (fn, fann, _fl) in fields:
                    lines.append(f"{ind}        {fn}: {_fmt_ann(fann)}")
            else:
                lines.append(f"{ind}    {vname}")
        return lines
    if k == "traitdef":
        lines = [f"{ind}trait {s['name']}:"]
        for msig in s["methods"]:
            head = f"{ind}    def {msig['name']}"
            if msig.get("tparams"):
                head += "<" + ", ".join(msig["tparams"]) + ">"
            head += "(" + _fmt_params(msig["params"]) + ")"
            if msig.get("retann"):
                head += " -> " + _fmt_ann(msig["retann"])
            lines.append(head)
        return lines
    if k == "impldef":
        lines = [f"{ind}impl {s['trait']} for {s['cls']}:"]
        for m in s["body"]:
            lines.extend(_fmt_stmt(m, ind + "    "))
        return lines
    raise PvError(f"fmt: unsupported statement '{k}'", s.get("line", 0))


def format_source(src):
    """AST-based formatter: parse and re-print in canonical form.
    Comments are dropped; casing/spacing/blank lines are normalized."""
    stmts = parse_source(src)
    out = []
    prev_def = False
    for s in stmts:
        block = _fmt_stmt(s, "")
        is_def = s["k"] in _FMT_DEF_KINDS
        if out and (prev_def or is_def):
            out.append("")
        out.extend(block)
        prev_def = is_def
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out) + "\n" if out else ""


def cmd_fmt(args):
    check_only = "--check" in args
    files = [a for a in args if a != "--check"]
    if not files:
        raise PvError("usage: pyvor fmt [--check] FILE.pv ...")
    targets = []
    for path in files:
        if os.path.isdir(path):
            for dirpath, _dirs, fns in os.walk(path):
                targets += [os.path.join(dirpath, f) for f in sorted(fns) if f.endswith(".pv")]
        elif os.path.isfile(path):
            targets.append(path)
        else:
            raise PvError(f"no such file '{path}'")
    changed = 0
    for path in sorted(set(targets)):
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        formatted = format_source(src)
        if formatted != src:
            changed += 1
            if check_only:
                print(f"{path}: would reformat")
            else:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(formatted)
                print(f"formatted {path}")
    if check_only and changed:
        print(f"{changed} file(s) need formatting")
        return 1
    return 0


def _lsp_diagnostics(text):
    diags = []
    checker = Checker()
    try:
        stmts = parse_source(text)
        checker.check_program(stmts)
    except PvError as err:
        pairs = checker.errors if checker.errors else [(err.line or 1, err.msg)]
        for ln, msg in pairs:
            diags.append({
                "range": {"start": {"line": max(ln - 1, 0), "character": 0},
                          "end": {"line": max(ln - 1, 0), "character": 1}},
                "severity": 1,
                "source": "pyvor",
                "message": msg,
            })
    return diags


_LSP_KEYWORDS = ["def", "return", "if", "elif", "else", "while", "for", "in", "break", "continue",
                 "pass", "and", "or", "not", "import", "class", "needs", "enum", "trait", "impl",
                 "extern", "match", "case", "as", "try", "except"]
_LSP_BUILTINS = {
    "print": "print(...)\n\nWrites values separated by spaces, then a newline.",
    "len": "len(x) -> int\n\nLength of a str, list, or dict.",
    "int": "int(x) -> int\n\nConvert a str/float/bool to int.",
    "float": "float(x) -> float\n\nConvert a str/int to float.",
    "bool": "bool(x) -> bool\n\nTruthiness of a value (nonempty containers, nonzero numbers, Ok results).",
    "str": "str(x) -> str\n\nText representation of a value.",
    "input": "input(prompt?) -> str\n\nRead one line from stdin (prompt printed first if given).",
    "range": "range(stop) / range(start, stop[, step])\n\nInteger ranges, mainly in for loops.",
    "flush": "flush()\n\nFlush stdout.",
    "abs": "abs(x) -> int | float\n\nAbsolute value.",
    "assert": "assert(cond[, message])\n\nAbort with message when cond is false (catchable as Assert).",
    "assert_eq": "assert_eq(a, b)\n\nAbort unless a == b.",
    "assert_ne": "assert_ne(a, b)\n\nAbort unless a != b.",
    "Ok": "Ok(value) -> Result[T, E]\n\nSuccess case of Result[T, E].",
    "Err": "Err(error) -> Result[T, E]\n\nFailure case of Result[T, E].",
}
_LSP_MODULE_FUNCS = {
    "math": ["sqrt", "sin", "cos", "tan", "exp", "log", "pow", "floor", "ceil", "abs", "min", "max",
             "sum_ints", "sum_floats", "mean_floats", "min_ints", "max_ints", "min_floats", "max_floats"],
    "random": ["seed", "randint", "randbelow", "randfloat"],
    "time": ["now", "clock", "sleep"],
    "os": ["getenv", "setenv", "cwd", "system", "exit", "args"],
    "fs": ["read_text", "write_text", "exists"],
    "json": ["encode_str", "encode_int", "encode_float", "encode_bool", "encode_str_list"],
    "base64": ["encode", "decode"],
    "text": ["repeat", "reverse", "contains", "starts_with", "ends_with", "count", "builder", "push", "build", "size"],
    "sort": ["sort_ints", "sort_floats", "sort_strs", "sort_bools"],
    "search": ["binary_ints", "binary_floats", "contains_int", "contains_str", "index_of_int", "index_of_str"],
    "bits": ["band", "bor", "bxor", "shl", "shr", "bnot", "popcount"],
    "hash": ["fnv1a"],
    "log": ["info", "warn", "error"],
    "http": ["get", "status"],
    "net": ["listen", "accept", "read", "write", "close"],
    "thread": ["spawn", "join", "done"],
}
_LSP_GENERIC_METHODS = ["append", "pop", "insert", "remove", "index", "count", "reserve",
                        "get", "contains", "keys", "values", "set",
                        "upper", "lower", "strip", "replace", "split", "join",
                        "is_ok", "is_err", "ok", "err", "unwrap_or"]


def _lsp_user_defs(text):
    defs = []
    for raw in text.splitlines():
        m = re.match(r"\s*(def|class|enum|trait|extern\s+fn)\s+([A-Za-z_][A-Za-z0-9_]*)", raw)
        if m:
            defs.append((m.group(2), m.group(1), raw.strip()[:160]))
    return defs


def _lsp_word_at(text, line_no, ch):
    lines = text.splitlines()
    if line_no < 0 or line_no >= len(lines):
        return "", ""
    s = lines[line_no]
    ch = max(0, min(ch, len(s)))
    a = ch
    while a > 0 and (s[a - 1].isalnum() or s[a - 1] == "_"):
        a -= 1
    b = ch
    while b < len(s) and (s[b].isalnum() or s[b] == "_"):
        b += 1
    return s[a:b], s[:ch]


def _lsp_hover(text, line_no, ch):
    word, _before = _lsp_word_at(text, line_no, ch)
    if not word:
        return None
    for name, kind, sig in _lsp_user_defs(text):
        if name == word:
            return {"contents": {"kind": "markdown", "value": f"```pyvor\n{sig}\n```"}}
    if word in _LSP_BUILTINS:
        return {"contents": {"kind": "markdown", "value": "```pyvor\n" + _LSP_BUILTINS[word].split("\n\n")[0] + "\n```\n\n" + "\n\n".join(_LSP_BUILTINS[word].split("\n\n")[1:])}}
    if word in MODULES:
        return {"contents": {"kind": "markdown", "value": f"Pyvor built-in module `{word}`. Import with `import {word}`."}}
    if word in _LSP_KEYWORDS:
        return {"contents": {"kind": "markdown", "value": f"Pyvor keyword `{word}`."}}
    return None


def _lsp_completions(text, line_no, ch):
    _word, before = _lsp_word_at(text, line_no, ch)
    items = []

    def add(label, kind, detail=""):
        items.append({"label": label, "kind": kind, "detail": detail})

    m = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\.[A-Za-z0-9_]*$", before)
    if m:
        recv = m.group(1)
        if recv in _LSP_MODULE_FUNCS:
            for fn in _LSP_MODULE_FUNCS[recv]:
                add(fn, 3, f"{recv}.{fn}")
        else:
            for fn in _LSP_GENERIC_METHODS:
                add(fn, 2, "method")
        return items
    for kw in _LSP_KEYWORDS:
        add(kw, 14, "keyword")
    for b in _LSP_BUILTINS:
        add(b, 3, "built-in")
    for mod in MODULES:
        add(mod, 9, "built-in module")
    for name, kind, sig in _lsp_user_defs(text):
        add(name, 3 if kind == "def" else 7, sig)
    return items


def cmd_lsp(args):
    inp = sys.stdin.buffer
    out = sys.stdout.buffer
    shutdown_seen = False
    docs = {}

    def send(obj):
        body = _json.dumps(obj).encode()
        out.write(b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
        out.flush()

    while True:
        headers = {}
        line = inp.readline()
        if not line:
            break
        while line not in (b"\r\n", b"\n", b""):
            if b":" in line:
                k, v = line.decode(errors="replace").split(":", 1)
                headers[k.strip().lower()] = v.strip()
            line = inp.readline()
            if not line:
                break
        try:
            length = int(headers.get("content-length", "0"))
        except ValueError:
            length = 0
        if length <= 0:
            continue
        body = inp.read(length)
        if len(body) < length:
            break
        try:
            msg = _json.loads(body.decode())
        except Exception:
            continue
        method = msg.get("method", "")
        mid = msg.get("id")
        params = msg.get("params") or {}
        if method == "exit":
            break
        if method == "shutdown":
            shutdown_seen = True
            if mid is not None:
                send({"jsonrpc": "2.0", "id": mid, "result": None})
            continue
        if method == "initialize":
            if mid is not None:
                send({"jsonrpc": "2.0", "id": mid, "result": {
                    "capabilities": {"textDocumentSync": 1, "hoverProvider": True,
                                     "completionProvider": {"triggerCharacters": ["."]}},
                    "serverInfo": {"name": "pyvor-lsp", "version": VERSION}}})
            continue
        if method in ("textDocument/didOpen", "textDocument/didChange"):
            td = params.get("textDocument") or {}
            uri = td.get("uri", "")
            if method == "textDocument/didOpen":
                text = td.get("text", "")
            else:
                changes = params.get("contentChanges") or []
                text = changes[-1].get("text", "") if changes else ""
            docs[uri] = text
            send({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
                  "params": {"uri": uri, "diagnostics": _lsp_diagnostics(text)}})
            continue
        if method == "textDocument/didClose":
            td = params.get("textDocument") or {}
            docs.pop(td.get("uri", ""), None)
            send({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
                  "params": {"uri": td.get("uri", ""), "diagnostics": []}})
            continue
        if method in ("textDocument/hover", "textDocument/completion"):
            td = params.get("textDocument") or {}
            pos = params.get("position") or {}
            text = docs.get(td.get("uri", ""), "")
            if method == "textDocument/hover":
                res = _lsp_hover(text, pos.get("line", 0), pos.get("character", 0))
            else:
                res = _lsp_completions(text, pos.get("line", 0), pos.get("character", 0))
            if mid is not None:
                send({"jsonrpc": "2.0", "id": mid, "result": res})
            continue
        if method == "initialized":
            continue
        if mid is not None:
            send({"jsonrpc": "2.0", "id": mid,
                  "error": {"code": -32601, "message": f"method not found: {method}"}})
    return 0 if shutdown_seen else 1


def cmd_init(args):
    if args:
        name = args[0]
        target = os.path.join(os.getcwd(), name)
    else:
        target = os.getcwd()
        name = os.path.basename(target) or "myapp"
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_-]*$", name):
        raise PvError(f"invalid project name '{name}'")
    if os.path.isfile(os.path.join(target, "pyvor.toml")):
        raise PvError(f"'{target}' is already a Pyvor project")
    os.makedirs(os.path.join(target, "tests"), exist_ok=True)
    with open(os.path.join(target, "pyvor.toml"), "w", encoding="utf-8") as fh:
        fh.write(f'name = "{name}"\nversion = "0.1.0"\ndescription = "A Pyvor project"\n\n[dependencies]\n')
    with open(os.path.join(target, "main.pv"), "w", encoding="utf-8") as fh:
        fh.write(f'print("Hello from {name}!")\n')
    with open(os.path.join(target, "tests", "test_main.pv"), "w", encoding="utf-8") as fh:
        fh.write("def test_hello() -> void needs { io }:\n    assert_eq(1 + 1, 2)\n    assert(True)\n")
    with open(os.path.join(target, "README.md"), "w", encoding="utf-8") as fh:
        fh.write(f"# {name}\n\nRun: `pyvor run main.pv`  \nTest: `pyvor test`\n")
    print(f"created Pyvor project '{name}' in {target}")


def cmd_test(args):
    paths = args or [os.getcwd()]
    files = []
    for p in paths:
        if os.path.isfile(p):
            files.append(p)
        elif os.path.isdir(p):
            for dirpath, dirnames, fns in os.walk(p):
                dirnames[:] = [d for d in dirnames if d != ".pyvor"]
                for fn in sorted(fns):
                    if fn.endswith(".pv") and (fn.startswith("test_") or fn.endswith("_test.pv")):
                        files.append(os.path.join(dirpath, fn))
        else:
            raise PvError(f"no such path '{p}'")
    files = sorted(set(files))
    if not files:
        print("no test files found (looked for test_*.pv and *_test.pv)")
        return 1
    overall = 0
    for f in files:
        print(f"== {f}")
        c_code = compile_entry(f, test_mode=True)
        tmpdir = _pyvor_tmpdir()
        exe = os.path.join(tmpdir, f"pyvor_test_{os.getpid()}_{abs(hash(f)) % 100000}")
        build_c(c_code, exe, "2")
        try:
            r = subprocess.run([os.path.abspath(exe)])
            if r.returncode != 0:
                overall = 1
        finally:
            try:
                os.unlink(exe)
            except OSError:
                pass
    return overall


def compile_source(src, filename="<pyvor>", overflow_check=True):
    try:
        stmts = parse_source(src)
    except PvError:
        raise
    checker = Checker()
    checker.check_program(stmts)
    # Ensure list[str] exists when split/join are used (node tys already add it).
    gen = Gen(stmts, checker, overflow_check=overflow_check)
    return gen.generate()


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _pv_error_text(filename, err):
    loc = f"{filename}:{err.line}" if err.line else filename
    return f"{loc}: error: {err.msg}"


def _march_flags(march_native):
    return ["-march=native"] if march_native else []


def _extra_link_libs():
    # Winsock (Windows) and pthreads (thread module) for native links.
    if sys.platform.startswith("win"):
        return ["-lws2_32", "-lpthread"]
    return ["-lpthread"]


def _pyvor_tmpdir():
    """Scratch directory for generated C and temporary executables.

    Uses PYVOR_TMPDIR when set, otherwise the OS temp directory. Never
    hardcodes a harness- or tool-specific path."""
    env = os.environ.get("PYVOR_TMPDIR")
    if env:
        os.makedirs(env, exist_ok=True)
        return env
    return tempfile.gettempdir()


def _pyvor_cache_dir():
    """Persistent build cache directory for generated C and binaries."""
    env = os.environ.get("PYVOR_CACHE_DIR")
    if env:
        os.makedirs(env, exist_ok=True)
        return env
    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg:
        path = os.path.join(xdg, "pyvor")
        os.makedirs(path, exist_ok=True)
        return path
    if sys.platform.startswith("win"):
        local = os.environ.get("LOCALAPPDATA")
        if local:
            path = os.path.join(local, "pyvor", "cache")
            os.makedirs(path, exist_ok=True)
            return path
    path = os.path.join(_pyvor_tmpdir(), "pyvor-cache")
    os.makedirs(path, exist_ok=True)
    return path


def _find_cc():
    cc = os.environ.get("CC")
    if cc:
        return cc
    for cand in ("cc", "gcc", "clang"):
        found = shutil.which(cand)
        if found:
            return found
    raise PvError("no C compiler found: install gcc or clang and put it on PATH "
                  "(Windows/MinGW provides 'gcc', not 'cc'), or set CC to a compiler path")


def build_c(c_code, out_path, opt="2", march_native=False, overflow_check=True):
    cc = _find_cc()
    # Incremental cache: identical generated C + flags -> reuse the binary.
    _key = hashlib.sha256()
    _key.update(cc.encode())
    _key.update(str(opt).encode())
    _key.update(b"march" if march_native else b"generic")
    _key.update(b"check" if overflow_check else b"wrap")
    _key.update(b"\0v2\0")
    _key.update(c_code.encode())
    _cache_dir = _pyvor_cache_dir()
    _cache_exe = os.path.join(_cache_dir, _key.hexdigest() + (".exe" if sys.platform.startswith("win") else ""))
    try:
        if os.path.isfile(_cache_exe):
            shutil.copy2(_cache_exe, out_path)
            try:
                os.chmod(out_path, 0o755)
            except OSError:
                pass
            return
    except OSError:
        pass
    with tempfile.NamedTemporaryFile("w", suffix=".c", delete=False, dir=_pyvor_tmpdir()) as f:
        f.write(c_code)
        c_path = f.name
    try:
        wrap = [] if overflow_check else ["-fwrapv"]
        cmd = [cc, f"-O{opt}"] + wrap + ["-std=gnu11", "-Wno-incompatible-pointer-types"] + _march_flags(march_native) + ["-o", out_path, c_path, "-lm"] + _extra_link_libs()
        try:
            r = subprocess.run(cmd, capture_output=True, text=True)
        except FileNotFoundError:
            raise PvError(f"C compiler '{cc}' could not be started (not found on PATH); "
                          f"install gcc/clang or set CC to a compiler path")
        if r.returncode != 0:
            raise PvError("C compilation failed:\n" + (r.stderr or r.stdout).strip())
        try:
            os.makedirs(_cache_dir, exist_ok=True)
            shutil.copy2(out_path, _cache_exe)
        except OSError:
            pass
    finally:
        try:
            os.unlink(c_path)
        except OSError:
            pass


def _require_clang():
    clang = shutil.which("clang")
    if not clang:
        raise PvError("LLVM backend needs clang installed (apt install clang, or use --target native)")
    return clang


def gen_llvm_ir(srcfile, opt="2", march_native=False, overflow_check=True):
    """Emit LLVM IR for a Pyvor program.

    Pipeline: Pyvor -> generated C (the portable bootstrap backend) ->
    clang -S -emit-llvm. This keeps one tested frontend/codegen while
    producing genuine LLVM IR that llc/clang/opt can consume.
    """
    clang = _require_clang()
    c_code = compile_entry(srcfile, overflow_check=overflow_check)
    c_path = ll_path = None
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".c", delete=False) as f:
            f.write(c_code)
            c_path = f.name
        fd, ll_path = tempfile.mkstemp(suffix=".ll")
        os.close(fd)
        wrap = [] if overflow_check else ["-fwrapv"]
        cmd = [clang, "-S", "-emit-llvm", f"-O{opt}"] + wrap + \
              ["-std=gnu11"] + _march_flags(march_native) + ["-o", ll_path, c_path]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise PvError("LLVM IR emission failed:\n" + (r.stderr or r.stdout).strip())
        with open(ll_path, encoding="utf-8") as fh:
            return fh.read()
    finally:
        for p in (c_path, ll_path):
            if p:
                try:
                    os.unlink(p)
                except OSError:
                    pass


def build_llvm_native(srcfile, out_path, opt="2", march_native=False, overflow_check=True):
    """Build a native executable through LLVM IR (clang compiles the .ll)."""
    clang = _require_clang()
    ir = gen_llvm_ir(srcfile, opt, march_native, overflow_check)
    ll_path = None
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".ll", delete=False) as f:
            f.write(ir)
            ll_path = f.name
        cmd = [clang, f"-O{opt}"] + _march_flags(march_native) + ["-o", out_path, ll_path, "-lm"] + _extra_link_libs()
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise PvError("LLVM native build failed:\n" + (r.stderr or r.stdout).strip())
        return out_path
    finally:
        if ll_path:
            try:
                os.unlink(ll_path)
            except OSError:
                pass


def cmd_debug(args):
    if not args:
        print("usage: pyvor debug FILE.pv [-- USERARGS...]", file=sys.stderr)
        return 2
    srcfile = args[0]
    user_args = []
    if "--" in args:
        user_args = args[args.index("--") + 1:]
    if not os.path.isfile(srcfile):
        print(f"{srcfile}: error: cannot read file '{srcfile}'", file=sys.stderr)
        return 1
    try:
        c_code = compile_entry(srcfile, debug_mode=True)
    except PvError as err:
        print(_pv_error_text(srcfile, err), file=sys.stderr)
        return 1
    out = os.path.join(tempfile.gettempdir(), f"pyvor_debug_{os.getpid()}")
    build_c(c_code, out, "2")
    try:
        r = subprocess.run([os.path.abspath(out)] + user_args)
        return r.returncode
    finally:
        try:
            os.unlink(out)
        except OSError:
            pass


def cmd_repl(args):
    history = ""
    prev_out = ""
    chunk = []

    def try_compile(source):
        with tempfile.NamedTemporaryFile("w", suffix=".pv", delete=False,
                                         dir=_pyvor_tmpdir()) as fh:
            fh.write(source)
            path = fh.name
        try:
            return compile_entry(path), None
        except PvError as e:
            return None, e
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    def run_source(source):
        code, err = try_compile(source)
        if err is not None:
            return None, None, err
        exe = os.path.join(tempfile.gettempdir(), f"pyvor_repl_{os.getpid()}")
        build_c(code, exe, "2")
        try:
            r = subprocess.run([os.path.abspath(exe)], capture_output=True, text=True)
            return r.stdout, r.returncode, None
        finally:
            try:
                os.unlink(exe)
            except OSError:
                pass

    def is_expr(text):
        try:
            toks = lex(text + "\n")
            p = Parser(toks)
            e = p.parse_expr()
            while p.peek().type == "NEWLINE":
                p.advance()
            if p.peek().type != "EOF":
                return False
            if e["k"] == "call" and e["fn"]["k"] == "name" and e["fn"]["id"] == "print":
                return False
            return True
        except Exception:
            return False

    def emit_delta(out):
        if out.startswith(prev_out):
            sys.stdout.write(out[len(prev_out):])
        else:
            sys.stdout.write(out)
        sys.stdout.flush()

    def process(text):
        nonlocal history, prev_out
        raw = text if text.endswith("\n") else text + "\n"
        candidates = []
        if "\n" not in text.strip() and is_expr(text):
            candidates.append("print(" + text.strip() + ")\n")
        candidates.append(raw)
        last_err = None
        for cand in candidates:
            out, rc, err = run_source(history + cand)
            if err is not None:
                last_err = err
                continue
            if rc != 0:
                if out:
                    emit_delta(out)
                print(f"runtime error (exit {rc})", file=sys.stderr)
                return
            emit_delta(out)
            prev_out = out
            history += raw
            return
        print(f"error: {last_err.msg if last_err else 'compile failed'}", file=sys.stderr)

    print("Pyvor REPL — type Pyvor code, blank line ends a block, 'exit' quits")
    while True:
        try:
            line = input("... " if chunk else ">>> ")
        except EOFError:
            if chunk:
                process("\n".join(chunk) + "\n")
            break
        except KeyboardInterrupt:
            chunk = []
            print()
            continue
        stripped = line.strip()
        if not chunk and stripped in ("exit", "quit"):
            break
        if stripped == "":
            if chunk:
                process("\n".join(chunk) + "\n")
                chunk = []
            continue
        chunk.append(line)
        opens_block = stripped.endswith(":")
        indented = line[:1] in (" ", "\t")
        if not opens_block and not indented and len(chunk) == 1:
            process(chunk[0] + "\n")
            chunk = []
    return 0


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print("Pyvor 0.1.0 — a Python-shaped language compiled to fast native code")
        print("usage:")
        print("  pyvor run FILE.pv [-- USERARGS...]")
        print("  pyvor build FILE.pv [-o OUT] [--emit-c FILE.c] [--emit-llvm FILE.ll] [-O0..3] [--march=native] [--overflow=check|wrap] [--target native|wasm|llvm]")
        print("  pyvor check FILE.pv [--json]")
        print("  pyvor test [PATH...]              run test_*.pv / *_test.pv files")
        print("  pyvor fmt [--check] FILE...       format source in place")
        print("  pyvor lsp                         language server (stdio, diagnostics)")
        print("  pyvor repl                        interactive REPL")
        print("  pyvor publish <pkgdir> <regdir>   publish a package to a registry directory")
        print("  pyvor registry serve <regdir> [--port N]  host a registry over HTTP")
        print("  pyvor debug FILE.pv [-- USERARGS...]  debug (b <line>, s, c, p <var>, q)")
        print("  pyvor init [NAME]                 scaffold a project")
        print("  pyvor add <name|path|git-url>     install a package into .pyvor/packages")
        print("  pyvor install | remove <name> | list")
        return 0
    if argv[0] in ("-V", "--version"):
        print(f"Pyvor {VERSION}")
        return 0
    cmd = argv[0]
    if cmd in ("init", "add", "install", "remove", "list", "test", "fmt", "lsp", "repl", "publish", "debug", "registry"):
        try:
            if cmd == "registry":
                return cmd_registry(argv[1:])
            if cmd == "publish":
                return cmd_publish(argv[1:])
            if cmd == "debug":
                return cmd_debug(argv[1:])
            if cmd == "repl":
                return cmd_repl(argv[1:])
            if cmd == "lsp":
                return cmd_lsp(argv[1:])
            if cmd == "fmt":
                return cmd_fmt(argv[1:])
            if cmd == "init":
                cmd_init(argv[1:])
                return 0
            if cmd == "add":
                if len(argv) < 2:
                    print("usage: pyvor add <name|path|git-url>", file=sys.stderr)
                    return 2
                install_package(argv[1])
                return 0
            if cmd == "install":
                root = find_project_for_cli()
                deps = load_manifest(root).get("dependencies", {})
                if not deps:
                    print("no dependencies in pyvor.toml")
                    return 0
                for _n, src in deps.items():
                    install_package(str(src), update_manifest=False, project_root=root)
                return 0
            if cmd == "remove":
                if len(argv) < 2:
                    print("usage: pyvor remove <name>", file=sys.stderr)
                    return 2
                remove_package(argv[1])
                return 0
            if cmd == "list":
                list_packages()
                return 0
            return cmd_test(argv[1:])
        except PvError as err:
            print(f"{cmd}: error: {err.msg}", file=sys.stderr)
            return 1
    if cmd not in ("run", "build", "check"):
        print(f"unknown command '{cmd}' (expected run, build, check, test, init, add, install, remove or list)", file=sys.stderr)
        return 2
    args = argv[1:]
    if not args:
        print(f"pyvor {cmd}: missing FILE.pv", file=sys.stderr)
        return 2
    srcfile = args[0]
    out = None
    emit_c = None
    opt = "2"
    target = "native"
    json_mode = False
    emit_llvm = None
    march_native = False
    overflow_check = True
    user_args = []
    i = 1
    while i < len(args):
        a = args[i]
        if a == "-o" and i + 1 < len(args):
            out = args[i + 1]
            i += 2
        elif a == "--emit-c" and i + 1 < len(args):
            emit_c = args[i + 1]
            i += 2
        elif a == "--target" and i + 1 < len(args):
            target = args[i + 1]
            i += 2
        elif a == "--json":
            json_mode = True
            i += 1
        elif a == "--emit-llvm" and i + 1 < len(args):
            emit_llvm = args[i + 1]
            i += 2
        elif a == "--overflow=wrap":
            overflow_check = False
            i += 1
        elif a == "--overflow=check":
            overflow_check = True
            i += 1
        elif a == "--overflow" and i + 1 < len(args):
            if args[i + 1] == "wrap":
                overflow_check = False
            elif args[i + 1] == "check":
                overflow_check = True
            else:
                print(f"unsupported --overflow value '{args[i + 1]}' (expected wrap or check)", file=sys.stderr)
                return 2
            i += 2
        elif a == "--march=native":
            march_native = True
            i += 1
        elif a == "--march" and i + 1 < len(args):
            if args[i + 1] != "native":
                print(f"unsupported --march value '{args[i + 1]}' (only 'native')", file=sys.stderr)
                return 2
            march_native = True
            i += 2
        elif a.startswith("-O") and len(a) > 2:
            opt = a[2:]
            i += 1
        elif a == "--":
            user_args = args[i + 1:]
            break
        else:
            print(f"unknown option '{a}'", file=sys.stderr)
            return 2
    try:
        if not os.path.isfile(srcfile):
            raise PvError(f"cannot read file '{srcfile}'")
        if cmd == "check":
            check_entry(srcfile)
            if json_mode:
                print(_json.dumps({"file": srcfile, "ok": True}))
            else:
                print(f"OK {srcfile}: valid Pyvor (syntax + types)")
            return 0
        c_code = compile_entry(srcfile, overflow_check=overflow_check)
        if emit_llvm:
            with open(emit_llvm, "w", encoding="utf-8") as fh:
                fh.write(gen_llvm_ir(srcfile, opt, march_native, overflow_check))
        if target == "llvm":
            exe = build_llvm_native(srcfile, out or os.path.splitext(srcfile)[0], opt, march_native, overflow_check)
            print(f"built {exe}")
            return 0
        if emit_c:
            with open(emit_c, "w", encoding="utf-8") as f:
                f.write(c_code)
        if target == "wasm":
            emcc = shutil.which("emcc")
            clang = shutil.which("clang")
            if emcc:
                with tempfile.NamedTemporaryFile("w", suffix=".c", delete=False) as f:
                    f.write(c_code)
                    c_path = f.name
                out = out or (os.path.splitext(srcfile)[0] + ".wasm")
                r = subprocess.run([emcc, f"-O{opt}", "-std=gnu11", "-o", out, c_path])
                os.unlink(c_path)
                return r.returncode
            if clang:
                with tempfile.NamedTemporaryFile("w", suffix=".c", delete=False) as f:
                    f.write(c_code)
                    c_path = f.name
                out = out or (os.path.splitext(srcfile)[0] + ".wasm")
                try:
                    # WASI target with wasi-libc (apt install wasi-libc
                    # libclang-rt-<ver>-dev-wasm32); plain --target=wasm32
                    # -nostdlib cannot link the libc calls generated C uses.
                    # Debian/Ubuntu clang wants wasm32-wasi; upstream clang
                    # spells the same target wasm32-wasip1 — try both.
                    errs = []
                    for tgt in ("wasm32-wasi", "wasm32-wasip1"):
                        r = subprocess.run([clang, f"--target={tgt}", f"-O{opt}",
                                            "-std=gnu11", "-o", out, c_path, "-lm"],
                                           capture_output=True, text=True)
                        if r.returncode == 0:
                            return 0
                        errs.append(f"[{tgt}] " + (r.stderr or r.stdout).strip())
                    raise PvError("WebAssembly compilation failed (install emcc, "
                                  "or clang + wasi-libc):\n" + "\n".join(errs))
                finally:
                    os.unlink(c_path)
            raise PvError("WebAssembly target needs emcc or clang installed (the portable C backend was emitted; install emcc/clang, or use --emit-c)")
        if cmd == "run":
            out = out or os.path.join(tempfile.gettempdir(), f"pyvor_run_{os.getpid()}")
            build_c(c_code, out, opt, march_native, overflow_check)
            try:
                try:
                    r = subprocess.run([os.path.abspath(out)] + user_args)
                except OSError as _e:
                    raise PvError(f"cannot execute built program '{out}': {_e.strerror or _e}")
                return r.returncode
            finally:
                try:
                    os.unlink(out)
                except OSError:
                    pass
        # build native
        if not out:
            stem = os.path.splitext(srcfile)[0]
            out = stem
        build_c(c_code, out, opt, march_native, overflow_check)
        print(f"built {out}")
        return 0
    except PvError as err:
        if json_mode:
            print(_json.dumps({"file": srcfile, "line": err.line, "error": err.msg}))
        else:
            print(_pv_error_text(srcfile, err), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
