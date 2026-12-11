import asyncio
import os
import time
from typing import Any, Dict, List
import httpx
from fastapi import APIRouter

router = APIRouter(prefix="/system", tags=["system"])

LLAMA_URL = os.getenv("LLAMA_API_BASE_URL", "http://llama-cpp-server:8080")
EMBED_URL = os.getenv("EMBEDDING_API_URL", "http://llama-cpp-embedding:8082")
RERANK_URL = os.getenv("RERANKER_API_URL", "http://llama-cpp-reranker:8083")
QDRANT_URL = os.getenv("QDRANT_URL", "http://qdrant:6333")
SEARXNG_URL = os.getenv("SEARXNG_URL", "http://searxng:8080")
TTS_URL = os.getenv("TTS_URL", "http://aria-tts-engine:8880")
KIWIX_URL = os.getenv("KIWIX_URL", "http://kiwix-server:8080")


async def _probe_http(client: httpx.AsyncClient, name: str, url: str) -> Dict[str, Any]:
    start = time.perf_counter()
    try:
        resp = await client.get(url, timeout=1.5)
        latency_ms = round((time.perf_counter() - start) * 1000, 1)
        online = resp.status_code < 500
        return {
            "name": name,
            "status": "ONLINE" if online else f"ERR {resp.status_code}",
            "online": online,
            "latency_ms": latency_ms,
        }
    except Exception:
        return {
            "name": name,
            "status": "OFFLINE",
            "online": False,
            "latency_ms": -1.0,
        }

async def _fetch_llama_stats(client: httpx.AsyncClient) -> Dict[str, Any]:
    data: Dict[str, Any] = {
        "online": False,
        "model": "UNKNOWN",
        "state": "OFFLINE",
        "slots_active": 0,
        "slots_total": 0,
        "kv_tokens": 0,
        "kv_max": 0,
        "slots": [],
    }
    try:
        models_resp = await client.get(f"{LLAMA_URL}/v1/models", timeout=1.5)
        if models_resp.status_code == 200:
            payload = models_resp.json()
            items = payload.get("data", [])
            if items:
                data["model"] = items[0].get("id", "LOADED")
            data["online"] = True
            data["state"] = "IDLE"
    except Exception:
        return data

    try:
        slots_resp = await client.get(f"{LLAMA_URL}/slots?model={data["model"]}", timeout=1.5)
        if slots_resp.status_code == 200:
            slots = slots_resp.json()
            if isinstance(slots, list):
                data["slots_total"] = len(slots)
                active = 0
                total_kv = 0
                slot_list: List[Dict[str, Any]] = []

                for idx, s in enumerate(slots):
                    is_busy = bool(s.get("is_processing") or s.get("state", 0) != 0)
                    if is_busy:
                        active += 1
                    n_ctx = int(s.get("n_ctx", 0) or 0)
                    cache_list = s.get("cache_tokens")
                    kv_tok = len(cache_list) if isinstance(cache_list, list) else int(s.get("n_past", 0) or 0)
                    total_kv += kv_tok

                    slot_list.append({
                        "id": int(s.get("id", idx)),
                        "busy": is_busy,
                        "status": "GENERATING" if is_busy else "IDLE",
                        "kv_tokens": kv_tok,
                        "n_ctx": n_ctx,
                    })

                data["slots_active"] = active
                data["state"] = "GENERATING" if active > 0 else "READY"
                data["slots"] = slot_list
                if slots:
                    data["kv_max"] = sum(int(s.get("n_ctx", 0) or 0) for s in slots)
                    data["kv_tokens"] = total_kv
    except Exception:
        pass

    return data

async def _fetch_qdrant_stats(client: httpx.AsyncClient) -> Dict[str, Any]:
    info: Dict[str, Any] = {"online": False, "collections": 0, "total_points": 0, "details": []}
    try:
        resp = await client.get(f"{QDRANT_URL}/collections", timeout=1.5)
        if resp.status_code != 200:
            return info
        cols = resp.json().get("result", {}).get("collections", [])
        info["online"] = True
        info["collections"] = len(cols)
        total_pts = 0
        details: List[str] = []
        for c in cols[:6]:
            cname = c.get("name", "")
            if not cname:
                continue
            c_resp = await client.get(f"{QDRANT_URL}/collections/{cname}", timeout=1.0)
            if c_resp.status_code == 200:
                pts = c_resp.json().get("result", {}).get("points_count", 0) or 0
                total_pts += pts
                details.append(f"{cname}: {pts:,}")
        info["total_points"] = total_pts
        info["details"] = details
    except Exception:
        pass
    return info


@router.get("/metrics")
async def get_system_metrics() -> Dict[str, Any]:
    async with httpx.AsyncClient() as client:
        llama_task = _fetch_llama_stats(client)
        qdrant_task = _fetch_qdrant_stats(client)
        probes_task = asyncio.gather(
            _probe_http(client, "llama-cpp-server", f"{LLAMA_URL}/health"),
            _probe_http(client, "llama-cpp-embedding", f"{EMBED_URL}/health"),
            _probe_http(client, "llama-cpp-reranker", f"{RERANK_URL}/health"),
            _probe_http(client, "qdrant-vector-db", f"{QDRANT_URL}/healthz"),
            _probe_http(client, "searxng-search", f"{SEARXNG_URL}/healthz"),
            _probe_http(client, "aria-tts-engine", f"{TTS_URL}/health"),
            _probe_http(client, "kiwix-offline-wiki", f"{KIWIX_URL}/"),
        )
        llama, qdrant, services = await asyncio.gather(llama_task, qdrant_task, probes_task)

    return {
        "timestamp": time.time(),
        "inference": llama,
        "vector_store": qdrant,
        "services": services,
    }
