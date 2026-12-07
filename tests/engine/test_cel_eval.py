"""The condition language checker and evaluator (singlepane/engine/cel.py): types, guards, enums, short-circuit."""
import pytest

from singlepane.engine.cel import CelError, Sig, check, evaluate, parse

NAMES = {
    ("n",): Sig("int"),
    ("s",): Sig("string"),
    ("b",): Sig("bool"),
    ("xs",): Sig("list<string>"),
    ("pr",): Sig("int", nullable=True),
    ("who",): Sig("string", nullable=True),
    ("flag",): Sig("bool", nullable=True),
    ("tags",): Sig("list<string>", nullable=True),
    ("result",): Sig("string", enum=("go", "no_go")),
}


class Scope:
    def name(self, parts):
        if parts[0] == "data":
            return Sig("any", nullable=True)
        return NAMES.get(parts)

    def call(self, name, args):
        if name == "visits":
            if not args or args[0].__class__.__name__ != "Lit" or args[0].value != "worker":
                raise CelError("unknown node id", 0)
            return Sig("int")
        if name == "f":
            return Sig("bool")
        return None


def chk(text, want="bool"):
    return check(parse(text), Scope(), want)


def bad(text, fragment, want="bool"):
    with pytest.raises(CelError) as e:
        chk(text, want)
    assert fragment in str(e.value)
    assert " (at " in str(e.value)


def test_type_errors():
    bad("1 == '1'", "same type")
    bad("'a' < 1", "same type")
    bad("!'x'", "bool")
    bad("b && 1", "bool")
    bad("b || 'x'", "bool")
    bad("b < b", "int or string")
    bad("n in xs", "string in list")
    bad("s in 'abc'", "list<string>")
    bad("null < 1", "null")
    bad("n < null", "null")
    bad("nope == 1", "unknown name")
    bad("g()", "unknown function")
    bad("visits('ghost') > 1", "unknown node id")
    bad("[1] == xs", "string")
    assert chk("n < 3 && s >= 'a' && s == 'x' && n != 2").type == "bool"


def test_nullable_needs_a_guard():
    bad("pr == 7", "nullable")
    bad("pr > 1", "nullable")
    bad("pr != null || pr == 7", "nullable")
    bad("!(pr == null) && pr > 1", "nullable")
    bad("pr == null && pr > 1", "nullable")
    bad("pr > 1 && pr != null", "nullable")
    chk("pr != null && pr == 7")
    chk("who != null && n > 1 && who == 'a'")
    chk("pr == null")
    chk("pr != null")
    chk("pr != null || b")


def test_every_value_use_of_a_nullable_name_needs_a_guard():
    bad("who in ['a']", "nullable")
    bad("'a' in tags", "nullable")
    bad("!flag", "nullable")
    bad("flag && b", "nullable")
    bad("b && flag", "nullable")
    bad("flag || b", "nullable")
    bad("pr == n", "nullable")
    bad("who", "nullable", want="string")
    chk("who != null && who in ['a']")
    chk("tags != null && 'a' in tags")
    chk("flag != null && !flag")
    chk("flag != null && flag")
    chk("pr != null && pr == n")
    chk("who == null || b")


def test_enum_literals_are_checked():
    chk("result == 'go'")
    chk("result != 'no_go'")
    chk("result in ['go']")
    bad("result == 'typo'", "enum")
    bad("'typo' == result", "enum")
    bad("result in ['go', 'typo']", "enum")


def test_in_list():
    chk("s in ['a', 'b']")
    chk("'a' in xs")
    chk("s in xs")
    assert evaluate(parse("s in ['a', 'b']"), Env({("s",): "b"})) is True
    assert evaluate(parse("s in ['a', 'b']"), Env({("s",): "c"})) is False
    assert evaluate(parse("'a' in xs"), Env({("xs",): ["a"]})) is True


class Env:
    def __init__(self, names=None, calls=None):
        self.names, self.calls, self.called = names or {}, calls or {}, []

    def name(self, parts):
        return self.names.get(parts)

    def call(self, name, args):
        self.called.append(name)
        return self.calls.get(name, False)


def test_evaluate_short_circuits():
    env = Env(calls={"f": True})
    assert evaluate(parse("false && f()"), env) is False
    assert evaluate(parse("true || f()"), env) is True
    assert env.called == []
    assert evaluate(parse("true && f()"), env) is True
    assert evaluate(parse("false || f()"), env) is True
    assert env.called == ["f", "f"]


def test_evaluate_operators():
    env = Env({("n",): 3, ("s",): "a", ("pr",): None, ("b",): True})
    for text, want in [
        ("n < 4 && n >= 3", True),
        ("n > 3 || s == 'b'", False),
        ("!b", False),
        ("s != 'a'", False),
        ("pr == null", True),
        ("pr != null && pr == 7", False),
        ("'b' > s", True),
    ]:
        assert evaluate(parse(text), env) is want, text


def test_data_member_mismatch_is_false():
    chk("data.k == 1")
    chk("data.k == 'x'")
    chk("data.k < 3")
    chk("data.k != null")
    chk("data.k == null")
    for value, text, want in [
        ("x", "data.k == 1", False),
        ("x", "data.k != 1", False),
        ("x", "data.k < 3", False),
        (1, "data.k < 3", True),
        (True, "data.k == 1", False),
        (None, "data.k == 1", False),
        (None, "data.k == null", True),
        ("x", "data.k != null", True),
        ("x", "data.k == 'x'", True),
        (["a"], "data.k == 'a'", False),
        (1, "'a' in data.k", False),
        (["a"], "'a' in data.k", True),
    ]:
        assert evaluate(parse(text), Env({("data", "k"): value})) is want, (value, text)


def test_top_type_must_be_bool():
    bad("n", "bool")
    bad("'x'", "bool")
    bad("xs", "bool")
    assert chk("n", want="int").type == "int"
    assert chk("n", want=None).type == "int"
    assert chk("b").type == "bool"
    with pytest.raises(CelError):
        chk("b", want="int")


def test_error_offset_points_at_the_node():
    with pytest.raises(CelError) as e:
        chk("b && 'a' < 1")
    assert e.value.at == 5


def test_data_is_unknown_when_the_scope_does_not_supply_it():
    class NoData(Scope):
        def name(self, parts):
            return None if parts[0] == "data" else super().name(parts)

    with pytest.raises(CelError) as e:
        check(parse("data.tail == 'x'"), NoData(), "bool")
    assert "unknown name data.tail" in str(e.value)
