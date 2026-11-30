"""Eigene Konten: Klartextnamen je IBAN und Umsatzansicht je Konto (von → an mit Name und IBAN).

Namen werden am Bankzugang je Konto gepflegt (Finanzen → Bankzugang) und überall unter Finanzen angezeigt. Die
Umsätze aller Konten (auch Tagesgeld, Sparkonten, Kinderkonten) werden beim Abruf bzw. Datei-Import gespeichert;
vorgemerkte Umsätze werden beim Buchen ersetzt.
"""

from __future__ import annotations

import time
from datetime import date, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import or_
from sqlalchemy.orm import Session

from . import sepa
from .accounts import _page, _redirect
from .db import AccountTxn, BankAccess, Building, SessionLocal, get_session

router = APIRouter()
_names: Optional[dict] = None
_names_at = 0.0
TTL = 15  # Sekunden – Namen ändern sich selten


# --------------------------------------------------------------------------- Namen
def invalidate() -> None:
    global _names
    _names = None


def names(s: Optional[Session] = None) -> dict[str, str]:
    """IBAN → Klartextname (eigener Name, sonst Rolle in der App bzw. Produkt der Bank)."""
    global _names, _names_at
    if _names is not None and time.time() - _names_at < TTL:
        return _names
    own = s is None
    s = s or SessionLocal()
    try:
        out: dict[str, str] = {}
        for b in s.query(Building).order_by(Building.id):
            if b.account_iban:
                out.setdefault(sepa.normalize_iban(b.account_iban), f"Hauptkonto {b.code or b.name}".strip())
            if b.reserve_iban:
                out.setdefault(sepa.normalize_iban(b.reserve_iban), f"Rücklagenkonto {b.code or b.name}".strip())
        for a in s.query(BankAccess).order_by(BankAccess.id):
            for x in a.accounts or []:
                iban = x.get("iban", "")
                if x.get("alias"):
                    out[iban] = x["alias"]
                else:
                    out.setdefault(iban, " ".join(v for v in (x.get("product") or x.get("type") or "Konto",
                                                              (x.get("owner") or "").split(" ")[0]) if v))
        _names, _names_at = out, time.time()
        return out
    finally:
        if own:
            s.close()


def label(iban: str, fallback: str = "") -> str:
    iban = sepa.normalize_iban(iban)
    return names().get(iban, "") or fallback


def own_ibans(s: Session) -> set:
    return {x.get("iban") for a in s.query(BankAccess) for x in (a.accounts or [])} | set(names(s))


# --------------------------------------------------------------------------- Umsätze speichern
def store(s: Session, txns: list, snapshot: Optional[set] = None) -> int:
    """Umsätze aller eigenen Konten speichern (Dubletten über den Fingerabdruck, Vormerkungen ersetzen)."""
    from .bankimport import match_pending

    by_acc: dict[str, list] = {}
    for t in txns:
        iban = sepa.normalize_iban(t.account_iban)
        if iban:
            by_acc.setdefault(iban, []).append(t)
    new = 0
    for iban, items in by_acc.items():
        seen = {d for (d,) in s.query(AccountTxn.digest).filter(AccountTxn.account_iban == iban)}
        open_p = s.query(AccountTxn).filter(AccountTxn.account_iban == iban, AccountTxn.pending.is_(True)).all()
        kept = set()
        for t in items:
            if t.digest in seen:
                kept |= {p.id for p in open_p if p.digest == t.digest}
                continue
            seen.add(t.digest)
            old = None if t.pending else match_pending([p for p in open_p if p.id not in kept], t)
            if old is not None:
                old.booking_date, old.amount, old.digest, old.pending = t.booking_date, t.amount, t.digest, False
                old.name, old.iban, old.purpose = t.name[:200] or old.name, t.iban[:34] or old.iban, t.purpose[:2000]
                old.e2e, old.info = t.e2e[:100], t.info[:100]
                open_p.remove(old)
                continue
            s.add(AccountTxn(account_iban=iban, booking_date=t.booking_date, amount=t.amount, name=t.name[:200],
                             iban=t.iban[:34], purpose=t.purpose[:2000], e2e=t.e2e[:100], info=t.info[:100],
                             pending=bool(t.pending), digest=t.digest, source=t.source[:20]))
            new += 1
        if snapshot and iban in snapshot:
            for p in open_p:
                if p.id not in kept:
                    s.delete(p)
    s.commit()
    return new


# --------------------------------------------------------------------------- Web
def accounts_list(s: Session) -> list[dict]:
    out, seen = [], set()
    for a in s.query(BankAccess).order_by(BankAccess.id):
        for x in a.accounts or []:
            out.append({**x, "name": label(x["iban"]), "access": a.name})
            seen.add(x["iban"])
    for iban, nm in names(s).items():
        if iban not in seen:
            out.append({"iban": iban, "name": nm, "access": ""})
    return out


@router.get("/admin/finanzen/konto")
def account_default(s: Session = Depends(get_session)):
    from .finance import finance_iban

    accs = accounts_list(s)
    iban = finance_iban(s) if any(a["iban"] == finance_iban(s) for a in accs) else (accs[0]["iban"] if accs else "")
    return _redirect(f"/admin/finanzen/konto/{iban}" if iban else "/admin/bank",
                     "" if iban else "Noch kein Konto – Bankzugang einrichten.")


