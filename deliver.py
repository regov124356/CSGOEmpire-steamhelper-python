"""Deliver sold CSFloat items: accept the sale, then mobile-confirm the offer.

The flow on 2026-07-31:

    GET  /me/trades?state=queued,pending   what still owes the buyer an item
    POST /trades/bulk/accept               'queued' -> 'pending', starts a ~2h clock
    ??? something composes the Steam offer  <-- UNVERIFIED, see below
    steam_offer.state == 9                 CreatedNeedsConfirmation, waiting on us
    confirm with identity_secret           the offer ships

VERIFIED: the confirmation step. An offer sitting in state 9 is mobile-confirmed
here and the pending-confirmation disappears from Steam.

NOT VERIFIED: what actually composes the Steam offer after a sale is accepted.
It was only ever observed following a manual accept made in the browser, so the
sender may be the CSFloat extension rather than their backend -- accepting from
this script may leave a trade with a running deadline and no offer to confirm.
`wait_for_offers` therefore reports what never arrived instead of assuming it
will. Until a bare --execute run is seen producing an offer with no browser
involved, treat accepting as the risky half of this module.

Accepting is what starts the deadline, so nothing is accepted unless it can be
delivered in the same run: Steam is logged in BEFORE any accept (a failed login
accepts nothing), --limit caps the TOTAL number of trades one run touches (already
accepted, deadline-running trades first; new sales only fill what is left), and
every Steam call goes through SteamRateLimiter (Steam 429s per IP for ~6h, which
would stop the whole fleet, not just this script).

Double-send guard: CSFloat links an offer we compose only ~3 min later, so before
sending, our live outgoing Steam offers are read and any asset already in one is
skipped (and confirmed if it still waits on us). If that read fails, nothing is sent.
"""

import argparse
import asyncio
import os
from datetime import datetime, timezone

from dotenv import load_dotenv

load_dotenv(override=False)

from accounts import account_id
from config_loader import load_config
from csfloatclient import CSFloatClient, CSFloatError
from logger import logger
from steam_client import SteamClient
from steam_ratelimit import STEAM_PRIO_ACCEPT, SteamRateLimiter

# Steam ETradeOfferState, the two we care about.
OFFER_NEEDS_CONFIRMATION = 9   # composed, waiting on our mobile confirmation
OFFER_ACCEPTED = 3             # delivered

# CSFloat needs a moment to compose the offer after we accept.
POLL_INTERVAL = 10.0
POLL_TIMEOUT = 180.0
# After bulk-accept, CSFloat flips 'queued' -> 'pending' eventually; wait this long.
ACCEPT_SETTLE_TIMEOUT = 60.0
ACCEPT_SETTLE_POLL = 5.0


def _offer_state(trade: dict) -> int | None:
    return (trade.get("steam_offer") or {}).get("state")


def _offer_id(trade: dict) -> str | None:
    return (trade.get("steam_offer") or {}).get("id")


def _name(trade: dict) -> str:
    return ((trade.get("contract") or {}).get("item") or {}).get("market_hash_name", "?")


