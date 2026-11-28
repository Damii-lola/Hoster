"""
Hoster model preparation pipeline (Phase 3B).

Takes one registered model (status='registered') all the way to
'ready' or 'failed', for real:

  1. Fetch the model's row (base_model, adapter_repo_url, adapter_subpath).
  2. Clone the adapter repo, verify the expected PEFT files are actually there.
  3. Convert the LoRA adapter to GGUF, using llama.cpp's own official
     script (cloned fresh each run) and a bundled, pre-verified base
     config (so this never depends on reaching Hugging Face for metadata).
  4. Download the quantized base model GGUF (same one workers use).
  5. Test-load base + converted LoRA together with llama-cpp-python and
     run one real prompt through it. This is the step that actually
     confirms (or disproves) the one assumption this whole design was
     built on: that llama-cpp-python's `lora_path` parameter works for
     this architecture. If it doesn't, this fails loudly and honestly,
     with the real exception recorded in status_detail - not silently.
  6. Upload the converted GGUF as a GitHub Release asset (stable,
     already-reachable, free storage - no new account/service needed).
  7. Mark the model 'ready' with its real download URL, or 'failed'
     with a clear reason.

Required env:
    TIDB_CONNECTION_STRING
    GITHUB_TOKEN, GITHUB_REPOSITORY (auto-provided inside Actions)
    PREPARE_MODEL_NAME - the registered model's name to prepare
"""

import os
import sys
import json
import shutil
import subprocess
import traceback

import requests

os.environ.setdefault("HF_HUB_ENABLE_HF_TRANSFER", "1")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from db import get_connection  # noqa: E402

MODEL_NAME = os.environ["PREPARE_MODEL_NAME"]
GITHUB_TOKEN = os.environ["GITHUB_TOKEN"]
GITHUB_REPOSITORY = os.environ["GITHUB_REPOSITORY"]
API_BASE = f"https://api.github.com/repos/{GITHUB_REPOSITORY}"
GH_HEADERS = {
    "Authorization": f"token {GITHUB_TOKEN}",
    "Accept": "application/vnd.github+json",
}

WORK_DIR = "/tmp/hoster_prepare"
ADAPTER_DIR = os.path.join(WORK_DIR, "adapter_repo")
LLAMACPP_DIR = os.path.join(WORK_DIR, "llamacpp")
CONVERTED_LORA_PATH = os.path.join(WORK_DIR, "converted_lora.gguf")


def log(msg):
    print(f"[prepare:{MODEL_NAME}] {msg}", flush=True)


def fetch_model(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM models WHERE name = %s", (MODEL_NAME,))
        return cur.fetchone()


def fetch_base_model(conn, base_model_name):
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM base_models WHERE name = %s", (base_model_name,))
        return cur.fetchone()


def set_status(conn, status, detail=None, lora_gguf_url=None):
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE models SET status = %s, status_detail = %s, "
            "lora_gguf_url = COALESCE(%s, lora_gguf_url) WHERE name = %s",
            (status, detail, lora_gguf_url, MODEL_NAME),
        )


def run(cmd, **kwargs):
    log(f"$ {' '.join(cmd)}")
    return subprocess.run(cmd, capture_output=True, text=True, **kwargs)


def clone_adapter_repo(repo_url):
    if os.path.exists(ADAPTER_DIR):
        shutil.rmtree(ADAPTER_DIR)
    result = run(["git", "clone", "--depth", "1", repo_url, ADAPTER_DIR], timeout=300)
    if result.returncode != 0:
        raise RuntimeError(f"could not clone adapter repo: {result.stderr[-1000:]}")


def clone_llamacpp():
    if os.path.exists(LLAMACPP_DIR):
        return
    result = run(
        ["git", "clone", "--depth", "1", "https://github.com/ggml-org/llama.cpp.git", LLAMACPP_DIR],
        timeout=300,
    )
    if result.returncode != 0:
        raise RuntimeError(f"could not clone llama.cpp: {result.stderr[-1000:]}")
    gguf_install = run([sys.executable, "-m", "pip", "install", "-e", os.path.join(LLAMACPP_DIR, "gguf-py"),
                         "--break-system-packages", "--no-cache-dir", "-q"], timeout=300)
    if gguf_install.returncode != 0:
        raise RuntimeError(f"could not install gguf-py: {gguf_install.stderr[-1000:]}")


def validate_adapter_files(adapter_dir):
    required = ["adapter_config.json", "adapter_model.safetensors"]
    missing = [f for f in required if not os.path.isfile(os.path.join(adapter_dir, f))]
    if missing:
        raise RuntimeError(
            f"adapter repo is missing required file(s) at '{adapter_dir}': {missing}. "
            f"Expected a standard PEFT LoRA layout (adapter_config.json + adapter_model.safetensors)."
        )
    with open(os.path.join(adapter_dir, "adapter_config.json")) as f:
        config = json.load(f)
    return config


