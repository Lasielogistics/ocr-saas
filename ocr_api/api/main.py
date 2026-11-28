"""FastAPI main application for OCR SaaS API."""
import hashlib
import os
import re
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, UploadFile, File, Depends, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from shared.supabase_client import SupabaseClientFactory, init_customer_clients
from shared.storage import get_storage
from shared.models import DocumentStatus
from api.auth import get_current_customer
from api.models import (
    UploadResponse,
    StatusResponse,
    DocumentListResponse,
    WebhookRequest,
    WebhookResponse,
    CustomerCreateRequest,
    CustomerCreateResponse,
    EmailConfigRequest,
)
from api.celery_app import celery_app
from shared.zone_routes import register_zone_routes
from shared.pipeline_routes import register_pipeline_routes
from shared.container_link import register_container_link_routes
from shared.delivery_orders import register_delivery_order_routes

# ocr_documents.tenant_id is NOT NULL with no default and nothing here was setting it, so
# every upload failed the insert. Single-tenant today; override via env if that changes.
TENANT_ID = os.getenv("TMS_TENANT_ID", "00000000-0000-0000-0000-000000000001")


# Initialize FastAPI app
app = FastAPI(
    title="OCR SaaS API",
    description="Multi-tenant OCR processing API",
    version="1.0.0",
)

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Zone OCR endpoints. The bodies live in shared/zone_routes.py, which is bind-mounted, so
# iterating on that feature needs a restart rather than an image rebuild.
register_zone_routes(app, get_current_customer)
register_pipeline_routes(app, get_current_customer)
register_container_link_routes(app, get_current_customer)
register_delivery_order_routes(app, get_current_customer)


@app.on_event("startup")
async def startup_event():
    """Initialize customer clients on startup."""
    try:
        init_customer_clients()
    except FileNotFoundError:
        print("Warning: Customer config file not found. Run with populated config.")


@app.get("/health")
async def health_check():
    """Health check endpoint."""
    return {"status": "ok", "timestamp": datetime.utcnow().isoformat()}


class StatsResponse(BaseModel):
    """Response for document stats endpoint."""
    review: int
    failed: int
    ocr: int
    verified: int
    total: int
    linked: int
    unlinked: int
    linked_percent: float
    # Field extraction metrics for key fields
    field_date: int = 0
    field_time: int = 0
    field_terminal: int = 0
    field_license_plate: int = 0
    field_container: int = 0
    field_chassis: int = 0
    field_complete: int = 0  # docs with all 6 fields


@app.get("/api/v1/documents/stats", response_model=StatsResponse)
async def get_document_stats(
    customer_id: str = Depends(get_current_customer),
):
    """Get document counts by status - lightweight endpoint for dashboard."""
    supabase = SupabaseClientFactory.get_client(customer_id)

    # Get all documents with their fields
    result = supabase.table("ocr_documents").select("id,job_id,status,container_number").execute()

    counts = {"review": 0, "failed": 0, "ocr": 0, "completed": 0, "verified": 0, "total": len(result.data)}
    linked = 0
    unlinked = 0

    # Get extracted fields to check container_number
    doc_ids = [doc["id"] for doc in result.data]
    if doc_ids:
        fields_result = supabase.table("ocr_extracted_fields").select("document_id,field_name,field_value").in_(
            "document_id", doc_ids
        ).execute()

        # Linked means tied to a TMS container (shared/container_link.py). This used to count
        # any document with a container number read off the page, which said nothing about
        # whether that container exists - the field-extraction tile already counts those.
        for doc in result.data:
            status = doc.get("status")
            if status in counts:
                counts[status] += 1

            if doc.get("container_number"):
                linked += 1
            else:
                unlinked += 1
    else:
        for doc in result.data:
            status = doc.get("status")
            if status in counts:
                counts[status] += 1

    linked_percent = (linked / counts["total"] * 100) if counts["total"] > 0 else 0.0

    # Field extraction metrics - count docs with each key field
    field_counts = {"date": 0, "time": 0, "terminal": 0, "license_plate": 0, "container_number": 0, "chassis_number": 0}
    field_complete = 0

    # Build a map of document_id -> set of field names extracted
    fields_by_doc = {}
    if doc_ids:
        for f in fields_result.data:
            doc_id = f["document_id"]
            if doc_id not in fields_by_doc:
                fields_by_doc[doc_id] = set()
            if f["field_value"]:
                fields_by_doc[doc_id].add(f["field_name"])

    # Key fields to track
    key_field_names = ["date", "time", "terminal", "license_plate", "container_number", "chassis_number"]

    # Count docs with each field and complete set
    for doc in result.data:
        doc_uuid = doc["id"]
        doc_fields = fields_by_doc.get(doc_uuid, set())

        has_all_6 = True
        for fname in key_field_names:
            if fname in doc_fields:
                field_counts[fname] += 1
            else:
                has_all_6 = False

        if has_all_6:
            field_complete += 1

    return StatsResponse(
        review=counts["review"],
        failed=counts["failed"],
        ocr=counts["ocr"],
        verified=counts["verified"],
        total=counts["total"],
        linked=linked,
        unlinked=unlinked,
        linked_percent=round(linked_percent, 1),
        field_date=field_counts["date"],
        field_time=field_counts["time"],
        field_terminal=field_counts["terminal"],
        field_license_plate=field_counts["license_plate"],
        field_container=field_counts["container_number"],
        field_chassis=field_counts["chassis_number"],
        field_complete=field_complete,
    )


