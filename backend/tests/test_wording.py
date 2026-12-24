"""The shared rules for what a carrier's sentence says (parcelmaster.carriers.wording).

The sentences are plausible wordings, not quotes checked against the carriers.
What they pin down is the principle: a sentence that does not tell of the end
of the way, in the past and without a doubt, must never close a parcel.
"""

import pytest

from parcelmaster.carriers.wording import read
from parcelmaster.status import Status as S

D, R, P, K, O, T, G = (  # noqa: E741
    S.DELIVERED,
    S.RETURNED,
    S.PROBLEM,
    S.READY_FOR_PICKUP,
    S.OUT_FOR_DELIVERY,
    S.IN_TRANSIT,
    S.REGISTERED,
)
FINAL = (D, R)

# (sentence, expected or tuple of acceptable)
COMMON_DE = [
    # --- delivered to the recipient
    ("{P} wurde zugestellt.", D),
    ("{P} wurde erfolgreich zugestellt.", D),
    ("{P} wurde dem Empfänger übergeben.", D),
    ("{P} wurde dem Empfänger persönlich übergeben.", D),
    ("{P} ist zugestellt worden.", D),
    ("{P} wurde heute um 13:49 Uhr zugestellt.", D),
    ("Zugestellt.", D),
    ("Erfolgreich zugestellt.", D),
    ("Zustellung erfolgreich.", D),
    ("{P} wurde an den Empfänger ausgeliefert.", D),
    ("{P} wurde ausgeliefert.", D),
    # --- to a neighbour
    ("{P} wurde bei einem Nachbarn abgegeben.", D),
    ("{P} wurde beim Nachbarn zugestellt.", D),
    ("{P} wurde an einen Nachbarn übergeben.", D),
    ("Zustellung an Nachbar.", D),
    ("Der Empfänger wurde nicht angetroffen. {P} wurde beim Nachbarn abgegeben.", D),
    ("{P} wurde zugestellt. Empfänger nicht angetroffen, Abgabe beim Nachbarn.", D),
    # --- deposit place
    ("{P} wurde am gewünschten Ablageort abgestellt.", D),
    ("{P} wurde wie vereinbart abgestellt.", D),
    ("{P} wurde hinterlegt in: Briefkasten", D),
    ("{P} wurde hinterlegt in: Garage", D),
    ("{P} wurde am Wunschablageort hinterlegt.", D),
    ("{P} wurde in den Briefkasten eingelegt.", D),
    ("Zugestellt per Abstellgenehmigung.", D),
    # --- to the parcel shop: waits there, not delivered
    ("{P} wurde im Paketshop abgegeben.", K),
    ("{P} liegt im Paketshop zur Abholung bereit.", K),
    ("{P} wurde im Paketshop zugestellt.", K),
    ("{P} wurde an den Paketshop übergeben.", (K, T)),
    ("{P} wurde in einen Paketshop zugestellt und kann dort abgeholt werden.", K),
    ("{P} wurde hinterlegt in: Paketshop Musterstraße 5", K),
    ("Zugestellt im Paketshop.", K),
    ("{P} ist abholbereit.", K),
    ("{P} ist im Paketshop angekommen und kann abgeholt werden.", K),
    ("{P} ist im Paketshop und wartet darauf, abgeholt zu werden.", K),
    ("{P} wurde vom Empfänger noch nicht abgeholt.", K),
    ("{P} wurde bisher nicht abgeholt.", (K, P, T)),  # says only what did not happen
    ("{P} liegt im Paketshop bereit. Wird es nicht abgeholt, geht es zurück an den Absender.", K),
    ("{P} liegt zur Abholung bereit. Nach 7 Tagen erfolgt die Rücksendung.", K),
    ("Nach erfolglosem Zustellversuch wurde {p} im Paketshop hinterlegt.", K),
    ("{P} wird in den Paketshop gebracht und liegt dort ab morgen bereit.", (T, O)),
    ("Falls wir Sie nicht antreffen, wird {p} im Paketshop hinterlegt.", (T, O)),
    # --- pickup by the recipient at the shop
    ("{P} wurde vom Empfänger im Paketshop abgeholt.", D),
    ("{P} wurde im Paketshop abgeholt.", (D, T)),
    ("{P} wurde im Paketshop abgegeben und vom Empfänger abgeholt.", D),
    ("Vom Empfänger im Paketshop abgeholt.", D),
    ("{P} wurde vom Empfänger abgeholt.", D),
    ("Abholung durch den Empfänger im Paketshop.", D),
    # --- handed to the carrier / collected at sender: the start
    ("{P} wurde an {C} übergeben.", T),
    ("{P} wurde vom Versender an {C} übergeben.", T),
    ("{P} wurde uns übergeben.", T),
    ("{P} wurde beim Versender abgeholt.", T),
    ("{P} wurde beim Absender abgeholt.", T),
    ("{P} wurde vom Absender abgeholt.", T),
    ("{P} wurde von {C} abgeholt.", T),
    ("{P} wurde vom Fahrer abgeholt.", T),
    ("{P} wurde beim Kunden abgeholt.", T),
    ("{P} wurde beim Auftraggeber abgeholt.", T),
    ("{P} wurde an der Haustür abgeholt.", T),
    ("{P} wurde abgeholt und ist auf dem Weg ins Depot.", T),
    ("{P} wurde vom Versender im Paketshop abgegeben.", T),
    ("{P} wurde vom Fahrer im Paketshop abgeholt.", T),
    ("{P} wurde im Paketshop abgeholt und an {C} übergeben.", T),
    ("{P} wurde dem Zusteller übergeben.", (T, O)),
    ("{P} wurde an den Zusteller übergeben.", (T, O)),
    ("{P} wurde an unseren Zustellpartner übergeben.", T),
    ("{P} wurde an das Zustelldepot übergeben.", T),
    ("{P} wurde dem Zoll übergeben.", (T, P)),
    ("{P} wurde an die Deutsche Post übergeben.", T),
    ("{P} wurde uns noch nicht übergeben.", G),
    ("{P} wurde noch nicht an {C} übergeben.", G),
    ("{P} wurde vom Versender noch nicht übergeben.", G),
    ("{P} wurde noch nicht abgeholt.", (G, K, T)),
    ("Die Abholung beim Versender ist erfolgt.", T),
    # --- failed attempts
    ("{P} konnte nicht zugestellt werden.", P),
    ("Der Empfänger wurde nicht angetroffen.", P),
    ("Zustellversuch erfolglos.", P),
    ("{P} wurde nicht zugestellt.", P),
    ("{P} wurde noch nicht zugestellt.", (P, T)),
    ("{P} wurde nicht erfolgreich zugestellt.", P),
    ("Nicht erfolgreich zugestellt.", P),
    ("Die Zustellung war nicht möglich.", P),
    ("Die Adresse wurde nicht gefunden.", P),
    ("Leider haben wir Sie nicht angetroffen. Wir kommen morgen wieder.", P),
    # --- refused
    ("Die Annahme wurde verweigert.", P),
    ("Der Empfänger hat die Annahme verweigert.", P),
    ("Annahme verweigert.", P),
    # --- returns
    ("{P} geht zurück an den Absender.", R),
    ("{P} wird an den Absender zurückgesandt.", R),
    ("{P} wurde an den Absender zurückgeschickt.", R),
    ("{P} wurde dem Absender zugestellt.", (R, D)),
    ("Rücksendung an den Versender.", R),
    ("Die Annahme wurde verweigert, {p} geht zurück an den Versender.", R),
    ("Die Retoure wurde im Paketshop abgegeben.", T),
    ("Ihre Retoure wurde an {C} übergeben.", T),
    ("Das Retourenpaket ist im Depot angekommen.", T),
    # --- delays
    ("Die Zustellung verzögert sich.", P),
    ("{P} wurde fehlgeleitet und wird neu sortiert.", P),
    ("{P} ist beschädigt.", P),
    ("{P} wurde unbeschädigt zugestellt.", D),
    # --- future tense
    ("{P} wird heute zugestellt.", O),
    ("{P} wird morgen zugestellt.", T),
    ("{P} wird voraussichtlich morgen zugestellt.", T),
    ("{P} wurde sortiert und wird morgen zugestellt.", T),
    ("{P} wurde verladen und wird heute zugestellt.", O),
    ("{P} ist unterwegs und soll morgen zugestellt werden.", T),
    ("{P} ist auf dem Weg und sollte heute zugestellt werden.", (T, O)),
    ("{P} wurde sortiert und soll morgen zugestellt werden.", T),
    ("{P} ist im Depot und muss dort abgeholt werden.", (K, P, T)),
    ("{P} wurde umgeleitet und kann ab morgen im Paketshop abgeholt werden.", (T, K)),
    ("{P} ist im Depot eingetroffen und könnte morgen zugestellt werden.", T),
    ("{P} wurde geladen und wird dem Empfänger heute übergeben.", O),
    ("{P} ist in Zustellung.", O),
    ("{P} wurde in das Zustellfahrzeug geladen.", O),
    ("Der Empfänger wurde benachrichtigt, dass {p} abgeholt werden kann.", (K, T)),
    ("Der Empfänger wurde informiert, wann {p} zugestellt wird.", T),
    (
        "Die Zustellung wurde auf Wunsch des Empfängers verschoben; zugestellt wird am Montag.",
        (T, P),
    ),
    # --- negations
    ("{P} ist noch nicht zugestellt.", (T, P)),
    ("{P} ist nicht abgeholt worden.", (K, P, T)),
    ("{P} wurde vom Empfänger nicht abgeholt.", (K, P, T)),
    ("{P} wurde nicht übergeben.", (P, T, G)),
    # --- plain progress
    ("{P} ist im Paketsortierzentrum.", T),
    ("{P} ist im Zustelldepot eingetroffen.", T),
    ("Die Sendungsdaten wurden elektronisch übermittelt.", G),
    ("{P} wurde sortiert.", T),
]

