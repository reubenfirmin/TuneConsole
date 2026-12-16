// The mounted panels are the cache for this page's date range.
window.chartTabs = ({view, range}) => ({
    view, keyOpen: false, pending: null, controller: null,
    cancel() {
        this.controller?.abort();
        this.controller = this.pending = null;
    },
    destroy() { this.cancel(); },
    restore() {
        // App navigation mounts a fresh page on history traversal.
        if (!window.navigation) this.choose(new URLSearchParams(location.search).get('view') || view, false);
    },
    async loadPanel(next) {
        const controller = this.controller = new AbortController();
        this.pending = next;
        const from = location.href;
        try {
            const query = new URLSearchParams({view: next, window: range});
            const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
            const response = await fetch('/charts/panel?' + query, {signal});
            if (!response.ok) throw new Error('Chart read failed: ' + response.status);
            const template = document.createElement('template');
            template.innerHTML = await response.text();
            if (signal.aborted || location.href !== from) return false;
            const panel = template.content.firstElementChild;
            if (panel?.dataset.chartPanel !== next) throw new Error('Unexpected chart response');
            if (window.Alpine?.mutateDom && window.Alpine?.initTree) {
                window.Alpine.mutateDom(() => this.$root.append(panel));
                window.Alpine.initTree(panel);
            } else {
                this.$root.append(panel);
            }
            window.htmx?.process(panel);
            await Promise.resolve();
            await this.$nextTick();
            if (signal.aborted || location.href !== from) return false;
            return true;
        } catch (error) {
            if (!controller.signal.aborted) console.debug('[Charts] Tab unavailable', error);
            return false;
        } finally {
            if (this.controller === controller) this.controller = this.pending = null;
        }
    },
    async choose(next, push = true) {
        if (next === this.pending) return;
        this.cancel();
        if (next === this.view) return;
        const params = new URLSearchParams(location.search);
        params.set('view', next);
        if (next !== 'home' && next !== 'analytics') {
            // Listening analytics can change the range without leaving the page.
            const selected = params.get('window');
            if (['all', '7d', '30d', '90d'].includes(selected) && selected !== range) {
                location.href = '/charts?' + params;
                return;
            }
        }
        const cached = this.$root.querySelector('[data-chart-panel="' + CSS.escape(next) + '"]');
        if (!cached && !await this.loadPanel(next)) return;
        this.view = next;
        if (push) history.pushState(null, '', '/charts?' + params);
    },
});
