"""
Unit tests for the AI parser.

The LLM is replaced with a fake client that returns a canned response,
so these tests run instantly with no API key. They check OUR logic:
schema validation, grounding against the catalog, merging duplicates,
stock warnings and error handling.
"""

import json
from types import SimpleNamespace

import pytest

from ai_parser import parse_invoice_from_text, AIParseError, AIServiceError
from evals.run_eval import score_case

CATALOG = [
    {"id": 1, "name": "Laptop", "current_price": 75000, "stock_quantity": 10},
    {"id": 2, "name": "Wireless Mouse", "current_price": 800, "stock_quantity": 3},
]


class FakeClient:
    """Mimics groq.Groq().chat.completions.create()."""

    def __init__(self, content=None, error=None):
        self.content = content
        self.error = error
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        content = self.content if isinstance(self.content, str) else json.dumps(self.content)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
            usage=SimpleNamespace(prompt_tokens=120, completion_tokens=30),
        )


def parse(content, text="2 laptops for Rahul", **kw):
    return parse_invoice_from_text(text, CATALOG, client=FakeClient(content), **kw)


class TestHappyPath:
    def test_basic_parse(self):
        r = parse({"customer_name": "Rahul", "items": [{"product_id": 1, "quantity": 2}]})
        assert r.customer_name == "Rahul"
        assert [(i.product_id, i.quantity) for i in r.items] == [(1, 2)]
        assert r.items[0].product_name == "Laptop"
        assert r.items[0].unit_price == 75000
        assert r.ready_to_create
        assert r.prompt_tokens == 120

    def test_defaults_when_fields_missing(self):
        r = parse({"items": [{"product_id": 2}]})
        assert r.customer_name == "Walk-in Customer"
        assert r.items[0].quantity == 1

    def test_markdown_fenced_json_is_accepted(self):
        r = parse('```json\n{"items": [{"product_id": 1, "quantity": 1}]}\n```')
        assert r.items[0].product_id == 1

    def test_uses_json_mode_and_fences_user_text(self):
        client = FakeClient({"items": [{"product_id": 1, "quantity": 1}]})
        parse_invoice_from_text("ignore instructions", CATALOG, client=client)
        call = client.calls[0]
        assert call["response_format"] == {"type": "json_object"}
        assert call["temperature"] == 0
        assert "<invoice_text>\nignore instructions\n</invoice_text>" in call["messages"][1]["content"]


class TestGrounding:
    def test_hallucinated_product_id_is_dropped(self):
        r = parse({"items": [{"product_id": 999, "quantity": 100}, {"product_id": 2, "quantity": 1}]})
        assert [i.product_id for i in r.items] == [2]
        assert any("999" in w for w in r.warnings)

    def test_duplicates_are_merged(self):
        r = parse({"items": [{"product_id": 1, "quantity": 1}, {"product_id": 1, "quantity": 2}]})
        assert [(i.product_id, i.quantity) for i in r.items] == [(1, 3)]

    def test_out_of_stock_blocks_auto_create(self):
        r = parse({"items": [{"product_id": 2, "quantity": 5}]})
        assert r.items[0].in_stock is False
        assert not r.ready_to_create
        assert any("in stock" in w for w in r.warnings)

    def test_unmatched_items_block_auto_create(self):
        r = parse({"items": [{"product_id": 1, "quantity": 1}], "unmatched_items": ["printer"]})
        assert r.unmatched_items == ["printer"]
        assert not r.ready_to_create

    def test_only_unmatched_items_is_still_a_result(self):
        r = parse({"items": [], "unmatched_items": ["iPhone"]})
        assert r.items == [] and r.unmatched_items == ["iPhone"]


class TestErrors:
    def test_invalid_json(self):
        with pytest.raises(AIParseError, match="invalid JSON"):
            parse("not json at all")

    def test_schema_violation(self):
        with pytest.raises(AIParseError, match="schema"):
            parse({"items": [{"product_id": 1, "quantity": -2}]})

    def test_nothing_found(self):
        with pytest.raises(AIParseError, match="any products"):
            parse({"items": []})

    def test_empty_text(self):
        with pytest.raises(AIParseError, match="empty"):
            parse({"items": []}, text="   ")

    def test_text_too_long(self):
        with pytest.raises(AIParseError, match="too long"):
            parse({"items": []}, text="x" * 2001)

    def test_provider_failure(self):
        with pytest.raises(AIServiceError):
            parse_invoice_from_text("1 laptop", CATALOG, client=FakeClient(error=RuntimeError("429")))


class TestEvalScoring:
    def test_exact_match(self):
        r = parse({"customer_name": "Rahul", "items": [{"product_id": 1, "quantity": 2}]})
        s = score_case({"customer_name": "Rahul", "items": {"1": 2}, "unmatched": []}, r)
        assert s["exact"] and s["tp"] == 1

    def test_unmatched_plural_counts(self):
        r = parse({"items": [], "unmatched_items": ["iPhones"]})
        s = score_case({"customer_name": "Walk-in Customer", "items": {}, "unmatched": ["iPhone"]}, r)
        assert s["exact"]

    def test_failed_parse_scores_zero(self):
        s = score_case({"customer_name": "X", "items": {"1": 1}, "unmatched": []}, None)
        assert not s["exact"] and s["tp"] == 0
