"""What to sell our CSFloat inventory for, and what it does to the books.

Joins three sources per tracked item:

    inventory  (/me/inventory)                 -- what we hold, and how many
    order book (/buy-orders/similar-orders)    -- live top buy order + depth
    listings   (/listings?sort_by=lowest_price)-- the cheapest competing offer
    cost basis (purchased_skins via DB)        -- what we paid, for P&L only

PRICING. The suggested price is the top buy order, i.e. sell now. That is not a
compromise: on a spread of 0-1 cents (the norm for containers) a listing at
`lowest - 1` lands on the buy order anyway, so waiting earns nothing while still
carrying the risk of a falling market. Where a real spread exists, --min-spread-pct
opts back into undercutting once it is worth more than the given percentage.

Cost basis never enters the price. A market below our average is a reason to sell,
not to hold -- it usually keeps falling. The break-even column is there so we can
see the bleeding, not to price against it.

Read-only: nothing is listed, cancelled or written back.
"""

import argparse
import asyncio
import json
import os
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

load_dotenv(override=False)

from accounts import account_id
from config_loader import load_config
from csfloatclient import CSFloatClient, CSFloatError
from db import DB
from logger import logger

# Same rolling 8-day buckets as db/avg_prices_window.sql: the anchor is the old
# MSSQL script's 2026-01-14 09:00 Europe/Warsaw expressed in UTC, so buckets keep
# landing on the same real instants now that purchased_date is stored in UTC.
WINDOW_ANCHOR = datetime(2026, 1, 14, 8, 0, 0)
WINDOW_DAYS = 8
CSFLOAT_FEE = 0.98  # CSFloat takes 2% of the sale
# Steam's CS2 trade hold, MEASURED 2026-07-31: a Glove Case bought 07-27 18:57:07 UTC
# was released 08-03 19:00:00 UTC -- 7 days, rounded up to the next full hour.
HOLD_DAYS = 7


def window_range(asof: datetime, shift_to_prev: int = 1) -> tuple[datetime, datetime]:
    """The 8-day bucket to average over. shift_to_prev=1 is the last COMPLETED
    bucket, 0 the one still running."""
    buckets = (asof.date() - WINDOW_ANCHOR.date()).days // WINDOW_DAYS - shift_to_prev
    date_from = WINDOW_ANCHOR + timedelta(days=WINDOW_DAYS * buckets)
    return date_from, date_from + timedelta(days=WINDOW_DAYS)


def walk_book(book: list[dict], qty: int) -> tuple[int, int, int]:
    """Fill `qty` units against the buy-order book.

    Returns (filled, gross_cents, worst_price). The top level is usually deeper
    than anything we hold, but once it is not, selling everything at the top price
    is fiction -- this is what we would actually get.
    """
    filled = gross = 0
    worst = book[0]["price"] if book else 0
    for level in book:
        if filled >= qty:
            break
        take = min(qty - filled, level["qty"])
        filled += take
        gross += take * level["price"]
        worst = level["price"]
    return filled, gross, worst


def suggest_price(top_bo: int, lowest_listing: int | None,
                  min_spread_pct: float | None) -> tuple[int, str]:
    """(price_cents, why). Defaults to the buy order = an immediate fill."""
    if lowest_listing is None:
        return top_bo, "instant"
    undercut = max(lowest_listing - 1, top_bo)
    gain_pct = (undercut - top_bo) / top_bo * 100 if top_bo else 0.0
    # gain_pct > 0 matters on its own: with a 0-or-1-cent spread the undercut
    # lands exactly on the buy order, so a threshold of 0 would otherwise label an
    # immediate fill as "undercut" and claim an edge that does not exist.
    if min_spread_pct is not None and gain_pct > 0 and gain_pct >= min_spread_pct:
        return undercut, f"undercut +{gain_pct:.2f}%"
    return top_bo, "instant"


def short_labels(labels: list[str]) -> dict[str, str]:
    """Trim the shared prefix off account ids so the table stays narrow
    ('turkey_regginov'/'turkey_regginov2' -> 'regginov'/'regginov2')."""
    if len(labels) < 2:
        return {a: a for a in labels}
    # Cut the shared prefix back to a separator: the raw commonprefix of
    # 'turkey_regginov'/'turkey_regginov2' is the whole first label, which would
    # leave '' and '2'. Trimming to 'turkey_' keeps both halves readable.
    prefix = os.path.commonprefix(labels)
    cut = max(prefix.rfind("_"), prefix.rfind("-"))
    if cut < 0:
        return {a: a for a in labels}
    prefix = prefix[:cut + 1]
    return {a: (a[len(prefix):] or a) for a in labels}


