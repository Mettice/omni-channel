"""
Omni AI - Multi-Channel Customer Support Server

Main entry point for the aiohttp server with HTTP and WebSocket endpoints.
"""
import json
import asyncio
import contextlib
import hmac
import os
import re
import sys
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from aiohttp import web
import aiohttp

# Support both package and direct execution
try:
    from . import sessions
    from .config import (
        LLM_WS_SECRET,
        SESSION_SECRET,
        SESSION_TTL_SECONDS,
        TRUSTED_PROXY_HOPS,
        ADMIN_API_KEY,
        ALLOWED_ORIGINS,
        DOMAIN,
        KB_ENABLED,
        KB_MIN_SIMILARITY,
        KB_TOP_K,
        TOOLS_ENABLED,
        TOOL_BACKEND,
        SLACK_WEBHOOK_URL,
        RETELL_AGENT_ID,
        RETELL_API_KEY,
        STREAMING_CHUNK_DELAY,
        VOICE_AGENTS,
        get_voice_agent,
        get_system_prompt,
        get_greeting,
        logger
    )
    from .db import (
        get_customer_messages,
        save_message,
        store_call_mapping,
        get_call_mapping,
        delete_call_mapping
    )
    from .llm import (
        chat_completion,
        generate_response,
        stream_completion,
        close_http_client
    )
    from .dialogue import VOICE_FILLER
    from .graph import ChatContext, forget, run_chat_turn
    from .handoff import voice_turns
    from .latency import ReplyClock, summary as latency_summary
    from .tools.actions import ActionRunner, action_store_from_env, args_hash
    from .tools.backends import DemoBackend, SupabaseBackend
    from .tools.registry import tools_for
    from .kb.prompting import CitationStripper, cited_sources, is_dont_know, strip_citations
    from .speech import Sentences, finished_part, spoken, turn_size, written
    from .kb.retriever import Retriever, build_search_query
    from .embeddings import detect_intents_hybrid
    from .analytics import (
        start_conversation,
        track_message,
        track_intent,
        end_conversation,
        get_dashboard_stats,
        get_conversations_list
    )
except ImportError:
    import sessions
    from config import (
        LLM_WS_SECRET,
        SESSION_SECRET,
        SESSION_TTL_SECONDS,
        TRUSTED_PROXY_HOPS,
        ADMIN_API_KEY,
        ALLOWED_ORIGINS,
        DOMAIN,
        KB_ENABLED,
        KB_MIN_SIMILARITY,
        KB_TOP_K,
        TOOLS_ENABLED,
        TOOL_BACKEND,
        SLACK_WEBHOOK_URL,
        RETELL_AGENT_ID,
        RETELL_API_KEY,
        STREAMING_CHUNK_DELAY,
        VOICE_AGENTS,
        get_voice_agent,
        get_system_prompt,
        get_greeting,
        logger
    )
    from db import (
        get_customer_messages,
        save_message,
        store_call_mapping,
        get_call_mapping,
        delete_call_mapping
    )
    from llm import (
        chat_completion,
        generate_response,
        stream_completion,
        close_http_client
    )
    from dialogue import VOICE_FILLER
    from graph import ChatContext, forget, run_chat_turn
    from handoff import voice_turns
    from latency import ReplyClock, summary as latency_summary
    from tools.actions import ActionRunner, action_store_from_env, args_hash
    from tools.backends import DemoBackend, SupabaseBackend
    from tools.registry import tools_for
    from kb.prompting import CitationStripper, cited_sources, is_dont_know, strip_citations
    from speech import Sentences, finished_part, spoken, turn_size, written
    from kb.retriever import Retriever, build_search_query
    from embeddings import detect_intents_hybrid
    from analytics import (
        start_conversation,
        track_message,
        track_intent,
        end_conversation,
        get_dashboard_stats,
        get_conversations_list
    )

# === Rate Limiting ===
# Simple in-memory rate limiter (use Redis in production for multi-instance)
RATE_LIMIT_REQUESTS = 30  # requests per window
RATE_LIMIT_WINDOW = 60  # seconds
_rate_limit_store: dict[str, list[float]] = defaultdict(list)


def check_rate_limit(client_id: str) -> bool:
    """
    Check if client has exceeded rate limit.
    Returns True if request is allowed, False if rate limited.
    """
    now = time.time()
    window_start = now - RATE_LIMIT_WINDOW

    # Clean old entries and add new one
    _rate_limit_store[client_id] = [
        t for t in _rate_limit_store[client_id] if t > window_start
    ]

    if len(_rate_limit_store[client_id]) >= RATE_LIMIT_REQUESTS:
        return False

    _rate_limit_store[client_id].append(now)
    return True


# === Input Validation ===
# Pattern for valid customer/player IDs (alphanumeric, underscore, hyphen, 1-100 chars)
VALID_ID_PATTERN = re.compile(r'^[a-zA-Z0-9_-]{1,100}$')
MAX_MESSAGE_LENGTH = 2000


def validate_message(message: str) -> tuple[bool, str]:
    """Validate message format. Returns (is_valid, error_message)."""
    if not message:
        return False, "message is required"
    if not isinstance(message, str):
        return False, "message must be a string"
    if len(message) > MAX_MESSAGE_LENGTH:
        return False, f"message exceeds maximum length of {MAX_MESSAGE_LENGTH}"
    return True, ""


def sanitize_message(message: str) -> str:
    """Sanitize message content."""
    # Remove null bytes and control characters (except newlines)
    return re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', message).strip()


# === CORS Helpers ===
def _corsify(resp: web.StreamResponse) -> web.StreamResponse:
    """Add CORS headers to response."""
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "POST, GET, PUT, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    return resp


ADMIN_PATH_PREFIXES = ("/api/analytics/", "/api/domains")


