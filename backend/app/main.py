from __future__ import annotations

import logging
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

logger = logging.getLogger("uvicorn.error")
if not logger.handlers and not logging.getLogger().handlers:
    logging.basicConfig(level=logging.INFO)


from fastapi import BackgroundTasks, Depends, FastAPI, File, Header, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import or_

from backend.app.config import ADMIN_EMAIL, APP_ENVIRONMENT, APP_NAME, APP_VERSION
from backend.app.db.database import SessionLocal, check_database_connection, ensure_schema
from backend.app.models.conversation import ChatMessage, Conversation
from backend.app.models.document import Document, DocumentChunk
from backend.app.models.user import User
from backend.app.services.auth import create_access_token, decode_access_token, hash_password, verify_password
from backend.app.services.document_processor import (
    build_confidence_report,
    classify_document,
    detect_document_type,
    extract_domain_fields,
    extract_financial_fields,
    extract_layout_summary,
    extract_text_from_file,
    get_file_extension,
    validate_extracted_fields,
)
from backend.app.services.classifier import (
    DOCUMENT_CATEGORY_MAP,
    classify_document_result,
    load_classifier_model,
)
from backend.app.services.workflow import (
    add_workflow_rule,
    delete_workflow_rule,
    evaluate_document_workflows,
    get_workflow_logs,
    get_workflow_rules,
    update_workflow_rule,
)
from backend.app.services.knowledge import (
    chunk_text,
    cosine_similarity,
    extract_excerpts,
    extract_highlighted_snippet,
    generate_chat_answer,
    generate_extractive_fallback,
    generate_grounded_answer,
    get_embedding,
    is_conversational_greeting,
    is_embedding_configured,
    is_llm_configured,
    is_summarization_request,
    query_terms,
    rank_chunks_by_relevance,
)

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    try:
        ensure_schema()
        logger.info("Database schema initialized successfully.")
        if SessionLocal is not None:
            with SessionLocal() as session:
                demo_user = session.query(User).filter(User.email == "demo@docubrix.io").first()
                if not demo_user:
                    session.add(
                        User(
                            id=str(uuid.uuid4()),
                            name="DocuBrix Demo User",
                            email="demo@docubrix.io",
                            password_hash=hash_password("Demo1234!"),
                            role="admin",
                        )
                    )
                    session.commit()
                    logger.info("Demo user demo@docubrix.io seeded successfully.")
    except Exception as exc:
        logger.error("Database schema initialization encountered an error: %s", exc)

    try:
        model_artifact = load_classifier_model()
        if model_artifact:
            logger.info(
                "Document Classifier ML model loaded successfully: %s v%s (%d classes)",
                model_artifact.get("model_name"),
                model_artifact.get("model_version"),
                len(model_artifact.get("labels", [])),
            )
        else:
            logger.warning("Document Classifier ML model artifact not found or invalid; heuristic fallback will be active.")
    except Exception as exc:
        logger.error("Classifier model loading encountered an error: %s", exc)

    yield
    # Shutdown (nothing needed)

app = FastAPI(
    title=APP_NAME,
    version=APP_VERSION,
    description="DocuBrix financial document processing service",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)




def serialize_user(user: User) -> dict[str, Any]:
    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "role": user.role,
        "created_at": user.created_at.isoformat() if user.created_at else None,
        "updated_at": user.updated_at.isoformat() if user.updated_at else None,
    }


def get_current_user(authorization: str | None = Header(default=None)) -> User:
    if SessionLocal is None:
        raise HTTPException(status_code=503, detail="Database is not configured.")
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Authentication is required.")

    payload = decode_access_token(authorization.split(" ", 1)[1].strip())
    user_id = payload.get("sub") if payload else None
    if not isinstance(user_id, str):
        raise HTTPException(status_code=401, detail="Invalid or expired session.")

    with SessionLocal() as session:
        user = session.query(User).filter(User.id == user_id).first()
        if user is None:
            raise HTTPException(status_code=401, detail="User account was not found.")
        if payload.get("session_version", 0) != user.session_version:
            raise HTTPException(status_code=401, detail="This session is no longer valid.")
        session.expunge(user)
        return user


def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Administrator access is required.")
    return user


def document_query(session: Any, user: User) -> Any:
    query = session.query(Document)
    if user.role != "admin":
        query = query.filter(Document.owner_id == user.id)
    return query


def serialize_document(document: Document) -> dict[str, Any]:
    extracted_json = document.extracted_json or {}
    review_json = document.review_json or {}
    category = extracted_json.get("category") or DOCUMENT_CATEGORY_MAP.get(document.document_type, "General")
    return {
        "document_id": document.id,
        "filename": document.filename,
        "document_type": document.document_type,
        "category": category,
        "classification": {
            "method": document.classification_method,
            "model": document.classification_model,
            "confidence": document.classification_confidence,
            "classified_at": document.classified_at.isoformat() if document.classified_at else None,
            "category": category,
        },
        "status": document.status,
        "file_type": document.file_type,
        "upload_time": document.upload_time.isoformat() if document.upload_time else None,
        "confidence": document.confidence_scores or {},
        "validation": extracted_json.get("validation", {}),
        "extracted_fields": extracted_json.get("extracted_fields", {}),
        "review_json": review_json,
        "workflow": extracted_json.get("workflow", {}),
        "raw_text": document.raw_text,
    }


def serialize_chat_message(msg: ChatMessage) -> dict[str, Any]:
    return {
        "id": msg.id,
        "conversation_id": msg.conversation_id,
        "role": msg.role,
        "content": msg.content,
        "sources": msg.sources or [],
        "created_at": msg.created_at.isoformat() if msg.created_at else None,
    }


def serialize_conversation(conv: Conversation, include_messages: bool = False) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": conv.id,
        "owner_id": conv.owner_id,
        "title": conv.title,
        "document_id": conv.document_id,
        "created_at": conv.created_at.isoformat() if conv.created_at else None,
        "updated_at": conv.updated_at.isoformat() if conv.updated_at else None,
    }
    if include_messages:
        data["messages"] = [serialize_chat_message(m) for m in (conv.messages or [])]
    return data


