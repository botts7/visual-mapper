/**
 * Risky Tap Module
 * Visual Mapper
 *
 * Guesses from its label whether a recorded tap has a real effect, such as
 * starting a car's climate control. German and English only.
 *
 * This is advice, not protection. A tap that is not flagged can still have an
 * effect, for example a "Locked" button that unlocks. No DOM access in here.
 */

// A longer piece of text is a sentence or a card, not the name of a button
const MAX_WORDS = 8;

const words = (list) => new Set(list.trim().split(/\s+/));

// Flagged wherever they stand. Whole words only, so "Startseite", "Status" or
// "Ladestand" never match. Umlauts are written ae, oe, ue and ss here.
const ACTION_WORDS = words(`
    starten starte stoppen stoppe stopp beenden beende
    verriegeln entriegeln absperren aufsperren zusperren sperren entsperren
    abschliessen aufschliessen
    senden sende absenden versenden abschicken schicken
    bezahlen kaufen bestellen ueberweisen abonnieren kuendigen
    loeschen loesche entfernen zuruecksetzen deinstallieren
    aktivieren aktiviere deaktivieren deaktiviere
    einschalten ausschalten anschalten abschalten neustarten abmelden
    hupen anrufen aufladen entladen sofortladen ausloesen freigeben bestaetigen
    vorheizen klimatisieren vorklimatisieren
    unlock send buy purchase delete remove erase reset uninstall
    activate deactivate enable disable submit confirm unsubscribe
    honk reboot restart logout precondition preheat defrost
`);

// Also used in names of screens and values, so the words around them count
const AMBIGUOUS_WORDS = words('start stop lock pay call transfer zahlen');

const NAME_AFTER = words(`
    status state time times date page screen history level info information
    details settings log location address point position name list und and
    zeit datum seite uhrzeit verlauf einstellungen ort punkt
`);
const NAME_BEFORE = words(`
    next last previous first missed bus the to auto autoplay
    apple google samsung amazon child
    naechster naechste letzter letzte erster erste zum vom am beim
`);

// Only together with one of these. "Schliessen" alone just closes a dialog,
// "Neu laden" reloads a page and "Charge level" is a value.
const GERMAN_PAIRS = [
    [words('oeffnen oeffne schliessen schliesse'), words(`
        fenster tuer tueren kofferraum heckklappe motorhaube frunk schiebedach
        dach garage garagentor tor ladeklappe ladeanschluss tankklappe
    `)],
    [words('laden lade'), words('jetzt sofort auto fahrzeug wagen batterie akku')],
    [words('buchen reservieren'), words('jetzt verbindlich kostenpflichtig')],
    [words('abbrechen'), words(`
        ladevorgang laden klimatisierung bestellung buchung reservierung abo
    `)],
];
// The verb comes first: "Open door" is an action, "Door open" is a state
const ENGLISH_PAIRS = [
    [words('open close'), words(`
        window windows door doors trunk boot tailgate liftgate hood bonnet frunk
        garage sunroof roof gate flap
    `)],
    [words('charge'), words('now car vehicle battery ev immediately')],
    [words('turn switch power'), words('on off')],
    [words('shut log sign'), words('down off out')],
    [words('place book order'), words('order now')],
    [words('flash blink'), words('light lights headlights')],
    [words('cancel'), words(`
        charging charge climate order booking reservation subscription
    `)],
];

// Risky only if there is nothing else in the label
const ALONE = words('charge laden');

const UMLAUTS = { 'ä': 'ae', 'ö': 'oe', 'ü': 'ue', 'ß': 'ss' };

function labelsOf(element) {
    const get = (key) => element?.[key] || element?.[key.replace('_', '-')] || '';
    return [get('text'), get('content_desc')].map(String);
}

