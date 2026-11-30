#!/usr/bin/env python3
"""
zero_price_fix
--------------
Symfonia nie pozwala sprzedac niczego za 0, wiec zamowienia z pozycja "gratis"
(promocje 3+1 gratis, 2+1 gratis, prezenty) blokuja sie w Base, bo integrator nie umie
zlecic takiej faktury. Ten skrypt naprawia je w Base, zanim dojdzie do faktury:

  1. pozycji gratis (cena <= 0,10 w walucie zamowienia) ustawia cene 1,00,
  2. kwote tej dopłaty odejmuje rowno od oplaconych pozycji tego samego zamowienia
     (w groszowych krokach), dzieki czemu SUMA ZAMOWIENIA zostaje taka sama co do grosza,
  3. dopisuje znacznik [GRATIS-1ZL] w komentarzu administratora.

Zasady bezpieczenstwa:
  * Repozytorium jest PUBLICZNE, wiec w logach NIE ma danych klientow - tylko numery
    zamowien Base, ilosci i kwoty.
  * Token jest wylacznie w GitHub Secrets (BASELINKER_TOKEN).
  * Domyslnie ZERO_DRY_RUN=1: skrypt niczego nie zapisuje w Base, tylko pokazuje co by zrobil.
  * Po zapisie skrypt pobiera zamowienie ponownie i sprawdza, czy suma sie zgadza.
    Gdy nie - cofa zmiany i loguje blad.
  * Zamowienie bez zadnej pozycji platnej, z cena nie do rozlozenia co do grosza albo
    z nietypowymi cenami jest pomijane i logowane do recznej poprawki (nic nie zmienia).
  * Ponowne uruchomienie jest bezpieczne: po poprawce w zamowieniu nie ma juz pozycji za 0.
"""
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

MARKER = "[GRATIS-1ZL]"

DRY_RUN = os.environ.get("ZERO_DRY_RUN", "1") != "0"
LOOKBACK_HOURS = int(os.environ.get("ZERO_LOOKBACK_HOURS", "72"))
# Cena pozycji gratis po poprawce, w groszach (100 = 1,00 w walucie zamowienia).
FREE_PRICE_CENTS = int(os.environ.get("ZERO_FREE_PRICE_CENTS", "100"))
# Pozycje o cenie nie wiekszej niz to (w walucie zamowienia) traktujemy jako gratis.
THRESHOLD = Decimal(os.environ.get("ZERO_THRESHOLD", "0.10"))
# Statusy Base, ktorych nie ruszamy (domyslnie: Anulowane).
SKIP_STATUS_IDS = {s.strip() for s in os.environ.get("ZERO_SKIP_STATUS_IDS", "93456").split(",") if s.strip()}
# O ile groszy skrypt moze podniesc cene gratisu, zeby kwote dalo sie rozlozyc co do grosza.
MAX_BUMP_CENTS = 30


def log(msg):
    print(msg, flush=True)


# ----------------------------------------------------------------------------
# Base (BaseLinker)
# ----------------------------------------------------------------------------
def http_json(url, data, headers):
    body = urllib.parse.urlencode(data).encode()
    headers = dict(headers)
    headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} z {urllib.parse.urlparse(url).netloc}") from None


def base_call(method, params):
    token = os.environ.get("BASELINKER_TOKEN")
    if not token:
        raise RuntimeError("Brak sekretu BASELINKER_TOKEN")
    res = http_json(
        "https://api.baselinker.com/connector.php",
        {"method": method, "parameters": json.dumps(params)},
        {"X-BLToken": token},
    )
    if res.get("status") != "SUCCESS":
        raise RuntimeError(f"Base {method}: {res.get('error_code')} {str(res.get('error_message'))[:120]}")
    return res


def base_orders(since_ts):
    out, ts = [], since_ts
    for _ in range(20):
        res = base_call("getOrders", {"date_confirmed_from": ts, "get_unconfirmed_orders": False})
        batch = res.get("orders", [])
        out.extend(batch)
        if len(batch) < 100:
            break
        ts = max(int(o["date_confirmed"]) for o in batch) + 1
    return out


# ----------------------------------------------------------------------------
# Logika
# ----------------------------------------------------------------------------
class Skip(Exception):
    """Zamowienia nie da sie bezpiecznie naprawic automatycznie - zostawiamy do recznej poprawki."""


def to_cents(value):
    """Cena (float/str/Decimal) -> grosze. Rzuca Skip, gdy cena ma wiecej niz 2 miejsca po przecinku."""
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        raise Skip(f"nieczytelna cena '{value}'")
    cents = d * 100
    if cents != cents.to_integral_value():
        raise Skip("cena z wiecej niz 2 miejscami po przecinku")
    return int(cents)


def parse_lines(products):
    lines = []
    for p in products:
        d = Decimal(str(p["price_brutto"]))
        lines.append({
            "id": p["order_product_id"],
            "qty": int(p["quantity"]),
            "price": d,
            "tax": Decimal(str(p.get("tax_rate", 0))),
            "orig_price": p["price_brutto"],
        })
    return lines


def find_subset(qtys, target):
    """Zwraca liste indeksow, ktorych ilosci daja dokladnie 'target' (0 = pusta lista), albo None."""
    reach = {0: []}
    for i, q in enumerate(qtys):
        for s, picked in list(reach.items()):
            ns = s + q
            if ns <= target and ns not in reach:
                reach[ns] = picked + [i]
    return reach.get(target)