@web.middleware
async def _require_admin_key(request: web.Request, handler):
    """
    Admin APIs need "Authorization: Bearer <ADMIN_API_KEY>".
    No key configured -> closed (503), never open. Preflights pass so the
    browser can send the real request with the header.
    """
    if request.method == "OPTIONS" or not request.path.startswith(ADMIN_PATH_PREFIXES):
        return await handler(request)
    if not ADMIN_API_KEY:
        return _corsify(web.json_response({"error": "Admin API is not configured"}, status=503))
    sent = request.headers.get("Authorization", "")
    # compare_digest takes the same time whether the first or last character differs
    if not hmac.compare_digest(sent.encode(), f"Bearer {ADMIN_API_KEY}".encode()):
        return _corsify(web.json_response({"error": "Unauthorized"}, status=401))
    return await handler(request)


async def _apply_cors_allow_list(request: web.Request, resp: web.StreamResponse) -> None:
    """
    Runs on every response just before it is sent. If ALLOWED_ORIGINS is set,
    replace the "*" from _corsify: echo the Origin only when it is listed,
    otherwise send no Allow-Origin header, so the browser blocks the read.
    """
    if not ALLOWED_ORIGINS:
        return
    resp.headers.pop("Access-Control-Allow-Origin", None)
    origin = request.headers.get("Origin")
    if origin in ALLOWED_ORIGINS:
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Vary"] = "Origin"  # caches must not reuse it for other origins


def _server_error(message: str, status: int = 500, detail: str = "") -> web.Response:
    """
    Log the real error with a short request ID; send the client only a
    generic message and that ID. Never put exception text in the response.
    """
    request_id = uuid.uuid4().hex[:8]
    logger.error(
        f"[{request_id}] {message}{': ' + detail if detail else ''}",
        exc_info=sys.exc_info()[0] is not None,
    )
    return _corsify(web.json_response({"error": message, "request_id": request_id}, status=status))


def _get_client_ip(request: web.Request) -> str:
    """
    Client IP for rate limiting. Each proxy appends the address it saw to the
    END of X-Forwarded-For; anything to the left may be client-written. So
    with N trusted proxies, the real client is the Nth entry from the right.
    """
    peer = request.remote or "unknown"
    if TRUSTED_PROXY_HOPS <= 0:
        return peer
    parts = [p.strip() for p in request.headers.get("X-Forwarded-For", "").split(",") if p.strip()]
    if len(parts) < TRUSTED_PROXY_HOPS:
        return peer  # header missing or shorter than our proxy chain: don't guess
    return parts[-TRUSTED_PROXY_HOPS]


# === HTTP Handlers ===

async def health(request: web.Request) -> web.Response:
    """Health check endpoint for monitoring."""
    return web.json_response({
        "status": "ok",
        "service": "omni-ai",
        "version": "1.0.0"
    })


# === Analytics API Endpoints ===

async def api_analytics_stats(request: web.Request) -> web.Response:
    """Get dashboard statistics."""
    if request.method == "OPTIONS":
        return _corsify(web.Response(status=204))

    days = int(request.query.get("days", 7))
    stats = await get_dashboard_stats(days)
    return _corsify(web.json_response(stats))


async def api_analytics_conversations(request: web.Request) -> web.Response:
    """Get list of conversations."""
    if request.method == "OPTIONS":
        return _corsify(web.Response(status=204))

    limit = int(request.query.get("limit", 50))
    offset = int(request.query.get("offset", 0))
    channel = request.query.get("channel")

    conversations = await get_conversations_list(limit, offset, channel)
    return _corsify(web.json_response({"conversations": conversations}))


# === Domain Config API Endpoints ===

async def api_domains_list(request: web.Request) -> web.Response:
    """Get list of all domain configurations."""
    if request.method == "OPTIONS":
        return _corsify(web.Response(status=204))

    from .db import get_supabase
    supabase = get_supabase()
    if not supabase:
        return _corsify(web.json_response({"error": "Database not configured"}, status=500))

    try:
        result = supabase.table("domain_configs").select("*").order("domain").execute()
        return _corsify(web.json_response({"domains": result.data or []}))
    except Exception as e:
        return _server_error("Could not load domains", detail=str(e))


async def api_domain_update(request: web.Request) -> web.Response:
    """Update a domain configuration."""
    if request.method == "OPTIONS":
        return _corsify(web.Response(status=204))

    try:
        payload = await request.json()
    except Exception:
        return _corsify(web.json_response({"error": "Invalid JSON"}, status=400))

    domain = payload.get("domain")
    if not domain:
        return _corsify(web.json_response({"error": "domain is required"}, status=400))

    from .db import get_supabase
    supabase = get_supabase()
    if not supabase:
        return _corsify(web.json_response({"error": "Database not configured"}, status=500))

    try:
        # Update only provided fields
        update_data = {}
        for field in ["display_name", "system_prompt", "greeting", "primary_color", "logo_url", "active"]:
            if field in payload:
                update_data[field] = payload[field]

        if update_data:
            update_data["updated_at"] = "now()"
            supabase.table("domain_configs").update(update_data).eq("domain", domain).execute()

        return _corsify(web.json_response({"success": True}))
    except Exception as e:
        return _server_error("Could not update domain", detail=str(e))


