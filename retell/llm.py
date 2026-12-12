"""
LLM operations for Omni AI using OpenAI.
"""
import json
import httpx
from typing import Optional

try:
    from .config import (
        OPENAI_API_KEY,
        OPENAI_TIMEOUT,
        MAX_TOKENS,
        logger
    )
except ImportError:
    from config import (
        OPENAI_API_KEY,
        OPENAI_TIMEOUT,
        MAX_TOKENS,
        logger
    )

# Shared HTTP client for connection pooling
_http_client: Optional[httpx.AsyncClient] = None


async def get_http_client() -> httpx.AsyncClient:
    """Get or create shared async HTTP client."""
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(timeout=OPENAI_TIMEOUT)
    return _http_client


async def close_http_client():
    """Close the shared HTTP client (call on shutdown)."""
    global _http_client
    if _http_client and not _http_client.is_closed:
        await _http_client.aclose()
        _http_client = None


async def generate_response(messages: list) -> str:
    """Non-streaming text reply for the chat endpoint (no tools)."""
    return (await chat_completion(messages))["content"]


async def chat_completion(messages: list, tools: Optional[list] = None, tool_choice: str = "auto") -> dict:
    """
    One non-streaming chat completion. Returns the assistant message as OpenAI
    sends it: {"role", "content", "tool_calls"?}. With tools, the model may
    answer with tool_calls instead of text (design 4).

    Args:
        messages: List of OpenAI-format messages
        tools: Optional OpenAI tool schemas
        tool_choice: "auto" (model decides) or "none" (must answer with text)

    Returns:
        The assistant message dict

    Raises:
        RuntimeError: If API key not set or API call fails
    """
    if not OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY is not set")

    client = await get_http_client()

    headers = {
        "Authorization": f"Bearer {OPENAI_API_KEY}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": "gpt-4o",
        "messages": messages,
        "max_tokens": MAX_TOKENS
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = tool_choice

    try:
        res = await client.post(
            "https://api.openai.com/v1/chat/completions",
            headers=headers,
            json=payload,
            timeout=OPENAI_TIMEOUT
        )
    except httpx.TimeoutException:
        raise RuntimeError("OpenAI API request timed out")
    except httpx.RequestError as e:
        raise RuntimeError(f"OpenAI API request failed: {e}")

    try:
        data = res.json()
    except Exception:
        raise RuntimeError(f"OpenAI returned non-JSON response (HTTP {res.status_code})")

    if res.status_code >= 400:
        err = data.get("error") if isinstance(data, dict) else None
        msg = err.get("message") if isinstance(err, dict) else str(data)
        raise RuntimeError(f"OpenAI API error (HTTP {res.status_code}): {msg}")

    choices = data.get("choices") if isinstance(data, dict) else None
    if not choices:
        raise RuntimeError(f"OpenAI response missing choices: {data}")

    return choices[0]["message"]


async def generate_response_streaming(messages: list, ws, response_id: int) -> str:
    """
    Streaming response generation for Retell Custom LLM.
    Streams tokens directly to the WebSocket and returns the full response.

    Args:
        messages: List of OpenAI-format messages
        ws: WebSocket connection to stream to
        response_id: Retell response ID for correlation

    Returns:
        Full generated response text

    Raises:
        RuntimeError: If API key not set or API call fails
    """
    async def send(text: str):
        await ws.send_str(json.dumps({
            "response_type": "response",
            "response_id": response_id,
            "content": text,
            "content_complete": False
        }))

    msg = await stream_completion(messages, on_text=send)

    # Send completion signal to Retell
    await ws.send_str(json.dumps({
        "response_type": "response",
        "response_id": response_id,
        "content": "",
        "content_complete": True
    }))

    return msg["content"] or ""


async def stream_completion(messages: list, on_text, tools: Optional[list] = None,
                            tool_choice: str = "auto") -> dict:
    """
    One streaming chat completion. Text goes to `await on_text(chunk)` as it
    arrives. Tool calls arrive in fragments, keyed by index: they are joined
    and returned, never passed to on_text, so they can't be spoken.

    Returns the same assistant message dict as chat_completion.
    """
    if not OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY is not set")

    headers = {
        "Authorization": f"Bearer {OPENAI_API_KEY}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": "gpt-4o",
        "messages": messages,
        "max_tokens": MAX_TOKENS,
        "stream": True
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = tool_choice

    full_response = ""
    tool_calls: dict = {}  # index -> tool call being assembled

    # Use a fresh client for streaming to avoid connection issues
    async with httpx.AsyncClient() as client:
        try:
            async with client.stream(
                "POST",
                "https://api.openai.com/v1/chat/completions",
                headers=headers,
                json=payload,
                timeout=OPENAI_TIMEOUT
            ) as res:
                if res.status_code >= 400:
                    error_body = await res.aread()
                    raise RuntimeError(f"OpenAI API error (HTTP {res.status_code}): {error_body.decode()}")

                async for line in res.aiter_lines():
                    if not line:
                        continue
                    if not line.startswith("data: "):
                        continue

                    data_str = line[6:]  # Remove "data: " prefix
                    if data_str == "[DONE]":
                        break

                    try:
                        data = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    delta = (data.get("choices") or [{}])[0].get("delta") or {}
                    for part in delta.get("tool_calls") or []:
                        call = tool_calls.setdefault(part["index"], {
                            "id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                        call["id"] = part.get("id") or call["id"]
                        fn = part.get("function") or {}
                        call["function"]["name"] += fn.get("name") or ""
                        call["function"]["arguments"] += fn.get("arguments") or ""
                    content = delta.get("content")
                    if content:
                        full_response += content
                        await on_text(content)

        except httpx.TimeoutException:
            raise RuntimeError("OpenAI streaming request timed out")
        except httpx.RequestError as e:
            raise RuntimeError(f"OpenAI streaming request failed: {e}")

    msg = {"role": "assistant", "content": full_response or None}
    if tool_calls:
        msg["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
    return msg
