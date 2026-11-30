from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Depends, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from typing import List
from datetime import datetime
import os

from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

from init_db import init_db
from database import get_connection
from security import verify_api_key
from schemas import ProductCreate, InvoiceCreate
from repository import get_invoice_by_id, get_invoice_items
from repository import (
    get_product_by_id,
    insert_invoice,
    insert_invoice_item,
    reduce_product_stock,
)
from service import (
    create_invoice_service,
    ProductNotFoundError,
    InsufficientStockError,
)
from auth_router import router as auth_router
from jwt_dependency import get_current_user
from tasks import generate_pdf_task
from logger import get_logger
from ai_parser import parse_invoice_from_text, AIParseError, AIServiceError

logger = get_logger(__name__)


limiter = Limiter(key_func=get_remote_address)


class ParseTextRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    logger.info("Database initialised")
    yield
    logger.info("App shutting down")


app = FastAPI(
    title="Invoice Generator API",
    description="Production-grade invoice management with async PDF generation.",
    version="1.0.0",
    lifespan=lifespan,
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.include_router(auth_router)

PDF_FOLDER = "pdfs"
os.makedirs(PDF_FOLDER, exist_ok=True)


@app.get("/")
def root():
    return {"message": "Invoice Generator API is running."}


@app.get("/health")
def health_check():
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT 1")
        conn.close()
        logger.info("Health check passed")
        return {"status": "healthy", "database": "connected"}
    except Exception as e:
        logger.error("Health check failed", extra={"error": str(e)})
        raise HTTPException(status_code=500, detail="Database connection failed")


@app.post("/products", dependencies=[Depends(verify_api_key)])
@limiter.limit("30/minute")
def create_product(request: Request, product: ProductCreate):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO products (name, current_price, stock_quantity) VALUES (%s, %s, %s)",
        (product.name, product.current_price, product.stock_quantity),
    )
    conn.commit()
    conn.close()
    logger.info("Product created", extra={"product_name": product.name, "price": product.current_price})
    return {"message": "Product created successfully"}


@app.get("/products", dependencies=[Depends(verify_api_key)])
@limiter.limit("60/minute")
def get_products(request: Request):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM products")
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


@app.post("/invoices", dependencies=[Depends(verify_api_key)])
@limiter.limit("20/minute")
def create_invoice(request: Request, invoice: InvoiceCreate):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        invoice_id, invoice_number, total = create_invoice_service(cursor, invoice)
        conn.commit()
        logger.info("Invoice created", extra={
            "invoice_id": invoice_id,
            "invoice_number": invoice_number,
            "total": total,
            "customer": invoice.customer_name,
        })
    except ProductNotFoundError as e:
        conn.rollback()
        logger.error("Invoice creation failed — product not found", extra={"error": str(e)})
        raise HTTPException(status_code=404, detail=str(e))
    except InsufficientStockError as e:
        conn.rollback()
        logger.error("Invoice creation failed — insufficient stock", extra={"error": str(e)})
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        conn.rollback()
        logger.error("Invoice creation failed — unexpected error", extra={"error": str(e)})
        raise
    finally:
        conn.close()

    return {
        "message": "Invoice created successfully",
        "invoice_id": invoice_id,
        "invoice_number": invoice_number,
        "total": total,
    }


@app.get("/invoices", dependencies=[Depends(verify_api_key)])
@limiter.limit("60/minute")
def get_all_invoices(request: Request):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM invoices ORDER BY created_at DESC")
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


@app.get("/invoices/stats/summary", dependencies=[Depends(verify_api_key)])
@limiter.limit("30/minute")
def invoice_stats(request: Request):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT COUNT(*) as total FROM invoices")
        total = cursor.fetchone()["total"]
        cursor.execute("SELECT COALESCE(SUM(total), 0) as revenue FROM invoices")
        revenue = cursor.fetchone()["revenue"]
        cursor.execute("SELECT COUNT(*) as today FROM invoices WHERE created_at::date = CURRENT_DATE")
        today = cursor.fetchone()["today"]
        cursor.execute("SELECT COUNT(*) as total_products FROM products")
        total_products = cursor.fetchone()["total_products"]
        logger.info("Stats fetched", extra={"total_invoices": total, "revenue": revenue})
        return {
            "total_invoices": total,
            "total_revenue": round(revenue, 2),
            "invoices_today": today,
            "total_products": total_products,
        }
    finally:
        conn.close()


@app.get("/invoices/{invoice_id}", dependencies=[Depends(verify_api_key)])
@limiter.limit("60/minute")
def get_invoice(request: Request, invoice_id: int):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        invoice = get_invoice_by_id(cursor, invoice_id)
        if not invoice:
            raise HTTPException(status_code=404, detail="Invoice not found")
        items = get_invoice_items(cursor, invoice_id)
        return {
            "invoice": dict(invoice),
            "items": [dict(item) for item in items],
        }
    finally:
        conn.close()