@app.post("/api/v1/upload", response_model=UploadResponse)
async def upload_document(
    file: UploadFile = File(...),
    webhook_url: Optional[str] = None,
    customer_id: str = Depends(get_current_customer),
):
    """
    Upload a document for OCR processing.

    For multi-page PDFs, each page is split into a separate document.
    Returns the primary job_id - use /api/v1/status/{job_id} to check status.

    For multi-page PDFs, use /api/v1/upload/multi to get all page job_ids.
    """
    storage = get_storage()

    # Validate file
    if not file.filename:
        raise HTTPException(status_code=400, detail="No filename provided")

    if not storage.is_supported_file(file.filename):
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type. Supported: .pdf, .jpg, .jpeg, .png, .tiff, .tif, .bmp"
        )

    # Read file content
    content = await file.read()

    # Check file size (50MB limit)
    if len(content) > 50 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File too large (max 50MB)")

    # Save to pending
    job_id, file_path = storage.save_upload(content, file.filename, customer_id)

    # Get customer config for Supabase
    config = SupabaseClientFactory.get_config(customer_id)
    supabase = SupabaseClientFactory.get_client(customer_id)

    # Check if PDF has multiple pages
    is_multi_page = file.filename.lower().endswith('.pdf')
    page_count = 1
    parent_job_id = None
    final_job_id = job_id

    if is_multi_page:
        # Split PDF into individual pages
        from pdf2image import convert_from_path
        images = convert_from_path(file_path, dpi=200)
        page_count = len(images)

        if page_count > 1:
            # Multi-page PDF - will create separate jobs for each page
            parent_job_id = job_id

            # Get customer pending directory for split pages
            customer_pending = storage.pending_path / customer_id
            customer_pending.mkdir(parents=True, exist_ok=True)

            # Process pages
            page_job_ids = []
            for page_num in range(page_count):
                # Create page job_id
                page_job_id = f"{job_id[:8]}_p{page_num + 1:03d}"

                # Save individual page as PNG
                from PIL import Image
                page_path = customer_pending / f"{page_job_id}.png"
                images[page_num].save(page_path, "PNG")

                # Insert document record for this page
                doc_record = {
                    "job_id": page_job_id,
                    "filename": f"{Path(file.filename).stem}_page_{page_num + 1}.png",
                    "status": "queued",
                    "webhook_url": webhook_url or config.get("webhook_url"),
                    "page_count": 1,
                    "parent_job_id": parent_job_id,
                    "tenant_id": TENANT_ID,
                }
                supabase.table("ocr_documents").insert([doc_record]).execute()

                # Queue OCR task for this page
                celery_app.send_task(
                    "tasks.process_document",
                    args=[page_job_id, customer_id, str(page_path)],
                    task_id=page_job_id,
                )
                page_job_ids.append(page_job_id)

            # The pages are the documents; the original has no row of its own, since one
            # would sit in the review queue duplicating every page. (This used to "mark the
            # parent completed" - an update on a row that was never inserted, to a status
            # the CHECK constraint does not allow, so it silently did nothing and the
            # original was left in pending/ for good.) Kept beside the processed pages, so
            # /documents/{parent_job_id}/file still serves the whole scan.
            storage.move_to_processed(file_path, parent_job_id)

            # Return first page job_id as primary
            final_job_id = page_job_ids[0]

            return UploadResponse(
                job_id=final_job_id,
                status=DocumentStatus.QUEUED,
                filename=f"{Path(file.filename).stem}_page_1.png",
                created_at=datetime.utcnow(),
                page_count=page_count,
                parent_job_id=parent_job_id,
            )

    # Single page document
    doc_record = {
        "job_id": job_id,
        "filename": file.filename,
        "status": "queued",
        "webhook_url": webhook_url or config.get("webhook_url"),
        "page_count": 1,
        "tenant_id": TENANT_ID,
    }
    supabase.table("ocr_documents").insert([doc_record]).execute()

    # Queue OCR task
    celery_app.send_task(
        "tasks.process_document",
        args=[job_id, customer_id, file_path],
        task_id=job_id,
    )

    return UploadResponse(
        job_id=job_id,
        status=DocumentStatus.QUEUED,
        filename=file.filename,
        created_at=datetime.utcnow(),
        page_count=1,
    )


