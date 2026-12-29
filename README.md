# AshAI Server

**Submit a prompt to one API replica, get the answer from another.**
An asynchronous LLM inference backend: FastAPI → Redis Streams → 5 workers → Ollama, running on Kubernetes.

`FastAPI` · `Redis 8 Streams` · `PostgreSQL 17` · `Ollama` · `Docker` · `Kubernetes`

[Overview](#project-overview) · [Problem](#problem-statement) · [Architecture](#architecture) · [Request flow](#request-flow) · [Recovery](#failure-recovery) · [API](#api) · [Run locally](#run-locally) · [Results](#results) · [Limitations](#limitations)

## Project overview

AshAI Server runs language model inference as background jobs. A client sends a prompt, receives a job ID at once and collects the answer later. FastAPI handles authentication, quotas and job lookup, Redis Streams queues the work, and five workers send prompts to models served by Ollama. PostgreSQL keeps users, API keys and usage logs. The whole system runs on a local Kubernetes cluster.

## Problem statement

Model inference is slow and unpredictable. If the API runs it inside the HTTP request:

- the client must keep the connection open and may time out,
- an API restart can lose the work and its answer,
- slow model calls tie up the layer that should be accepting requests.

**Goal:** accept requests quickly, run inference separately, and let any API replica return the result, even after another replica stops.

| Challenge | How AshAI handles it |
| --- | --- |
| Long-running inference | `202 Accepted` with a job ID, then polling |
| API replica replaced | Job state and results are stored in Redis, not in the API process |
| Worker crashes mid-job | Idle pending entries are reclaimed after 120 s |
| Unauthorized or heavy use | JWT, API keys, owner checks and daily quotas |
| More HTTP traffic | CPU autoscaling from 1 to 3 API pods |

## Architecture

```mermaid
flowchart LR
    client([Client])
    subgraph k8s["Kubernetes · ashai namespace"]
        api["FastAPI<br/>1–3 pods"]
        stream[["Redis Stream"]]
        workers["5 workers"]
        redis[("Redis<br/>quotas · jobs · results")]
        db[("PostgreSQL<br/>users · keys · usage")]
    end
    ollama["Ollama<br/>on host"]

    classDef compute fill:#d1fae5,stroke:#059669,color:#064e3b
    classDef store fill:#fff1e6,stroke:#ea580c,color:#7c2d12
    classDef edge fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    class api,workers compute
    class stream,redis,db store
    class client,ollama edge

    client -->|"① submit / poll"| api
    api -->|"② enqueue"| stream
    stream -->|"③ deliver / reclaim"| workers
    workers <-->|"④ inference"| ollama
    workers -->|"⑤ store result"| redis
    api <-->|"quota · results"| redis
    api <-->|"auth · usage"| db
```

| Component | Role |
| --- | --- |
| FastAPI | Authenticates, checks quota, enqueues jobs and serves results |
| Redis Stream | Holds jobs for the `ashai-workers` consumer group |
| Workers | Take jobs, call Ollama, store results and acknowledge |
| Redis store | Quotas, job metadata and results |
| PostgreSQL | Users, API keys and usage logs |

The stream and the store are **one Redis instance**. Redis and PostgreSQL run as StatefulSets with persistent storage. The API and workers share one image with different startup commands. All pods run on a single Docker Desktop node.

## Request flow

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API replica A
    participant R as Redis
    participant W as Worker
    participant M as Ollama
    participant B as API replica B

    C->>A: POST /jobs (API key)
    A->>R: Check quota, save job, XADD
    A-->>C: 202 + job_id
    W->>R: XREADGROUP
    W->>M: Run model
    M-->>W: Response
    W->>R: Store result, then XACK
    C->>B: GET /jobs/{job_id}
    B->>R: Check owner, read result
    B-->>C: pending or completed
```

The client can disconnect once it receives the `202` reply. A lookup made before the worker finishes returns `pending`.

## Failure recovery

```mermaid
flowchart LR
    A["Worker takes a job"] --> B{"Acknowledged?"}
    B -->|Yes| C["Done"]
    B -->|"No, idle 120 s"| D["Another worker reclaims it"]
    D --> E["Run inference again"]
    E --> F["Store result and XACK"]
```

This favours finishing the job over running it exactly once, so duplicate execution is possible.

## API

| Endpoint | Behavior |
| --- | --- |
| `POST /jobs` | Validates model and quota, returns `202` with a `job_id` |
| `GET /jobs/{job_id}` | Same user and key only, otherwise `404`. Polling costs no quota for inference |
| `POST /chat` | Waits up to 30 s. A `504` does not stop the worker |

Completed results expire after **1 hour**.

<details>
<summary><strong>Try it (PowerShell)</strong></summary>

With the cluster running, open [Swagger UI](http://127.0.0.1:8003/docs). Call `/register`, then `/login`, authorize with the bearer token and call `POST /generate_key`. Set `ASHAI_API_KEY` to that key. Use a model listed in both `ollama list` and `ALLOWED_MODELS`.

```powershell
$base = 'http://127.0.0.1:8003'
$headers = @{ 'x-api-key' = $env:ASHAI_API_KEY }
$body = @{
    message = 'Explain a Redis consumer group in one sentence.'
    model = (Read-Host 'Installed model name and tag')
} | ConvertTo-Json

$job = Invoke-RestMethod -Method Post -Uri "$base/jobs" -Headers $headers -ContentType 'application/json' -Body $body
$job

# Repeat until status is no longer pending
Invoke-RestMethod -Uri "$base$($job.status_url)" -Headers $headers
```

</details>

## Run locally

**Needs:** Windows PowerShell, Docker Desktop with single-node Kubernetes, `kubectl`, and Ollama on the host. Run from the folder containing `Dockerfile` and `k8s/`.

<details>
<summary><strong>1 · Build the image</strong></summary>

Check that `.dockerignore` and `.gitignore` exclude env files, local databases and image archives.

```powershell
kubectl config current-context
kubectl get nodes
kubectl get storageclass
ollama list
docker build -t ashai:v5 .
kubectl apply -f k8s/namespace.yaml
```

Manifests use `imagePullPolicy: Never`, so the node needs `ashai:v5`, `redis:8` and `postgres:17` locally (pull the official images first). Check the node cache:

```powershell
docker exec desktop-control-plane crictl images
```

If images are in Docker but not on the node, transfer them (needs Python):

```powershell
$arch = kubectl get node desktop-control-plane -o jsonpath='{.status.nodeInfo.architecture}'
$archive = Join-Path $env:TEMP 'ashai-k8s-images.tar'
docker image save --platform "linux/$arch" -o $archive ashai:v5 redis:8 postgres:17
if ($LASTEXITCODE -ne 0) { throw 'Image export failed' }
python -c "import subprocess,sys; f=open(sys.argv[1],'rb'); subprocess.run(['docker','exec','-i','desktop-control-plane','ctr','-n','k8s.io','images','import','-'],stdin=f,check=True)" "$archive"
docker exec desktop-control-plane crictl images
```

For later builds, use a new tag, update both workload manifests and confirm the node has it.

</details>

<details>
<summary><strong>2 · Add secrets</strong></summary>

Create two **untracked** files and replace the placeholders. Use the same URL-safe database password in both, and a separate random JWT secret.

`.env.postgres`

```dotenv
POSTGRES_USER=ashai
POSTGRES_DB=ashai
POSTGRES_PASSWORD=REPLACE_WITH_DB_PASSWORD
```

`.env.k8s`

```dotenv
DATABASE_URL=postgresql+psycopg://ashai:REPLACE_WITH_DB_PASSWORD@postgres:5432/ashai
REDIS_URL=redis://redis:6379/0
JWT_SECRET_KEY=REPLACE_WITH_RANDOM_SIGNING_SECRET
ALGORITHM=HS256
DAILY_LIMIT=100
```

```powershell
kubectl create secret generic ashai-postgres-secret -n ashai --from-env-file=.env.postgres
kubectl create secret generic ashai-api-secret -n ashai --from-env-file=.env.k8s
```

The worker manifest reaches Ollama at `http://host.docker.internal:11434`. PostgreSQL initializes only a fresh volume: changing the Secret later does not reset the password, and old Docker or SQLite data needs a separate migration.

</details>

<details>
<summary><strong>3 · Deploy</strong></summary>

```powershell
kubectl apply -f k8s/redis.yaml
kubectl apply -f k8s/postgres.yaml
kubectl rollout status -n ashai statefulset/redis
kubectl rollout status -n ashai statefulset/postgres
kubectl apply -f k8s/api.yaml
kubectl apply -f k8s/worker.yaml
kubectl rollout status -n ashai deployment/ashai-api
kubectl rollout status -n ashai deployment/ashai-worker
kubectl get pods,svc,pvc -n ashai
```

Check that a worker reaches Ollama (expect `200`), then keep the port forward open in its own terminal.

```powershell
kubectl exec -n ashai deployment/ashai-worker -- python -c "import httpx,os; print(httpx.get(os.environ['OLLAMA_BASE_URL']+'/api/tags',timeout=5).status_code)"
kubectl port-forward -n ashai service/ashai-api 8003:8000
```

</details>

<details>
<summary><strong>4 · Enable autoscaling</strong></summary>

If `kubectl top nodes` fails, install [Metrics Server](https://github.com/kubernetes-sigs/metrics-server#installation). The local demo used v0.9.2 with a development-only kubelet certificate verification exception. Use trusted certificates on shared clusters.

```powershell
kubectl top pods -n ashai
kubectl apply -f k8s/hpa.yaml
kubectl get hpa -n ashai
```

Target: 60% of the 100m CPU request (about 60m per replica), with a 60 s downscale window. Queue depth and Ollama load do not affect scaling.

</details>

## Results

| Test (local demo) | Result | What it does not prove |
| --- | --- | --- |
| Ollama reconnect | Pending entries fell from 19 to 0 | Exactly-once inference |
| API container stopped | Job retrieved through a second Docker API container | Recovery of job IDs the client never received |
| HTTP load on `/openapi.json` | API rescaled from 1 to 3 replicas | Model throughput |

<details>
<summary><strong>Reproduce the tests</strong></summary>

- **Worker recovery:** on an isolated test queue, interrupt a worker after delivery but before acknowledgment. Watch `XPENDING`. After 120 s idle, check worker logs for the reclaim, then confirm the stored response and that the pending entry is gone.
- **API replacement:** submit a job, save the ID, delete the serving API pod, wait for the replacement, restart the port forward and fetch with the same key. A single replica can leave a short gap.
- **Scaling:** send bounded traffic from inside the cluster to `http://ashai-api:8000/openapi.json` (a port forward hits only one pod).

```powershell
kubectl describe hpa ashai-api-hpa -n ashai
kubectl get hpa -n ashai -w
```

</details>

<details>
<summary><strong>Troubleshooting</strong></summary>

| Symptom | First check |
| --- | --- |
| API restarts | `kubectl logs -n ashai deployment/ashai-api --previous --tail=40` |
| Jobs stay pending | `kubectl exec -n ashai redis-0 -- redis-cli XPENDING ashai:inference:stream ashai-workers` |
| Inference fails | `kubectl logs -n ashai -l app=ashai-worker --prefix --tail=20` |
| HPA shows unknown CPU | `kubectl top pods -n ashai` |

</details>

## Code map

| File | Responsibility |
| --- | --- |
| `main.py` | Routes, job submission, authorized result lookup |
| `security.py` | Passwords, JWT, API keys |
| `model.py` · `database.py` | Request and database models, sessions |
| `redis_client.py` · `queue_manager.py` | Redis access, job metadata, stream operations |
| `worker.py` | Reclaim or read jobs, call Ollama, store and acknowledge |
| `k8s/` | Kubernetes manifests and autoscaling policy |

## Limitations

- **Duplicate execution:** possible if a worker crashes before acknowledging, or inference exceeds the reclaim threshold. Bounded retries, ownership renewal and a dead-letter queue are not done yet.
- **Duplicate submission:** retrying after a lost response can create a second job. Idempotency keys and durable usage logging for async jobs are pending.
- **Single points of failure:** one node, one Redis, one PostgreSQL, one Ollama endpoint. No off-machine backups.
- **Data retention:** prompts stay in the stream after results expire. Set retention and access controls before handling sensitive data.