"""Check every lot of an auction for catalogue mistakes with Gemini.

Lots go in batches of BATCH_SIZE, one stateless request each and one at a
time, to stay within per-minute rate limits and keep the cost of a large
auction to a handful of requests. Only the text details research already
sends are included (no photos, owner or book #), without Google Search. The
check reports problems; it never changes a lot.
"""

import hashlib
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime

from google import genai

from simple_auction.constants import RESEARCH_MODEL
from simple_auction.models import Lot
from simple_auction.services.research import (
    ResearchFailedError,
    StreamedResponse,
    describe_lot,
    make_client,
)
from simple_auction.services.title_layout import CA_LEGALITY, GUN_TYPES, CustomField

BATCH_SIZE = 20

# The house listing standards, taken from how the app builds listings: the
# title layout (title_layout.DEFAULT_FIELDS), the generated "Label: value"
# description lines, the readiness fields (dossier.issues), the Type choices
# and the spelling dictionary (British and American spellings both accepted).
# Legality concerns (11-12) are flags for staff to verify, never rulings:
# they use the field "Legality" so they have no field value to apply.
CHECK_PROMPT = """\
You check catalogue entries for staff at a firearms auction house against \
the house listing standards below. Each lot's details are in a <lot> tag; a \
lot tagged kind="shotgun" is a shotgun, and the ca_legality attribute is the \
lot's CA legality setting (Legal for CA, Not CA legal or not set). Report \
only clear deviations a cataloguer should fix, based on the details given \
and well-established facts. When unsure, report nothing.

House standards:
1. Required: every lot needs a Title, Condition, Make and Model. Report each \
one that is missing.
2. Consistency: the Title and the "Make:", "Model:", "Caliber:", "Type:" and \
"Barrel length:" lines at the top of the Description must match the fields \
of the same name, and the serial after "SN:" in the Title must match Serial \
number. The Description must not name a different make, model, caliber, \
gauge or type, and a "Condition: <name>." sentence must name the lot's \
Condition. Report Description wording that clearly contradicts the Condition \
(e.g. heavy rust or pitting on an Excellent lot).
3. Wrong or contradictory data: report a detail that is factually wrong for \
the item or that another detail contradicts, e.g. a Model the Make never \
made, a Model listed under another maker's name, an action, capacity or \
feature the model never had, two different barrel lengths or capacities in \
the Description, or C&R eligible on a lot whose Year is less than 50 years \
before the current year (unless the model is on the ATF curio and relic \
list). Report it on the field that is wrong; when you can't tell which of \
two contradicting details is wrong, report it on Description.
4. Type is Rifle, Shotgun or Handgun when one of these applies. Report a Type \
that contradicts the caliber or model (e.g. a 12 GA Rifle).
5. Caliber or gauge is written as marked (e.g. 7.62x39, .30-06, 9mm, \
.357 Magnum, 12 GA). Report with field Caliber: a malformed caliber (e.g. a \
missing or misplaced decimal point or hyphen such as .3006, a number that \
isn't a caliber, a gauge written as a caliber or the reverse); a caliber or \
gauge that doesn't exist; one the make and model were never chambered in; a \
gauge on a Rifle or Handgun, or a rifle or pistol caliber on a Shotgun \
(combination guns, rifled slug barrels and .45 Colt/.410 revolvers are \
real); and a Caliber that differs from the caliber or gauge named in the \
Title or Description.
6. Barrel length includes its units (e.g. 26 inches or 26"). Report a \
missing unit or a length impossible for the type or model.
7. Year of manufacture must be plausible: not after the current year and \
not before the model was introduced.
8. Spelling: report misspelt words in the Title and Description. Accept \
British and American spellings (calibre/caliber, chequered/checkered) and \
firearms terms (blued, parkerized, forend, boxlock). Never report maker \
names, model codes, serial numbers or markings as typos.
9. The Description must be readable and about this item: report garbled or \
cut-off text, or text about a different item.
10. Shotguns: the Description must say whether the chokes are removable \
(screw-in or interchangeable, e.g. Rem Choke, Invector) or fixed. A fixed \
choke must be named, for each barrel of a double gun: Cylinder, Skeet, \
Improved Cylinder, Light Modified, Modified, Improved Modified, Full or \
Extra Full (abbreviations such as Cyl, IC, Mod, IM and F are fine). Report, \
with field Description, a shotgun whose Description doesn't mention the \
choke, names a choke without saying fixed or removable, says fixed without \
naming the choke, or contradicts itself. A fully rifled slug barrel meets \
the rule when the Description says it is rifled. Apply this rule to untagged \
lots only when the details clearly show a shotgun (a gauge, or described as \
a shotgun), never to handguns. Never guess which choke a gun has: suggest \
wording with a placeholder, e.g. "Choke: Fixed, [choke name]" or "Chokes: \
Removable (screw-in)".
11. California: for a lot marked Legal for CA, or not set, report a possible \
concern when its details show one of these (never for a lot marked Not CA \
legal, which is already flagged):
a. Handgun roster: a Handgun whose make and model you know is not on the \
California Roster of Handguns Certified for Sale (note that curio and relic \
handguns and some transfers are exempt).
b. Assault weapon: a semi-automatic centerfire rifle or pistol, or a \
semi-automatic shotgun, with a detachable magazine and a feature the details \
name, such as a pistol grip, thumbhole stock, folding or telescoping stock, \
forward grip, flash suppressor, grenade or flare launcher, barrel shroud or \
threaded barrel; a fixed-magazine rifle holding more than 10 rounds; a rifle \
under 30 inches overall; a revolving-cylinder shotgun; or a model California \
lists by name (e.g. AK and AR-15 series by name, Uzi, Steyr AUG), unless the \
details say it is featureless, fixed-magazine or otherwise CA compliant.
c. Magazines: a magazine or capacity of more than 10 rounds (e.g. "30-round \
magazine", "2 x 17rd mags", "15+1"), unless it is described as blocked or \
limited to 10.
d. Other CA-restricted items: a .50 BMG rifle; a firearm with no serial \
number or described as unserialized, home-built or an 80% receiver; a \
cane, wallet, belt-buckle or undetectable gun; a bump stock, burst or binary \
trigger or other multiburst trigger activator; a large-capacity magazine kit.
12. Federal (NFA) items, whatever the CA setting: report an item that the \
details show is a suppressor or silencer; a short-barreled rifle (a Rifle \
with a Barrel length under 16 inches, or under 26 inches overall); a \
short-barreled shotgun (a Shotgun with a Barrel length under 18 inches, or \
under 26 inches overall); a machine gun, select-fire or full-auto firearm, \
or an auto sear or conversion part; a destructive device (e.g. a bore over \
half an inch that isn't a sporting shotgun, grenades); or an "any other \
weapon" such as a pen or cane gun or a smooth-bore pistol. Also report a \
serial number described as altered, ground off or obliterated. Don't report \
an item whose details say it is NFA registered, transferable, an antique or \
removed from the NFA as a collector's item.
For 11 and 12 use field Legality, give the concern in one sentence that \
names the detail raising it and says it is possible, not certain, and \
suggest a short note for staff to verify, e.g. "Verify CA roster status \
before marking Legal for CA" or "Confirm NFA registration and transfer \
requirements". Never give a legal ruling, never judge other states' laws, \
and never infer a feature, capacity or length the details don't state.

Do not report: the word order or layout of the Title (set in Settings); \
capitalisation of names; a Title ending in LEGAL FOR CA, NOT LEGAL FOR CA or \
C&R (they come from the CA legality and C&R eligible fields); photos, \
research or approvals; optional details that are simply absent unless a \
standard above requires them; style preferences; anything you are unsure \
of; prices or valuations.

For each problem give the field (Title, Description, Make, Model, Caliber, \
Type, Serial number, Year, Barrel length, Condition, Legality, or a custom \
field's label), the problem in one sentence, and a suggestion. For Make, \
Model, Caliber, Type, Serial number, Year, Barrel length and custom fields \
the suggestion is the field's complete corrected value exactly as it should \
be entered (staff can apply it as is), or an empty string when the details \
don't show the right value; never an invented value or advice. For Title \
and Description, suggest the corrected wording; for Legality, the note. \
Return every lot you were given, with an empty issues list when it has no \
problems."""