def plan_fix(products):
    """Zwraca None (nic do roboty) albo plan: {'free': [...], 'paid': [...], 'free_price': grosze, 'total': grosze}.
    Rzuca Skip, gdy nie da sie bezpiecznie naprawic."""
    lines = parse_lines(products)
    free = [l for l in lines if l["price"] <= THRESHOLD]
    if not free:
        return None
    paid = [l for l in lines if l["price"] > THRESHOLD]
    if not paid:
        raise Skip("wszystkie pozycje sa za 0 (brak pozycji platnej, z ktorej mozna odjac)")

    free_rates = {l["tax"] for l in free}
    absorbers = [l for l in paid if len(free_rates) == 1 and l["tax"] in free_rates] or paid
    for l in absorbers:
        l["cents"] = to_cents(l["price"])
    free_qty = sum(l["qty"] for l in free)
    free_old = sum(l["qty"] * to_cents(l["price"]) for l in free)
    units = sum(l["qty"] for l in absorbers)
    qtys = [l["qty"] for l in absorbers]

    for bump in range(MAX_BUMP_CENTS + 1):
        pf = FREE_PRICE_CENTS + bump
        total = free_qty * pf - free_old  # o tyle wzrosnie suma zamowienia po podniesieniu cen gratisu
        base_cut, rest = divmod(total, units)
        subset = find_subset(qtys, rest)
        if subset is None:
            continue
        cuts = [base_cut + (1 if i in subset else 0) for i in range(len(absorbers))]
        if any(c > l["cents"] - 100 for c, l in zip(cuts, absorbers)):
            continue  # cena platnej pozycji nie moze spasc ponizej 1,00
        return {
            "free": free,
            "free_price": pf,
            "total": total,
            "absorbers": absorbers,
            "cuts": cuts,
            "mixed_tax": len(free_rates) != 1 or any(l["tax"] not in free_rates for l in absorbers),
        }
    raise Skip("nie da sie rozlozyc kwoty co do grosza na platne pozycje")


def order_total_cents(products):
    return sum(int(p["quantity"]) * round(Decimal(str(p["price_brutto"])) * 100) for p in products)


def money(cents):
    return f"{cents / 100:.2f}"


def process(order):
    oid = order["order_id"]
    if str(order.get("order_status_id")) in SKIP_STATUS_IDS:
        return None
    comments = order.get("admin_comments") or ""
    if MARKER in comments:
        return None
    try:
        plan = plan_fix(order.get("products", []))
    except Skip as e:
        # Sprawdz najpierw, czy w ogole jest pozycja za 0 - inaczej nie logujemy nic.
        if any(Decimal(str(p["price_brutto"])) <= THRESHOLD for p in order.get("products", [])):
            return f"[DO RECZNEJ POPRAWKI] zamowienie {oid}: {e}"
        return None
    if plan is None:
        return None

    cur = order.get("currency", "")
    free_qty = sum(l["qty"] for l in plan["free"])
    desc = (f"zamowienie {oid}: gratis {free_qty} szt. ({len(plan['free'])} poz.) -> cena {money(plan['free_price'])} {cur}, "
            f"odjecie {money(plan['total'])} {cur} od {len(plan['absorbers'])} poz. platnych"
            + (" (uwaga: rozne stawki VAT)" if plan["mixed_tax"] else ""))
    if DRY_RUN:
        return "[PODGLAD] " + desc

    changes = []  # (order_product_id, stara_cena, nowa_cena) - do ewentualnego cofniecia
    for l in plan["free"]:
        changes.append((l["id"], l["orig_price"], plan["free_price"] / 100))
    for l, cut in zip(plan["absorbers"], plan["cuts"]):
        if cut:
            changes.append((l["id"], l["orig_price"], (l["cents"] - cut) / 100))

    before = order_total_cents(order["products"])
    applied = []
    try:
        for pid, old, new in changes:
            base_call("setOrderProductFields", {"order_id": oid, "order_product_id": pid, "price_brutto": new})
            applied.append((pid, old))
        # weryfikacja: pobierz zamowienie ponownie i porownaj sume
        fresh = base_call("getOrders", {"order_id": oid, "get_unconfirmed_orders": True}).get("orders", [])
        if not fresh:
            raise RuntimeError("nie mozna pobrac zamowienia do weryfikacji")
        fresh = fresh[0]
        after = order_total_cents(fresh["products"])
        if after != before:
            raise RuntimeError(f"suma po zmianie sie nie zgadza ({money(before)} -> {money(after)})")
        note = (comments + "\n" if comments else "") + MARKER
        if len(note) <= 200:  # limit pola admin_comments w API Base
            base_call("setOrderFields", {"order_id": oid, "admin_comments": note})
    except Exception as e:
        for pid, old in reversed(applied):
            try:
                base_call("setOrderProductFields", {"order_id": oid, "order_product_id": pid, "price_brutto": old})
            except Exception:
                log(f"UWAGA zamowienie {oid}: nie udalo sie cofnac pozycji {pid} - sprawdz recznie!")
        return f"[BLAD] zamowienie {oid}: {e} - cofnieto zmiany"
    return "[ZAPISANO] " + desc


def main():
    log(f"== gratisy za 0 -> 1,00 ({'PODGLAD' if DRY_RUN else 'ZAPIS'}) ==")
    since = int((datetime.now(timezone.utc) - timedelta(hours=LOOKBACK_HOURS)).timestamp())
    orders = base_orders(since)
    log(f"Zamowien w Base z ostatnich {LOOKBACK_HOURS} h: {len(orders)}")
    failed = False
    found = 0
    for o in orders:
        msg = process(o)
        if msg:
            found += 1
            log(msg)
            if msg.startswith("[BLAD]"):
                failed = True
    log(f"Zamowien z gratisem do obslugi: {found}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
