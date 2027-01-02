"""Payments, credit top-up, and pricing API endpoints."""

import json
import logging
import os
from decimal import Decimal
from typing import Literal, Optional, TypedDict
from urllib.parse import urlsplit

from fastapi import Request, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict
import stripe

import object_registry
from api_server.shared import app, get_current_user, _public_base_url
from utils.auth_cache import auth_session_cache
from pricing.pricing_controller import PricingController


logger = logging.getLogger(__name__)


class BuyCreditsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package_id: Optional[str] = None
    payment_method: Optional[str] = None
    card_number: Optional[str] = None
    card_exp: Optional[str] = None
    card_cvc: Optional[str] = None
    card_name: Optional[str] = None
    checkout_mode: Optional[bool] = False
    checkout_source: Literal["ios"] | None = None


# ========================================
# Payments & Credit Top-Up API Endpoints
# ========================================

class CreditPackage(TypedDict):
    credits: float
    amount_usd: float
    name: str
    price_id: str


CREDIT_PACKAGES: dict[str, CreditPackage] = {
    "starter": {
        "credits": 100.0, "amount_usd": 5.00, "name": "Starter Pack",
        "price_id": "price_1TzbWlRjBSgVFVM6b6ByPtVn",
    },
    "pro": {
        "credits": 400.0, "amount_usd": 18.00, "name": "Pro Pack",
        "price_id": "price_1TzbisRjBSgVFVM6Jmyk0IcL",
    },
    "ultra": {
        "credits": 1000.0, "amount_usd": 40.00, "name": "Ultra Pack",
        "price_id": "price_1TzbjORjBSgVFVM6cWJZy8xb",
    },
}


class CreditPackageOffer(TypedDict):
    id: str
    name: str
    credits: float
    amount_usd: float


@app.get("/api/payments/packages")
def list_credit_packages(request: Request) -> list[CreditPackageOffer]:
    if not get_current_user(request):
        raise HTTPException(status_code=401, detail="Authentication required to purchase credits.")
    if not _is_mock_payment_mode() and not os.getenv("STRIPE_SECRET_KEY"):
        raise HTTPException(status_code=503, detail="Payment service unavailable.")
    return [
        {"id": package_id, "name": package["name"], "credits": package["credits"],
         "amount_usd": package["amount_usd"]}
        for package_id, package in CREDIT_PACKAGES.items()
    ]


def _usd_cents(amount: Decimal) -> int:
    cents = amount * 100
    if not cents.is_finite() or cents != cents.to_integral_value() or not 50 <= cents <= 99999999:
        raise ValueError("Payment must be USD 0.50 to 999,999.99 in whole cents.")
    return int(cents)


def _settled_checkout_credits(
    metadata: dict[str, str], amount_total: int, currency: str,
    payment_status: str, mode: str,
    amount_subtotal: Optional[int] = None,
) -> tuple[int, float, float]:
    """Recompute the entitlement and check the actual paid currency and amount."""
    if payment_status != "paid" or mode != "payment" or currency != "usd":
        raise ValueError("Checkout must be a paid USD payment.")
    amount = Decimal(metadata.get("usd_amount", "0"))
    expected_cents = _usd_cents(amount)
    if amount_subtotal is not None:
        if amount_subtotal != expected_cents or amount_total < expected_cents:
            raise ValueError("Settled payment amount does not match the purchase.")
    elif amount_total != expected_cents:
        raise ValueError("Settled payment amount does not match the purchase.")
    package_id = metadata.get("package_id", "")
    if package_id not in CREDIT_PACKAGES:
        raise ValueError("Checkout must reference a supported credit package.")
    package = CREDIT_PACKAGES[package_id]
    if amount != Decimal(str(package["amount_usd"])):
        raise ValueError("Payment does not match the server package price.")
    credits = package["credits"]
    if Decimal(metadata.get("credits_to_add", "0")) != Decimal(str(credits)):
        raise ValueError("Credit quantity does not match server pricing.")
    user_id = int(metadata["user_id"])
    if user_id <= 0:
        raise ValueError("Invalid purchase owner.")
    return user_id, credits, float(amount)


def _is_mock_payment_mode(payment_method: Optional[str] = None) -> bool:
    """Allow simulated payment only when an explicit test flag enables it."""
    if object_registry.FLAGS.allow_mock_payments:
        return True
    if object_registry.FLAGS.testing_use_local:
        return True
    return False