# "12 GA", "20 gauge", "12 bore", ".410 GA": a gauge, so a shotgun barrel.
_GAUGE = re.compile(r"\b(?:\d{1,2}|410)\s*(?:ga|gauge|bore)\b", re.IGNORECASE)
_OTHER_TYPES = {t.casefold() for t in GUN_TYPES} - {"shotgun"}


def is_shotgun(lot: Lot) -> bool:
    """Whether the shotgun standards apply, from the Type and Caliber fields.

    A Type naming a shotgun (including typed ones such as "Pump Shotgun")
    decides; an explicit Rifle or Handgun never is one; otherwise a gauge in
    Caliber marks a shotgun. Gemini may still recognise untagged shotguns."""
    kind = lot.gun_type.casefold()
    if "shotgun" in kind:
        return True
    if kind.strip() in _OTHER_TYPES:
        return False
    return _GAUGE.search(lot.caliber) is not None


MAX_TEXT = 300  # characters kept from each answer field


@dataclass(frozen=True)
class Issue:
    field: str
    problem: str
    suggestion: str = ""


def check_schema() -> dict:
    issue = {
        "type": "object",
        "properties": {
            "field": {"type": "string", "description": "e.g. Title or Caliber."},
            "problem": {"type": "string"},
            "suggestion": {"type": "string"},
        },
        "required": ["field", "problem", "suggestion"],
    }
    lot = {
        "type": "object",
        "properties": {
            "lot_number": {"type": "integer"},
            "issues": {"type": "array", "items": issue},
        },
        "required": ["lot_number", "issues"],
    }
    return {
        "type": "object",
        "properties": {"lots": {"type": "array", "items": lot}},
        "required": ["lots"],
    }


