(function () {
  const themeBtn = document.getElementById('theme-toggle');
  if (themeBtn) {
    themeBtn.addEventListener('click', () => {
      const current = document.documentElement.getAttribute('data-theme') || 'light';
      const next = current === 'dark' ? 'light' : 'dark';
      document.documentElement.setAttribute('data-theme', next);
      localStorage.setItem('ig-migration-theme', next);
    });
  }
  if (document.getElementById('dest-provider')) {
    toggleProviderFields();
  }
})();

function showToast(message, type = 'info') {
  const container = document.getElementById('toast-container');
  if (!container) return;
  const el = document.createElement('div');
  el.className = `toast ${type}`;
  el.textContent = message;
  container.appendChild(el);
  setTimeout(() => el.remove(), 4800);
}

function getCsrfToken() {
  const meta = document.querySelector('meta[name="csrf-token"]');
  return meta ? meta.getAttribute('content') || '' : '';
}

async function apiCall(url, options = {}) {
  const method = (options.method || 'GET').toUpperCase();
  const headers = Object.assign({}, options.headers || {});
  if (['POST', 'PUT', 'PATCH', 'DELETE'].includes(method)) {
    const csrf = getCsrfToken();
    if (csrf) headers['X-CSRF-Token'] = csrf;
  }
  if (!(options.body instanceof FormData) && options.body && !headers['Content-Type']) {
    headers['Content-Type'] = 'application/json';
  }
  const resp = await fetch(url, Object.assign({ credentials: 'same-origin' }, options, { headers }));
  let data = null;
  try {
    data = await resp.json();
  } catch (_) {
    data = null;
  }
  if (!resp.ok) {
    const detail = (data && (data.detail || data.message)) || `HTTP ${resp.status}`;
    throw new Error(detail);
  }
  return data;
}

function openModal(id) {
  const el = document.getElementById(id);
  if (el) el.hidden = false;
}

function closeModal(id) {
  const el = document.getElementById(id);
  if (el) el.hidden = true;
  if (id === 'preview-modal') {
    const vid = document.getElementById('preview-video');
    if (vid) {
      vid.pause();
      vid.removeAttribute('src');
      vid.load();
    }
  }
}

/* --- Queue & Media Controls --- */

function openPreview(id, shortcode) {
  const titleEl = document.getElementById('preview-title');
  if (titleEl) titleEl.textContent = `Preview: ${shortcode} (#${id})`;
  const vid = document.getElementById('preview-video');
  if (vid) vid.src = `/api/media/${id}`;
  openModal('preview-modal');
}

async function copyCaptionText(text) {
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text || '');
      showToast('Caption copied to clipboard.', 'success');
      return;
    }
  } catch (_) {
    // Fallback below
  }
  const ta = document.createElement('textarea');
  ta.value = text || '';
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  document.execCommand('copy');
  ta.remove();
  showToast('Caption copied to clipboard.', 'success');
}

function openCaptionModal(id, caption) {
  document.getElementById('caption-record-id').value = id;
  document.getElementById('caption-text').value = caption || '';
  openModal('caption-modal');
}

