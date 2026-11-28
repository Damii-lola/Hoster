# Hoster — Phase 1

A free AI-hosting loop: Render (public API) → TiDB (queue) → GitHub Actions (worker running Qwen2.5-7B-Instruct).

This is the **single-worker proof of concept**. Once this loop survives a crash test, it gets cloned into the staggered 5-repo fleet.

## 1. Set up TiDB

1. In your TiDB Cloud cluster, open the SQL editor (or connect with a client) and run `schema.sql` from this repo. That creates the `jobs` and `workers` tables.
2. Note your connection details: host, port (usually 4000), user, password, database name.

## 2. Set up the Render API

1. In Render, create a new Web Service pointing at this repo (it will pick up `render.yaml` automatically).
2. In the Render dashboard, set the one environment variable `render.yaml` marks `sync: false` so Render will prompt you for it:
   - `TIDB_CONNECTION_STRING` — paste the full connection string from TiDB Cloud's **Connect** panel (e.g. `mysql://user.root:password@gateway01...tidbcloud.com:4000/hoster?ssl-mode=VERIFY_IDENTITY`).
3. Deploy. Once it's live, check `GET /health` — it should return `{"ok": true, "workers_ready": 0, "pending_jobs": 0}`.

## 3. Set up the GitHub Actions worker

1. In this repo: **Settings → Secrets and variables → Actions**, add one secret:
   - `TIDB_CONNECTION_STRING` — the same full string you gave Render.