async def scan_account(client: CSFloatClient, tracked: set[str], *, use_stall: bool):
    """One account's sellable stock: {name: qty}, plus what it skipped and what it
    already has listed. /me/inventory only ever returns TRADABLE items, so anything
    inside the trade hold is simply absent here -- see the pipeline section."""
    inventory = await client.get_my_inventory()

    listed_assets: set[str] = set()
    if use_stall:
        # Two different ways an asset can already be spoken for, and /me/inventory
        # shows neither:
        #   - sitting in the stall as an active listing
        #   - SOLD but not yet delivered (measured 2026-07-31: a filled listing
        #     leaves the stall at once, the trade sits in state 'queued', and the
        #     item stays in inventory until the Steam offer completes)
        # Missing the second one means re-listing an item we already sold.
        me = await client.get_me(raw_response=True) or {}
        user_id = (me.get("user") or {}).get("steam_id")
        if user_id:
            listed_assets = {str((r.get("item") or {}).get("asset_id"))
                             for r in await client.get_stall_raw(user_id)
                             if isinstance(r, dict)}
        listed_assets |= await client.get_committed_assets()

    held: dict[str, list[str]] = {}
    skipped: dict[str, int] = {}
    for asset in inventory:
        name = asset.get("market_hash_name")
        if str(asset.get("asset_id")) in listed_assets:
            continue
        if name not in tracked:
            skipped[name] = skipped.get(name, 0) + 1
            continue
        # Asset ids, not a count: listing needs the exact item, and it has to go
        # through THIS account's client -- assets are not interchangeable between
        # the two CSFloat keys.
        held.setdefault(name, []).append(str(asset.get("asset_id")))
    return held, skipped, len(listed_assets)


async def gather(accounts: list[tuple[str, CSFloatClient]], db: DB, *, use_stall: bool,
                 min_spread_pct: float | None, shift_to_prev: int,
                 hold_days: int = HOLD_DAYS,
                 only: set[str] | None = None) -> dict:
    tracked = await db.get_tracked_names()

    per_account: dict[str, dict[str, list[str]]] = {}
    skipped: dict[str, int] = {}
    listed_total = 0
    for label, client in accounts:
        held, skip, listed = await scan_account(client, tracked, use_stall=use_stall)
        per_account[label] = held
        listed_total += listed
        for n, k in skip.items():
            skipped[n] = skipped.get(n, 0) + k

    # Totals across the fleet: the market is shared, so one book lookup per NAME
    # serves every account holding it.
    totals: dict[str, int] = {}
    for held in per_account.values():
        for n, assets in held.items():
            totals[n] = totals.get(n, 0) + len(assets)

    # Narrowing to --only here, not later: every extra name is two API calls, and
    # the client paces each one against the quota, so an unused lookup costs real
    # wall time (a 16-name run takes minutes).
    if only:
        totals = {n: q for n, q in totals.items() if n.lower() in only}

    pipeline = [r for r in await db.get_locked_pipeline(hold_days) if r[0] in tracked]

    # Locked stock can include names we hold none of, and those still need a market
    # price to judge whether the batch lands under water -- but that is context, not
    # something a targeted run needs, so --only skips it entirely.
    market_names = sorted(set(totals) if only
                          else set(totals) | {r[0] for r in pipeline})
    market: dict[str, dict] = {}
    for name in market_names:
        book = await client_for(accounts).get_similar_orders(name)
        if not book:
            market[name] = {}
            continue
        # The cheapest listing only matters where we can actually list today; for
        # locked-only names the top buy order alone answers "is this batch under
        # water". Skipping it halves the calls on a pipeline-heavy run, and the
        # client paces every request against the quota, so calls cost wall time.
        lowest = None
        if name in totals:
            listings = await client_for(accounts).get_lowest_listings(name, limit=1)
            lowest = listings[0].get("price") if listings else None
        market[name] = {
            "book": book,
            "top_bo": book[0]["price"],
            "top_qty": book[0]["qty"],
            "lowest": lowest,
        }

    window_from, window_to = window_range(datetime.now(timezone.utc).replace(tzinfo=None),
                                          shift_to_prev)

    rows = []
    for name in sorted(totals):
        qty = totals[name]
        m = market.get(name) or {}
        if not m:
            rows.append({"name": name, "qty": qty, "error": "brak buy orderów"})
            continue

        top_bo, top_qty, lowest = m["top_bo"], m["top_qty"], m["lowest"]
        price, why = suggest_price(top_bo, lowest, min_spread_pct)
        filled, gross, worst = walk_book(m["book"], qty)

        cost = await db.get_cost_basis(name, window_from, window_to)
        break_even = round(float(cost[0])) if cost else None

        rows.append({
            "name": name, "qty": qty, "top_bo": top_bo, "top_qty": top_qty,
            "lowest_listing": lowest, "price": price, "why": why,
            "break_even": break_even,
            "cost_samples": cost[1] if cost else 0,
            "cost_source": cost[2] if cost else None,
            "depth_ok": top_qty >= qty,
            "book_gross": gross, "book_worst": worst, "book_filled": filled,
            "by_account": {lab: len(per_account[lab][name])
                           for lab, _ in accounts if name in per_account[lab]},
            "assets": {lab: per_account[lab][name]
                       for lab, _ in accounts if name in per_account[lab]},
            "book": [(lvl["price"], lvl["qty"]) for lvl in m["book"]],
        })

    locked = []
    for name, account_id, qty, avg_float, first_unlock, last_unlock in pipeline:
        m = market.get(name) or {}
        locked.append({
            "name": name, "account_id": account_id, "qty": qty,
            "avg": round(float(avg_float)),
            "first_unlock": first_unlock, "last_unlock": last_unlock,
            "top_bo": m.get("top_bo"),
        })

    return {"rows": rows, "skipped": skipped, "listed": listed_total,
            "locked": locked, "hold_days": hold_days,
            "accounts": [lab for lab, _ in accounts],
            "window": (window_from.isoformat(" "), window_to.isoformat(" "))}