@app.get("/api/v1/status/{job_id}", response_model=StatusResponse)
async def get_status(
    job_id: str,
    customer_id: str = Depends(get_current_customer),
):
    """Get the status and results of an OCR job."""
    supabase = SupabaseClientFactory.get_client(customer_id)

    # Fetch document
    result = supabase.table("ocr_documents").select("*").eq("job_id", job_id).execute()

    if not result.data:
        raise HTTPException(status_code=404, detail="Job not found")

    doc = result.data[0]

    # Fetch extracted fields
    fields_result = supabase.table("ocr_extracted_fields").select("*").eq("document_id", doc["id"]).execute()

    # Build extracted fields dict
    extracted_fields = {}
    for field in fields_result.data:
        extracted_fields[field["field_name"]] = field["field_value"]

    return StatusResponse(
        job_id=doc["job_id"],
        filename=doc.get("filename"),
        status=DocumentStatus(doc["status"]),
        document_type=doc.get("document_type"),
        confidence_score=doc.get("confidence_score"),
        extracted_fields=extracted_fields,
        ocr_text=doc.get("ocr_text"),
        error_message=doc.get("error_message"),
        processed_at=doc.get("processed_at"),
        created_at=doc["created_at"],
    )


@app.get("/api/v1/documents", response_model=DocumentListResponse)
async def list_documents(
    limit: int = 50,
    offset: int = 0,
    status_filter: Optional[str] = None,
    order: str = "newest",
    document_type: Optional[str] = None,
    customer_id: str = Depends(get_current_customer),
):
    """List recent documents for a customer.

    order=ready puts the documents closest to done first: linked to a TMS container,
    confidently classified, then newest.
    """
    supabase = SupabaseClientFactory.get_client(customer_id)

    query = supabase.table("ocr_documents").select("*").limit(limit).offset(offset)
    if order == "ready":
        query = query.order(
            "(container_number IS NOT NULL) DESC, (needs_manual_review IS TRUE), "
            "coalesce(classification_confidence, 0) DESC, created_at", desc=True)
    else:
        query = query.order("created_at", desc=True)

    if status_filter:
        query = query.eq("status", status_filter)
    if document_type:
        query = query.eq("document_type", document_type)

    result = query.execute()

    if not result.data:
        return DocumentListResponse(documents=[], total=0)

    doc_ids = [doc["id"] for doc in result.data]

    # Batch fetch all extracted fields for all documents
    fields_result = supabase.table("ocr_extracted_fields").select("*").in_("document_id", doc_ids).execute()
    fields_by_doc = {}
    for f in fields_result.data:
        doc_id = f["document_id"]
        if doc_id not in fields_by_doc:
            fields_by_doc[doc_id] = {}
        fields_by_doc[doc_id][f["field_name"]] = f["field_value"]

    # Get all container numbers and batch fetch companies. A linked container is the one
    # the document is about; the first number read off the page is only a guess.
    container_numbers = set()
    for doc in result.data:
        fields = fields_by_doc.get(doc["id"], {})
        cn = doc.get("container_number") or fields.get("container_number")
        if cn:
            container_numbers.add(cn)

    # Batch fetch containers
    company_by_container = {}
    if container_numbers:
        containers_result = supabase.table("containers").select('container_number,"Company"').in_(
            "container_number", list(container_numbers)
        ).execute()
        for c in containers_result.data:
            company_by_container[c["container_number"]] = c.get("Company")

    documents = []
    for doc in result.data:
        extracted_fields = fields_by_doc.get(doc["id"], {})
        container_number = doc.get("container_number") or extracted_fields.get("container_number")
        company = company_by_container.get(container_number) if container_number else None

        documents.append(StatusResponse(
            job_id=doc["job_id"],
            filename=doc.get("filename"),
            status=DocumentStatus(doc["status"]),
            document_type=doc.get("document_type"),
            confidence_score=doc.get("confidence_score"),
            extracted_fields=extracted_fields,
            container_number=container_number,
            container_linked=bool(doc.get("container_number")),
            company=company,
            error_message=doc.get("error_message"),
            processed_at=doc.get("processed_at"),
            created_at=doc["created_at"],
        ))

    return DocumentListResponse(documents=documents, total=len(documents))