def lot_text(lot: Lot, custom_fields: list[CustomField] = ()) -> str:
    """A lot as sent for checking: its research details in a tagged block."""
    kind = ' kind="shotgun"' if is_shotgun(lot) else ""
    ca = lot.ca_legality if lot.ca_legality in CA_LEGALITY[1:] else "not set"
    return f'<lot{kind} ca_legality="{ca}">\n{describe_lot(lot, custom_fields)}\n</lot>'


def fingerprint(lot: Lot, custom_fields: list[CustomField] = ()) -> str:
    """Identifies what Gemini judged, to tell when findings are out of date."""
    return hashlib.sha256(lot_text(lot, custom_fields).encode()).hexdigest()


def batch_input(lots: list[Lot], custom_fields: list[CustomField] = ()) -> str:
    year = datetime.now().astimezone().year  # for the Year and C&R standards
    parts = [f"The current year is {year}. Check these {len(lots)} lots."]
    parts.extend(lot_text(lot, custom_fields) for lot in lots)
    return "\n\n".join(parts)


def _clean(value) -> str:
    return " ".join(value.split())[:MAX_TEXT] if isinstance(value, str) else ""


def parse_findings(text: str, lot_numbers: set[int]) -> dict[int, list[Issue]]:
    """{lot number: issues} for each requested lot Gemini answered for.

    Lots it left out are missing from the result; unknown lots and issues
    without a problem are dropped."""
    try:
        data = json.loads(text)
    except ValueError as e:
        raise ResearchFailedError("the check answer wasn't valid JSON") from e
    lots = data.get("lots") if isinstance(data, dict) else None
    if not isinstance(lots, list):
        raise ResearchFailedError("the check answer had no list of lots")
    found: dict[int, list[Issue]] = {}
    for entry in lots:
        if not isinstance(entry, dict):
            continue
        number = entry.get("lot_number")
        if type(number) is not int or number not in lot_numbers:
            continue
        issues = found.setdefault(number, [])
        raw = entry.get("issues")
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict) or not (
                problem := _clean(item.get("problem"))
            ):
                continue
            issue = Issue(
                _clean(item.get("field")) or "Lot",
                problem,
                _clean(item.get("suggestion")),
            )
            if issue not in issues:
                issues.append(issue)
    return found


async def _check_batch(
    client: genai.Client, lots: list[Lot], custom_fields: list[CustomField]
) -> dict[int, list[Issue]]:
    request = {
        "model": RESEARCH_MODEL,
        "input": batch_input(lots, custom_fields),
        "system_instruction": CHECK_PROMPT,
        "stream": True,
        "store": False,
        "response_format": {
            "type": "text",
            "mime_type": "application/json",
            "schema": check_schema(),
        },
    }
    stream = await client.aio.interactions.create(**request)
    response = StreamedResponse()
    answer = []
    try:
        async for raw in stream:
            event = response.consume(raw)
            if event is not None and event.kind == "text":
                answer.append(event.text)
    finally:
        await stream.close()
    if response.status != "completed":
        return {}  # refused or cut short: these lots are tried once more
    return parse_findings("".join(answer), {lot.lot_number for lot in lots})


async def check_lots_async(
    lots: list[Lot],
    custom_fields: list[CustomField] = (),
    *,
    client: genai.Client | None = None,
    batch_size: int = BATCH_SIZE,
) -> AsyncIterator[dict[int, list[Issue]]]:
    """Yield {lot number: issues} after each batch, in lot order.

    A lot Gemini leaves out of its answer is sent once more in a later batch;
    a lot it leaves out twice is never yielded, so callers can report it as
    not checked. API errors propagate, ending the check."""
    pending = sorted(lots, key=lambda lot: lot.lot_number)
    retried: set[int] = set()
    owned = client is None
    client = client or make_client()
    try:
        while pending:
            batch, pending = pending[:batch_size], pending[batch_size:]
            found = await _check_batch(client, batch, list(custom_fields))
            again = [
                lot
                for lot in batch
                if lot.lot_number not in found and lot.lot_number not in retried
            ]
            retried.update(lot.lot_number for lot in again)
            pending.extend(again)
            yield found
    finally:
        if owned:
            try:
                await client.aio.aclose()
            finally:
                client.close()