@app.post("/auth/register")
def register(payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "").strip()
    email = str(payload.get("email") or "").strip().lower()
    password = str(payload.get("password") or "")
    if len(name) < 2 or len(name) > 160:
        raise HTTPException(status_code=400, detail="Name must contain between 2 and 160 characters.")
    if "@" not in email or len(email) > 320:
        raise HTTPException(status_code=400, detail="A valid email address is required.")
    if len(password) < 8:
        raise HTTPException(status_code=400, detail="Password must contain at least 8 characters.")
    if SessionLocal is None:
        raise HTTPException(status_code=503, detail="Database is not configured.")

    with SessionLocal() as session:
        if session.query(User).filter(User.email == email).first() is not None:
            raise HTTPException(status_code=409, detail="An account with this email already exists.")
        is_first_user = session.query(User).filter(User.email != "demo@docubrix.io").count() == 0
        assigned_role = "admin" if (ADMIN_EMAIL and email == ADMIN_EMAIL) or (not ADMIN_EMAIL and is_first_user) else "user"
        user = User(
            id=str(uuid.uuid4()),
            name=name,
            email=email,
            password_hash=hash_password(password),
            role=assigned_role,
        )
        session.add(user)
        session.commit()
        session.refresh(user)
        response_user = serialize_user(user)
        token = create_access_token(user.id, user.role, user.session_version)
    return {"access_token": token, "token_type": "bearer", "user": response_user}


@app.post("/auth/claim-admin")
def claim_admin(user: User = Depends(get_current_user)) -> dict[str, Any]:
    with SessionLocal() as session:
        real_admins = session.query(User).filter(User.role == "admin", User.email != "demo@docubrix.io").count()
        if real_admins > 0 and user.role != "admin":
            raise HTTPException(status_code=403, detail="An administrator account already exists.")
        db_user = session.query(User).filter(User.id == user.id).first()
        if not db_user:
            raise HTTPException(status_code=404, detail="User not found.")
        db_user.role = "admin"
        session.commit()
        token = create_access_token(db_user.id, db_user.role, db_user.session_version)
        return {"status": "promoted", "user": serialize_user(db_user), "access_token": token}


@app.post("/auth/login")
def login(payload: dict[str, Any]) -> dict[str, Any]:
    email = str(payload.get("email") or "").strip().lower()
    password = str(payload.get("password") or "")
    if SessionLocal is None:
        raise HTTPException(status_code=503, detail="Database is not configured.")

    with SessionLocal() as session:
        user = session.query(User).filter(User.email == email).first()
        if user is None or not verify_password(password, user.password_hash):
            raise HTTPException(status_code=401, detail="Invalid email or password.")
        response_user = serialize_user(user)
        token = create_access_token(user.id, user.role, user.session_version)
    return {"access_token": token, "token_type": "bearer", "user": response_user}


@app.get("/auth/me")
def current_user(user: User = Depends(get_current_user)) -> dict[str, Any]:
    return {"user": serialize_user(user)}


@app.post("/auth/logout")
def logout(user: User = Depends(get_current_user)) -> dict[str, str]:
    with SessionLocal() as session:
        stored_user = session.query(User).filter(User.id == user.id).first()
        if stored_user is not None:
            stored_user.session_version += 1
            session.commit()
    return {"status": "signed_out"}


@app.patch("/auth/me")
def update_current_user(payload: dict[str, Any], user: User = Depends(get_current_user)) -> dict[str, Any]:
    name = str(payload.get("name") or "").strip()
    if len(name) < 2 or len(name) > 160:
        raise HTTPException(status_code=400, detail="Name must contain between 2 and 160 characters.")
    if SessionLocal is None:
        raise HTTPException(status_code=503, detail="Database is not configured.")
    with SessionLocal() as session:
        stored_user = session.query(User).filter(User.id == user.id).first()
        if stored_user is None:
            raise HTTPException(status_code=404, detail="User account was not found.")
        stored_user.name = name
        session.commit()
        session.refresh(stored_user)
        return {"user": serialize_user(stored_user)}


@app.get("/health")
def health() -> dict[str, Any]:
    db_state = check_database_connection()
    return {
        "status": "ok",
        "service": APP_NAME,
        "version": APP_VERSION,
        "environment": APP_ENVIRONMENT,
        "database": db_state,
    }


@app.get("/admin/overview")
def admin_overview(user: User = Depends(require_admin)) -> dict[str, Any]:
    with SessionLocal() as session:
        documents = session.query(Document).all()
        user_count = session.query(User).count()
    confidence_values = [
        float((document.confidence_scores or {}).get("overall"))
        for document in documents
        if isinstance((document.confidence_scores or {}).get("overall"), (int, float))
    ]
    return {
        "user_count": user_count,
        "document_count": len(documents),
        "processed_count": sum(document.status in {"processed", "reviewed"} for document in documents),
        "failed_count": sum(document.status == "failed" for document in documents),
        "average_confidence": round(sum(confidence_values) / len(confidence_values), 4) if confidence_values else None,
    }


@app.get("/documents")
def list_documents(user: User = Depends(get_current_user)) -> dict[str, Any]:
    with SessionLocal() as session:
        documents = document_query(session, user).order_by(Document.upload_time.desc()).all()

    serialized = [serialize_document(document) for document in documents]

    return {"documents": serialized, "count": len(serialized)}


