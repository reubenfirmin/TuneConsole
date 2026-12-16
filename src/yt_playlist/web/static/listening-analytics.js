/* The main thread only lays out the already aggregated chart geometry. */
(() => {
    const source = new URL(document.currentScript.src, document.baseURI);
    const workerURL = new URL('listening-analytics-worker.js', source);
    workerURL.search = source.search;
    const charts = window.tcSeries;
    window.listeningAnalytics = (mode, initialWindow = '90d') => ({
        mode, window: initialWindow, period: 'auto', overlay: 'artist', measure: 'counts',
        onPop: null, onVisibility: null, onLeave: null,
        status: 'loading', busy: false, result: null, discovery: [], marks: [],
        histories: [], active: null, axis: [], discoveryAxis: [], scale: 1, totalMarkup: '',
        discoveryActive: null, discoveryX: 0, discoveryDetail: '',
        returnMarkup: '', returnColumns: 0,
        detail: '', error: '', request: 0, worker: null, timer: null, controller: null, alive: true,
        retryDelay: 1000, lastLoadedAt: 0, needsDraw: false,
        init() {
            this.readURL();
            this.onPop = () => { this.readURL(); if(this.visible()) this.update(false); };
            this.onVisibility = () => {
                if (!this.visible()) { this.pause(); return; }
                if (this.worker && this.result) {
                    if (this.needsDraw) {
                        this.needsDraw = false;
                        this.draw();
                    }
                    const age = Date.now() - this.lastLoadedAt;
                    if (age >= 120000) this.load(true);
                    else this.scheduleLoad(Math.max(1000, 120000 - age));
                } else if (this.worker && this.busy) {
                    return;
                } else {
                    this.load(Boolean(this.worker));
                }
            };
            this.onLeave = () => this.suspend();
            window.addEventListener('popstate',this.onPop);
            window.addEventListener('app-page-leaving',this.onLeave);
            document.addEventListener('visibilitychange',this.onVisibility);
            this.$watch('view', value => value === 'analytics' ? this.load() : this.suspend());
            if (this.visible()) this.load();
        },
        destroy() {
            this.alive = false;
            this.suspend();
            window.removeEventListener('popstate',this.onPop);
            window.removeEventListener('app-page-leaving',this.onLeave);
            document.removeEventListener('visibilitychange',this.onVisibility);
        },
        visible() { return this.alive && !document.hidden && this.view === 'analytics'; },
        pause() {
            clearTimeout(this.timer);
            this.timer = null;
            this.controller?.abort();
            this.controller = null;
        },
        suspend() {
            this.pause();
            this.worker?.terminate();
            this.worker = null;
            this.busy = false;
            this.lastLoadedAt = 0;
            this.retryDelay = 1000;
            this.needsDraw = false;
            ++this.request;
        },
        readURL() {
            const params=new URLSearchParams(location.search);
            this.period=params.get('period') || 'auto'; this.overlay=params.get('overlay') || 'artist';
            this.measure=params.get('measure') || 'counts';
            const selected=params.get('window') || initialWindow;
            this.window=['7d','30d','90d','all'].includes(selected) ? selected : initialWindow;
        },
        filters() { return { window: this.window, period: this.period, overlay: this.overlay, measure: this.measure, mode }; },
        queryURL(filters) {
            const params=new URLSearchParams({view:'analytics'});
            for(const [key,value] of Object.entries(filters)) {
                if(key==='mode' || value === '' || value === false) continue;
                for(const item of Array.isArray(value) ? value : [value]) params.append(key,item);
            }
            return '/charts?'+params;
        },
        scheduleLoad(delay) {
            clearTimeout(this.timer);
            this.timer = setTimeout(() => {
                this.timer = null;
                this.load(true);
            }, delay);
        },
        deferRead(transient = true) {
            if (this.status !== 'error') this.status = this.result ? 'ready' : 'waiting';
            this.scheduleLoad(transient ? this.retryDelay : 120000);
            if (transient) this.retryDelay = Math.min(this.retryDelay * 2, 30000);
        },
        async load(refresh = false) {
            if (!this.visible() || this.controller || (this.worker && !refresh)) return;
            clearTimeout(this.timer);
            this.timer = null;
            const controller = this.controller = new AbortController();
            try {
                const response = await fetch('/charts/listening-data', { signal: controller.signal });
                if (!this.visible() || controller.signal.aborted) return;
                if (response.status === 202) {
                    this.retryDelay = 1000;
                    this.status = 'preparing';
                    this.scheduleLoad(5000);
                    return;
                }
                if (!response.ok) throw Object.assign(new Error('Listening data read failed'), {status: response.status});
                const encoded = await response.text();
                if (!this.visible() || controller.signal.aborted) return;
                if (!this.worker) {
                    const worker = this.worker = new Worker(workerURL);
                    worker.onmessage = event => {
                        if (!this.alive || this.view !== 'analytics' || event.data.id !== this.request) return;
                        this.busy = false;
                        if (event.data.unavailable) {
                            if (this.visible()) this.deferRead();
                            return;
                        }
                        if (event.data.error) { this.status = 'error'; this.error = event.data.error; return; }
                        this.retryDelay = 1000;
                        this.result = event.data.result; this.status = 'ready';
                        if (this.visible()) { this.needsDraw = false; this.draw(); }
                        else { this.needsDraw = true; }
                    };
                    worker.onerror = error => {
                        if (this.worker !== worker || !this.alive || this.view !== 'analytics') return;
                        console.debug('[Listening analytics] chart worker unavailable', error);
                        worker.terminate(); this.worker = null; this.busy = false; this.needsDraw = false;
                        if (this.visible()) this.deferRead();
                    };
                }
                this.worker.postMessage({ id: ++this.request, encoded, filters: this.filters() });
                this.busy = true;
                this.lastLoadedAt = Date.now();
                this.scheduleLoad(120000);
            } catch (error) {
                if (!this.visible() || controller.signal.aborted || error.name === 'AbortError') return;
                console.debug('[Listening analytics] data read unavailable', error);
                this.deferRead(!error.status || error.status >= 500 || error.status === 429);
            } finally {
                if (this.controller === controller) this.controller = null;
            }
        },
        update(push = true) {
            this.detail = '';
            this.clearDiscovery();
            this.status=this.result ? 'ready' : 'loading'; this.error='';
            if (this.worker) { this.busy = true; this.worker.postMessage({ id: ++this.request, filters: this.filters() }); }
            else if(!this.timer) this.load();
            if (push) history.pushState(null,'',this.queryURL(this.filters()));
        },
        reset() { this.window=initialWindow;
            this.period='auto'; this.measure='counts'; this.overlay='artist'; this.update(); },
        count(value) { return Math.round(value || 0).toLocaleString(); },
        duration(seconds) { return seconds >= 3600 ? (seconds/3600).toFixed(1) + ' h' :
            seconds > 0 && seconds < 60 ? Math.round(seconds) + ' s' : Math.round(seconds/60) + ' min'; },
        dateLabel(day) { return new Date(day + 'T00:00:00Z').toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' }); },
        selectPeriod(index) { this.active = index; this.detail = this.marks[index]?.description || ''; },
        inspect(event) {
            const bounds = event.currentTarget.getBoundingClientRect();
            this.selectPeriod(Math.max(0, Math.min(this.marks.length-1,
                Math.round((event.clientX-bounds.left)/bounds.width*(this.marks.length-1)))));
        },
        inspectKey(event) {
            const amount = event.key === 'ArrowLeft' ? -1 : event.key === 'ArrowRight' ? 1 : 0;
            if (amount) { event.preventDefault(); this.selectPeriod(Math.max(0,Math.min(this.marks.length-1,(this.active ?? 0)+amount))); }
        },
        clearDiscovery() { this.discoveryActive = null; this.discoveryDetail = ''; },
        selectDiscovery(index) {
            const series = this.result.discovery.series;
            if (!series.length) { this.clearDiscovery(); return; }
            const i = Math.max(0, Math.min(series.length - 1, index)), bin = series[i];
            this.discoveryActive = i;
            this.discoveryX = charts.periodX(i, series.length);
            const counts = this.discovery.map(curve => {
                const known = bin[curve.denominator] > 0, value = bin[curve.field];
                curve.point = {known, y: charts.discoveryY(value, curve.maximum)};
                return `${known ? this.count(value) : '—'} new ${curve.unit}${value === 1 && known ? '' : 's'}`;
            });
            this.discoveryDetail = [this.dateLabel(bin.day), ...counts].join(' · ');
        },
        inspectDiscovery(event) {
            const box = event.currentTarget.getBoundingClientRect();
            // The viewBox includes three units of padding at either end.
            const x = ((event.clientX - box.left) / box.width * 606 - 3) / 600;
            this.selectDiscovery(Math.round(x * (this.result.discovery.series.length - 1)));
        },
        inspectDiscoveryKey(event) {
            const amount = event.key === 'ArrowLeft' ? -1 : event.key === 'ArrowRight' ? 1 : 0;
            if (amount) {
                event.preventDefault();
                this.selectDiscovery((this.discoveryActive ?? 0) + amount);
            }
        },
        leaveDiscovery(event) {
            if (event.currentTarget !== document.activeElement) this.clearDiscovery();
        },
        draw() {
            const original = this.result.series;
            this.clearDiscovery();
            if (!original.length) {
                this.histories = []; this.marks = []; this.axis = []; this.discoveryAxis = [];
                this.discovery = []; this.totalMarkup = ''; this.returnColumns = 0; this.returnMarkup = '';
                this.active = null;
                return;
            }
            const metric = this.result.historyMetric;
            this.marks = original.map(bin => ({ ...bin,
                description: `${this.dateLabel(bin.day)} · ${this.count(bin.plays)} plays · ${this.count(bin.sightings)} daily history entries · ${this.count(bin.new_tracks)} songs and ${this.count(bin.new_artists)} artists with a first recorded listen` }));
            const sparks = charts.alignedSparks(this.result.overlays);
            this.scale = sparks.maximum;
            this.histories = sparks.plots.map(row => ({...row,
                color:'var(--rose-'+([...row.name].reduce((v,c)=>v+c.codePointAt(0),0)%10)+')'}));
            this.totalMarkup = charts.countBars(original.map(bin => bin[metric]));
            this.axis = charts.historyAxis(original);

            const {discovery, cohorts} = this.result;
            this.discoveryAxis = charts.historyAxis(discovery.series);
            const curves = [
                {key:'tracks', name:'New songs heard', unit:'song', field:'new_tracks', denominator:'plays'},
                {key:'artists', name:'New artists heard', unit:'artist', field:'new_artists', denominator:'artist_plays'}
            ].filter(curve => this.result.modules.discovery && discovery.total[curve.denominator] > 0);
            this.discovery = charts.discoveryLines(discovery.series, curves);
            this.returnColumns = cohorts.columns.length;
            this.returnMarkup = charts.cohortGrid(cohorts, this.count);
            this.active=null;
        }
    });
    window.listeningFeedback = result => ({
        result, feedbackMarkup:'', feedbackHistories:[], axis:[],
        count(value) { return Math.round(value || 0).toLocaleString(); },
        percent(a,b) { return b ? Math.round(a/b*100)+'%' : '—'; },
        init() {
            const {series, total} = result;
            this.feedbackMarkup = total.rated ? charts.stackedBars(series, bin => {
                const day = new Date(bin.day + 'T00:00:00Z').toLocaleDateString(undefined,
                    {month:'short', day:'numeric', year:'numeric', timeZone:'UTC'});
                return `${day} · ${this.count(bin.liked)} already liked · ${this.count(bin.rated-bin.liked)} not liked`;
            }) : '';
            const rows = ['hearts', 'skulls'].map(key => ({
                key, total:total[key], values:series.map(bin => bin[key])
            }));
            this.feedbackHistories = charts.alignedSparks(rows, 32).plots;
            this.axis = charts.historyAxis(series);
        }
    });
})();