@app.get("/api/v1/document/{job_id}")
async def get_document(
    job_id: str,
    customer_id: str = Depends(get_current_customer),
):
    """Get full document details including extracted fields."""
    supabase = SupabaseClientFactory.get_client(customer_id)

    # Fetch document
    result = supabase.table("ocr_documents").select("*").eq("job_id", job_id).execute()

    if not result.data:
        raise HTTPException(status_code=404, detail="Job not found")

    doc = result.data[0]

    # Fetch extracted fields
    fields_result = supabase.table("ocr_extracted_fields").select("*").eq("document_id", doc["id"]).execute()

    return {
        "document": doc,
        "extracted_fields": fields_result.data,
    }


@app.get("/api/v1/documents/{job_id}/pages")
async def get_document_pages(
    job_id: str,
    customer_id: str = Depends(get_current_customer),
):
    """The other pages of the multi-page scan this page was split from, in page order."""
    supabase = SupabaseClientFactory.get_client(customer_id)
    result = supabase.table("ocr_documents").select("parent_job_id").eq("job_id", job_id).execute()
    if not result.data:
        raise HTTPException(status_code=404, detail="Job not found")
    parent = result.data[0].get("parent_job_id")
    if not parent:
        return {"parent_job_id": None, "pages": []}

    pages = supabase.table("ocr_documents").select("job_id,filename,status") \
        .eq("parent_job_id", parent).order("job_id").execute().data or []
    # Page job_ids are "{parent[:8]}_p001", so job_id order is page order.
    return {"parent_job_id": parent, "pages": [
        {"job_id": p["job_id"], "filename": p.get("filename"), "status": p.get("status"),
         "page": i + 1}
        for i, p in enumerate(pages)
    ]}


@app.post("/api/v1/webhook", response_model=WebhookResponse)
async def configure_webhook(
    request: WebhookRequest,
    customer_id: str = Depends(get_current_customer),
):
    """Configure webhook URL for job completion notifications."""
    return WebhookResponse(
        success=True,
        message=f"Webhook URL configured: {request.webhook_url}"
    )


@app.post("/api/v1/email/configure", response_model=WebhookResponse)
async def configure_email(
    request: EmailConfigRequest,
    customer_id: str = Depends(get_current_customer),
):
    """Configure IMAP email settings for email ingestion."""
    return WebhookResponse(
        success=True,
        message="Email configuration updated"
    )


