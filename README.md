# AI Invoice API

![tests](https://github.com/vrushali-pixel/fastapi-invoice-generator/actions/workflows/tests.yml/badge.svg)

A production-style invoice backend with an **LLM-powered "text to invoice" feature**:
type `"Rahul ko 2 laptop aur ek mouse chahiye"` and get a validated, stock-checked invoice.

Built with FastAPI, PostgreSQL, Celery + Redis, Groq (Llama 3.3 70B), Docker.

## Highlights

- **Text → invoice with an LLM**, grounded in the real product catalog. The model can never create an invoice for a product that doesn't exist.
- **Evaluation suite** of 25 labelled cases (synonyms, typos, Hinglish, out-of-catalog items, prompt-injection attempts) with accuracy and latency reporting. See [Evaluation](#evaluation).
- **Atomic transactions**: invoice header, line items and stock deduction commit together or not at all.
- **Async PDF generation** with Celery + Redis, with retries and task status polling.
- **Auth**: API keys plus JWT login with refresh tokens. Rate limiting with slowapi.
- **36 automated tests** (service layer, AI parser, API endpoints) running on GitHub Actions. No database or API key needed.

## How the AI feature works

```
POST /invoices/from-text   {"text": "2 laptops and a mouse for Rahul"}
        │
        ▼
 Load catalog from PostgreSQL
        │
        ▼
 LLM (Groq, JSON mode, temperature 0)
   • user text fenced in <invoice_text> tags, treated as data not instructions
        │
        ▼
 Pydantic schema validation ── invalid ──► 422
        │
        ▼
 Grounding checks
   • unknown product IDs dropped and reported
   • duplicate lines merged
   • stock checked per item
        │
        ├── unmatched or out-of-stock items ──► 422 with parsed preview (needs review)
        ▼
 create_invoice_service()  (same atomic path as manual invoices)
        │
        ▼
 201 invoice + parsed data
```

Design choices:

- **Never trust the model's output.** Every product ID is checked against the database before use. Hallucinated IDs are dropped and reported as warnings.
- **Refuse rather than guess.** If anything in the text didn't match the catalog, or stock is short, nothing is written. The caller gets a preview to confirm instead.
- **Prompt-injection guard.** User text is fenced and the system prompt marks it as data. Grounding is the second line of defence: even a successful injection can only pick real products at real prices.
- **Provider failures are separate from bad input.** LLM outages return 503; unparseable text returns 422.
- **Observable.** Each parse reports latency and token usage.

## Evaluation

```bash
export GROQ_API_KEY=...        # free at console.groq.com
python -m evals.run_eval
```

The script runs every case in `evals/dataset.json` and writes `evals/results.md`:

| Metric | Result |
|---|---|
| Exact match (whole invoice correct) | _run the eval_ |
| Item precision / recall | _run the eval_ |
| Out-of-catalog items flagged | _run the eval_ |
| Prompt-injection cases handled | _run the eval_ |
| Latency p50 / p95 | _run the eval_ |

Compare models with `--model llama-3.1-8b-instant`.

## API

All endpoints except `/` and `/health` need the header `X-Api-Key`.

| Method | Endpoint | Description |
|---|---|---|
| GET | `/health` | Health check |
| POST | `/auth/...` | Register, login, refresh (JWT) |
| POST / GET | `/products` | Create / list products |
| POST | `/invoices` | Create invoice (atomic) |
| **POST** | **`/invoices/parse-text`** | **Preview: text → parsed items, nothing saved** |
| **POST** | **`/invoices/from-text`** | **Text → invoice in one step** |
| GET | `/invoices`, `/invoices/{id}` | List / get invoices |
| GET | `/invoices/stats/summary` | Revenue and counts (SQL aggregation) |
| POST | `/invoices/{id}/pdf` | Queue PDF generation (Celery) |
| GET | `/tasks/{task_id}` | PDF task status |
| GET | `/invoices/{id}/pdf/download` | Download PDF |

Interactive docs: `http://localhost:8000/docs`

### Example

```bash
curl -X POST http://localhost:8000/invoices/from-text \
  -H "X-Api-Key: $API_KEY" -H "Content-Type: application/json" \
  -d '{"text": "Rahul ko 2 laptop aur ek mouse chahiye"}'
```

## Architecture

```
main.py          API layer: routes, status codes
service.py       Business logic: validation, totals, atomic invoice creation
repository.py    SQL queries
ai_parser.py     LLM parsing, schema validation, catalog grounding
tasks.py         Celery tasks (PDF generation)
auth_router.py   JWT auth routes
evals/           Labelled dataset + evaluation script
```

## Run locally

```bash
cp .env.example .env          # add your GROQ_API_KEY
docker-compose up --build     # API, worker, PostgreSQL, Redis
```

Tests:

```bash
pip install -r requirements.txt
python -m pytest -q
```

## Roadmap

- [x] PostgreSQL
- [x] JWT authentication
- [x] Async PDF generation via Celery + Redis
- [x] Docker + docker-compose
- [x] pytest suite + CI
- [x] LLM text-to-invoice with evaluation
- [ ] Parse invoice photos and PDFs (vision model)
- [ ] Response caching for repeated parses
- [ ] Email delivery of invoices
- [ ] Public demo deployment
