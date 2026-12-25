"""What a carrier's sentence says about a parcel, in German or English.

Carriers that tell their news in plain words (DPD, Hermes) share these rules.
A wrong "delivered" or "returned" ends the tracking and cannot be undone, so a
sentence only counts as the end where it says so in the past and without a
doubt: no "will", no "can", no "not", no "if". Who handed the parcel to whom
matters too: "handed over to the carrier" and "collected at the sender" are
the start of the way, not its end.
"""

from __future__ import annotations

import re

from parcelmaster.status import Status

_I = re.I

#: A sentence about what may happen: nothing in it has happened yet.
_CONDITIONAL = re.compile(
    r"\b(falls|wenn|sofern|sollten wir|andernfalls|ansonsten|if|unless|in case|otherwise)\b"
    r"|^wird es nicht|^sollte\b|^erfolgt kein"
    r"|nach \d+ (tagen|werktagen) erfolgt|within \d+ days",
    _I,
)
#: Words that take the past out of a sentence: it tells what is to come or what is not.
_NOT_DONE = re.compile(
    r"\b(wird|werden soll|soll|sollte|sollen|kann|könnte|muss|wann|dass|nicht|kein|keine)\b"
    r"|\b(will|shall|can|could|should|not|to be|when)\b|n't\b",
    _I,
)
_SHOP = r"(paketshop|paket ?shop|pickup|abholstation|packstation|filiale|parcel ?shop|parcelshop)"

# Arrived without a doubt, even where the same sentence says the recipient was not
# met: left with a neighbour, at the agreed place, or fetched by the recipient.
_ARRIVED_ANYWAY = re.compile(
    r"\b(bei|beim|an) (einem |einen |den |dem |ihrem |ihren )?nachbar\w*\b[^.]{0,40}?"
    r"\b(abgegeben|zugestellt|übergeben)\b"
    r"|\babgabe (beim|bei einem|bei ihrem) nachbar|\bzustellung an (den |einen )?nachbar"
    r"|\bdelivered to (a |the |your )?neighbou?r|\bleft with (a |the |your )?neighbou?r"
    r"|\b(abgestellt|eingelegt)\b|ablageort\b[^.]{0,30}\bhinterlegt\b|\babstellgenehmigung\b"
    r"|\bleft (at|in) (the |an |your )?(agreed |desired |requested )?(safe )?(place|location)"
    r"|\bdeposited in\b"
    r"|\b(vom|durch den|von dem) empfänger\b[^.]{0,40}?\babgeholt\b"
    r"|\babholung durch den empfänger"
    r"|\bcollected by (the )?(recipient|consignee|customer)",
    _I,
)
# "Hinterlegt in: Briefkasten" is the end; "hinterlegt in: Paketshop" is a place to fetch it.
_LEFT_IN = re.compile(r"\bhinterlegt in:?\s*(\S.*)", _I)

