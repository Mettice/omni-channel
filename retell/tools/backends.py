"""
Where tools run (design 4).

A backend gets ALREADY-VALIDATED arguments, the customer from the session
(never from the model), and an idempotency key: the same key must never do
the same action twice. It returns a dict that goes back to the LLM. Expected
failures ("no such shipment") are returned as {"error": ...}, not raised, so
the model can explain them to the customer.

DemoBackend: invented fixture data (demo_data.json), no network. Honest for a
portfolio demo, and the tests run offline.

N8nBackend: one n8n webhook per tool (n8n-workflows/).

SupabaseBackend: tables in our own database (design 8, migration 005).
"""
import asyncio
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import NamedTuple, Optional, Protocol

import httpx

try:
    from ..config import DOMAIN, WEBHOOK_TIMEOUT, logger
except ImportError:  # flat import mode (python retell/server.py)
    from config import DOMAIN, WEBHOOK_TIMEOUT, logger

DEMO_DATA = os.path.join(os.path.dirname(__file__), "demo_data.json")


class ToolBackend(Protocol):
    async def run(self, tool: str, args: dict, customer_id: str, idempotency_key: str) -> dict: ...


def _ref(prefix: str, idempotency_key: str) -> str:
    # Derived from the key, so a retry with the same key returns the same reference
    return f"{prefix}-{hashlib.sha256(idempotency_key.encode()).hexdigest()[:6].upper()}"


class DemoBackend:
    def __init__(self, path: str = DEMO_DATA):
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        self.shipments: dict = data["shipments"]
        self.catalogue: set = set(data["catalogue"])

    async def run(self, tool: str, args: dict, customer_id: str, idempotency_key: str) -> dict:
        handler = getattr(self, f"_{tool}", None)
        if handler is None:
            return {"error": f"Tool {tool} is not available"}
        return handler(args, idempotency_key)

    def _track_shipment(self, args: dict, key: str) -> dict:
        shipment = self.shipments.get(args["reference"])
        if shipment is None:
            return {"error": NOT_FOUND}
        return {"reference": args["reference"], **shipment}

    def _request_quote(self, args: dict, key: str) -> dict:
        unknown = [i["product_code"] for i in args["items"] if i["product_code"] not in self.catalogue]
        if unknown:
            return {"error": f"Unknown product code(s): {', '.join(unknown)}"}
        return {"status": "submitted", "quote_ref": _ref("Q", key)}

    def _escalate_to_human(self, args: dict, key: str) -> dict:
        return {"status": "escalated", "ticket_ref": _ref("T", key)}


NOT_FOUND = "No shipment found with that reference. Please check the SHP- number."
UNAVAILABLE = ("This service is not available right now. Nothing was sent. "
               "Tell the customer, and do not guess the answer.")


def _unconfirmed(reference: str) -> dict:
    return {"error": f"No confirmation came back, so it is not known whether the request went through. "
                     f"Tell the customer this, give them reference {reference}, "
                     f"and do not say it was sent.", "reference": reference}


class N8nTool(NamedTuple):
    path: str
    ref_prefix: Optional[str]   # None = read tool
    done_status: Optional[str]  # a write is done only if the workflow answers this status


N8N_TOOLS = {
    "track_shipment": N8nTool("/track-shipment", None, None),
    "request_quote": N8nTool("/request-quote", "Q", "submitted"),
    "escalate_to_human": N8nTool("/escalate", "T", "escalated"),
}
MAX_REPLY_BYTES = 4096  # the reply goes into the prompt


