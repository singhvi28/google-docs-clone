# CollabDocs — Real-Time Collaborative Editor

A full-stack, real-time collaborative document editor inspired by Google Docs. Built with **React + Tiptap + Yjs** on the frontend and **FastAPI + PostgreSQL + Redis** on the backend, with optional **WebTransport (QUIC/HTTP3)** for ultra-low-latency editing alongside a classic **WebSocket** fallback.

Dark Theme
Python
TypeScript
License

---

## 📊 Stress Testing (Horizontal Scale)

Validated with **two backend containers** behind **NGINX** (REST/WebSocket on `:8080`), sharing one Redis + Postgres. See [`stress/README.md`](stress/README.md) for how to reproduce.

| Test | Setup | Result |
|------|--------|--------|
| **Cross-instance reflector** | Client A → `backend1:8000`, Client B → `backend2:8001`, same doc via Redis Pub/Sub | **30/30** round-trips, **0 misses** — avg **4.4 ms**, p95 **5.0 ms** |
| **Locust load** | **40** concurrent WebSocket editors through NGINX LB, 20s | **4,819** requests, **0 failures**, ~**245 req/s** |
| **Viewer SSE — Multi-Doc (400 viewers)** | `10 docs × 40 viewers`, `200 sync/s + 400 awareness/s` (`baseline` vs `ViewerHub @ 1000 ms`) | Redis conns **410 → 9**, Redis CPU **22.6% → 2.9%**, loop lag p95 **22.0 → 2.0 ms**, SSE **6,550 → 400 frames/s**, completeness **81.4% → 100.0%** |
| **Viewer SSE — Hot Doc (300 viewers)** | `1 doc × 300 viewers`, `40 sync/s + 40 awareness/s` (`baseline` vs `ViewerHub @ 1000 ms`) | Redis conns **301 → 2** (**150×**), Redis CPU **23.6% → 0.6%** (**39×**), loop lag p95 **20.0 → 1.0 ms**, SSE **9,638 → 300 frames/s**, completeness **79.8% → 100.0%** |

Confirms distributed Pub/Sub fan-out across processes/containers (not in-memory WebSocket registries) and `O(1)` per-worker viewer multiplexing. Reproduce the viewer SSE benchmark locally with `backend/.venv/bin/python stress/bench_viewer_sse.py`; Docker stack: `docker compose -f stress/docker-compose.stress.yml up`.

---

## ✨ Features

- **Real-Time Collaboration** — CRDT-based editing via Yjs with zero conflicts
- **Dual Transport** — Prefers WebTransport (QUIC/HTTP3, UDP :4433) for editors; falls back to WebSocket (TCP :8000) automatically
- **Live Cursors** — See other editors' cursors with names and colors in real-time (sent via QUIC datagrams when available)
- **Rich Text Editing** — Full formatting toolbar (headings, bold, italic, underline, lists, blockquotes, code, highlights, text alignment)
- **Google OAuth** — Secure authentication via Google sign-in
- **Editor Approval Workflow** — Document creators approve/deny edit access requests
- **50-Editor Limit** — Enforced concurrent editor cap with a waiting room UI
- **Read-Only Viewer** — Share a view-only link with SSE-based live updates
- **Dashboard** — 3-tab document management (Created / Edited / Viewed)
- **Auto-Persistence** — CRDT state cached in Redis, flushed to PostgreSQL on disconnect and periodically
- **Dark Mode** — Premium dark theme with glassmorphism, gradient accents, and micro-animations

---



## 🏗️ Architecture

![Backend architecture diagram](ARCHITECTURE.png)



### Detailed Component Breakdown