@app.post("/invoices/{invoice_id}/pdf", dependencies=[Depends(verify_api_key)])
@limiter.limit("10/minute")
def generate_invoice_pdf(request: Request, invoice_id: int, template: str = "standard"):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        invoice = get_invoice_by_id(cursor, invoice_id)
        if not invoice:
            raise HTTPException(status_code=404, detail="Invoice not found")
    finally:
        conn.close()

    task = generate_pdf_task.delay(invoice_id, template)
    logger.info("PDF task queued", extra={"invoice_id": invoice_id, "task_id": task.id, "template": template})

    return {
        "message": "PDF generation started",
        "task_id": task.id,
        "status_url": f"/tasks/{task.id}",
        "template": template,
    }


@app.get("/tasks/{task_id}", dependencies=[Depends(verify_api_key)])
@limiter.limit("60/minute")
def get_task_status(request: Request, task_id: str):
    result = generate_pdf_task.AsyncResult(task_id)
    if result.state == "PENDING":
        return {"task_id": task_id, "status": "pending"}
    elif result.state == "STARTED":
        return {"task_id": task_id, "status": "processing"}
    elif result.state == "SUCCESS":
        return {"task_id": task_id, "status": "completed", "result": result.result}
    elif result.state == "FAILURE":
        logger.error("PDF task failed", extra={"task_id": task_id, "error": str(result.result)})
        return {"task_id": task_id, "status": "failed", "error": str(result.result)}
    else:
        return {"task_id": task_id, "status": result.state}


@app.get("/invoices/{invoice_id}/pdf/download", dependencies=[Depends(verify_api_key)])
@limiter.limit("20/minute")
def download_invoice_pdf(request: Request, invoice_id: int):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        invoice = get_invoice_by_id(cursor, invoice_id)
        if not invoice:
            raise HTTPException(status_code=404, detail="Invoice not found")
        if not invoice["pdf_path"] or not os.path.exists(invoice["pdf_path"]):
            raise HTTPException(
                status_code=404,
                detail="PDF not generated yet. POST to /invoices/{id}/pdf first."
            )
        logger.info("PDF downloaded", extra={"invoice_id": invoice_id})
        return FileResponse(
            invoice["pdf_path"],
            media_type="application/pdf",
            filename=f"{invoice['invoice_number']}.pdf",
        )
    finally:
        conn.close()


def _load_catalog():
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name, current_price, stock_quantity FROM products")
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()


def _run_parser(text: str):
    products = _load_catalog()
    if not products:
        raise HTTPException(status_code=400, detail="No products available. Add products first.")
    try:
        return parse_invoice_from_text(text, products)
    except AIParseError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except AIServiceError as e:
        logger.error("AI service failed", extra={"error": str(e)})
        raise HTTPException(status_code=503, detail="AI service unavailable, try again shortly")


@app.post("/invoices/parse-text", dependencies=[Depends(verify_api_key)])
@limiter.limit("10/minute")
def parse_invoice_text(request: Request, body: ParseTextRequest):
    """Preview: turn free text into invoice items without saving anything."""
    result = _run_parser(body.text)
    logger.info("Invoice parsed from text", extra={
        "items": len(result.items),
        "unmatched": len(result.unmatched_items),
        "latency_ms": result.latency_ms,
    })
    return {
        "parsed_data": result.model_dump(),
        "ready_to_create": result.ready_to_create,
        "hint": "POST the same text to /invoices/from-text to create the invoice",
    }


@app.post("/invoices/from-text", dependencies=[Depends(verify_api_key)])
@limiter.limit("10/minute")
def create_invoice_from_text(request: Request, body: ParseTextRequest):
    """Parse free text with the LLM and create the invoice in one atomic step.

    Refuses to create anything if an item was not recognised or is out of
    stock, so a misread never turns into a wrong invoice.
    """
    result = _run_parser(body.text)
    if not result.ready_to_create:
        raise HTTPException(status_code=422, detail={
            "message": "Invoice needs review before it can be created",
            "parsed_data": result.model_dump(),
        })

    invoice = InvoiceCreate(
        customer_name=result.customer_name,
        items=[{"product_id": i.product_id, "quantity": i.quantity} for i in result.items],
    )
    conn = get_connection()
    cursor = conn.cursor()
    try:
        invoice_id, invoice_number, total = create_invoice_service(cursor, invoice)
        conn.commit()
    except (ProductNotFoundError, InsufficientStockError) as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    logger.info("Invoice created from text", extra={
        "invoice_id": invoice_id, "latency_ms": result.latency_ms,
    })
    return {
        "message": "Invoice created from text",
        "invoice_id": invoice_id,
        "invoice_number": invoice_number,
        "total": total,
        "parsed_data": result.model_dump(),
    }
