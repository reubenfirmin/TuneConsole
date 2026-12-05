function mergeEditor() {
  return {
    busy: false,
    statusUrl: null,
    controller: null,
    init() {
      this.statusUrl = this.$el.dataset.mergeJob || null;
      this.resume();
    },
    isEdit(event) {
      return event.detail.requestConfig?.path.split('?')[0] === '/merge/update'
        && event.detail.requestConfig?.verb?.toLowerCase() === 'post';
    },
    start(event) {
      if (!this.isEdit(event)) return;
      if (this.busy) { event.preventDefault(); return; }
      event.detail.requestConfig.elt.dataset.writeRecovery = 'local';
      this.busy = true;
    },
    receive(event) {
      if (!this.isEdit(event)) return;
      event.detail.shouldSwap = false;
      if (event.detail.xhr.status === 202) {
        try {
          this.statusUrl = JSON.parse(event.detail.xhr.responseText).status_url;
          this.poll();
        } catch {
          this.recoverReceipt();
        }
      }
    },
    settle(event) {
      if (this.isEdit(event) && event.detail.xhr.status !== 202) this.recoverReceipt();
    },
    recoverReceipt() {
      // Recover a lost response by reading the receipt; never repeat the edit.
      this.statusUrl = '/merge/update?ids=' + encodeURIComponent(this.$el.dataset.mergeIds);
      this.poll();
    },
    async poll() {
      this.controller?.abort();
      const controller = this.controller = new AbortController();
      const signal = controller.signal;
      this.busy = true;
      try {
        while (!signal.aborted && this.$el.isConnected) {
          const response = await fetch(this.statusUrl, {signal});
          if (response.status === 202) {
            await new Promise((resolve, reject) => {
              const abort = () => { clearTimeout(timer); reject(signal.reason); };
              const timer = setTimeout(() => {
                signal.removeEventListener('abort', abort);
                resolve();
              }, 400);
              signal.addEventListener('abort', abort, {once: true});
            });
            continue;
          }
          if (!response.ok || !response.headers.get('Content-Type')?.includes('text/html'))
            throw new Error('Merge update unavailable');
          const body = await response.text();
          signal.throwIfAborted();
          if (!this.$el.isConnected) return;
          this.statusUrl = null;
          this.busy = false;
          htmx.swap(this.$el, body, {swapStyle: 'innerHTML'});
          return;
        }
      } catch (error) {
        if (signal.aborted) return;
        console.debug('Merge update reconciliation', error);
        this.statusUrl = null;
        this.busy = false;
        // Read the saved editor after a failed/expired job or interrupted poll.
        // Page recovery preserves the player and never replays the mutation.
        window.refreshHomePage?.();
      }
    },
    pause() {
      this.controller?.abort();
    },
    resume() {
      if (this.statusUrl && this.$el.isConnected) this.poll();
    },
    destroy() { this.pause(); },
  };
}
