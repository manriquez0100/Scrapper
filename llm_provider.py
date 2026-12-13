"""LLM Provider - matches ExamenIntegra analyzer.ts pattern exactly (no auth header)"""

import os
import asyncio
import httpx
from abc import ABC, abstractmethod
from typing import List, Dict, Any


class LLMProvider(ABC):
    @abstractmethod
    async def generate(self, messages: List[Dict[str, str]], **kwargs) -> str:
        pass


class LMStudioProvider(LLMProvider):
    """Matches analyzer.ts callAI() pattern exactly - no auth header"""
    
    def __init__(self, base_url: str = None, model: str = None):
        raw_url = base_url or os.getenv("LM_STUDIO_BASE_URL", "http://127.0.0.1:1234/v1")
        if raw_url.endswith("/v1"):
            self.base_url = raw_url[:-3]
        else:
            self.base_url = raw_url.rstrip("/")
        self.chat_url = f"{self.base_url}/v1/chat/completions"
        self.model = model or os.getenv("LM_STUDIO_MODEL", "google/gemma-4-e4b")
        self.timeout_seconds = float(os.getenv("LM_STUDIO_TIMEOUT_SECONDS", "60"))
        self._client: httpx.AsyncClient | None = None
        self._headers = {"Content-Type": "application/json"}
        self._queue = asyncio.Queue(maxsize=100)
        self._worker = None
        self._active_request = None

    def queue_status(self):
        return {"queued": self._queue.qsize(), "processing": self._active_request is not None, "model": self.model}

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=self.timeout_seconds)
        return self._client

    async def generate(self, messages: List[Dict[str, str]], **kwargs) -> str:
        """Cola FIFO compartida: una inferencia activa sin bloquear FastAPI."""
        future = asyncio.get_running_loop().create_future()
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._consume())
        try:
            self._queue.put_nowait((messages, kwargs, future))
        except asyncio.QueueFull:
            raise RuntimeError("La cola de LM Studio está llena. Reintenta en un momento.")
        return await future

    async def _consume(self):
        while True:
            messages, kwargs, future = await self._queue.get()
            try:
                if future.cancelled():
                    continue
                request = asyncio.create_task(self._generate_now(messages, **kwargs))
                self._active_request = request
                def on_cancel(done, task=request):
                    if done.cancelled():
                        task.cancel()
                future.add_done_callback(on_cancel)
                try:
                    result = await request
                    if not future.done():
                        future.set_result(result)
                except asyncio.CancelledError:
                    if not future.done():
                        future.cancel()
                    if asyncio.current_task().cancelling():
                        raise
                except Exception as error:
                    if not future.done():
                        future.set_exception(error)
                finally:
                    future.remove_done_callback(on_cancel)
            finally:
                self._active_request = None
                self._queue.task_done()

    async def _generate_now(self, messages: List[Dict[str, str]], **kwargs) -> str:
        temperature = kwargs.get("temperature", 0.1)
        max_tokens = kwargs.get("max_tokens", 800)
        
        payload = {
            "model": kwargs.get("model", self.model),
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "response_format": {"type": "text"}
        }
        
        client = await self._get_client()
        max_retries = 1
        last_error = None
        
        for attempt in range(max_retries):
            try:
                response = await client.post(
                    self.chat_url,
                    headers=self._headers,
                    json=payload
                )
                
                if not response.is_success:
                    error_text = response.text
                    raise Exception(f"LM Studio API error: {response.status_code} - {error_text}")
                
                data = response.json()
                content = data["choices"][0]["message"].get("content", "")
                return content if isinstance(content, str) else ""
                
            except Exception as e:
                last_error = e
                if attempt < max_retries - 1:
                    await asyncio.sleep(2 ** attempt)  # Exponential backoff
                continue
        
        raise Exception(f"LM Studio API failed after {max_retries} retries: {last_error}")

    async def close(self):
        if self._worker:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None
        while not self._queue.empty():
            _, _, future = self._queue.get_nowait()
            if not future.done():
                future.cancel()
            self._queue.task_done()
        if self._client and not self._client.is_closed:
            await self._client.aclose()


def get_llm_provider() -> LLMProvider:
    return LMStudioProvider()


if __name__ == "__main__":
    import asyncio
    async def test():
        provider = get_llm_provider()
        result = await provider.generate([{"role": "user", "content": "Say hello in Spanish"}])
        print(result)
    asyncio.run(test())
