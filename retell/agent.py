"""
The tool loop (design 4, step 2).

    model -> tool calls? -> check + run each -> results back -> model -> ...

Stops when the model answers with text, or after MAX_TOOL_ROUNDS rounds, when
the model is asked once more with tool_choice "none" so it must answer with
what it has. Every tool call gets exactly one result message (OpenAI rejects
the next request otherwise), including refused and failed ones.

The customer and domain come from the server (the session), never from the
model. The model can only use the tools it was offered.
"""
import hashlib
import json
from dataclasses import dataclass, field

try:
    from .config import logger
    from .tools.registry import Tool, ToolArgsError, parse_tool_call
except ImportError:
    from config import logger
    from tools.registry import Tool, ToolArgsError, parse_tool_call

MAX_TOOL_ROUNDS = 3       # bounds latency and cost per customer message
MAX_CALLS_PER_ROUND = 5   # the model may ask for several tools at once; cap it


@dataclass
class AgentReply:
    text: str
    tools_used: list = field(default_factory=list)  # [{"name", "ok"}], for the response and logs


async def run_turn(messages: list, tools: list[Tool], complete, backend,
                   customer_id: str, domain: str, max_rounds: int = MAX_TOOL_ROUNDS) -> AgentReply:
    """
    complete(messages, tools, tool_choice) -> assistant message dict (llm.chat_completion).
    backend.run(tool, args, customer_id, idempotency_key) -> result dict.
    """
    schemas = [t.openai_schema() for t in tools]
    offered = {t.name for t in tools}
    work = list(messages)  # never mutate the caller's list
    used = []

    for _ in range(max_rounds):
        msg = await complete(work, schemas, "auto")
        calls = msg.get("tool_calls") or []
        if not calls:
            return AgentReply(msg.get("content") or "", used)
        work.append({"role": "assistant", "content": msg.get("content"), "tool_calls": calls})
        for i, call in enumerate(calls):
            name = str(call.get("function", {}).get("name", ""))[:40]
            if i >= MAX_CALLS_PER_ROUND:
                result, ok = {"error": "Too many tool calls at once. Ask for fewer."}, False
            elif name not in offered:
                result, ok = {"error": f"Unknown tool: {name}"}, False
            else:
                result, ok = await _execute(name, call["function"].get("arguments"), domain, backend, customer_id)
            used.append({"name": name, "ok": ok})
            work.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": json.dumps(result)})

    final = await complete(work, schemas, "none")  # out of rounds: answer now, no more tools
    return AgentReply(final.get("content") or "", used)


def idempotency_key(customer_id: str, tool: str, args: dict) -> str:
    canonical = json.dumps(args, sort_keys=True, separators=(",", ":"))
    return f"{customer_id}:{tool}:{hashlib.sha256(canonical.encode()).hexdigest()[:16]}"


async def _execute(name: str, arguments, domain: str, backend, customer_id: str):
    try:
        tool, args = parse_tool_call(name, arguments or "{}", domain)
    except ToolArgsError as e:
        return {"error": str(e)}, False  # nothing ran; the model can fix its arguments
    try:
        result = await backend.run(tool.name, args, customer_id, idempotency_key(customer_id, tool.name, args))
    except Exception as e:
        # Internals go to the log, not to the model (and so not to the customer)
        logger.error(f"Tool {tool.name} failed: {e}", exc_info=True)
        return {"error": "The tool is not working right now. Tell the customer, and do not guess the answer."}, False
    return result, "error" not in result