async def api_domain_create(request: web.Request) -> web.Response:
    """Create a new domain configuration."""
    if request.method == "OPTIONS":
        return _corsify(web.Response(status=204))

    try:
        payload = await request.json()
    except Exception:
        return _corsify(web.json_response({"error": "Invalid JSON"}, status=400))

    required = ["domain", "display_name", "system_prompt", "greeting"]
    for field in required:
        if field not in payload:
            return _corsify(web.json_response({"error": f"{field} is required"}, status=400))

    from .db import get_supabase
    supabase = get_supabase()
    if not supabase:
        return _corsify(web.json_response({"error": "Database not configured"}, status=500))

    try:
        supabase.table("domain_configs").insert({
            "domain": payload["domain"],
            "display_name": payload["display_name"],
            "system_prompt": payload["system_prompt"],
            "greeting": payload["greeting"],
            "primary_color": payload.get("primary_color", "#6366f1"),
            "logo_url": payload.get("logo_url"),
            "active": payload.get("active", True)
        }).execute()

        return _corsify(web.json_response({"success": True}))
    except Exception as e:
        return _server_error("Could not create domain", detail=str(e))


# === Voice Selection API ===

async def api_voices_list(request: web.Request) -> web.StreamResponse:
    """List available voice options for the UI."""
    if request.method == "OPTIONS":
        return _corsify(web.Response(status=204))

    voices = []
    for voice_id, config in VOICE_AGENTS.items():
        voices.append({
            "id": voice_id,
            "name": config["name"],
            "language": config["language"],
            "gender": config["gender"],
            "description": config["description"],
            "preview_url": config.get("preview_url")
        })

    return _corsify(web.json_response({"voices": voices}))


def _bearer_token(request: web.Request) -> str:
    """The token from "Authorization: Bearer <token>", or ""."""
    auth = request.headers.get("Authorization", "")
    return auth[7:].strip() if auth.startswith("Bearer ") else ""


def _session_customer(request: web.Request) -> tuple[str, web.Response | None]:
    """
    The customer ID from the request's signed session token, and nothing else.
    Returns (customer_id, None), or ("", error response) to send back as-is.
    """
    if not SESSION_SECRET:
        return "", _corsify(web.json_response({"error": "Sessions are not configured"}, status=503))
    customer_id = sessions.verify_token(_bearer_token(request), SESSION_SECRET)
    if not customer_id:
        # Frontends react to 401 by calling POST /session once and retrying
        return "", _corsify(web.json_response({"error": "Invalid or expired session"}, status=401))
    return customer_id, None


async def create_session(request: web.Request) -> web.StreamResponse:
    """
    Issue a signed session token. With a valid token, renew it for the SAME
    customer (history survives); otherwise create a new server-made customer ID.
    """
    if request.method == "OPTIONS":
        return _corsify(web.Response(status=204))

    if not SESSION_SECRET:
        return _corsify(web.json_response({"error": "Sessions are not configured"}, status=503))

    # Rate limited per IP, so nobody can mint unlimited identities
    if not check_rate_limit(f"session:{_get_client_ip(request)}"):
        return _corsify(web.json_response(
            {"error": "Rate limit exceeded. Please try again later."},
            status=429
        ))

    customer_id = sessions.verify_token(_bearer_token(request), SESSION_SECRET)
    if not customer_id:
        customer_id = sessions.new_customer_id()
    token, expires_at = sessions.sign_token(customer_id, SESSION_SECRET, ttl=SESSION_TTL_SECONDS)
    return _corsify(web.json_response(
        {"token": token, "customer_id": customer_id, "expires_at": expires_at}
    ))


async def create_call(request: web.Request) -> web.StreamResponse:
    """Create a new Retell voice call with optional voice selection."""
    if request.method == "OPTIONS":
        return _corsify(web.Response(status=204))

    # Rate limiting
    client_ip = _get_client_ip(request)
    if not check_rate_limit(f"create_call:{client_ip}"):
        return _corsify(web.json_response(
            {"error": "Rate limit exceeded. Please try again later."},
            status=429
        ))

    # Customer comes from the signed token only; ?customer_id= is ignored
    customer_id, error_resp = _session_customer(request)
    if error_resp:
        return error_resp

    if not RETELL_API_KEY:
        return _corsify(web.json_response(
            {"error": "RETELL_API_KEY is not configured"},
            status=500
        ))

    # Get voice selection (optional). Defaults to Cimo (US English).
    voice_id = request.query.get("voice_id", "cimo")
    voice_config = get_voice_agent(voice_id)
    agent_id = voice_config["agent_id"]

    logger.info(f"Creating call for customer: {customer_id} with voice: {voice_config['name']}")

    payload = {
        "agent_id": agent_id,
        "metadata": {"customer_id": customer_id, "voice_id": voice_id}
    }
    headers = {
        "Authorization": f"Bearer {RETELL_API_KEY}",
        "Content-Type": "application/json",
    }

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                "https://api.retellai.com/v2/create-web-call",
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                text = await resp.text()
                try:
                    data = json.loads(text)
                except Exception:
                    data = {"raw": text}

                if resp.status >= 400:
                    # Retell's error text stays in our log; 502 = upstream failed
                    return _server_error("Could not start the call", 502,
                                         detail=f"Retell HTTP {resp.status}: {data}")

                access_token = data.get("access_token")
                call_id = data.get("call_id")

                if not access_token:
                    return _server_error("Could not start the call", 502,
                                         detail=f"Retell response had no access_token: {data}")

                # Store mapping in database for persistence
                if call_id:
                    store_call_mapping(call_id, customer_id)
                    logger.info(f"Mapped call {call_id} -> customer {customer_id}")

                return _corsify(web.json_response({"access_token": access_token}))
    except asyncio.TimeoutError:
        logger.error("Retell API timeout")
        return _corsify(web.json_response({"error": "Request timeout"}, status=504))
    except Exception as e:
        return _server_error("Could not start the call", detail=str(e))


