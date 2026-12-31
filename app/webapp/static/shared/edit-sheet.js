/* The editing sheet: a native <dialog> holding one draft for one
 * rule, opened from a Family or Settings row.
 *
 * Done commits the spec's payload (a straight close when nothing changed): on
 * success a toast, the sheet closes and the server's answer goes to `saved`;
 * on a rejection the server's message, which names the field, shows inside
 * the sheet and the sheet stays open. The close button, the backdrop and Esc
 * discard the draft. Values go in via textContent/value only.
 *
 * A spec: `title`, optional `help` (one line on top), `where` (the "Where this
 * lives" line, the only place a path appears), `readOnly` (no footer),
 * `draft()` (a fresh copy of the current values), `payload(draft)` (the
 * partial POST body), `render(body, draft)`, optional `after()` (content drawn
 * outside the draft), and for a confirm sheet `action(draft)` with
 * `doneLabel` / `danger` / `rule` (the footer line) in place of a payload. */

import { toast } from './api.js';
import { setMeta } from './format.js';
import { setSwitch, switchEl } from '../_vendored/controls/switch/switch.js';
import { icon } from '../_vendored/shell/icons/icons.js';
import { bindNumberRow, readNumberRow } from '../_vendored/controls/row-control/number-row.js';

function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}

/* `shell`: the dialog's nodes ({dialog, title, close, body, error, foot,
 * done}; title/foot may be null). `commit(payload)` resolves to the server's
 * answer, `saved(answer)` adopts it. */
export function sheetHost(shell, commit, saved) {
  const doneClass = shell.done.className;
  const ruleLine = shell.foot && shell.foot.querySelector('.sheet-rule');
  const ruleText = ruleLine ? ruleLine.textContent : '';
  let open = null;

  function showError(message) {
    shell.error.textContent = message;
    shell.error.hidden = !message;
    if (message) shell.error.scrollIntoView({ block: 'nearest' });
  }

  function render() {
    const spec = open.spec;
    shell.body.textContent = '';
    if (spec.help) shell.body.append(el('p', 'sheet-help', spec.help));
    spec.render(shell.body, open.draft);
    if (spec.where) shell.body.append(el('p', 'sheet-where', 'Where this lives: ' + spec.where));
    if (spec.after) spec.after();
  }

  function openSheet(spec) {
    const draft = spec.draft ? spec.draft() : {};
    const payload = spec.payload ? spec.payload(draft) : null;
    open = { spec: spec, draft: draft, baseline: JSON.stringify(payload) };
    if (shell.title) shell.title.textContent = spec.title;
    if (shell.foot) shell.foot.hidden = !!spec.readOnly;
    shell.done.textContent = spec.doneLabel || 'Done';
    shell.done.className = spec.danger ? 'button-tint danger detail-save-btn' : doneClass;
    if (ruleLine) ruleLine.textContent = spec.rule || ruleText;
    showError('');
    render();
    if (!shell.dialog.open) shell.dialog.showModal();
  }

  // Leaving a number row is what hands its value to the draft, and a refused
  // one keeps the sheet open with the reason under its row.
  function numbersAccepted() {
    let accepted = true;
    for (const input of shell.body.querySelectorAll('.settings-row-input')) {
      input.blur();
      if (readNumberRow(input) === undefined) accepted = false;
    }
    return accepted;
  }

  async function done() {
    if (!open || !numbersAccepted()) return;
    const current = open;
    const spec = current.spec;
    const payload = spec.payload ? spec.payload(current.draft) : null;
    if (!spec.action && JSON.stringify(payload) === current.baseline) {
      shell.dialog.close();
      return;
    }
    shell.done.disabled = true;
    try {
      const answer = spec.action ? await spec.action(current.draft) : await commit(payload);
      if (!spec.action) toast(spec.title + ' saved.');
      open = null;
      shell.dialog.close();
      if (!spec.action) saved(answer);
    } catch (exc) {
      showError(exc.message || String(exc));
    } finally {
      shell.done.disabled = false;
    }
  }

  shell.close.addEventListener('click', function () { shell.dialog.close(); });
  // Native <dialog>: a click on the element itself is the ::backdrop.
  shell.dialog.addEventListener('click', function (ev) {
    if (ev.target === shell.dialog) shell.dialog.close();
  });
  // Close, backdrop and Esc all end here, and all discard the draft. The event
  // is queued, so only drop a sheet that is actually gone.
  shell.dialog.addEventListener('close', function () {
    if (!shell.dialog.open) open = null;
  });
  shell.done.addEventListener('click', done);

  return {
    open: openSheet,
    // Redraw the open sheet over the draft it already holds.
    render: function () { if (open) render(); },
    isOpen: function (spec) { return !!open && (!spec || open.spec === spec); },
  };
}

