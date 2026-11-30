"""
API tests for /invoices/parse-text and /invoices/from-text.

The database and LLM are replaced with fakes, so no PostgreSQL,
Redis or API key is needed.
"""

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import main
from ai_parser import ParseResult, ParsedItem, AIServiceError
from security import API_KEY

HEADERS = {"X-Api-Key": API_KEY}
CATALOG = [{"id": 1, "name": "Laptop", "current_price": 75000, "stock_quantity": 10}]


def make_result(unmatched=None, in_stock=True):
    return ParseResult(
        customer_name="Rahul",
        items=[ParsedItem(product_id=1, product_name="Laptop", quantity=2, unit_price=75000, in_stock=in_stock)],
        unmatched_items=unmatched or [],
        warnings=[],
        notes="",
        model="fake",
        latency_ms=42,
    )


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main, "_load_catalog", lambda: CATALOG)
    monkeypatch.setattr(main, "init_db", lambda: None)
    main.limiter.enabled = False
    with TestClient(main.app) as c:
        yield c


def test_parse_text_preview(client, monkeypatch):
    monkeypatch.setattr(main, "parse_invoice_from_text", lambda text, products: make_result())
    r = client.post("/invoices/parse-text", json={"text": "2 laptops for Rahul"}, headers=HEADERS)
    assert r.status_code == 200
    assert r.json()["ready_to_create"] is True
    assert r.json()["parsed_data"]["items"][0]["quantity"] == 2


def test_parse_text_requires_api_key(client):
    r = client.post("/invoices/parse-text", json={"text": "1 laptop"})
    assert r.status_code == 401


def test_parse_text_rejects_empty(client):
    r = client.post("/invoices/parse-text", json={"text": ""}, headers=HEADERS)
    assert r.status_code == 422


def test_ai_outage_returns_503(client, monkeypatch):
    def boom(text, products):
        raise AIServiceError("down")
    monkeypatch.setattr(main, "parse_invoice_from_text", boom)
    r = client.post("/invoices/parse-text", json={"text": "1 laptop"}, headers=HEADERS)
    assert r.status_code == 503


def test_from_text_creates_invoice(client, monkeypatch):
    monkeypatch.setattr(main, "parse_invoice_from_text", lambda text, products: make_result())
    conn = MagicMock()
    monkeypatch.setattr(main, "get_connection", lambda: conn)
    captured = {}

    def fake_service(cursor, invoice):
        captured["invoice"] = invoice
        return 7, "INV-1", 177000.0
    monkeypatch.setattr(main, "create_invoice_service", fake_service)

    r = client.post("/invoices/from-text", json={"text": "2 laptops for Rahul"}, headers=HEADERS)
    assert r.status_code == 200
    assert r.json()["invoice_id"] == 7
    assert captured["invoice"].customer_name == "Rahul"
    assert captured["invoice"].items[0].quantity == 2
    conn.commit.assert_called_once()


def test_from_text_refuses_when_items_unmatched(client, monkeypatch):
    monkeypatch.setattr(main, "parse_invoice_from_text", lambda text, products: make_result(unmatched=["printer"]))
    service = MagicMock()
    monkeypatch.setattr(main, "create_invoice_service", service)
    r = client.post("/invoices/from-text", json={"text": "laptops and a printer"}, headers=HEADERS)
    assert r.status_code == 422
    service.assert_not_called()


def test_from_text_refuses_when_out_of_stock(client, monkeypatch):
    monkeypatch.setattr(main, "parse_invoice_from_text", lambda text, products: make_result(in_stock=False))
    service = MagicMock()
    monkeypatch.setattr(main, "create_invoice_service", service)
    r = client.post("/invoices/from-text", json={"text": "50 laptops"}, headers=HEADERS)
    assert r.status_code == 422
    service.assert_not_called()
