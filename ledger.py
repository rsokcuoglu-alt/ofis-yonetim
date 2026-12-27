"""Kayit kurallari: sahiplik, teslim, butce. Ag ve dosya islemi yok; girdiler degistirilmez.

Onay ve kimlik denetimi burada degil, denetleyicidedir: buraya gelen olayin
`sahip` ve `saglayici` alanlari denetleyicinin dogruladigi degerlerdir.

Sonuclar: ok, yinelenen, eski_numara, eski_surum, sahipli, durduruldu,
butce_yok, mesgul, sero (Sero'nun karari bekleniyor), gecersiz.
"""
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

LEASE = timedelta(hours=2)
WEEKLY_LIMIT = 4
MAX_REVISIONS = 2
BACKUP_OWNER = "claude-yedek"
BACKUP_PROVIDER = "claude"  # bu saglayicinin son haftalik hakki yedege ayrilir


@dataclass(frozen=True)
class Card:
    id: int
    version: str
    state: str  # onayli | calisiyor | teslim | kabul | engelli | sero_bekliyor
    owner: str | None
    epoch: int
    lease_until: datetime | None
    last_step: int
    revisions: int
    result: str | None
    seen: list[str]


@dataclass(frozen=True)
class Budget:
    used: dict[str, int]  # bu haftaki baslangic sayisi
    busy: int  # suren is sayisi


def apply(card: Card, event: dict, now: datetime, budget: Budget,
          stopped: bool) -> tuple[Card, Budget, str]:
    kind = event["tur"]
    key = f'{card.id}:{event["surum"]}:{event["no"]}:{event["adim"]}:{kind}'

    def refuse(reason):
        return card, budget, reason

    def done(new_card, new_budget=budget, result="ok"):
        return replace(new_card, seen=[*card.seen, key]), new_budget, result

    if key in card.seen:
        return refuse("yinelenen")
    if event["surum"] != card.version:
        return refuse("eski_surum")
    if card.state == "sero_bekliyor":
        return refuse("sero")

    if kind == "al":
        if stopped:
            return refuse("durduruldu")
        expired = card.state == "calisiyor" and card.lease_until <= now
        if card.state != "onayli" and not expired:
            return refuse("sahipli")
        if budget.busy >= 1:
            return refuse("mesgul")
        provider = event["saglayici"]
        limit = WEEKLY_LIMIT
        if provider == BACKUP_PROVIDER and event["sahip"] != BACKUP_OWNER:
            limit -= 1
        used = budget.used.get(provider, 0)
        if used >= limit:
            return refuse("butce_yok")
        return done(replace(card, state="calisiyor", owner=event["sahip"],
                            epoch=card.epoch + 1, lease_until=now + LEASE),
                    Budget(used={**budget.used, provider: used + 1}, busy=budget.busy + 1))

    if kind in ("adim", "teslim", "engel"):
        if stopped:
            return refuse("durduruldu")
        current = (card.state == "calisiyor" and event["no"] == card.epoch
                   and event["sahip"] == card.owner and card.lease_until > now)
        if not current:
            return refuse("eski_numara")
        if kind == "teslim":
            return done(replace(card, state="teslim", result=event["veri"], lease_until=None),
                        replace(budget, busy=max(budget.busy - 1, 0)))
        if kind == "engel":  # arac hata verdi: is durur, yeni kosu acilmaz
            return done(replace(card, state="engelli", lease_until=None),
                        replace(budget, busy=max(budget.busy - 1, 0)))
        if event["adim"] <= card.last_step:  # ilerleme yoksa sure uzamaz
            return refuse("yinelenen")
        return done(replace(card, last_step=event["adim"], lease_until=now + LEASE))

    if card.state != "teslim":
        return refuse("gecersiz")
    if event["no"] != card.epoch:
        return refuse("eski_numara")
    if kind == "kabul":
        return done(replace(card, state="kabul"))
    if kind == "iade":
        if card.revisions >= MAX_REVISIONS:
            return done(replace(card, state="sero_bekliyor"), result="sero")
        return done(replace(card, state="onayli", owner=None, result=None,
                            revisions=card.revisions + 1))
    return refuse("gecersiz")
