/* The main thread only lays out the already aggregated chart geometry. */
(() => {
    const workerURL = new URL('listening-analytics-worker.js', document.currentScript.src);
    workerURL.search = new URL(document.currentScript.src).search;
    const escape = value => String(value).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    const tip = description => `tabindex="0" aria-label="${escape(description)}" data-tip="${escape(JSON.stringify({text:description}))}"`;
    const spark = (values, maximum, height=38) => {
        const v = values.length === 1 ? [values[0],values[0]] : values;
        const xy = v.map((value,i) => [i/(v.length-1)*600,height-value/maximum*(height-3)]);
        const path = xy.map((p,i)=>(i?' L':'M')+p[0]+','+p[1]).join('');
        return {path,area:path+' L600,'+height+' L0,'+height+' Z'};
    };
    const historyAxis = series => {
        const long = series.at(-1).day.slice(0,4) !== series[0].day.slice(0,4);
        return [0,.25,.5,.75,1].map(f => {
            const i=Math.round(f*(series.length-1));
            const label=new Date(series[i].day+'T00:00:00Z').toLocaleDateString(undefined,
                {month:'short',...(long ? {year:'2-digit'} : {day:'numeric'}),timeZone:'UTC'});
            return {i,x:f*100,label};
        }).filter((item,i,all)=>all.findIndex(v=>v.i===item.i)===i);
    };
    window.listeningAnalytics = (mode, initialWindow = '90d') => ({
        mode, window: initialWindow, period: 'auto', overlay: 'artist', measure: 'counts',
        onPop: null, onVisibility: null, onLeave: null,
        status: 'loading', busy: false, result: null, discovery: [], marks: [],
        histories: [], active: null, axis: [], discoveryAxis: [], scale: 1, totalMarkup: '',
        discoveryActive: null, discoveryX: 0, discoveryDetail: '',
        returnMarkup: '', returnColumns: 0, returnMaximum: 0,
        detail: '', error: '', request: 0, worker: null, timer: null, controller: null, alive: true,
        retryDelay: 1000,
        init() {
            this.readURL();
            this.onPop = () => { this.readURL(); if(this.visible()) this.update(false); };
            this.onVisibility = () => this.visible() ? this.load(true) : this.suspend();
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
        suspend() {
            clearTimeout(this.timer);
            this.timer = null;
            this.controller?.abort();
            this.controller = null;
            this.worker?.terminate();
            this.worker = null;
            this.busy = false;
            this.retryDelay = 1000;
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
                        if (!this.visible() || event.data.id !== this.request) return;
                        this.busy = false;
                        if (event.data.unavailable) { this.deferRead(); return; }
                        if (event.data.error) { this.status = 'error'; this.error = event.data.error; return; }
                        this.retryDelay = 1000;
                        this.result = event.data.result; this.status = 'ready'; this.draw();
                    };
                    worker.onerror = error => {
                        if (this.worker !== worker || !this.visible()) return;
                        console.debug('[Listening analytics] chart worker unavailable', error);
                        worker.terminate(); this.worker = null; this.busy = false;
                        this.deferRead();
                    };
                }
                this.worker.postMessage({ id: ++this.request, encoded, filters: this.filters() });
                this.busy = true;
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
            this.discoveryX = series.length === 1 ? 300 : i / (series.length - 1) * 600;
            const counts = this.discovery.map(curve => {
                const known = bin[curve.denominator] > 0, value = bin[curve.field];
                curve.point = {known, y: 81 - value / curve.maximum * 68};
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
            if(!original.length) { this.histories=[]; this.marks=[]; this.axis=[]; this.discoveryAxis=[]; this.discovery=[]; this.totalMarkup=''; this.returns=[]; this.returnMarkup=''; return; }
            const metric = this.result.historyMetric;
            this.marks = original.map(bin => ({ ...bin,
                description: `${this.dateLabel(bin.day)} · ${this.count(bin.plays)} plays · ${this.count(bin.sightings)} daily history entries · ${this.count(bin.new_tracks)} songs and ${this.count(bin.new_artists)} artists with a first recorded listen` }));
            // Aligned small multiples use the same time axis and the same scale
            // within each family. No interpolation invents activity between bins.
            this.scale = this.result.overlays.reduce((maximum,o)=>o.values.reduce((n,v)=>Math.max(n,v),maximum),1);
            this.histories = this.result.overlays.map(o => ({...o, ...spark(o.values,this.scale),
                color:'var(--rose-'+([...o.name].reduce((v,c)=>v+c.codePointAt(0),0)%10)+')',
                last:o.values.at(-1) }));
            const totalMax = Math.max(1,...original.map(bin=>bin[metric]));
            this.totalMarkup = original.map((bin,i)=>bin[metric] ? `<rect class="lp-total-bar" x="${i*600/original.length}" y="${158-bin[metric]/totalMax*132}" width="${Math.max(.5,600/original.length-.7)}" height="${bin[metric]/totalMax*132}"/>` : '').join('');
            this.axis=historyAxis(original);
            const discoverySeries=this.result.discovery.series;
            this.discoveryAxis=historyAxis(discoverySeries);
            const discoveryMax = Math.max(1, ...discoverySeries.flatMap(bin=>[bin.new_tracks,bin.new_artists]));
            this.discovery = [{key:'tracks',name:'New songs heard',unit:'song',field:'new_tracks',denominator:'plays'},
                {key:'artists',name:'New artists heard',unit:'artist',field:'new_artists',denominator:'artist_plays'}]
                .filter(v=>this.result.modules.discovery && this.result.discovery.total[v.denominator]>0).map(v=>{
                    let path='', area='', segment=[];
                    const finish = () => {
                        if (!segment.length) return;
                        const line = segment.map((point,i)=>(i?' L':'M')+point.x+','+point.y).join('');
                        const first = segment[0], last = segment.at(-1);
                        // A lone observed period still has a visible mark, but
                        // never connects across periods without observations.
                        path += segment.length === 1 ? `M${first.x},81 L${first.x},${first.y}` : line;
                        area += line + ` L${last.x},81 L${first.x},81 Z`;
                        segment=[];
                    };
                    discoverySeries.forEach((bin,i)=>{
                        if (bin[v.denominator]>0) segment.push({
                            x:discoverySeries.length===1 ? 300 : i/(discoverySeries.length-1)*600,
                            y:81-bin[v.field]/discoveryMax*68});
                        else finish();
                    });
                    finish();
                    return {...v,path,area,point:{known:false,y:81},maximum:discoveryMax,total:this.result.discovery.total[v.field]};
                });
            const cohort=this.result.cohorts;
            const bandLabel=band=>band.end===null ? `${this.count(band.start)}+` : band.start===band.end ? this.count(band.start) : `${this.count(band.start)}–${this.count(band.end)}`;
            this.returnColumns=cohort.columns.length;
            this.returnMaximum=Math.max(0,...cohort.rows.flatMap(row=>row.cells));
            this.returnMarkup='<span class="lp-return-corner">Repeat listens</span>'+
                cohort.columns.map(column=>`<span class="lp-return-column">${bandLabel(column)}</span>`).join('')+
                cohort.rows.map(row=>`<span class="lp-return-row">${bandLabel(row)}</span>`+row.cells.map((value,i)=>{
                    const column=cohort.columns[i];
                    const description=`By day ${this.count(column.end)} after first listen · ${bandLabel(row)} repeat listens · ${this.count(value)} songs of ${this.count(column.observed)} observed this long`;
                    const ink=value ? 12+Math.sqrt(value/this.returnMaximum)*68 : 0;
                    return `<span class="lp-return-cell${value ? ' is-populated' : ''}" style="--lp-cell-ink:${ink}%" ${tip(description)}>${this.count(value)}</span>`;
                }).join('')).join('')+
                '<span class="lp-return-corner lp-return-observed">Songs observed</span>'+
                cohort.columns.map(column=>`<span class="lp-return-observed">${this.count(column.observed)}</span>`).join('');
            this.active=null;
        }
    });
    window.listeningFeedback = result => ({
        result, feedbackMarkup:'', feedbackHistories:[], axis:[],
        count(value) { return Math.round(value || 0).toLocaleString(); },
        percent(a,b) { return b ? Math.round(a/b*100)+'%' : '—'; },
        init() {
            const original=result.series, ymax=Math.max(1,...original.map(bin=>bin.rated));
            const width=600/original.length, factor=132/ymax, bottom=158;
            this.feedbackMarkup=result.total.rated ? original.map((bin,i)=>{
                if(!bin.rated) return '';
                const day=new Date(bin.day+'T00:00:00Z').toLocaleDateString(undefined,
                    {month:'short',day:'numeric',year:'numeric',timeZone:'UTC'});
                const description=`${day} · ${this.count(bin.liked)} already liked · ${this.count(bin.rated-bin.liked)} not liked`;
                return `<g ${tip(description)}><rect class="lp-feedback-liked" x="${i*width}" y="${bottom-bin.liked*factor}" width="${Math.max(.5,width-.7)}" height="${bin.liked*factor}"/><rect class="lp-feedback-known" x="${i*width}" y="${bottom-bin.rated*factor}" width="${Math.max(.5,width-.7)}" height="${(bin.rated-bin.liked)*factor}"/></g>`;
            }).join('') : '';
            const maximum=Math.max(1,...original.flatMap(bin=>[bin.hearts,bin.skulls]));
            this.feedbackHistories=['hearts','skulls'].map(key=>({key,total:result.total[key],
                ...spark(original.map(bin=>bin[key]),maximum,32)}));
            this.axis=historyAxis(original);
        }
    });
})();