async def chat(request: web.Request) -> web.StreamResponse:
    """Handle chat messages."""
    if request.method == "OPTIONS":
        return _corsify(web.Response(status=204))

    # Rate limiting
    client_ip = _get_client_ip(request)
    if not check_rate_limit(f"chat:{client_ip}"):
        return _corsify(web.json_response(
            {"error": "Rate limit exceeded. Please try again later."},
            status=429
        ))

    # Customer comes from the signed token only; a 'player_id' in the body is ignored
    customer_id, error_resp = _session_customer(request)
    if error_resp:
        return error_resp

    try:
        payload = await request.json()
    except Exception:
        return _corsify(web.json_response({"error": "Invalid JSON body"}, status=400))

    message = payload.get("message", "")
    is_valid, error = validate_message(message)
    if not is_valid:
        return _corsify(web.json_response({"error": error}, status=400))

    message = sanitize_message(message)
    request_start = time.time()

    # Start tracking conversation
    start_conversation(customer_id, "chat")

    # Load prior history BEFORE saving, so the current message isn't in it twice
    # Context = last HISTORY_LIMIT messages (sliding window, see db.py)
    history = get_customer_messages(customer_id)

    save_message(customer_id, "user", message, channel="web")
    track_message(customer_id, "user", "chat")

    tools = _offered_tools()
    # One turn = this chat message: a proposal can only be confirmed by a later one
    customer_words = [m["content"] for m in history if m["role"] == "user"] + [message]
    turn_id = uuid.uuid4().hex
    runner = _tool_runner(_get_tool_backend(), tools, turn_id=turn_id,
                          customer_words=customer_words) if tools else None
    try:
        turn = await run_chat_turn(history, message, ChatContext(
            customer_id=customer_id, domain=DOMAIN, system_prompt=get_system_prompt(),
            tools=tools, can_escalate=_can_escalate(tools), runner=runner,
            complete=chat_completion, plain=generate_response,
            retrieve=_retrieve_passages if KB_ENABLED else None,
            thread_id=f"chat:{customer_id}", turn_id=turn_id))
    except Exception as e:
        return _server_error("Sorry, I couldn't answer just now. Please try again.", detail=str(e))
    response, tools_used = turn["response"], turn["tools_used"]
    logger.info(f"Stage: {turn['stage']}")

    # Calculate response time
    response_time_ms = (time.time() - request_start) * 1000

    save_message(customer_id, "agent", response, channel="web")
    track_message(customer_id, "agent", "chat", response_time_ms=response_time_ms)

    # Detect intents using hybrid approach (semantic + keyword)
    asyncio.create_task(_process_intents(customer_id, message, "chat"))

    body = {"response": response}
    if tools_used is not None:
        body["tools_used"] = tools_used
    if KB_ENABLED:
        passages = turn.get("passages") or []
        sources = cited_sources(response, passages)
        body["sources"] = sources
        # Grounded = based on a cited source or a successful tool result, and didn't give up.
        # An answer with neither broke the rules.
        used_tool = any(t["ok"] for t in (tools_used or []))
        body["grounded"] = (bool(sources) or used_tool) and not is_dont_know(response)
    return _corsify(web.json_response(body))


# === Tools ===

_tool_backend = None


def _get_tool_backend():
    """Demo (invented fixture data) or Supabase, chosen by TOOL_BACKEND."""
    global _tool_backend
    if _tool_backend is None:
        if TOOL_BACKEND == "supabase":
            _tool_backend = SupabaseBackend(os.environ.get("SUPABASE_URL", ""),
                                            os.environ.get("SUPABASE_SERVICE_ROLE_KEY", ""),
                                            slack_url=SLACK_WEBHOOK_URL)
        else:
            _tool_backend = DemoBackend()
    return _tool_backend


_action_store = None
_action_store_tried = False


def _get_action_store():
    """Supabase tool_actions store, or None if not configured (then: read tools only)."""
    global _action_store, _action_store_tried
    if not _action_store_tried:
        _action_store_tried = True
        try:
            _action_store = action_store_from_env()
        except Exception as e:
            logger.warning(f"Write tools disabled: {e}")
    return _action_store


def _offered_tools() -> list:
    """
    Write tools need the action table (confirmations, duplicate protection): without it,
    only read tools are offered rather than running writes unprotected.
    """
    if not TOOLS_ENABLED:
        return []
    return [t for t in tools_for(DOMAIN) if t.kind == "read" or _get_action_store()]


def _can_escalate(tools: list) -> bool:
    return any(t.name == "escalate_to_human" for t in tools)


class _CallRunner(ActionRunner):
    """
    A reply in a call can be stopped at any moment. A write still runs to the end, and if the same
    speech asks for it again, it gets the same result: the caller never heard the first one.
    """

    def __init__(self, *args, call, **kwargs):
        super().__init__(*args, **kwargs)
        self._call = call

    async def run(self, tool: str, args: dict, customer_id: str, idempotency_key: str) -> dict:
        if self.tools[tool].kind == "read":
            return await super().run(tool, args, customer_id, idempotency_key)
        key = (self.turn_id, tool, args_hash(args))
        if key in self._call.sent:
            return self._call.sent[key]
        self._call.writing = asyncio.create_task(self._write(key, super().run(tool, args, customer_id, idempotency_key)))
        return await asyncio.shield(self._call.writing)

    async def _write(self, key: tuple, write) -> dict:
        result = await write
        # Sent, or perhaps sent ("reference"). Anything else, a question or an error, can be tried again
        if result.get("status") in ("submitted", "escalated") or "reference" in result:
            self._call.sent[key] = result
        return result


def _tool_runner(backend, tools: list, turn_id: str, customer_words=None, call=None):
    store = _get_action_store()
    if not store:
        return backend
    if call:
        return _CallRunner(backend, store, tools, turn_id=turn_id, call=call)
    return ActionRunner(backend, store, tools, turn_id=turn_id, customer_words=customer_words)


# --- Tools in voice calls ---

