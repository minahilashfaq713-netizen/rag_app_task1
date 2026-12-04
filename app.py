import io
import json
import os
import uuid
from typing import Dict, List

import httpx
import streamlit as st
from docx import Document as DocxDocument
from dotenv import load_dotenv
from openai import OpenAI
from pypdf import PdfReader
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

load_dotenv()

st.set_page_config(
    page_title="Advanced RAG Chatbot",
    page_icon="🤖",
    layout="wide",
)


def get_cfg(key: str, default: str = "") -> str:
    """Read config from Streamlit Secrets first (Cloud), then .env / env vars (Local)."""
    try:
        if key in st.secrets:
            return str(st.secrets[key]).strip()
    except Exception:
        pass
    return os.getenv(key, default).strip()


RAG_MODE = get_cfg("RAG_MODE", "n8n").lower()  # "n8n" or "direct"
AUTO_FALLBACK = get_cfg("AUTO_FALLBACK", "true").lower() == "true"

N8N_CHAT_WEBHOOK_URL = get_cfg("N8N_CHAT_WEBHOOK_URL", "")
N8N_UPLOAD_WEBHOOK_URL = get_cfg("N8N_UPLOAD_WEBHOOK_URL", "")
N8N_TIMEOUT = float(get_cfg("N8N_TIMEOUT", "120"))

OPENAI_API_KEY = get_cfg("OPENAI_API_KEY", "")
OPENAI_CHAT_MODEL = get_cfg("OPENAI_CHAT_MODEL", "gpt-4o-mini")
OPENAI_EMBEDDING_MODEL = get_cfg("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")

QDRANT_URL = get_cfg("QDRANT_URL", "")
QDRANT_API_KEY = get_cfg("QDRANT_API_KEY", "") or None
QDRANT_COLLECTION = get_cfg("QDRANT_COLLECTION", "documents_pdf")

CHUNK_SIZE = int(get_cfg("CHUNK_SIZE", "800"))
CHUNK_OVERLAP = int(get_cfg("CHUNK_OVERLAP", "150"))
TOP_K = int(get_cfg("TOP_K", "8"))


def get_openai_client() -> OpenAI:
    if not OPENAI_API_KEY:
        raise ValueError("OPENAI_API_KEY missing hai. Streamlit Secrets ya .env mein add karein.")
    return OpenAI(api_key=OPENAI_API_KEY)


def get_qdrant_client() -> QdrantClient:
    if not QDRANT_URL:
        raise ValueError("QDRANT_URL missing hai. Streamlit Secrets ya .env mein add karein.")
    return QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)


def ensure_qdrant_collection(client: QdrantClient, vector_size: int = 1536) -> None:
    collections = [c.name for c in client.get_collections().collections]
    if QDRANT_COLLECTION not in collections:
        client.create_collection(
            collection_name=QDRANT_COLLECTION,
            vectors_config=VectorParams(size=vector_size, distance=Distance.COSINE),
        )


def extract_text_from_bytes(filename: str, content: bytes) -> str:
    lower = filename.lower()
    if lower.endswith(".pdf"):
        reader = PdfReader(io.BytesIO(content))
        pages = [page.extract_text() or "" for page in reader.pages]
        return "\n\n".join(pages).strip()
    if lower.endswith(".docx"):
        doc = DocxDocument(io.BytesIO(content))
        return "\n".join(p.text for p in doc.paragraphs if p.text.strip()).strip()
    return content.decode("utf-8", errors="ignore").strip()