@app.post("/api/v1/customer", response_model=CustomerCreateResponse)
async def create_customer(request: CustomerCreateRequest):
    """
    Create a new customer (admin endpoint).
    """
    customer_id = f"cust_{uuid.uuid4().hex[:12]}"
    api_key = f"ocr_{uuid.uuid4().hex}"
    api_key_hash = hashlib.sha256(api_key.encode()).hexdigest()

    # Create customer config
    from shared.models import CustomerConfig
    customer_config = CustomerConfig(
        customer_id=customer_id,
        customer_name=request.customer_name,
        supabase_url=request.supabase_url,
        supabase_key=request.supabase_key,
        api_key_hash=api_key_hash,
        email_imap={
            "host": request.email_host,
            "port": request.email_port,
            "user": request.email_user,
            "password": request.email_pass,
            "folder": "INBOX",
        } if request.email_host else None,
    )

    # Add to registry
    SupabaseClientFactory.add_customer(customer_config)

    return CustomerCreateResponse(
        customer_id=customer_id,
        api_key=api_key,
        message="Customer created successfully"
    )


class DocumentUpdateRequest(BaseModel):
    document_type: Optional[str] = None
    ocr_text: Optional[str] = None
    extracted_fields: Optional[dict[str, str]] = None


class DocumentUpdateResponse(BaseModel):
    success: bool
    message: str


@app.post("/api/v1/documents/{job_id}", response_model=DocumentUpdateResponse)
async def update_document(
    job_id: str,
    request: DocumentUpdateRequest,
    customer_id: str = Depends(get_current_customer),
):
    """Update document metadata."""
    supabase = SupabaseClientFactory.get_client(customer_id)

    # Check document exists
    result = supabase.table("ocr_documents").select("id").eq("job_id", job_id).execute()
    if not result.data:
        raise HTTPException(status_code=404, detail="Job not found")

    # Build update data
    update_data = {}
    if request.document_type:
        update_data["document_type"] = request.document_type
    if request.ocr_text is not None:
        update_data["ocr_text"] = request.ocr_text
    if request.extracted_fields:
        update_data["status"] = "completed"

    if update_data:
        supabase.table("ocr_documents").update(update_data).eq("job_id", job_id).execute()

    return DocumentUpdateResponse(success=True, message=f"Document {job_id} updated")


@app.post("/api/v1/documents/{job_id}/review")
async def update_document_review(
    job_id: str,
    document_type: Optional[str] = None,
    customer_id: str = Depends(get_current_customer),
):
    """Update document for review - set document_type or mark for review."""
    supabase = SupabaseClientFactory.get_client(customer_id)

    # Fetch document
    result = supabase.table("ocr_documents").select("*").eq("job_id", job_id).execute()

    if not result.data:
        raise HTTPException(status_code=404, detail="Job not found")

    doc = result.data[0]

    # Update fields
    update_data = {"status": "review"}
    if document_type:
        update_data["document_type"] = document_type

    supabase.table("ocr_documents").update(update_data).eq("job_id", job_id).execute()

    return {"success": True, "message": f"Document {job_id} updated"}


@app.get("/api/v1/review/documents", response_model=DocumentListResponse)
async def get_review_documents(
    limit: int = 50,
    offset: int = 0,
    customer_id: str = Depends(get_current_customer),
):
    """Get all documents in review status."""
    supabase = SupabaseClientFactory.get_client(customer_id)

    result = supabase.table("ocr_documents").select("*")\
        .eq("status", "review")\
        .order("created_at", desc=True)\
        .limit(limit)\
        .offset(offset)\
        .execute()

    if not result.data:
        return DocumentListResponse(documents=[], total=0)

    doc_ids = [doc["id"] for doc in result.data]

    # Batch fetch all extracted fields
    fields_result = supabase.table("ocr_extracted_fields").select("*").in_("document_id", doc_ids).execute()
    fields_by_doc = {}
    for f in fields_result.data:
        doc_id = f["document_id"]
        if doc_id not in fields_by_doc:
            fields_by_doc[doc_id] = {}
        fields_by_doc[doc_id][f["field_name"]] = f["field_value"]

    # Get all container numbers and batch fetch companies
    container_numbers = set()
    for doc in result.data:
        fields = fields_by_doc.get(doc["id"], {})
        cn = fields.get("container_number")
        if cn:
            container_numbers.add(cn)

    company_by_container = {}
    if container_numbers:
        containers_result = supabase.table("containers").select('container_number,"Company"').in_(
            "container_number", list(container_numbers)
        ).execute()
        for c in containers_result.data:
            company_by_container[c["container_number"]] = c.get("Company")

    documents = []
    for doc in result.data:
        extracted_fields = fields_by_doc.get(doc["id"], {})
        container_number = extracted_fields.get("container_number")
        company = company_by_container.get(container_number) if container_number else None

        documents.append(StatusResponse(
            job_id=doc["job_id"],
            filename=doc.get("filename"),
            status=DocumentStatus(doc["status"]),
            document_type=doc.get("document_type"),
            confidence_score=doc.get("confidence_score"),
            extracted_fields=extracted_fields,
            container_number=container_number,
            company=company,
            ocr_text=doc.get("ocr_text"),
            error_message=doc.get("error_message"),
            processed_at=doc.get("processed_at"),
            created_at=doc["created_at"],
        ))

    return DocumentListResponse(documents=documents, total=len(documents))