def _voice_turn_id(call_id: str, transcript: list) -> str:
    """
    A turn = what the caller said since the agent last spoke. Retell can ask for several
    replies to the same speech and discards the older ones, so a new request is not proof
    that the caller heard the question. Only speech AFTER the agent spoke is a new turn.
    """
    turns, previous = 0, None
    for utterance in transcript:
        role = utterance.get("role")
        if role == "user" and previous != "user":
            turns += 1
        previous = role
    return f"{call_id}:{turns}"


class _VoiceReply:
    """Speaks one reply, which may be several LLM rounds with tools in between."""

    def __init__(self, ws, response_id: int):
        self._ws, self._response_id = ws, response_id
        self._needs_space = False
        self._spoke = False
        self.text = ""  # the reply as saved to history: everything spoken except the filler

    async def _send(self, text: str, complete: bool = False, **extra):
        await self._ws.send_str(json.dumps({
            "response_type": "response", "response_id": self._response_id,
            "content": text, "content_complete": complete, **extra}))

    async def _on_text(self, text: str):
        if self._needs_space:
            await self._send(" ")
            self.text += " " if self.text else ""
            self._needs_space = False
        self._spoke = True
        self.text += text
        await self._send(text)

    async def say(self, text: str):
        """Our own sentence."""
        self._needs_space = self._spoke
        await self._on_text(text)

    async def complete(self, messages, tools=None, tool_choice="auto") -> dict:
        self._needs_space = self._spoke  # separate this round's text from what was said before
        before = len(self.text)
        msg = await stream_completion(messages, on_text=self._on_text, tools=tools, tool_choice=tool_choice)
        if msg.get("cut"):
            whole = strip_citations(self.text[before:])
            finished = finished_part(whole)
            dropped = finished != whole and self._ws.drop()
            logger.warning(f"Reply hit the length limit, unfinished sentence dropped: {dropped}")
            if dropped:
                self.text = self.text[:before] + (" " if before else "") + finished
        await self._ws.flush()  # a tool may run now: say what we have first
        return msg

    async def complete_plain(self, messages) -> str:
        """The model call without tools."""
        await self.complete(messages)
        return self.text

    async def filler(self):
        """Called when a tool is about to run. Silence sounds like a dropped call."""
        if not self._spoke:
            self._spoke = True
            await self._send(VOICE_FILLER)
            await self._ws.flush()

    async def finish(self, end_call: bool = False):
        """end_call: Retell hangs up once everything is spoken, or stays if the caller interrupts."""
        await self._send("", complete=True, **({"end_call": True} if end_call else {}))


class _FillerBackend:
    """
    Speaks the filler just before a tool really runs. A proposal never reaches the backend,
    so it gets no filler: a caller's "ok" to "One moment..." must not look like a "yes".
    """

    def __init__(self, backend, reply: _VoiceReply):
        self._backend, self._reply = backend, reply

    async def run(self, tool: str, args: dict, customer_id: str, idempotency_key: str) -> dict:
        await self._reply.filler()
        return await self._backend.run(tool, args, customer_id, idempotency_key)


# === Knowledge base ===

_kb_retriever = None
_kb_lock = asyncio.Lock()


async def _get_kb_retriever():
    """Built on first use: loading the local model takes about a second."""
    global _kb_retriever
    async with _kb_lock:
        if _kb_retriever is None:
            try:
                from .kb.embedder import get_embedder
                from .kb.store import store_from_env
            except ImportError:
                from kb.embedder import get_embedder
                from kb.store import store_from_env
            embedder = await asyncio.to_thread(get_embedder)
            _kb_retriever = Retriever(embedder, store_from_env(), DOMAIN,
                                      k=KB_TOP_K, min_similarity=KB_MIN_SIMILARITY)
        return _kb_retriever


async def _retrieve_passages(message: str, history: list) -> list:
    """Passages that passed the similarity gate; [] on no match OR on failure."""
    previous = next((m["content"] for m in reversed(history) if m["role"] == "user"), None)
    try:
        started = time.perf_counter()
        retriever = await _get_kb_retriever()
        result = await retriever.retrieve(build_search_query(message, previous))
        logger.info(f"KB retrieval {(time.perf_counter() - started) * 1000:.0f} ms, "
                    f"best {result.best:.3f}, {len(result.passages)} passages")
        return result.passages
    except Exception as e:
        # Fail safe: with no sources the prompt rule makes the bot say "I don't know"
        # instead of guessing. A database outage never becomes made-up answers.
        logger.error(f"Knowledge base retrieval failed: {e}", exc_info=True)
        return []


class _SpeakingWS:
    """
    Wraps the Retell socket for one reply: turns the stream into whole sentences that sound right.
    Never says "[1]", even if the model writes it. `changes` remembers what was converted.
    """

    def __init__(self, ws, changes: dict, clock: ReplyClock):
        self._ws, self._changes, self._clock = ws, changes, clock
        self._stripper, self._sentences = CitationStripper(), Sentences()
        self._event = {}

    async def send_str(self, data: str):
        event = json.loads(data)
        if event["content_complete"]:
            await self.flush()
            return await self._ws.send_str(data)
        self._event = event
        for sentence in self._sentences.feed(self._stripper.feed(event["content"])):
            await self._say(sentence)

    async def flush(self):
        """Say what is still held back."""
        for sentence in self._sentences.feed(self._stripper.flush()):
            await self._say(sentence)
        await self._say(self._sentences.flush())

    def drop(self) -> bool:
        """Don't say what is still held back. False if the caller already hears the start of it."""
        self._stripper.flush()
        return self._sentences.drop()

    async def _say(self, text: str):
        if text.strip():
            await self._ws.send_str(json.dumps({**self._event, "content": spoken(text, changes=self._changes)}))
            self._clock.mark("first words")
            if text.strip() != VOICE_FILLER:
                self._clock.mark("answer")


