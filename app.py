import io
import json
import os
import uuid
from collections import defaultdict
from typing import Dict, List

import httpx
import uvicorn
from docx import Document as DocxDocument
from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import HTMLResponse
from openai import AsyncOpenAI
from pydantic import BaseModel
from pypdf import PdfReader
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

load_dotenv()

APP_HOST = os.getenv("APP_HOST", "0.0.0.0")
APP_PORT = int(os.getenv("APP_PORT", "8000"))

RAG_MODE = os.getenv("RAG_MODE", "n8n").lower()  # "n8n" or "direct"
AUTO_FALLBACK = os.getenv("AUTO_FALLBACK", "true").lower() == "true"

N8N_CHAT_WEBHOOK_URL = os.getenv("N8N_CHAT_WEBHOOK_URL", "").strip()
N8N_UPLOAD_WEBHOOK_URL = os.getenv("N8N_UPLOAD_WEBHOOK_URL", "").strip()
N8N_TIMEOUT = float(os.getenv("N8N_TIMEOUT", "120"))

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_CHAT_MODEL = os.getenv("OPENAI_CHAT_MODEL", "gpt-4o-mini")
OPENAI_EMBEDDING_MODEL = os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")

QDRANT_URL = os.getenv("QDRANT_URL", "http://localhost:6333").strip()
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY", "").strip() or None
QDRANT_COLLECTION = os.getenv("QDRANT_COLLECTION", "documents_pdf").strip()

CHUNK_SIZE = int(os.getenv("CHUNK_SIZE", "800"))
CHUNK_OVERLAP = int(os.getenv("CHUNK_OVERLAP", "150"))
TOP_K = int(os.getenv("TOP_K", "8"))

app = FastAPI(title="Advanced RAG Chatbot", version="1.0.0")

# In-memory conversation history for direct fallback mode
chat_histories: Dict[str, List[Dict[str, str]]] = defaultdict(list)


class ChatRequest(BaseModel):
    question: str
    session_id: str = "default-session"


def get_openai_client() -> AsyncOpenAI:
    if not OPENAI_API_KEY:
        raise HTTPException(
            status_code=500,
            detail="OPENAI_API_KEY is missing in .env for direct RAG mode.",
        )
    return AsyncOpenAI(api_key=OPENAI_API_KEY)


def get_qdrant_client() -> QdrantClient:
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
        end = start + chunk_size
        chunks.append(text[start:end])
        start += step
    return chunks