@app.post("/api/payments/buy-credits")
def buy_credits(req: BuyCreditsRequest, request: Request) -> dict:
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required to purchase credits.")

    package_id = "starter" if req.package_id is None else req.package_id
    if package_id not in CREDIT_PACKAGES:
        raise HTTPException(status_code=400, detail="Invalid credit package specified.")
    pkg = CREDIT_PACKAGES[package_id]
    credits_to_add = pkg["credits"]
    usd_amount = pkg["amount_usd"]
    amount_cents = _usd_cents(Decimal(str(usd_amount)))

    # Older clients submit card fields without naming a payment method.  Keep
    # those requests on the card-validation path; package-only requests use
    # hosted Stripe Checkout by default.
    mobile_checkout = req.checkout_source == "ios"
    payment_method = "stripe_checkout" if mobile_checkout else req.payment_method or (
        "card_mock" if req.card_number else "stripe_checkout"
    )

    # Automated Mock Flow (for unit tests, mock flags, or unconfigured gateway)
    if _is_mock_payment_mode(payment_method):
        if payment_method.startswith("card"):
            card_num = (req.card_number or "").replace(" ", "").replace("-", "")
            if not card_num:
                raise HTTPException(status_code=400, detail="Credit card number is required.")

            if card_num.endswith("0002") or card_num.endswith("0000"):
                raise HTTPException(status_code=400, detail="Your card was declined by the issuer.")
            if card_num.endswith("0051"):
                raise HTTPException(status_code=400, detail="Insufficient funds on credit card.")

            if not card_num.isdigit() or len(card_num) < 13 or len(card_num) > 19:
                raise HTTPException(status_code=400, detail="Invalid credit card number format.")

            if req.card_exp:
                exp_clean = req.card_exp.replace(" ", "")
                if "/" not in exp_clean or len(exp_clean) != 5:
                    raise HTTPException(status_code=400, detail="Invalid card expiration format (must be MM/YY).")
            else:
                raise HTTPException(status_code=400, detail="Card expiration date (MM/YY) is required.")

            cvc_clean = (req.card_cvc or "").strip()
            if not cvc_clean or not cvc_clean.isdigit() or len(cvc_clean) < 3 or len(cvc_clean) > 4:
                raise HTTPException(status_code=400, detail="Invalid CVV / CVC code (must be 3 or 4 digits).")

            stripe_key = os.getenv("STRIPE_SECRET_KEY")
            allow_mock = bool(object_registry.FLAGS.allow_mock_payments) or bool(object_registry.FLAGS.testing_use_local)

            if not stripe_key and not allow_mock:
                raise HTTPException(status_code=503, detail="Payment service unavailable")

        result = object_registry.db.add_user_credits(user["id"], credits_to_add, usd_amount, payment_method)
        auth_session_cache.invalidate_user(user["id"])
        return {"status": "ok", "message": f"Successfully added {credits_to_add:.1f} credits!", **result}

    # ========================================
    # Live Real Stripe Gateway Flow (Default)
    # ========================================
    stripe_key = os.getenv("STRIPE_SECRET_KEY")
    if not stripe_key:
        raise HTTPException(status_code=503, detail="Payment service unavailable")

    if not stripe:
        raise HTTPException(status_code=503, detail="Stripe library is not installed on the server.")

    stripe.api_key = stripe_key

    # Stripe Checkout Session (Redirect flow)
    if req.checkout_mode or payment_method in ("stripe_checkout", "stripe"):
        base_url = _public_base_url()
        success_url = f"{base_url}/deploy?payment=success&session_id={{CHECKOUT_SESSION_ID}}"
        cancel_url = f"{base_url}/deploy?payment=cancelled"
        if mobile_checkout:
            if urlsplit(base_url).scheme != "https":
                raise HTTPException(status_code=503, detail="Mobile checkout requires a public HTTPS server URL.")
            success_url = f"{base_url}/mobile/checkout-return"
            cancel_url = f"{success_url}?cancelled=true"

        # Sandbox and production use different Stripe Price IDs for the same bundles.
        price_id = os.getenv(f"STRIPE_{package_id.upper()}_PRICE_ID") or pkg["price_id"]
        try:
            session = stripe.checkout.Session.create(
                line_items=[{"price": price_id, "quantity": 1}],
                mode="payment",
                metadata={
                    "user_id": str(user["id"]),
                    "credits_to_add": str(credits_to_add),
                    "usd_amount": str(usd_amount),
                    "package_id": package_id,
                },
                success_url=success_url,
                cancel_url=cancel_url,
                **({"origin_context": "mobile_app", "adaptive_pricing": {"enabled": False}} if mobile_checkout else {}),
            )
            if mobile_checkout:
                session_dict = session.to_dict()
                subtotal = session_dict.get("amount_subtotal")
                total = session_dict.get("amount_total")
                price_matches = (
                    subtotal == amount_cents and (total is None or total >= amount_cents)
                    if subtotal is not None
                    else total == amount_cents
                )
                if not price_matches or session_dict.get("currency") != "usd":
                    raise ValueError(f"Stripe Price {price_id} does not match the {package_id} bundle.")
            return {
                "status": "ok",
                "mode": "stripe_checkout",
                "checkout_url": session.url,
                "session_id": session.id,
                "credits_added": credits_to_add,
                "message": "Stripe Checkout session created successfully."
            }
        except Exception as err:
            logger.error(f"Stripe Checkout Error: {err}")
            if mobile_checkout:
                raise HTTPException(status_code=502, detail="Stripe Checkout is temporarily unavailable.") from err
            raise HTTPException(status_code=400, detail=f"Stripe Checkout Error: {err}")

    # Direct card payment processing via Stripe PaymentIntent API
    card_num = (req.card_number or "").replace(" ", "").replace("-", "")
    if not card_num:
        raise HTTPException(status_code=400, detail="Credit card number is required.")

    try:
        exp_parts = req.card_exp.split("/") if req.card_exp and "/" in req.card_exp else ["12", "30"]
        exp_month = int(exp_parts[0])
        exp_year = int("20" + exp_parts[1] if len(exp_parts[1]) == 2 else exp_parts[1])

        pm = stripe.PaymentMethod.create(
            type="card",
            card={
                "number": card_num,
                "exp_month": exp_month,
                "exp_year": exp_year,
                "cvc": (req.card_cvc or "").strip(),
            },
            billing_details={"name": req.card_name or user.get("display_name") or user.get("username", "Customer")},
        )
        intent = stripe.PaymentIntent.create(
            amount=amount_cents,
            currency="usd",
            payment_method=pm.id,
            confirm=True,
            automatic_payment_methods={"enabled": True, "allow_redirects": "never"},
            metadata={"user_id": str(user["id"]), "credits_to_add": str(credits_to_add)},
        )
        if intent.status == "succeeded" and intent.currency == "usd" and intent.amount_received == amount_cents:
            result = object_registry.db.add_user_credits(user["id"], credits_to_add, usd_amount, "stripe_live")
            auth_session_cache.invalidate_user(user["id"])
            return {"status": "ok", "message": f"Successfully added {credits_to_add:.1f} credits!", **result}
        else:
            raise HTTPException(status_code=400, detail=f"Stripe payment status: {intent.status}")
    except Exception as e:
        logger.error(f"Stripe Direct Charge Error: {e}")
        raise HTTPException(status_code=400, detail=f"Stripe Payment Failed: {e}")