2. Go to the **Actions** tab, select **Hoster Worker**, and click **Run workflow** to trigger it manually (don't wait for the daily cron while testing).
3. Watch the logs — you should see the model download, "worker ready, entering poll loop", and then it will sit polling since there are no jobs yet.

## 4. Submit a test job

While the workflow is running, call your Render API:

```bash
curl -X POST https://YOUR-RENDER-URL.onrender.com/run-ai \
  -H "Content-Type: application/json" \
  -d '{"model_name": "Qwen/Qwen2.5-7B-Instruct", "input": "Say hello in one short sentence."}'
```

This returns a `job_id`. Poll for the result:

```bash
curl https://YOUR-RENDER-URL.onrender.com/result/<job_id>
```

You should see `status` move from `pending` → `processing` → `done`, with the model's reply in `result`.

## 5. The crash-recovery test

This is the step that actually proves the architecture, not just the happy path.

A job's lease is only renewed while a worker is genuinely still processing it (a background thread renews it every `LEASE_RENEWAL_INTERVAL_SECONDS`, default 30s). If the worker dies, renewals stop, and the lease (`LEASE_SECONDS`, default 90s) expires on its own — a real crash is detected in well under two minutes, while a job that's just taking a while to run is never wrongly reclaimed, no matter how long it takes.

Important: recovery still only happens when **some worker is actively polling** — a stale lease doesn't fix itself in the background with nothing running. The next worker run's `reclaim_stale_jobs()` check is what actually flips it back to `pending`.

To test it:

1. Submit a job as above.
2. As soon as the Actions log shows `claimed job <id>`, go to the Actions tab and **cancel the running workflow** mid-job.
3. Wait about 90 seconds to 2 minutes (not 10 minutes — see above).
4. **Trigger the workflow again** (a new run has to actually start and run its poll loop for the reclaim check to fire).
5. Check `GET /result/<job_id>` — it should have gone back to `pending` and then been picked up and completed by the new run, rather than being lost forever.

If you want to stress-test the lease timing itself, temporarily lower `LEASE_SECONDS` and `LEASE_RENEWAL_INTERVAL_SECONDS` even further via the workflow's `env:` block (e.g. `LEASE_SECONDS: "30"`, `LEASE_RENEWAL_INTERVAL_SECONDS: "10"`), then set them back once you're done.

If that works, the core loop is proven and we move on to:
- cloning this into 4 more repos with staggered schedules,
- quantizing/benchmarking the model properly,
- and the monitoring/security layers we discussed.

## Phase 3A — model registry (fine-tuned models)

Run `schema_phase3_model_registry.sql` once (any time after `schema.sql`). This adds `base_models` (the small, manually-curated catalog of base models Hoster knows how to run — currently just `Qwen/Qwen2.5-7B-Instruct`, verified) and `models` (your actual registered fine-tunes).

**The core rule, worth repeating because it drives everything else:** the `name` you choose when registering becomes the real `model_name` used everywhere from that point on — in `/run-ai` calls, in what a worker is told to load, in orchestration decisions. Never the raw base model string. That's deliberate: two different fine-tunes of the same base model need to be addressable separately, and reusing the base model's own name as the identifier would make that impossible.

```bash
# Register a fine-tune
curl -X POST https://hoster-iwfv.onrender.com/models/register \
  -H "Content-Type: application/json" \
  -d '{
    "name": "my-support-bot-v1",
    "base_model": "Qwen/Qwen2.5-7B-Instruct",
    "adapter_repo_url": "https://github.com/you/your-adapter-repo",
    "adapter_subpath": "model",
    "input_type": "text",
    "output_type": "text"
  }'
# -> {"id": "...", "name": "my-support-bot-v1", "status": "registered"}

# See it, with live usage stats computed straight from the jobs table
curl https://hoster-iwfv.onrender.com/models/my-support-bot-v1

# List everything registered
curl https://hoster-iwfv.onrender.com/models

# Update it (changing base_model/adapter_repo_url/adapter_subpath resets status to 'registered' — the old prepared artifact, if any, no longer matches)
curl -X PATCH https://hoster-iwfv.onrender.com/models/my-support-bot-v1 \
  -H "Content-Type: application/json" -d '{"adapter_repo_url": "https://github.com/you/new-repo"}'

# Delete it (job history under this name is left alone — this only removes the registration itself)
curl -X DELETE https://hoster-iwfv.onrender.com/models/my-support-bot-v1 \
  -H "Content-Type: application/json" -d '{"confirm": true}'
```

**What `GET /models/<name>` actually returns**, matching what was asked for: `status` (`registered` → `preparing` → `ready`/`failed`, plus `status_detail` explaining *why* if failed), the base model and adapter link it's configured with, declared `input_type`/`output_type`, and a live `usage` block — `total_calls`, `successful`, `failed`, `in_flight`, `success_rate_pct`, `avg_inference_seconds`, `last_used_at` — computed fresh from the `jobs` table every time, never a stored counter that could drift from what actually happened.

**What this phase does NOT include yet — honestly, not quietly:**
- **No automatic preparation pipeline.** Registering a model files it with `status: registered` — nothing downloads the adapter, converts it, or tests it yet. That's the very next piece: a dedicated process that takes a `registered` model, does the LoRA→GGUF conversion (verified working — see below), test-loads it, and flips status to `ready` or `failed`.
- **`/run-ai` does not yet check the registry.** Submitting a job with a given `model_name` still works exactly as before, with no lookup against `models` — so the existing stock-Qwen flow is completely unaffected by this phase. Wiring job submission to require a `ready` registered model is part of the next step, not this one.
- **Only `Qwen/Qwen2.5-7B-Instruct` is in `base_models`.** `Qwen2.5-VL-3B-Instruct` and any other vision-language model are deliberately excluded — they need a different execution backend (likely `transformers`+`peft` directly, not `llama.cpp`), which hasn't been attempted yet. Registering a fine-tune against an unlisted base model is rejected with a clear error, not silently accepted and left to fail later.
- **`input_type`/`output_type` are declared metadata right now, not enforced behavior.** A model registered with `output_type: image` doesn't make the API actually return images yet — non-text I/O handling is real future work (Phase 3D/3E territory), not something this phase pretends to already do.

**Proven, for real, against an actual adapter:** the LoRA→GGUF conversion path for `Qwen/Qwen2.5-7B-Instruct` was tested end-to-end against a real registered fine-tune (28 transformer layers, rank 16, standard q/k/v/o attention target modules) and produced a valid, correctly-shaped GGUF LoRA file. That's the part of this whole idea that was most likely to simply not work — it does. What's not yet verified in a real environment: `llama-cpp-python`'s exact runtime API for loading that converted LoRA alongside its base model (the parameter name is `lora_path`, from stable library documentation, but hasn't been freshly confirmed the way the conversion itself was) — that confirmation happens naturally the first time the preparation pipeline actually runs inside a GitHub Actions worker, which has normal internet access this sandbox doesn't.

## Phase 3B — the real preparation pipeline

Run `schema_phase3b_config_subpath.sql` once (after the Phase 3A migration). This points `base_models` at its bundled, pre-verified `config.json` (needed for the LoRA conversion step), so preparation never depends on reaching Hugging Face just for architecture metadata.

