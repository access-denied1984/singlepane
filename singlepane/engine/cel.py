"""The condition language (a restricted CEL subset): the parser. Pure; the evaluator is a later task."""
from dataclasses import dataclass, field

MAX_CHARS, MAX_DEPTH = 1000, 12


class CelError(ValueError):
    def __init__(self, message, at):
        super().__init__(f"{message} (at {at})")
        self.message, self.at = message, at


@dataclass(frozen=True)
class Lit:
    value: object
    at: int = field(default=0, compare=False)


@dataclass(frozen=True)
class ListLit:
    items: tuple
    at: int = field(default=0, compare=False)


@dataclass(frozen=True)
class Name:
    parts: tuple
    at: int = field(default=0, compare=False)


@dataclass(frozen=True)
class Call:
    name: str
    args: tuple
    at: int = field(default=0, compare=False)


@dataclass(frozen=True)
class Not:
    expr: object
    at: int = field(default=0, compare=False)


@dataclass(frozen=True)
class And:
    left: object
    right: object
    at: int = field(default=0, compare=False)


@dataclass(frozen=True)
class Or:
    left: object
    right: object
    at: int = field(default=0, compare=False)


@dataclass(frozen=True)
class Cmp:
    op: str
    left: object
    right: object
    at: int = field(default=0, compare=False)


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

    def at(self):
        self.skip()
        return self.i

    def or_(self, depth):
        start = self.at()
        left = self.and_(depth)
        while self.eat("||"):
            left = Or(left, self.and_(depth), start)
        return left

    def and_(self, depth):
        start = self.at()
        left = self.not_(depth)
        while self.eat("&&"):
            left = And(left, self.not_(depth), start)
        return left

    def not_(self, depth):
        start = self.at()
        if self.text.startswith("!", self.i) and not self.text.startswith("!=", self.i):
            depth = self.deeper(depth)
            self.i += 1
            return Not(self.not_(depth), start)
        return self.cmp(depth)

    def cmp(self, depth):
        start = self.at()
        left = self.value(depth)
        self.skip()
        for op in COMPARES:
            if self.eat(op):
                return Cmp(op, left, self.value(depth), start)
        if self.word() == "in":
            self.i += 2
            return Cmp("in", left, self.value(depth), start)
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
        start = self.at()
        c = self.text[self.i:self.i + 1]
        if c == "'":
            return Lit(self.string(), start)
        if c.isascii() and c.isdigit():
            return Lit(int(self.number()), start)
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
            return ListLit(tuple(items), start)
        w = self.word()
        if w in KEYWORDS:
            self.i += len(w)
            return Lit(KEYWORDS[w], start)
        self.fail("expected a literal")

    def number(self):
        j = self.i
        while j < len(self.text) and self.text[j].isascii() and self.text[j].isdigit():
            j += 1
        s, self.i = self.text[self.i:j], j
        return s

    def value(self, depth):
        start = self.at()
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
            return Call(w, self.args(depth), start)
        parts = [w]
        while self.eat("."):
            n = self.word()
            if not n or n[0].isdigit():
                self.fail("expected a name after .")
            self.i += len(n)
            parts.append(n)
        return Name(tuple(parts), start)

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



@dataclass(frozen=True)
class Sig:
    type: str
    nullable: bool = False
    enum: tuple = ()


ORDERED = ("<", ">", "<=", ">=")


def _guards(expr):
    """Names that `expr` proves non-null when it is true: the `x != null` of an && chain."""
    if isinstance(expr, And):
        return _guards(expr.left) | _guards(expr.right)
    if isinstance(expr, Cmp) and expr.op == "!=":
        for a, b in ((expr.left, expr.right), (expr.right, expr.left)):
            if isinstance(a, Name) and isinstance(b, Lit) and b.value is None:
                return frozenset([a.parts])
    return frozenset()


def _is_null(expr):
    return isinstance(expr, Lit) and expr.value is None


def _lit_sig(value):
    if value is None:
        return Sig("null")
    return Sig({bool: "bool", int: "int", str: "string"}[type(value)])


def _fail(expr, message):
    raise CelError(message, expr.at)


def _operand(expr, scope, guarded):
    """Check an operand that is used, not compared with null: a nullable name must be guarded."""
    sig = _check(expr, scope, guarded)
    if sig.nullable and sig.type != "any" and not (isinstance(expr, Name) and expr.parts in guarded):
        _fail(expr, "nullable value needs an earlier `!= null` guard in the same && chain")
    return sig