@app.get("/documents/summary")
def document_summary(user: User = Depends(get_current_user)) -> dict[str, Any]:
    documents_payload = list_documents(user).get("documents", [])

    total_documents = len(documents_payload)
    successful_documents = sum(1 for item in documents_payload if item.get("status") in {"processed", "reviewed"})
    needs_review = sum(
        1
        for item in documents_payload
        if (item.get("validation") or {}).get("is_valid") is False
        or bool((item.get("review_json") or {}).get("manual_corrections"))
    )

    confidence_values = []
    for item in documents_payload:
        value = (item.get("confidence") or {}).get("overall")
        if isinstance(value, (int, float)):
            confidence_values.append(float(value))

    average_confidence = round(sum(confidence_values) / len(confidence_values), 4) if confidence_values else None

    type_counts: dict[str, int] = {}
    for item in documents_payload:
        doc_type = item.get("document_type") or "unknown"
        type_counts[doc_type] = type_counts.get(doc_type, 0) + 1

    status_counts: dict[str, int] = {}
    for item in documents_payload:
        status = item.get("status") or "unknown"
        status_counts[status] = status_counts.get(status, 0) + 1

    return {
        "total_documents": total_documents,
        "successful_documents": successful_documents,
        "documents_needing_review": needs_review,
        "average_confidence": average_confidence,
        "document_type_distribution": type_counts,
        "status_distribution": status_counts,
        "recent_documents": documents_payload[:5],
    }


