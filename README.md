[![Live Demo](https://img.shields.io/badge/Live%20Demo-Render-46E3B7?style=for-the-badge&logo=render&logoColor=black)](<your-render-url>)
[![PR-AUC](https://img.shields.io/badge/PR--AUC-0.8931-blue?style=for-the-badge)]()
[![ONNX p95](https://img.shields.io/badge/ONNX%20p95-0.78ms%20(4.28x)-orange?style=for-the-badge)]()

> **Live Interactive Ops Console:** [https://numaq.onrender.com](https://numaq.onrender.com)  
> *Note: Hosted on Render’s free tier — first load after idle may take ~30–45 seconds to cold-start. Once loaded, click **Launch Fraud Attack** or **Replay Duplicate Webhooks** to see live ONNX scoring, TreeSHAP reasons, and double-entry ledger writes.*

![NumaQ Live Observability & Risk Policy Console](numaq-console.png)
*Live operations and chaos-testing console (Render + Neon Postgres + Upstash Redis + CloudAMQP RabbitMQ) showing calibrated ONNX expected-loss routing, Redis idempotency blocking, and balanced double-entry ledger reconciliation.*


# NumaQ

**Event-driven Indian UPI settlement, reconciliation and quantitative risk engine.**

NumaQ is a full-stack FinTech operations console: a FastAPI control plane, a durable
payment event pipeline, an ACID double-entry ledger, and a calibrated LightGBM/ONNX
fraud model with lazy TreeSHAP attribution. It runs end-to-end on a laptop with zero
external services and automatically upgrades to PostgreSQL, Redis and RabbitMQ when
their connection strings are present.

The React console streams live decisions over WebSocket, exposes the ledger and
dead-letter queue, and provides four chaos scenarios for demos and verification.

---

## Architecture

```mermaid
flowchart LR
    subgraph UI["FinTech Ops Console · React + Vite"]
        Console["React 18 · Tailwind · Recharts · Lucide"]
        WSClient["WebSocket client"]
    end

    subgraph APP["NumaQ · single Python service"]
        API["FastAPI<br/>/api/v1/* + /ws/events"]
        Hub["WebSocket event hub"]
        Sim["Chaos simulator<br/>normal · fraud burst · replay · poison"]
        Worker["PaymentProcessor<br/>validate → score → route"]
    end

    subgraph INFRA["Managed adapters with automatic local fallback"]
        Broker[("RabbitMQ<br/>payments.incoming<br/>DLX → payments.dlq<br/>or asyncio.Queue")]
        Cache[("Redis<br/>SET NX EX idempotency<br/>EWMA feature state<br/>or thread-safe memory")]
        DB[("PostgreSQL<br/>ACID double-entry ledger<br/>or SQLite WAL")]
    end

    subgraph RISK["Quant risk engine"]
        Features["13 strictly causal<br/>EWMA / window features"]
        ONNX["LightGBM → ONNX<br/>+ Platt calibration"]
        SHAP["Lazy TreeSHAP<br/>top-3 reason codes<br/>HELD / BLOCKED only"]
    end

    Console -->|REST| API
    WSClient <-->|JSON events| Hub
    Sim --> API
    API --> Broker
    Broker --> Worker
    Worker --> Cache
    Worker --> Features --> ONNX --> SHAP
    Worker -->|SETTLED only| DB
    Worker -->|HELD / BLOCKED| DB
    Broker -.->|poison / non-retriable| DLQ[("payments.dlq")]
    API --> DB
    Hub --> WSClient
```

### Request path

1. `POST /api/v1/webhooks/payment` claims the `Idempotency-Key` with an atomic
   `SET NX EX` in Redis (or the in-memory TTL store), then publishes to
   `payments.incoming`.
2. The consumer validates the payment, reads the sender's prior state from Redis,
   emits 13 causal features, advances the state, and scores the row with ONNX.
3. The raw probability is Platt-calibrated. Routing is
   `BLOCKED` if `prob ≥ block_prob` **or** `prob × amount ≥ block_expected_loss_inr`,
   `HELD` if `prob ≥ hold_prob`, otherwise `SETTLED`.
4. Only `SETTLED` payments move funds. One `DEBIT` and one `CREDIT` are committed
   atomically with the transaction row; `HELD`/`BLOCKED` rows are recorded without
   touching balances.
5. `HELD`/`BLOCKED` payments lazily initialize `shap.TreeExplainer` and return the
   three largest signed reason codes. Low-risk rows never pay the SHAP cost.
6. Every decision is broadcast on `/ws/events`; malformed events are NACKed into
   `payments.dlq` while the consumer keeps running.

---

## Benchmarks

All values below are copied verbatim from
[`ml/artifacts/model_meta.json`](ml/artifacts/model_meta.json), generated at
`2026-12-16T07:43:03.645482+00:00` from a 100,000-row synthetic UPI dataset.
The test split is the final chronological 15,000 rows.

| Metric | Value |
| --- | ---: |
| PR-AUC (test) | `0.8931499523442257` |
| ROC-AUC (test) | `0.9974759047099473` |
| Brier score — raw LightGBM | `0.0034705661123772954` |
| Brier score — Platt calibrated | `0.0034533749879315538` |
| Expected-loss avoided (test, ₹) | `4421634.523493042` |
| Fraud amount blocked (test, ₹) | `5052485.43` |
| Benford first-digit KL divergence | `0.0016565542139934941` |
| Policy precision | `0.8524590163934426` |
| Policy recall | `0.8` |
| False positives | `27` |
| False-positive rate | `0.00182370820668693` |
| Flagged / fraud in test split | `183 / 195` |
| LightGBM latency p50 | `0.9941` ms |
| LightGBM latency p95 | `3.3580099999999984` ms |
| ONNX latency p50 | `0.14` ms |
| ONNX latency p95 | `0.7845549999999992` ms |
| ONNX p95 speed-up | `4.280146070065198x` |
| ONNX parity max delta | `1.3554433801743482e-07` |

The latency benchmark uses 500 single-row CPU inferences after warm-up. The live
`/api/v1/metrics` endpoint also reports a rolling p50/p95 from real worker traffic.

### Model and data

| Item | Detail |
| --- | --- |
| Dataset | 100,000 payments · 3,000 VPAs · 14 days · 1,400 fraud rows (1.4%) |
| Personas | 1,500 Student · 1,050 Salaried · 450 MSME Merchant |
| Fraud archetypes | 500 card testing · 500 account takeover · 400 structuring |
| Split | Chronological 70/15/15 → 70,000 / 15,000 / 15,000 rows |
| Training | LightGBM binary classifier + Platt scaling on the calibration slice |
| Calibration | `coef=0.8855175040933473`, `intercept=-0.09989301021448747` |
| Export | ONNX opset 15, `float_input`, CPU execution provider |
| Policy | hold `0.45` · block `0.80` · block expected loss `₹20,000` |

The 13 causal features are: `amount`, `log_amount`, `amount_zscore`,
`amount_ratio_user_mean`, `tx_count_15m`, `tx_sum_1h`, `seconds_since_last_tx`,
`is_new_device`, `is_geo_jump`, `hour_sin`, `hour_cos`, `is_night_window`, and
`near_limit_flag`. Feature state is advanced only **after** the current vector is
emitted, so no future transaction can leak into a decision.

---

## Quickstart (Windows PowerShell)

The verified ONNX bundle in `ml/artifacts/` and the production build in
`frontend/dist/` are intentionally tracked, so the minimal path is two commands.

```powershell
python -m pip install -r requirements.txt
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --workers 1
```

Open <http://127.0.0.1:8000>. The SPA is served at `/`, interactive API docs at
`/docs`, and the health probe at `/api/v1/health`.

`--workers 1` is deliberate: the in-memory fallback adapters are per-process. A
single worker keeps idempotency, feature state and the DLQ consistent without any
external services. With managed PostgreSQL + Redis + RabbitMQ attached, the same
service can be scaled horizontally.

### Rebuild the frontend

```powershell
Set-Location frontend
npm install --silent
npm run build
Set-Location ..
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --workers 1
```

For frontend hot reload, run `npm run dev` in `frontend/` (Vite proxies `/api` and
`/ws` to `127.0.0.1:8000`) and run the backend separately.

### Regenerate the model and benchmarks

```powershell
python -m ml.generate_and_train
```

This deterministically generates the 100,000-row dataset, trains and calibrates
LightGBM, exports ONNX, verifies ONNX/LightGBM parity, benchmarks both runtimes,
and rewrites `ml/artifacts/model_meta.json` (the source of the benchmark table
above) plus `fraud_model.onnx` and `lgbm_model.joblib`.

---

## End-to-end verification

```powershell
python scripts/verify_numaq.py
```

The script starts the real FastAPI app with Uvicorn in a background thread on a
free loopback port, uses a throwaway SQLite ledger (`data/verify_numaq.db`), and
asserts:

- health, model load and all three infrastructure modes;
- the production webhook accepts once and rejects a byte-identical replay;
- all four chaos scenarios return the expected accepted/duplicate counts;
- `duplicates_blocked >= 4`;
- every `HELD`/`BLOCKED` transaction has populated TreeSHAP reason codes;
- poison payloads are isolated in `payments.dlq` and the queue can be cleared;
- one `DEBIT` and one `CREDIT` per `SETTLED` payment with equal amounts;
- `SUM(DEBIT) == SUM(CREDIT)` from both the SQL aggregate and the returned rows;
- live policy update and restore.

It prints `VERIFICATION PASSED`, stops the server cleanly, and exits non-zero on
the first failed invariant.

---

## API surface

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/v1/health` | Service, adapter modes, model, queue and WebSocket status |
| `POST` | `/api/v1/webhooks/payment` | Ingest payment; requires `Idempotency-Key` header |
| `GET` | `/api/v1/transactions?limit=50` | Newest transactions with ledger rows and reason codes |
| `GET` | `/api/v1/transactions/{tx_id}` | Full transaction dossier |
| `GET` | `/api/v1/ledger?limit=50` | Journal rows plus live double-entry invariant |
| `GET` | `/api/v1/dlq` | Dead-letter messages and broker statistics |
| `POST` | `/api/v1/dlq/clear` | Purge tracked DLQ records (and the RabbitMQ queue) |
| `POST` | `/api/v1/dlq/retry` | Republish tracked DLQ payloads, then clear |
| `GET` | `/api/v1/metrics` | KPIs, status counts, Benford drift, latency, policy, benchmarks |
| `GET` | `/api/v1/policy` | Active risk policy and portfolio projection |
| `POST` | `/api/v1/policy` | Update hold/block/expected-loss/friction thresholds |
| `POST` | `/api/v1/simulate/{scenario}` | `normal`, `fraud_burst`, `duplicate_replay`, `poison_dlq` |
| `WS` | `/ws/events` | Live `transaction`, `DUPLICATE_BLOCKED`, `dlq`, `policy_updated` events |

### Chaos scenarios

| Scenario | Behaviour |
| --- | --- |
| `normal` | 12 organic UPI payments through the real webhook pipeline |
| `fraud_burst` | 8 attacks: 4 VPA-testing micro-payments, 2 ATO cross-city transfers, 2 near-threshold structuring transfers. Anchored at 07:15 IST yesterday so the demo is deterministic regardless of wall-clock time. |
| `duplicate_replay` | 1 accepted payment + 4 byte-identical replays with the same `Idempotency-Key` |
| `poison_dlq` | 2 malformed payloads (negative amount, missing fields) isolated in `payments.dlq` |

---

## Local fallback vs managed infrastructure

NumaQ probes every connector at startup and degrades automatically. No cloud
account is required.

| Capability | Managed | Automatic fallback |
| --- | --- | --- |
| Ledger | PostgreSQL (`DATABASE_URL`, `sql/init.sql`) | SQLite WAL at `data/numaq.db` |
| Idempotency + features | Redis (`REDIS_URL`), atomic `SET NX EX`, per-VPA lock | Thread-safe TTL store with an `RLock` |
| Event bus | RabbitMQ (`RABBITMQ_URL`), durable queue + `payments.dlx`/`payments.dlq` | `asyncio.Queue` + bounded in-process DLQ |
| Risk model | ONNX Runtime CPU | Same local artifacts; no network |
| UI | Static `frontend/dist` served by FastAPI | Vite dev server with proxy |

Copy [`.env.example`](.env.example) to `.env` to configure credentials. All values
are optional; blank connectors select the fallback path.

The SQLite and PostgreSQL ledgers enforce a unique idempotency key and a unique
`(tx_id, entry_type)` journal constraint, so a transaction can never post a second
`DEBIT` or `CREDIT` even under a retry race. The ledger invariant is recomputed on
every `/api/v1/ledger` and `/api/v1/metrics` request.

---

## Project layout

```text
backend/
  main.py         FastAPI routes, simulations, WebSocket hub, metric aggregation
  worker.py       transport-agnostic PaymentProcessor
  inference.py    ONNX + Platt calibration + lazy TreeSHAP + expected-loss routing
  cache.py        Redis/in-memory idempotency and strictly causal feature math
  broker.py       RabbitMQ/in-process queue, DLX/DLQ topology and retry
  storage.py      PostgreSQL/SQLite ACID ledger and double-entry invariant
  schemas.py      Pydantic payment, policy and API contracts
  config.py       env-first settings with local fallback defaults
ml/
  generate_and_train.py   dataset, LightGBM, calibration, ONNX export, benchmarks
  artifacts/              fraud_model.onnx, lgbm_model.joblib, model_meta.json
sql/init.sql              PostgreSQL schema and journal constraints
frontend/                 React 18 + Vite + Tailwind + Recharts ops console
scripts/verify_numaq.py   end-to-end verification harness
render.yaml               single-service Render blueprint
```

---

## Deployment

`render.yaml` defines one Python web service:

```yaml
buildCommand: pip install -r requirements.txt
startCommand: uvicorn backend.main:app --host 0.0.0.0 --port $PORT --workers 1
```

`frontend/dist/` is committed and served by FastAPI, so no second static-site
service is needed. For a durable deployment, attach managed PostgreSQL, Redis and
RabbitMQ and set `DATABASE_URL`, `REDIS_URL` and `RABBITMQ_URL` in the Render
dashboard. On the free plan the filesystem is ephemeral; SQLite is a demo store,
not a durable production ledger.

The health check path is `/api/v1/health`, and the service starts with one worker
so the local fallbacks remain consistent.

---

## Design notes

- **Strict causality.** The online feature builder mirrors the training pipeline
  line-for-line and updates state after emitting the current vector.
- **Two-layer duplicate defence.** An atomic idempotency claim stops replays at
  ingress; a database `UNIQUE` constraint catches any race that reaches commit.
- **Expected-loss routing.** A high-probability low-value payment and a
  low-probability high-value payment can both be blocked: the policy compares both
  the calibrated probability and `prob × amount` against `₹20,000`.
- **Explain only when needed.** TreeSHAP is initialized lazily on the first
  `HELD`/`BLOCKED` decision and never runs on the settled hot path.
- **Failure isolation.** Non-retriable payloads are NACKed without requeue to the
  DLQ; the consumer continues with the next event.
- **One source of truth for benchmarks.** The README table, header badges and
  metrics endpoint all read the same `model_meta.json` values.
