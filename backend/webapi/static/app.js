// Lockmaxxing web UI in the frontend's design: one page, views switched by #/logs,
// #/profile, #/settings and #/users (admins). Served by the API itself, so every call is
// same-origin. Text from the server is inserted with textContent, never innerHTML.
'use strict';

const $ = (id) => document.getElementById(id);
const SLOTS = ['1', '2', '3'];
const SLOT_NAMES = { 1: 'First Gesture', 2: 'Second Gesture', 3: 'Third Gesture' };
const PLACEHOLDER = '/static/placeholderSign.jpeg';
const state = { user: null, isAdmin: false };

async function api(path, options = {}) {
    const response = await fetch(path, { credentials: 'same-origin', ...options });
    const data = await response.json().catch(() => ({}));
    if (response.status === 401 && !['/api/login', '/api/change-password'].includes(path)) showLogin();
    return { ok: response.ok, status: response.status, data };
}

function postJson(path, body) {
    return api(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
}

function alertBox(el, text, kind = 'danger') {
    el.textContent = text || '';
    el.className = `alert alert-${kind} mt-3 mb-0 py-2 small${text ? '' : ' hidden'}`;
}

function cell(content) {
    const td = document.createElement('td');
    if (content instanceof Node) td.append(content); else td.textContent = String(content);
    return td;
}

function badge(text, kind) {
    const b = document.createElement('span');
    b.className = `badge ${kind}`;
    b.textContent = text;
    return b;
}

// --- views and navigation ----------------------------------------------------------------

function showLogin() {
    closeModal();
    state.user = null;
    document.body.className = 'login-body';
    $('appView').classList.add('hidden');
    $('loginView').classList.remove('hidden');
}

function showApp() {
    document.body.className = '';
    $('loginView').classList.add('hidden');
    $('appView').classList.remove('hidden');
}

function currentPage() {
    const page = (location.hash.match(/^#\/(\w+)/) || [])[1];
    if (page === 'users' && !state.isAdmin) return 'profile';
    return ['logs', 'profile', 'settings', 'users'].includes(page) ? page : 'profile';
}

async function route() {
    if (!state.user) return;
    const page = currentPage();
    for (const p of ['logs', 'profile', 'settings', 'users']) $(`page-${p}`).classList.toggle('hidden', p !== page);
    document.querySelectorAll('.sidebar-container .nav-link').forEach((a) => a.classList.toggle('active', a.dataset.page === page));
    if (page === 'profile') await loadProfile();
    if (page === 'logs') await loadLogs();
    if (page === 'users') await loadUsers();
}

window.addEventListener('hashchange', route);

// --- login / register --------------------------------------------------------------------

async function auth(path) {
    const body = { username: $('username').value.trim(), password: $('password').value };
    $('loginBtn').disabled = $('registerBtn').disabled = true;
    const r = await postJson(path, body);
    $('loginBtn').disabled = $('registerBtn').disabled = false;
    if (!r.ok) { alertBox($('loginMsg'), r.data.error || `Request failed (${r.status})`); return; }
    alertBox($('loginMsg'), '');
    $('password').value = '';
    if (!location.hash) location.hash = '#/profile';
    await start();
}

$('loginForm').addEventListener('submit', (e) => { e.preventDefault(); auth('/api/login'); });
$('registerBtn').addEventListener('click', () => {
    if (!$('username').value.trim() || !$('password').value) {
        alertBox($('loginMsg'), 'Please enter both username and password to register.');
        return;
    }
    auth('/api/register');
});
$('logoutBtn').addEventListener('click', async () => {
    await api('/api/logout', { method: 'POST' });
    showLogin();
});

// --- status (badge, overview, admin flag) ---------------------------------------------------

async function loadStatus() {
    const r = await api('/api/status');
    if (r.status === 401) return false;
    const d = r.data;
    state.user = d.username || state.user || '?';
    state.isAdmin = Boolean(d.is_admin);
    $('usersNav').classList.toggle('hidden', !state.isAdmin);
    $('sidebarUser').textContent = state.user;
    $('profileUsername').textContent = state.user;

    const active = d.active_slots ?? 0;
    const total = d.total_slots ?? 3;
    const statusBadge = $('systemStatusBadge');
    statusBadge.className = `badge ${d.system_active ? 'bg-success' : 'bg-danger'} p-2`;
    statusBadge.textContent = `System Status: ${d.status_text || (d.system_active ? 'Active' : 'Offline')}`;
    $('activeSlotsCount').textContent = `${active} / ${total} Slots Active`;
    const level = $('securityLevelText');
    if (active === total) { level.textContent = 'High (Multi-Sign)'; level.className = 'fw-bold text-success'; }
    else if (active > 0) { level.textContent = 'Moderate (Partial)'; level.className = 'fw-bold text-primary'; }
    else { level.textContent = 'Unconfigured'; level.className = 'fw-bold text-warning'; }
    renderStatusBar(d.components);
    return true;
}

// --- status bar ------------------------------------------------------------------------------

function ago(seconds) {
    if (seconds < 60) return `${seconds} s ago`;
    if (seconds < 3600) return `${Math.floor(seconds / 60)} min ago`;
    if (seconds < 86400) return `${Math.floor(seconds / 3600)} h ago`;
    return `${Math.floor(seconds / 86400)} d ago`;
}

function setItem(id, level, text, title = '') {
    const el = $(id);
    el.className = `status-item ${level}`;
    el.querySelector('.label').textContent = text;
    el.title = title;
}

function renderStatusBar(c) {
    if (!c) return;
    setItem('st-server', 'up', 'Server online');
    setItem('st-workers', c.workers ? 'up' : 'down', c.workers ? `Workers: ${c.workers} online` : 'Workers: offline',
            'EC2 machines that recognize the hand signs');
    setItem('st-broker', c.broker ? 'up' : 'down', c.broker ? 'Broker online' : 'Broker offline',
            'MQTT server the lock connects to');
    const dev = c.device || {};
    const photo = dev.last_photo_s == null ? 'no photos yet' : `last photos ${ago(dev.last_photo_s)}`;
    if (dev.connected) {
        const many = dev.clients > 1 ? ` (${dev.clients} devices)` : '';
        setItem('st-device', 'up', `Lock device: connected${many} - ${photo}`);
    } else if (!c.broker && dev.last_photo_s != null && dev.last_photo_s < 60) {
        setItem('st-device', 'warn', `Lock device: ${photo}`, 'The broker is not reporting connections');
    } else {
        setItem('st-device', 'down', `Lock device: not connected - ${photo}`);
    }
    $('st-updated').textContent = new Date().toLocaleTimeString();
    $('st-updated').title = 'Last update (refreshes every 5 s)';
}

// --- profile: the 3 gesture cards ------------------------------------------------------------

async function loadProfile() {
    await loadStatus();
    const r = await api('/api/gestures');
    const gestures = r.ok ? r.data.gestures || {} : {};
    const box = $('handPictures');
    box.replaceChildren();
    for (const slot of SLOTS) {
        const card = document.createElement('div');
        card.className = 'card handCard shadow-sm';
        card.id = `${slot}sign`;
        const img = document.createElement('img');
        img.className = 'card-img-top p-2 bg-light';
        img.alt = SLOT_NAMES[slot];
        img.src = gestures[slot] || PLACEHOLDER;
        img.addEventListener('error', () => { if (img.src !== location.origin + PLACEHOLDER) img.src = PLACEHOLDER; });
        const bodyEl = document.createElement('div');
        bodyEl.className = 'card-body text-center';
        const title = document.createElement('h5');
        title.className = 'card-title fs-6';
        title.textContent = SLOT_NAMES[slot];
        const state_ = document.createElement('p');
        state_.className = `small mb-2 ${gestures[slot] ? 'text-success' : 'text-muted'}`;
        state_.textContent = gestures[slot] ? 'Registered' : 'Not registered';
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'btn btn-outline-primary btn-sm w-100 openModalBtn';
        btn.textContent = gestures[slot] ? 'Change Sign' : 'Register Sign';
        btn.addEventListener('click', () => openModal(slot));
        bodyEl.append(title, state_, btn);
        card.append(img, bodyEl);
        box.append(card);
    }
}

// --- upload modal: file or camera --------------------------------------------------------------

const modal = { slot: null, stream: null, blob: null };

function modalMsg(text, kind = 'danger') {
    $('modalMsg').textContent = text || '';
    $('modalMsg').className = `small mt-3 text-${kind}`;
}

function openModal(slot) {
    modal.slot = slot;
    $('modalTitle').textContent = `Upload ${SLOT_NAMES[slot]}`;
    $('fileInput').value = '';
    modalMsg('');
    showFileStep();
    $('uploadModal').classList.add('open');
}

function closeModal() {
    stopCamera();
    modal.slot = null;
    $('uploadModal').classList.remove('open');
}

$('closeModalBtn').addEventListener('click', closeModal);
$('uploadModal').addEventListener('click', (e) => { if (e.target === $('uploadModal')) closeModal(); });

async function upload(photo, button) {
    const form = new FormData();
    form.append('gesture_id', modal.slot);
    form.append('gesture_image', photo, photo.name || 'camera.jpg');
    button.disabled = true;
    modalMsg('Uploading... a worker is reading the hand', 'primary');
    const r = await api('/api/upload-gesture', { method: 'POST', body: form });
    button.disabled = false;
    if (r.status === 401) return;
    if (!r.ok) { modalMsg(r.data.error || `Upload failed (${r.status})`); return; }
    closeModal();
    await loadProfile();
}

$('backendSubmitBtn').addEventListener('click', () => {
    const file = $('fileInput').files[0];
    if (!file) { modalMsg('Please select an image file first.'); return; }
    if (!['image/jpeg', 'image/png', 'image/webp'].includes(file.type)) {
        modalMsg('Invalid file format. Please upload a JPEG, PNG or WEBP image.');
        return;
    }
    upload(file, $('backendSubmitBtn'));
});

function showFileStep() {
    stopCamera();
    $('fileStep').classList.remove('hidden');
    $('cameraStep').classList.add('hidden');
}

function cameraCaptured(captured) {
    $('cameraVideo').classList.toggle('hidden', captured);
    $('cameraShot').classList.toggle('hidden', !captured);
    $('snapBtn').classList.toggle('hidden', captured);
    $('useBtn').classList.toggle('hidden', !captured);
    $('retakeBtn').classList.toggle('hidden', !captured);
}

async function startCamera() {
    $('fileStep').classList.add('hidden');
    $('cameraStep').classList.remove('hidden');
    cameraCaptured(false);
    $('snapBtn').disabled = true;
    if (!navigator.mediaDevices?.getUserMedia) {
        modalMsg('This browser cannot open the camera here (it needs HTTPS). Choose a file instead.');
        return;
    }
    modalMsg('Opening the camera... allow access if the browser asks.', 'primary');
    const slot = modal.slot;
    try {
        modal.stream = await navigator.mediaDevices.getUserMedia(
            { video: { facingMode: 'user', width: { ideal: 1280 }, height: { ideal: 720 } }, audio: false });
    } catch (err) {
        modalMsg(err.name === 'NotAllowedError' ? 'Camera access was blocked. Allow it in the browser and try again.'
            : err.name === 'NotFoundError' ? 'No camera found on this device.' : `Could not open the camera (${err.name}).`);
        return;
    }
    if (modal.slot !== slot || $('cameraStep').classList.contains('hidden')) { stopCamera(); return; }
    $('cameraVideo').srcObject = modal.stream;
    $('snapBtn').disabled = false;
    modalMsg('');
}

function stopCamera() {
    modal.stream?.getTracks().forEach((t) => t.stop());
    modal.stream = null;
    modal.blob = null;
    $('cameraVideo').srcObject = null;
}

$('openCameraBtn').addEventListener('click', startCamera);
$('backToFileBtn').addEventListener('click', () => { showFileStep(); modalMsg(''); });
$('snapBtn').addEventListener('click', () => {
    const video = $('cameraVideo');
    if (!video.videoWidth) { modalMsg('The camera is not ready yet.'); return; }
    const canvas = $('cameraShot');
    canvas.width = video.videoWidth;
    canvas.height = video.videoHeight;
    canvas.getContext('2d').drawImage(video, 0, 0);
    canvas.toBlob((blob) => { modal.blob = blob; cameraCaptured(true); }, 'image/jpeg', 0.9);
});
$('retakeBtn').addEventListener('click', () => { modal.blob = null; cameraCaptured(false); modalMsg(''); });
$('useBtn').addEventListener('click', () => { if (modal.blob) upload(modal.blob, $('useBtn')); });

// --- logs ------------------------------------------------------------------------------------

async function loadLogs() {
    const msg = $('logsMessage');
    const body = $('logsTableBody');
    msg.textContent = 'Loading logs...';
    const r = await api('/api/logs');
    body.replaceChildren();
    if (!r.ok) { msg.textContent = r.status === 401 ? '' : (r.data.error || 'Could not load logs.'); return; }
    const logs = r.data.logs || [];
    msg.textContent = logs.length ? '' : 'No access logs found.';
    for (const log of logs) {
        const tr = document.createElement('tr');
        tr.append(cell(log.timestamp || 'N/A'),
                  cell(badge(log.status || 'Unknown', log.status === 'Success' ? 'bg-success' : 'bg-danger')),
                  cell(`Gesture #${log.gesture_id ?? 'N/A'}`),
                  cell(log.details || ''));
        body.append(tr);
    }
}

$('refreshLogsBtn').addEventListener('click', loadLogs);

// --- settings: change password -------------------------------------------------------------------

$('passwordForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    const current = $('currentPassword').value;
    const next = $('newPassword').value;
    if (next !== $('confirmPassword').value) { alertBox($('passwordMsg'), 'New passwords do not match.'); return; }
    $('passwordBtn').disabled = true;
    const r = await postJson('/api/change-password', { current_password: current, new_password: next });
    $('passwordBtn').disabled = false;
    if (!r.ok) { alertBox($('passwordMsg'), r.data.error || `Request failed (${r.status})`); return; }
    alertBox($('passwordMsg'), r.data.message || 'Password successfully updated!', 'success');
    $('passwordForm').reset();
});

// --- users (admin; the server checks the admin flag on every call) -------------------------------

async function loadUsers() {
    const msg = $('usersMessage');
    const body = $('usersTableBody');
    const r = await api('/api/admin/users');
    body.replaceChildren();
    if (!r.ok) { msg.textContent = r.data.error || 'Could not load users.'; return; }
    msg.textContent = '';
    for (const u of r.data.users || []) {
        const tr = document.createElement('tr');
        const name = document.createElement('span');
        name.textContent = u.username;
        const who = document.createElement('div');
        who.append(name);
        if (u.is_admin) who.append(' ', badge('admin', 'bg-secondary'));
        let action = '';
        if (!u.is_admin) {
            action = document.createElement('button');
            action.className = 'btn btn-outline-danger btn-sm';
            action.textContent = 'Delete';
            action.addEventListener('click', () => deleteUser(u, action));
        }
        tr.append(cell(who), cell(u.created_at || '-'), cell(`${u.active_slots} / 3`), cell(action));
        body.append(tr);
    }
}

async function deleteUser(user, button) {
    if (!confirm(`Delete user "${user.username}"? Their signs, photos and log are removed. This cannot be undone.`)) return;
    button.disabled = true;
    const r = await postJson('/api/admin/delete-user', { user_id: user.id });
    if (!r.ok) { button.disabled = false; $('usersMessage').textContent = r.data.error || `Delete failed (${r.status})`; return; }
    await loadUsers();
    $('usersMessage').textContent = `Deleted ${r.data.deleted}.`;
}

$('refreshUsersBtn').addEventListener('click', loadUsers);

// --- start ----------------------------------------------------------------------------------------

async function start() {
    if (!(await loadStatus())) { showLogin(); return; }
    showApp();
    await route();
}

setInterval(() => { if (state.user) loadStatus(); }, 5000);  // status bar + badge, on every page
setInterval(() => { if (state.user && currentPage() === 'logs') loadLogs(); }, 10000);

start();