COMMON_EN = [
    ("The parcel has been delivered.", D),
    ("Your parcel was delivered.", D),
    ("Parcel delivered.", D),
    ("Delivered.", D),
    ("Delivered to recipient.", D),
    ("Successfully delivered.", D),
    ("The parcel has been delivered to a neighbour.", D),
    ("The parcel was delivered to the neighbour.", D),
    ("The parcel has been delivered by our driver.", D),
    ("The parcel has been left at the agreed safe place.", D),
    ("The parcel was deposited in: letterbox", D),
    ("The parcel has been collected by the recipient.", D),
    ("The parcel has been collected by the consignee from the parcel shop.", D),
    ("The parcel has been collected from the parcel shop.", (D, T)),  # by whom is not said
    ("Collected by consignee from Pickup parcelshop.", D),
    ("The parcel has been delivered to the parcel shop.", K),
    ("Delivered to Pickup parcelshop, not yet collected by consignee.", K),
    ("Delivered by driver to Pickup parcelshop.", K),
    ("The parcel is ready for collection.", K),
    ("The parcel has been handed to the parcel shop.", K),
    ("The parcel has been collected by our driver.", T),
    ("The parcel has been collected from the sender.", T),
    ("The parcel has been collected and is on its way to the depot.", T),
    ("The parcel has been handed over to {C}.", T),
    ("Collected from sender.", T),
    ("The parcel has not been delivered.", P),
    ("The parcel has not yet been delivered.", (T, P)),
    ("The parcel could not be delivered.", P),
    ("Unfortunately the parcel was not delivered.", P),
    ("Nobody was at home.", P),
    ("Delivery attempt failed.", P),
    ("The recipient refused the parcel.", P),
    ("Acceptance refused.", P),
    ("The parcel is being returned to the sender.", R),
    ("The parcel was returned to sender.", R),
    (
        "If not collected within 7 days the parcel will be returned to the sender.",
        (K, T),
    ),  # a warning, nothing more
    ("The parcel is delayed.", P),
    ("The parcel will be delivered today.", O),
    ("The parcel will be delivered tomorrow.", T),
    ("The parcel is out for delivery.", O),
    ("The parcel has been sorted and will be delivered tomorrow.", T),
    ("The parcel was delivered undamaged.", D),
    ("Delivery is expected tomorrow.", T),
    ("The parcel is expected to be delivered on Monday.", T),
    ("The recipient has been notified that the parcel can be collected.", (K, T)),
]


