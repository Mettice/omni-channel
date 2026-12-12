"""
Handing a customer to a person (design 5).

The model can escalate by itself; this is the safety net under it, in code so it
can be tested and can't be talked out of it:

- before_reply: the customer asks for a person -> ask once for an email or phone
  number, then open a ticket. The LLM is not called.
- after_reply:  the bot couldn't answer twice in a row -> ask for a contact.
- open_ticket:  runs escalate_to_human and tells the customer what really happened.

Where the customer is in this is read from the recent messages: no extra state.

contact_error checks the contact detail on every escalation, the model's too.
Customers are anonymous, so a ticket without a real email or phone number is one
nobody can act on, and one with an invented address is worse.
"""
import re
from datetime import timedelta
from typing import NamedTuple, Optional

try:
    from .config import logger
    from .kb.prompting import DONT_KNOW_OFFER, is_dont_know
except ImportError:  # flat import mode (python retell/server.py)
    from config import logger
    from kb.prompting import DONT_KNOW_OFFER, is_dont_know

ASK_CONTACT = "What's the best email or phone number to reach you?"
ASK_REPLY = f"Of course. {ASK_CONTACT}"
SECOND_MISS_REPLY = f"I don't know that one either. Let me get a person to help. {ASK_CONTACT}"
COOLDOWN = timedelta(hours=2)  # one ticket per customer in this time

# Asking for a person, not merely complaining: the knowledge base explains how to file a complaint
_PERSON = re.compile(
    r"\b(?:(?:a|an actual|another) (?:real |live |actual )?(?:human|person)|real person|human agent|"
    r"(?:a|the|your) (?:manager|supervisor)|someone (?:senior|in charge|real)|"
    r"(?:speak|talk) (?:to|with) (?:someone|somebody|an? agent)|escalate)\b", re.IGNORECASE)
_YES = re.compile(r"\W*(?:(?:yes|yeah|yep|sure|ok|okay|please|please do|go ahead|thanks|thank you)\W*)+", re.IGNORECASE)
# Stricter than _PHONE below: this one searches free text, where dates and container numbers look similar
_PHONE_IN_TEXT = re.compile(r"(?<![\w-])\+?\(?\d(?:[\s().\-/]{0,2}\d){7,14}(?![\w-])")
_DATE = re.compile(r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{4}")

_EMAIL = re.compile(r"[^\s@,;:<>()]+@[^\s@,;:<>()]+\.[a-z]{2,}", re.IGNORECASE)
_PHONE = re.compile(r"\+?\d(?:[\s().\-/]{0,2}\d){6,14}")  # 7 to 15 digits, usual separators


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def contact_error(contact: str, customer_words: Optional[list[str]]) -> Optional[str]:
    """
    Why this contact can't be used, or None if it can. "" = the customer gave none.

    customer_words: the customer's own messages; the contact must be in one of them.
    None skips that check, for voice: "ana at example dot com" never matches word for word.
    """
    contact = contact.strip()
    if not contact:
        return None
    is_email = bool(_EMAIL.fullmatch(contact))
    if not is_email and not _PHONE.fullmatch(contact):
        return "contact must be an email address or phone number, or empty if the customer gave none"
    if customer_words is None:
        return None
    for text in customer_words:
        if is_email:
            found = [m.rstrip(".").lower() for m in _EMAIL.findall(text)]
            if contact.lower() in found:
                return None
        # Country code or leading 0 may be added or dropped, so compare the last 9 digits
        elif any(_digits(m)[-9:] == _digits(contact)[-9:] for m in _PHONE.findall(text)):
            return None
    return "The customer did not write that contact. Ask them for an email or phone number; never guess one."


class Handoff(NamedTuple):
    action: str        # "ask_contact" or "open_ticket"
    reason: str        # a reason escalate_to_human accepts
    contact: str = ""


def _find_email(text: str) -> str:
    match = _EMAIL.search(text)
    return match.group() if match else ""


def _find_contact(text: str) -> str:
    phones = [m.strip() for m in _PHONE_IN_TEXT.findall(text) if not _DATE.fullmatch(m.strip())]
    return _find_email(text) or (phones[0] if phones else "")


def _said(history: list[dict], role: str) -> list[str]:
    return [m["content"] for m in history if m["role"] == role]


def before_reply(history: list[dict], message: str) -> Optional[Handoff]:
    """What to do instead of calling the LLM, or None for a normal reply."""
    agent = _said(history, "assistant")
    last = agent[-1] if agent else ""
    if ASK_CONTACT in last:
        contact = _find_contact(message)
        if contact:
            return Handoff("open_ticket", "cannot_answer" if is_dont_know(last) else "customer_request", contact)
    if not _PERSON.search(message) and not (DONT_KNOW_OFFER in last and _YES.fullmatch(message)):
        return None  # includes a customer who ignored our question and asked something else
    # An earlier email can be reused; an earlier number may be an order or a quantity, so only this message's
    earlier = [e for e in map(_find_email, _said(history, "user")) if e]
    contact = _find_contact(message) or (earlier[-1] if earlier else "")
    if contact or any(ASK_CONTACT in text for text in agent):
        return Handoff("open_ticket", "customer_request", contact)
    return Handoff("ask_contact", "customer_request")


def after_reply(history: list[dict], reply: str) -> Optional[Handoff]:
    """Second miss in a row: ask for a contact. Never opens a ticket: the customer hasn't asked for one."""
    agent = _said(history, "assistant")
    if not is_dont_know(reply) or not agent or not is_dont_know(agent[-1]):
        return None
    if any(ASK_CONTACT in text for text in agent):
        return None  # already asked, and they chose to carry on
    return Handoff("ask_contact", "cannot_answer")


async def open_ticket(runner, customer_id: str, handoff: Handoff) -> tuple[str, bool]:
    """Escalate through the ActionRunner. Returns (what to tell the customer, whether a ticket exists)."""
    words = [w for w in runner.customer_words or [] if w]
    args = {"reason": handoff.reason, "contact": handoff.contact,
            "summary": "Last messages: " + " / ".join(w[:150] for w in words[-3:])}
    try:
        recent = await runner.recent_done("escalate_to_human", customer_id, COOLDOWN)
        # A ticket without a contact doesn't stop a second one that has it
        if recent and (recent["args"].get("contact") or not handoff.contact):
            ref = (recent.get("result") or {}).get("ticket_ref")
            return f"Our team already has your request{f', reference {ref}' if ref else ''}.", True
        result = await runner.run("escalate_to_human", args, customer_id, "")
    except Exception as e:
        logger.error(f"Handoff failed before a ticket was sent: {type(e).__name__}")
        result = {"error": "not sent"}
    if "error" not in result:
        ref = result.get("ticket_ref")
        reply = "Thanks, I've passed this to our team." + (f" Your reference is {ref}." if ref else "")
        if not handoff.contact:
            reply += " We have no contact details for you, so please keep that reference."
        return reply, True
    if result.get("reference"):
        return (f"I couldn't confirm that your request reached our team. If you don't hear from us, "
                f"please contact us and quote {result['reference']}."), False
    return "Sorry, I couldn't reach our team just now. Please try again in a few minutes.", False
