"""Finding and reading LinkedIn's Easy Apply form.

LinkedIn pages can hold several dialogs at once (the search panel is one), and the form itself
may be a native <dialog> or sit in a shadow root. So the form is recognised by what it contains,
its Next / Review / Submit button, and then tagged, so every later lookup stays inside it.
"""
import re

FORM_SEL = "[data-hh-form='1']"
OVERLAY_SEL = "[data-hh-overlay='1']"

_COMMON_JS = r"""
const DIALOGS = 'dialog[open], [role="dialog"], [role="alertdialog"], [aria-modal="true"], [aria-labelledby="dialog-header"], .artdeco-modal, .jobs-easy-apply-modal';
const FIELDS = 'input:not([type="hidden"]), select, textarea, [role="combobox"], [role="radio"]';
const deep = (root, sel) => {
    const out = [];
    const walk = node => {
        for (const el of node.querySelectorAll('*')) {
            if (el.matches(sel)) out.push(el);
            if (el.shadowRoot) walk(el.shadowRoot);
        }
    };
    if (root.shadowRoot) walk(root.shadowRoot);
    walk(root);
    return out;
};
const up = el => el.parentElement || (el.getRootNode() instanceof ShadowRoot ? el.getRootNode().host : null);
const holds = (outer, el) => { for (let n = el; n; n = up(n)) if (n === outer) return true; return false; };
const shown = el => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2 || getComputedStyle(el).visibility === 'hidden') return false;
    for (let n = el; n; n = up(n)) if (n.hasAttribute('inert')) return false;
    return true;
};
const words = el => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
const NAV = /^(next|review|submit application|continue to next step|review your application|save and continue)$/i;
const isNav = b => NAV.test(words(b)) || NAV.test((b.getAttribute('aria-label') || '').trim());
const isSearch = i => /^SearchResults/i.test(i.getAttribute('componentkey') || '')
    || i.type === 'search' || /^search( linkedin)?$/i.test((i.placeholder || '').trim());
"""

# Tags the form (and any other dialog lying over it). Returns what was found, or null.
MARK_FORM_JS = "() => {" + _COMMON_JS + r"""
    deep(document, '[data-hh-form], [data-hh-overlay]').forEach(el => {
        el.removeAttribute('data-hh-form'); el.removeAttribute('data-hh-overlay');
    });
    const navs = deep(document, 'button, [role="button"]').filter(b => shown(b) && isNav(b));
    const dialogs = deep(document, DIALOGS).filter(shown).map(el => ({
        el,
        nav: navs.some(b => holds(el, b)),
        modal: el.tagName === 'DIALOG' && el.matches(':modal'),
    })).filter(d => d.nav || !deep(d.el, 'input').some(isSearch));

    let best = null;
    for (const d of dialogs) {
        d.score = (d.nav ? 2 : 0) + (d.modal ? 1 : 0);
        if (!best || d.score >= best.score) best = d;
    }
    if (!best || !best.nav) {
        // No dialog markup around the form: climb from its footer button instead.
        const b = navs.find(x => x.closest('footer'));
        if (b) {
            let box = up(b.closest('footer'));
            for (let n = box; n && !/^(BODY|HTML|MAIN)$/.test(n.tagName); n = up(n)) {
                if (deep(n, FIELDS).length) { box = n; break; }
            }
            if (box && !/^(BODY|HTML|MAIN)$/.test(box.tagName)) best = { el: box, nav: true };
        }
    }
    if (!best) return null;
    best.el.setAttribute('data-hh-form', '1');
    const over = dialogs.filter(d => d.el !== best.el && !holds(d.el, best.el) && !holds(best.el, d.el)).pop();
    if (over) over.el.setAttribute('data-hh-overlay', '1');
    return {
        nav: best.nav,
        overlay: !!over,
        what: best.el.tagName.toLowerCase() + (best.el.getAttribute('role') ? '[role=' + best.el.getAttribute('role') + ']' : '')
            + (best.el.getRootNode() instanceof ShadowRoot ? ' in shadow root' : ''),
        fields: deep(best.el, FIELDS).filter(shown).length,
    };
}"""

# Identifies the current step. Typed values and error messages must not change it.
STEP_SIGNATURE_JS = "root => {" + _COMMON_JS + r"""
    const heads = deep(root, 'h1, h2, h3, h4, legend').filter(shown).map(words);
    const bar = deep(root, 'progress, [role="progressbar"]').map(p => p.getAttribute('aria-valuenow') || p.value || '');
    const fields = deep(root, FIELDS).map(f => f.id || f.name || f.getAttribute('aria-label') || f.tagName);
    const navs = deep(root, 'button').filter(b => shown(b) && isNav(b)).map(words);
    return JSON.stringify([heads, bar, fields, navs]);
}"""