@app.get("/api/v1/failed/documents", response_model=DocumentListResponse)
async def get_failed_documents(
    limit: int = 50,
    offset: int = 0,
    customer_id: str = Depends(get_current_customer),
):
    """Get all documents in failed status."""
    supabase = SupabaseClientFactory.get_client(customer_id)

    result = supabase.table("ocr_documents").select("*")\
        .eq("status", "failed")\
        .order("created_at", desc=True)\
        .limit(limit)\
        .offset(offset)\
        .execute()

    if not result.data:
        return DocumentListResponse(documents=[], total=0)

    doc_ids = [doc["id"] for doc in result.data]

    # Batch fetch all extracted fields
    fields_result = supabase.table("ocr_extracted_fields").select("*").in_("document_id", doc_ids).execute()
    fields_by_doc = {}
    for f in fields_result.data:
        doc_id = f["document_id"]
        if doc_id not in fields_by_doc:
            fields_by_doc[doc_id] = {}
        fields_by_doc[doc_id][f["field_name"]] = f["field_value"]

    # Get all container numbers and batch fetch companies
    container_numbers = set()
    for doc in result.data:
        fields = fields_by_doc.get(doc["id"], {})
        cn = fields.get("container_number")
        if cn:
            container_numbers.add(cn)

    company_by_container = {}
    if container_numbers:
        containers_result = supabase.table("containers").select('container_number,"Company"').in_(
            "container_number", list(container_numbers)
        ).execute()
        for c in containers_result.data:
            company_by_container[c["container_number"]] = c.get("Company")

    documents = []
    for doc in result.data:
        extracted_fields = fields_by_doc.get(doc["id"], {})
        container_number = extracted_fields.get("container_number")
        company = company_by_container.get(container_number) if container_number else None

        documents.append(StatusResponse(
            job_id=doc["job_id"],
            filename=doc.get("filename"),
            status=DocumentStatus(doc["status"]),
            document_type=doc.get("document_type"),
            confidence_score=doc.get("confidence_score"),
            extracted_fields=extracted_fields,
            container_number=container_number,
            company=company,
            ocr_text=doc.get("ocr_text"),
            error_message=doc.get("error_message"),
            processed_at=doc.get("processed_at"),
            created_at=doc["created_at"],
        ))

    return DocumentListResponse(documents=documents, total=len(documents))


@app.get("/api/v1/documents/{job_id}/file")
async def get_document_file(
    job_id: str,
    customer_id: str = Depends(get_current_customer),
):
    """Serve the original document file."""
    from fastapi.responses import FileResponse
    from shared.zone_ocr import resolve_document_path

    # Resolve by extension rather than assuming .pdf: documents uploaded as images live on
    # disk as .jpg/.png and used to 404 here, which also made them impossible to preview.
    try:
        path = resolve_document_path(job_id)
    except (FileNotFoundError, ValueError):
        raise HTTPException(status_code=404, detail="File not found")

    media_types = {
        ".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".png": "image/png", ".tif": "image/tiff", ".tiff": "image/tiff",
        ".bmp": "image/bmp",
    }
    return FileResponse(
        path=str(path),
        filename=path.name,
        media_type=media_types.get(path.suffix.lower(), "application/octet-stream"),
    )


