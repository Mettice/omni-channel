"""
One turn, a chat message or what a caller just said, as a LangGraph graph (design 6).

    START -> route -> wants a person, or gave a contact -> handoff -> END
                   -> anything else -> retrieve -> agent -> check_reply -> remember -> END
          on calls -> the caller is silent        -> check_in, then goodbye -> END
                   -> "say that again"            -> repeat -> END
                   -> "that's all, bye"           -> goodbye -> END

The graph decides what runs next. It is not the safety guard: confirmation and
run-once stay in ActionRunner and its database table, because a graph can't
stop two requests from racing.

Chat and calls take the same route. On a call (ChatContext.voice is set) the nodes
speak as they go, and use the voice rules: ask for a phone number and read it back.

One thing is remembered between messages: the question the customer hasn't answered yet.
The checkpointer saves it under a thread_id, one per call or chat customer. Every other
field is ForThisTurn: saved fields come back on the next message, so a saved end_call
would hang up on the caller's next sentence, and saved messages would be a second copy
of what the customer said.

ChatState is what the steps fill in. ChatContext is what the server fixes for
this one turn: who the customer is, what they may use, and the functions
that reach the outside world (so tests can pass fakes).
"""
import asyncio
import time
from dataclasses import dataclass
from typing import Annotated, Any, Callable, Optional, TypedDict

from langgraph.channels import UntrackedValue as ForThisTurn
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

try:
    from .agent import run_turn
    from .dialogue import (
        CHECK_IN, GOODBYE, OPEN_QUESTION_NOTE, asks_to_repeat, checked_in, for_rules, is_side_question,
        last_heard, only_says_here, open_question, wants_to_end, was_heard)
    from .handoff import (
        ASK_REPLY, SECOND_MISS_REPLY, VOICE_ASK_REPLY, VOICE_SECOND_MISS, Handoff, after_reply,
        before_reply, before_voice_reply, open_ticket, read_back)
    from .kb.prompting import build_kb_instructions
except ImportError:  # flat import mode (python retell/server.py)
    from agent import run_turn
    from dialogue import (
        CHECK_IN, GOODBYE, OPEN_QUESTION_NOTE, asks_to_repeat, checked_in, for_rules, is_side_question,
        last_heard, only_says_here, open_question, wants_to_end, was_heard)
    from handoff import (
        ASK_REPLY, SECOND_MISS_REPLY, VOICE_ASK_REPLY, VOICE_SECOND_MISS, Handoff, after_reply,
        before_reply, before_voice_reply, open_ticket, read_back)
    from kb.prompting import build_kb_instructions


QUESTION_TTL = 3600  # seconds; coming back to an older question would be odd


class OpenQuestion(TypedDict):
    text: str
    asked_at: float
    returned_in: str             # the turn in which we came back to it; "" = not yet


class ChatState(TypedDict, total=False):
    earlier: Annotated[list, ForThisTurn]  # on a call: messages from before it. The handoff rules ignore these
    history: Annotated[list, ForThisTurn]  # this conversation, without the current message
    message: Annotated[str, ForThisTurn]
    silent: Annotated[bool, ForThisTurn]  # on a call: no message, the caller has gone quiet
    last_reply: Annotated[str, ForThisTurn]  # on a call: the last reply we sent, for "say that again"
    next: Annotated[str, ForThisTurn]  # the node chosen by route
    handoff: Annotated[Optional[Handoff], ForThisTurn]
    passages: Annotated[Optional[list], ForThisTurn]  # None = knowledge base off
    response: Annotated[str, ForThisTurn]
    tools_used: Annotated[Optional[list], ForThisTurn]  # None = the model answered with tools off
    end_call: Annotated[bool, ForThisTurn]  # set by goodbye
    ask_again: Annotated[bool, ForThisTurn]  # the customer asked something else: return to the open question
    waiting: Annotated[bool, ForThisTurn]  # a tool needs the customer's yes
    stage: Annotated[str, ForThisTurn]  # gather, confirm, act, answer, handoff or close: for logs and tests
    open: Optional[OpenQuestion]  # the only field that is saved


