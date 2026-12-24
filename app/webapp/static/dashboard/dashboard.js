/* Home: is the radar working, and does anything need me?
 *
 * One glance card (WhatsApp · Gmail · Calendar · Traffic): a row per source
 * with a liveness badge on its glyph, the last run as a relative time, and
 * chips for exceptions only — never an OK. The header line names the most
 * severe exception and, like every row, opens that run's sheet in Activity
 * (the owner's first stop when an alert looks odd). Below it, Latest runs: the
 * last three runs of any kind as Activity's own row, plus "All activity".
 *
 * Liveness comes from the source-health poll (execution.js, also feeding
 * Settings' source sheets) and runs from /api/dashboard; each lands on its
 * own, so neither delays the first paint. The per-source counts live in each
 * Settings source sheet and are still rendered here from the
 * same answer. While the tray's passkey enrollment window is open the header
 * says so and opens the Passkeys sheet (the card lives in Settings). Chat names go in
 * via textContent only — never innerHTML. */

import { els, state } from '../shared/state.js';
import { LOAD_PHASE, isFailed, isRunning } from '../shared/statuses.js';
import { fetchQuiet, jsonApi } from '../shared/api.js';
import {
  actionRow, fmtLocalDateTime, fmtNum, fmtRelative, SOURCE_ICON, SOURCE_LABEL,
  sourceIcon, statusChip,
} from '../shared/format.js';
import { renderHeadStatus } from '../_vendored/shell/home-head/home-head.js';
import { setTab } from '../tabs.js';
import { openRunInActivity, runRowFor } from '../activity/activity.js';
import { fetchHealth } from '../activity/execution.js';
import { openPasskeys } from '../settings/config.js';
import { onWebauthnChange } from '../settings/webauthn.js';
import { icon } from '../_vendored/shell/icons/icons.js';

const GLANCE = ['whatsapp', 'gmail', 'calendar', 'traffic'];

export async function fetchDashboard() {
  fetchHealth().then(renderGlance).catch(function () {});
  fetchLatest().catch(function () {});
  await fetchQuiet('/api/dashboard', function (data) {
    state.dashboard = data;
    renderGlance();
    renderSourceCounts(data);
  });
}

// ----------------------------------------------------------- glance card

function card(source) {
  const d = state.dashboard;
  return d ? (d.last_activity || []).find(function (c) { return c.source === source; }) : null;
}

// Alive / down for the avatar badge: connected and expected to be, or should be
// up and is not. Traffic has no connection of its own, so it never gets one; a
// source not yet reported or turned off gets none either (design.md avatar).
function liveness(source) {
  const ex = state.execution;
  const health = (ex.sourceHealth || []).find(function (s) { return s.source === source; });
  if (!health || !health.enabled) return null;
  const connected = source === 'whatsapp' && ex.sidecar ? !!ex.sidecar.is_live : !!health.connected;
  return connected ? 'up' : 'down';
}

// Exceptions only: no OK, and success is never a chip.
function glanceChips(source, c, live) {
  const chips = [];
  if (live === 'down') chips.push(statusChip('Offline', 'danger'));
  if (!c || !c.started_at) return chips;
  if (isFailed(c.status)) chips.push(statusChip('Failed', 'danger'));
  else if (isRunning(c.status)) chips.push(statusChip('Running', 'neutral'));
  if (c.alerts > 0) {
    if (source === 'traffic') chips.push(statusChip(c.alerts + (c.alerts === 1 ? ' alert' : ' alerts'), 'attention'));
    else if (source === 'calendar') chips.push(statusChip(c.alerts + ' to check', 'attention'));
    else chips.push(statusChip(c.alerts + ' actionable', 'accent'));
  }
  return chips;
}

function glanceRow(source) {
  const c = card(source);
  const live = liveness(source);
  const ran = !!(c && c.kind && c.started_at);
  const avatar = document.createElement('span');
  avatar.className = 'action-row-avatar';
  avatar.setAttribute('aria-hidden', 'true');
  if (live) avatar.dataset.badge = live;
  // Static sprite markup only — never user content — so innerHTML is safe here.
  avatar.innerHTML = icon(SOURCE_ICON[source].slice(3));
  const chips = glanceChips(source, c, live);
  const words = !state.dashboard ? '—' : ran ? fmtRelative(c.started_at) : 'no run yet';
  const summary = state.dashboard && ran && c.summary ? c.summary : '';
  const { li } = actionRow({
    liClass: 'glance-row',
    disabled: !ran,
    haspopup: ran,
    leading: avatar,
    title: SOURCE_LABEL[source],
    // An exception chip leaves too little width for the time and a multi-part
    // summary on one line, so that row keeps the plain two-line wrap.
    meta: chips.length ? [words, summary].filter(Boolean).join(' · ') : words,
    tail: chips.length ? undefined : summary || [],
    onClick: ran ? function () {
      openRunInActivity({ kind: c.kind, dbId: c.db_run_id });
    } : undefined,
    trail: chips.length ? chips : undefined,
    trailClass: 'run-chips',
  });
  li.dataset.source = source;
  return li;
}