async def embed_texts(openai_client: AsyncOpenAI, texts: List[str]) -> List[List[float]]:
    response = await openai_client.embeddings.create(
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


async def direct_ingest_files(files: List[UploadFile]) -> dict:
    openai_client = get_openai_client()
    qdrant = get_qdrant_client()
    ensure_qdrant_collection(qdrant)

    total_chunks = 0
    processed_files = []

    for upload in files:
        raw = await upload.read()
        text = extract_text_from_bytes(upload.filename or "file.txt", raw)
        chunks = split_text_chunks(text)
        if not chunks:
            continue

        embeddings = await embed_texts(openai_client, chunks)
        points = []
        for idx, (chunk, emb) in enumerate(zip(chunks, embeddings)):
            points.append(
                PointStruct(
                    id=str(uuid.uuid4()),
                    vector=emb,
                    payload={
                        "content": chunk,
                        "metadata": {
                            "source": upload.filename,
                            "chunk_index": idx,
                        },
                    },
                )
            )
        qdrant.upsert(collection_name=QDRANT_COLLECTION, points=points)
        total_chunks += len(points)
        processed_files.append(upload.filename)

    return {
        "status": "success",
        "mode": "direct",
        "files_indexed": processed_files,
        "total_chunks": total_chunks,
    }


async def direct_rag_answer(question: str, session_id: str) -> dict:
    openai_client = get_openai_client()
    qdrant = get_qdrant_client()

    # Step 1: Multi-Query Expansion (Advanced RAG)
    expansion_resp = await openai_client.chat.completions.create(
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
    query_vectors = await embed_texts(openai_client, queries[:4])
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

    # Step 3: Grounded Synthesis with Conversation History
    history = chat_histories[session_id][-8:]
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
    messages.extend(history)
    messages.append({"role": "user", "content": question})

    completion = await openai_client.chat.completions.create(
        model=OPENAI_CHAT_MODEL,
        temperature=0.2,
        messages=messages,
    )
    answer = completion.choices[0].message.content

    chat_histories[session_id].append({"role": "user", "content": question})
    chat_histories[session_id].append({"role": "assistant", "content": answer})

    return {
        "answer": answer,
        "session_id": session_id,
        "mode": "direct",
        "expanded_queries": queries,
        "sources": list({d["source"] for d in ranked_docs}),
    }


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "rag_mode": RAG_MODE,
        "collection": QDRANT_COLLECTION,
    }


@app.post("/api/upload")
async def upload_documents(files: List[UploadFile] = File(...)):
    if not files:
        raise HTTPException(status_code=400, detail="Please upload at least one file.")

    if RAG_MODE == "n8n" and N8N_UPLOAD_WEBHOOK_URL:
        try:
            multipart_files = []
            for f in files:
                content = await f.read()
                await f.seek(0)
                multipart_files.append(
                    ("data", (f.filename, content, f.content_type or "application/octet-stream"))
                )

            async with httpx.AsyncClient(timeout=N8N_TIMEOUT) as client:
                resp = await client.post(N8N_UPLOAD_WEBHOOK_URL, files=multipart_files)
                resp.raise_for_status()
                data = resp.json()
                data["mode"] = "n8n"
                return data
        except Exception as exc:
            if not AUTO_FALLBACK:
                raise HTTPException(status_code=502, detail=f"n8n upload failed: {exc}")

    return await direct_ingest_files(files)


@app.post("/api/chat")
async def chat(req: ChatRequest):
    question = req.question.strip()
    if not question:
        raise HTTPException(status_code=400, detail="Question cannot be empty.")

    if RAG_MODE == "n8n" and N8N_CHAT_WEBHOOK_URL:
        try:
            async with httpx.AsyncClient(timeout=N8N_TIMEOUT) as client:
                resp = await client.post(
                    N8N_CHAT_WEBHOOK_URL,
                    json={"question": question, "session_id": req.session_id},
                )
                resp.raise_for_status()
                data = resp.json()
                if isinstance(data, list) and data:
                    data = data[0]
                return {
                    "answer": data.get("answer") or data.get("output") or str(data),
                    "session_id": req.session_id,
                    "mode": "n8n",
                    "expanded_queries": data.get("expanded_queries"),
                }
        except Exception as exc:
            if not AUTO_FALLBACK:
                raise HTTPException(status_code=502, detail=f"n8n chat failed: {exc}")

    return await direct_rag_answer(question, req.session_id)


@app.get("/", response_class=HTMLResponse)
async def home():
    return """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Advanced RAG Chatbot</title>
  <style>
    * { box-sizing: border-box; font-family: system-ui, -apple-system, sans-serif; }
    body { margin: 0; background: #0f172a; color: #e2e8f0; display: flex; justify-content: center; min-height: 100vh; padding: 20px; }
    .container { width: 100%; max-width: 900px; display: flex; flex-direction: column; gap: 16px; }
    .card { background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 16px; }
    h1 { margin: 0 0 6px; font-size: 1.4rem; color: #38bdf8; }
    .sub { font-size: 0.9rem; color: #94a3b8; margin: 0; }
    .upload-row { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; margin-top: 10px; }
    input[type="file"] { background: #0f172a; color: #cbd5e1; padding: 8px; border-radius: 8px; border: 1px solid #334155; flex: 1; }
    button { background: #0284c7; color: white; border: none; padding: 10px 16px; border-radius: 8px; cursor: pointer; font-weight: 600; }
    button:hover { background: #0369a1; }
    button:disabled { opacity: 0.6; cursor: not-allowed; }
    .chat-box { height: 420px; overflow-y: auto; display: flex; flex-direction: column; gap: 12px; padding: 12px; background: #0f172a; border-radius: 8px; border: 1px solid #334155; }
    .msg { padding: 10px 14px; border-radius: 10px; max-width: 85%; white-space: pre-wrap; line-height: 1.5; }
    .user { align-self: flex-end; background: #0369a1; color: #fff; }
    .bot { align-self: flex-start; background: #1e293b; border: 1px solid #334155; }
    .meta { font-size: 0.75rem; color: #94a3b8; margin-top: 6px; }
    .input-row { display: flex; gap: 10px; margin-top: 12px; }
    input[type="text"] { flex: 1; padding: 12px; border-radius: 8px; border: 1px solid #334155; background: #0f172a; color: #f8fafc; font-size: 1rem; }
    .status { font-size: 0.85rem; margin-top: 8px; color: #38bdf8; }
  </style>
</head>
<body>
  <div class="container">
    <div class="card">
      <h1>Advanced RAG Chatbot</h1>
      <p class="sub">Ask questions across your ingested Google Drive PDFs &amp; upload additional documents anytime.</p>
      <div class="upload-row">
        <input id="fileInput" type="file" multiple accept=".pdf,.txt,.md,.docx" />
        <button id="uploadBtn" onclick="uploadFiles()">Upload &amp; Index</button>
      </div>
      <div id="uploadStatus" class="status"></div>
    </div>

    <div class="card">
      <div id="chatBox" class="chat-box">
        <div class="msg bot">Assalam-o-Alaikum! Ask any question about your documents, or upload new files above.</div>
      </div>
      <div class="input-row">
        <input id="questionInput" type="text" placeholder="Type your question here..." onkeydown="if(event.key==='Enter') sendQuestion()" />
        <button id="sendBtn" onclick="sendQuestion()">Send</button>
      </div>
    </div>
  </div>

  <script>
    const sessionId = "sess-" + Math.random().toString(36).slice(2, 10);

    function appendMessage(text, cls, meta = "") {
      const box = document.getElementById("chatBox");
      const div = document.createElement("div");
      div.className = "msg " + cls;
      div.textContent = text;
      if (meta) {
        const m = document.createElement("div");
        m.className = "meta";
        m.textContent = meta;
        div.appendChild(m);
      }
      box.appendChild(div);
      box.scrollTop = box.scrollHeight;
    }

    async function uploadFiles() {
      const input = document.getElementById("fileInput");
      const status = document.getElementById("uploadStatus");
      const btn = document.getElementById("uploadBtn");
      if (!input.files.length) {
        status.textContent = "Please select one or more files first.";
        return;
      }
      const formData = new FormData();
      for (const f of input.files) formData.append("files", f);

      btn.disabled = true;
      status.textContent = "Uploading and indexing documents...";
      try {
        const res = await fetch("/api/upload", { method: "POST", body: formData });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || "Upload failed");
        status.textContent = `Indexed successfully (${data.mode || "ok"}).`;
        input.value = "";
      } catch (err) {
        status.textContent = "Error: " + err.message;
      } finally {
        btn.disabled = false;
      }
    }

    async function sendQuestion() {
      const input = document.getElementById("questionInput");
      const btn = document.getElementById("sendBtn");
      const q = input.value.trim();
      if (!q) return;

      appendMessage(q, "user");
      input.value = "";
      btn.disabled = true;

      try {
        const res = await fetch("/api/chat", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ question: q, session_id: sessionId })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || "Chat request failed");
        const metaParts = [];
        if (data.mode) metaParts.push("Mode: " + data.mode);
        if (data.sources && data.sources.length) metaParts.push("Sources: " + data.sources.join(", "));
        appendMessage(data.answer, "bot", metaParts.join(" | "));
      } catch (err) {
        appendMessage("Error: " + err.message, "bot");
      } finally {
        btn.disabled = false;
      }
    }
  </script>
</body>
</html>"""


if __name__ == "__main__":
    uvicorn.run("main:app", host=APP_HOST, port=APP_PORT, reload=True)
