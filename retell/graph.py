"""
One turn, a chat message or what a caller just said, as a LangGraph graph (design 6).

    START -> route -> wants a person, or gave a contact -> handoff -> END
                   -> anything else -> retrieve -> agent -> check_reply -> END
          on calls -> the caller is silent        -> check_in, then goodbye -> END
                   -> "say that again"            -> repeat -> END
                   -> "that's all, bye"           -> goodbye -> END

The graph decides what runs next. It is not the safety guard: confirmation and
run-once stay in ActionRunner and its database table, because a graph can't
stop two requests from racing.

Chat and calls take the same route. On a call (ChatContext.voice is set) the nodes
speak as they go, and use the voice rules: ask for a phone number and read it back.

ChatState is what the steps fill in. ChatContext is what the server fixes for
this one turn: who the customer is, what they may use, and the functions
that reach the outside world (so tests can pass fakes).
"""
from dataclasses import dataclass
from typing import Any, Callable, Optional, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

try:
    from .agent import run_turn
    from .dialogue import (
        CHECK_IN, GOODBYE, asks_to_repeat, checked_in, for_rules, last_heard, only_says_here, wants_to_end)
    from .handoff import (
        ASK_REPLY, SECOND_MISS_REPLY, VOICE_ASK_REPLY, VOICE_SECOND_MISS, Handoff, after_reply,
        before_reply, before_voice_reply, for_speech, open_ticket, read_back)
    from .kb.prompting import build_kb_instructions
except ImportError:  # flat import mode (python retell/server.py)
    from agent import run_turn
    from dialogue import (
        CHECK_IN, GOODBYE, asks_to_repeat, checked_in, for_rules, last_heard, only_says_here, wants_to_end)
    from handoff import (
        ASK_REPLY, SECOND_MISS_REPLY, VOICE_ASK_REPLY, VOICE_SECOND_MISS, Handoff, after_reply,
        before_reply, before_voice_reply, for_speech, open_ticket, read_back)
    from kb.prompting import build_kb_instructions


class ChatState(TypedDict, total=False):
    earlier: list                # on a call: messages from before it. The handoff rules ignore these
    history: list                # this conversation, without the current message
    message: str
    silent: bool                 # on a call: no message, the caller has gone quiet
    last_reply: str              # on a call: the last reply we sent, for "say that again"
    next: str                    # the node chosen by route
    handoff: Optional[Handoff]
    passages: Optional[list]     # None = knowledge base off
    response: str
    tools_used: Optional[list]   # None = the model answered with tools off
    end_call: bool               # set by goodbye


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
    return {"next": "retrieve"}


async def _check_in(state: ChatState, runtime: Runtime[ChatContext]) -> dict:
    await runtime.context.voice.say(CHECK_IN)
    return {"response": CHECK_IN, "tools_used": []}


async def _goodbye(state: ChatState, runtime: Runtime[ChatContext]) -> dict:
    await runtime.context.voice.say(GOODBYE)
    return {"response": GOODBYE, "tools_used": [], "end_call": True}


async def _repeat(state: ChatState, runtime: Runtime[ChatContext]) -> dict:
    text = last_heard(state["history"], state.get("last_reply", ""))
    await runtime.context.voice.say(text, spoken=for_speech(text))
    return {"response": text, "tools_used": []}


async def _handoff(state: ChatState, runtime: Runtime[ChatContext]) -> dict:
    ctx, handoff = runtime.context, state["handoff"]
    tools_used, spoken = [], ""
    if handoff.action == "open_ticket":
        words = _customer_words(state["history"]) + [state["message"]] if ctx.voice else None
        response, ok = await open_ticket(ctx.runner, ctx.customer_id, handoff, words=words)
        tools_used, spoken = [{"name": "escalate_to_human", "ok": ok}], for_speech(response)
    elif handoff.action == "read_back":
        response = read_back(handoff.contact)
    else:
        response = VOICE_ASK_REPLY if ctx.voice else ASK_REPLY
    if ctx.voice:
        await ctx.voice.say(response, spoken=spoken)
    return {"response": response, "tools_used": tools_used}


async def _retrieve(state: ChatState, runtime: Runtime[ChatContext]) -> dict:
    search = runtime.context.retrieve
    return {"passages": await search(state["message"], _all_messages(state)) if search else None}


async def _agent(state: ChatState, runtime: Runtime[ChatContext]) -> dict:
    ctx = runtime.context
    prompt = ctx.system_prompt
    if state["passages"] is not None:
        prompt += "\n\n" + build_kb_instructions(
            state["passages"], voice=bool(ctx.voice), tools_available=bool(ctx.tools), can_escalate=ctx.can_escalate)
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
    return {"response": ctx.voice.text if ctx.voice else reply.text, "tools_used": reply.tools_used}


async def _check_reply(state: ChatState, runtime: Runtime[ChatContext]) -> dict:
    ctx = runtime.context
    if not (ctx.can_escalate and after_reply(state["history"], state["response"])):
        return {}
    if not ctx.voice:
        return {"response": SECOND_MISS_REPLY}
    await ctx.voice.say(VOICE_SECOND_MISS)  # the reply is already spoken: we can only add to it
    return {"response": ctx.voice.text}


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
    .add_edge(START, "route")
    .add_conditional_edges("route", lambda state: state["next"],
                           ["check_in", "goodbye", "repeat", "handoff", "retrieve"])
    .add_edge("check_in", END)
    .add_edge("goodbye", END)
    .add_edge("repeat", END)
    .add_edge("handoff", END)
    .add_edge("retrieve", "agent")
    .add_edge("agent", "check_reply")
    .add_edge("check_reply", END)
    .compile()
)


async def run_chat_turn(history: list, message: str, context: ChatContext, earlier: list = (),
                        silent: bool = False, last_reply: str = "") -> ChatState:
    return await CHAT_GRAPH.ainvoke(
        {"earlier": list(earlier), "history": history, "message": message, "silent": silent,
         "last_reply": last_reply}, context=context)