Trigger it manually from the Actions tab: **"Hoster Prepare Model"**, with the registered model's `name` (not the base model) as input. What it actually does, for real, no stubs:

1. Clones the adapter's GitHub repo, verifies `adapter_config.json` + `adapter_model.safetensors` genuinely exist at the declared subpath.
2. Clones `llama.cpp` fresh and runs its own official `convert_lora_to_gguf.py` against your real adapter.
3. Downloads the actual quantized base model GGUF (the same one workers use).
4. **Test-loads base + converted LoRA together with `llama-cpp-python` and runs one real prompt through it.** This is the step that actually confirms or disproves the one assumption this whole design rested on — whether `lora_path` is really the right parameter for this. If it isn't, this fails here, loudly, with the real exception recorded in `status_detail` — not silently producing a worker that quietly ignores the fine-tune.
5. Uploads the converted GGUF as a GitHub Release asset (tagged `model-<id>`, so re-preparing after an update replaces the same artifact rather than piling up duplicates).
6. Marks the model `ready` with the real download URL, or `failed` with a genuine reason — check `GET /models/<name>` afterward either way.

**Deliberately not yet built:** this is manually triggered per model, one at a time. Whether the orchestrator should notice `registered` models and trigger this automatically — and whether `/run-ai` should start requiring a `ready` registered model instead of accepting any `model_name` string — are real next decisions, not implementation details I quietly skipped. Proving this pipeline actually works, end to end, against a real adapter, comes first.

## Kill switch

Run `schema_phase2d_kill_switch.sql` once (any time after `schema.sql`). This adds a single-row `system_control` table with one `paused` flag, and three endpoints:

```bash
curl -X POST https://hoster-iwfv.onrender.com/control/pause -H "Content-Type: application/json" -d '{"reason": "optional note to yourself"}'
curl -X POST https://hoster-iwfv.onrender.com/control/resume
curl https://hoster-iwfv.onrender.com/control/status
```

**What pausing actually does, precisely:** every worker checks the flag once per poll-loop iteration, right before it would claim a new job. If paused, it logs why, stops claiming new work, and exits — but a job it's *already* mid-task on is allowed to finish first, so pausing never abandons in-flight work. The production worker's self-reschedule step also checks the flag before dispatching its next run, so a paused system doesn't quietly relaunch itself 2 minutes later. The orchestrator checks the flag first thing each cycle and does nothing at all — no launching, no stopping — while paused.

**This is independent of, and faster than, disabling workflows on GitHub.** No token, no GitHub UI, no waiting on anyone — it's one API call you can make yourself from anywhere (a phone browser, curl, Kaggle, whatever's on hand), and workers already notice it within one poll cycle (a few seconds to tens of seconds), not whenever someone next checks GitHub. Disabling workflows via GitHub (what was used during the emergency stop that prompted this) is still worth knowing as a second, more absolute layer — it works even if the API or database itself is the thing misbehaving — but for ordinary "stop everything right now" situations, `/control/pause` is the first thing to reach for.

## Phase 2C — worker orchestration

Run `schema_phase2c_orchestrator.sql` once (after the Phase 2A migration), then add `orchestrated-worker.yml` and `orchestrator.yml` are already set up to run on their own — no new secrets needed, since the orchestrator reuses the same built-in `secrets.GITHUB_TOKEN` mechanism already proven by the self-rescheduling worker, with `permissions: actions: write` granting it the right to dispatch new runs and cancel specific ones.

**What it actually does, every 10 minutes:** for every model with pending jobs or currently-alive auto-scaled workers, it computes `pending_jobs`, `committed_workers` (auto-workers that are `starting`, `ready`, or `busy`, with a heartbeat fresh within `WORKER_STALE_SECONDS`), and a `desired_workers` count (`ceil(pending_jobs / JOBS_PER_WORKER_TARGET)`, capped at `MAX_WORKERS_PER_MODEL`, defaulting to 3 and 3). If committed is below desired, it launches the shortfall as new independent `orchestrated-worker.yml` runs. If committed exceeds desired (including dropping to zero once a backlog clears), it cancels the excess — preferring idle workers first, falling back to busy ones only if it must, which is safe because the existing lease/reclaim system (Phase 1/2B) already guarantees an interrupted job survives regardless of why a worker died.

