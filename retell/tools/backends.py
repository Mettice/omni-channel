"""
Where tools run (design 4).

A backend gets ALREADY-VALIDATED arguments, the customer from the session
(never from the model), and an idempotency key: the same key must never do
the same action twice. It returns a dict that goes back to the LLM. Expected
failures ("no such shipment") are returned as {"error": ...}, not raised, so
the model can explain them to the customer.

DemoBackend: invented fixture data (demo_data.json), no network. Honest for a
portfolio demo, and the tests run offline. N8nBackend (webhooks) comes in
step 4-5.
"""
import hashlib
import json
import os
from typing import Protocol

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
            return {"error": "No shipment found with that reference. Please check the SHP- number."}
        return {"reference": args["reference"], **shipment}

    def _request_quote(self, args: dict, key: str) -> dict:
        unknown = [i["product_code"] for i in args["items"] if i["product_code"] not in self.catalogue]
        if unknown:
            return {"error": f"Unknown product code(s): {', '.join(unknown)}"}
        return {"status": "submitted", "quote_ref": _ref("Q", key)}

    def _escalate_to_human(self, args: dict, key: str) -> dict:
        return {"status": "escalated", "ticket_ref": _ref("T", key)}
