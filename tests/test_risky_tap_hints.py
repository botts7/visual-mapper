"""
Hints on risky taps (frontend/www/js/modules/risky-tap.js), run with node.

The hints are only useful if ordinary labels are left alone, so most of the
cases here are labels that must not be flagged.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from core.flows.flow_models import FlowStep
from utils import element_matcher

MODULES = Path(__file__).resolve().parents[1] / "frontend" / "www" / "js" / "modules"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(not NODE, reason="node is not installed")

RISKY = """
Klimatisierung starten|Klimatisierung stoppen|Klimaanlage einschalten
KLIMATISIERUNG STARTEN|Klimatisierung starten, Taste|Jetzt starten|Start|Stop
Stopp|Ladevorgang starten|Ladevorgang beenden|Laden beenden|Laden abbrechen
Laden|Jetzt laden|Sofortladen|Fahrzeug laden|Guthaben aufladen|Vorklimatisieren
Verriegeln|Entriegeln|Fahrzeug verriegeln|T\u00fcren entriegeln|Abschlie\u00dfen
Fenster schlie\u00dfen|Fenster \u00f6ffnen|Kofferraum \u00f6ffnen|FENSTER \u00d6FFNEN
Kofferraum o\u0308ffnen|Hupen|Senden|Nachricht senden|Bezahlen|Jetzt bezahlen
Kostenpflichtig bestellen|L\u00f6schen|Eintrag l\u00f6schen|Zur\u00fccksetzen|Abmelden
Start climate|Stop charging|Start charging|Charge now|Charge|Lock|Unlock
Lock doors|Unlock car|Open trunk|Close windows|Turn on|Turn off climate|Send
Pay|Pay now|Buy now|Place order|Delete|Delete account|Delete history|Remove
Reset|Factory reset|Submit|Confirm|Cancel booking|Honk|Remote start|Log out
Klimatisierung\\n21 \u00b0C\\nStarten|Preconditioning. Start
"""

ORDINARY = """
Startseite|Status|Ladestand|Start page|Start screen|Start time|Startzeit
Getting started|Started|Starting price|Startet um 8:00|Last start|Letzter Start
Next stop|Stoppuhr|Stopwatch|Stop time|Stopped|Gestartet|Zum Start|Back to start
Ladeleistung|Ladezeit|Ladestation|Ladestationen|Ladekarte|Ladehistorie|Geladen
Wird geladen|Neu laden|Mehr laden|Seite neu laden|Ladevorgang|Ladevorg\u00e4nge
Charging|Charge level|State of charge|Charge history|Charging stations|Charger
Charge port|Charge limit|Not charging|Charging status|Discharge
Verriegelt|Entriegelt|Locked|Unlocked|Lock status|Door lock status|Lock screen
Blocked|Door open|Windows closed|Fenster|T\u00fcren|T\u00fcr offen|Klimatisierung|Climate
Klimaanlage|Climate control|Heizung|Reichweite|Range|Kilometerstand|Odometer
Schlie\u00dfen|Close|\u00d6ffnen|Open|Offen|Abbrechen|Cancel|Zur\u00fcck|Back|OK|Weiter
Next|Home|Men\u00fc|Menu|Einstellungen|Settings|Profil|Fahrzeug|Mein Fahrzeug|Karte
Map|Navigation|Aktualisieren|Refresh|Details|Verlauf|History|Suche|Search
Sender|Sendung verfolgen|Zahlung|Zahlungsarten|Payment methods|Google Pay
Apple Pay|Zahlen und Fakten|My orders|Bestellungen|Order history|Sort order
Missed calls|Call history|Bookings|Buchungen|Notebook|Standort|Location
Reifendruck|Tyre pressure|21.5|21,5 \u00b0C|85 %|12:30|Heute|Today|Statistik
On|Off|An|Aus|Aktiv|Activity|Aktivit\u00e4ten|Deaktiviert|Enabled|Service
Read how to start your car from the app in our new guide
"""


def _cases(block):
    return [c.replace("\\n", "\n") for l in block.split("\n") for c in l.split("|") if c]


def _js(expression, data):
    """Evaluate an expression on `data` with everything from both modules."""
    script = (
        f"import * as r from {json.dumps((MODULES / 'risky-tap.js').as_uri())};"
        f"import * as h from {json.dumps((MODULES / 'strict-tap-hint.js').as_uri())};"
        "let text = ''; for await (const c of process.stdin) text += c;"
        "const data = JSON.parse(text);"
        f"console.log(JSON.stringify({expression}));"
    )
    run = subprocess.run(
        [NODE, "--input-type=module", "-e", script],
        input=json.dumps(data),
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def _tap(**element):
    return {"step_type": "tap", "x": 1, "y": 2, "element": element}


def _levels(steps):
    return _js("data.map(s => r.classifyTap(s)?.level ?? null)", steps)


@pytest.mark.parametrize("key", ["text", "content_desc", "content-desc"])
def test_labels(key):
    for block, expected in ((RISKY, "risky"), (ORDINARY, "unflagged")):
        cases = _cases(block)
        levels = _levels([_tap(**{key: c}) for c in cases])
        assert [c for c, l in zip(cases, levels) if l != expected] == []


def test_no_readable_label():
    steps = [
        _tap(resource_id="app:id/button"),
        _tap(text="", content_desc="  "),
        _tap(text="+"),
        _tap(text="\ue5d2"),  # icon font
        {"step_type": "tap", "x": 1, "y": 2},
        {"step_type": "swipe"},
    ]
    assert _levels(steps) == ["unlabeled"] * 5 + [None]


def test_the_risky_one_of_two_labels_counts():
    step = _tap(text="Klima", content_desc="Klimatisierung starten")
    result = _js("r.classifyTap(data)", step)
    assert result["level"] == "risky" and "starten" in result["reason"]


def test_count_matches_agrees_with_the_backend():
    screen = [
        {"text": "Start", "content_desc": "", "resource_id": "a", "class": "B"},
        {"text": "Start", "content_desc": "", "resource_id": "b", "class": "B"},
        {"text": "", "content_desc": " Lock ", "resource_id": "", "class": "V"},
        {"text": "", "content_desc": "Unlock", "resource_id": "", "class": "V"},
        {"text": "", "resource_id": "", "class": "V"},
    ]
    specs = [
        {"text": "Start"},
        {"text": "Start", "resource_id": "b"},
        {"text": "Start", "resource_id": "c"},
        {"content_desc": "Lock", "class": "V", "text": None},
        {"content_desc": "lock"},
        {"resource_id": "a", "class": "V"},
    ]
    counts = _js("data[1].map(s => r.countMatches(data[0], s))", [screen, specs])
    assert counts == [2, 1, 0, 1, 0, 0]
    for count, spec in zip(counts, specs):
        found, _ = element_matcher.find_unique(screen, spec)
        assert (found is not None) == (count == 1)


def test_strict_is_only_offered_when_the_backend_would_accept_it():
    steps = [
        _tap(text="Start", matches_on_screen=1),
        _tap(text="Start"),
        _tap(resource_id="app:id/start", matches_on_screen=1),
        _tap(text="Start", matches_on_screen=2),
        _tap(**{"class": "android.widget.ImageView"}),
        {"step_type": "tap", "x": 1, "y": 2},
    ]
    html = _js("data.map(h.strictTapHintHtml)", steps)
    assert ["Make strict" in h for h in html] == [True] * 3 + [False] * 3
    assert "Not checked" not in html[0] and "Not checked" in html[1]
    assert "2 elements" in html[3]
    for step, h in zip(steps, html):
        if "Make strict" in h:
            assert FlowStep(**step, strict=True).strict
    for step in steps[4:]:
        with pytest.raises(ValueError):
            FlowStep(**step, strict=True)


def test_hint_escapes_the_label_and_hides_turn_off_where_strict_is_required():
    steps = [
        _tap(text="Start<img src=x>"),
        {**_tap(text="Start"), "strict": True},
        {**_tap(text="Start"), "strict": True, "target_screen_id": "abc"},
        {"step_type": "wait"},
    ]
    html = _js("data.map(h.strictTapHintHtml)", steps)
    assert "<img" not in html[0]
    assert "Turn off strict" in html[1]
    assert "Strict tap" in html[2] and "button" not in html[2]
    assert html[3] == ""


def test_an_unflagged_tap_is_never_called_safe():
    note = _js("[h.strictTapNoteHtml(data), h.strictTapNoteHtml([])]", [_tap(text="A")])
    assert "can still have a real effect" in " ".join(note[0].split())
    assert note[1] == ""