@app.get("/documents/search")
def search_documents(
    q: str = Query(min_length=1),
    document_type: str | None = None,
    status: str | None = None,
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    terms = query_terms(q)
    if not terms:
        return {
            "documents": [],
            "count": 0,
            "query": q,
            "filters": {"document_type": document_type, "status": status},
        }

    with SessionLocal() as session:
        chunk_filter = [DocumentChunk.content.ilike(f"%{term}%") for term in terms]
        chunk_query = session.query(DocumentChunk).filter(or_(*chunk_filter))
        if user.role != "admin":
            chunk_query = chunk_query.filter(DocumentChunk.owner_id == user.id)
        matching_chunks = chunk_query.all()
        matching_chunk_doc_ids = {chunk.document_id for chunk in matching_chunks}

        query = document_query(session, user)
        conditions = []
        for term in terms:
            pattern = f"%{term}%"
            conditions.append(
                or_(
                    Document.filename.ilike(pattern),
                    Document.raw_text.ilike(pattern),
                    Document.document_type.ilike(pattern),
                    Document.status.ilike(pattern),
                )
            )

        if matching_chunk_doc_ids:
            query = query.filter(or_(or_(*conditions), Document.id.in_(matching_chunk_doc_ids)))
        else:
            query = query.filter(or_(*conditions))

        if document_type and document_type != "all":
            query = query.filter(Document.document_type == document_type)
        if status and status != "all":
            query = query.filter(Document.status == status)

        documents = query.order_by(Document.upload_time.desc()).all()
        serialized = []
        for document in documents:
            doc_dict = serialize_document(document)
            excerpts = extract_excerpts(document.raw_text or "", terms, max_excerpts=3)
            doc_dict["excerpts"] = excerpts
            doc_dict["matching_chunk_indices"] = [
                chunk.chunk_index for chunk in matching_chunks if chunk.document_id == document.id
            ]
            serialized.append(doc_dict)

    return {
        "documents": serialized,
        "count": len(serialized),
        "query": q,
        "filters": {"document_type": document_type, "status": status},
    }


@app.get("/documents/search/status")
def search_status(user: User = Depends(get_current_user)) -> dict[str, Any]:
    return {
        "keyword_search": {
            "available": True,
            "fields": ["filename", "raw_text", "document_type", "status", "chunk_content"],
            "features": ["multi_term", "excerpts", "type_filter", "status_filter", "chunk_matching"],
        },
        "semantic_search": {
            "available": is_embedding_configured(),
            "provider": f"google-gemini ({os.getenv('EMBEDDING_MODEL', 'gemini-embedding-2')})" if is_embedding_configured() else None,
            "reason": None if is_embedding_configured() else "Dense embedding provider is not configured. Configure GEMINI_API_KEY to enable vector similarity search.",
        },
        "llm_qa": {
            "available": is_llm_configured(),
            "model": os.getenv("GEMINI_MODEL", "gemini-3.8-flash") if is_llm_configured() else None,
            "reason": None if is_llm_configured() else "GEMINI_API_KEY is not configured.",
        },
    }


@app.get("/documents/search/semantic")
def semantic_search_documents(
    q: str = Query(min_length=1),
    top_k: int = Query(default=5, ge=1, le=20),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    if not is_embedding_configured():
        raise HTTPException(
            status_code=503,
            detail="Semantic search is unavailable until an embedding provider is configured.",
        )
    try:
        query_emb = get_embedding(q)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Failed to generate query embedding: {exc}") from exc

    with SessionLocal() as session:
        chunk_query = session.query(DocumentChunk).filter(DocumentChunk.embedding.isnot(None))
        if user.role != "admin":
            chunk_query = chunk_query.filter(DocumentChunk.owner_id == user.id)
        candidate_chunks = chunk_query.all()
        if not candidate_chunks:
            return {"documents": [], "count": 0, "query": q, "method": "semantic"}

        scored_chunks: list[tuple[Any, float]] = []
        for chunk in candidate_chunks:
            sim = cosine_similarity(query_emb, chunk.embedding)
            if sim > 0.0:
                scored_chunks.append((chunk, sim))

        scored_chunks.sort(key=lambda item: item[1], reverse=True)
        top_chunks = scored_chunks[:top_k]

        seen_doc_ids: set[str] = set()
        results = []
        for chunk, sim in top_chunks:
            if chunk.document_id in seen_doc_ids:
                continue
            seen_doc_ids.add(chunk.document_id)
            doc = session.query(Document).filter(Document.id == chunk.document_id).first()
            if doc:
                serialized = serialize_document(doc)
                serialized["similarity"] = round(sim, 4)
                serialized["matched_chunk_index"] = chunk.chunk_index
                serialized["excerpts"] = [extract_highlighted_snippet(chunk.content, query_terms(q), max_len=160)]
                results.append(serialized)

    return {"documents": results, "count": len(results), "query": q, "method": "semantic"}


@app.get("/documents/{document_id}/chunks")
def get_document_chunks(document_id: str, user: User = Depends(get_current_user)) -> dict[str, Any]:
    with SessionLocal() as session:
        document = document_query(session, user).filter(Document.id == document_id).first()
        if document is None:
            raise HTTPException(status_code=404, detail="Document not found.")
        chunks = (
            session.query(DocumentChunk)
            .filter(
                DocumentChunk.document_id == document_id,
                DocumentChunk.owner_id == user.id if user.role != "admin" else True,
            )
            .order_by(DocumentChunk.chunk_index.asc())
            .all()
        )
        return {
            "document_id": document.id,
            "filename": document.filename,
            "chunk_count": len(chunks),
            "chunks": [
                {
                    "id": chunk.id,
                    "chunk_index": chunk.chunk_index,
                    "content": chunk.content,
                    "created_at": chunk.created_at.isoformat() if chunk.created_at else None,
                }
                for chunk in chunks
            ],
        }


@app.get("/documents/{document_id}")
def get_document(document_id: str, user: User = Depends(get_current_user)) -> dict[str, Any]:
    with SessionLocal() as session:
        document = document_query(session, user).filter(Document.id == document_id).first()
    if document is None:
        raise HTTPException(status_code=404, detail="Document not found.")

    extracted_json = document.extracted_json or {}
    review_json = document.review_json or {}
    final_values = dict(extracted_json.get("extracted_fields", {}))
    final_values.update(review_json.get("manual_corrections", {}))

    return {
        "document_id": document.id,
        "filename": document.filename,
        "document_type": document.document_type,
        "status": document.status,
        "file_type": document.file_type,
        "upload_time": document.upload_time.isoformat() if document.upload_time else None,
        "classification": {
            "method": document.classification_method,
            "model": document.classification_model,
            "confidence": document.classification_confidence,
            "classified_at": document.classified_at.isoformat() if document.classified_at else None,
        },
        "extracted_fields": extracted_json.get("extracted_fields", {}),
        "validation": extracted_json.get("validation", {}),
        "confidence": document.confidence_scores,
        "manual_corrections": review_json.get("manual_corrections", {}),
        "corrected_values": review_json.get("corrected_values", {}),
        "final_values": final_values,
        "raw_text": document.raw_text,
    }


def generate_document_embeddings_bg(document_id: str, owner_id: str) -> None:
    if not is_embedding_configured() or SessionLocal is None:
        return
    try:
        with SessionLocal() as session:
            chunks = (
                session.query(DocumentChunk)
                .filter(
                    DocumentChunk.document_id == document_id,
                    DocumentChunk.owner_id == owner_id,
                )
                .order_by(DocumentChunk.chunk_index.asc())
                .all()
            )
            if not chunks:
                return

            updated = False
            for chunk in chunks[:50]:
                if chunk.embedding is not None:
                    continue
                try:
                    emb = get_embedding(chunk.content)
                    if emb:
                        chunk.embedding = emb
                        updated = True
                except Exception as exc:
                    logger.warning(
                        "[Embedding Background] Failed to generate embedding for doc %s chunk %s: %s",
                        document_id,
                        chunk.chunk_index,
                        exc,
                    )
            if updated:
                session.commit()
    except Exception as exc:
        logger.error(
            "[Embedding Background] Unexpected error in background embedding for doc %s: %s",
            document_id,
            exc,
        )


def _process_uploaded_file(
    background_tasks: BackgroundTasks,
    file: UploadFile,
    user: User,
) -> dict[str, Any]:
    """Extract, classify, validate, persist, and schedule embeddings for one uploaded file."""
    if not file.filename:
        raise HTTPException(status_code=400, detail="A file is required for document processing.")

    filename = file.filename.strip()
    allowed_extensions = {"pdf", "png", "jpg", "jpeg", "tif", "tiff", "bmp", "txt"}
    extension = get_file_extension(filename)
    if extension not in allowed_extensions:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type '.{extension}'. Supported types: {', '.join(sorted(allowed_extensions))}.",
        )

    file_bytes = file.file.read()
    if not file_bytes:
        raise HTTPException(status_code=400, detail="The uploaded file is empty.")

    try:
        raw_text = extract_text_from_file(filename, file_bytes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    cleaned_text = "\n".join(part.strip() for part in raw_text.splitlines() if part.strip())
    if not cleaned_text:
        raise HTTPException(status_code=422, detail="No readable text was found in the document.")

    classification = classify_document_result(cleaned_text)
    document_type = classification.document_type
    category = classification.category
    extracted_fields = extract_domain_fields(cleaned_text, document_type)
    validation = validate_extracted_fields(document_type, extracted_fields)
    confidence = build_confidence_report(document_type, extracted_fields, validation)
    layout_summary = extract_layout_summary(cleaned_text)

    # Workflow Automation Evaluation
    workflow_eval = evaluate_document_workflows({
        "filename": filename,
        "owner_id": user.id,
        "document_type": document_type,
        "category": category,
        "confidence": confidence,
        "validation": validation,
        "extracted_fields": extracted_fields,
        "status": "processed",
    })
    initial_status = workflow_eval.get("final_status", "processed")

    record = {
        "filename": filename,
        "status": initial_status,
        "file_type": extension,
        "document_type": document_type,
        "category": category,
        "classification": classification.as_dict(),
        "layout_summary": layout_summary,
        "raw_text": cleaned_text,
        "extracted_fields": extracted_fields,
        "validation": validation,
        "confidence": confidence,
        "workflow": workflow_eval,
    }

    try:
        with SessionLocal() as session:
            # --- Upsert by filename: reuse existing record for this owner+filename ---
            existing = (
                document_query(session, user)
                .filter(Document.filename == filename)
                .order_by(Document.upload_time.desc())
                .first()
            )

            if existing:
                # Update the existing record in-place
                existing.status = initial_status
                existing.file_type = extension
                existing.document_type = document_type
                existing.classification_method = classification.method
                existing.classification_model = (
                    f"{classification.model_name}:{classification.model_version}"
                    if classification.model_version and classification.model_name
                    else classification.model_name
                )
                existing.classification_confidence = classification.confidence
                existing.classified_at = (
                    datetime.fromisoformat(classification.classified_at)
                    if classification.classified_at
                    else None
                )
                existing.raw_text = cleaned_text
                existing.extracted_json = {
                    "document_type": document_type,
                    "category": category,
                    "classification": classification.as_dict(),
                    "source": "ocr",
                    "layout_summary": layout_summary,
                    "extracted_fields": extracted_fields,
                    "validation": validation,
                    "workflow": workflow_eval,
                    "summary": f"{classification.category} document ({document_type.replace('_', ' ').title()}) processed with {confidence['overall'] * 100:.1f}% confidence.",
                }
                existing.confidence_scores = confidence
                existing.upload_time = datetime.utcnow()
                session.commit()
                document = existing
                document_id = document.id

                # Clean up previous chunks before re-chunking
                session.query(DocumentChunk).filter(DocumentChunk.document_id == document_id).delete()
                session.commit()
            else:
                document = Document(
                    owner_id=user.id,
                    filename=filename,
                    status=initial_status,
                    file_type=extension,
                    document_type=document_type,
                    classification_method=classification.method,
                    classification_model=f"{classification.model_name}:{classification.model_version}" if classification.model_version and classification.model_name else classification.model_name,
                    classification_confidence=classification.confidence,
                    classified_at=datetime.fromisoformat(classification.classified_at) if classification.classified_at else None,
                    raw_text=cleaned_text,
                    extracted_json={
                        "document_type": document_type,
                        "category": category,
                        "classification": classification.as_dict(),
                        "source": "ocr",
                        "layout_summary": layout_summary,
                        "extracted_fields": extracted_fields,
                        "validation": validation,
                        "workflow": workflow_eval,
                        "summary": f"{classification.category} document ({document_type.replace('_', ' ').title()}) processed with {confidence['overall'] * 100:.1f}% confidence.",
                    },
                    confidence_scores=confidence,
                    review_json={
                        "manual_corrections": {},
                        "corrected_values": {},
                    },
                )
                session.add(document)
                session.flush()
                document_id = document.id

            chunks_text = chunk_text(cleaned_text)
            for index, content in enumerate(chunks_text):
                session.add(
                    DocumentChunk(
                        owner_id=user.id,
                        document_id=document_id,
                        chunk_index=index,
                        content=content,
                        embedding=None,
                    )
                )
            session.commit()
            record["document_id"] = document_id
    except Exception as exc:
        raise HTTPException(status_code=500, detail="The processed document could not be persisted.") from exc

    if is_embedding_configured():
        background_tasks.add_task(generate_document_embeddings_bg, document_id, user.id)

    return record


@app.post("/documents/upload")
def upload_document(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    return _process_uploaded_file(background_tasks, file, user)


@app.post("/documents/upload/bulk")
def upload_documents_bulk(
    background_tasks: BackgroundTasks,
    files: list[UploadFile] = File(...),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Process multiple uploaded documents in a batch without aborting on individual failures."""
    if not files:
        raise HTTPException(status_code=400, detail="At least one file is required for bulk document processing.")

    results: list[dict[str, Any]] = []
    succeeded = 0
    failed = 0

    for file in files:
        fname = (file.filename or "unnamed").strip() or "unnamed"
        try:
            record = _process_uploaded_file(background_tasks, file, user)
            results.append({
                "filename": fname,
                "status": "success",
                "document": record,
                "error": None,
            })
            succeeded += 1
        except HTTPException as exc:
            results.append({
                "filename": fname,
                "status": "failed",
                "document": None,
                "error": str(exc.detail),
            })
            failed += 1
        except Exception:
            results.append({
                "filename": fname,
                "status": "failed",
                "document": None,
                "error": "Unexpected error during document processing.",
            })
            failed += 1

    return {
        "total": len(files),
        "succeeded": succeeded,
        "failed": failed,
        "results": results,
    }


@app.post("/documents/{document_id}/ask")
def ask_document(document_id: str, payload: dict[str, Any], user: User = Depends(get_current_user)) -> dict[str, Any]:
    question = str(payload.get("question") or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="A question is required.")
    with SessionLocal() as session:
        document = document_query(session, user).filter(Document.id == document_id).first()
        if document is None:
            raise HTTPException(status_code=404, detail="Document not found.")

        chunks = (
            session.query(DocumentChunk)
            .filter(
                DocumentChunk.document_id == document_id,
                DocumentChunk.owner_id == user.id if user.role != "admin" else True,
            )
            .order_by(DocumentChunk.chunk_index.asc())
            .all()
        )
        sources = rank_chunks_by_relevance(question, chunks, filename=document.filename, top_k=5)

    if not is_llm_configured():
        if sources:
            best_chunk = sources[0]["content"]
            sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", best_chunk) if s.strip()]
            summary_ans = " ".join(sentences[:3]) if sentences else best_chunk[:300]
            answer = f"{summary_ans}\n\n*(Extracted directly from document content. Note: GEMINI_API_KEY is not configured on the backend for AI generation.)*"
            return {"answer": answer, "sources": sources}
        raise HTTPException(
            status_code=503,
            detail="Grounded Q&A is unavailable because GEMINI_API_KEY is not configured.",
        )

    try:
        answer = generate_grounded_answer(question, sources)
    except RuntimeError as exc:
        if sources:
            best_chunk = sources[0]["content"]
            sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", best_chunk) if s.strip()]
            summary_ans = " ".join(sentences[:3]) if sentences else best_chunk[:300]
            answer = f"{summary_ans}\n\n*(Extracted directly from document content. Note: LLM service reported: {str(exc)})*"
            return {"answer": answer, "sources": sources}
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    return {"answer": answer, "sources": sources}


@app.get("/documents/{document_id}/similar")
def similar_documents(document_id: str, user: User = Depends(get_current_user)) -> dict[str, Any]:
    with SessionLocal() as session:
        document = document_query(session, user).filter(Document.id == document_id).first()
        if document is None:
            raise HTTPException(status_code=404, detail="Document not found.")

        if not is_embedding_configured():
            raise HTTPException(
                status_code=503,
                detail="Similar-document search is unavailable until an embedding provider is configured.",
            )

        target_chunks = (
            session.query(DocumentChunk)
            .filter(
                DocumentChunk.document_id == document_id,
                DocumentChunk.embedding.isnot(None),
            )
            .all()
        )
        if not target_chunks:
            return {"document_id": document_id, "similar_documents": [], "count": 0}

        target_vec = [
            sum(c.embedding[i] for c in target_chunks) / len(target_chunks)
            for i in range(len(target_chunks[0].embedding))
        ]

        other_chunks_query = session.query(DocumentChunk).filter(
            DocumentChunk.document_id != document_id,
            DocumentChunk.embedding.isnot(None),
        )
        if user.role != "admin":
            other_chunks_query = other_chunks_query.filter(DocumentChunk.owner_id == user.id)
        other_chunks = other_chunks_query.all()

        doc_similarities: dict[str, float] = {}
        for chunk in other_chunks:
            sim = cosine_similarity(target_vec, chunk.embedding)
            if chunk.document_id not in doc_similarities or sim > doc_similarities[chunk.document_id]:
                doc_similarities[chunk.document_id] = sim

        sorted_docs = sorted(doc_similarities.items(), key=lambda x: x[1], reverse=True)[:5]
        results = []
        for other_id, sim in sorted_docs:
            other_doc = session.query(Document).filter(Document.id == other_id).first()
            if other_doc:
                serialized = serialize_document(other_doc)
                serialized["similarity"] = round(sim, 4)
                results.append(serialized)

    return {"document_id": document_id, "similar_documents": results, "count": len(results)}


@app.post("/documents/{document_id}/review")
def submit_review(document_id: str, payload: dict[str, Any], user: User = Depends(get_current_user)) -> dict[str, Any]:
    manual_corrections = payload.get("manual_corrections") or {}
    if not isinstance(manual_corrections, dict) or not manual_corrections:
        raise HTTPException(status_code=400, detail="manual_corrections must be a non-empty object.")

    with SessionLocal() as session:
        document = document_query(session, user).filter(Document.id == document_id).first()
        if document is None:
            raise HTTPException(status_code=404, detail="Document not found.")

        extracted_json = document.extracted_json or {}
        auto_extracted = dict(extracted_json.get("extracted_fields", {}))
        manual_record = dict(document.review_json.get("manual_corrections", {})) if document.review_json else {}
        manual_record.update(manual_corrections)

        corrected_values = {}
        for key, value in manual_corrections.items():
            if key in auto_extracted:
                corrected_values[key] = value

        document.review_json = {
            "manual_corrections": manual_record,
            "corrected_values": corrected_values,
            "extracted_values": auto_extracted,
        }
        document.status = "reviewed"
        session.commit()

    return {
        "document_id": document_id,
        "status": "reviewed",
        "manual_corrections": manual_record,
        "extracted_values": auto_extracted,
        "corrected_values": corrected_values,
    }


@app.delete("/documents/{document_id}")
def delete_document(document_id: str, user: User = Depends(get_current_user)) -> dict[str, str]:
    with SessionLocal() as session:
        document = document_query(session, user).filter(Document.id == document_id).first()
        if document is None:
            raise HTTPException(status_code=404, detail="Document not found.")
        session.query(DocumentChunk).filter(DocumentChunk.document_id == document.id).delete(synchronize_session=False)
        session.delete(document)
        session.commit()
    return {"document_id": document_id, "status": "deleted"}


# ============================================================================
# Workflow Automation & Rule Engine Endpoints
# ============================================================================


@app.get("/workflows/rules")
def list_workflow_rules(user: User = Depends(get_current_user)) -> dict[str, Any]:
    return {"rules": get_workflow_rules()}


@app.post("/workflows/rules")
def create_workflow_rule(payload: dict[str, Any], user: User = Depends(require_admin)) -> dict[str, Any]:
    name = str(payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Rule name is required.")
    rule = add_workflow_rule(payload)
    return {"rule": rule}


@app.patch("/workflows/rules/{rule_id}")
def modify_workflow_rule(rule_id: str, payload: dict[str, Any], user: User = Depends(require_admin)) -> dict[str, Any]:
    rule = update_workflow_rule(rule_id, payload)
    if not rule:
        raise HTTPException(status_code=404, detail="Workflow rule not found.")
    return {"rule": rule}


@app.delete("/workflows/rules/{rule_id}")
def remove_workflow_rule(rule_id: str, user: User = Depends(require_admin)) -> dict[str, Any]:
    success = delete_workflow_rule(rule_id)
    if not success:
        raise HTTPException(status_code=404, detail="Workflow rule not found.")
    return {"status": "deleted", "id": rule_id}


@app.get("/workflows/logs")
def list_workflow_logs(limit: int = Query(default=50, ge=1, le=200), user: User = Depends(get_current_user)) -> dict[str, Any]:
    logs = []
    if SessionLocal is not None:
        with SessionLocal() as session:
            docs = (
                document_query(session, user)
                .order_by(Document.upload_time.desc())
                .limit(limit)
                .all()
            )
            for doc in docs:
                extracted = doc.extracted_json or {}
                wf = extracted.get("workflow") or {}
                if wf:
                    triggered_raw = wf.get("triggered_rules", [])
                    triggered_names = [
                        r.get("rule_name", "") if isinstance(r, dict) else str(r)
                        for r in triggered_raw
                    ]
                    logs.append({
                        "id": wf.get("log_id") or f"log-{doc.id[:8]}",
                        "document_id": doc.id,
                        "owner_id": doc.owner_id,
                        "filename": doc.filename,
                        "document_type": doc.document_type,
                        "category": extracted.get("category") or DOCUMENT_CATEGORY_MAP.get(doc.document_type, "General"),
                        "confidence": (doc.confidence_scores or {}).get("overall", 0.0),
                        "triggered_rules_count": len(triggered_names),
                        "triggered_rules": triggered_names,
                        "resulting_status": doc.status,
                        "tags": wf.get("applied_tags", []),
                        "alerts": wf.get("alerts", []),
                        "timestamp": doc.upload_time.isoformat() if doc.upload_time else datetime.utcnow().isoformat(),
                    })
    if not logs:
        logs = get_workflow_logs(limit=limit, owner_id=user.id if user.role != "admin" else None)
    return {"logs": logs}


@app.post("/workflows/evaluate/{document_id}")
def evaluate_document_workflow(document_id: str, user: User = Depends(get_current_user)) -> dict[str, Any]:
    with SessionLocal() as session:
        document = document_query(session, user).filter(Document.id == document_id).first()
        if document is None:
            raise HTTPException(status_code=404, detail="Document not found.")

        extracted_json = document.extracted_json or {}
        workflow_eval = evaluate_document_workflows({
            "document_id": document.id,
            "owner_id": document.owner_id,
            "filename": document.filename,
            "document_type": document.document_type,
            "category": extracted_json.get("category") or DOCUMENT_CATEGORY_MAP.get(document.document_type, "General"),
            "confidence": document.confidence_scores or {},
            "validation": extracted_json.get("validation", {}),
            "extracted_fields": extracted_json.get("extracted_fields", {}),
            "status": document.status,
        })

        new_status = workflow_eval.get("final_status", document.status)
        document.status = new_status
        extracted_json["workflow"] = workflow_eval
        document.extracted_json = extracted_json
        session.commit()

        return {
            "document_id": document.id,
            "new_status": new_status,
            "workflow": workflow_eval,
        }


@app.get("/workflows/queue")
def get_workflow_queue(user: User = Depends(get_current_user)) -> dict[str, Any]:
    review_statuses = {"needs_review", "pending_approval", "in_compliance_review", "failed", "fallback_unmatched"}
    with SessionLocal() as session:
        query = document_query(session, user).filter(Document.status.in_(review_statuses))
        documents = query.order_by(Document.upload_time.desc()).all()
        return {
            "queue": [serialize_document(doc) for doc in documents],
            "count": len(documents),
        }


@app.post("/workflows/queue/{document_id}/action")
def execute_queue_action(document_id: str, payload: dict[str, Any], user: User = Depends(get_current_user)) -> dict[str, Any]:
    action = str(payload.get("action") or "").strip().lower()
    note = str(payload.get("note") or "").strip()

    valid_actions = {"approve", "reject", "flag", "reprocess"}
    if action not in valid_actions:
        raise HTTPException(status_code=400, detail=f"Invalid action. Expected one of: {', '.join(valid_actions)}")

    with SessionLocal() as session:
        document = document_query(session, user).filter(Document.id == document_id).first()
        if document is None:
            raise HTTPException(status_code=404, detail="Document not found.")

        # Restricted documents (high-value spend, compliance reviews, PHI) strictly require admin approval
        restricted_statuses = {"pending_approval", "in_compliance_review", "secure_archived"}
        extracted_data = document.extracted_json or {}
        workflow_tags = set(extracted_data.get("workflow", {}).get("applied_tags", []))
        restricted_tags = {"high_value_spend", "phi_confidential", "legal_audit"}
        is_restricted = document.status in restricted_statuses or bool(workflow_tags & restricted_tags)

        if action in ("approve", "reject") and is_restricted and user.role != "admin":
            raise HTTPException(
                status_code=403,
                detail="Administrator access is required to approve or reject restricted documents in the review queue.",
            )
            raise HTTPException(status_code=404, detail="Document not found.")

        status_mapping = {
            "approve": "approved",
            "reject": "rejected",
            "flag": "flagged",
            "reprocess": "processed",
        }
        new_status = status_mapping[action]
        document.status = new_status

        review_json = dict(document.review_json or {})
        history = list(review_json.get("action_history", []))
        history.append({
            "action": action,
            "status": new_status,
            "performed_by": user.email,
            "note": note,
            "timestamp": datetime.utcnow().isoformat(),
        })
        review_json["action_history"] = history
        document.review_json = review_json

        session.commit()

        return {
            "document_id": document.id,
            "status": new_status,
            "action": action,
            "note": note,
            "performed_by": user.email,
        }


# ============================================================================
# Phase 5: DocuBrix AI Assistant / Multi-Turn Document Chatbot Endpoints
# ============================================================================


@app.post("/conversations")
def create_conversation(payload: dict[str, Any] | None = None, user: User = Depends(get_current_user)) -> dict[str, Any]:
    payload = payload or {}
    title = str(payload.get("title") or "").strip()
    document_id = payload.get("document_id")

    with SessionLocal() as session:
        if document_id:
            doc = document_query(session, user).filter(Document.id == document_id).first()
            if doc is None:
                raise HTTPException(status_code=404, detail="Scoped document not found or unauthorized.")
            if not title:
                title = f"Chat: {doc.filename}"

        if not title:
            title = "New Conversation"

        conv = Conversation(
            owner_id=user.id,
            title=title[:255],
            document_id=document_id,
        )
        session.add(conv)
        session.commit()
        session.refresh(conv)
        return serialize_conversation(conv)


@app.get("/conversations")
def list_conversations(user: User = Depends(get_current_user)) -> dict[str, Any]:
    with SessionLocal() as session:
        query = session.query(Conversation)
        if user.role != "admin":
            query = query.filter(Conversation.owner_id == user.id)
        convs = query.order_by(Conversation.updated_at.desc()).all()
        return {
            "conversations": [serialize_conversation(c) for c in convs],
            "count": len(convs),
        }


@app.get("/conversations/{conversation_id}")
def get_conversation(conversation_id: str, user: User = Depends(get_current_user)) -> dict[str, Any]:
    with SessionLocal() as session:
        query = session.query(Conversation).filter(Conversation.id == conversation_id)
        if user.role != "admin":
            query = query.filter(Conversation.owner_id == user.id)
        conv = query.first()
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found.")
        return serialize_conversation(conv, include_messages=True)


@app.patch("/conversations/{conversation_id}")
def update_conversation(conversation_id: str, payload: dict[str, Any], user: User = Depends(get_current_user)) -> dict[str, Any]:
    new_title = str(payload.get("title") or "").strip()
    if not new_title:
        raise HTTPException(status_code=400, detail="Title must not be empty.")

    with SessionLocal() as session:
        query = session.query(Conversation).filter(Conversation.id == conversation_id)
        if user.role != "admin":
            query = query.filter(Conversation.owner_id == user.id)
        conv = query.first()
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found.")
        conv.title = new_title[:255]
        conv.updated_at = datetime.utcnow()
        session.commit()
        session.refresh(conv)
        return serialize_conversation(conv)


@app.delete("/conversations/{conversation_id}")
def delete_conversation(conversation_id: str, user: User = Depends(get_current_user)) -> dict[str, Any]:
    with SessionLocal() as session:
        query = session.query(Conversation).filter(Conversation.id == conversation_id)
        if user.role != "admin":
            query = query.filter(Conversation.owner_id == user.id)
        conv = query.first()
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found.")
        session.query(ChatMessage).filter(ChatMessage.conversation_id == conv.id).delete(synchronize_session=False)
        session.delete(conv)
        session.commit()
        return {"status": "deleted", "id": conversation_id}


@app.post("/conversations/{conversation_id}/messages")
def send_chat_message(conversation_id: str, payload: dict[str, Any], user: User = Depends(get_current_user)) -> dict[str, Any]:
    content = str(payload.get("content") or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="Message content must not be empty.")

    if not is_llm_configured():
        logger.error(
            "[Gemini Diagnostic] [missing_api_key] POST /conversations/%s/messages rejected: GEMINI_API_KEY is not configured.",
            conversation_id,
        )
        raise HTTPException(
            status_code=503,
            detail="DocuBrix AI Assistant is unavailable because GEMINI_API_KEY is not configured.",
        )

    with SessionLocal() as session:
        query = session.query(Conversation).filter(Conversation.id == conversation_id)
        if user.role != "admin":
            query = query.filter(Conversation.owner_id == user.id)
        conv = query.first()
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found.")

        # Save user message
        user_msg = ChatMessage(
            conversation_id=conv.id,
            role="user",
            content=content,
        )
        session.add(user_msg)
        session.flush()

        # Instant response for casual greetings & conversational pleasantries
        if is_conversational_greeting(content):
            greeting_answer = (
                "Hello! How can I help you today with your documents? "
                "You can ask me to summarize an uploaded document, explain specific clauses or details, "
                "verify invoice amounts, or search across your library."
            )
            assistant_msg = ChatMessage(
                conversation_id=conv.id,
                role="assistant",
                content=greeting_answer,
                sources=[],
            )
            session.add(assistant_msg)
            conv.updated_at = datetime.utcnow()
            session.commit()
            session.refresh(assistant_msg)
            session.refresh(user_msg)
            session.refresh(conv)
            return {
                "conversation_id": conv.id,
                "user_message": serialize_chat_message(user_msg),
                "assistant_message": serialize_chat_message(assistant_msg),
                "sources": [],
                "conversation": serialize_conversation(conv),
            }

        # Multi-turn context: fetch previous messages in this conversation (window of last 6)
        past_messages = (
            session.query(ChatMessage)
            .filter(ChatMessage.conversation_id == conv.id, ChatMessage.id != user_msg.id)
            .order_by(ChatMessage.created_at.asc())
            .all()
        )
        history_window = past_messages[-6:]
        chat_history = [{"role": m.role, "content": m.content} for m in history_window]

        # Cross-document RAG retrieval: STRICT server-side owner_id scoping!
        chunk_query = session.query(DocumentChunk).filter(DocumentChunk.owner_id == user.id)
        if conv.document_id:
            chunk_query = chunk_query.filter(DocumentChunk.document_id == conv.document_id)
        candidate_chunks = chunk_query.all()

        # Map document_id -> filename for verified citations
        user_docs = session.query(Document.id, Document.filename).filter(Document.owner_id == user.id).all()
        filename_map = {str(d.id): d.filename for d in user_docs}

        # If user asks for document summary/overview:
        if is_summarization_request(content):
            target_doc_id = conv.document_id
            if not target_doc_id:
                latest_doc = (
                    session.query(Document)
                    .filter(Document.owner_id == user.id)
                    .order_by(Document.upload_time.desc())
                    .first()
                )
                if latest_doc:
                    target_doc_id = latest_doc.id

            if target_doc_id:
                ordered_chunks = (
                    session.query(DocumentChunk)
                    .filter(DocumentChunk.document_id == target_doc_id)
                    .order_by(DocumentChunk.chunk_index.asc())
                    .limit(8)
                    .all()
                )
                sources = [
                    {
                        "document_id": getattr(c, "document_id", None),
                        "filename": filename_map.get(str(getattr(c, "document_id", "")), "Document"),
                        "chunk_index": getattr(c, "chunk_index", 0),
                        "content": getattr(c, "content", ""),
                        "relevance_score": 1.0,
                        "retrieval_method": "summary_anchor",
                    }
                    for c in ordered_chunks
                ]
            else:
                sources = []
        else:
            # Rank relevant chunks across the user's documents
            sources = rank_chunks_by_relevance(content, candidate_chunks, filename_map=filename_map, top_k=5)

        # Generate grounded, comprehensive response with Gemini or intelligent fallback
        try:
            answer = generate_chat_answer(content, sources, chat_history=chat_history)
        except RuntimeError as exc:
            logger.warning(
                "[Gemini Diagnostic] Assistant generation failed for conversation %s: %s. Using grounded extractive fallback.",
                conv.id,
                exc,
            )
            answer = generate_extractive_fallback(content, sources)

        # Save assistant message with retrieved sources
        assistant_msg = ChatMessage(
            conversation_id=conv.id,
            role="assistant",
            content=answer,
            sources=sources,
        )
        session.add(assistant_msg)

        # Update conversation timestamp & auto-title if first turn
        conv.updated_at = datetime.utcnow()
        if conv.title in ("New Conversation", "New Chat") and len(past_messages) == 0:
            clean_title = content.replace("\n", " ").strip()
            conv.title = (clean_title[:38] + "...") if len(clean_title) > 40 else clean_title

        session.commit()
        session.refresh(assistant_msg)
        session.refresh(user_msg)
        session.refresh(conv)

        return {
            "conversation_id": conv.id,
            "user_message": serialize_chat_message(user_msg),
            "assistant_message": serialize_chat_message(assistant_msg),
            "sources": sources,
            "conversation": serialize_conversation(conv),
        }