**Direct answers to the original Phase 2C questions:**
- *Which workers should start, for which models?* — `MODEL_REGISTRY` in `orchestrator.py` maps each model name to its download info; any model with pending jobs gets evaluated, any model not in the registry is skipped with a logged note (the one manual step: add an entry when you introduce a new model).
- *When should they start/stop?* — every cycle, whenever committed capacity doesn't match computed demand.
- *How many are needed? Is the queue growing?* — `GET /orchestrator/log` shows `pending_jobs` and `desired_workers` over time per model, so growth is just comparing rows, not a guess.
- *Is a worker actually ready?* — only `status IN ('ready','busy')` with a live heartbeat counts as real capacity; a worker still downloading its model (`starting`) counts as committed-but-not-yet-serving, so the orchestrator won't double-launch for it, but also won't count it as already handling load.
- *Which worker receives the next job?* — deliberately **not** decided here. Jobs are claimed by the atomic SQL `UPDATE ... WHERE status='pending'` already in `worker.py`, proven race-free and reasonably fair under real concurrency in Phase 2B. Building a central assignment step here would duplicate that guarantee while adding a new way for it to break — so this orchestrator only ever decides *how many* workers exist per model, never which specific job goes to which specific worker.

**Safety boundary:** the orchestrator only ever touches workers whose `worker_id` starts with `gha-auto-`. Your standing baseline (`gha-worker-1`) and any manual test workers are never launched, never cancelled, and never counted toward `committed_workers` by this system — on purpose, so an experiment here can't take down the one worker you know works.

**Honest limitations, not hidden:**
- The scale-up/down math is a simple, tunable linear formula — not a learned or adaptive model. It's meant to be a correct, inspectable starting point, not a final answer; `JOBS_PER_WORKER_TARGET` and `MAX_WORKERS_PER_MODEL` are both environment variables on `orchestrator.yml` specifically so you can tune them once you have a feel for real traffic.
- A 10-minute cycle means it can take up to 10 minutes to notice a sudden backlog spike, and up to 10 minutes to notice a backlog has cleared. This is a deliberate cost/responsiveness trade-off for a free scheduled workflow, not an oversight — lower the cron interval if you need tighter reaction time, at the cost of more orchestrator runs.
- `MODEL_REGISTRY` is manual, static config — the system does not auto-discover a new model's download details from just seeing a new `model_name` show up in a job. That would mean blindly trusting arbitrary caller-supplied strings as things to download and execute, which is a real risk, not a convenience worth adding casually.

## Self-rescheduling worker (no more manually re-triggering it)

The workflow now ends with a step that waits 2 minutes, then tells GitHub to start a brand new run of itself — which does the same thing when it finishes, and so on. This replaces "a human has to remember to click Run workflow" with a continuous chain, with only a ~2 minute gap between one run ending and the next one being ready.