async def _warm_up_kb(app):
    """Load the embedding model at startup, so the first caller doesn't wait for it."""
    if KB_ENABLED:
        try:
            await _get_kb_retriever()
            logger.info("Knowledge base ready")
        except Exception as e:
            logger.error(f"Knowledge base warm-up failed (will retry on first message): {e}")


async def _process_intents(customer_id: str, message: str, channel: str):
    """Record what the customer wanted, for the statistics. Acting on it is the tools' job."""
    try:
        for intent_name, confidence in await detect_intents_hybrid(message):
            track_intent(customer_id, intent_name, confidence)

    except Exception as e:
        logger.error(f"Intent processing error: {e}")


# === WebSocket Handler ===

async def stream_text_to_retell(ws, text: str, response_id: int):
    """
    Stream pre-generated text to Retell token by token.
    Used for greetings or fallback responses.
    """
    words = text.split(" ")
    for i, word in enumerate(words):
        # Add space before word (except first word)
        chunk = word if i == 0 else " " + word
        await ws.send_str(json.dumps({
            "response_type": "response",
            "response_id": response_id,
            "content": chunk,
            "content_complete": False
        }))
        await asyncio.sleep(STREAMING_CHUNK_DELAY)

    # Send completion signal
    await ws.send_str(json.dumps({
        "response_type": "response",
        "response_id": response_id,
        "content": "",
        "content_complete": True
    }))


def _begin_call(customer_id: str, greeting: str) -> list:
    """
    Once, when we know who is calling: record the greeting, and return what was said before
    this call (loaded first, so the greeting isn't in it).
    """
    earlier = get_customer_messages(customer_id)
    logger.info(f"Loaded {len(earlier)} messages from history for {customer_id}")
    save_message(customer_id, "agent", greeting)
    start_conversation(customer_id, "voice")
    track_message(customer_id, "agent", "voice")
    return earlier


RECONNECT_WINDOW = 180  # seconds to keep a call whose connection dropped


@dataclass
class _Call:
    """What we know about a call in progress. It outlives a dropped connection."""
    customer_id: str | None
    last_reply: str  # for "can you repeat that?"
    # What was said before this call. Read once: the call itself comes from Retell's transcript,
    # because our saved replies include ones the caller never heard.
    earlier: list | None = None
    greeted: bool = False
    spoken: dict = field(default_factory=dict)  # what was converted for speech, to put it back
    waits: list[dict] = field(default_factory=list)  # how long each reply took (latency.py)
    ws: web.WebSocketResponse | None = None  # the newest connection
    expiry: asyncio.TimerHandle | None = None
    reply: asyncio.Task | None = None  # being generated now
    writing: asyncio.Task | None = None  # a quote or ticket being sent
    sent: dict = field(default_factory=dict)  # results of quotes already sent, by turn


CALLS: dict[str, _Call] = {}


def _join_call(call_id: str, ws: web.WebSocketResponse, greeting: str) -> _Call:
    """The call this connection belongs to: a new one, or one Retell has reconnected."""
    call = CALLS.get(call_id)
    if call is None:
        call = CALLS[call_id] = _Call(get_call_mapping(call_id), greeting)
        logger.info(f"=== NEW CALL === {call_id}, customer_id from DB: {call.customer_id}")
    else:
        logger.info(f"=== RECONNECTED === {call_id}, customer_id: {call.customer_id}")
    if call.expiry:
        call.expiry.cancel()
        call.expiry = None
    call.ws = ws
    return call


async def _leave_call(call_id: str, call: _Call, ws: web.WebSocketResponse) -> None:
    """
    Forget the call, unless its connection only dropped. Retell reconnects after an abnormal
    close (1006). aiohttp reports one as None: no close message came.
    """
    if call.ws is not ws:
        return  # a newer connection has taken over
    if ws.close_code in (None, 1006):
        logger.warning(f"Connection dropped: {call_id}. Keeping the call for {RECONNECT_WINDOW}s")
        call.expiry = asyncio.get_running_loop().call_later(
            RECONNECT_WINDOW, lambda: asyncio.create_task(_forget_call(call_id)))
    else:
        await _forget_call(call_id)


async def _forget_call(call_id: str) -> None:
    """Clean up the mapping, and what the server and the graph remembered."""
    call = CALLS.pop(call_id, None)
    await forget(f"call:{call_id}")
    delete_call_mapping(call_id)
    logger.info(f"Call ended: {call.customer_id if call else call_id}")
    if call and call.waits:
        logger.info(f"Latency of call {call_id}: {latency_summary(call.waits)}")
        if RETELL_API_KEY:
            task = asyncio.create_task(_log_retell_latency(call_id))
            _reports.add(task)  # asyncio itself doesn't keep a task alive
            task.add_done_callback(_reports.discard)


RETELL_REPORT_WAITS = (10, 60)  # seconds; Retell needs a moment after the call
_reports: set[asyncio.Task] = set()


async def _log_retell_latency(call_id: str) -> None:
    """
    What the caller really felt, from the end of their speech to the start of ours. Only Retell
    can measure it. Its report also holds the whole conversation: log nothing but the numbers.
    """
    try:
        async with aiohttp.ClientSession() as session:
            for wait in RETELL_REPORT_WAITS:
                await asyncio.sleep(wait)
                async with session.get(f"https://api.retellai.com/v2/get-call/{call_id}",
                                       headers={"Authorization": f"Bearer {RETELL_API_KEY}"},
                                       timeout=aiohttp.ClientTimeout(total=20)) as resp:
                    resp.raise_for_status()
                    e2e = ((await resp.json()).get("latency") or {}).get("e2e")
                if e2e:
                    logger.info(f"Retell latency of call {call_id}: end to end p50 {e2e.get('p50')}, "
                                f"p95 {e2e.get('p95')}, max {e2e.get('max')} ms")
                    return
        logger.warning(f"Retell has no latency numbers for call {call_id}")
    except Exception as e:
        logger.warning(f"Could not read Retell's latency for call {call_id}: {type(e).__name__}")