def _enum_check(lit, sig):
    if isinstance(lit, Lit) and isinstance(lit.value, str) and sig.enum and lit.value not in sig.enum:
        _fail(lit, f"{lit.value!r} is not in the enum {list(sig.enum)}")


def _check_cmp(expr, scope, guarded):
    op, left, right = expr.op, expr.left, expr.right
    if op in ("==", "!=") and (_is_null(left) or _is_null(right)):
        for side in (left, right):
            _check(side, scope, guarded)
        return Sig("bool")
    ls, rs = _operand(left, scope, guarded), _operand(right, scope, guarded)
    if "null" in (ls.type, rs.type):
        _fail(expr, "null may only be compared with == or !=")
    anyside = "any" in (ls.type, rs.type)
    if op == "in":
        if not (ls.type in ("string", "any") and rs.type in ("list<string>", "any")):
            _fail(expr, "`in` is string in list<string>: a string on the left, a list<string> on the right")
        if isinstance(right, ListLit):
            for item in right.items:
                _enum_check(item, ls)
        return Sig("bool")
    if op in ORDERED:
        types = {ls.type, rs.type} - {"any"}
        if not (len(types) <= 1 and types <= {"int", "string"}):
            _fail(expr, f"{op} compares two values of the same type int or string")
        return Sig("bool")
    if not anyside and ls.type != rs.type:
        _fail(expr, f"{op} compares values of the same type, got {ls.type} and {rs.type}")
    _enum_check(right, ls)
    _enum_check(left, rs)
    return Sig("bool")


def _check(expr, scope, guarded):
    if isinstance(expr, Lit):
        return _lit_sig(expr.value)
    if isinstance(expr, ListLit):
        for item in expr.items:
            if not (isinstance(item, Lit) and isinstance(item.value, str)):
                _fail(item, "a list holds only strings")
        return Sig("list<string>")
    if isinstance(expr, Name):
        sig = scope.name(expr.parts)
        if sig is None and expr.parts[0] == "data" and len(expr.parts) > 1:
            sig = Sig("any", nullable=True)
        if sig is None:
            _fail(expr, f"unknown name {'.'.join(expr.parts)}")
        return sig
    if isinstance(expr, Call):
        sig = scope.call(expr.name, expr.args)
        if sig is None:
            _fail(expr, f"unknown function {expr.name}")
        return sig
    if isinstance(expr, Not):
        if _operand(expr.expr, scope, guarded).type != "bool":
            _fail(expr, "! takes a bool")
        return Sig("bool")
    if isinstance(expr, And):
        if _operand(expr.left, scope, guarded).type != "bool":
            _fail(expr.left, "&& takes bools")
        if _operand(expr.right, scope, guarded | _guards(expr.left)).type != "bool":
            _fail(expr.right, "&& takes bools")
        return Sig("bool")
    if isinstance(expr, Or):
        for side in (expr.left, expr.right):
            if _operand(side, scope, guarded).type != "bool":
                _fail(side, "|| takes bools")
        return Sig("bool")
    return _check_cmp(expr, scope, guarded)


def check(expr, scope, want="bool"):
    sig = _operand(expr, scope, frozenset())
    if want is not None and sig.type != want:
        _fail(expr, f"expected {want}, got {sig.type}")
    return sig


def _compare(op, a, b):
    if op in ("==", "!=") and (a is None or b is None):
        return (a is None and b is None) == (op == "==")
    if type(a) is not type(b):
        return False
    if op == "==":
        return a == b
    if op == "!=":
        return a != b
    if type(a) not in (int, str):
        return False
    return {"<": a < b, ">": a > b, "<=": a <= b, ">=": a >= b}[op]


def evaluate(expr, env):
    if isinstance(expr, Lit):
        return expr.value
    if isinstance(expr, ListLit):
        return [i.value for i in expr.items]
    if isinstance(expr, Name):
        return env.name(expr.parts)
    if isinstance(expr, Call):
        return env.call(expr.name, tuple(evaluate(a, env) for a in expr.args))
    if isinstance(expr, Not):
        return evaluate(expr.expr, env) is not True
    if isinstance(expr, And):
        return evaluate(expr.left, env) is True and evaluate(expr.right, env) is True
    if isinstance(expr, Or):
        return evaluate(expr.left, env) is True or evaluate(expr.right, env) is True
    a, b = evaluate(expr.left, env), evaluate(expr.right, env)
    if expr.op == "in":
        return isinstance(a, str) and isinstance(b, (list, tuple)) and a in b
    return _compare(expr.op, a, b)