# What the form is complaining about: labels and messages only, never typed values.
FORM_PROBLEMS_JS = "root => {" + _COMMON_JS + r"""
    const BAD = /(is required|required field|please (enter|select|make|choose|provide|answer)|enter a (valid|whole|decimal)|invalid|must be|larger than|less than|greater than)/i;
    const out = [];
    const add = t => { t = t.replace(/\s+/g, ' ').trim().slice(0, 180); if (t && !out.some(o => o.includes(t))) out.push(t); };
    const context = el => {
        for (let n = el; n && n !== up(root); n = up(n)) if (deep(n, FIELDS).length) return words(n);
        return words(el);
    };
    for (const el of deep(root, '*')) {
        if (el.children.length || /^(OPTION|SCRIPT|STYLE)$/.test(el.tagName) || !shown(el)) continue;
        const t = words(el);
        if (t && t.length < 160 && BAD.test(t)) add(context(el).startsWith(t) ? t : context(el));
    }
    for (const f of deep(root, 'input, select, textarea')) {
        if (f.type === 'hidden' || f.type === 'file') continue;
        const invalid = f.getAttribute('aria-invalid') === 'true';
        const needed = f.required || f.getAttribute('aria-required') === 'true';
        const group = f.name ? deep(root, 'input').filter(x => x.name === f.name) : [f];
        const empty = /^(radio|checkbox)$/.test(f.type) ? !group.some(x => x.checked) : !f.value.trim();
        if (invalid || (needed && empty)) add((f.getAttribute('aria-label') || context(f)) + (empty ? ' (empty)' : ' (rejected)'));
    }
    return out.slice(0, 6);
}"""

# After an upload, makes sure the uploaded file is the selected resume.
SELECT_RESUME_JS = "(root, name) => {" + _COMMON_JS + r"""
    const FILE = /[^\/\\:*?"<>|\n]+\.(pdf|docx?)/i;
    const cards = deep(root, 'input[type="radio"], [role="radio"]').map(r => {
        let text = r.getAttribute('aria-label') || '';
        for (let n = r; n && n !== root && !FILE.test(text); n = up(n)) {
            if (deep(n, 'input[type="radio"], [role="radio"]').length > 1) break;
            text = words(n);
        }
        return { r, text, on: r.checked === true || r.getAttribute('aria-checked') === 'true' };
    }).filter(c => FILE.test(c.text));
    if (!cards.length) return 'no list';
    const ours = cards.filter(c => c.text.toLowerCase().includes(name.toLowerCase()));
    if (!ours.length) return 'not listed';
    if (ours.some(c => c.on)) return 'selected';
    ours[0].r.click();
    return 'switched';
}"""

# Tags the delete button of each education card that really blocks the form.
MARK_BAD_EDUCATION_JS = "root => {" + _COMMON_JS + r"""
    const isDel = b => /delete education/i.test(words(b) + ' ' + (b.getAttribute('aria-label') || ''));
    const dels = deep(root, 'button').filter(isDel);
    const out = [];
    dels.forEach((b, i) => {
        b.setAttribute('data-hh-edu', String(i));
        let card = b;
        for (let n = up(b); n && n !== root && deep(n, 'button').filter(isDel).length === 1; n = up(n)) card = n;
        const labelOf = f => {
            const l = f.id && f.getRootNode().querySelector('label[for="' + CSS.escape(f.id) + '"]');
            return ((l && words(l)) || f.getAttribute('aria-label') || '');
        };
        const fields = deep(card, 'select, input[type="text"], input:not([type])');
        const missing = fields.some(f => (f.required || f.getAttribute('aria-required') === 'true' || labelOf(f).includes('*'))
            && (!f.value.trim() || /^(select an option|select|choose)$/i.test(f.value.trim())));
        const school = fields.filter(f => /school|university|college|institution/i.test(labelOf(f)))
            .map(f => f.tagName === 'SELECT' ? (f.options[f.selectedIndex]?.text || '') : f.value).find(v => v.trim()) || '';
        out.push({ index: i, missing: missing || /this field is required/i.test(words(card)), school });
    });
    return out;
}"""

_GENERIC = {"the", "of", "and", "for", "in", "at", "a", "college", "university", "institute", "institution",
            "school", "engineering", "technology", "science", "sciences", "autonomous"}


def _name_words(name: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", name.lower()) if w not in _GENERIC}


def _short_form(short: str, full: str) -> bool:
    """True when a word of `short` (MVGR, IITB) is the initials of `full`."""
    initials = "".join(w[0] for w in re.findall(r"[a-z0-9]+", full.lower()))
    significant = "".join(w[0] for w in re.findall(r"[a-z0-9]+", full.lower()) if w not in _GENERIC)
    plain = "".join(w[0] for w in re.findall(r"[a-z0-9]+", full.lower()) if w not in {"of", "and", "the", "for"})
    return any(len(w) >= 3 and any(i.startswith(w) for i in (initials, significant, plain)) for w in _name_words(short))


def same_school(text: str, education: list | None, strict: bool = False) -> bool:
    """Is `text` one of the candidate's own schools?

    strict is for choosing an option, where near names (Delhi University / Delhi Technological
    University) must not match. The loose form is for judging a saved entry; with no school on
    the profile there is nothing to judge by, so it accepts it.
    """
    schools = [str(e.get("school")).strip() for e in (education or []) if isinstance(e, dict) and e.get("school")]
    if not schools:
        return not strict
    given = _name_words(text or "")
    for school in schools:
        own = _name_words(school)
        if (text or "").strip().lower() == school.lower():
            return True
        if not given or not own:
            continue
        if own == given or _short_form(school, text) or _short_form(text, school):
            return True
        if not strict and (own <= given or given <= own):
            return True
    return False
