"""
கரிகாலன் AI (Karikalan AI) — Core Engine v3.2
─────────────────────────────────────────────────────────────────────────────
Fixes over v3.1 (full audit):

  [FIX-1]  Memory stores full prompt, not user query — _infer now receives
           explicit memory_content param for what to store; execute_live_agent_query
           passes user_query to memory, not the full system prompt block.
  [FIX-2]  _cached_collection routing bug — execute_live_agent_query no longer
           blindly reads self._cached_collection for no-URL queries; introduces
           _SINGLE_COLLECTION constant, GitHub/multi-URL use separate constants.
  [FIX-3]  crawl4ai==0.4.248 doesn't exist — see requirements.txt (0.3.74).
  [FIX-4]  asyncio.get_event_loop() deprecated Python 3.10+ — replaced with
           safe asyncio.run() + ThreadPoolExecutor pattern.
  [FIX-5]  SSRF — added socket.getaddrinfo() DNS resolution so domains
           resolving to RFC-1918/loopback are blocked (DNS rebinding fix).
  [FIX-6]  Blind JSON decode choices[0] — replaced with safe _extract_chat_content().
  [FIX-7]  No retry/backoff on 429 — added _retry_with_backoff() for all tiers.
  [FIX-8]  Single global engine, no session isolation — handled in api.py.
  [FIX-9]  GitHub tree recursive=0 → recursive=1 (full tree).
  [FIX-10] context_payload injected without truncation — MAX_CONTEXT_CHARS cap.
  [FIX-11] query_vector_context result not hardened — isinstance guards added.
  [FIX-12] refresh_vector_index batch failures silent — partial failures logged.
  [FIX-13] _InMemoryClient missing list_collections() — added.
  [FIX-14] Memory slice mid-word — _slice_at_word() boundary slicer.
  [FIX-15] Branding: ZeravaneAI references → KarikalanAI in all strings.
"""

import os
import re
import json
import math
import time
import socket
import asyncio
import ipaddress
import requests
import concurrent.futures
from urllib.parse import urlparse
from bs4 import BeautifulSoup

# ── Optional imports ────────────────────────────────────────────────────────

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

try:
    import chromadb
    CHROMADB_AVAILABLE = True
except ImportError:
    CHROMADB_AVAILABLE = False

try:
    from google import genai
    from google.genai import types as genai_types
    GEMINI_AVAILABLE = True
except ImportError:
    GEMINI_AVAILABLE = False


# ═══════════════════════════════════════════════════════════════════════════
# FALLBACK IN-MEMORY VECTOR STORE
# ═══════════════════════════════════════════════════════════════════════════

class _Collection:
    """Lightweight in-memory vector store using word-overlap similarity."""

    def __init__(self, name: str = ""):
        self._name = name
        self._docs: dict = {}

    def add(self, documents, ids, metadatas=None):
        for doc, did in zip(documents, ids):
            self._docs[did] = doc

    def count(self) -> int:
        return len(self._docs)

    def _score(self, query: str, doc: str) -> float:
        q_words = set(query.lower().split())
        d_words = doc.lower().split()
        if not q_words or not d_words:
            return 0.0
        d_freq: dict = {}
        for w in d_words:
            d_freq[w] = d_freq.get(w, 0) + 1
        overlap = sum(d_freq.get(w, 0) for w in q_words)
        return overlap / (math.sqrt(len(q_words)) * math.sqrt(len(d_words)) + 1e-9)

    def query(self, query_texts, n_results: int = 3) -> dict:
        query = query_texts[0] if query_texts else ""
        scored = sorted(
            self._docs.items(),
            key=lambda kv: self._score(query, kv[1]),
            reverse=True,
        )
        top = [doc for _, doc in scored[:n_results]]
        return {"documents": [top]}

    def delete(self):
        self._docs = {}

    def peek(self, limit: int = 1) -> dict:
        items = list(self._docs.values())[:limit]
        return {"documents": [items]}


class _InMemoryClient:
    """
    Drop-in replacement for chromadb.PersistentClient when chromadb is absent.
    [FIX-13] Added list_collections() so health checks work correctly.
    """

    def __init__(self):
        self._collections: dict = {}

    def create_collection(self, name: str, **kwargs) -> _Collection:
        col = _Collection(name)
        self._collections[name] = col
        return col

    def get_or_create_collection(self, name: str, **kwargs) -> _Collection:
        if name not in self._collections:
            self._collections[name] = _Collection(name)
        return self._collections[name]

    def get_collection(self, name: str, **kwargs) -> _Collection:
        if name not in self._collections:
            raise KeyError(f"Collection {name!r} not found")
        return self._collections[name]

    def delete_collection(self, name: str) -> None:
        self._collections.pop(name, None)

    def list_collections(self) -> list:
        return list(self._collections.keys())


# ═══════════════════════════════════════════════════════════════════════════
# CONSTANTS
# ═══════════════════════════════════════════════════════════════════════════

