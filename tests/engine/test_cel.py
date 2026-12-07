"""The condition language parser (singlepane/engine/cel.py): the grammar, the first bad offset, the limits."""
import pytest

from singlepane.engine.cel import And, Call, Cmp, CelError, ListLit, Lit, Name, Not, Or, parse

PARSES = [
    ("result == 'no_go'", Cmp("==", Name(("result",)), Lit("no_go"))),
    ("!(a && b) || c", Or(Not(And(Name(("a",)), Name(("b",)))), Name(("c",)))),
    ("x in ['a','b']", Cmp("in", Name(("x",)), ListLit((Lit("a"), Lit("b"))))),
    ("visits('worker') >= 3", Cmp(">=", Call("visits", (Lit("worker"),)), Lit(3))),
    ("data.exit == 0", Cmp("==", Name(("data", "exit")), Lit(0))),
    ("pr != null && wanted != ''", And(Cmp("!=", Name(("pr",)), Lit(None)), Cmp("!=", Name(("wanted",)), Lit("")))),
    ("true", Lit(True)),
    ("a || b && c", Or(Name(("a",)), And(Name(("b",)), Name(("c",))))),
    ("f()", Call("f", ())),
    ("x == 'it\\'s \\\\'", Cmp("==", Name(("x",)), Lit("it's \\"))),
    ("!!a", Not(Not(Name(("a",))))),
    ("x in []", Cmp("in", Name(("x",)), ListLit(()))),
]


@pytest.mark.parametrize("text,tree", PARSES)
def test_parses(text, tree):
    assert parse(text) == tree


REJECTS = [
    ("a = b", 2), ("a & b", 2), ("'open", 0), ("", 0), ("a ==", 4), ("a == b == c", 7),
    ("x in y in z", 7), ("-1", 0), ("1 + 2", 2), ("a.b(c)", 3), ("f(,)", 2), ("a b", 2),
]


@pytest.mark.parametrize("text,at", REJECTS)
def test_rejects(text, at):
    with pytest.raises(CelError) as e:
        parse(text)
    assert e.value.at == at
    assert e.value.message


def test_the_limits():
    parse("a" * 1000)
    with pytest.raises(CelError) as e:
        parse("a" * 1001)
    assert e.value.at == 1000
    parse("(" * 12 + "a" + ")" * 12)
    with pytest.raises(CelError) as e:
        parse("(" * 13 + "a" + ")" * 13)
    assert e.value.at == 12
    parse("!" * 12 + "a")
    with pytest.raises(CelError):
        parse("!" * 13 + "a")
    with pytest.raises(CelError):
        parse("f(" * 13 + "a" + ")" * 13)