async def _stop_reply(call: _Call) -> None:
    """
    Stop the reply in progress: the caller has spoken again, or hung up. It isn't saved. A quote
    or ticket that is being sent is never cut off; wait for it, so the next reply knows its result.
    """
    if call.reply and not call.reply.done():
        call.reply.cancel()
        await asyncio.wait([call.reply])
        logger.info("Stopped an outdated reply")
    if call.writing and not call.writing.done():
        await asyncio.wait([call.writing])


async def _reply_to(ws, call_id: str, call: _Call, data: dict, greeting: str) -> None:
    """Answer one request from Retell. Runs beside the read loop, which stops it when it is outdated."""
    try:
        clock = ReplyClock()
        response_id = data.get("response_id", 0)
        silent = data["interaction_type"] == "reminder_required"  # the caller has gone quiet
        # Ensure we have a customer_id
        if not call.customer_id:
            call.customer_id = call_id
            logger.warning(f"customer_id not set, using call_id: {call_id}")
        customer_id = call.customer_id

        if call.earlier is None:  # no call_details
            call.earlier = _begin_call(customer_id, greeting)

        transcript = [{**t, "content": sanitize_message(t.get("content") or "")}
                      for t in data.get("transcript", [])]
        for t in transcript:
            if t.get("role") != "user":  # the model must see SHP-48213, not "S H P, 4 8 2 1 3"
                t["content"] = written(t["content"], call.spoken)
        heard, said = voice_turns(transcript)
        request_start = time.time()

        # Find the last user message
        last_user_msg = ""
        for t in reversed(transcript):
            if t.get("role") == "user":
                last_user_msg = t.get("content", "")
                break

        # Asked for a reply before the caller spoke. A new request discards older replies,
        # so the first greeting may not have been heard: say it again.
        if not last_user_msg and not silent:
            await stream_text_to_retell(ws, greeting, response_id)
            return

        if not silent:
            save_message(customer_id, "user", last_user_msg)
            track_message(customer_id, "user", "voice")

        logger.info(f"Generating response for {customer_id} ({len(said)} characters)")

        search = KB_ENABLED and not silent
        out = _SpeakingWS(ws, call.spoken, clock)
        tools = _offered_tools() if not silent else []
        reply = _VoiceReply(out, response_id)
        turn_id = _voice_turn_id(call_id, transcript)
        runner = _tool_runner(_FillerBackend(_get_tool_backend(), reply), tools,
                              turn_id=turn_id, call=call) if tools else None
        clock.mark("ready")
        # `said` is empty when the caller said nothing new: repeating an old "yes" after
        # a new question would look like the answer to it
        turn = await run_chat_turn(heard, said, ChatContext(
            customer_id=customer_id, domain=DOMAIN, system_prompt=get_system_prompt(voice=True),
            tools=tools, can_escalate=_can_escalate(tools), runner=runner,
            complete=reply.complete,
            plain=reply.complete_plain,
            retrieve=_retrieve_passages if search else None,
            thread_id=f"call:{call_id}", turn_id=turn_id, voice=reply),
            earlier=call.earlier, silent=silent, last_reply=call.last_reply)
        await reply.finish(end_call=turn.get("end_call", False))
        if silent:
            return  # not part of the conversation: nothing to save
        clock.mark("done")
        call.waits.append(clock.ms)
        logger.info(f"Latency: {clock}")
        response = turn["response"]
        if search:
            response = strip_citations(response)
        call.last_reply = response

        # Calculate response time
        response_time_ms = (time.time() - request_start) * 1000

        sentences, words, questions = turn_size(response)
        logger.info(f"Reply: {sentences} sentences, {words} words, {questions} questions, "
                    f"stage: {turn.get('stage', 'unchanged')}")
        save_message(customer_id, "agent", response)
        track_message(customer_id, "agent", "voice", response_time_ms=response_time_ms)

        # Process intents using hybrid detection
        asyncio.create_task(_process_intents(customer_id, last_user_msg, "voice"))

    except Exception as e:
        logger.error(f"Streaming error: {e}")
        # Fallback: stream an error message
        fallback = "I apologize, I'm having trouble right now. Please try again."
        with contextlib.suppress(ConnectionError):  # the caller may be gone
            await stream_text_to_retell(ws, fallback, response_id)


