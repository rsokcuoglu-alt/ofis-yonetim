"""Denetleyici ve nobetci. `run` saftir (ag yok); `main` GitHub ile konusur.

Is kartlari: calisma deposunda `is` etiketli kayitlar. Govdede `BULUT=evet|hayir` durur.
Asil kayit onay deposundaki `durum.json`; govdedeki `<!--durum {...} -->` blogu aynasidir. Istekler yorumdur:
`OFIS {"tur": "al", "sahip": "yerel", "saglayici": "codex", "surum": "v1", "no": 0}`.
Onay ve durdurma ayri depodan, yalniz depo sahibinin actigi kayit basliklarindan okunur.

Bilinen sinir: ajanlar ayni hesabi kullanir ve birbirlerinden ayirt edilemezler.
Guvenilen tek yer onay deposudur (kod, kayit, onay).
"""
import hashlib
import json
import os
import re
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ledger import Budget, Card, apply

AGENT = "eksenoperasyon-svg"  # calisma deposunda istek yazabilen tek hesap
FOUNDER = "rsokcuoglu-alt"  # onay deposunun sahibi
CLOUD_OWNERS = ("claude-bulut", "claude-yedek")
PROVIDERS = ("claude", "codex", "antigravity", "copilot", "grok")
HEARTBEAT_STALE = timedelta(hours=2)
PICKUP_WAIT = timedelta(minutes=15)
CLOUD_WAIT = timedelta(hours=1)
STATE = re.compile(r"\n*<!--durum (.*?) -->", re.S)


@dataclass(frozen=True)
class Action:
    kind: str  # yaz_durum | etiket | yorum | bildir
    card_id: int
    payload: str


def content(body):
    return STATE.sub("", body.replace("\r\n", "\n")).strip()


def fingerprint(body, version):
    return hashlib.sha256(f"{version}\n{content(body)}".encode()).hexdigest()[:32]


def approval_title(number, body, version):
    return f"ONAY {number} {fingerprint(body, version)}"


def read_json(text):
    """Bastaki JSON'u okur; arac yorumun sonuna imza ekleyebilir."""
    return json.JSONDecoder().raw_decode(text.strip())[0]


def read_state(body):
    match = STATE.search(body)
    return json.loads(match.group(1)) if match else {}


