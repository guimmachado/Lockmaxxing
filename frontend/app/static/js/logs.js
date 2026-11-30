document.addEventListener('DOMContentLoaded', () => {
    const logsTableBody = document.getElementById('logsTableBody');
    const logsMessage = document.getElementById('logsMessage');
    const refreshBtn = document.getElementById('refreshLogsBtn');

    async function fetchLogs() {
        logsMessage.textContent = 'Loading logs...';
        logsTableBody.innerHTML = '';

        try {
            const response = await fetch('/api/logs');
            if (response.ok) {
                const data = await response.json();
                renderLogs(data.logs || []);
            } else {
                console.warn("Backend logs endpoint unavailable. Using fallback logs.");
                renderFallbackLogs();
            }
        } catch (error) {
            console.error('Network error fetching logs:', error);
            renderFallbackLogs();
        }
    }

    function renderLogs(logsArray) {
        if (!logsArray || logsArray.length === 0) {
            logsMessage.textContent = 'No access logs found.';
            return;
        }

        logsMessage.textContent = '';
        logsArray.forEach(log => {
            const tr = document.createElement('tr');

            const badgeClass = log.status === 'Success' ? 'bg-success' : 'bg-danger';

            tr.innerHTML = `
                <td>${log.timestamp || 'N/A'}</td>
                <td><span class="badge ${badgeClass}">${log.status || 'Unknown'}</span></td>
                <td>Gesture #${log.gesture_id || 'N/A'}</td>
                <td>${log.details || 'Standard verification'}</td>
            `;
            logsTableBody.appendChild(tr);
        });
    }

    function renderFallbackLogs() {
        // Safe mock fallback data to prevent crash
        const mockLogs = [
            { timestamp: '2026-06-06 14:32:10', status: 'Success', gesture_id: 1, details: 'Matched slot 1' },
            { timestamp: '2026-06-06 12:15:04', status: 'Failed', gesture_id: 2, details: 'Confidence score too low' },
            { timestamp: '2026-06-05 09:00:22', status: 'Success', gesture_id: 3, details: 'Matched slot 3' }
        ];
        renderLogs(mockLogs);
        logsMessage.textContent = '(Running on offline mock data preview)';
    }

    if (refreshBtn) {
        refreshBtn.addEventListener('click', fetchLogs);
    }

    // Initial fetch on load
    fetchLogs();
});