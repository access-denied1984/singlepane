"""The condition language (a restricted CEL subset): the parser. Pure; the evaluator is a later task."""
from dataclasses import dataclass

MAX_CHARS, MAX_DEPTH = 1000, 12


class CelError(ValueError):
    def __init__(self, message, at):
        super().__init__(f"{message} (at {at})")
        self.message, self.at = message, at


@dataclass(frozen=True)
class Lit:
    value: object


@dataclass(frozen=True)
class ListLit:
    items: tuple


@dataclass(frozen=True)
class Name:
    parts: tuple


@dataclass(frozen=True)
class Call:
    name: str
    args: tuple


@dataclass(frozen=True)
class Not:
    expr: object


@dataclass(frozen=True)
class And:
    left: object
    right: object


@dataclass(frozen=True)
class Or:
    left: object
    right: object


@dataclass(frozen=True)
class Cmp:
    op: str
    left: object
    right: object


KEYWORDS = {"true": True, "false": False, "null": None}
COMPARES = ("==", "!=", "<=", ">=", "<", ">")


class _Parser:
    def __init__(self, text):
        self.text, self.i = text, 0

    def fail(self, message, at=None):
        raise CelError(message, self.i if at is None else at)

    def skip(self):
        while self.i < len(self.text) and self.text[self.i] in " \t\r\n":
            self.i += 1

    def eat(self, token):
        self.skip()
        if self.text.startswith(token, self.i):
            self.i += len(token)
            return True
        return False

    def word(self):
        self.skip()
        j = self.i
        while j < len(self.text) and (self.text[j].isascii() and (self.text[j].isalnum() or self.text[j] == "_")):
            j += 1
        return self.text[self.i:j]

    def deeper(self, depth):
        if depth >= MAX_DEPTH:
            self.fail(f"nesting deeper than {MAX_DEPTH}")
        return depth + 1

    def or_(self, depth):
        left = self.and_(depth)
        while self.eat("||"):
            left = Or(left, self.and_(depth))
        return left

    def and_(self, depth):
        left = self.not_(depth)
        while self.eat("&&"):
            left = And(left, self.not_(depth))
        return left

    def not_(self, depth):
        self.skip()
        if self.text.startswith("!", self.i) and not self.text.startswith("!=", self.i):
            depth = self.deeper(depth)
            self.i += 1
            return Not(self.not_(depth))
        return self.cmp(depth)

    def cmp(self, depth):
        left = self.value(depth)
        self.skip()
        for op in COMPARES:
            if self.eat(op):
                return Cmp(op, left, self.value(depth))
        if self.word() == "in":
            self.i += 2
            return Cmp("in", left, self.value(depth))
        return left

    def string(self):
        start, out = self.i, []
        self.i += 1
        while self.i < len(self.text):
            c = self.text[self.i]
            if c == "'":
                self.i += 1
                return "".join(out)
            if c == "\\":
                self.i += 1
                if self.i >= len(self.text) or self.text[self.i] not in "'\\":
                    self.fail("only \\' and \\\\ may follow a backslash")
                c = self.text[self.i]
            out.append(c)
            self.i += 1
        self.fail("unterminated string", start)

    def literal(self, depth):
        self.skip()
        c = self.text[self.i:self.i + 1]
        if c == "'":
            return Lit(self.string())
        if c.isascii() and c.isdigit():
            return Lit(int(self.number()))
        if c == "[":
            depth = self.deeper(depth)
            self.i += 1
            items = []
            if not self.eat("]"):
                while True:
                    items.append(self.literal(depth))
                    if self.eat("]"):
                        break
                    if not self.eat(","):
                        self.fail("expected , or ]")
            return ListLit(tuple(items))
        w = self.word()
        if w in KEYWORDS:
            self.i += len(w)
            return Lit(KEYWORDS[w])
        self.fail("expected a literal")

    def number(self):
        j = self.i
        while j < len(self.text) and self.text[j].isascii() and self.text[j].isdigit():
            j += 1
        s, self.i = self.text[self.i:j], j
        return s

    def value(self, depth):
        self.skip()
        c = self.text[self.i:self.i + 1]
        if c == "(":
            depth = self.deeper(depth)
            self.i += 1
            inner = self.or_(depth)
            if not self.eat(")"):
                self.fail("expected )")
            return inner
        if c in ("'", "[") or (c.isascii() and c.isdigit()):
            return self.literal(depth)
        w = self.word()
        if not w or w == "in":
            self.fail("expected a value")
        if w in KEYWORDS:
            return self.literal(depth)
        self.i += len(w)
        if self.eat("("):
            return Call(w, self.args(depth))
        parts = [w]
        while self.eat("."):
            n = self.word()
            if not n or n[0].isdigit():
                self.fail("expected a name after .")
            self.i += len(n)
            parts.append(n)
        return Name(tuple(parts))

    def args(self, depth):
        open_at = self.i - 1
        if depth >= MAX_DEPTH:
            self.fail(f"nesting deeper than {MAX_DEPTH}", open_at)
        depth += 1
        args = []
        if self.eat(")"):
            return tuple(args)
        while True:
            args.append(self.or_(depth))
            if self.eat(")"):
                return tuple(args)
            if not self.eat(","):
                self.fail("expected , or )")


def parse(text):
    if len(text) > MAX_CHARS:
        raise CelError(f"longer than {MAX_CHARS} characters", MAX_CHARS)
    p = _Parser(text)
    expr = p.or_(0)
    p.skip()
    if p.i < len(text):
        p.fail("unexpected input")
    return expr
