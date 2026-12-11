/* Shared album membership control. An uncertain write is only ever read back. */
(() => {
  const states = new Map();
  window.albumLibrary = (browse, saved, owners, local, opportunity) => ({
    browse, saved: Boolean(saved), owners, local, opportunity, busy: false, pending: null,
    init() {
      this.apply(states.get(browse));
      if (!this.pending) {
        try { this.pending = JSON.parse(sessionStorage.getItem(this.key())); } catch (_) {}
      }
      if (this.pending && !Array.isArray(this.pending.accounts)) {
        // Upgrade a retained single-account action before checking it. Never
        // replay its mutation or replace its original account with today's main.
        this.pending.accounts = [this.pending.account];
        delete this.pending.account;
        this.remember();
      }
      if (this.pending && !this.busy) {
        this.saved = this.pending.displayed;
        this.check();
      }
    },
    key() { return 'album-library-pending:' + browse; },
    apply(state) {
      if (!state || state.browse !== browse) return;
      this.saved = state.saved;
      this.owners = state.owners;
      this.busy = state.busy;
      this.pending = state.pending;
      const row = this.$el.closest('tr[data-saved]');
      if (row) row.dataset.saved = this.saved ? '1' : '0';
    },
    publish() {
      const state = {browse, saved: this.saved, owners: this.owners,
        busy: this.busy, pending: this.pending};
      if (state.busy || state.pending) states.set(browse, state);
      else states.delete(browse);
      window.dispatchEvent(new CustomEvent('album-library-state', {detail: state}));
    },
    remember() {
      try {
        if (this.pending) sessionStorage.setItem(this.key(), JSON.stringify(this.pending));
        else sessionStorage.removeItem(this.key());
      } catch (_) {}
    },
    get disabled() {
      return Boolean(this.busy || (!this.pending && this.saved && !local &&
        this.owners.length === 1 && this.owners[0].account_id !== null && !this.owners[0].active));
    },
    get label() { return this.pending && !this.busy ? 'Check library change' : (this.saved ? 'Unsave' : 'Save'); },
    get ariaLabel() {
      if (this.pending && !this.busy) return this.label;
      if (!this.saved) return 'Save album to library';
      if (local) return 'Remove album from saved albums';
      return this.owners.length === 1 && this.owners[0].account_id !== null
        ? `Remove album from ${this.owners[0].label}'s library` : 'Remove album from library';
    },
    get title() {
      if (this.pending && !this.busy) return 'Check library change';
      if (!this.saved) return 'Save album to library';
      if (local) return 'Remove album from saved albums';
      if (this.owners.length === 1 && this.owners[0].account_id !== null) {
        const owner = this.owners[0];
        return owner.active ? `Remove from ${owner.label}'s YouTube library` : `Reconnect ${owner.label} to remove this album`;
      }
      return 'Remove album from library';
    },
    async read(params) {
      const response = await fetch('/collection/album-state?' + new URLSearchParams(params),
        {signal: AbortSignal.timeout(25000), headers: {'Accept': 'application/json'}});
      if (!response.ok) throw new Error('Unconfirmed album state');
      return response.json();
    },
    finish(result) {
      if (!['confirmed', 'rejected'].includes(result.outcome) ||
          typeof result.saved !== 'boolean' || !Array.isArray(result.owners)) return false;
      this.saved = result.saved;
      this.owners = result.owners;
      this.pending = null;
      this.remember();
      return true;
    },
    click() {
      if (this.disabled) return;
      if (this.pending) return this.check();
      return this.change();
    },
    async change() {
      if (this.busy || this.pending) return;
      const wanted = !this.saved;
      const previous = {saved: this.saved, owners: this.owners};
      let accounts = local ? [null] : this.owners.map(owner => owner.account_id);
      this.saved = wanted;
      this.busy = true;
      this.publish();
      // Saving pins the main account before the mutation is dispatched. A failed
      // preparation is safe to undo because no write has been sent.
      try {
        if (wanted && !local) {
          const prepared = await this.read({browse_id: browse});
          if (!Number.isInteger(prepared.account_id)) throw new Error('No album account');
          accounts = [prepared.account_id];
        }
      } catch (_) {
        Object.assign(this, previous, {busy: false});
        this.publish();
        return;
      }
      this.pending = {saved: wanted, accounts, displayed: this.saved, opportunity};
      this.remember();
      this.publish();
      try {
        const form = new URLSearchParams({browse_id: browse});
        if (wanted && !local) form.set('identity_id', accounts[0]);
        // Pin every removal target before dispatch, including if the page or
        // main account changes before an uncertain response can be read back.
        if (!wanted && !local) accounts.forEach(account => form.append('identity_id', account ?? ''));
        if (opportunity) form.set('opportunity_id', opportunity);
        const response = await fetch('/collection/' + (wanted ? 'save-album' : 'unsave-album'),
          {method: 'POST', body: form, signal: AbortSignal.timeout(25000),
            headers: {'Accept': 'application/json'}});
        const result = await response.json();
        if ((response.ok || response.status === 422) && this.finish(result)) {
          this.busy = false;
          this.publish();
          return;
        }
      } catch (_) {}
      this.busy = false;
      await this.check();
    },
    async check() {
      if (!this.pending || this.busy) return;
      this.busy = true;
      this.publish();
      const intent = this.pending;
      const remaining = [];
      let confirmed;
      for (const account of intent.accounts) {
        try {
          const params = {browse_id: browse, saved: intent.saved};
          if (account !== null) params.identity_id = account;
          if (intent.opportunity) params.opportunity_id = intent.opportunity;
          const result = await this.read(params);
          if (result.outcome === 'confirmed') confirmed = result;
          else remaining.push(account);
        } catch (_) { remaining.push(account); }
      }
      if (!remaining.length && confirmed) this.finish(confirmed);
      else {
        this.pending = {...intent, accounts: remaining};
        this.remember();
      }
      this.busy = false;
      this.publish();
    }
  });
})();
