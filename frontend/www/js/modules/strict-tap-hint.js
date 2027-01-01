/**
 * Strict Tap Hint Module
 * Visual Mapper
 *
 * Shows why a tap step may need to be strict (issue #27) and a button for it.
 * Used by the step list and the review of the flow wizard and by the editor on
 * the flows page. Only a click on the button changes a step.
 */

import { classifyTap, strictTapOption } from './risky-tap.js?v=0.4.15-beta.4';

function escapeHtml(text) {
    return String(text).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
}

/** HTML for one step, empty if it is not a tap. */
export function strictTapHintHtml(step) {
    const tap = classifyTap(step);
    if (!tap) return '';

    let level = tap.level;
    let text;
    let button = '';
    if (step.strict) {
        level = 'strict';
        text = 'Strict tap: presses exactly this element, or stops the flow.';
        // A learned step that must open a certain screen is only valid as strict
        if (!step.target_screen_id) button = 'Turn off strict';
    } else {
        const option = strictTapOption(step);
        if (option.possible) button = 'Make strict';
        if (tap.level === 'unflagged') {
            if (!option.possible) return '';
            text = `No risky word found in the label. ${option.note}`;
        } else {
            text = `${tap.reason} ${option.note}`;
        }
    }
    return `
        <div class="strict-tap-hint ${level}">
            <span>${escapeHtml(text.trim())}</span>
            ${button ? `<button type="button" class="strict-tap-toggle">${button}</button>` : ''}
        </div>
    `;
}

/** One line for below a list of steps, so nobody reads "no hint" as "safe". */
export function strictTapNoteHtml(steps) {
    if (!(steps || []).some(step => step.step_type === 'tap')) return '';
    return `
        <p class="strict-tap-note">
            Tap hints are guesses from German and English labels. A tap without a
            hint can still have a real effect. A strict tap presses exactly its
            element, or stops the flow.
        </p>
    `;
}

/**
 * Make the buttons inside a container work.
 * @param {HTMLElement} container
 * @param {string} indexAttribute - Attribute of the step's element with its index
 * @param {function(number): Object} getStep - The step that will be saved
 */
export function bindStrictTapHints(container, indexAttribute, getStep) {
    container?.querySelectorAll('.strict-tap-toggle').forEach(button => {
        button.onclick = () => {
            const item = button.closest(`[${indexAttribute}]`);
            const step = getStep(parseInt(item?.getAttribute(indexAttribute)));
            if (!step) return;
            // false, not deleted: it must replace the value of an existing flow
            step.strict = !step.strict;
            button.closest('.strict-tap-hint').outerHTML = strictTapHintHtml(step);
            bindStrictTapHints(item, indexAttribute, getStep);
            item.querySelector('.strict-tap-toggle')?.focus();
        };
    });
}

export default { strictTapHintHtml, strictTapNoteHtml, bindStrictTapHints };