def _deadline_left(trade: dict) -> float | None:
    """Minutes until the accepted sale must be delivered, None if not set."""
    raw = (trade.get("steam_offer") or {}).get("deadline_at")
    if not raw:
        return None
    when = datetime.strptime(raw[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    return (when - datetime.now(timezone.utc)).total_seconds() / 60


def classify(trades: list[dict]) -> dict[str, list[dict]]:
    """Split the queue by what each trade is actually waiting for."""
    out = {"queued": [], "to_send": [], "to_confirm": [], "in_flight": [],
           "delivered": []}
    for trade in trades:
        if trade.get("state") == "queued":
            out["queued"].append(trade)
        elif not _offer_id(trade):
            # Accepted, deadline running, and no Steam offer exists -- nothing on
            # CSFloat's side will make one, so this is ours to send.
            out["to_send"].append(trade)
        elif _offer_state(trade) == OFFER_NEEDS_CONFIRMATION:
            out["to_confirm"].append(trade)
        elif _offer_state(trade) == OFFER_ACCEPTED:
            out["delivered"].append(trade)
        else:
            out["in_flight"].append(trade)
    return out


def _asset_id(trade: dict) -> str | None:
    return ((trade.get("contract") or {}).get("item") or {}).get("asset_id")


async def send_all(steam, steam_rl: SteamRateLimiter, trades: list[dict],
                   *, execute: bool) -> list[dict]:
    """Compose and send delivery offers, ONE PER BUYER.

    Two sales of the same item often go to the same buyer (seen 2026-07-31: two
    Revolution Cases, one buyer). CSFloat's own extension bundles those into a
    single Steam offer, so we do the same -- one offer carrying every asset that
    buyer bought, instead of a separate offer per trade.
    """
    by_buyer: dict[str, list[dict]] = {}
    results = []
    for trade in trades:
        asset_id, url = _asset_id(trade), trade.get("trade_url")
        if not (asset_id and url):
            results.append({"trade": trade, "status": "błąd",
                            "detail": "brak asset_id lub trade_url"})
            continue
        by_buyer.setdefault(url, []).append(trade)

    for url, group in by_buyer.items():
        assets = [_asset_id(t) for t in group]
        names = ", ".join(_name(t) for t in group)
        if not execute:
            results += [{"trade": t, "status": "dry-run"} for t in group]
            continue
        try:
            resp = await steam_rl.guard(STEAM_PRIO_ACCEPT, steam.send_trade_offer,
                                        assets, url)
            offer_id = resp.get("tradeofferid")
            results += [{"trade": t, "status": "wysłane", "detail": offer_id}
                        for t in group]
            if resp.get("success") is False:
                # Offer exists but steampy's mobile confirmation said no; the
                # leftover sweep in run_account confirms it before we log out.
                logger.warning(f"[deliver] oferta {offer_id} ({names}) utworzona, "
                               f"ale potwierdzenie nie przeszło — ponowię")
            logger.info(f"[deliver] wysłane: {len(assets)} szt ({names}) -> "
                        f"offer {offer_id}")
        except Exception as err:
            # The offer may exist anyway (created, then the confirm step raised).
            # Ask Steam before calling it a failure, or the next run sends it again.
            existing = await _find_existing_offer(steam, steam_rl, assets)
            if existing:
                results += [{"trade": t, "status": "wysłane", "detail": existing}
                            for t in group]
                logger.warning(f"[deliver] wysyłka ({names}) zgłosiła błąd ({err}), "
                               f"ale oferta {existing} istnieje — traktuję jako wysłaną")
            else:
                results += [{"trade": t, "status": "błąd", "detail": str(err)}
                            for t in group]
                logger.error(f"[deliver] BŁĄD wysyłki ({names}): {err}")
    return results


async def _find_existing_offer(steam, steam_rl, assets) -> str | None:
    """Offer id of a live outgoing offer already holding ALL ``assets``, else None
    (also None if Steam can't be read — then the caller reports an error)."""
    try:
        outgoing = await steam_rl.guard(STEAM_PRIO_ACCEPT, steam.outgoing_offer_assets)
    except Exception as err:
        logger.error(f"[deliver] nie mogę sprawdzić wysłanych ofert: {err}")
        return None
    hits = {outgoing.get(str(a), (None, None))[0] for a in assets}
    return next(iter(hits)) if len(hits) == 1 and None not in hits else None


def split_already_sent(trades: list[dict], outgoing: dict) -> tuple[list, list]:
    """Partition to-send trades by whether their asset already sits in one of our
    live outgoing Steam offers. Returns (fresh, [(trade, offer_id, state)])."""
    fresh, already = [], []
    for trade in trades:
        hit = outgoing.get(str(_asset_id(trade)))
        if hit:
            already.append((trade, hit[0], hit[1]))
        else:
            fresh.append(trade)
    return fresh, already


def plan_batch(groups: dict[str, list[dict]], limit: int | None):
    """What one run handles: (to_accept, backlog_send, backlog_confirm).

    Already-accepted trades (deadline running) come first, soonest deadline first;
    new sales are accepted only into the budget that is left, so ``limit`` caps
    the TOTAL a run touches and every sale accepted here is also sent here."""
    if limit is None:
        return list(groups["queued"]), list(groups["to_send"]), list(groups["to_confirm"])

    def soonest(t):
        left = _deadline_left(t)
        return float("inf") if left is None else left

    backlog = sorted(groups["to_send"] + groups["to_confirm"], key=soonest)[:limit]
    ids = {id(t) for t in backlog}
    send = [t for t in groups["to_send"] if id(t) in ids]
    confirm = [t for t in groups["to_confirm"] if id(t) in ids]
    room = limit - len(backlog)
    return list(groups["queued"][:room]), send, confirm


async def wait_for_registration(client: CSFloatClient, trade_ids: set[str],
                                *, timeout: float = POLL_TIMEOUT) -> set[str]:
    """Wait until CSFloat links the offers we sent to their trades.

    An offer we compose ourselves is invisible to CSFloat at first; it showed up
    ~3 minutes later (sent 04:55:49, registered 04:58:57 on 2026-07-31). Reading
    the trade lists is what seems to trigger the reconcile -- the web app polls
    exactly these two endpoints -- so this polls both rather than waiting idly.

    Returns the ids still unregistered, so the caller can flag them instead of
    reporting a delivery that CSFloat may not credit.
    """
    deadline = asyncio.get_running_loop().time() + timeout
    pending = set(trade_ids)
    while pending:
        await client.get_seller_history()          # nudge
        for trade in await client.get_active_trades():
            if trade.get("id") in pending and _offer_id(trade):
                pending.discard(trade["id"])
                logger.info(f"[deliver] CSFloat zarejestrował ofertę dla "
                            f"{_name(trade)}")
        if not pending or asyncio.get_running_loop().time() >= deadline:
            break
        logger.info(f"[deliver] czekam na rejestrację ofert "
                    f"({len(trade_ids) - len(pending)}/{len(trade_ids)})...")
        await asyncio.sleep(POLL_INTERVAL)
    return pending


async def confirm_all(steam, steam_rl: SteamRateLimiter, trades: list[dict],
                      *, execute: bool, offer_ids: dict | None = None) -> list[dict]:
    """Mobile-confirm each waiting offer. One trade's failure never stops the rest.
    ``offer_ids`` maps id(trade) -> Steam offer id for trades CSFloat hasn't linked
    yet (found via our outgoing offers); otherwise the CSFloat offer id is used."""
    from steampy.exceptions import ConfirmationExpected

    offer_ids = offer_ids or {}
    results = []
    if not trades or not execute:
        return [{"trade": t, "status": "dry-run"} for t in trades]

    # CSFloat's state 9 lags reality, so ask Steam what is genuinely waiting
    # before touching anything. Zero pending means every offer here is already
    # confirmed -- reporting that is not the same as failing.
    pending = await steam_rl.guard(STEAM_PRIO_ACCEPT, steam.pending_confirmation_count)
    if pending == 0:
        logger.info(f"[deliver] Steam nie ma nic do potwierdzenia — "
                    f"{len(trades)} ofert już potwierdzonych (CSFloat pokazuje "
                    f"nieaktualny stan)")
        return [{"trade": t, "status": "już potwierdzone"} for t in trades]

    for trade in trades:
        offer_id = offer_ids.get(id(trade)) or _offer_id(trade)
        label = f"{_name(trade)} (offer {offer_id})"
        if not offer_id:
            results.append({"trade": trade, "status": "brak oferty"})
            continue
        try:
            # Money action: highest priority so a confirmation never queues behind
            # an inventory poll while the delivery deadline runs down.
            resp = await steam_rl.guard(STEAM_PRIO_ACCEPT, steam.confirm_trade_offer,
                                        offer_id)
            if isinstance(resp, dict) and resp.get("success") is False:
                # steampy returns Steam's ajaxop answer without checking it.
                results.append({"trade": trade, "status": "błąd",
                                "detail": f"Steam odrzucił potwierdzenie: {resp}"})
                logger.error(f"[deliver] BŁĄD potwierdzania {label}: {resp}")
                continue
            results.append({"trade": trade, "status": "ok"})
            logger.info(f"[deliver] potwierdzone: {label}")
        except ConfirmationExpected:
            # No confirmation matching this offer: it was already confirmed.
            results.append({"trade": trade, "status": "już potwierdzone"})
            logger.info(f"[deliver] {label} było już potwierdzone")
        except Exception as err:
            results.append({"trade": trade, "status": "błąd", "detail": str(err)})
            logger.error(f"[deliver] BŁĄD potwierdzania {label}: {err}")
    return results


def render(groups: dict[str, list[dict]], results: list[dict] | None,
           *, execute: bool) -> None:
    total = sum(len(v) for v in groups.values())
    print(f"Kolejka dostaw: {total} transakcji")
    for key, title in (("queued", "do zaakceptowania"),
                       ("to_send", "do wysłania (brak oferty Steam)"),
                       ("to_confirm", "czeka na potwierdzenie"),
                       ("in_flight", "oferta w drodze"),
                       ("delivered", "dostarczone, w rozliczeniu")):
        rows = groups[key]
        if not rows:
            continue
        print(f"\n  {title} ({len(rows)}):")
        for trade in rows:
            left = _deadline_left(trade)
            when = "" if left is None else f"  deadline za {left:+.0f} min"
            price = (trade.get("contract") or {}).get("price")
            print(f"    {_name(trade):26} {str(price):>6}  "
                  f"offer={_offer_id(trade) or '-'}{when}")

    if results:
        counts: dict[str, int] = {}
        for r in results:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        print(f"\n  wynik: {', '.join(f'{k}={v}' for k, v in sorted(counts.items()))}")
        for r in results:
            if r["status"] == "błąd":
                print(f"    BŁĄD {_name(r['trade'])}: {r.get('detail')}")
    if not execute:
        print("\n  Nic nie wysłano. Aby zaakceptować i potwierdzić: --execute")


async def run_account(user: dict, *, execute: bool, limit: int | None,
                      steam_rl: SteamRateLimiter) -> None:
    label = account_id(user)
    print(f"\n=== {label} ===")
    async with CSFloatClient(user["float"]["api_key"]) as client:
        groups = classify(await client.get_active_trades())

        # Only log in to Steam when there is real work: a login is the riskiest
        # Steam call we make (per-IP throttling) and most runs find nothing.
        pending_work = groups["queued"] or groups["to_send"] or groups["to_confirm"]
        if not execute or not pending_work:
            render(groups, None, execute=execute)
            return

        # Steam FIRST. Accepting starts a ~2h delivery clock, so a missing guard
        # file / bad credentials / Steam IP block must surface BEFORE we accept
        # anything — never after, with deadlines running and nobody sending.
        try:
            steam = await _login_steam(user, steam_rl)
        except (Exception, SystemExit) as err:   # SteamClient sys.exit()s on bad creds
            logger.error(f"[deliver] {label}: logowanie do Steam nie powiodło się — "
                         f"niczego nie akceptuję: {err!r}")
            render(groups, None, execute=False)
            return
        try:
            to_accept, backlog_send, waiting = plan_batch(groups, limit)
            send_ids = {t["id"] for t in backlog_send}
            if to_accept:
                ids = [t["id"] for t in to_accept]
                logger.info(f"[deliver] akceptuję {len(ids)} sprzedaży")
                await client.accept_trades(ids)
                send_ids |= set(ids)
                # No polling for CSFloat to produce an offer -- it never does. The
                # accepted trades land in 'to_send' and we compose the offers below.
                groups = await _wait_accepted(client, set(ids))
            # Exactly this run's batch: the backlog we planned + what we just
            # accepted (never older trades beyond --limit).
            to_send = [t for t in groups["to_send"] if t.get("id") in send_ids]

            # Double-send guard: skip assets already in one of our live outgoing
            # offers (CSFloat links ours only ~3 min later). Unknown != none, so if
            # Steam can't be read, send nothing this run.
            offer_ids: dict = {}
            try:
                outgoing = await steam_rl.guard(STEAM_PRIO_ACCEPT,
                                                steam.outgoing_offer_assets)
            except Exception as err:
                logger.error(f"[deliver] nie mogę odczytać wysłanych ofert ({err}) — "
                             f"nie wysyłam nic w tym przebiegu")
                results = [{"trade": t, "status": "błąd",
                            "detail": "nie można sprawdzić wysłanych ofert"}
                           for t in to_send]
                to_send = []
            else:
                results = []
                to_send, already = split_already_sent(to_send, outgoing)
                for trade, offer_id, state in already:
                    logger.info(f"[deliver] {_name(trade)} już jest w ofercie "
                                f"{offer_id} (stan {state}) — nie wysyłam ponownie")
                    if state == OFFER_NEEDS_CONFIRMATION:
                        waiting.append(trade)
                        offer_ids[id(trade)] = offer_id
                    else:
                        results.append({"trade": trade, "status": "już wysłane",
                                        "detail": offer_id})

            # Send first: composing the offer already mobile-confirms it, so only
            # offers that existed before this run still need confirm_all.
            results += await send_all(steam, steam_rl, to_send, execute=True)
            results += await confirm_all(steam, steam_rl, waiting, execute=True,
                                         offer_ids=offer_ids)

            sent = [r["trade"] for r in results if r["status"] == "wysłane"]
            sent_ids = {t["id"] for t in sent}
            if sent_ids:
                # steampy only auto-confirms when Steam flags the offer as needing
                # it, and that flag is not always set -- offers we just created can
                # still sit in state 9. Ask Steam directly (CSFloat links our offers
                # only minutes later) and confirm them while we are still logged in.
                try:
                    outgoing = await steam_rl.guard(STEAM_PRIO_ACCEPT,
                                                    steam.outgoing_offer_assets)
                except Exception as err:
                    logger.error(f"[deliver] nie mogę sprawdzić stanu wysłanych "
                                 f"ofert: {err} — potwierdź ręcznie, jeśli czekają")
                    outgoing = {}
                _, in_offers = split_already_sent(sent, outgoing)
                leftover = [(t, o) for t, o, st in in_offers
                            if st == OFFER_NEEDS_CONFIRMATION]
                if leftover:
                    logger.info(f"[deliver] {len(leftover)} świeżych ofert nadal "
                                f"czeka na potwierdzenie — potwierdzam")
                    results += await confirm_all(
                        steam, steam_rl, [t for t, _ in leftover], execute=True,
                        offer_ids={id(t): o for t, o in leftover})

                unregistered = await wait_for_registration(client, sent_ids)
                if unregistered:
                    logger.warning(
                        f"[deliver] {len(unregistered)} ofert nie zostało jeszcze "
                        f"zarejestrowanych przez CSFloat — przedmiot poszedł, "
                        f"sprzedaż może nie być zaliczona. Sprawdź ręcznie.")
        finally:
            await asyncio.to_thread(steam.logout)
        render(classify(await client.get_active_trades()), results, execute=True)


def _positive_int(raw: str) -> int:
    """--limit must be >= 1: 0 used to mean "no limit" (``[:0] if 0 else all``)."""
    value = int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError("--limit musi być >= 1")
    return value


async def _login_steam(user: dict, steam_rl: SteamRateLimiter):
    """Read the guard file and log in (serialized with other logins)."""
    steam_cfg = user["steam"]
    with open(steam_cfg["steam_guard_path"], encoding="utf-8") as fh:
        guard = fh.read()
    async with steam_rl.login_lock:
        return await asyncio.to_thread(
            SteamClient, steam_cfg["api_key"], steam_cfg["username"],
            steam_cfg["password"], guard)


async def _wait_accepted(client: CSFloatClient, accepted: set) -> dict:
    """Re-read the queue until every just-accepted trade has left 'queued' (CSFloat
    flips them to pending asynchronously). Returns the fresh classification; any
    still queued at the timeout are logged — their deadline may already run."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ACCEPT_SETTLE_TIMEOUT
    while True:
        groups = classify(await client.get_active_trades())
        stuck = [t for t in groups["queued"] if t.get("id") in accepted]
        if not stuck:
            return groups
        if loop.time() >= deadline:
            logger.error(f"[deliver] {len(stuck)} zaakceptowanych sprzedaży nadal "
                         f"'queued' po {ACCEPT_SETTLE_TIMEOUT:.0f}s — nie wysłane w tym "
                         f"przebiegu, uruchom ponownie: "
                         f"{', '.join(_name(t) for t in stuck)}")
            return groups
        await asyncio.sleep(ACCEPT_SETTLE_POLL)


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--execute", action="store_true",
                    help="NAPRAWDĘ akceptuj sprzedaże i potwierdzaj oferty")
    ap.add_argument("--account", action="append", metavar="ID",
                    help="ogranicz do konta; domyślnie wszystkie")
    ap.add_argument("--limit", type=_positive_int, default=None,
                    help="bezpiecznik: obsłuż najwyżej tyle transakcji naraz "
                         "(łącznie: zaległe + nowo zaakceptowane; >= 1)")
    args = ap.parse_args()

    cfg = load_config()
    wanted = {a.lower() for a in (args.account or [])}
    steam_rl = SteamRateLimiter()
    for user in cfg.get("users") or []:
        label = account_id(user)
        if wanted and label not in wanted:
            continue
        if not (user.get("float") or {}).get("api_key"):
            print(f"[uwaga] {label}: brak klucza CSFloat — pomijam")
            continue
        try:
            await run_account(user, execute=args.execute, limit=args.limit,
                              steam_rl=steam_rl)
        except Exception as err:
            # One account's failure must not leave the next account's accepted
            # sales undelivered.
            logger.exception(f"[deliver] {label}: przebieg przerwany: {err!r}")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except CSFloatError as err:
        raise SystemExit(f"[ERROR] CSFloat: {err}")