def client_for(accounts):
    """Market data is account-agnostic; use the first key for it so the per-endpoint
    quota is spent on one bucket instead of split unpredictably across accounts."""
    return accounts[0][1]


def render(result: dict) -> None:
    rows, window = result["rows"], result["window"]
    short = short_labels(result["accounts"])
    print(f"Konta: {', '.join(result['accounts'])}")
    print(f"Cost basis: okno {window[0]} .. {window[1]} UTC (z fallbackiem 30d -> cała historia)"
          f"\n            szacunek — pula jest wspólna dla kont, patrz docs/NOTES_sell_report.md")
    print(f"Ceny w centach USD. Sugerowana cena = top buy order, czyli sprzedaż natychmiastowa.\n")

    hdr = (f"{'item':26}{'szt':>4}{'topBO':>7}{'lowL':>7}{'cena':>7}"
           f"{'brutto':>9}{'netto':>9}{'break':>7}{'P&L':>8}  {'gdzie':22}  uwagi")
    print(hdr)
    print("-" * len(hdr))

    net_total = pnl_total = 0.0
    for r in rows:
        if "error" in r:
            print(f"{r['name']:26}{r['qty']:>4}  {r['error']}")
            continue
        gross = r["price"] * r["qty"]
        net = gross * CSFLOAT_FEE
        net_total += net

        notes = []
        if r["why"] != "instant":
            notes.append(r["why"])
        if not r["depth_ok"]:
            # We never price below the top buy order, however thin it is, so the
            # book is never walked down. Deeper levels are irrelevant to the
            # suggestion; all this says is how much fills now vs sits as the
            # cheapest listing at the same price.
            instant = min(r["top_qty"], r["qty"])
            notes.append(f"top księgi mieści {instant} z {r['qty']} szt"
                         f" -> tyle zejdzie od razu, reszta czeka"
                         f" jako najtańszy listing po {r['price']}")
        if r["break_even"] is None:
            notes.append("brak kosztu")
        elif r["cost_source"] != "window":
            notes.append(f"koszt z {r['cost_source']} ({r['cost_samples']} szt)")

        if r["break_even"]:
            pnl = (r["price"] - r["break_even"]) / r["break_even"] * 100
            pnl_cash = (r["price"] - r["break_even"]) * r["qty"] / 100
            pnl_total += pnl_cash
            pnl_str = f"{pnl:+7.1f}%"
            if pnl < 0:
                notes.append(f"STRATA {pnl_cash:+.2f} USD")
        else:
            pnl_str = "      -"

        where = " ".join(f"{short.get(lab, lab)}:{k}"
                         for lab, k in (r.get("by_account") or {}).items())
        print(f"{r['name']:26}{r['qty']:>4}{r['top_bo']:>7}"
              f"{str(r['lowest_listing'] or '-'):>7}{r['price']:>7}"
              f"{gross / 100:>9.2f}{net / 100:>9.2f}"
              f"{str(r['break_even'] or '-'):>7}{pnl_str}  {where:22}  {', '.join(notes)}")

    print("-" * len(hdr))
    print(f"{'RAZEM':26}{sum(r.get('qty', 0) for r in rows):>4}"
          f"{'':>21}{'':>9}{net_total / 100:>9.2f}"
          f"{'':>7}{pnl_total:>+7.2f}$")
    # Withdrawal fee deliberately absent: the balance is recycled into buying skins
    # to resell on Empire, it never leaves for a bank account.
    print("\nnetto = po 2% prowizji CSFloat.")

    if "plan" in result:
        render_plan(result["plan"], result.get("listing_results"), short,
                    execute=result.get("executed", False))

    render_locked(result, short)

    if result["listed"]:
        print(f"\nPominięto {result['listed']} pozycji już wystawionych na CSFloat.")
    if result["skipped"]:
        total = sum(result["skipped"].values())
        print(f"\nPominięto {total} przedmiotów spoza tabeli items "
              f"({len(result['skipped'])} nazw):")
        for name, n in sorted(result["skipped"].items()):
            print(f"    {n}x {name}")