class N8nBackend:
    """
    POSTs {tool, customer_id, args, reference, domain} and returns the workflow's JSON.

    Never retries. After a timeout on a write nobody knows whether it happened, so the
    model is told exactly that. The reference is made here and sent along: the customer
    gets one that staff can search for even when the reply is lost.
    """

    def __init__(self, base_url: str, timeout: float = WEBHOOK_TIMEOUT, transport=None):
        self._base, self._timeout, self._transport = base_url.rstrip("/"), timeout, transport

    async def run(self, tool: str, args: dict, customer_id: str, idempotency_key: str) -> dict:
        spec = N8N_TOOLS.get(tool)
        if spec is None:
            return {"error": f"Tool {tool} is not available"}
        unavailable = {"error": UNAVAILABLE}
        if not self._base:
            return unavailable

        body = {"tool": tool, "customer_id": customer_id, "args": args, "domain": DOMAIN}
        failed = unavailable
        if spec.ref_prefix:
            body["reference"] = _ref(spec.ref_prefix, idempotency_key)
            failed = _unconfirmed(body["reference"])
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=self._timeout) as client:
                res = await client.post(self._base + spec.path, json=body,
                                        headers={"Idempotency-Key": idempotency_key})
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            logger.error(f"n8n tool {tool}: cannot connect: {type(e).__name__}")
            return unavailable
        except httpx.HTTPError as e:
            logger.error(f"n8n tool {tool}: no reply: {type(e).__name__}")
            return failed
        if 400 <= res.status_code < 500:  # refused before the workflow ran, e.g. 404 = not active
            logger.error(f"n8n tool {tool}: HTTP {res.status_code}")
            return unavailable

        try:
            result = res.json() if res.status_code == 200 and len(res.content) <= MAX_REPLY_BYTES else None
        except ValueError:
            result = None
        if isinstance(result, dict) and ("error" in result or spec.done_status in (None, result.get("status"))):
            return result
        logger.error(f"n8n tool {tool}: unusable reply (HTTP {res.status_code}, {len(res.content)} bytes)")
        return failed


SLACK_TIMEOUT = 5
DATABASE_TIMEOUT = 5  # seconds. supabase-py's own default is 120, and a caller is waiting
# Anyone who knows a reference can ask about it: never a name, an address or a price
SHIPMENT_COLUMNS = "mode,route,status,last_event,eta"
DUPLICATE = "23505"  # Postgres: a unique value is already there


class _NotConfirmed(Exception):
    def __init__(self, reference: str):
        self.reference = reference


def _may_have_arrived(e: Exception) -> bool:
    """False = surely not saved: no connection, or the database refused it."""
    if isinstance(e, httpx.HTTPError):
        return not isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
    code = getattr(e, "code", None)  # a number = an HTTP status without the database's own answer, e.g. 502
    return isinstance(code, int) and not 400 <= code < 500


