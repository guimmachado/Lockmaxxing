// Lockmaxxing API client for the frontend: copy to app/static/js/api.js and load it
// before the other scripts in every template:
//   <script src="{{ url_for('static', filename='js/api.js') }}"></script>
//
// Then replace  fetch('/api/...', options)  with  apiFetch('/api/...', options).

// Address of the API on AWS (printed by `python tools/clusterctl.py deploy-web`).
// For a local API (`python -m webapi` in backend/), use 'http://localhost:8000'.
const API_BASE = 'https://REPLACE-ME.execute-api.us-east-1.amazonaws.com';

// 401 from these means "wrong password", not "logged out".
const NO_LOGIN_REDIRECT = ['/api/login', '/api/register', '/api/change-password'];

async function apiFetch(path, options = {}) {
    // credentials: 'include' sends the login cookie to the API (another origin).
    const response = await fetch(API_BASE + path, { credentials: 'include', ...options });
    if (response.status === 401 && !NO_LOGIN_REDIRECT.includes(path)) {
        window.location.href = '/login';
    }
    return response;
}

// The error message from a failed response, e.g. "No hand was detected in the photo...".
async function apiError(response) {
    const data = await response.json().catch(() => ({}));
    return data.error || `Request failed (${response.status})`;
}