def convert_lora(adapter_dir, base_config_dir):
    bundled_config_abspath = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), base_config_dir
    )
    if not os.path.isfile(os.path.join(bundled_config_abspath, "config.json")):
        raise RuntimeError(
            f"no bundled base config found at '{base_config_dir}' - this base model "
            f"needs prepare/base_configs/<name>/config.json added before it can be used."
        )

    result = run(
        [
            sys.executable, os.path.join(LLAMACPP_DIR, "convert_lora_to_gguf.py"),
            adapter_dir,
            "--base", bundled_config_abspath,
            "--outfile", CONVERTED_LORA_PATH,
            "--outtype", "f16",
        ],
        timeout=600,
    )
    log(result.stdout[-3000:])
    if result.returncode != 0 or not os.path.isfile(CONVERTED_LORA_PATH):
        raise RuntimeError(f"LoRA-to-GGUF conversion failed: {result.stderr[-1500:]}")
    log(f"conversion succeeded: {os.path.getsize(CONVERTED_LORA_PATH) / 1_000_000:.1f} MB")


def download_base_gguf(base_model):
    from huggingface_hub import hf_hub_download

    log(f"downloading base model {base_model['gguf_file']} from {base_model['gguf_repo']} ...")
    return hf_hub_download(repo_id=base_model["gguf_repo"], filename=base_model["gguf_file"])


def test_load(base_gguf_path):
    """The real confirmation (or disproof) of the one assumption this
    whole design rests on. If llama-cpp-python's lora_path parameter
    doesn't work the way expected, this raises here - honestly, with
    the real error - rather than quietly producing a worker that loads
    the base model and silently ignores the fine-tune."""
    from llama_cpp import Llama

    log("test-loading base model + converted LoRA together ...")
    llm = Llama(
        model_path=base_gguf_path,
        lora_path=CONVERTED_LORA_PATH,
        n_ctx=2048,
        n_threads=os.cpu_count() or 4,
        verbose=False,
    )
    out = llm.create_chat_completion(
        messages=[{"role": "user", "content": "Reply with the single word OK."}],
        max_tokens=20,
    )
    text = out["choices"][0]["message"]["content"]
    log(f"test inference output: {text!r}")
    if not text or not text.strip():
        raise RuntimeError("test inference with the LoRA loaded returned empty output")
    return text


def get_or_create_release(model_id):
    tag = f"model-{model_id}"
    resp = requests.get(f"{API_BASE}/releases/tags/{tag}", headers=GH_HEADERS, timeout=15)
    if resp.status_code == 200:
        return resp.json()
    resp = requests.post(
        f"{API_BASE}/releases", headers=GH_HEADERS, timeout=15,
        json={"tag_name": tag, "name": f"Model artifact: {MODEL_NAME}",
              "body": f"Converted LoRA GGUF for registered model `{MODEL_NAME}`.", "draft": False},
    )
    if resp.status_code != 201:
        raise RuntimeError(f"could not create release: HTTP {resp.status_code} {resp.text[:300]}")
    return resp.json()


def upload_asset(release, model_id):
    asset_name = f"{model_id}.gguf"
    # If an asset with this name already exists (re-preparing after an
    # update), remove it first - GitHub rejects a duplicate name.
    for asset in release.get("assets", []):
        if asset["name"] == asset_name:
            requests.delete(f"{API_BASE}/releases/assets/{asset['id']}", headers=GH_HEADERS, timeout=15)

    upload_url = release["upload_url"].split("{")[0]
    with open(CONVERTED_LORA_PATH, "rb") as f:
        resp = requests.post(
            f"{upload_url}?name={asset_name}",
            headers={**GH_HEADERS, "Content-Type": "application/octet-stream"},
            data=f.read(),
            timeout=120,
        )
    if resp.status_code != 201:
        raise RuntimeError(f"could not upload release asset: HTTP {resp.status_code} {resp.text[:300]}")
    return resp.json()["browser_download_url"]


def main():
    os.makedirs(WORK_DIR, exist_ok=True)

    conn = get_connection()
    try:
        model = fetch_model(conn)
        if model is None:
            log(f"no registered model named '{MODEL_NAME}' - nothing to do")
            sys.exit(1)

        base_model = fetch_base_model(conn, model["base_model"])
        if base_model is None or not base_model["supports_lora"]:
            set_status(conn, "failed", f"base model '{model['base_model']}' does not support LoRA preparation")
            return

        set_status(conn, "preparing", None)
    finally:
        conn.close()

    try:
        clone_adapter_repo(model["adapter_repo_url"])
        adapter_dir = os.path.join(ADAPTER_DIR, model["adapter_subpath"] or "")
        adapter_config = validate_adapter_files(adapter_dir)

        declared_base = adapter_config.get("base_model_name_or_path", "")
        if declared_base and declared_base != model["base_model"]:
            log(f"NOTE: adapter_config.json declares base '{declared_base}', "
                f"registered base is '{model['base_model']}' - proceeding, but this is worth checking.")

        config_subpath = base_model.get("config_subpath")
        if not config_subpath:
            raise RuntimeError(
                "base_models.config_subpath is missing or empty for this base model - "
                "has schema_phase3b_config_subpath.sql been run against this database yet?"
            )

        clone_llamacpp()
        convert_lora(adapter_dir, config_subpath)

        base_gguf_path = download_base_gguf(base_model)
        test_output = test_load(base_gguf_path)

        release = get_or_create_release(model["id"])
        download_url = upload_asset(release, model["id"])

        conn = get_connection()
        try:
            set_status(conn, "ready", f"test inference output: {test_output!r}"[:500], download_url)
        finally:
            conn.close()
        log(f"READY. Artifact: {download_url}")

    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        conn = get_connection()
        try:
            set_status(conn, "failed", str(exc)[:500])
        finally:
            conn.close()
        log(f"FAILED: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