@app.get("/api/v1/containers/search")
async def search_containers(
    q: str = "",
    limit: int = 10,
    customer_id: str = Depends(get_current_customer),
):
    """Search containers by container number or other fields."""
    supabase = SupabaseClientFactory.get_client(customer_id)

    if not q or len(q) < 2:
        return {"containers": [], "total": 0}

    # Search by container number (partial match)
    result = supabase.table("containers").select("*").ilike(
        "container_number", f"%{q}%"
    ).limit(limit).execute()

    return {"containers": result.data, "total": len(result.data)}


class DocumentSaveRequest(BaseModel):
    document_type: Optional[str] = None
    container_number: Optional[str] = None
    chassis_number: Optional[str] = None
    terminal: Optional[str] = None
    seal_number: Optional[str] = None
    vessel_voyage: Optional[str] = None
    driver_name: Optional[str] = None
    gate_in: Optional[str] = None
    gate_out: Optional[str] = None
    notes: Optional[str] = None
    ocr_text: Optional[str] = None
    # Additional fields for various document types
    invoice_number: Optional[str] = None
    amount: Optional[str] = None
    company: Optional[str] = None
    receipt_number: Optional[str] = None
    reference_number: Optional[str] = None
    rate: Optional[str] = None
    fuel_type: Optional[str] = None
    location: Optional[str] = None
    weight: Optional[str] = None
    load_number: Optional[str] = None
    pickup_location: Optional[str] = None
    delivery_location: Optional[str] = None
    appointment_date: Optional[str] = None
    appointment_time: Optional[str] = None
    yard_location: Optional[str] = None
    time: Optional[str] = None
    # DOC_FIELDS renders a plain "Date" input for invoices, receipts and fuel receipts, and
    # the extractor writes `date` rows. Without it here Pydantic silently drops whatever the
    # reviewer typed, and the delete-then-reinsert below then removes the extractor's row too.
    date: Optional[str] = None
    # Carrier code, recorded separately from the carrier's name because the two are printed
    # together and each is wanted on its own.
    scac: Optional[str] = None
    # The ocean carrier the container belongs to. Separate from `company`/`scac`, which
    # name the drayage carrier hauling it - both are printed on the same ticket.
    steamship_line: Optional[str] = None
    # Counted in the key-field stats and the x/6 badge since before it could be
    # extracted, so every document capped at 5 of 6 until this existed.
    license_plate: Optional[str] = None
    transaction_type: Optional[str] = None
    container_size: Optional[str] = None
    # Exports move on a booking; terminals print it as "BOOKING/BL" or "Booking #".
    booking_number: Optional[str] = None
    # Fields a reviewer invented for one document. The rest of this model is an allow-list,
    # which is right for the known vocabulary but would silently discard anything new -
    # exactly how the missing `date` entry was losing typed values.
    custom_fields: Optional[dict] = None