**One-time setup required:** go to this repo's **Settings → Actions → General → Workflow permissions**, and make sure **"Read and write permissions"** is selected. Without this, the default `GITHUB_TOKEN` can't trigger the next run, and the chain will silently stop after one cycle (the step is set to not fail the run, so you won't see an error — just no next run appearing).

What this fixes directly: a large chunk of the `queue_wait_seconds` blowup you saw was from jobs sitting in `pending` with zero workers active at all, because nothing restarted the worker between manual tests. That's a different (and bigger) problem than the polling-backoff tuning from before — this fixes the "no worker alive" case; the backoff fix still matters for the few seconds *within* an active run.

**Worth knowing, not a warning to stop:** a self-perpetuating chain that keeps a repo's Actions running close to continuously is exactly the kind of usage pattern GitHub's fair-use policy for free public-repo runners is watching for — this was flagged as a risk all the way back when this architecture was first proposed, and it's still true now that it's actually implemented this way. It's very likely fine for the testing and small-scale use you're doing right now; it's the kind of thing to keep in mind if this ever needs to run 24/7 indefinitely at real scale. The daily `cron` entry stays in the workflow as a dumb fallback — if the self-chain ever breaks (a runner dies outright before reaching the final step, with no retry), you're not stuck waiting more than a day without noticing.

## Phase 2A — performance intelligence

Run `schema_phase2_metrics.sql` once (after `schema.sql`) to add the metrics columns and the `worker_runs` table.

Every completed job now records: queue wait time, inference time, total time, CPU time, CPU utilization %, peak memory, input/output size, exact model file, and the `max_tokens` used. Every worker boot records: download time, load time, total startup time, and whether the model came from GitHub's cache.

- **Per-job detail:** `GET /result/<job_id>` now returns a `metrics` object alongside the result.
- **Aggregate benchmarks:** `GET /metrics` returns averages across every completed job and every worker boot, grouped by exact model file — this is the actual benchmark table from the original plan, built automatically instead of by hand.
- **Recent-only benchmarks:** `GET /metrics?since_minutes=30` restricts those averages to jobs/worker boots from the last N minutes. Use this whenever you deploy a change and want to check its actual effect — the all-time average mixes data from before and after the change, so a real improvement can stay hidden in it for a while, diluted by older/slower jobs. The per-job `metrics` object on `GET /result/<job_id>` is also always a clean, single-job data point if you just want to eyeball one result without any averaging at all.

One honest caveat: `peak_rss_mb` is the whole worker *process's* peak memory at that moment, not memory isolated to one job — a single long-lived process loading one model can't cleanly separate "this job's RAM" from "the model's RAM," so treat it as a per-worker ceiling (dominated by the model weights) rather than a per-request cost.

### Making responses faster — what actually matters, in order

Based on what CPU inference actually costs (and what Phase 2A will let you confirm with your own numbers once you have a few dozen completed jobs):

1. **`max_tokens` is the single biggest lever you control per request.** Generation time scales roughly linearly with tokens generated — asking for 500 tokens takes roughly 5x as long as asking for 100. `POST /run-ai` now accepts `"max_tokens": 80` (or whatever you want, up to 2048) in the request body; the server defaults to 300 if you don't send one. For anything latency-sensitive, send a small number explicitly rather than relying on the default.
2. **Model size dominates everything else.** `MODEL_REPO`/`MODEL_FILE`/`MODEL_NAME` are all environment variables on the worker — swapping to a smaller Qwen (e.g. a 3B or 1.5B variant) instead of 7B would likely cut inference time several-fold, at some quality cost. Don't guess at this trade-off — run a few jobs against each size and compare `avg_inference_seconds` from `/metrics` before deciding.
3. **Cold start is now mostly solved** (model caching + `hf_transfer`), so it shouldn't be where your time is going anymore — `/metrics`'s `worker_startup_benchmarks` will confirm whether that's still true for you.
4. **CPU thread count is already near-optimal** for this runner (`n_threads`/`n_threads_batch` both set to the actual core count) — there isn't much more to extract here without a different runner entirely.
5. **Idle-poll backoff was tightened** after real data showed it mattering: an early `/metrics` sample showed `avg_total_seconds` (35s) running well ahead of `avg_inference_seconds` (11s) — a ~24s gap that was almost entirely `avg_queue_wait_seconds` (22s). A job landing just as the worker's poll interval climbed toward its old 30s ceiling sat idle that whole time before being noticed. The ceiling is now 8s (growing by 1.5x per idle check instead of doubling), so worst-case queue wait from backoff alone drops from ~30s to ~8s, while idle polling still stays cheap (at most ~7-8 queries/minute against TiDB when nothing's happening).

In short: if a response feels slow, check `/metrics` first to see whether it's generation length, model size, or something unexpected (e.g. queue wait from no worker being active) — then fix that specific thing instead of tuning blind.

## Notes / known limits of this phase-1 version

- One worker, one model, no dashboard yet — this is intentionally minimal.
- The worker downloads `Qwen2.5-7B-Instruct-Q4_K_M.gguf` (~4.7 GB, 4-bit quantized) from `bartowski/Qwen2.5-7B-Instruct-GGUF` on Hugging Face. The workflow now caches `~/.cache/huggingface` with `actions/cache`, so after the first successful run the download should be skipped (or much faster) on later runs — GitHub keeps a cache entry for up to 7 days of inactivity or until the repo's 10 GB cache quota is hit. `hf_transfer` is also enabled, which meaningfully speeds up the initial pull. Even so, expect the very first run to take a while, and CPU inference itself will be noticeably slower than any GPU-hosted Qwen you've used before — that's expected at this stage, not a bug.
- Every database call now opens and closes its own short connection instead of holding one open for the worker's whole lifetime — this is what fixed the `MySQL server has gone away` crash that happened when a connection sat idle through a long model download.
- `MAX_INPUT_CHARS` in the API is a basic abuse guard, not real auth — don't expose this URL publicly beyond testing without adding an API key check.
