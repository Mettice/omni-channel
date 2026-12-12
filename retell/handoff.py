"""
Handing a customer to a person (design 5).

Step 1: checks the contact detail on an escalation. Customers are anonymous, so
a ticket without a real email or phone number is one nobody can act on, and one
with an invented address is worse.
"""
import re
from typing import Optional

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