/** The word that makes this piece of a label look risky, or null. */
function riskyWord(segment) {
    // NFC: the umlaut can also arrive as a letter plus a separate accent
    const shown = segment.normalize('NFC').match(/[\p{L}\p{N}]+/gu) || [];
    const tokens = shown.map(w => w.toLowerCase().replace(/[äöüß]/g, c => UMLAUTS[c]));
    if (tokens.length > MAX_WORDS) return null;
    // "Door lock status" is a value, whatever comes before
    const isName = NAME_AFTER.has(tokens[tokens.length - 1]);

    for (let i = 0; i < tokens.length; i++) {
        const word = tokens[i];
        if (ACTION_WORDS.has(word)) return shown[i];
        if (AMBIGUOUS_WORDS.has(word)
            && !NAME_AFTER.has(tokens[i + 1]) && !NAME_BEFORE.has(tokens[i - 1])) {
            return shown[i];
        }
        if (ALONE.has(word) && tokens.length === 1) return shown[i];
        const paired = GERMAN_PAIRS.some(([verbs, partners]) => verbs.has(word)
                && tokens.some((other, j) => j !== i && partners.has(other)))
            || ENGLISH_PAIRS.some(([verbs, partners]) => verbs.has(word)
                && tokens.slice(i + 1).some(other => partners.has(other)));
        if (paired && !isName) return shown[i];
    }
    return null;
}

/**
 * Classify a flow step.
 * @returns {{level: 'risky'|'unlabeled'|'unflagged', reason: string}|null}
 *          null if the step is not a tap
 */
export function classifyTap(step) {
    if (step?.step_type !== 'tap') return null;
    if (!step.element) {
        return { level: 'unlabeled', reason: 'No element was recorded for this tap, only a position.' };
    }
    const labels = labelsOf(step.element);
    for (const label of labels) {
        for (const segment of label.split(/[\n\r.,;:!?|•·()]+/)) {
            const word = riskyWord(segment);
            if (word) {
                return { level: 'risky', reason: `"${word}" in the label suggests a real effect.` };
            }
        }
    }
    // An icon font or a lone "+" is not readable
    if (!labels.some(label => /[\p{L}\p{N}]/u.test(label))) {
        return { level: 'unlabeled', reason: 'This tap has no readable label, so its effect is unknown.' };
    }
    return { level: 'unflagged', reason: '' };
}

const MATCH_KEYS = ['text', 'class', 'resource_id'];
const specValue = (spec, key) => spec?.[key] || spec?.[key.replace('_', '-')] || null;

/**
 * How many elements of a screen a strict tap on this element would match.
 * Same rules as find_unique() in backend/utils/element_matcher.py.
 */
export function countMatches(elements, spec) {
    const description = specValue(spec, 'content_desc');
    return (elements || []).filter(e =>
        (!description || (e.content_desc || '').trim() === description.trim())
        && MATCH_KEYS.every(key => !specValue(spec, key) || e[key] === specValue(spec, key))
    ).length;
}

/**
 * Whether a strict tap can work for this step.
 * element.matches_on_screen is set while recording. Older steps do not have it.
 * @returns {{possible: boolean, note: string}}
 */
export function strictTapOption(step) {
    const spec = step?.element;
    const named = ['content_desc', 'content_desc_pattern', 'text', 'resource_id']
        .some(key => specValue(spec, key));
    if (!named) {
        return { possible: false, note: 'A strict tap is not possible: the element has no text, description or ID.' };
    }
    const matches = spec.matches_on_screen;
    if (matches > 1) {
        return { possible: false, note: `A strict tap is not possible: ${matches} elements on the recorded screen look the same.` };
    }
    const notes = [];
    if (!matches) notes.push('Not checked: whether another element on the screen looks the same.');
    if (labelsOf(spec).some(label => /\p{N}/u.test(label))) {
        notes.push('The label contains a number. If the number changes, a strict tap will not find it.');
    }
    return { possible: true, note: notes.join(' ') };
}

export default { classifyTap, countMatches, strictTapOption };