_RETURNED = re.compile(
    r"zurück an den (absender|versender)|an den (absender|versender) zurück"
    r"|rücksendung an den (absender|versender)|zurückgesandt|zurückgeschickt"
    r"|return(ed)? to (the )?(sender|consignor)|being returned|sent back to",
    _I,
)
# Waiting at a shop. The sender handing a parcel in there, or a return, is the start.
_AT_SHOP = re.compile(
    rf"{_SHOP}[^.]{{0,200}}?\b(abgegeben|hinterlegt|bereit|zugestellt|angekommen|übergeben|wartet)\b"
    rf"|\b(zugestellt|hinterlegt|abgegeben|übergeben)\b[^.]{{0,60}}?{_SHOP}"
    r"|zur abholung|abholbereit|\bkann\b[^.]{0,40}\babgeholt werden"
    r"|noch nicht abgeholt|darauf,? abgeholt zu werden"
    r"|ready for (pick-?up|collection)|awaiting collection"
    rf"|\b(delivered|handed)\b[^.]{{0,30}}?\bto (a |the )?{_SHOP}",
    _I,
)
_NOT_THE_RECIPIENTS = re.compile(
    r"\b(vom|beim|durch den) (versender|absender)\b|\bretoure\b|\bretourenpaket\b"
    r"|\ban (dpd|hermes|gls|dhl|uns|unseren|den zusteller|das zustelldepot)\b"
    r"|\bby the (sender|consignor)\b|\breturn parcel\b",
    _I,
)
_PROBLEM = re.compile(
    r"nicht (erfolgreich )?(zugestellt|zustellen|angetroffen|zustellbar|möglich|gefunden)"
    r"|\bkonnten? (\w+ ){0,6}nicht\b|zustellversuch|zustellhindernis"
    r"|annahme (wurde )?verweigert|\bbeschädigt|\bverzögert|verzögert sich|\bverspätet"
    r"|fehlgeleitet|\b(sie|dich|euch) (heute )?verpasst\b|komme noch ?(ein)?mal"
    r"|could not|\bnot (be |been )?delivered|unsuccessful|\brefused\b|\bdamaged|\bis delayed"
    r"|\bdelayed\b|misrouted|missed you|nobody (was )?(at home|met)|delivery attempt"
    r"|address (was |could )?not (be )?found",
    _I,
)
_DELIVERED = re.compile(
    r"\bzugestellt\b|\bausgeliefert\b|\bzustellung erfolgreich"
    r"|\b(dem|an den|an die) empfänger(in)?\b[^.]{0,30}\bübergeben\b|\bpersönlich übergeben\b"
    r"|\bdelivered\b",
    _I,
)
_OUT_FOR_DELIVERY = re.compile(
    r"in (der )?zustellung|zustellfahrzeug|zustelltour"
    r"|\bwird\b[^.]{0,60}\bheute\b[^.]{0,60}\b(zugestellt|übergeben)\b"
    r"|\bwird ihnen\b[^.]{0,40}\bübergeben\b|gleich bei ihnen|im laufe des tages"
    r"|out for delivery|on the delivery vehicle|will be delivered today",
    _I,
)
_REGISTERED = re.compile(
    r"auftragsdaten|paketdaten|sendungsdaten|paketinfo|elektronisch (angekündigt|übermittelt)"
    r"|\bangekündigt\b|noch nicht (an|bei) \w+ übergeben|noch nicht (an|bei) (dpd|hermes|uns)\b"
    r"|\b(uns|versender|absender) noch nicht übergeben"
    r"|order (information|data)|parcel data|shipment data|not yet (been )?(handed|received)"
    r"|has been announced|announced electronically",
    _I,
)

#: Which of several sentences leads. Arrived beyond doubt beats everything; a
#: parcel waiting at a shop beats the failed attempt that brought it there; a
#: problem beats a plain "delivered", because a wrong end cannot be taken back.
_ARRIVED = "arrived"
_RANK = (
    _ARRIVED,
    Status.RETURNED,
    Status.READY_FOR_PICKUP,
    Status.PROBLEM,
    Status.DELIVERED,
    Status.OUT_FOR_DELIVERY,
    Status.REGISTERED,
)


def conditional(sentence: str) -> bool:
    """Whether a sentence tells of what may happen, not of what did."""
    return bool(_CONDITIONAL.search(sentence))


def _one(sentence: str) -> object | None:
    """What a single sentence says."""
    conditional = bool(_CONDITIONAL.search(sentence))
    not_done = bool(_NOT_DONE.search(sentence))
    theirs = not _NOT_THE_RECIPIENTS.search(sentence)
    left = _LEFT_IN.search(sentence)
    if left and not conditional and not not_done:
        return Status.READY_FOR_PICKUP if re.search(_SHOP, left.group(1), _I) else _ARRIVED
    # "Noch nicht abgeholt" is the one "not" that matters for a parcel fetched.
    unfetched = re.search(
        r"\b(nicht|not|wird|will|kann|can)\b[^.]{0,30}\b(abgeholt|collected)", sentence, _I
    )
    if _ARRIVED_ANYWAY.search(sentence) and not conditional and theirs and not unfetched:
        return _ARRIVED
    if _RETURNED.search(sentence) and not conditional:
        return Status.RETURNED
    # "Wird in den Paketshop gebracht" has not happened yet.
    to_come = re.search(r"\bwird\b|\bwill\b", sentence, _I)
    if _AT_SHOP.search(sentence) and not conditional and theirs and not to_come:
        return Status.READY_FOR_PICKUP
    if _PROBLEM.search(sentence) and not re.search(r"kann es zu|may be|might be", sentence, _I):
        return Status.PROBLEM
    if _DELIVERED.search(sentence) and not conditional and not not_done and theirs:
        return Status.DELIVERED
    if _OUT_FOR_DELIVERY.search(sentence):
        return Status.OUT_FOR_DELIVERY
    if _REGISTERED.search(sentence):
        return Status.REGISTERED
    return None


def read(text: str) -> Status:
    """The status a carrier's words stand for; "in transit" where they say nothing else."""
    said = {_one(part) for part in re.split(r"(?<=[.!?;])\s+", text.strip()) if part.strip()}
    for state in _RANK:
        if state in said:
            return Status.DELIVERED if state is _ARRIVED else state  # type: ignore[return-value]
    return Status.IN_TRANSIT