async function submitCaption(e) {
  e.preventDefault();
  const id = document.getElementById('caption-record-id').value;
  const destination_caption = document.getElementById('caption-text').value;
  try {
    await apiCall(`/api/migrations/${id}/caption`, {
      method: 'PATCH',
      body: JSON.stringify({ destination_caption }),
    });
    showToast('Destination caption saved.', 'success');
    closeModal('caption-modal');
    setTimeout(() => location.reload(), 400);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

function openApproveModal(id, shortcode) {
  document.getElementById('approve-record-id').value = id;
  document.getElementById('approve-title').textContent = `Approve: ${shortcode} (#${id})`;
  document.getElementById('approve-url').value = '';
  document.getElementById('approve-post-id').value = '';
  const pubNow = document.getElementById('approve-publish-now');
  if (pubNow) pubNow.checked = false;
  openModal('approve-modal');
}

async function submitApprove(e) {
  e.preventDefault();
  const id = document.getElementById('approve-record-id').value;
  const destination_post_url = document.getElementById('approve-url').value.trim() || null;
  const destination_post_id = document.getElementById('approve-post-id').value.trim() || null;
  const pubNowEl = document.getElementById('approve-publish-now');
  const publish_now = pubNowEl ? pubNowEl.checked : false;
  try {
    const res = await apiCall(`/api/migrations/${id}/approve`, {
      method: 'POST',
      body: JSON.stringify({ destination_post_url, destination_post_id, publish_now }),
    });
    showToast(res.message || 'Approved.', 'success');
    closeModal('approve-modal');
    setTimeout(() => location.reload(), 500);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

function openReconcileModal(id, shortcode) {
  document.getElementById('reconcile-record-id').value = id;
  document.getElementById('reconcile-title').textContent = `Reconcile: ${shortcode} (#${id})`;
  document.getElementById('reconcile-url').value = '';
  document.getElementById('reconcile-note').value = '';
  openModal('reconcile-modal');
}

async function submitReconcile(e) {
  e.preventDefault();
  const id = document.getElementById('reconcile-record-id').value;
  const resolution = document.getElementById('reconcile-resolution').value;
  const destination_post_url = document.getElementById('reconcile-url').value.trim() || null;
  const note = document.getElementById('reconcile-note').value.trim() || null;
  try {
    await apiCall(`/api/migrations/${id}/reconcile`, {
      method: 'POST',
      body: JSON.stringify({ resolution, destination_post_url, note }),
    });
    showToast('Record reconciled.', 'success');
    closeModal('reconcile-modal');
    setTimeout(() => location.reload(), 400);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function retryRecord(id) {
  try {
    await apiCall(`/api/migrations/${id}/retry`, { method: 'POST' });
    showToast(`Record #${id} requeued.`, 'success');
    setTimeout(() => location.reload(), 400);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function skipRecord(id) {
  if (!confirm(`Skip migration record #${id}?`)) return;
  try {
    await apiCall(`/api/migrations/${id}/skip`, { method: 'POST' });
    showToast(`Record #${id} skipped.`, 'success');
    setTimeout(() => location.reload(), 400);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function updateOrder(id, value) {
  const manual_order = value === '' ? null : parseInt(value, 10);
  try {
    await apiCall(`/api/migrations/${id}/order`, {
      method: 'PATCH',
      body: JSON.stringify({ manual_order }),
    });
    showToast(`Manual order updated for #${id}.`, 'success');
  } catch (err) {
    showToast(err.message, 'error');
  }
}

/* --- Migration Engine Controls --- */

async function openPauseModal() {
  const reason = prompt('Reason for pausing migration:', 'Paused manually by administrator');
  if (reason === null) return;
  try {
    await apiCall('/api/migration/pause', {
      method: 'POST',
      body: JSON.stringify({ reason: reason.trim() || 'Paused manually by administrator' }),
    });
    showToast('Migration paused.', 'success');
    setTimeout(() => location.reload(), 400);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function resumeMigration() {
  try {
    await apiCall('/api/migration/resume', { method: 'POST', body: JSON.stringify({ skip_auth_check: false }) });
    showToast('Migration verified and resumed.', 'success');
    setTimeout(() => location.reload(), 450);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function runNextMigration(forcePublish) {
  try {
    showToast('Running next migration...', 'info');
    const res = await apiCall('/api/migrations/next', {
      method: 'POST',
      body: JSON.stringify({ force_publish: Boolean(forcePublish) }),
    });
    showToast(`${res.outcome}: ${res.message}`, res.outcome === 'failed' ? 'error' : 'success');
    setTimeout(() => location.reload(), 700);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function runDryRun() {
  try {
    showToast('Validating next video (dry run)...', 'info');
    const res = await apiCall('/api/migration/dry-run', { method: 'POST' });
    showToast(`${res.outcome}: ${res.message}`, res.outcome === 'failed' ? 'error' : 'success');
    setTimeout(() => location.reload(), 800);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

/* --- Source Account & Content Discovery --- */

async function saveSourceAccount(e) {
  e.preventDefault();
  const source_input = document.getElementById('source-input').value.trim();
  const provider = document.getElementById('source-provider').value;
  try {
    await apiCall('/api/accounts/source', {
      method: 'PUT',
      body: JSON.stringify({ source_input, provider }),
    });
    showToast('Source account saved.', 'success');
    setTimeout(() => location.reload(), 450);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function testSourceAccount() {
  try {
    showToast('Checking source accessibility...', 'info');
    const res = await apiCall('/api/accounts/source/test', { method: 'POST' });
    showToast(res.message, res.connected ? 'success' : 'error');
    setTimeout(() => location.reload(), 650);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function discoverSourceContent() {
  const inputEl = document.getElementById('source-input');
  const dlEl = document.getElementById('discover-download-now');
  const source_input = inputEl ? inputEl.value.trim() || null : null;
  const download_media = dlEl ? dlEl.checked : false;
  try {
    showToast('Discovering authorized videos from source account...', 'info');
    const res = await apiCall('/api/accounts/source/discover', {
      method: 'POST',
      body: JSON.stringify({ source_input, download_media }),
    });
    showToast(`Discovered ${res.discovered} videos (${res.added} new, ${res.duplicates_skipped} existing).`, 'success');
    setTimeout(() => location.reload(), 700);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

/* --- Destination Account & Providers --- */

function toggleProviderFields() {
  const select = document.getElementById('dest-provider');
  if (!select) return;
  const selected = select.value;
  document.querySelectorAll('[data-provider-group]').forEach((el) => {
    el.hidden = el.getAttribute('data-provider-group') !== selected;
  });
}

async function connectDestinationAccount(e) {
  e.preventDefault();
  const provider = document.getElementById('dest-provider').value;
  const usernameEl = document.getElementById('dest-username');
  const testEl = document.getElementById('dest-test-after-save');
  const payload = {
    provider,
    username: usernameEl ? usernameEl.value.trim() : '',
    test_after_save: testEl ? testEl.checked : true,
  };
  if (provider === 'upload_post') {
    const profile = document.getElementById('up-profile')?.value.trim();
    const apiKey = document.getElementById('up-api-key')?.value.trim();
    if (profile) payload.profile_username = profile;
    if (apiKey) payload.api_key = apiKey;
  } else if (provider === 'official_api') {
    const acctId = document.getElementById('ig-account-id')?.value.trim();
    const token = document.getElementById('ig-access-token')?.value.trim();
    if (acctId) payload.account_identifier = acctId;
    if (token) payload.access_token = token;
  } else if (provider === 'webhook') {
    const whUrl = document.getElementById('wh-url')?.value.trim();
    const whStatus = document.getElementById('wh-status-url')?.value.trim();
    const whSecret = document.getElementById('wh-secret')?.value.trim();
    const whIdemp = document.getElementById('wh-idempotent')?.checked;
    if (whUrl) payload.webhook_url = whUrl;
    if (whStatus !== undefined && whStatus !== '') payload.webhook_status_url = whStatus;
    if (whSecret) payload.webhook_secret = whSecret;
    payload.webhook_idempotent = Boolean(whIdemp);
  }
  try {
    showToast('Saving encrypted credentials...', 'info');
    const res = await apiCall('/api/accounts/destination', {
      method: 'PUT',
      body: JSON.stringify(payload),
    });
    showToast(res.message, res.connected ? 'success' : 'error');
    setTimeout(() => location.reload(), 650);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function saveWizardDestinationMeta(e) {
  e.preventDefault();
  const provider = document.getElementById('wiz-dest-provider-current').value || 'manual';
  const username = document.getElementById('wiz-dest-username').value.trim();
  const account_identifier = document.getElementById('wiz-dest-id').value.trim();
  try {
    await apiCall('/api/accounts/destination', {
      method: 'PUT',
      body: JSON.stringify({ provider, username, account_identifier, test_after_save: false }),
    });
    showToast('Destination account saved.', 'success');
    setTimeout(() => location.reload(), 450);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function testDestinationConnection() {
  try {
    showToast('Testing destination connection...', 'info');
    const res = await apiCall('/api/accounts/destination/test', { method: 'POST' });
    showToast(res.message, res.connected ? 'success' : 'error');
    setTimeout(() => location.reload(), 650);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function triggerReconnectUrl() {
  try {
    const res = await apiCall('/api/accounts/destination/reconnect-url', { method: 'POST' });
    if (res.supported && res.reconnect_url) {
      const box = document.getElementById('reconnect-link-box');
      const anchor = document.getElementById('reconnect-link-anchor');
      if (box && anchor) {
        anchor.href = res.reconnect_url;
        box.hidden = false;
      }
      showToast('Mobile OAuth reconnect link generated.', 'success');
    } else {
      showToast(res.message || 'Provider does not supply a mobile OAuth link.', 'info');
    }
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function disconnectDestination() {
  if (!confirm('Disconnect destination account, wipe stored credentials, and disable automatic publishing?')) return;
  try {
    await apiCall('/api/accounts/destination/disconnect', { method: 'POST' });
    showToast('Destination credentials wiped and auto-publishing disabled.', 'success');
    setTimeout(() => location.reload(), 500);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

/* --- Action Required Center --- */

async function resolveIssue(issueId, newStatus) {
  try {
    await apiCall(`/api/issues/${issueId}/resolve`, {
      method: 'POST',
      body: JSON.stringify({ status: newStatus || 'RESOLVED' }),
    });
    showToast('Issue marked resolved.', 'success');
    setTimeout(() => location.reload(), 400);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

/* --- Import, Schedule, Proxy, Telegram, Maintenance & Setup Wizard --- */

async function submitUploadImport(e) {
  e.preventDefault();
  const fileInput = document.getElementById('upload-zip-file');
  const sourceAccount = document.getElementById('upload-source-account')?.value.trim() || '';
  if (!fileInput || !fileInput.files.length) return;
  const fd = new FormData();
  fd.append('file', fileInput.files[0]);
  if (sourceAccount) fd.append('source_account', sourceAccount);
  try {
    showToast('Uploading and importing archive...', 'info');
    const res = await apiCall('/api/import/upload', { method: 'POST', body: fd });
    showToast(`Imported ${res.added} videos (${res.duplicates_skipped} duplicates skipped).`, 'success');
    closeModal('import-modal');
    setTimeout(() => location.reload(), 600);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function submitPathImport(e) {
  e.preventDefault();
  const method = document.getElementById('import-method').value;
  const source_account = document.getElementById('import-source-account').value.trim() || null;
  const source_path = document.getElementById('import-source-path').value.trim() || null;
  try {
    showToast('Running import...', 'info');
    const res = await apiCall('/api/import', {
      method: 'POST',
      body: JSON.stringify({ method, source_account, source_path }),
    });
    showToast(`Imported ${res.added} videos (${res.duplicates_skipped} duplicates skipped).`, 'success');
    closeModal('import-modal');
    setTimeout(() => location.reload(), 600);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

function setSchedulePreset(hours) {
  const el = document.getElementById('sched-interval');
  if (el) el.value = String(hours);
}

async function submitSchedule(e) {
  e.preventDefault();
  const autoEl = document.getElementById('sched-auto-publish');
  const payload = {
    publishing_interval_hours: parseInt(document.getElementById('sched-interval').value, 10),
    preferred_publish_time: document.getElementById('sched-time').value,
    timezone: document.getElementById('sched-tz').value.trim(),
    migration_ordering: document.getElementById('sched-ordering').value,
    auto_publish_enabled: autoEl ? autoEl.checked : false,
  };
  try {
    await apiCall('/api/settings/schedule', {
      method: 'PATCH',
      body: JSON.stringify(payload),
    });
    showToast('Schedule and ordering updated.', 'success');
    setTimeout(() => location.reload(), 500);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function saveProxySettings(e) {
  e.preventDefault();
  const enabled = document.getElementById('proxy-enabled').checked;
  const proxy_url = document.getElementById('proxy-url').value.trim() || null;
  const timeout_seconds = parseFloat(document.getElementById('proxy-timeout').value) || 30;
  try {
    await apiCall('/api/settings/proxy', {
      method: 'PUT',
      body: JSON.stringify({ enabled, proxy_url, timeout_seconds }),
    });
    showToast('Outbound proxy settings saved.', 'success');
    setTimeout(() => location.reload(), 500);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function clearProxyUrl() {
  if (!confirm('Clear stored proxy URL and disable proxy routing?')) return;
  try {
    await apiCall('/api/settings/proxy', {
      method: 'PUT',
      body: JSON.stringify({ enabled: false, clear_proxy_url: true, timeout_seconds: 30 }),
    });
    showToast('Proxy configuration cleared.', 'success');
    setTimeout(() => location.reload(), 450);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function testProxyConnection() {
  try {
    showToast('Testing outbound proxy...', 'info');
    const res = await apiCall('/api/settings/proxy/test', { method: 'POST' });
    showToast(res.message, res.ok ? 'success' : 'error');
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function saveTelegramSettings(e) {
  e.preventDefault();
  const bot_token = document.getElementById('tg-bot-token').value.trim() || null;
  const chat_id = document.getElementById('tg-chat-id').value.trim();
  const authorized_admin_ids = document.getElementById('tg-admin-ids').value.trim();
  try {
    await apiCall('/api/settings/telegram', {
      method: 'PUT',
      body: JSON.stringify({ bot_token, chat_id, authorized_admin_ids }),
    });
    showToast('Telegram settings saved.', 'success');
    setTimeout(() => location.reload(), 450);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function clearTelegramToken() {
  try {
    await apiCall('/api/settings/telegram', {
      method: 'PUT',
      body: JSON.stringify({ clear_bot_token: true }),
    });
    showToast('Stored Telegram bot token cleared.', 'success');
    setTimeout(() => location.reload(), 450);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function testTelegram() {
  try {
    const res = await apiCall('/api/settings/telegram/test', { method: 'POST' });
    showToast(res.message, res.sent ? 'success' : 'error');
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function persistWizardStep(step) {
  try {
    await apiCall('/api/setup', {
      method: 'PATCH',
      body: JSON.stringify({ step }),
    });
  } catch (_) {
    // Navigation still proceeds
  }
}

async function completeSetupWizard() {
  const enableAuto = Boolean(document.getElementById('wizard-enable-auto')?.checked);
  try {
    await apiCall('/api/setup', {
      method: 'PATCH',
      body: JSON.stringify({ step: 9, completed: true, enable_auto_publish: enableAuto }),
    });
    showToast('Setup completed! Redirecting to Overview...', 'success');
    setTimeout(() => { window.location.href = '/'; }, 600);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function triggerBackup() {
  try {
    const res = await apiCall('/api/maintenance/backup', { method: 'POST' });
    showToast(`Backup created (${res.size_bytes} bytes, integrity=${res.integrity_ok}).`, 'success');
    setTimeout(() => location.reload(), 500);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function triggerCleanup() {
  try {
    const res = await apiCall('/api/maintenance/cleanup', { method: 'POST' });
    showToast(`Cleanup complete: ${res.media_files_removed} media file(s) removed.`, 'success');
    setTimeout(() => location.reload(), 500);
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function triggerDailyReport() {
  try {
    const res = await apiCall('/api/reports/daily', { method: 'POST' });
    showToast(res.sent ? 'Daily summary sent to Telegram.' : 'Telegram not configured or failed.', res.sent ? 'success' : 'error');
  } catch (err) {
    showToast(err.message, 'error');
  }
}
