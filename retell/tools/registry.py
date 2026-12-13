"""
Tool registry and argument validation (design 4, step 1).

The LLM returns a tool call as a name plus a JSON string of arguments.
parse_tool_call turns that into (Tool, args) or raises ToolArgsError, and
NOTHING runs before it succeeds. Error messages are short and go back to the
model, so it can correct itself.

Schemas use OpenAI strict mode: every property required, no extra keys. So
the model can't add a "customer_id": the customer always comes from the
session (design 2e).

The validator covers only the JSON Schema subset these tools use (object,
array, string, integer, enum, pattern, min/max). Small enough to read in one
go, and no new dependency.
"""
import json
import re
from dataclasses import dataclass


class ToolArgsError(ValueError):
    """Unknown tool or invalid arguments. The message is safe to show the model."""


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict           # JSON Schema of the arguments
    kind: str                  # "read" (looks something up) or "write" (changes something)
    needs_confirmation: bool   # write tools that must get the customer's "yes" first (step 4-3)
    needs_contact: bool = False  # pointless without an email or phone number to answer to

    def openai_schema(self) -> dict:
        return {"type": "function", "function": {
            "name": self.name, "description": self.description,
            "parameters": self.parameters, "strict": True}}


def _obj(properties: dict) -> dict:
    return {"type": "object", "properties": properties,
            "required": list(properties), "additionalProperties": False}


# Shape of a product code; whether it EXISTS is the backend's job (catalogue).
PRODUCT_CODE = r"^(OIL|GRN|HH|BEV)-[A-Z0-9]+(-[A-Z0-9]+)*$"

FMCG_TOOLS = [
    Tool(
        name="track_shipment",
        description="Look up the current status of one shipment by its reference (SHP- and 5 digits). "
                    "Use when the customer asks where an order or shipment is.",
        parameters=_obj({"reference": {"type": "string", "pattern": r"^SHP-\d{5}$",
                                       "description": "Shipment reference, e.g. SHP-48213"}}),
        kind="read", needs_confirmation=False,
    ),
    Tool(
        name="request_quote",
        description="Send a quote request to the sales team. Only after the customer has given product "
                    "codes, quantities, destination country, delivery terms, and where to send the quote.",
        parameters=_obj({
            "items": {"type": "array", "minItems": 1, "maxItems": 10, "items": _obj({
                "product_code": {"type": "string", "pattern": PRODUCT_CODE, "maxLength": 20,
                                 "description": "Product code, e.g. OIL-SF-5L"},
                "quantity": {"type": "integer", "minimum": 1, "maximum": 100000,
                             "description": "Number of cartons (tonnes for bulk goods)"},
            })},
            "destination_country": {"type": "string", "minLength": 2, "maxLength": 56},
            "incoterm": {"type": "string", "enum": ["FOB", "CIF", "DAP"]},
            "contact": {"type": "string", "maxLength": 120,
                        "description": "Email or phone number for the quote, exactly as the customer gave it. "
                                       "Ask for it before calling; on a call, ask for a phone number."},
        }),
        kind="write", needs_confirmation=True, needs_contact=True,
    ),
    Tool(
        name="escalate_to_human",
        description="Hand the conversation to a human agent. Use when the customer asks for a person, "
                    "is upset, or you cannot help.",
        parameters=_obj({
            "reason": {"type": "string",
                       "enum": ["customer_request", "cannot_answer", "complaint", "other"]},
            "summary": {"type": "string", "minLength": 1, "maxLength": 500,
                        "description": "One or two sentences for the human agent"},
            "contact": {"type": "string", "maxLength": 120,
                        "description": "Email or phone number exactly as the customer gave it. Ask for it "
                                       "once before calling. Empty string if they don't want to give one."},
        }),
        kind="write", needs_confirmation=False,
    ),
]

REGISTRY: dict[str, list[Tool]] = {"fmcg": FMCG_TOOLS}


def tools_for(domain: str) -> list[Tool]:
    """Tools available in a domain; domains without tools keep the old intent detector."""
    return list(REGISTRY.get(domain, []))


def parse_tool_call(name: str, arguments: str, domain: str) -> tuple[Tool, dict]:
    tool = next((t for t in tools_for(domain) if t.name == name), None)
    if tool is None:
        raise ToolArgsError(f"Unknown tool: {name[:40]}")
    try:
        args = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        raise ToolArgsError("Arguments are not valid JSON")
    return tool, validate_args(tool.parameters, args)


def validate_args(schema: dict, value, path: str = "") -> dict:
    _check(schema, value, path or "arguments")
    return value


def _check(schema: dict, value, path: str) -> None:
    kind = schema.get("type")
    if kind == "object":
        if not isinstance(value, dict):
            raise ToolArgsError(f"{path} must be an object")
        props = schema.get("properties", {})
        extra = [k for k in value if k not in props]
        if extra and schema.get("additionalProperties") is False:
            raise ToolArgsError(f"{path}: unexpected field {str(extra[0])[:40]}")
        for key in schema.get("required", []):
            if key not in value:
                raise ToolArgsError(f"{_join(path, key)} is required")
        for key, sub in props.items():
            if key in value:
                _check(sub, value[key], _join(path, key))
    elif kind == "array":
        if not isinstance(value, list):
            raise ToolArgsError(f"{path} must be a list")
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", 10**9):
            raise ToolArgsError(f"{path} must have {schema.get('minItems', 0)}-{schema.get('maxItems')} items")
        for i, item in enumerate(value):
            _check(schema["items"], item, f"{path}[{i}]")
    elif kind == "string":
        if not isinstance(value, str):
            raise ToolArgsError(f"{path} must be text")
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", 10**9):
            raise ToolArgsError(f"{path} has the wrong length")
        if "enum" in schema and value not in schema["enum"]:
            raise ToolArgsError(f"{path} must be one of {', '.join(schema['enum'])}")
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            raise ToolArgsError(f"{path} has the wrong format")
    elif kind == "integer":
        # bool is a subclass of int in Python: reject it explicitly
        if not isinstance(value, int) or isinstance(value, bool):
            raise ToolArgsError(f"{path} must be a whole number")
        if not schema.get("minimum", -10**18) <= value <= schema.get("maximum", 10**18):
            raise ToolArgsError(f"{path} is out of range")
    else:
        raise ToolArgsError(f"{path}: unsupported schema type")  # a bug in our schema, not the model's


def _join(path: str, key: str) -> str:
    return key if path == "arguments" else f"{path}.{key}"
