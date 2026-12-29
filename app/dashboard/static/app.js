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
})();

function showToast(message, type = 'info') {
  const container = document.getElementById('toast-container');
  if (!container) return;
  const el = document.createElement('div');
  el.className = `toast ${type}`;
  el.textContent = message;
  container.appendChild(el);
  setTimeout(() => el.remove(), 4500);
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

function openPreview(id, shortcode) {
  document.getElementById('preview-title').textContent = `Preview: ${shortcode} (#${id})`;
  const vid = document.getElementById('preview-video');
  vid.src = `/api/media/${id}`;
  openModal('preview-modal');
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
    await apiCall('/api/migration/resume', { method: 'POST' });
    showToast('Migration resumed.', 'success');
    setTimeout(() => location.reload(), 400);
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

async function submitUploadImport(e) {
  e.preventDefault();
  const fileInput = document.getElementById('upload-zip-file');
  const sourceAccount = document.getElementById('upload-source-account').value.trim();
  if (!fileInput.files.length) return;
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

async function submitSchedule(e) {
  e.preventDefault();
  const payload = {
    publishing_interval_hours: parseInt(document.getElementById('sched-interval').value, 10),
    preferred_publish_time: document.getElementById('sched-time').value,
    timezone: document.getElementById('sched-tz').value.trim(),
    migration_ordering: document.getElementById('sched-ordering').value,
    auto_publish_enabled: document.getElementById('sched-auto-publish').checked,
  };
  try {
    await apiCall('/api/settings/schedule', {
      method: 'PATCH',
      body: JSON.stringify(payload),
    });
    showToast('Schedule and ordering updated.', 'success');
    closeModal('schedule-modal');
    setTimeout(() => location.reload(), 500);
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