@app.post("/api/v1/documents/{job_id}/save")
async def save_document_review(
    job_id: str,
    request: DocumentSaveRequest,
    customer_id: str = Depends(get_current_customer),
):
    """Save reviewed document data including extracted fields."""
    supabase = SupabaseClientFactory.get_client(customer_id)

    # Check document exists
    result = supabase.table("ocr_documents").select("id").eq("job_id", job_id).execute()
    if not result.data:
        raise HTTPException(status_code=404, detail="Job not found")

    doc_id = result.data[0]["id"]

    # Update document
    update_data = {
        "status": "verified",
        "document_type": request.document_type,
        "ocr_text": request.ocr_text,
    }
    supabase.table("ocr_documents").update(update_data).eq("job_id", job_id).execute()

    # Save extracted fields
    fields_to_save = {
        "container_number": request.container_number,
        "chassis_number": request.chassis_number,
        "terminal": request.terminal,
        "seal_number": request.seal_number,
        "vessel_voyage": request.vessel_voyage,
        "driver_name": request.driver_name,
        "gate_in": request.gate_in,
        "gate_out": request.gate_out,
        "notes": request.notes,
        "invoice_number": request.invoice_number,
        "amount": request.amount,
        "company": request.company,
        "receipt_number": request.receipt_number,
        "reference_number": request.reference_number,
        "rate": request.rate,
        "fuel_type": request.fuel_type,
        "location": request.location,
        "weight": request.weight,
        "load_number": request.load_number,
        "pickup_location": request.pickup_location,
        "delivery_location": request.delivery_location,
        "appointment_date": request.appointment_date,
        "appointment_time": request.appointment_time,
        "yard_location": request.yard_location,
        "time": request.time,
        "date": request.date,
        "scac": request.scac,
        "steamship_line": request.steamship_line,
        "license_plate": request.license_plate,
        "transaction_type": request.transaction_type,
        "container_size": request.container_size,
        "booking_number": request.booking_number,
    }

    for raw_name, raw_value in (request.custom_fields or {}).items():
        slug = re.sub(r"[^a-z0-9_]", "", str(raw_name).strip().lower().replace(" ", "_"))[:40]
        if slug and raw_value not in (None, ""):
            fields_to_save.setdefault(slug, str(raw_value))

    # Remove None values
    fields_to_save = {k: v for k, v in fields_to_save.items() if v is not None}

    # Delete existing fields for this document
    supabase.table("ocr_extracted_fields").delete().eq("document_id", doc_id).execute()

    # Insert new fields
    for field_name, field_value in fields_to_save.items():
        supabase.table("ocr_extracted_fields").insert([{
            "document_id": doc_id,
            "field_name": field_name,
            "field_value": str(field_value),
            "confidence": 1.0,  # Manual entry = 100% confidence
        }]).execute()

    return {"success": True, "message": f"Document {job_id} saved"}


@app.patch("/api/v1/documents/{job_id}/fields")
async def save_document_fields(
    job_id: str,
    request: DocumentSaveRequest,
    customer_id: str = Depends(get_current_customer),
):
    """Save document extracted fields without changing status."""
    supabase = SupabaseClientFactory.get_client(customer_id)

    # Check document exists
    result = supabase.table("ocr_documents").select("id").eq("job_id", job_id).execute()
    if not result.data:
        raise HTTPException(status_code=404, detail="Job not found")

    doc_id = result.data[0]["id"]

    # Save extracted fields (no status change)
    fields_to_save = {
        "container_number": request.container_number,
        "chassis_number": request.chassis_number,
        "terminal": request.terminal,
        "seal_number": request.seal_number,
        "vessel_voyage": request.vessel_voyage,
        "driver_name": request.driver_name,
        "gate_in": request.gate_in,
        "gate_out": request.gate_out,
        "notes": request.notes,
        "invoice_number": request.invoice_number,
        "amount": request.amount,
        "company": request.company,
        "receipt_number": request.receipt_number,
        "reference_number": request.reference_number,
        "rate": request.rate,
        "fuel_type": request.fuel_type,
        "location": request.location,
        "weight": request.weight,
        "load_number": request.load_number,
        "pickup_location": request.pickup_location,
        "delivery_location": request.delivery_location,
        "appointment_date": request.appointment_date,
        "appointment_time": request.appointment_time,
        "yard_location": request.yard_location,
        "time": request.time,
        "date": request.date,
        "scac": request.scac,
        "steamship_line": request.steamship_line,
        "license_plate": request.license_plate,
        "transaction_type": request.transaction_type,
        "container_size": request.container_size,
        "booking_number": request.booking_number,
    }

    for raw_name, raw_value in (request.custom_fields or {}).items():
        slug = re.sub(r"[^a-z0-9_]", "", str(raw_name).strip().lower().replace(" ", "_"))[:40]
        if slug and raw_value not in (None, ""):
            fields_to_save.setdefault(slug, str(raw_value))

    # Remove None values
    fields_to_save = {k: v for k, v in fields_to_save.items() if v is not None}

    # Delete existing fields for this document
    supabase.table("ocr_extracted_fields").delete().eq("document_id", doc_id).execute()

    # Insert new fields
    for field_name, field_value in fields_to_save.items():
        supabase.table("ocr_extracted_fields").insert([{
            "document_id": doc_id,
            "field_name": field_name,
            "field_value": str(field_value),
            "confidence": 1.0,
        }]).execute()

    return {"success": True, "message": f"Fields for {job_id} saved"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=9000)
