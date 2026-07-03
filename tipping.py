"""Tip + confirmation for the multi-account fill (Stage 2).

Moves the coin pool between accounts. A tip is atomic server-side and has no fee, but
we must CONFIRM the coins landed on the receiver before starting its bidder (don't
start a broke bidder). Confirmation polls the receiver's balance until it rises by the
tipped amount. Idempotent: tipping an empty/dust sender is a no-op, so a restart after
a completed tip doesn't double-move. See PLAN_multi_account_fill.md.
"""

import asyncio
import time
from dataclasses import dataclass

from logger import logger

# Below this an account is treated as empty (Empire has no min tip; a sub-coin balance
# can't buy anything). 1 coin = 100 coincents.
MIN_TIP_COINCENTS = 100


@dataclass
class TipResult:
    ok: bool
    amount: int = 0            # coincents attempted / moved
    skipped: bool = False      # sender empty -> nothing to tip
    reason: str = ""
    receiver_before: int = 0
    receiver_after: int = 0


async def balance_coincents(empire) -> int:
    """Current balance (coincents) from live metadata."""
    meta = await empire.get_metadata()
    return int(meta["user"].get("balance", 0))


async def tip_amount_and_confirm(sender, receiver, target_user_id: int, amount: int, *,
                                 retries: int = 3, retry_delay: float = 3.0,
                                 initial_delay: float = 5.0,
                                 poll_interval: float = 20.0,
                                 poll_timeout: float = 120.0) -> TipResult:
    """Tip ``amount`` coincents from ``sender`` to ``receiver`` (Empire user id
    ``target_user_id``) and confirm it lands on the receiver. Retries the tip POST;
    then polls the receiver balance until it rises by ``amount`` or the timeout hits.

    Balance is read via get_metadata (GET /metadata/socket), which Empire rate-limits
    TIGHTLY server-side (~3/min; not in the client's ENDPOINT_LIMITS, so it can 429 +
    65s-block). A tip is instant, so we wait ``initial_delay`` then poll gently
    (``poll_interval`` ~20s) — a successful confirm is usually 1 extra metadata call."""
    if amount <= 0:
        return TipResult(ok=False, amount=amount, reason="non-positive amount")

    recv_before = await balance_coincents(receiver)
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            await sender.tip(amount, user_id=target_user_id)
            last_err = None
            break
        except Exception as e:  # network / rate / 2FA — retry then give up
            last_err = e
            logger.error(f"[tip] attempt {attempt}/{retries} of {amount/100:.2f} C "
                         f"-> user {target_user_id} failed: {e}")
            if attempt < retries:
                await asyncio.sleep(retry_delay)
    if last_err is not None:
        return TipResult(ok=False, amount=amount, receiver_before=recv_before,
                         reason=f"tip failed after {retries} tries: {last_err!r}")

    await asyncio.sleep(initial_delay)   # tip is instant; let it settle before polling
    deadline = time.monotonic() + poll_timeout
    while time.monotonic() < deadline:
        recv_now = await balance_coincents(receiver)
        if recv_now - recv_before >= amount:
            logger.info(f"[tip] confirmed {amount/100:.2f} C -> user {target_user_id} "
                        f"(receiver {recv_before/100:.2f} -> {recv_now/100:.2f} C)")
            return TipResult(ok=True, amount=amount, receiver_before=recv_before,
                             receiver_after=recv_now)
        await asyncio.sleep(poll_interval)

    recv_now = await balance_coincents(receiver)
    return TipResult(ok=False, amount=amount, receiver_before=recv_before,
                     receiver_after=recv_now,
                     reason="tip sent but not confirmed on receiver within timeout")


async def tip_full_balance(sender, receiver, target_user_id: int, *,
                           min_coincents: int = MIN_TIP_COINCENTS, **kw) -> TipResult:
    """Tip the sender's ENTIRE balance forward. Skips (idempotent no-op) when the
    sender is empty/dust (< min_coincents) — so a restart after a completed tip won't
    move anything again."""
    bal = await balance_coincents(sender)
    if bal < min_coincents:
        return TipResult(ok=True, amount=bal, skipped=True,
                         reason=f"sender empty/dust ({bal/100:.2f} C) — nothing to tip")
    return await tip_amount_and_confirm(sender, receiver, target_user_id, bal, **kw)
