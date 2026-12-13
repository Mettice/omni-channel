"""
Write tools: confirmation and duplicate protection (design 4, step 3).

ActionRunner sits between the tool loop and the backend:

- read tools                     -> run directly, nothing stored
- write tool + needs_confirmation (request_quote):
    1st call                     -> stored as a PENDING proposal; the model is
                                    told to ask the customer. Nothing runs.
    same call, same chat message -> refused: the customer hasn't answered yet
    same call, a LATER message   -> the proposal is claimed and runs once
    changed arguments            -> a new proposal (a change is not a "yes")
    after 10 minutes             -> expired; must be asked again
- write tool, no confirmation (escalate_to_human)
                                 -> runs at most once per chat message

The server finds the proposal by customer + tool + exact arguments, so the
model has no ID to copy (or mangle). Whether the later message really means
"yes" is the model's judgement; the server guarantees the customer had the
chance to say no. A prompt injection can at most make the bot ASK.

The store keeps every write in one table (migration 004): proposals,
idempotency keys and an audit log of what the bot did.
"""
import asyncio
import hashlib
import json
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

try:
    from ..config import logger
    from ..handoff import contact_error
except ImportError:  # flat import mode (python retell/server.py)
    from config import logger
    from handoff import contact_error

PROPOSAL_TTL = timedelta(minutes=10)
MISSING_CONTACT = ("The sales team can't answer without a contact. Ask the customer which email address or phone "
                   "number the quote should go to; never guess one.")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def args_hash(args: dict) -> str:
    return hashlib.sha256(json.dumps(args, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def summarize(tool: str, args: dict) -> str:
    """What the customer is asked to confirm, in plain words."""
    if tool == "request_quote":
        items = ", ".join(f"{i['quantity']} x {i['product_code']}" for i in args["items"])
        return f"Quote request: {items} to {args['destination_country']}, {args['incoterm']}. Send it to {args['contact']}."
    return f"{tool}: {json.dumps(args, sort_keys=True)}"


class ActionRunner:
    """Has the same run() signature as a backend, so the tool loop doesn't change."""

    def __init__(self, backend, store, tools, turn_id: str, now=_utcnow, ttl: timedelta = PROPOSAL_TTL,
                 customer_words: Optional[list[str]] = None):
        self.backend, self.store, self.turn_id = backend, store, turn_id
        self.customer_words = customer_words  # the customer's messages; None = can't be checked (voice)
        self.tools = {t.name: t for t in tools}
        self.now, self.ttl = now, ttl

    async def run(self, tool: str, args: dict, customer_id: str, idempotency_key: str) -> dict:
        spec = self.tools[tool]
        if spec.kind == "read":
            return await self.backend.run(tool, args, customer_id, idempotency_key)
        contact = args.get("contact", "")
        problem = contact_error(contact, self.customer_words)
        if spec.needs_contact and not contact.strip():
            problem = MISSING_CONTACT
        if problem:
            return {"error": problem}  # nothing stored, nothing sent
        h = args_hash(args)
        if spec.needs_confirmation:
            return await self._confirmable(tool, args, h, customer_id)
        return await self._once_per_turn(tool, args, h, customer_id)

    async def _confirmable(self, tool: str, args: dict, h: str, customer_id: str) -> dict:
        pending = await asyncio.to_thread(self.store.find_pending, customer_id, tool, h)
        if pending and _parse(pending["expires_at"]) <= self.now():
            await asyncio.to_thread(self.store.expire, pending["id"])
            pending = None
        if pending is None:
            row = self._row(customer_id, tool, args, h, f"{customer_id}:{tool}:{h}:{uuid.uuid4()}", "pending")
            row["expires_at"] = (self.now() + self.ttl).isoformat()
            await asyncio.to_thread(self.store.insert, row)
            return {"status": "needs_confirmation", "summary": summarize(tool, args),
                    "next_step": f"Ask the customer to confirm these details. Only if they clearly say yes, "
                                 f"call {tool} again with exactly the same arguments. If they change "
                                 f"anything, call it with the new details instead."}
        if pending["turn_id"] == self.turn_id:
            return {"status": "waiting_for_customer",
                    "next_step": "The customer has not answered yet. Ask them; you cannot confirm for them."}
        if not await asyncio.to_thread(self.store.claim, pending["id"]):
            return {"status": "in_progress", "next_step": "This request is already being processed."}
        return await self._execute(pending, tool, args, customer_id)

    async def _once_per_turn(self, tool: str, args: dict, h: str, customer_id: str) -> dict:
        key = f"{customer_id}:{tool}:{h}:{self.turn_id}"
        row = self._row(customer_id, tool, args, h, key, "running")
        if not await asyncio.to_thread(self.store.insert, row):
            # Already done in this message (the model repeated itself): return that result
            existing = await asyncio.to_thread(self.store.get_by_key, key)
            return (existing or {}).get("result") or {"status": "in_progress"}
        return await self._execute(row, tool, args, customer_id)

    async def _execute(self, row: dict, tool: str, args: dict, customer_id: str) -> dict:
        try:
            result = await self.backend.run(tool, args, customer_id, row["idempotency_key"])
        except Exception as e:
            logger.error(f"Tool {tool} failed for action {row['id']}: {e}", exc_info=True)
            result = {"error": "The request could not be sent right now. Offer to connect the customer to a person."}
        status = "failed" if "error" in result else "done"
        try:
            await asyncio.to_thread(self.store.finish, row["id"], status, result)
        except Exception as e:
            # The action already happened: report its real result, even if we can't record it
            logger.error(f"Could not record the result of action {row['id']}: {type(e).__name__}")
        return result

    async def recent_done(self, tool: str, customer_id: str, within: timedelta) -> Optional[dict]:
        return await asyncio.to_thread(self.store.find_recent_done, customer_id, tool, self.now() - within)

    def _row(self, customer_id, tool, args, h, key, status) -> dict:
        return {"id": str(uuid.uuid4()), "customer_id": customer_id, "tool": tool, "args": args,
                "args_hash": h, "status": status, "idempotency_key": key, "turn_id": self.turn_id,
                "result": None, "expires_at": None, "created_at": self.now().isoformat()}


def _parse(value) -> datetime:
    return value if isinstance(value, datetime) else datetime.fromisoformat(value)


class MemoryActionStore:
    """For tests and local runs. A lock makes claim() atomic, like the SQL version."""

    def __init__(self):
        self.rows: dict[str, dict] = {}
        self._lock = threading.Lock()

    def insert(self, row: dict) -> bool:
        with self._lock:
            if any(r["idempotency_key"] == row["idempotency_key"] for r in self.rows.values()):
                return False
            self.rows[row["id"]] = dict(row)
            return True

    def find_pending(self, customer_id: str, tool: str, h: str) -> Optional[dict]:
        matches = [r for r in self.rows.values() if (r["customer_id"], r["tool"], r["args_hash"], r["status"])
                   == (customer_id, tool, h, "pending")]
        return dict(matches[-1]) if matches else None

    def claim(self, action_id: str) -> bool:
        with self._lock:
            row = self.rows.get(action_id)
            if not row or row["status"] != "pending":
                return False
            row["status"] = "running"
            return True

    def finish(self, action_id: str, status: str, result: dict) -> None:
        self.rows[action_id].update(status=status, result=result)

    def expire(self, action_id: str) -> None:
        with self._lock:
            if self.rows[action_id]["status"] == "pending":
                self.rows[action_id]["status"] = "expired"

    def get_by_key(self, key: str) -> Optional[dict]:
        return next((dict(r) for r in self.rows.values() if r["idempotency_key"] == key), None)

    def find_recent_done(self, customer_id: str, tool: str, since: datetime) -> Optional[dict]:
        matches = [r for r in self.rows.values() if (r["customer_id"], r["tool"], r["status"])
                   == (customer_id, tool, "done") and _parse(r["created_at"]) >= since]
        return dict(matches[-1]) if matches else None


class SupabaseActionStore:
    """Table tool_actions (migration 004), with the server-only service-role key."""

    def __init__(self, url: str, service_key: str, client=None):
        if client is None:
            if not url or not service_key:
                raise ValueError("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required for write tools")
            from supabase import create_client
            client = create_client(url, service_key)
        self._db = client

    def _t(self):
        return self._db.table("tool_actions")

    def insert(self, row: dict) -> bool:
        from postgrest.exceptions import APIError
        try:
            self._t().insert(row).execute()
            return True
        except APIError as e:
            if e.code == "23505":  # unique violation: this idempotency key already exists
                return False
            raise

    def find_pending(self, customer_id: str, tool: str, h: str) -> Optional[dict]:
        rows = (self._t().select("*").eq("customer_id", customer_id).eq("tool", tool).eq("args_hash", h)
                .eq("status", "pending").order("created_at", desc=True).limit(1).execute().data)
        return rows[0] if rows else None

    def claim(self, action_id: str) -> bool:
        # Conditional update: of two racing requests, only one sees the row still pending
        rows = self._t().update({"status": "running"}).eq("id", action_id).eq("status", "pending").execute().data
        return bool(rows)

    def finish(self, action_id: str, status: str, result: dict) -> None:
        self._t().update({"status": status, "result": result}).eq("id", action_id).execute()

    def expire(self, action_id: str) -> None:
        self._t().update({"status": "expired"}).eq("id", action_id).eq("status", "pending").execute()

    def get_by_key(self, key: str) -> Optional[dict]:
        rows = self._t().select("*").eq("idempotency_key", key).limit(1).execute().data
        return rows[0] if rows else None

    def find_recent_done(self, customer_id: str, tool: str, since: datetime) -> Optional[dict]:
        rows = (self._t().select("*").eq("customer_id", customer_id).eq("tool", tool).eq("status", "done")
                .gte("created_at", since.isoformat()).order("created_at", desc=True).limit(1).execute().data)
        return rows[0] if rows else None


def action_store_from_env(env: Optional[dict] = None) -> SupabaseActionStore:
    import os
    env = os.environ if env is None else env
    return SupabaseActionStore(env.get("SUPABASE_URL", ""), env.get("SUPABASE_SERVICE_ROLE_KEY", ""))