@app.get("/api/payments/verify-session")
def verify_stripe_session(session_id: str, request: Request) -> dict:
    """Verify completed Stripe Checkout session and credit user account."""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")

    if _is_mock_payment_mode():
        return {"status": "ok", "verified": True, "credits_added": 0.0, "user": user}

    if not stripe:
        raise HTTPException(status_code=500, detail="Stripe library not installed.")

    stripe_key = os.getenv("STRIPE_SECRET_KEY")
    if not stripe_key:
        raise HTTPException(status_code=503, detail="Stripe key missing.")

    stripe.api_key = stripe_key
    try:
        session = stripe.checkout.Session.retrieve(session_id).to_dict()
        if session.get("payment_status") == "paid":
            meta_user_id, credits_to_add, usd_amount = _settled_checkout_credits(
                session.get("metadata") or {},
                session.get("amount_total") or 0,
                session.get("currency") or "",
                session["payment_status"],
                session.get("mode") or "",
                amount_subtotal=session.get("amount_subtotal"),
            )

            if meta_user_id == user["id"] and credits_to_add > 0:
                result = object_registry.db.add_stripe_session_credits(
                    user["id"], credits_to_add, usd_amount, session_id, "stripe_checkout"
                )
                auth_session_cache.invalidate_user(user["id"])
                return {"status": "ok", "verified": True, "credits_added": credits_to_add, **result}
            raise HTTPException(status_code=403, detail="Checkout belongs to another user.")
        if session.get("status") == "expired":
            return {"status": "expired", "verified": False, "detail": "Checkout expired."}
        return {"status": "pending", "verified": False, "detail": "Payment not completed."}
    except HTTPException:
        raise
    except Exception as e:
        logger.warning("Failed to verify Stripe session %s: %s", session_id, e)
        raise HTTPException(status_code=400, detail=f"Failed to verify Stripe session: {e}")


