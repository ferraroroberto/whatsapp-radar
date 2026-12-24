/* Settings > Data structure: how the app's own databases are built.
 *
 * The rows and the sheet are the vendored data-structure's (GET /api/schema:
 * structure only, never a row of data). Read when Settings opens, never polled.
 */

import { jsonApi } from '../shared/api.js';
import { initDataStructure } from '../_vendored/data/data-structure/data-structure.js';

// `writeText` needs a secure context and is refused over plain http. The
// fallback copies a selected textarea, which has to sit inside the open sheet:
// the page behind a modal is inert, so a textarea out there copies nothing.
async function writeClipboard(text) {
  try {
    await navigator.clipboard.writeText(text);
    return;
  } catch (exc) {
    console.warn('clipboard API refused, copying by selection:', exc && exc.message);
  }
  const area = document.createElement('textarea');
  area.value = text;
  area.setAttribute('readonly', '');
  area.setAttribute('aria-hidden', 'true');
  area.style.cssText = 'position:fixed;top:0;left:0;width:1px;height:1px;opacity:0;';
  const previous = document.activeElement;
  (document.querySelector('.data-structure-sheet[open]') || document.body).appendChild(area);
  let copied = false;
  try {
    area.focus();
    area.select();
    area.setSelectionRange(0, text.length);
    copied = document.activeElement === area && document.execCommand('copy');
  } finally {
    area.remove();
    if (previous && previous.focus) previous.focus();
  }
  if (!copied) throw new Error('the browser blocked the clipboard');
}

export function initSettingsDataStructure(group) {
  return initDataStructure(group, { fetchJson: jsonApi, copyText: writeClipboard });
}
