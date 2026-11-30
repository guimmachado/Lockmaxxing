document.addEventListener('DOMContentLoaded', () => {
    const handPicturesContainer = document.getElementById('handPictures');
    const placeholderUrl = handPicturesContainer ? handPicturesContainer.dataset.placeholderUrl : '';

    const statusBadge = document.getElementById('systemStatusBadge');
    const usernameEl = document.getElementById('profileUsername');
    const slotsCountEl = document.getElementById('activeSlotsCount');
    const securityLevelEl = document.getElementById('securityLevelText');

    async function loadUserGestures() {
        try {
            const response = await fetch('/api/gestures');
            if (!response.ok) throw new Error('Gestures endpoint unavailable');

            const data = await response.json();
            const gestures = data.gestures || {};

            [1, 2, 3].forEach(slot => {
                const card = document.getElementById(`${slot}sign`);
                if (!card) return;
                const img = card.querySelector('img');
                const imageUrl = gestures[slot] || gestures[String(slot)];

                img.src = imageUrl ? imageUrl : placeholderUrl;
            });
        } catch (error) {
            console.warn('Could not fetch gestures from backend; keeping placeholders.', error);
        }
    }

    async function loadSystemStatus() {
        try {
            const response = await fetch('/api/status');
            if (!response.ok) throw new Error('Status endpoint unavailable');

            const data = await response.json();

            if (statusBadge) {
                const isActive = Boolean(data.system_active);
                statusBadge.className = `badge ${isActive ? 'bg-success' : 'bg-danger'} p-2`;
                statusBadge.textContent = `System Status: ${data.status_text || (isActive ? 'Active' : 'Offline')}`;
            }

            if (usernameEl && data.username) {
                usernameEl.textContent = data.username;
            }

            const active = data.active_slots ?? 0;
            const total = data.total_slots ?? 3;
            if (slotsCountEl) {
                slotsCountEl.textContent = `${active} / ${total} Slots Active`;
            }

            if (securityLevelEl) {
                if (active === total) {
                    securityLevelEl.textContent = 'High (Multi-Sign)';
                    securityLevelEl.className = 'fw-bold text-success';
                } else if (active > 0) {
                    securityLevelEl.textContent = 'Moderate (Partial)';
                    securityLevelEl.className = 'fw-bold text-primary';
                } else {
                    securityLevelEl.textContent = 'Unconfigured';
                    securityLevelEl.className = 'fw-bold text-warning';
                }
            }
        } catch (error) {
            console.warn('Could not fetch system status; using offline fallback.', error);
            if (statusBadge) {
                statusBadge.className = 'badge bg-warning text-dark p-2';
                statusBadge.textContent = 'System Status: Offline Preview';
            }
        }
    }

    loadUserGestures();
    loadSystemStatus();
});