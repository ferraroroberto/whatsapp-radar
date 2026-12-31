/* The chat menu's Rename: a one-field sheet setting or clearing the operator
 * alias. Done (or Enter) saves; the close button, the backdrop and Esc discard.
 * The dialog is built here, on first use. */

import { jsonApi, toast } from '../shared/api.js';
import { fieldRow, rowGroup, sheetHost, textInput } from '../shared/edit-sheet.js';

const MARKUP = `
<dialog data-surface="inbox.rename" data-track-view="rename-sheet" id="renameSheet" class="detail-dialog settings-sheet edit-sheet">
  <div class="detail-card" aria-labelledby="renameSheetTitle">
    <div class="detail-header">
      <h2 id="renameSheetTitle"></h2>
      <button data-track="rename-sheet.close" id="renameSheetClose" type="button" class="icon-button detail-close" aria-label="Close">
        <svg class="icon" aria-hidden="true"><use href="#i-x"></use></svg></button>
    </div>
    <div class="settings-sheet-body">
      <div id="renameSheetBody"></div>
      <p id="renameSheetError" class="sheet-error" role="alert" hidden></p>
    </div>
    <div id="renameSheetFoot" class="detail-actions">
      <button data-track="rename-sheet.done" id="renameSheetDone" type="button" class="button-primary detail-save-btn">Done</button>
      <p class="sheet-rule">Done saves. Close discards your changes.</p>
    </div>
  </div>
</dialog>`;

let sheet = null;

function mountSheet() {
  document.body.insertAdjacentHTML('beforeend', MARKUP);
  const byId = function (suffix) { return document.getElementById('renameSheet' + suffix); };
  return sheetHost({
    dialog: byId(''),
    title: byId('Title'),
    close: byId('Close'),
    body: byId('Body'),
    error: byId('Error'),
    foot: byId('Foot'),
    done: byId('Done'),
  });
}

// A rejected save throws, so the sheet stays open and shows the message.
async function saveAlias(chat, alias, onRenamed) {
  const res = await jsonApi('/api/chats/' + chat.id + '/alias', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ alias: alias }),
  });
  chat.alias = res.alias;
  onRenamed(chat);
  toast(res.alias ? 'Alias saved.' : 'Alias cleared.');
}

export function openRenameSheet(chat, onRenamed) {
  sheet = sheet || mountSheet();
  sheet.open({
    title: 'Rename chat',
    help: 'Leave the alias blank to clear it.',
    draft: function () { return { alias: chat.alias || '' }; },
    render: function (body, draft) {
      const input = textInput(draft.alias, '', 0, function (value) { draft.alias = value; });
      input.id = 'renameSheetAlias';
      input.dataset.track = 'rename-sheet.alias';
      input.autofocus = true;
      input.addEventListener('keydown', function (ev) {
        if (ev.key === 'Enter') {
          ev.preventDefault();
          document.getElementById('renameSheetDone').click();
        }
      });
      body.append(rowGroup(fieldRow('Alias', input)));
    },
    action: function (draft) { return saveAlias(chat, draft.alias, onRenamed); },
  });
}