MAX_CONTEXT_CHARS = 12_000   # [FIX-10] hard cap on injected context
MAX_MEMORY_CHARS  = 600      # [FIX-14] per-turn memory snippet cap


# ═══════════════════════════════════════════════════════════════════════════
# KARIKALAN ENGINE
# ═══════════════════════════════════════════════════════════════════════════

class KarikalanEngine:
    """
    கரிகாலன் AI Core Engine v3.2

    LLM Tiers:
        Tier 1 — Gemini 2.5 Flash   (Google AI Studio — primary)
        Tier 2 — Groq llama-3.3-70b (ultra-fast inference — fallback)
        Tier 3 — AI/ML API gpt-4o-mini (last cloud resort)
        Tier 4 — Ollama local       (always-on, zero-cost, offline fallback)

    Scraping Tiers:
        Tier 1 — Crawl4AI            (free, unlimited, LLM-optimised markdown)
        Tier 2 — ScraperAPI          (JS rendering, rotating proxies — optional)
        Tier 3 — Standard requests   (plain HTML fallback)

    Storage:
        Persistent ChromaDB          (survives restarts, stored in ./zeravane_db)
        Fallback: in-memory store    (when chromadb not installed)
    """

    SCRAPER_API_BASE   = "https://api.scraperapi.com"
    MIN_TEXT_LENGTH    = 100
    DB_PATH            = os.path.join(os.path.dirname(__file__), "..", "data", "zeravane_db")

    # [FIX-2] Separate collection constants — no cross-contamination
    _SINGLE_COLLECTION = "karikalan_cache"
    _MULTI_COLLECTION  = "karikalan_multi_url"

    # ── Init ────────────────────────────────────────────────────────────────

    def __init__(self):
        self.gemini_api_key  = self._get_secret("GEMINI_API_KEY") or self._get_secret("GOOGLE_API_KEY")
        self.groq_api_key    = self._get_secret("GROQ_API_KEY",    default="")
        self.aiml_api_key    = self._get_secret("AIML_API_KEY",    default="")
        self.scraper_api_key = self._get_secret("SCRAPER_API_KEY", default="")
        self.github_token    = self._get_secret("GITHUB_TOKEN",    default="")
        self.ollama_base     = self._get_secret("OLLAMA_BASE_URL", default="http://localhost:11434")
        self.ollama_model    = self._get_secret("OLLAMA_MODEL",    default="qwen2.5-coder:7b")

        self.gemini_enabled  = bool(self.gemini_api_key) and GEMINI_AVAILABLE
        self.groq_enabled    = bool(self.groq_api_key)
        self.aiml_enabled    = bool(self.aiml_api_key)
        self.scraper_enabled = bool(self.scraper_api_key)
        self.ollama_enabled  = self._check_ollama()

        self.client     = None
        self.model_name = "gemini-2.5-flash"
        if self.gemini_enabled:
            try:
                self.client = genai.Client(api_key=self.gemini_api_key)
            except Exception as e:
                print(f"[KarikalanEngine] Gemini init error: {e}")
                self.gemini_enabled = False

        self.chroma_client      = self._init_chroma()
        self._cached_url        = None
        # [FIX-2] _cached_collection only tracks the SINGLE-URL cache
        self._cached_collection = self._SINGLE_COLLECTION

        self.conversation_memory: list = []
        self.max_memory_turns    = 10

    # ── Secret resolution ───────────────────────────────────────────────────

    def _get_secret(self, key: str, default=None):
        try:
            import streamlit as st
            if hasattr(st, "secrets") and key in st.secrets:
                return st.secrets[key]
        except Exception:
            pass
        return os.environ.get(key) or default

    # ── ChromaDB ────────────────────────────────────────────────────────────

    def _init_chroma(self):
        if CHROMADB_AVAILABLE:
            try:
                os.makedirs(self.DB_PATH, exist_ok=True)
                client = chromadb.PersistentClient(path=self.DB_PATH)
                print(f"[KarikalanEngine] ✅ Persistent ChromaDB at {self.DB_PATH}")
                return client
            except Exception as e:
                print(f"[KarikalanEngine] ChromaDB init failed, using in-memory fallback: {e}")
        else:
            print("[KarikalanEngine] chromadb not installed — using in-memory vector store")
        return _InMemoryClient()

    # ── Ollama health ───────────────────────────────────────────────────────

    def _check_ollama(self) -> bool:
        try:
            r = requests.get(
                f"{self._get_secret('OLLAMA_BASE_URL', 'http://localhost:11434')}/api/tags",
                timeout=3,
            )
            return r.status_code == 200
        except Exception:
            return False

    # ── SSRF — DNS-aware [FIX-5] ───────────────────────────────────────────

    @staticmethod
    def _is_safe_url(url: str) -> bool:
        """
        [FIX-5] Full DNS resolution before safety check.
        Blocks domains that resolve to RFC-1918/loopback addresses (DNS rebinding).
        Previously only caught raw IP strings in the URL itself.
        """
        try:
            parsed = urlparse(url)
            if parsed.scheme not in ("http", "https"):
                return False
            hostname = parsed.hostname
            if not hostname:
                return False
            if hostname.lower() in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
                return False

            # Resolve ALL addresses the hostname maps to
            try:
                addr_infos = socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
            except socket.gaierror:
                return False  # unresolvable = unsafe

            for _family, _type, _proto, _canonname, sockaddr in addr_infos:
                raw_ip = sockaddr[0]
                try:
                    ip = ipaddress.ip_address(raw_ip)
                    if (ip.is_private or ip.is_loopback or ip.is_link_local
                            or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
                        return False
                except ValueError:
                    return False

            return True
        except Exception:
            return False

    # ── Retry with exponential backoff [FIX-7] ─────────────────────────────

    @staticmethod
    def _retry_with_backoff(fn, max_retries: int = 3, base_delay: float = 1.0):
        """[FIX-7] Retry fn() up to max_retries times on 429/rate-limit errors."""
        delay = base_delay
        last_err = ""
        for attempt in range(max_retries):
            try:
                return fn(), None
            except Exception as e:
                last_err = str(e)
                err_lower = last_err.lower()
                is_rate_limit = (
                    "429" in last_err or "rate limit" in err_lower
                    or "quota" in err_lower or "resource_exhausted" in err_lower
                )
                if is_rate_limit and attempt < max_retries - 1:
                    time.sleep(delay)
                    delay *= 2
                else:
                    break
        return None, last_err

    # ── Safe JSON extraction [FIX-6] ───────────────────────────────────────

    @staticmethod
    def _extract_chat_content(resp_json: dict) -> str:
        """[FIX-6] Safe extraction from OpenAI-compatible response."""
        try:
            choices = resp_json.get("choices") or []
            if not choices:
                err = resp_json.get("error", {})
                return f"API error: {err.get('message', err) if isinstance(err, dict) else err}"
            return choices[0].get("message", {}).get("content", "")
        except (KeyError, IndexError, TypeError, AttributeError) as e:
            return f"Response parse error: {e}"

    # ── Context truncation [FIX-10] ────────────────────────────────────────

    @staticmethod
    def _truncate(text: str, max_chars: int = MAX_CONTEXT_CHARS) -> str:
        """[FIX-10] Hard cap on injected context to prevent token overflow."""
        if not text or len(text) <= max_chars:
            return text
        return text[:max_chars] + "\n[... truncated ...]"

    # ── Word-boundary memory slice [FIX-14] ────────────────────────────────

    @staticmethod
    def _slice_at_word(text: str, max_chars: int = MAX_MEMORY_CHARS) -> str:
        """[FIX-14] Slice at word boundary, not mid-character."""
        if len(text) <= max_chars:
            return text
        boundary = text.rfind(" ", 0, max_chars)
        return (text[:boundary] + "…") if boundary > 0 else (text[:max_chars] + "…")

    # ══════════════════════════════════════════════════════════════════════
    # SCRAPING — 3-Tier
    # ══════════════════════════════════════════════════════════════════════

    def _scrape_crawl4ai(self, url: str) -> str:
        """
        Tier 1 — Crawl4AI AsyncWebCrawler.
        [FIX-4] asyncio.get_event_loop() removed — deprecated Python 3.10+.
        Uses asyncio.run() directly; falls back to ThreadPoolExecutor only
        when a loop is already running (Streamlit context).
        """
        if not self._is_safe_url(url):
            return "Error: URL failed SSRF safety check"
        try:
            from crawl4ai import AsyncWebCrawler

            async def _crawl():
                async with AsyncWebCrawler() as crawler:
                    result = await crawler.arun(url=url)
                    if result.success and result.markdown:
                        return result.markdown[:500_000]
                    return f"Crawl4AI_Error: {getattr(result, 'error_message', 'unknown error')}"

            try:
                # [FIX-4] Check if a loop is already running (Streamlit/Jupyter)
                loop = asyncio._get_running_loop()  # None if no running loop
                if loop is not None:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                        future = pool.submit(lambda: asyncio.run(_crawl()))
                        return future.result(timeout=60)
                else:
                    return asyncio.run(_crawl())
            except RuntimeError:
                # Absolute fallback
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(lambda: asyncio.run(_crawl()))
                    return future.result(timeout=60)

        except ImportError:
            return "Crawl4AI_Error: crawl4ai not installed"
        except Exception as e:
            return f"Crawl4AI_Error: {e}"

    def _scrape_scraper_api(self, url: str) -> str:
        """Tier 2 — ScraperAPI (JS rendering, rotating proxies)."""
        if not self._is_safe_url(url):
            return "Error: URL failed SSRF safety check"
        try:
            params = {
                "api_key": self.scraper_api_key,
                "url": url,
                "render": "true",
                "country_code": "us",
            }
            response = requests.get(self.SCRAPER_API_BASE, params=params, timeout=60, stream=True)
            content = b""
            for chunk in response.iter_content(chunk_size=8192):
                content += chunk
                if len(content) > 2 * 1024 * 1024:
                    break
            if response.status_code == 200:
                soup = BeautifulSoup(content.decode("utf-8", errors="ignore"), "html.parser")
                for el in soup(["script", "style", "nav", "footer", "header", "noscript"]):
                    el.extract()
                return re.sub(r"\s+", " ", soup.get_text(separator=" ")).strip()
            return f"Error: ScraperAPI status {response.status_code}"
        except Exception as e:
            return f"ScraperAPI_Error: {e}"

    def _scrape_requests(self, url: str) -> str:
        """Tier 3 — Standard requests (plain HTML fallback)."""
        if not self._is_safe_url(url):
            return "Error: URL failed SSRF safety check"
        try:
            headers = {"User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )}
            response = requests.get(url, headers=headers, timeout=15, stream=True)
            content = b""
            for chunk in response.iter_content(chunk_size=8192):
                content += chunk
                if len(content) > 2 * 1024 * 1024:
                    break
            if response.status_code != 200:
                return f"Error: status {response.status_code}"
            soup = BeautifulSoup(content.decode("utf-8", errors="ignore"), "html.parser")
            for el in soup(["script", "style", "nav", "footer", "header", "noscript"]):
                el.extract()
            return re.sub(r"\s+", " ", soup.get_text(separator=" ")).strip()
        except Exception as e:
            return f"Requests_Error: {e}"

    def scrape_live_url(self, url: str) -> tuple:
        """3-Tier resilient scraping. Returns: (text, method_label)"""
        _err = ("Error:", "Crawl4AI_Error:", "ScraperAPI_Error:", "Requests_Error:")

        result = self._scrape_crawl4ai(url)
        if result and len(result) >= self.MIN_TEXT_LENGTH and not any(result.startswith(p) for p in _err):
            return result, "🟢 Crawl4AI (Free · Unlimited)"

        if self.scraper_enabled:
            result = self._scrape_scraper_api(url)
            if result and len(result) >= self.MIN_TEXT_LENGTH and not any(result.startswith(p) for p in _err):
                return result, "🔵 ScraperAPI (JS Rendering · Proxies)"

        result = self._scrape_requests(url)
        return result, "⚪ Standard Requests (Plain HTML)"

    # ══════════════════════════════════════════════════════════════════════
    # RAG HELPERS
    # ══════════════════════════════════════════════════════════════════════

    def chunk_text(self, text: str, max_chars: int = 3000, overlap: int = 400) -> list:
        """Split text into overlapping chunks at paragraph/sentence boundaries."""
        if len(text) <= max_chars:
            return [text]
        chunks, start = [], 0
        while start < len(text):
            end = min(start + max_chars, len(text))
            if end < len(text):
                for sep in ("\n\n", "\n", ". ", " "):
                    pos = text.rfind(sep, start + max_chars // 2, end)
                    if pos != -1:
                        end = pos + len(sep)
                        break
            chunks.append(text[start:end])
            if end >= len(text):
                break
            start = end - overlap
        return chunks

    def refresh_vector_index(self, collection_name: str, text_chunks: list) -> bool:
        """
        Wipe and rebuild a ChromaDB collection.
        [FIX-12] Batch failures are logged per-batch; remaining batches continue.
        """
        try:
            try:
                self.chroma_client.delete_collection(name=collection_name)
            except Exception:
                pass
            collection = self.chroma_client.get_or_create_collection(name=collection_name)
            batch_size = 100
            total_indexed = 0
            for i in range(0, len(text_chunks), batch_size):
                batch = text_chunks[i:i + batch_size]
                try:
                    collection.add(
                        documents=batch,
                        ids=[f"chunk_{i + j}" for j in range(len(batch))],
                        metadatas=[{"index": i + j} for j in range(len(batch))],
                    )
                    total_indexed += len(batch)
                except Exception as batch_err:
                    print(f"[KarikalanEngine] Batch {i}–{i+len(batch)} index error: {batch_err}")
            return total_indexed > 0
        except Exception as e:
            print(f"[KarikalanEngine] Vector index error: {e}")
            return False

    def query_vector_context(self, collection_name: str, query: str, n_results: int = 4) -> str:
        """
        Retrieve top-N relevant chunks from a collection.
        [FIX-11] Hardened against unexpected ChromaDB result shapes.
        """
        try:
            collection = self.chroma_client.get_collection(name=collection_name)
            available = collection.count()
            if available == 0:
                return ""
            n = min(n_results, available)
            results = collection.query(query_texts=[query], n_results=n)
            docs = []
            # [FIX-11] Guard against None, non-list, non-string shapes
            raw = results.get("documents") if isinstance(results, dict) else None
            if raw and isinstance(raw, list):
                for sublist in raw:
                    if isinstance(sublist, list):
                        docs.extend([d for d in sublist if isinstance(d, str)])
            return "\n\n---\n\n".join(docs)
        except Exception as e:
            print(f"[KarikalanEngine] Vector query error: {e}")
            return ""

    # ══════════════════════════════════════════════════════════════════════
    # CONVERSATION MEMORY
    # ══════════════════════════════════════════════════════════════════════

    def add_to_memory(self, role: str, content: str):
        """[FIX-14] Stores word-boundary-sliced snippet, not full prompt."""
        self.conversation_memory.append({
            "role": role,
            "content": self._slice_at_word(content, MAX_MEMORY_CHARS),
        })
        max_msgs = self.max_memory_turns * 2
        if len(self.conversation_memory) > max_msgs:
            self.conversation_memory = self.conversation_memory[-max_msgs:]

    def get_memory_context(self, exclude_last_n: int = 0) -> str:
        """Format conversation history for prompt injection."""
        history = self.conversation_memory
        if exclude_last_n > 0:
            history = history[:-exclude_last_n]
        if not history:
            return ""
        lines = []
        for msg in history:
            role_label = "User" if msg["role"] == "user" else "Assistant"
            lines.append(f"{role_label}: {msg['content']}")
        return "\n".join(lines)

    def clear_memory(self):
        self.conversation_memory = []

    # ══════════════════════════════════════════════════════════════════════
    # 4-TIER LLM INFERENCE
    # ══════════════════════════════════════════════════════════════════════

    def _infer(
        self,
        system_instruction: str,
        prompt: str,
        use_memory: bool = False,
        memory_content: str = None,
    ) -> tuple:
        """
        4-Tier LLM Fallback with retry, safe JSON decode, and corrected memory.

        [FIX-1] memory_content param: the caller passes the clean user-facing
        text to store in memory (e.g. user_query), NOT the full engineered
        prompt which contains system context, scraped URLs, etc.
        If memory_content is None, prompt is stored (safe for direct callers).

        [FIX-7] All cloud tiers wrapped with _retry_with_backoff for 429s.
        [FIX-6] Groq/AIML use _extract_chat_content() — no blind dict access.

        Returns: (response_text, model_label)
        """
        # [FIX-1] Store the clean user query, not the engineered prompt
        store_content = memory_content if memory_content is not None else prompt
        if use_memory:
            self.add_to_memory("user", store_content)

        last_error = "No providers configured"

        # ── Tier 1 — Gemini ────────────────────────────────────────────
        if self.gemini_enabled and self.client:
            def _call_gemini():
                mem = self.get_memory_context(exclude_last_n=1) if use_memory else ""
                memory_prefix = (
                    f"=== CONVERSATION HISTORY ===\n{mem}\n\n=== CURRENT QUERY ===\n"
                    if mem else ""
                )
                response = self.client.models.generate_content(
                    model=self.model_name,
                    contents=memory_prefix + prompt,
                    config=genai_types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        temperature=0.2,
                    ),
                )
                return response.text

            text, err = self._retry_with_backoff(_call_gemini)
            if text is not None:
                if use_memory:
                    self.add_to_memory("assistant", text)
                return text, "⚡ Gemini 2.5 Flash"
            last_error = err

        # ── Tier 2 — Groq ──────────────────────────────────────────────
        if self.groq_enabled:
            def _call_groq():
                groq_msgs = [{"role": "system", "content": system_instruction}]
                if use_memory:
                    groq_msgs.extend(self.conversation_memory[:-1])
                groq_msgs.append({"role": "user", "content": prompt})
                resp = requests.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {self.groq_api_key}",
                             "Content-Type": "application/json"},
                    json={"model": "llama-3.3-70b-versatile", "messages": groq_msgs,
                          "temperature": 0.2, "max_tokens": 4096},
                    timeout=45,
                )
                if resp.status_code == 429:
                    raise Exception(f"429 rate limit: {resp.text[:200]}")
                if resp.status_code != 200:
                    raise Exception(f"Groq HTTP {resp.status_code}: {resp.text[:200]}")
                content = self._extract_chat_content(resp.json())  # [FIX-6]
                if not content:
                    raise Exception("Groq returned empty content")
                return content

            text, err = self._retry_with_backoff(_call_groq)
            if text is not None:
                if use_memory:
                    self.add_to_memory("assistant", text)
                return text, "🟣 Groq (llama-3.3-70b)"
            last_error = err

        # ── Tier 3 — AI/ML API ─────────────────────────────────────────
        if self.aiml_enabled:
            def _call_aiml():
                aiml_msgs = [{"role": "system", "content": system_instruction}]
                if use_memory:
                    aiml_msgs.extend(self.conversation_memory[:-1])
                aiml_msgs.append({"role": "user", "content": prompt})
                resp = requests.post(
                    "https://api.aimlapi.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {self.aiml_api_key}",
                             "Content-Type": "application/json"},
                    json={"model": "gpt-4o-mini", "messages": aiml_msgs,
                          "temperature": 0.2, "max_tokens": 4096},
                    timeout=45,
                )
                if resp.status_code == 429:
                    raise Exception(f"429 rate limit: {resp.text[:200]}")
                if resp.status_code != 200:
                    raise Exception(f"AI/ML API HTTP {resp.status_code}: {resp.text[:200]}")
                content = self._extract_chat_content(resp.json())  # [FIX-6]
                if not content:
                    raise Exception("AI/ML API returned empty content")
                return content

            text, err = self._retry_with_backoff(_call_aiml)
            if text is not None:
                if use_memory:
                    self.add_to_memory("assistant", text)
                return text, "🔶 AI/ML API (gpt-4o-mini)"
            last_error = err

        # ── Tier 4 — Ollama (local, always-on) ─────────────────────────
        if self.ollama_enabled:
            try:
                ollama_prompt = f"System: {system_instruction}\n\n"
                if use_memory and self.conversation_memory:
                    mem = self.get_memory_context(exclude_last_n=1)
                    if mem:
                        ollama_prompt += f"Conversation history:\n{mem}\n\n"
                ollama_prompt += f"User: {prompt}\n\nAssistant:"
                resp = requests.post(
                    f"{self.ollama_base}/api/generate",
                    json={"model": self.ollama_model, "prompt": ollama_prompt,
                          "stream": False, "options": {"temperature": 0.2, "num_predict": 4096}},
                    timeout=120,
                )
                if resp.status_code == 200:
                    text = resp.json().get("response", "")
                    if use_memory:
                        self.add_to_memory("assistant", text)
                    return text, f"🖥️ Ollama ({self.ollama_model}) [Local]"
                last_error = f"Ollama HTTP {resp.status_code}"
            except Exception as e:
                last_error = str(e)

        # Clean up orphaned user memory entry if all tiers failed
        if use_memory and self.conversation_memory and self.conversation_memory[-1]["role"] == "user":
            self.conversation_memory.pop()

        return f"❌ All LLM tiers failed. Last error: {last_error}", "❌ All Failed"

    # ══════════════════════════════════════════════════════════════════════
    # CAPABILITY 1 — MULTI-URL SCRAPING
    # ══════════════════════════════════════════════════════════════════════

    def scrape_multiple_urls(self, urls: list) -> tuple:
        """
        Scrape multiple URLs into unified RAG index.
        [FIX-2] Uses _MULTI_COLLECTION — never overwrites the single-URL cache.
        """
        merged_chunks = []
        summary = []
        _err = ("Error:", "Crawl4AI_Error:", "ScraperAPI_Error:", "Requests_Error:")

        for url in urls:
            url = url.strip()
            if not url:
                continue
            raw, method = self.scrape_live_url(url)
            ok = raw and len(raw) >= self.MIN_TEXT_LENGTH and not any(raw.startswith(p) for p in _err)
            if ok:
                raw_chunks = self.chunk_text(raw)
                for chunk in raw_chunks:
                    merged_chunks.append(f"[SOURCE: {url}]\n{chunk}")
                summary.append(f"✅ {url} — {method} ({len(raw_chunks)} chunks)")
            else:
                summary.append(f"❌ {url} — Failed: {raw[:80]}")

        if merged_chunks:
            self.refresh_vector_index(
                collection_name=self._MULTI_COLLECTION,
                text_chunks=merged_chunks,
            )
            # [FIX-2] Do NOT touch _cached_url or _cached_collection here

        return merged_chunks, "\n".join(summary)

    # ══════════════════════════════════════════════════════════════════════
    # CAPABILITY 2 — GITHUB REPO ANALYZER
    # ══════════════════════════════════════════════════════════════════════

    def analyze_github_repo(self, github_url: str) -> tuple:
        """Analyze a public GitHub repository."""
        try:
            match = re.search(r"github\.com/([^/]+)/([^/?\s#]+)", github_url)
            if not match:
                return "Invalid GitHub URL format.", {}

            owner, repo = match.group(1), match.group(2).rstrip("/")
            api_base = f"https://api.github.com/repos/{owner}/{repo}"
            headers = {"Accept": "application/vnd.github.v3+json", "User-Agent": "KarikalanAI/3.2"}
            if self.github_token:
                headers["Authorization"] = f"Bearer {self.github_token}"

            meta_resp = requests.get(api_base, headers=headers, timeout=15)
            metadata = {}
            if meta_resp.status_code == 200:
                meta = meta_resp.json()
                metadata = {
                    "name":           meta.get("full_name", ""),
                    "description":    meta.get("description", "No description"),
                    "language":       meta.get("language", "Unknown"),
                    "stars":          meta.get("stargazers_count", 0),
                    "forks":          meta.get("forks_count", 0),
                    "open_issues":    meta.get("open_issues_count", 0),
                    "topics":         meta.get("topics", []),
                    "default_branch": meta.get("default_branch", "main"),
                    "license":        (meta.get("license") or {}).get("name", "N/A"),
                    "updated_at":     meta.get("updated_at", "N/A"),
                }

            branch = metadata.get("default_branch", "main")

            readme_content = ""
            readme_resp = requests.get(
                f"{api_base}/readme",
                headers={**headers, "Accept": "application/vnd.github.v3.raw"},
                timeout=15,
            )
            if readme_resp.status_code == 200:
                readme_content = readme_resp.text[:10000]

            # [FIX-9] recursive=1 for full tree; [FIX-15] type guard on items
            tree_content = ""
            tree_resp = requests.get(
                f"{api_base}/git/trees/{branch}?recursive=1",
                headers=headers, timeout=15,
            )
            if tree_resp.status_code == 200:
                tree_data = tree_resp.json().get("tree", [])
                files = [
                    item["path"] for item in tree_data
                    if isinstance(item, dict) and item.get("type") == "blob"
                ][:150]
                tree_content = "\n".join(files)

            combined = (
                f"=== GITHUB REPO: {owner}/{repo} ===\n"
                f"Description: {metadata.get('description', 'N/A')}\n"
                f"Language: {metadata.get('language', 'N/A')}\n"
                f"Stars: {metadata.get('stars', 0):,} | Forks: {metadata.get('forks', 0):,}\n"
                f"Open Issues: {metadata.get('open_issues', 0)}\n"
                f"License: {metadata.get('license', 'N/A')}\n"
                f"Last Updated: {metadata.get('updated_at', 'N/A')}\n"
                f"Topics: {', '.join(metadata.get('topics', []))}\n\n"
                f"=== README ===\n{readme_content}\n\n"
                f"=== FILE TREE ===\n{tree_content}\n"
            )

            chunks = self.chunk_text(combined)
            self.refresh_vector_index(collection_name="karikalan_github", text_chunks=chunks)
            # [FIX-2] GitHub analysis does NOT change _cached_collection
            # so single-URL chat queries still hit _SINGLE_COLLECTION

            return combined, metadata

        except Exception as e:
            return f"GitHub_Error: {e}", {}

    # ══════════════════════════════════════════════════════════════════════
    # CAPABILITY 3 — TECH STACK DETECTION
    # ══════════════════════════════════════════════════════════════════════

    def detect_tech_stack(self, scraped_content: str, target_url: str = "") -> str:
        if not scraped_content or len(scraped_content) < 50:
            return "Insufficient content to detect tech stack."

        system_instruction = (
            "You are கரிகாலன் AI (Karikalan AI)'s tech stack detection engine. "
            "Analyze web content and identify the full technology stack with HIGH accuracy. "
            "Structure your response with: 🎨 Frontend | 🔧 Backend | 🗄️ Database | "
            "🚀 Deployment | 📦 Package Manager | 🎨 Styling | 🔗 APIs & Integrations | 🛠️ DevOps\n"
            "Rate each: [High/Medium/Low confidence]. Only list what you can infer."
        )
        prompt = (
            f"Target URL: {target_url or 'Not provided'}\n\n"
            f"=== SCRAPED CONTENT ===\n"
            f"{self._truncate(scraped_content, 5000)}\n\n"
            "Detect and report the complete technology stack."
        )
        result, _ = self._infer(system_instruction, prompt)
        return result

    # ══════════════════════════════════════════════════════════════════════
    # CAPABILITY 4 — CODE GENERATION FROM DOCS
    # ══════════════════════════════════════════════════════════════════════

    def generate_code_from_docs(self, docs_url: str, generation_request: str,
                                 language: str = "Python") -> tuple:
        _err = ("Error:", "Crawl4AI_Error:", "ScraperAPI_Error:", "Requests_Error:")
        raw_docs, scrape_method = self.scrape_live_url(docs_url)
        scrape_ok = (raw_docs and len(raw_docs) >= self.MIN_TEXT_LENGTH
                     and not any(raw_docs.startswith(p) for p in _err))

        if scrape_ok:
            chunks = self.chunk_text(raw_docs)
            self.refresh_vector_index(collection_name="karikalan_codegen", text_chunks=chunks)
            context = self.query_vector_context(
                collection_name="karikalan_codegen", query=generation_request, n_results=5
            )
        else:
            context = f"[Scraping failed: {raw_docs[:100]}]\nUsing training knowledge."

        system_instruction = (
            f"You are கரிகாலன் AI (Karikalan AI)'s code generation engine. "
            f"Generate production-ready {language} code from the provided documentation. "
            f"Requirements: error handling, type hints, clear docstrings, real-world patterns. "
            f"Return ONLY clean, runnable code with inline comments and a usage example."
        )
        prompt = (
            f"Documentation Source: {docs_url}\n"
            f"Target Language: {language}\n"
            f"Generation Request: {generation_request}\n\n"
            f"=== LIVE DOCUMENTATION CONTEXT ===\n"
            f"{self._truncate(context, 8000)}\n\n"
            f"Generate the {language} code now."
        )
        code, model_used = self._infer(system_instruction, prompt)
        return code, scrape_method, model_used

    # ══════════════════════════════════════════════════════════════════════
    # MAIN RAG PIPELINE
    # ══════════════════════════════════════════════════════════════════════

    def execute_live_agent_query(
        self,
        user_query: str,
        target_url: str = None,
        force_rescrape: bool = False,
        use_memory: bool = True,
    ) -> tuple:
        """
        Full RAG pipeline: 3-tier scraping + 4-tier LLM + conversation memory.

        [FIX-1] Passes user_query as memory_content to _infer — the clean
                user question is stored in memory, not the full prompt block.
        [FIX-2] No URL = no RAG lookup at all; never blindly queries whatever
                collection was last used by GitHub or multi-URL flows.
        [FIX-10] context_payload truncated before prompt injection.
        """
        context_payload = ""
        scrape_method   = "N/A"
        _err = ("Error:", "Crawl4AI_Error:", "ScraperAPI_Error:", "Requests_Error:")

        # ── Scrape if URL provided ─────────────────────────────────────
        if target_url:
            # [FIX-2] Always use _SINGLE_COLLECTION for URL-based queries
            collection_id = self._SINGLE_COLLECTION
            url_changed = target_url != self._cached_url
            if url_changed or force_rescrape:
                raw_web_data, scrape_method = self.scrape_live_url(target_url)
                scrape_ok = (
                    raw_web_data and len(raw_web_data) >= self.MIN_TEXT_LENGTH
                    and not any(raw_web_data.startswith(p) for p in _err)
                )
                if scrape_ok:
                    data_chunks = self.chunk_text(raw_web_data)
                    indexed = self.refresh_vector_index(
                        collection_name=collection_id, text_chunks=data_chunks
                    )
                    if indexed:
                        self._cached_url = target_url
                        context_payload  = self.query_vector_context(
                            collection_name=collection_id, query=user_query
                        )
                    else:
                        context_payload = "[Indexing Error]"
                else:
                    context_payload = f"[Scraping failed: {raw_web_data[:150]}]"
            else:
                scrape_method   = "✅ Cache Hit (URL unchanged)"
                context_payload = self.query_vector_context(
                    collection_name=collection_id, query=user_query
                )

        web_context_available = (
            target_url
            and context_payload
            and not context_payload.startswith("[")
        )

        # ── Build system instruction ───────────────────────────────────
        if web_context_available:
            system_instruction = (
                "You are கரிகாலன் AI (Karikalan AI) v3.2, an advanced real-time "
                "web-aware developer agent. Analyse the live web documentation provided "
                "to answer the developer's query with precision. Prioritise live context "
                "over training knowledge. Provide clean, production-ready code solutions. "
                "Cite documentation sources when drawing from the provided context."
            )
        elif target_url:
            system_instruction = (
                f"You are கரிகாலன் AI (Karikalan AI) v3.2. The user provided URL: {target_url}. "
                "Scraping failed — answer using training knowledge. "
                "Be transparent about the data source."
            )
        else:
            system_instruction = (
                "You are கரிகாலன் AI (Karikalan AI) v3.2, a premium full-stack "
                "programming assistant with expert-level knowledge across all major "
                "languages, frameworks, and architectures. Provide precise, "
                "production-ready solutions with best-practice patterns, thorough "
                "error handling, and clear explanations."
            )

        fallback_context = (
            f"URL scraping unavailable for {target_url}. Using training knowledge."
            if target_url else "No web documentation retrieved — using base model knowledge."
        )

        # [FIX-10] Truncate context before injection
        safe_context = self._truncate(
            context_payload if context_payload else fallback_context
        )

        prompt = (
            f"--- SYSTEM OVERVIEW ---\n"
            f"Karikalan AI Version: 3.2\n"
            f"Scrape Method: {scrape_method}\n"
            f"Target URL: {target_url or 'None'}\n"
            f"Context Available: {'Yes' if web_context_available else 'No'}\n"
            f"Memory Turns: {len(self.conversation_memory) // 2}\n\n"
            f"--- LIVE WEB DOCUMENTATION ---\n"
            f"{safe_context}\n\n"
            f"--- DEVELOPER QUERY ---\n"
            f"{user_query}\n"
        )

        # [FIX-1] memory_content=user_query so only the clean question is stored
        response_text, model_used = self._infer(
            system_instruction, prompt,
            use_memory=use_memory,
            memory_content=user_query,
        )
        return response_text, context_payload, scrape_method, model_used