class SupabaseBackend:
    """
    Tables shipments, products and team_requests, with the server-only service-role key.

    A quote or ticket is one row in team_requests. When no answer comes back, the same row is
    sent once more: the unique idempotency key makes that safe, and its refusal means "saved".
    Looking it up instead would prove nothing, because the first one may still be on its way.

    Then the team gets a Slack message, if there is an address for it. Save first, alert second:
    a saved request without an alert can be found (alerted_at is empty), the other way round can't.
    """

    def __init__(self, url: str = "", service_key: str = "", client=None, slack_url: str = "", slack=None):
        self._url, self._key, self._client = url, service_key, client
        self._slack_url, self._slack = slack_url, slack or httpx
        # In the background: the customer doesn't wait. One at a time, so one request is announced once
        self.alerts = ThreadPoolExecutor(max_workers=1, thread_name_prefix="slack")

    def _db(self):
        if self._client is None:
            if not self._url or not self._key:
                raise ValueError("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are not set")
            from supabase import ClientOptions, create_client
            self._client = create_client(
                self._url, self._key, ClientOptions(postgrest_client_timeout=DATABASE_TIMEOUT))
        return self._client

    async def run(self, tool: str, args: dict, customer_id: str, idempotency_key: str) -> dict:
        handler = getattr(self, f"_{tool}", None)
        if handler is None:
            return {"error": f"Tool {tool} is not available"}
        try:
            return await asyncio.to_thread(handler, args, customer_id, idempotency_key)
        except _NotConfirmed as e:
            logger.error(f"Supabase tool {tool}: not known whether {e.reference} was saved")
            return _unconfirmed(e.reference)
        except Exception as e:
            # 42501 = the table has no grant, PGRST205 = no such table: migration 005 hasn't run
            logger.error(f"Supabase tool {tool}: {type(e).__name__} {getattr(e, 'code', '')}")
            return {"error": UNAVAILABLE}

    def _track_shipment(self, args: dict, customer_id: str, key: str) -> dict:
        rows = (self._db().table("shipments").select(SHIPMENT_COLUMNS)
                .eq("reference", args["reference"]).limit(1).execute().data)
        return {"reference": args["reference"], **rows[0]} if rows else {"error": NOT_FOUND}

    def _request_quote(self, args: dict, customer_id: str, key: str) -> dict:
        codes = [i["product_code"] for i in args["items"]]
        rows = self._db().table("products").select("code").in_("code", codes).eq("active", True).execute().data
        unknown = [c for c in codes if c not in {r["code"] for r in rows}]
        if unknown:
            return {"error": f"Unknown product code(s): {', '.join(unknown)}"}
        reference = self._save("quote", "Q", args, customer_id, key)
        self._announce(reference, f"New quote request {reference}.")
        return {"status": "submitted", "quote_ref": reference}

    def _escalate_to_human(self, args: dict, customer_id: str, key: str) -> dict:
        reference = self._save("ticket", "T", args, customer_id, key)
        self._announce(reference, f"New ticket {reference}. Reason: {args['reason'].replace('_', ' ')}.")
        return {"status": "escalated", "ticket_ref": reference}

    def _announce(self, reference: str, text: str) -> None:
        if self._slack_url:
            self.alerts.submit(self._alert, reference, text)

    def _alert(self, reference: str, text: str) -> None:
        """No contact, summary or customer id in the text: those stay in the database."""
        try:
            table = self._db().table("team_requests")
            rows = table.select("alerted_at").eq("reference", reference).limit(1).execute().data
            if not rows or rows[0]["alerted_at"]:
                return
            self._slack.post(self._slack_url, timeout=SLACK_TIMEOUT, json={
                "text": f"{text} Details: Supabase, table team_requests."}).raise_for_status()
            (self._db().table("team_requests").update({"alerted_at": datetime.now(timezone.utc).isoformat()})
             .eq("reference", reference).execute())
        except Exception as e:  # its message may contain the address, which is a secret
            logger.error(f"No Slack alert for {reference}: {type(e).__name__}. It is in team_requests")

    def _save(self, kind: str, prefix: str, args: dict, customer_id: str, key: str) -> str:
        """Returns the reference of the saved row. Raises _NotConfirmed if nobody knows whether it was saved."""
        row = {"reference": _ref(prefix, key), "idempotency_key": key, "kind": kind, "domain": DOMAIN,
               "customer_id": customer_id, "contact": args["contact"],
               "details": {k: v for k, v in args.items() if k != "contact"}}
        unsure = False
        for attempt in range(1, 5):
            try:
                self._db().table("team_requests").insert(row).execute()
                return row["reference"]
            except Exception as e:
                if getattr(e, "code", None) == DUPLICATE:
                    saved = self._saved_reference(row)
                    if saved:
                        return saved
                    row["reference"] = _ref(prefix, f"{key}:{attempt}")  # another request has this one
                elif unsure:
                    break
                elif _may_have_arrived(e):
                    unsure = True
                else:
                    raise
        raise _NotConfirmed(row["reference"])

    def _saved_reference(self, row: dict) -> Optional[str]:
        try:
            rows = (self._db().table("team_requests").select("reference")
                    .eq("idempotency_key", row["idempotency_key"]).limit(1).execute().data)
        except Exception:
            raise _NotConfirmed(row["reference"])
        return rows[0]["reference"] if rows else None