def _time(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")) if text else None


def _card(number, state):
    return Card(
        id=number, version=state.get("version", "v1"), state=state.get("state", "onayli"),
        owner=state.get("owner"), epoch=state.get("epoch", 0),
        lease_until=_time(state.get("lease_until")), last_step=state.get("last_step", 0),
        revisions=state.get("revisions", 0), result=state.get("result"),
        seen=state.get("seen", []))


def _store(state, card):
    data = asdict(card)
    data.pop("id")
    data["lease_until"] = card.lease_until.isoformat() if card.lease_until else None
    state.update(data)


def _budget(states, cards, now):
    week = now.isocalendar()[:2]
    used = {}
    for state in states.values():
        for start in state.get("starts", []):
            if _time(start["at"]).isocalendar()[:2] == week:
                used[start["provider"]] = used.get(start["provider"], 0) + 1
    busy = sum(1 for c in cards.values() if c.state == "calisiyor" and c.lease_until > now)
    return Budget(used=used, busy=busy)


def run(cards, now, heartbeat, approvals, stopped, store):
    """cards: [{number, body, createdAt, labels, closed, comments: [{id, author, body}]}].
    Kapali kartlar yalniz butce icin sayilir.
    approvals: sahibin ONAY basliklari.
    store: asil kayit {"no": durum}, yerinde guncellenir. Govdedeki durum blogu yalniz aynadir;
    ondan hicbir sey okunmaz."""
    states = {int(number): dict(state) for number, state in store.items()}
    for c in cards:
        state = states.setdefault(c["number"], {})
        if state.get("state") in ("teslim", "kabul"):
            state["result"] = _result(c["comments"], state)
    ledger = {n: _card(n, s) for n, s in states.items()}
    actions = []

    for raw in sorted(cards, key=lambda c: c["number"]):
        if raw.get("closed"):
            continue
        number, body = raw["number"], raw["body"]
        state = states[number]
        state.setdefault("since", raw["createdAt"])
        done = state.setdefault("done", [])
        notified = state.setdefault("notified", [])
        title = approval_title(number, body, ledger[number].version)
        approved = title in approvals

        def notify(key, text):
            if key not in notified:
                notified.append(key)
                actions.append(Action("bildir", number, f"@{FOUNDER} kart {number}: {text}"))

        def take(event):
            budget = _budget(states, ledger, now)
            new_card, new_budget, result = apply(ledger[number], event, now, budget, stopped)
            short = re.search(r"^SURE_DK=(\d{1,4})$", content(body), re.M)  # yalniz sinama
            if result == "ok" and short and event["tur"] in ("al", "adim"):
                lease = min(new_card.lease_until, now + timedelta(minutes=int(short.group(1))))
                new_card = _with_lease(new_card, lease)
            if result == "ok" and event["tur"] == "teslim":
                new_card = Card(**{**asdict(new_card), "result": str(new_card.result)[:200]})
            ledger[number] = new_card
            if result == "ok" and event["tur"] == "al":
                state.setdefault("starts", []).append(
                    {"provider": event["saglayici"], "at": now.isoformat()})
            return result

        for comment in raw["comments"]:
            if comment["id"] in done or not comment["body"].startswith("OFIS "):
                continue
            done.append(comment["id"])
            if comment["author"] != AGENT:
                continue
            try:
                event = {"adim": 0, "veri": "", "saglayici": "", **read_json(comment["body"][5:]),
                         "id": comment["id"]}
                if event["tur"] == "al":
                    # bulut sahipligini yalniz denetleyici verir
                    if event["sahip"] in CLOUD_OWNERS:
                        continue
                    if event["saglayici"] not in PROVIDERS:
                        raise ValueError("bilinmeyen saglayici")
                    result = take(event) if approved else "onaysiz"
                else:
                    result = take(event)
            except Exception:  # ajanin yazdigi hicbir yorum kosuyu cokertemez
                result = "bozuk_istek"
            actions.append(Action("yorum", number, f"KONTROL {comment['id']}: {result}"))

        card = ledger[number]
        cloud = "BULUT=evet" in content(body)
        expired = card.state == "calisiyor" and card.lease_until <= now

        if expired and card.owner in CLOUD_OWNERS:
            _close(ledger, number, "engelli")
            notify(f"engelli:{card.epoch}", "bulut isi sonuc vermedi; yeni kosu acilmadi.")
        elif expired and not approved:  # onay kalkti ya da icerik degisti
            _close(ledger, number, "engelli")
            notify(f"engelli:{card.epoch}", "is yarim kaldi ve onayi gecerli degil.")
        elif card.state == "onayli" and not approved:
            notify(f"onay:{title}", f"onay bekliyor. Onay deposunda su baslikla kayit ac: {title}")
        elif (card.state == "onayli" or expired) and not stopped:
            if cloud:
                owner = "claude-yedek" if expired else "claude-bulut"
                result = take({"id": 0, "tur": "al", "sahip": owner, "saglayici": "claude",
                               "surum": card.version, "no": card.epoch, "adim": 0, "veri": ""})
                if result == "ok":  # hak once ayrilir, gorev sonra uyandirilir
                    ledger[number] = _with_lease(ledger[number], now + CLOUD_WAIT)
                    state["flagged_at"] = now.isoformat()
                    actions.append(Action("etiket", number, "devral"))
                    if expired:
                        notify(f"devir:{card.epoch}", "yerel is durdu; bulut devraliyor.")
                elif result != "mesgul":
                    notify(f"{result}:{card.epoch}", f"bulut isi baslatilamadi: {result}.")
            elif expired:
                _close(ledger, number, "engelli")
                notify(f"engelli:{card.epoch}", "yerel is durdu; bulutta yapilamaz.")
            elif now - _time(state["since"]) >= PICKUP_WAIT:
                notify("alinmadi", "onayli is 15 dakikadir alinmadi.")

        card = ledger[number]
        # uyandirma yarida kalmissa (etiket yok) hak harcamadan tekrarla
        if (card.state == "calisiyor" and card.owner in CLOUD_OWNERS and approved and not stopped
                and card.lease_until > now and "devral" not in raw.get("labels", [])
                and state.get("relabel") != card.epoch  # her sahiplikte en cok bir kez
                and not any(a.kind == "etiket" and a.card_id == number for a in actions)):
            state["relabel"] = card.epoch
            actions.append(Action("etiket", number, "devral"))
        if (card.state == "calisiyor" and card.owner not in CLOUD_OWNERS and heartbeat
                and now - heartbeat > HEARTBEAT_STALE):
            notify(f"damga:{card.epoch}", "bilgisayardan 2 saattir damga yok (yalniz uyari).")

        _store(state, card)
        block = json.dumps(state, ensure_ascii=True, sort_keys=True).replace("-->", "--\\u003e")
        mirror = f"{content(body)}\n\n<!--durum {block} -->"
        if mirror != body.replace("\r\n", "\n"):
            actions.append(Action("yaz_durum", number, mirror))

    for number, state in states.items():
        if state:
            store[str(number)] = {k: v for k, v in state.items() if k != "result"}

    # once yorumlar (kesilirse tekrar gider, kaybolmaz), sonra durum, en son uyandirma
    order = {"yorum": 0, "bildir": 0, "yaz_durum": 1, "etiket": 2}
    return sorted(actions, key=lambda a: order[a.kind])


def _close(ledger, number, new_state):
    card = ledger[number]
    ledger[number] = Card(**{**asdict(card), "state": new_state, "lease_until": None})


def _with_lease(card, until):
    return Card(**{**asdict(card), "lease_until": until})


def heartbeat_time(text):
    """Damga kaydini ajan yazar: bozuk ya da saat dilimsiz deger yok sayilir."""
    try:
        stamp = _time(text.strip())
    except ValueError:
        return None
    return stamp if stamp and stamp.tzinfo else None


def _result(comments, state):
    """Teslim metni kayda yazilmaz; islenmis teslim yorumundan okunur."""
    for comment in comments:
        if comment["id"] in state.get("done", []) and comment["author"] == AGENT:
            try:
                event = read_json(comment["body"][5:])
                if (event["tur"], event["no"], event["sahip"]) == (
                        "teslim", state.get("epoch"), state.get("owner")):
                    return str(event.get("veri", ""))[:200]
            except Exception:
                continue
    return None


def load_store(path):
    """Asil kayit. Yoksa ya da bozuksa hata: bos kayitla butce sifirlanirdi."""
    store = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(store, dict):
        raise ValueError("kayit bir JSON nesnesi degil")
    return store


def save_store(path, store):
    Path(path).write_text(json.dumps(store, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    git = ["git", "-c", "user.name=github-actions[bot]",
           "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com"]
    subprocess.run([*git, "add", str(path)], check=True)
    if subprocess.run([*git, "diff", "--cached", "--quiet"]).returncode:
        subprocess.run([*git, "commit", "-qm", "kayit guncellendi"], check=True)
        subprocess.run([*git, "push", "-q"], check=True)


def execute(actions, save, post, warn, patch, label):
    """Once yorum ve uyarilar, sonra asil kayit, en son ayna ve uyandirma."""
    later = []
    for action in actions:
        if action.kind == "yorum":
            post(action.card_id, action.payload)
        elif action.kind == "bildir":
            warn(action.payload)
        else:
            later.append(action)
    save()
    failed = None
    for action in later:  # tek kartin hatasi digerlerini durdurmasin
        try:
            {"yaz_durum": patch, "etiket": label}[action.kind](action.card_id, action.payload)
        except Exception as error:
            failed = error
    if failed:
        raise failed


def gh(*args, stdin=None, token=None):
    env = {**os.environ, "GH_TOKEN": token} if token else None
    return subprocess.run(["gh", *args], input=stdin, check=True, capture_output=True,
                          text=True, encoding="utf-8", env=env).stdout


def pages(path, token=None):
    out = gh("api", "--paginate", "--slurp", path, token=token)
    return [item for page in json.loads(out) for item in page]


def founder_titles():
    path = f"repos/{FOUNDER}/ofis-yonetim/issues?state=open&per_page=100"
    return {i["title"].strip() for i in pages(path)
            if i["user"]["login"] == FOUNDER and "pull_request" not in i}


def main():
    """ofis-yonetim is akisinda kosar: kartlara OFIS_ANAHTAR, kendi deposuna GH_TOKEN ile."""
    repo, key, own = os.environ["KART_DEPOSU"], os.environ["OFIS_ANAHTAR"], os.environ["GH_REPO"]
    store = load_store("durum.json")
    titles = founder_titles()
    cards, heartbeat = [], None
    for issue in pages(f"repos/{repo}/issues?state=all&per_page=100", key):
        labels = [label["name"] for label in issue["labels"]]
        closed = issue["state"] == "closed"
        if "damga" in labels and not closed:
            heartbeat = heartbeat_time(issue["body"] or "")
        if "is" not in labels:
            continue
        comments = pages(f"repos/{repo}/issues/{issue['number']}/comments?per_page=100", key)
        cards.append({
            "number": issue["number"], "body": issue["body"] or "",
            "createdAt": issue["created_at"], "labels": labels, "closed": closed,
            "comments": [{"id": c["id"], "author": c["user"]["login"], "body": c["body"]}
                         for c in comments]})

    def send(method, path, data, token=None):
        return gh("api", "-X", method, path, "--input", "-", stdin=json.dumps(data), token=token)

    def post(number, text):
        send("POST", f"repos/{repo}/issues/{number}/comments", {"body": text}, key)

    def warn(text):
        # is akisinin kendi kimligiyle: sahibin anahtariyla yazilsa telefona bildirim gelmez
        found = [i["number"] for i in pages(f"repos/{own}/issues?state=open&per_page=100")
                 if i["title"] == "Uyarilar" and i["user"]["login"] == "github-actions[bot]"]
        number = found[0] if found else json.loads(
            send("POST", f"repos/{own}/issues", {"title": "Uyarilar"}))["number"]
        send("POST", f"repos/{own}/issues/{number}/comments", {"body": text})

    def patch(number, body):
        send("PATCH", f"repos/{repo}/issues/{number}", {"body": body}, key)

    def label(number, name):
        if "DUR" in founder_titles():  # kosu sirasinda durdurulmus olabilir
            return
        target = f"repos/{repo}/issues/{number}/labels"
        try:  # etiket zaten varsa gorev uyanmaz: once kaldir
            gh("api", "-X", "DELETE", f"{target}/{name}", token=key)
        except subprocess.CalledProcessError:
            pass
        send("POST", target, {"labels": [name]}, key)

    actions = run(cards, datetime.now(timezone.utc), heartbeat, titles, "DUR" in titles, store)
    execute(actions, lambda: save_store("durum.json", store), post, warn, patch, label)


if __name__ == "__main__":
    main()
