from agent_harness.adapters.github import colleague_reviews
from agent_harness.core.items import MARKER


def test_review_body_and_each_inline_comment_are_marked():
    result = colleague_reviews.payload('sha', {'event': 'COMMENT', 'body': 'summary',
                                               'comments': [{'path': 'x', 'line': 1, 'body': 'remark'}]})
    assert MARKER in result['body']
    assert MARKER in result['comments'][0]['body']