// The most severe exception across the sources, else one muted fact.
function renderHeader() {
  const offline = GLANCE.find(function (s) { return liveness(s) === 'down'; });
  const failed = GLANCE.find(function (s) { const c = card(s); return c && isFailed(c.status); });
  const btn = els.dashStatus;
  const w = state.webauthn || {};
  let target = null;
  let open = null;
  if (offline) {
    renderHeadStatus(btn, [{ text: SOURCE_LABEL[offline] + ' offline', tone: 'danger' }]);
    target = card(offline);
  } else if (failed) {
    renderHeadStatus(btn, [{
      text: SOURCE_LABEL[failed] + (failed === 'traffic' ? ' check failed'
        : failed === 'calendar' ? ' sync failed' : ' scan failed'),
      tone: 'danger',
    }]);
    target = card(failed);
  } else if (w.configured && w.enrollment_open) {
    renderHeadStatus(btn, [{ text: 'Passkey enrollment open', tone: 'attention' }]);
    open = openPasskeys;
  } else {
    const last = state.dashboard && state.dashboard.scans && state.dashboard.scans.last;
    renderHeadStatus(btn, [], state.dashboard
      ? (last ? 'Scanned ' + fmtLocalDateTime(last.started_at, { withYear: false }).slice(6) : 'No scan yet')
      : ' ');
  }
  // The exception line is a link into that run in Activity; a plain fact is not.
  const ref = target && target.kind && target.started_at ? { kind: target.kind, dbId: target.db_run_id } : null;
  if (ref) open = function () { openRunInActivity(ref); };
  btn.disabled = !open;
  btn.onclick = open;
}

// `ready` only once /api/dashboard has landed: the rows paint earlier with a
// placeholder, and the phone-load probe's ready_selector keys on this state.
function renderGlance() {
  els.dashGlance.dataset.state = state.dashboard ? LOAD_PHASE.READY : LOAD_PHASE.LOADING;
  els.dashGlance.textContent = '';
  for (const source of GLANCE) els.dashGlance.appendChild(glanceRow(source));
  renderHeader();
}

// ----------------------------------------------------------- latest runs

async function fetchLatest() {
  const data = await jsonApi('/api/audit/runs?limit=3');
  const runs = data.runs || [];
  els.dashLatest.textContent = '';
  for (const run of runs) els.dashLatest.appendChild(runRowFor(run, openRunInActivity));
  if (!runs.length) {
    const li = document.createElement('li');
    li.className = 'dash-latest-empty muted small';
    li.textContent = 'No runs yet.';
    els.dashLatest.appendChild(li);
  }
}

// ------------------------------------------- source counts (Settings' source sheets)

function renderSourceCounts(d) {
  els.dashSources.textContent = '';
  const sources = d.sources || [];
  if (!sources.length) {
    const empty = document.createElement('p');
    empty.className = 'muted small';
    empty.textContent = 'No messages ingested from any source.';
    els.dashSources.appendChild(empty);
  }
  for (const source of sources) {
    els.dashSources.appendChild(sourceRow(source.source,
      fmtNum(source.messages) + ' stored · ' + fmtNum(source.monitored) +
      ' monitored · latest ' + fmtLocalDateTime(source.latest_message_at)));
  }
  // Calendar is a read-only, non-ingesting source: no stored/
  // monitored counts, so its row shows provenance + freshness of the last scan.
  const cal = card('calendar');
  if (cal) {
    els.dashSources.appendChild(sourceRow('calendar', cal.kind && cal.started_at
      ? 'read-only · last scan ' + fmtRelative(cal.started_at)
      : 'read-only · not yet scanned'));
  }
}

// One source-counts row: an icon+label source badge plus a muted detail line.
function sourceRow(sourceKey, detailText) {
  const row = document.createElement('div');
  row.className = 'source-summary-row';
  row.dataset.source = sourceKey;
  const name = document.createElement('span');
  name.className = 'source-badge source-' + sourceKey;
  name.append(sourceIcon(sourceKey));
  name.append(document.createTextNode(SOURCE_LABEL[sourceKey] || sourceKey));
  const detail = document.createElement('span');
  detail.className = 'muted small';
  detail.textContent = detailText;
  row.append(name, detail);
  return row;
}

export function wireDashboard() {
  // Draw the rows at once, a dash for every value still loading.
  renderGlance();
  onWebauthnChange(renderHeader);
  els.dashAllActivity.addEventListener('click', function () { setTab('activity'); });
}