def split_text_chunks(text: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> List[str]:
    text = " ".join(text.split())
    if not text:
        return []
    chunks = []
    start = 0
    step = max(chunk_size - overlap, 100)
    while start < len(text):
        chunks.append(text[start : start + chunk_size])
        start += step
    return chunks


def embed_texts(openai_client: OpenAI, texts: List[str]) -> List[List[float]]:
    response = openai_client.embeddings.create(
        model=OPENAI_EMBEDDING_MODEL,
        input=texts,
    )
    return [item.embedding for item in response.data]


def search_qdrant(qdrant: QdrantClient, vector: List[float], limit: int) -> List[dict]:
    if hasattr(qdrant, "query_points"):
        res = qdrant.query_points(
            collection_name=QDRANT_COLLECTION,
            query=vector,
            limit=limit,
            with_payload=True,
        )
        hits = res.points
    else:
        hits = qdrant.search(
            collection_name=QDRANT_COLLECTION,
            query_vector=vector,
            limit=limit,
            with_payload=True,
        )

    results = []
    for hit in hits:
        payload = hit.payload or {}
        content = (
            payload.get("content")
            or payload.get("pageContent")
            or payload.get("text")
            or ""
        )
        metadata = payload.get("metadata") or {}
        source = (
            metadata.get("source")
            or metadata.get("fileName")
            or payload.get("source")
            or "Document"
        )
        if content:
            results.append(
                {
                    "id": str(hit.id),
                    "score": float(getattr(hit, "score", 0.0) or 0.0),
                    "content": content,
                    "source": source,
                }
            )
    return results


def direct_ingest_files(uploaded_files) -> dict:
    openai_client = get_openai_client()
    qdrant = get_qdrant_client()
    ensure_qdrant_collection(qdrant)

    total_chunks = 0
    processed_files = []

    for f in uploaded_files:
        raw = f.getvalue()
        text = extract_text_from_bytes(f.name, raw)
        chunks = split_text_chunks(text)
        if not chunks:
            continue

        embeddings = embed_texts(openai_client, chunks)
        points = [
            PointStruct(
                id=str(uuid.uuid4()),
                vector=emb,
                payload={
                    "content": chunk,
                    "metadata": {"source": f.name, "chunk_index": idx},
                },
            )
            for idx, (chunk, emb) in enumerate(zip(chunks, embeddings))
        ]
        qdrant.upsert(collection_name=QDRANT_COLLECTION, points=points)
        total_chunks += len(points)
        processed_files.append(f.name)

    return {
        "status": "success",
        "mode": "direct",
        "files_indexed": processed_files,
        "total_chunks": total_chunks,
    }


def direct_rag_answer(question: str, history: List[Dict[str, str]]) -> dict:
    openai_client = get_openai_client()
    qdrant = get_qdrant_client()

    # Step 1: Multi-Query Expansion (Advanced RAG)
    expansion_resp = openai_client.chat.completions.create(
        model=OPENAI_CHAT_MODEL,
        temperature=0.1,
        response_format={"type": "json_object"},
        messages=[
            {
                "role": "system",
                "content": (
                    "Generate 3 diverse search queries from the user's question to search a multi-document vector database. "
                    'Return JSON: {"queries": ["q1", "q2", "q3"]}'
                ),
            },
            {"role": "user", "content": question},
        ],
    )
    try:
        queries = json.loads(expansion_resp.choices[0].message.content).get("queries", [])
    except Exception:
        queries = []
    if question not in queries:
        queries.insert(0, question)

    # Step 2: Multi-Query Retrieval & Deduplication
    query_vectors = embed_texts(openai_client, queries[:4])
    merged: Dict[str, dict] = {}
    for vec in query_vectors:
        for hit in search_qdrant(qdrant, vec, limit=TOP_K):
            key = hit["content"][:160]
            if key not in merged or hit["score"] > merged[key]["score"]:
                merged[key] = hit

    ranked_docs = sorted(merged.values(), key=lambda x: x["score"], reverse=True)[:TOP_K]
    context_blocks = [
        f"[Source: {d['source']} | Score: {d['score']:.3f}]\n{d['content']}"
        for d in ranked_docs
    ]
    context_text = "\n\n---\n\n".join(context_blocks) if context_blocks else "No matching context found."

    # Step 3: Grounded Synthesis
    recent_history = [
        {"role": m["role"], "content": m["content"]}
        for m in history[-8:]
        if m["role"] in ("user", "assistant")
    ]
    messages = [
        {
            "role": "system",
            "content": (
                "You are an Advanced RAG Chatbot. Answer strictly using the retrieved document context below. "
                "Synthesize information across multiple documents when relevant, mention source names if available, "
                "and respond in the same language as the user (English, Urdu, or Roman Urdu). "
                "If the answer is not in the documents, state that clearly.\n\n"
                f"Retrieved Context:\n{context_text}"
            ),
        }
    ]
    messages.extend(recent_history)
    messages.append({"role": "user", "content": question})

    completion = openai_client.chat.completions.create(
        model=OPENAI_CHAT_MODEL,
        temperature=0.2,
        messages=messages,
    )
    answer = completion.choices[0].message.content

    return {
        "answer": answer,
        "mode": "direct",
        "expanded_queries": queries,
        "sources": list({d["source"] for d in ranked_docs}),
    }


def upload_documents(uploaded_files) -> dict:
    if RAG_MODE == "n8n" and N8N_UPLOAD_WEBHOOK_URL:
        try:
            multipart_files = [
                ("data", (f.name, f.getvalue(), f.type or "application/octet-stream"))
                for f in uploaded_files
            ]
            with httpx.Client(timeout=N8N_TIMEOUT) as client:
                resp = client.post(N8N_UPLOAD_WEBHOOK_URL, files=multipart_files)
                resp.raise_for_status()
                data = resp.json()
                data["mode"] = "n8n"
                return data
        except Exception as exc:
            if not AUTO_FALLBACK:
                raise RuntimeError(f"n8n upload failed: {exc}")

    return direct_ingest_files(uploaded_files)


def ask_chatbot(question: str, session_id: str, history: List[Dict[str, str]]) -> dict:
    if RAG_MODE == "n8n" and N8N_CHAT_WEBHOOK_URL:
        try:
            with httpx.Client(timeout=N8N_TIMEOUT) as client:
                resp = client.post(
                    N8N_CHAT_WEBHOOK_URL,
                    json={"question": question, "session_id": session_id},
                )
                resp.raise_for_status()
                data = resp.json()
                if isinstance(data, list) and data:
                    data = data[0]
                return {
                    "answer": data.get("answer") or data.get("output") or str(data),
                    "mode": "n8n",
                    "expanded_queries": data.get("expanded_queries"),
                    "sources": [],
                }
        except Exception as exc:
            if not AUTO_FALLBACK:
                raise RuntimeError(f"n8n chat failed: {exc}")

    return direct_rag_answer(question, history)


# ---------------- Session State ----------------
if "session_id" not in st.session_state:
    st.session_state.session_id = f"sess-{uuid.uuid4().hex[:8]}"

if "messages" not in st.session_state:
    st.session_state.messages = [
        {
            "role": "assistant",
            "content": "Assalam-o-Alaikum! Aap apni ingested Google Drive PDFs ya newly uploaded documents ke baare mein koi bhi sawal pooch sakte hain.",
            "meta": "",
        }
    ]

# ---------------- Sidebar: Upload & Status ----------------
with st.sidebar:
    st.header("📄 Document Upload")
    st.caption(f"Collection: `{QDRANT_COLLECTION}` | Mode: `{RAG_MODE}`")

    try:
        qc = get_qdrant_client()
        count_res = qc.count(collection_name=QDRANT_COLLECTION)
        st.success(f"Qdrant Connected ({count_res.count} chunks indexed)")
    except Exception as e:
        st.warning(f"Qdrant status: {e}")

    uploaded_files = st.file_uploader(
        "Multiple PDF / TXT / DOCX / MD files upload karein",
        type=["pdf", "txt", "md", "docx"],
        accept_multiple_files=True,
    )

    if st.button("Upload & Index Documents", use_container_width=True, type="primary"):
        if not uploaded_files:
            st.warning("Pehle kam az kam ek file select karein.")
        else:
            with st.spinner("Files process aur Qdrant mein index ho rahi hain..."):
                try:
                    res = upload_documents(uploaded_files)
                    st.success(
                        f"Indexed! Mode: {res.get('mode', 'ok')} | "
                        f"Chunks: {res.get('total_chunks', 'uploaded via n8n')}"
                    )
                except Exception as err:
                    st.error(f"Upload error: {err}")

    st.divider()
    if st.button("🗑️ Clear Chat History", use_container_width=True):
        st.session_state.messages = [st.session_state.messages[0]]
        st.session_state.session_id = f"sess-{uuid.uuid4().hex[:8]}"
        st.rerun()

# ---------------- Main Chat Area ----------------
st.title("🤖 Advanced RAG Chatbot")
st.caption("Multi-Document Retrieval + Query Expansion + n8n / Direct Qdrant Support")

for msg in st.session_state.messages:
    with st.chat_message(msg["role"]):
        st.markdown(msg["content"])
        if msg.get("meta"):
            st.caption(msg["meta"])

if prompt := st.chat_input("Apna sawal yahan likhein..."):
    st.session_state.messages.append({"role": "user", "content": prompt, "meta": ""})
    with st.chat_message("user"):
        st.markdown(prompt)

    with st.chat_message("assistant"):
        with st.spinner("Documents search ho rahe hain..."):
            try:
                result = ask_chatbot(prompt, st.session_state.session_id, st.session_state.messages[:-1])
                answer = result["answer"]
                meta_parts = [f"Mode: {result.get('mode', 'ok')}"]
                if result.get("sources"):
                    meta_parts.append("Sources: " + ", ".join(result["sources"]))
                meta_text = " | ".join(meta_parts)

                st.markdown(answer)
                st.caption(meta_text)
                st.session_state.messages.append(
                    {"role": "assistant", "content": answer, "meta": meta_text}
                )
            except Exception as err:
                err_msg = f"Error: {err}"
                st.error(err_msg)
                st.session_state.messages.append(
                    {"role": "assistant", "content": err_msg, "meta": ""}
                )
