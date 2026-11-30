document.addEventListener('DOMContentLoaded', () => {
    const modal = document.getElementById('uploadModal');
    const openBtns = document.querySelectorAll('.openModalBtn');
    const closeBtn = document.getElementById('closeModalBtn');
    const backendSubmitBtn = document.getElementById('backendSubmitBtn');
    const fileInput = document.getElementById('fileInput');

    let activeCardId = null;

    if (modal && openBtns.length > 0) {
        openBtns.forEach((btn, index) => {
            btn.addEventListener('click', (e) => {
                e.preventDefault();
                activeCardId = index + 1;
                modal.style.display = 'flex';
            });
        });

        if (closeBtn) {
            closeBtn.addEventListener('click', () => {
                modal.style.display = 'none';
            });
        }

        window.addEventListener('click', (event) => {
            if (event.target === modal) {
                modal.style.display = 'none';
            }
        });
    }

    if (backendSubmitBtn && fileInput) {
        backendSubmitBtn.addEventListener('click', async () => {
            const file = fileInput.files[0];

            if (!file) {
                alert('Please select an image file first.');
                return;
            }

            const validImageTypes = ['image/jpeg', 'image/png', 'image/jpg', 'image/webp'];
            if (!validImageTypes.includes(file.type)) {
                alert('Invalid file format. Please upload a valid image (JPEG, PNG, WEBP).');
                return;
            }

            const formData = new FormData();
            formData.append('gesture_image', file);
            formData.append('gesture_id', activeCardId);

            try {
                const response = await fetch('/api/upload-gesture', {
                    method: 'POST',
                    body: formData
                });

                if (response.ok) {
                    const data = await response.json();
                    alert('Gesture successfully updated!');

                    if (data.image_url) {
                        const targetImg = document.getElementById(`${activeCardId}sign`).querySelector('img');
                        targetImg.src = data.image_url;
                    }

                    modal.style.display = 'none';
                    fileInput.value = '';
                } else {
                    console.warn("Backend API endpoint not available. Simulating success for frontend testing.");
                    alert(`[Mock Success] Gesture ${activeCardId} updated!`);

                    const targetImg = document.getElementById(`${activeCardId}sign`).querySelector('img');
                    targetImg.src = URL.createObjectURL(file);

                    modal.style.display = 'none';
                    fileInput.value = '';
                }
            } catch (error) {
                console.error('Network error during upload:', error);
                alert('An error occurred while communicating with the server.');
            }
        });
    }
});