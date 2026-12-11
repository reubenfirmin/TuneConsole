(() => {
  document.addEventListener('click', async event => {
    const button = event.target.closest('[data-album-share]');
    if (!button || button.disabled) return;
    const status = button.closest('.pl-headmain').querySelector('.album-share-status');
    const controller = new AbortController();
    const deadline = setTimeout(() => controller.abort(), 20000);
    button.disabled = true;
    status.textContent = 'Preparing album share…';
    try {
      const response = await fetch(button.dataset.shareUrl, {
        signal: controller.signal, credentials: 'same-origin', cache: 'no-store'
      });
      if (!response.ok) throw new Error('album share unavailable');
      const file = await response.blob();
      const url = URL.createObjectURL(file);
      const link = document.createElement('a');
      link.href = url;
      link.download = button.dataset.shareName;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      if (button.isConnected) status.textContent = 'Album share downloaded.';
    } catch (error) {
      if (button.isConnected) status.textContent = 'Couldn’t prepare a complete album share. Try again later.';
    } finally {
      clearTimeout(deadline);
      button.disabled = false;
    }
  });
})();