@dataclass
class ChatContext:
    customer_id: str
    domain: str
    system_prompt: str
    tools: list
    can_escalate: bool
    runner: Any                   # runs tools; None when there are none
    complete: Callable            # model call that can ask for tools
    plain: Callable               # model call without tools
    retrieve: Optional[Callable]  # knowledge base search; None = off
    thread_id: str                # whose saved state this is; set by the server
    turn_id: str
    voice: Any = None             # on a call: speaks, and keeps what it said in .text


def _all_messages(state: ChatState) -> list:
    return state["earlier"] + state["history"]


def _customer_words(messages: list) -> list:
    return [m["content"] for m in messages if m["role"] == "user"]


async def _route(state: ChatState, runtime: Runtime[ChatContext]) -> dict:
    history, message, voice = state["history"], state["message"], runtime.context.voice
    if voice and state.get("silent"):
        return {"next": "goodbye" if checked_in(history) else "check_in"}
    # Design 5: asking for a person, or giving the contact we asked for, doesn't need the LLM.
    # Before goodbye: "yes, bye" to "Is that right?" must still open the ticket.
    handoff = None
    if runtime.context.can_escalate and not voice:
        handoff = before_reply(history, message)
    elif runtime.context.can_escalate and not (checked_in(history) and only_says_here(message)):
        known = _customer_words(_all_messages(state))  # an email typed in an earlier chat counts
        handoff = before_voice_reply(for_rules(history), message, known)
    if handoff:
        return {"next": "handoff", "handoff": handoff}
    if voice and asks_to_repeat(message) and last_heard(history, state.get("last_reply", "")):
        return {"next": "repeat"}
    if voice and wants_to_end(message, history[-1]["content"] if history else ""):
        return {"next": "goodbye"}
    return {"next": "retrieve", "ask_again": _should_ask_again(state, runtime.context)}


def _should_ask_again(state: ChatState, ctx: ChatContext) -> bool:
    question = state.get("open")
    if not question or not is_side_question(state["message"]) or time.time() - question["asked_at"] > QUESTION_TTL:
        return False
    if ctx.voice and not was_heard(question["text"], state["history"]):
        return False
    # Once. But Retell can discard a reply and ask again for the same turn: that one didn't count
    return question["returned_in"] in ("", ctx.turn_id)


async def _check_in(state: ChatState, runtime: Runtime[ChatContext]) -> dict:
    await runtime.context.voice.say(CHECK_IN)
    return {"response": CHECK_IN, "tools_used": []}


async def _goodbye(state: ChatState, runtime: Runtime[ChatContext]) -> dict:
    await runtime.context.voice.say(GOODBYE)
    return {"response": GOODBYE, "tools_used": [], "end_call": True, "stage": "close", "open": None}


async def _repeat(state: ChatState, runtime: Runtime[ChatContext]) -> dict:
    text = last_heard(state["history"], state.get("last_reply", ""))
    await runtime.context.voice.say(text)
    return {"response": text, "tools_used": []}


async def _handoff(state: ChatState, runtime: Runtime[ChatContext]) -> dict:
    ctx, handoff = runtime.context, state["handoff"]
    tools_used = []
    if handoff.action == "open_ticket":
        words = _customer_words(state["history"]) + [state["message"]] if ctx.voice else None
        response, ok = await open_ticket(ctx.runner, ctx.customer_id, handoff, words=words)
        tools_used = [{"name": "escalate_to_human", "ok": ok}]
    elif handoff.action == "read_back":
        response = read_back(handoff.contact)
    else:
        response = VOICE_ASK_REPLY if ctx.voice else ASK_REPLY
    if ctx.voice:
        await ctx.voice.say(response)
    return {"response": response, "tools_used": tools_used, "stage": "handoff", "open": None}


async def _retrieve(state: ChatState, runtime: Runtime[ChatContext]) -> dict:
    search = runtime.context.retrieve
    return {"passages": await search(state["message"], _all_messages(state)) if search else None}