- **FastAPI + Hypercorn (ASGI, TCP :8000)**: Serves the REST API, WebSocket collaboration endpoint, and SSE viewer stream. Hypercorn's async event loop handles thousands of concurrent connections.
- **aioquic WebTransport Server (UDP :4433)**: A standalone QUIC/HTTP3 server (`app/webtransport_server.py`) that accepts WebTransport sessions for editors. Runs alongside the FastAPI process (both launched by `start.sh`). TLS is mandatory — the start script auto-generates a self-signed certificate if none exists.
- **Dual-Transport Negotiation**: The frontend's `collabTransport.ts` tries WebTransport first; if the browser lacks support or the QUIC handshake fails, it transparently falls back to a classic WebSocket connection. Both transports share the same Redis append-log and Pub/Sub, so editors on different transports see each other's changes.
- **QUIC Channel Multiplexing** (WebTransport only):
  - **Bidirectional streams** (reliable, ordered) — carry Yjs CRDT sync deltas and control messages (approve/deny editor)
  - **Datagrams** (unreliable, unordered) — carry awareness/cursor updates; fire-and-forget avoids head-of-line blocking that TCP/WebSocket would cause
- **Yjs (CRDT)**: Conflict-free Replicated Data Types handle all real-time editing complexity on the client side. The backend is entirely unaware of the document semantics; it blindly relays base64-encoded binary updates between clients.
- **SSE Viewer Stream (`ViewerHub` + Paced Replay)**: Read-only viewers connect via `GET /api/view/{view_key}/stream`. A per-worker multiplexed `ViewerHub` (`app/services/viewer_hub.py`) shares **1 Redis Pub/Sub socket and 1 reader task** across all viewed documents on a worker, drops awareness frames once, coalesces `sync_update` deltas into `1000 ms` `sync_batch` frames, and fans out in $O(1)$ via a bounded ring buffer (`deque(maxlen=16)`) + `asyncio.Event` swap (with `15s` `: keepalive` comments). On the frontend, `viewerReplay.ts` smoothly replays each batch's native Yjs deltas (`maxDurationMs = 850 ms`, `maxStepMs = 180 ms`) with full rich-text fidelity.
- **Redis (State & Coordination)**:
  - **CRDT Append-Log**: An append-only list of binary updates per document, used to reconstruct the merged state for new joiners.
  - **Pub/Sub Channels**: Broadcasts updates across all backend processes/workers (horizontally scalable — no sticky sessions required).
  - **Editor Counters**: Enforces the maximum concurrent editor limit (50) per document.
  - **Approval Queue**: Stores pending editors in temporary hash maps until the document creator approves or denies access.
- **PostgreSQL**: Serves as the ultimate source of truth. The document content is stored in a `BYTEA` column. When the last editor leaves the document, the backend flushes the cached state from Redis into PostgreSQL.

---



## 📁 Project Structure

```
google-docs-clone/
├── backend/
│   ├── app/
│   │   ├── __init__.py
│   │   ├── main.py                  # FastAPI app factory + lifespan
│   │   ├── config.py                # Pydantic settings (env vars)
│   │   ├── database.py              # Async SQLAlchemy engine + sessions
│   │   ├── models.py                # ORM: User, Document, DocumentPermission
│   │   ├── schemas.py               # Pydantic request/response models
│   │   ├── utils.py                 # Key generation, monikers, colors
│   │   ├── webtransport_server.py   # QUIC/WebTransport collab server (aioquic)
│   │   ├── routes/
│   │   │   ├── auth.py              # Google OAuth + JWT
│   │   │   ├── documents.py         # Document CRUD API
│   │   │   ├── collab.py            # WebSocket collaboration (TCP fallback)
│   │   │   └── viewer.py            # SSE read-only viewer
│   │   └── services/
│   │       ├── redis/               # Modular Redis package (connection, crdt, dirty, sessions, pubsub, approval)
│   │       ├── awareness_batcher.py # 25ms cursor batching before Redis Pub/Sub
│   │       └── viewer_hub.py        # Per-worker multiplexed SSE viewer hub (1s batching + ring fan-out)
│   ├── tests/                       # Unit + integration tests
│   ├── start.sh                     # Launches both aioquic + Hypercorn
│   ├── Dockerfile
│   ├── requirements.txt
│   └── .env.example
├── frontend/
│   ├── src/
│   │   ├── main.tsx                 # App entry point
│   │   ├── App.tsx                  # Router + auth provider
│   │   ├── index.css                # Dark theme design system
│   │   ├── pages/
│   │   │   ├── Login.tsx            # Google OAuth login
│   │   │   ├── Dashboard.tsx        # Document management
│   │   │   ├── Editor.tsx           # Collaborative editor
│   │   │   ├── Viewer.tsx           # Read-only SSE viewer
│   │   │   └── AuthCallback.tsx     # OAuth redirect handler
│   │   ├── components/
│   │   │   ├── Toolbar.tsx          # Rich text formatting bar
│   │   │   └── ApprovalPopup.tsx    # Editor approval notification
│   │   ├── hooks/
│   │   │   └── useAuth.tsx          # Auth context + provider
│   │   └── lib/
│   │       ├── api.ts               # REST + WS + WT URL helpers
│   │       ├── collabTransport.ts   # WebTransport/WebSocket negotiation
│   │       └── viewerReplay.ts      # Single-timer paced Yjs replay for SSE viewers
│   ├── index.html
│   ├── package.json
│   └── vite.config.ts
├── docker-compose.yml               # Postgres + Redis + Backend + Frontend
├── ARCHITECTURE.png                 # Backend architecture diagram
├── .env                             # Environment variables (git-ignored)
└── NOTES.md                         # Detailed architecture notes
```