@app.get("/mobile/checkout-return", response_class=HTMLResponse)
def mobile_checkout_return(cancelled: bool = False) -> HTMLResponse:
    title = "Checkout canceled" if cancelled else "Return to Narratron"
    return HTMLResponse(
        f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="light dark">
  <title>{title}</title>
  <style>main {{ max-width: 32rem; margin: 4rem auto; padding: 0 1.5rem; font: 1.15rem system-ui; }}</style>
</head>
<body><main>
  <h1>{title}</h1>
  <p>Open Narratron to check your credit balance.</p>
  <a href="narratron://checkout">Open Narratron</a>
</main></body>
</html>""",
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/payments/webhook")
async def stripe_webhook(request: Request) -> dict:
    """Stripe Webhook listener for asynchronous payment settlement."""
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature")
    webhook_secret = os.getenv("STRIPE_WEBHOOK_SECRET")

    event = None
    if _is_mock_payment_mode():
        try:
            event = json.loads(payload.decode("utf-8"))
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid webhook JSON payload.")
    else:
        if not webhook_secret or not sig_header:
            raise HTTPException(status_code=400, detail="Stripe webhook signature is required.")
        try:
            event = stripe.Webhook.construct_event(payload, sig_header, webhook_secret).to_dict()
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Webhook signature error: {e}")

    if event["type"] in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        data_obj = event["data"]["object"]
        # A completed session can still be awaiting a delayed payment method.
        if data_obj.get("payment_status") != "paid":
            return {"status": "ok"}
        try:
            user_id, credits_to_add, usd_amount = _settled_checkout_credits(
                data_obj.get("metadata") or {},
                data_obj.get("amount_total") or 0,
                data_obj.get("currency") or "",
                data_obj["payment_status"],
                data_obj.get("mode") or "",
                amount_subtotal=data_obj.get("amount_subtotal"),
            )
            session_id = data_obj["id"]
            if not session_id:
                raise ValueError("Missing checkout session ID.")
            object_registry.db.add_stripe_session_credits(
                user_id,
                credits_to_add,
                usd_amount,
                session_id,
                "stripe_webhook",
            )
            auth_session_cache.invalidate_user(user_id)
        except (ValueError, KeyError, TypeError, ArithmeticError) as error:
            logger.warning("Invalid settled checkout purchase in webhook: %s", error)
            raise HTTPException(status_code=400, detail="Invalid settled checkout purchase.") from error

    return {"status": "ok"}

@app.get("/api/payments/history")
def get_payment_history(request: Request) -> dict:
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required to view payment history.")
    transactions = object_registry.db.get_user_transactions(user["id"])
    return {"status": "ok", "transactions": transactions}

@app.get("/api/pricing")
def get_pricing_rates(
    live_agent_tool_calls: Optional[int] = None,
    voice_minutes: Optional[float] = None,
    images_created: Optional[int] = None,
    music_created: Optional[int] = None,
    story_plans: Optional[int] = None,
    character_voiced_turns: Optional[int] = None,
    interactive_canvas_used: Optional[int] = None,
    layered_animations_created: Optional[int] = None,
    sound_effects_used: Optional[int] = None,
    adventure_actions: Optional[int] = None,
    adventure_minutes: Optional[float] = None,
    gb_amount: Optional[float] = None,
    days: Optional[float] = 1.0,
    usd_amount: Optional[float] = None,
) -> dict:
    """Retrieve current pricing rates and optionally calculate costs dynamically from PricingController."""
    if live_agent_tool_calls is not None and live_agent_tool_calls < 0:
        raise HTTPException(status_code=400, detail="live_agent_tool_calls must be non-negative.")
    if voice_minutes is not None and voice_minutes < 0:
        raise HTTPException(status_code=400, detail="voice_minutes must be non-negative.")
    if images_created is not None and images_created < 0:
        raise HTTPException(status_code=400, detail="images_created must be non-negative.")
    if music_created is not None and music_created < 0:
        raise HTTPException(status_code=400, detail="music_created must be non-negative.")
    if story_plans is not None and story_plans < 0:
        raise HTTPException(status_code=400, detail="story_plans must be non-negative.")
    if character_voiced_turns is not None and character_voiced_turns < 0:
        raise HTTPException(status_code=400, detail="character_voiced_turns must be non-negative.")
    if interactive_canvas_used is not None and interactive_canvas_used < 0:
        raise HTTPException(status_code=400, detail="interactive_canvas_used must be non-negative.")
    if layered_animations_created is not None and layered_animations_created < 0:
        raise HTTPException(status_code=400, detail="layered_animations_created must be non-negative.")
    if sound_effects_used is not None and sound_effects_used < 0:
        raise HTTPException(status_code=400, detail="sound_effects_used must be non-negative.")
    if adventure_actions is not None and adventure_actions < 0:
        raise HTTPException(status_code=400, detail="adventure_actions must be non-negative.")
    if adventure_minutes is not None and adventure_minutes < 0:
        raise HTTPException(status_code=400, detail="adventure_minutes must be non-negative.")
    if gb_amount is not None and gb_amount < 0:
        raise HTTPException(status_code=400, detail="gb_amount must be non-negative.")
    if days is not None and days < 0:
        raise HTTPException(status_code=400, detail="days must be non-negative.")
    if usd_amount is not None and usd_amount < 0:
        raise HTTPException(status_code=400, detail="usd_amount must be non-negative.")

    pricing = getattr(object_registry.db, "pricing_controller", None) or PricingController.from_env()
    rates = pricing.get_rates()

    calculation = {}
    if (
        live_agent_tool_calls is not None
        or voice_minutes is not None
        or images_created is not None
        or music_created is not None
        or story_plans is not None
        or character_voiced_turns is not None
        or interactive_canvas_used is not None
        or layered_animations_created is not None
        or sound_effects_used is not None
        or adventure_actions is not None
    ):
        vm = voice_minutes if voice_minutes is not None else 0.0
        ic = images_created if images_created is not None else 0
        mc = music_created if music_created is not None else 0
        sp = story_plans if story_plans is not None else 0
        cvt = character_voiced_turns if character_voiced_turns is not None else 0
        icu = interactive_canvas_used if interactive_canvas_used is not None else 0
        lac = layered_animations_created if layered_animations_created is not None else 0
        seu = sound_effects_used if sound_effects_used is not None else 0
        aa = adventure_actions if adventure_actions is not None else 0
        calculation["usage_credits"] = pricing.calculate_usage_cost(
            live_agent_tool_calls=live_agent_tool_calls if live_agent_tool_calls is not None else 0,
            voice_minutes=vm, images_created=ic, music_created=mc, story_plans=sp,
            adventure_actions=aa, character_voiced_turns=cvt, interactive_canvas_used=icu,
            layered_animations_created=lac, sound_effects_used=seu,
        )

    if adventure_actions is not None or adventure_minutes is not None:
        aa = adventure_actions if adventure_actions is not None else 0
        am = adventure_minutes if adventure_minutes is not None else 0.0
        calculation["adventure_mode_credits"] = pricing.calculate_adventure_mode_cost(actions=aa, duration_minutes=am)
        calculation["adventure_mode_estimated_tokens"] = pricing.estimate_adventure_mode_tokens(actions=aa, duration_minutes=am)

    if gb_amount is not None:
        d = days if days is not None else 1.0
        calculation["storage_credits"] = pricing.calculate_storage_cost(gb_amount=gb_amount, days=d)

    if usd_amount is not None:
        calculation["usd_credits"] = pricing.credits_for_usd(usd_amount)

    if calculation:
        rates["calculation"] = calculation

    return rates