async def _agent(state: ChatState, runtime: Runtime[ChatContext]) -> dict:
    ctx = runtime.context
    prompt = ctx.system_prompt
    if state["passages"] is not None:
        prompt += "\n\n" + build_kb_instructions(
            state["passages"], voice=bool(ctx.voice), tools_available=bool(ctx.tools), can_escalate=ctx.can_escalate)
    if state["ask_again"]:
        prompt += "\n\n" + OPEN_QUESTION_NOTE
    messages = [{"role": "system", "content": prompt}, *_all_messages(state)]
    if state["message"]:  # empty when Retell wants a reply but the caller said nothing new
        messages.append({"role": "user", "content": state["message"]})
    if not ctx.tools:
        return {"response": await ctx.plain(messages), "tools_used": None}
    # Called here, not added as a node: a subgraph hands back its whole message list, and
    # appending that to ours would repeat the conversation. We only want its answer.
    reply = await run_turn(messages, ctx.tools, ctx.complete, ctx.runner,
                           customer_id=ctx.customer_id, domain=ctx.domain)
    # A call may have spoken in several rounds, with tools in between: keep all of it
    return {"response": ctx.voice.text if ctx.voice else reply.text, "tools_used": reply.tools_used,
            "waiting": reply.waiting}


async def _check_reply(state: ChatState, runtime: Runtime[ChatContext]) -> dict:
    ctx = runtime.context
    if not (ctx.can_escalate and after_reply(state["history"], state["response"])):
        return {}
    if not ctx.voice:
        return {"response": SECOND_MISS_REPLY}
    await ctx.voice.say(VOICE_SECOND_MISS)  # the reply is already spoken: we can only add to it
    return {"response": ctx.voice.text}


async def _remember(state: ChatState, runtime: Runtime[ChatContext]) -> dict:
    ctx, asked = runtime.context, open_question(state["response"])
    done = {t["name"] for t in state["tools_used"] or [] if t["ok"]}
    if state.get("waiting"):
        stage = "confirm"
    elif done & {t.name for t in ctx.tools if t.kind == "write"}:
        stage = "act"
    else:
        stage = "gather" if asked else "answer"
    if state["ask_again"]:
        return {"stage": stage, "open": {**state["open"], "returned_in": ctx.turn_id}}
    return {"stage": stage, "open": {"text": asked, "asked_at": time.time(), "returned_in": ""} if asked else None}


# In memory: a restart forgets the open questions, and each server process has its own
CHECKPOINTS = InMemorySaver()

CHAT_GRAPH = (
    StateGraph(ChatState, context_schema=ChatContext)
    .add_node("route", _route)
    .add_node("check_in", _check_in)
    .add_node("goodbye", _goodbye)
    .add_node("repeat", _repeat)
    .add_node("handoff", _handoff)
    .add_node("retrieve", _retrieve)
    .add_node("agent", _agent)
    .add_node("check_reply", _check_reply)
    .add_node("remember", _remember)
    .add_edge(START, "route")
    .add_conditional_edges("route", lambda state: state["next"],
                           ["check_in", "goodbye", "repeat", "handoff", "retrieve"])
    .add_edge("check_in", END)
    .add_edge("goodbye", END)
    .add_edge("repeat", END)
    .add_edge("handoff", END)
    .add_edge("retrieve", "agent")
    .add_edge("agent", "check_reply")
    .add_edge("check_reply", "remember")
    .add_edge("remember", END)
    .compile(checkpointer=CHECKPOINTS)
)


async def forget(thread_id: str) -> None:
    """When a call ends, when no question is open, and after a failed turn."""
    await CHECKPOINTS.adelete_thread(thread_id)


async def run_chat_turn(history: list, message: str, context: ChatContext, earlier: list = (),
                        silent: bool = False, last_reply: str = "") -> ChatState:
    try:
        state = await CHAT_GRAPH.ainvoke(
            {"earlier": list(earlier), "history": history, "message": message, "silent": silent,
             "last_reply": last_reply}, context=context,
            config={"configurable": {"thread_id": context.thread_id}},
            durability="exit")  # save once, at the end: the default also saves the input, so the message
    except asyncio.CancelledError:
        raise  # the caller spoke again: this turn never counted, so a question from before is still open
    except BaseException:
        await forget(context.thread_id)
        raise
    if not state.get("open"):
        await forget(context.thread_id)
    return state