---



## 🚀 Quick Start



### Prerequisites

- **Node.js** ≥ 20
- **Python** ≥ 3.12
- **Docker** + **Docker Compose** (for Redis)
- A **Neon** PostgreSQL database ([neon.tech](https://neon.tech)) — free tier works
- A **Google OAuth** client ID/secret ([console.cloud.google.com](https://console.cloud.google.com))



### 1. Clone & Configure

```bash
git clone <repo-url> google-docs-clone
cd google-docs-clone

# Copy and fill in credentials
cp backend/.env.example .env
```

Edit `.env` with your **Neon connection string** (from the Neon dashboard → Connection Details → use the **pooled** connection string) and Google OAuth credentials:

```env
DATABASE_URL=postgresql://user:password@ep-xyz-pooler.region.aws.neon.tech/neondb?sslmode=require
GOOGLE_CLIENT_ID=...
GOOGLE_CLIENT_SECRET=...
```



### 2. Start Redis

```bash
docker compose up -d redis
```



### 3. Backend Setup

```bash
cd backend
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Option A: Full stack (Hypercorn + WebTransport QUIC server)
bash start.sh

# Option B: Hypercorn only (no QUIC, WebSocket-only editing)
hypercorn app.main:app --bind 0.0.0.0:8000 --reload
```

> **Note:** `start.sh` auto-generates a self-signed TLS certificate for the QUIC server
> if one doesn't exist at `certs/cert.pem`. Browsers require HTTPS for WebTransport.



### 4. Frontend Setup

```bash
cd frontend
npm install
npm run dev
```



### 5. Open the App

Navigate to **[http://localhost:5173](http://localhost:5173)** — you'll see the login page.

---



## 🧪 Running Tests



### Backend Tests

```bash
cd backend
pip install -r requirements-dev.txt   # pytest, httpx, etc.
pytest -v
```

Tests cover:

- **Unit**: auth utilities, Redis service, key generation, collaboration logic
- **Integration**: document CRUD routes, health endpoint, viewer SSE

---



## 🔧 Environment Variables



### Backend


| Variable               | Description                              | Default                                                             |
| ---------------------- | ---------------------------------------- | ------------------------------------------------------------------- |
| `DATABASE_URL`         | Neon PostgreSQL connection string (use pooler URL with `sslmode=require`) | *(required)* |
| `REDIS_URL`            | Redis connection string                  | `redis://localhost:6379/0`                                          |
| `GOOGLE_CLIENT_ID`     | Google OAuth client ID                   | *(required)*                                                        |
| `GOOGLE_CLIENT_SECRET` | Google OAuth client secret               | *(required)*                                                        |
| `JWT_SECRET`           | Secret key for signing JWT tokens        | *(required in prod)*                                                |
| `FRONTEND_URL`         | Frontend origin for CORS                 | `http://localhost:5173`                                             |
| `BACKEND_URL`          | Backend origin for OAuth callbacks       | `http://localhost:8000`                                             |
| `WEBTRANSPORT_PORT`    | UDP port for QUIC/WebTransport server    | `4433`                                                              |
| `TLS_CERTFILE`         | TLS certificate path (required for QUIC) | `certs/cert.pem`                                                    |
| `TLS_KEYFILE`          | TLS private key path (required for QUIC) | `certs/key.pem`                                                     |
| `VIEWER_BATCH_INTERVAL_MS` | Coalescing window for viewer `sync_batch` SSEs | `1000`                                                        |
| `VIEWER_KEEPALIVE_INTERVAL_SECONDS` | Idle `: keepalive` comment cadence on viewer SSEs | `15`                                                 |




### Frontend


| Variable       | Description                                    | Default                    |
| -------------- | ---------------------------------------------- | -------------------------- |
| `VITE_API_URL` | Backend REST API base URL                      | `http://localhost:8000`    |
| `VITE_WS_URL`  | WebSocket base URL (TCP fallback)              | `ws://localhost:8000`      |
| `VITE_WT_URL`  | WebTransport base URL (QUIC); empty to disable | *(empty — WebSocket only)* |


---



## 📡 API Endpoints



### REST API (HTTP, TCP :8000)


| Method   | Path                               | Description                            |
| -------- | ---------------------------------- | -------------------------------------- |
| `GET`    | `/api/health`                      | Health check                           |
| `GET`    | `/api/auth/login`                  | Initiate Google OAuth                  |
| `GET`    | `/api/auth/callback`               | OAuth callback (redirects to frontend) |
| `GET`    | `/api/auth/me`                     | Get current user profile               |
| `POST`   | `/api/documents/`                  | Create new document                    |
| `GET`    | `/api/documents/?tab=created`      | List documents by tab                  |
| `GET`    | `/api/documents/{id}`              | Get document by ID                     |
| `DELETE` | `/api/documents/{id}`              | Delete document (creator only)         |
| `PATCH`  | `/api/documents/{id}/title`        | Rename document                        |
| `GET`    | `/api/documents/by-edit-key/{key}` | Lookup by edit key                     |
| `GET`    | `/api/documents/by-view-key/{key}` | Lookup by view key                     |




### Real-Time Endpoints


| Protocol                | Path                          | Port      | Description                                                               |
| ----------------------- | ----------------------------- | --------- | ------------------------------------------------------------------------- |
| **WebTransport** (QUIC) | `/wt/doc/{edit_key}`          | UDP :4433 | Preferred editor transport — CRDT deltas on streams, cursors on datagrams |
| **WebSocket** (TCP)     | `/ws/doc/{edit_key}`          | TCP :8000 | Fallback editor transport — all messages as JSON frames                   |
| **SSE** (HTTP GET)      | `/api/view/{view_key}/stream` | TCP :8000 | Read-only viewer — initial snapshot + live Pub/Sub deltas                 |


---



## 🛠️ Tech Stack


| Layer              | Technology                                                           |
| ------------------ | -------------------------------------------------------------------- |
| **Frontend**       | React 19, TypeScript, Vite, Tiptap (ProseMirror), Yjs, Lucide Icons  |
| **Backend (TCP)**  | Python 3.12, FastAPI, Hypercorn (ASGI), SQLAlchemy (async), Authlib  |
| **Backend (QUIC)** | aioquic 1.2 — standalone HTTP/3 WebTransport server                  |
| **Database**       | Neon serverless PostgreSQL (documents stored as BYTEA CRDT blobs)     |
| **Cache/Pub-Sub**  | Redis 7 (CRDT append-log, editor counters, pub/sub, approval queues) |
| **Auth**           | Google OAuth 2.0 + JWT                                               |
| **Infra**          | Docker Compose (Redis), Neon (Postgres)                              |


---



## 📄 License

MIT