@router.get("/admin/finanzen/konto/{iban}", response_class=HTMLResponse)
def account_page(request: Request, iban: str, q: str = "", tage: int = 90, s: Session = Depends(get_session)):
    iban = sepa.normalize_iban(iban)
    accs = accounts_list(s)
    me = next((a for a in accs if a["iban"] == iban), None)
    if me is None:
        raise HTTPException(404)
    qry = s.query(AccountTxn).filter(AccountTxn.account_iban == iban)
    if tage:
        qry = qry.filter(or_(AccountTxn.booking_date >= date.today() - timedelta(days=tage), AccountTxn.pending.is_(True)))
    if q.strip():
        like = f"%{q.strip()}%"
        qry = qry.filter(or_(AccountTxn.name.ilike(like), AccountTxn.purpose.ilike(like), AccountTxn.iban.ilike(like.replace(" ", ""))))
    rows = qry.order_by(AccountTxn.pending.desc(), AccountTxn.booking_date.desc(), AccountTxn.id.desc()).limit(1000).all()
    total = s.query(AccountTxn).filter(AccountTxn.account_iban == iban).count()
    from .banking import refresh_info

    return _page(request, "konto.html", acct=me, accs=accs, rows=rows, q=q, tage=tage, total=total, nm=names(s),
                 fmt_iban=sepa.format_iban, bank_refresh=refresh_info(s),
                 refresh_back=f"/admin/finanzen/konto/{iban}")


@router.post("/admin/bank/access/{aid}/names")
async def save_names(request: Request, aid: int, s: Session = Depends(get_session)):
    form = await request.form()
    acc = s.get(BankAccess, aid)
    if acc is None:
        raise HTTPException(404)
    accounts = []
    for x in acc.accounts or []:
        x = dict(x)
        x["alias"] = " ".join(str(form.get(f"alias_{x['iban']}", x.get("alias", ""))).split())[:60]
        accounts.append(x)
    acc.accounts = accounts
    s.commit()
    invalidate()
    return _redirect(f"/admin/bank#bank-{aid}", "Kontonamen gespeichert")


# --------------------------------------------------------------------------- Online-Banking: Übersicht, Zahlungsverkehr
def group(x: dict) -> str:
    t = (x.get("type") or "").lower()
    pr = f"{x.get('product', '')} {x.get('alias', '')}".lower()
    if "darlehen" in t or "kredit" in t or "darlehen" in pr or "baudarlehen" in pr:
        return "kredite"
    if any(k in t for k in ("spar", "festgeld", "depot")) or any(k in pr for k in ("spar", "tagesgeld", "festgeld")):
        return "sparen"
    return "konten"


GROUPS = [("konten", "Girokonten"), ("sparen", "Spar- & Tagesgeldkonten"), ("kredite", "Kredite & Darlehen")]


@router.get("/admin/finanzen", response_class=HTMLResponse)
def home(request: Request, s: Session = Depends(get_session)):
    from . import banking, finance, reserves
    from .db import AuditReport

    accs = accounts_list(s)
    grouped = {k: [a for a in accs if group(a) == k] for k, _ in GROUPS}
    bal = [a for a in accs if a.get("balance") is not None]
    assets = round(sum(a["balance"] for a in bal if group(a) != "kredite" and a["balance"] > 0), 2)
    loans = round(sum(a["balance"] for a in bal if group(a) == "kredite"), 2)
    pending = round(sum(a.get("pending") or 0 for a in accs), 2)
    latest = s.query(AccountTxn).order_by(AccountTxn.pending.desc(), AccountTxn.booking_date.desc(),
                                          AccountTxn.id.desc()).limit(12).all()
    finance.seed(s)
    d = finance.overview(s)
    res = []
    for b in s.query(Building).order_by(Building.id):
        if not b.reserve_iban:
            continue
        rows = reserves.balances(s, b)
        total = round(sum(r["total"] for r in rows), 2)
        res.append({"bld": b, "total": total, "bank": b.bank_reserve_balance,
                    "negative": [r for r in rows if r["total"] < -0.005 and not r["ref"].startswith("kr:")],
                    "diff": round(b.bank_reserve_balance - total, 2) if b.bank_reserve_balance is not None else None})
    return _page(request, "finance_home.html", grouped=grouped, groups=GROUPS, assets=assets, loans=loans,
                 net=round(assets + loans, 2), pending=pending, latest=latest, nm=names(s), d=d, res=res,
                 exports=banking.open_exports(s), audit=s.query(AuditReport).order_by(AuditReport.id.desc()).first(),
                 fmt_iban=sepa.format_iban, bank_refresh=banking.refresh_info(s), refresh_back="/admin/finanzen",
                 has_access=s.query(BankAccess).first() is not None)


@router.get("/admin/finanzen/zahlung", response_class=HTMLResponse)
def payments(request: Request, s: Session = Depends(get_session)):
    """Zahlungsverkehr: Überweisung/Übertrag und offene Aufträge der App."""
    from . import banking

    accesses = s.query(BankAccess).order_by(BankAccess.id).all()
    own = [(a, x) for a in accesses for x in (a.accounts or [])]
    log = sorted(([dict(e, bank=a.name) for a in accesses for e in (a.log or [])
                   if any(k in e.get("m", "") for k in ("Auftrag", "Übertrag", "Überweisung", "Auffüllen", "eingereicht"))]),
                 key=lambda e: e["t"][6:10] + e["t"][3:5] + e["t"][0:2] + e["t"][11:], reverse=True)[:20]
    return _page(request, "zahlung.html", own=own, exports=banking.open_exports(s), de=banking._de,
                 fmt_iban=sepa.format_iban, today=date.today(), log=log, bank_refresh=banking.refresh_info(s),
                 refresh_back="/admin/finanzen/zahlung")