def build_plan(result: dict) -> list[dict]:
    """Flatten the report into one entry per asset to list, at the row's price.

    Price is always the top buy order -- we never undercut the book, however thin
    the top level is. Rows without a market (no buy orders) are not listable.

    The asset ids come from /me/inventory, i.e. our CURRENT Steam ids. They are
    deliberately never taken from purchased_skins: that column holds the SELLER's
    id from the incoming trade offer (trade_bot._record_purchase), and Steam issues
    a fresh id on transfer, so the two never match. Listing off a DB id would
    address someone else's item.
    """
    plan = []
    for row in result["rows"]:
        if "error" in row:
            continue
        for label, assets in (row.get("assets") or {}).items():
            for asset_id in assets:
                plan.append({"account": label, "asset_id": asset_id,
                             "name": row["name"], "price": row["price"]})
    return plan


async def place_listings(accounts: list[tuple[str, CSFloatClient]], plan: list[dict],
                         *, execute: bool) -> list[dict]:
    """Create one buy_now listing per planned asset. Returns per-item outcomes.

    Without ``execute`` nothing is sent -- the plan is only echoed back, so the
    default path cannot touch the account.
    """
    clients = dict(accounts)
    results = []
    for i, item in enumerate(plan, 1):
        if not execute:
            results.append({**item, "status": "dry-run"})
            continue
        client = clients.get(item["account"])
        if client is None:
            results.append({**item, "status": "błąd", "detail": "brak klienta"})
            continue
        try:
            resp = await client.create_listing(asset_id=item["asset_id"],
                                               price=int(item["price"]),
                                               type_="buy_now")
            results.append({**item, "status": "ok",
                            "listing_id": (resp or {}).get("id")})
            logger.info(f"[list] {i}/{len(plan)} {item['account']} "
                        f"{item['name']} @ {item['price']} -> ok")
        except CSFloatError as err:
            # Keep going: one rejected asset (already listed, just traded away,
            # price rule) must not strand the rest of the batch.
            results.append({**item, "status": "błąd", "detail": str(err)})
            logger.error(f"[list] {i}/{len(plan)} {item['account']} "
                         f"{item['name']} @ {item['price']} -> {err}")
    return results