async def llm_websocket(request: web.Request) -> web.StreamResponse:
    """Handle Retell LLM WebSocket connections."""
    # Retell sends no auth on this socket; the secret path segment is the auth.
    # Checked BEFORE the handshake, so a stranger never gets an open socket.
    if not LLM_WS_SECRET:
        return web.Response(status=503, text="Voice is not configured")
    sent_secret = request.match_info.get("secret", "")
    if not hmac.compare_digest(sent_secret.encode(), LLM_WS_SECRET.encode()):
        logger.warning(f"Refused LLM WebSocket with wrong secret from {_get_client_ip(request)}")
        return web.Response(status=403, text="Forbidden")

    ws = web.WebSocketResponse()
    await ws.prepare(request)

    call_id = request.match_info.get("call_id", "unknown")
    greeting = get_greeting()
    call = _join_call(call_id, ws, greeting)

    try:
        # No auto_reconnect: Retell would drop the call after 5 seconds without a ping reply,
        # and this loop can't send one while a reply is streaming.
        await ws.send_str(json.dumps({
            "response_type": "config", "config": {"call_details": True, "auto_reconnect": False}}))
        # Two reminders when the caller goes quiet: check in, then say goodbye. Retell's default is one.
        await ws.send_str(json.dumps({
            "response_type": "update_agent", "agent_config": {"reminder_max_count": 2}}))
        # Retell doesn't ask for the greeting: the server opens the call with reply 0
        if not call.greeted:
            await stream_text_to_retell(ws, greeting, 0)
            call.greeted = True
        async for msg in ws:
            if msg.type == web.WSMsgType.TEXT:
                message_text = msg.data
            elif msg.type == web.WSMsgType.BINARY:
                message_text = msg.data.decode("utf-8", errors="replace")
            elif msg.type in (web.WSMsgType.CLOSE, web.WSMsgType.CLOSED, web.WSMsgType.ERROR):
                break
            else:
                continue

            data = json.loads(message_text)
            interaction_type = data.get("interaction_type")
            response_id = data.get("response_id", 0)
            logger.debug(f"Received event: {interaction_type}")

            if interaction_type == "call_details":
                # Extract customer_id from metadata (survives server restarts)
                call_data = data.get("call", {})
                metadata = call_data.get("metadata", {})
                metadata_customer_id = metadata.get("customer_id")

                if metadata_customer_id:
                    if metadata_customer_id != call.customer_id:
                        call.earlier = None  # never keep another customer's messages
                    call.customer_id = metadata_customer_id
                    logger.info(f"Got customer_id from metadata: {call.customer_id}")
                elif not call.customer_id:
                    # Fallback to call_id if nothing else works
                    call.customer_id = call_id
                    logger.info(f"Fallback to call_id as customer_id: {call_id}")

                if call.earlier is None:
                    call.earlier = _begin_call(call.customer_id, greeting)
                continue

            if interaction_type == "ping_pong":
                # Respond to keep-alive pings
                await ws.send_str(json.dumps({
                    "response_type": "ping_pong",
                    "timestamp": data.get("timestamp", 0)
                }))
                continue

            if interaction_type == "update_only":
                # Just a transcript update, no response needed
                continue

            if interaction_type in ("response_required", "reminder_required"):
                await _stop_reply(call)  # Retell discards older replies as soon as it asks for a new one
                call.reply = asyncio.create_task(_reply_to(ws, call_id, call, data, greeting))

    except Exception as e:
        logger.error(f"WebSocket error: {e}", exc_info=True)
    finally:
        if call.ws is ws:  # otherwise the reply belongs to a newer connection
            await _stop_reply(call)
        await _leave_call(call_id, call, ws)
        await ws.close()

    return ws


# === Application Setup ===

async def on_shutdown(app):
    """Cleanup on shutdown."""
    await close_http_client()
    logger.info("Server shutdown complete")


def create_app() -> web.Application:
    """Create and configure the aiohttp application."""
    app = web.Application(middlewares=[_require_admin_key])
    app.on_response_prepare.append(_apply_cors_allow_list)

    # Core routes
    app.router.add_route("GET", "/health", health)
    app.router.add_route("POST", "/session", create_session)
    app.router.add_route("OPTIONS", "/session", create_session)
    app.router.add_route("POST", "/create-call", create_call)
    app.router.add_route("OPTIONS", "/create-call", create_call)
    app.router.add_route("POST", "/chat", chat)
    app.router.add_route("OPTIONS", "/chat", chat)
    # No route without the secret: the old /llm-websocket/{call_id} is gone on purpose
    app.router.add_route("GET", "/llm-websocket/{secret}/{call_id}", llm_websocket)

    # Analytics API routes
    app.router.add_route("GET", "/api/analytics/stats", api_analytics_stats)
    app.router.add_route("OPTIONS", "/api/analytics/stats", api_analytics_stats)
    app.router.add_route("GET", "/api/analytics/conversations", api_analytics_conversations)
    app.router.add_route("OPTIONS", "/api/analytics/conversations", api_analytics_conversations)

    # Domain management API routes
    app.router.add_route("GET", "/api/domains", api_domains_list)
    app.router.add_route("POST", "/api/domains", api_domain_create)
    app.router.add_route("PUT", "/api/domains", api_domain_update)
    app.router.add_route("OPTIONS", "/api/domains", api_domains_list)  # Single OPTIONS handler

    # Voice API
    app.router.add_route("GET", "/api/voices", api_voices_list)
    app.router.add_route("OPTIONS", "/api/voices", api_voices_list)

    # Static files - serve frontend from parent directory
    import os
    static_dir = os.path.join(os.path.dirname(__file__), "..")

    # Serve specific HTML files
    async def serve_file(request: web.Request, filename: str) -> web.StreamResponse:
        filepath = os.path.join(static_dir, filename)
        if os.path.exists(filepath):
            return web.FileResponse(filepath)
        return web.Response(text="Not found", status=404)

    app.router.add_route("GET", "/", lambda r: serve_file(r, "index.html"))
    app.router.add_route("GET", "/index.html", lambda r: serve_file(r, "index.html"))
    app.router.add_route("GET", "/demo.html", lambda r: serve_file(r, "demo.html"))
    app.router.add_route("GET", "/landing.html", lambda r: serve_file(r, "index.html"))  # backwards compat
    app.router.add_route("GET", "/admin.html", lambda r: serve_file(r, "admin.html"))
    app.router.add_route("GET", "/widget.js", lambda r: serve_file(r, "widget.js"))
    app.router.add_route("GET", "/widget-demo.html", lambda r: serve_file(r, "widget-demo.html"))

    # Register shutdown handler
    app.on_shutdown.append(on_shutdown)
    app.on_startup.append(_warm_up_kb)

    return app


async def main():
    """Main entry point."""
    logger.info("Starting Omni AI server on port 8080...")
    app = create_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", 8080)
    await site.start()
    logger.info("Server started successfully")
    await asyncio.Future()  # Run forever


if __name__ == "__main__":
    asyncio.run(main())