// ------------------------------------------------------- sheet controls
// Shared by every sheet: borderless rows (the vendored row-control) in a
// hairline group, switches as the vendored .toggle.

export { el };

// An inset row's value (Family, Settings): every `[data-value=key]`
// under `scope` reads `text`, toned by the status tone map when it needs
// attention. A `tail` (string or array) splits an `.action-row-meta` into its
// truncating words and the figures kept whole beside them.
export function setRowValue(scope, key, text, tone, tail) {
  for (const node of scope.querySelectorAll('[data-value="' + key + '"]')) {
    setMeta(node, text, tail);
    if (tone) node.dataset.tone = tone; else delete node.dataset.tone;
  }
}

// A run of editable rows.
export function rowGroup(...rows) {
  const group = el('div', 'row-control-group');
  group.dataset.rowSurface = 'edit';
  group.append(...rows);
  return group;
}

// The read-only facts of a sheet, under their own label; a sheet draws it last.
export function infoGroup(...rows) {
  const out = document.createDocumentFragment();
  const group = el('div', 'row-control-group');
  group.dataset.rowSurface = 'read';
  group.append(...rows);
  out.append(el('p', 'field-label', 'Info'), group);
  return out;
}

function labelledRow(tag, cls, labelText) {
  const row = el(tag, cls);
  row.append(el('span', 'settings-row-label', labelText));
  return row;
}

export function switchRow(labelText, on, onToggle) {
  const row = labelledRow('label', 'settings-row', labelText);
  row.append(switchControl(labelText, on, onToggle));
  return row;
}

// A sheet draft never re-renders on toggle, so this adapter keeps the
// optimistic flip the row needs: reflect `next` on the button immediately,
// then hand it to the caller's draft-mutating `onToggle(next)`.
export function switchControl(labelText, on, onToggle) {
  return switchEl(on, {
    label: labelText,
    onToggle: function (next, btn) {
      setSwitch(btn, next);
      onToggle(next);
    },
  });
}

// A picker or text row around `control`: a buildSelect / textInput, or an
// input the caller classed `row-control-input`.
export function fieldRow(labelText, control) {
  const row = labelledRow('label', 'settings-row row-control', labelText);
  row.append(control);
  if (control.tagName === 'SELECT') {
    // Static sprite markup only — never user content.
    row.insertAdjacentHTML('beforeend', icon('chevron-down'));
    row.lastElementChild.classList.add('settings-row-chevron');
  }
  return row;
}

let numberRows = 0;

// A whole number typed with a keypad, checked when the field is left.
export function numberRow(labelText, value, min, max, onChange, unit) {
  const row = labelledRow('label', 'settings-row row-control', labelText);
  const field = el('span', 'settings-row-number');
  const input = el('input', 'settings-row-input');
  input.type = 'text';
  input.inputMode = 'numeric';
  input.pattern = '[0-9]*';
  input.dataset.min = String(min);
  input.dataset.max = String(max);
  const error = el('span', 'row-control-error');
  error.id = 'sheetNumberError' + (++numberRows);
  error.setAttribute('role', 'alert');
  error.hidden = true;
  input.setAttribute('aria-describedby', error.id);
  input.value = String(value);
  field.append(input);
  if (unit) field.append(el('span', 'settings-row-unit', unit));
  row.append(field, error);
  bindNumberRow(input, onChange);
  return row;
}

export function valueRow(labelText, value) {
  const row = labelledRow('div', 'settings-row row-info', labelText);
  row.append(el('span', 'settings-row-value', value));
  return row;
}

export function buildSelect(options, current, labelText, onChange) {
  const sel = document.createElement('select');
  sel.dataset.track = 'sheet.select';
  sel.className = 'settings-row-select';
  sel.setAttribute('aria-label', labelText);
  let matched = false;
  for (const opt of options) {
    const o = document.createElement('option');
    o.value = opt.value;
    o.textContent = opt.label;
    if (opt.value === current) { o.selected = true; matched = true; }
    sel.append(o);
  }
  if (!matched && current) {
    const extra = document.createElement('option');
    extra.value = current;
    extra.textContent = current + ' (unrecognized)';
    extra.selected = true;
    sel.append(extra);
  }
  sel.addEventListener('change', function () { onChange(sel.value); });
  return sel;
}

export function textInput(value, placeholder, maxLength, onChange) {
  const input = document.createElement('input');
  input.type = 'text';
  input.className = 'row-control-input';
  input.value = value;
  if (placeholder) input.placeholder = placeholder;
  if (maxLength) input.maxLength = maxLength;
  input.addEventListener('input', function () { onChange(input.value); });
  return input;
}
