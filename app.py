import hmac
import os
import re
import time
import uuid

import requests
import streamlit as st

st.set_page_config(page_title="RAG Chatbot", page_icon="🤖", layout="centered")

uploaded_file = st.file_uploader("upload file", type=["pdf", "docx", "txt", "csv"])
if uploaded_file:
    files = {"file": uploaded_file}
else:
    files = None
# ---------- Config (secrets never hard-coded) ----------
def secret(name, default=None):
    try:
        if name in st.secrets:
            return st.secrets[name]
    except Exception:
        pass
    return os.getenv(name, default)


WEBHOOK_URL = secret("N8N_WEBHOOK_URL")
WEBHOOK_API_KEY = secret("N8N_API_KEY")
APP_PASSWORD = secret("APP_PASSWORD")

MAX_LEN = 1000          # max characters per message
RATE_LIMIT = 10         # messages ...
RATE_WINDOW = 60        # ... per 60 seconds per session
MAX_FAILS = 5           # failed logins before lockout
LOCK_SECONDS = 300      # lockout duration
MAX_HISTORY = 50        # messages kept in memory
TIMEOUT = 60            # seconds to wait for n8n

if not (WEBHOOK_URL and WEBHOOK_API_KEY and APP_PASSWORD):
    st.error("App is not configured. Please set N8N_WEBHOOK_URL, N8N_API_KEY and APP_PASSWORD in secrets.")
    st.stop()

if not (WEBHOOK_URL.startswith("https://") or WEBHOOK_URL.startswith("http://localhost")):
    st.error("Webhook URL must use HTTPS.")
    st.stop()


# ---------- Login with brute-force protection ----------
@st.cache_resource
def login_state():
    return {"fails": 0, "locked_until": 0.0}


def login_screen():
    state = login_state()
    now = time.time()
    st.title("🔐RAG Chatbot")
    if state["locked_until"] > now:
        st.error(f"Too many failed attempts. Try again in {int(state['locked_until'] - now)} seconds.")
        st.stop()
    with st.form("login"):
        pw = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Login")
    if submitted:
        if hmac.compare_digest(pw.encode(), str(APP_PASSWORD).encode()):  # constant-time compare
            state["fails"] = 0
            st.session_state.authed = True
            st.session_state.session_id = str(uuid.uuid4())
            st.session_state.messages = []
            st.session_state.sent_times = []
            st.rerun()
        else:
            state["fails"] += 1
            if state["fails"] >= MAX_FAILS:
                state["locked_until"] = time.time() + LOCK_SECONDS
                state["fails"] = 0
            st.error("Wrong password.")
    st.stop()


if not st.session_state.get("authed"):
    login_screen()


# ---------- Helpers ----------
def clean(text: str) -> str:
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)  # strip control chars
    return text.strip()


def rate_limited() -> bool:
    now = time.time()
    times = [t for t in st.session_state.sent_times if now - t < RATE_WINDOW]
    st.session_state.sent_times = times
    if len(times) >= RATE_LIMIT:
        return True
    times.append(now)
    return False


def ask(question: str, uploaded_file=None) -> str:
    try:
        headers = {"X-API-Key": WEBHOOK_API_KEY}
        if uploaded_file is not None:
            data = {"message": question, "session_id": st.session_state.session_id}
            files = {"file": (uploaded_file.name, uploaded_file.getvalue())}
            r = requests.post(WEBHOOK_URL, data=data, files=files, headers=headers, timeout=TIMEOUT)
        else:
            r = requests.post(
                WEBHOOK_URL,
                json={"message": question, "session_id": st.session_state.session_id},
                headers=headers,
                timeout=TIMEOUT,
            )
        )
        if r.status_code == 400:
            return "⚠️ Your message was blocked by the security filter. Please rephrase."
        if r.status_code in (401, 403):
            return "⚠️ Service authentication problem. Please contact the admin."
        r.raise_for_status()
        answer = str(r.json().get("answer", "")).strip()
        return answer or "Sorry, I could not generate an answer."
    except requests.Timeout:
        return "⏳ The request timed out. Please try again."
    except Exception:
        # generic message only - never leak URLs/keys/stack traces to the user
        return "⚠️ Something went wrong. Please try again later."


# ---------- Chat UI ----------
st.title("🤖 Document Assistant")
st.caption("Ask anything about your uploaded documents.")

with st.sidebar:
    if st.button("🧹 Clear chat"):
        st.session_state.messages = []
        st.session_state.session_id = str(uuid.uuid4())  # new session = fresh memory
        st.rerun()
    if st.button("🚪 Logout"):
        st.session_state.clear()
        st.rerun()

for m in st.session_state.messages:
    with st.chat_message(m["role"]):
        st.markdown(m["content"])  # no unsafe_allow_html

prompt = st.chat_input("Type your question...")
if prompt:
    prompt = clean(prompt)
    if not prompt:
        st.stop()
    if len(prompt) > MAX_LEN:
        st.warning(f"Message too long (max {MAX_LEN} characters).")
        st.stop()
    if rate_limited():
        st.warning("You're sending messages too fast. Please wait a moment.")
        st.stop()

    st.session_state.messages.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        st.markdown(prompt)
    with st.chat_message("assistant"):
        with st.spinner("Thinking..."):
            answer = ask(prompt,uploaded_files)
        st.markdown(answer)
    st.session_state.messages.append({"role": "assistant", "content": answer})
    st.session_state.messages = st.session_state.messages[-MAX_HISTORY:]