DPD_EXTRA = [
    ("Paket zugestellt", D),
    ("Paket abgeholt", (D, T)),
    ("Paket an DPD übergeben", T),
    ("Paketinfo an DPD übergeben", (G, T)),
    ("Die Paketinfo wurde an uns übergeben.", (G, T)),
    ("Bei Pickup Paketshop abgegeben, vom Empfänger noch nicht abgeholt.", K),
    ("Bei Pickup Paketshop abgegeben, vom Empfänger abgeholt.", D),
    ("Paket vom Empfänger im Pickup Paketshop abgeholt.", D),
    ("Schade, ich habe Sie verpasst! Ich komme noch mal.", P),
    ("Schade, ich habe Sie heute verpasst! Ich habe Ihr Paket im Pickup Paketshop abgegeben.", K),
    ("Das Paket ist in Zustellung und wird heute zwischen 14:08 und 14:38 Uhr zugestellt.", O),
    (
        "Das Paket ist in Zustellung. Aufgrund des hohen Paketaufkommens kann es zu Verzögerungen kommen.",  # noqa: E501
        O,
    ),
    (
        "Das Paket ist in Zustellung. Sollten wir Sie nicht antreffen, hinterlegen wir es im Pickup Paketshop.",  # noqa: E501
        O,
    ),
    ("Ich bin gleich bei Ihnen! Ihr Paket wird Ihnen in wenigen Minuten übergeben.", O),
    ("Paket im Zustelldepot.", T),
    ("Paket unterwegs", T),
]


def cases():
    for noun_de, noun_en, carrier in (
        ("Das Paket", "parcel", "DPD"),
        ("Die Sendung", "shipment", "Hermes"),
    ):
        for sentence, wanted in [*COMMON_DE, *COMMON_EN]:
            text = sentence.format(
                P=noun_de, p=noun_de[0].lower() + noun_de[1:], C=carrier, E=noun_en
            )
            yield text, wanted if isinstance(wanted, tuple) else (wanted,)
    for sentence, wanted in DPD_EXTRA:
        yield sentence, wanted if isinstance(wanted, tuple) else (wanted,)


@pytest.mark.parametrize(("text", "wanted"), sorted(set(cases()), key=str))
def test_a_sentence_is_read_as_a_person_would(text, wanted):
    got = read(text)
    if not any(state in FINAL for state in wanted):
        assert got not in FINAL, "a parcel must not be closed by this sentence"
    assert got in wanted