def render_plan(plan: list[dict], results: list[dict] | None, short: dict[str, str],
                *, execute: bool) -> None:
    if not plan:
        print("\nWYSTAWIANIE: nic do wystawienia.")
        return

    by_name: dict[tuple[str, str, int], int] = {}
    for item in plan:
        key = (item["name"], item["account"], item["price"])
        by_name[key] = by_name.get(key, 0) + 1

    total = sum(i["price"] for i in plan)
    header = "WYSTAWIONE" if execute else "PLAN WYSTAWIENIA (próba, nic nie wysłano)"
    print(f"\n{header} — cena = top buy order:")
    hdr = f"  {'item':26}{'szt':>4}{'cena':>7}{'wartość':>10}  {'konto':12}"
    print(hdr)
    print("  " + "-" * (len(hdr) - 2))
    for (name, account, price), qty in sorted(by_name.items()):
        print(f"  {name:26}{qty:>4}{price:>7}{qty * price / 100:>10.2f}"
              f"  {short.get(account, account):12}")
    print("  " + "-" * (len(hdr) - 2))
    print(f"  {'RAZEM':26}{len(plan):>4}{'':>7}{total / 100:>10.2f}   brutto")
    print(f"  {'':26}{'':>4}{'':>7}{total * CSFLOAT_FEE / 100:>10.2f}   netto po 2%")

    if results:
        counts: dict[str, int] = {}
        for r in results:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        print(f"\n  wynik: {', '.join(f'{k}={v}' for k, v in sorted(counts.items()))}")
        for r in results:
            if r["status"] == "błąd":
                print(f"    BŁĄD {r['name']} ({r['asset_id']}): {r.get('detail')}")
    if not execute:
        print("\n  Nic nie wysłano. Aby wystawić naprawdę: --execute")


