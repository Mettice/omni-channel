"""
n8n webhook integration for Omni AI.

Detection lives in embeddings.detect_intents_hybrid; this module only fires
the webhook for one already-detected intent.
"""
import httpx

try:
    from .config import (
        N8N_WEBHOOK_BASE,
        DOMAIN,
        WEBHOOK_TIMEOUT,
        logger
    )
except ImportError:
    from config import (
        N8N_WEBHOOK_BASE,
        DOMAIN,
        WEBHOOK_TIMEOUT,
        logger
    )


async def trigger_intent_webhook(
    customer_id: str,
    message: str,
    channel: str,
    intent_name: str,
    webhook_path: str
) -> bool:
    """
    POST one detected intent to its n8n webhook.

    Returns True only if n8n answered HTTP 200.
    """
    if not N8N_WEBHOOK_BASE:
        return False

    webhook_url = f"{N8N_WEBHOOK_BASE}{webhook_path}"
    try:
        async with httpx.AsyncClient() as client:
            res = await client.post(
                webhook_url,
                json={
                    "customer_id": customer_id,
                    "message": message,
                    "channel": channel,
                    "intent": intent_name,
                    "domain": DOMAIN
                },
                timeout=WEBHOOK_TIMEOUT
            )
        if res.status_code == 200:
            logger.info(f"[{DOMAIN}] Triggered intent '{intent_name}' for customer {customer_id}")
            return True
        logger.warning(f"Webhook returned {res.status_code} for intent '{intent_name}'")
    except httpx.TimeoutException:
        logger.warning(f"Webhook timeout for intent '{intent_name}'")
    except httpx.RequestError as e:
        logger.error(f"Webhook error ({intent_name}): {e}")
    return False
