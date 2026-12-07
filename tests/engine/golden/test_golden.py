"""The old engine against the candidates: empty until the workflows are moved (tasks 18-22)."""
import pytest

from tests.engine.golden import compare, corpus


@pytest.mark.parametrize("workflow", sorted(compare.CANDIDATES))
def test_old_and_new_decide_equal(workflow):
    journals = corpus.real_journals() + corpus.synthetic_journals()
    report = compare.run({workflow: compare.CANDIDATES[workflow]}, journals)
    print(compare.summary(report))
    assert report.differences == []


def test_the_summary_of_the_corpus():
    journals = corpus.real_journals() + corpus.synthetic_journals()
    report = compare.run(compare.CANDIDATES, journals)
    print(compare.summary(report))
    assert report.differences == []