def render_locked(result: dict, short: dict[str, str]) -> None:
    """Stock still inside the trade hold. Exact, unlike the cost columns above: a
    purchase made inside the hold window cannot have been sold yet."""
    locked = result.get("locked") or []
    if not locked:
        print(f"\nW DRODZE: nic nie czeka na odblokowanie "
              f"(hold {result['hold_days']} dni).")
        return

    print(f"\nW DRODZE — zablokowane trade holdem ({result['hold_days']} dni), "
          f"nie da się tego jeszcze wystawić:")
    hdr = (f"  {'item':26}{'szt':>4}{'śr. zakup':>11}{'rynek':>8}{'P&L':>8}"
           f"  {'odblokowanie':20}{'konto':12}")
    print(hdr)
    print("  " + "-" * (len(hdr) - 2))

    total_qty = 0
    total_pnl = 0.0
    for r in sorted(locked, key=lambda x: -x["qty"]):
        total_qty += r["qty"]
        bo = r["top_bo"]
        if bo:
            pnl = (bo - r["avg"]) / r["avg"] * 100
            total_pnl += (bo - r["avg"]) * r["qty"] / 100
            market, pnl_str = str(bo), f"{pnl:+7.1f}%"
        else:
            market, pnl_str = "-", "      -"
        last = r["last_unlock"]
        print(f"  {r['name']:26}{r['qty']:>4}{r['avg']:>11}{market:>8}{pnl_str}"
              f"  {last:%Y-%m-%d %H:%M}    "
              f"{short.get(r['account_id'], r['account_id'] or '?'):12}")
    print("  " + "-" * (len(hdr) - 2))
    print(f"  {'RAZEM':26}{total_qty:>4}{'':>11}{'':>8}{total_pnl:>+7.2f}$")
    if any(r["account_id"] is None for r in locked):
        # Rows written before db/migrate_2026-07-31_accounts.sql have no owner and
        # cannot be attributed retroactively.
        print("  '?' = zakup sprzed migracji kont (2026-07-31), konto nieznane")


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--min-spread-pct", type=float, default=None,
                    help="podbijaj najniższy listing zamiast sprzedawać w buy order, "
                         "gdy daje to co najmniej tyle %% więcej (domyślnie: nigdy)")
    ap.add_argument("--current-window", action="store_true",
                    help="cost basis z trwającego okna 8-dniowego zamiast poprzedniego")
    ap.add_argument("--no-stall", action="store_true",
                    help="pomiń sprawdzanie już wystawionych pozycji (2 requesty mniej)")
    ap.add_argument("--json", action="store_true", help="surowy JSON zamiast tabeli")
    ap.add_argument("--account", action="append", metavar="ID",
                    help="ogranicz do konta (account_id lub login Steama); "
                         "domyślnie wszystkie skonfigurowane konta")
    ap.add_argument("--hold-days", type=int, default=HOLD_DAYS,
                    help=f"długość trade holdu Steama w dniach (domyślnie {HOLD_DAYS}, "
                         f"zmierzone 2026-07-31)")
    ap.add_argument("--plan", action="store_true",
                    help="pokaż plan wystawienia (próba, nic nie wysyła)")
    ap.add_argument("--execute", action="store_true",
                    help="NAPRAWDĘ wystaw przedmioty na CSFloat po cenie top buy order")
    ap.add_argument("--max-usd", type=float, default=50.0,
                    help="bezpiecznik: nie wystawiaj w jednym przebiegu towaru "
                         "o łącznej wartości brutto większej niż tyle USD (domyślnie 50)")
    ap.add_argument("--limit", type=int, default=None,
                    help="bezpiecznik: wystaw najwyżej tyle sztuk w tym przebiegu")
    ap.add_argument("--only", action="append", metavar="NAZWA",
                    help="wystaw tylko podaną nazwę (można powtórzyć); bez tego "
                         "wszystko co sprzedawalne")
    args = ap.parse_args()

    cfg = load_config()
    # Same env-first chain as main.py: one compose .env drives both the postgres
    # service and the app, config.json stays the fallback for native runs.
    db_cfg = cfg.get("db", {})
    db = DB(user=os.getenv("DB_USER") or os.getenv("POSTGRES_USER") or db_cfg.get("user"),
            password=(os.getenv("DB_PASSWORD") or os.getenv("POSTGRES_PASSWORD")
                      or db_cfg.get("password")),
            host=os.getenv("DB_HOST") or db_cfg.get("host", "localhost"),
            database=os.getenv("DB_NAME") or os.getenv("POSTGRES_DB") or db_cfg.get("database"),
            port=int(os.getenv("DB_PORT") or db_cfg.get("port", 5432)))
    # Both accounts list items (the split exists because Steam caps an inventory at
    # 1000), and each has its OWN CSFloat key -- one key sees only half the stock.
    users = cfg.get("users") or []
    wanted = {a.lower() for a in (args.account or [])}
    selected = []
    for user in users:
        label = account_id(user)
        key = ((user.get("float") or {}).get("api_key"))
        if wanted and label not in wanted and (user.get("username") or "").lower() not in wanted:
            continue
        if not key:
            print(f"[uwaga] konto {label} nie ma klucza CSFloat — pomijam")
            continue
        selected.append((label, key))
    if not selected:
        raise SystemExit("[ERROR] żadne konto nie pasuje / brak kluczy CSFloat")

    await db.connect()
    clients: list[tuple[str, CSFloatClient]] = []
    try:
        for label, key in selected:
            clients.append((label, CSFloatClient(key)))
        result = await gather(clients, db,
                              use_stall=not args.no_stall,
                              min_spread_pct=args.min_spread_pct,
                              shift_to_prev=0 if args.current_window else 1,
                              hold_days=args.hold_days,
                              only={n.lower() for n in args.only} if args.only else None)

        if args.plan or args.execute:
            plan = build_plan(result)
            if args.only and not plan:
                raise SystemExit(
                    f"[STOP] nic sprzedawalnego nie pasuje do --only {args.only}")
            if args.limit is not None:
                plan = plan[:args.limit]
            # The cap is a guard against a mispriced book or a bug turning one run
            # into a fire sale. It refuses rather than silently trimming, because a
            # partial batch at an unexpected size is its own surprise.
            gross = sum(i["price"] for i in plan) / 100
            if args.execute and gross > args.max_usd:
                raise SystemExit(
                    f"[STOP] plan obejmuje {len(plan)} szt za {gross:.2f} USD brutto, "
                    f"limit --max-usd to {args.max_usd:.2f}.\n"
                    f"        Podnieś limit świadomie (--max-usd {gross:.0f}) "
                    f"albo ogranicz partię (--limit N).")
            listing_results = await place_listings(clients, plan, execute=args.execute)
            result["plan"] = plan
            result["listing_results"] = listing_results
            result["executed"] = args.execute
    finally:
        for _, client in clients:
            await client.close()
        await db.close()

    if args.json:
        # locked[] carries raw timestamps from asyncpg, which json cannot encode.
        print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    else:
        render(result)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except CSFloatError as err:
        raise SystemExit(f"[ERROR] CSFloat: {err}")
