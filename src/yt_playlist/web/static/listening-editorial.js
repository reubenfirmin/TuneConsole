/* Choose story content and track qualified exposure. This surface never fetches history. */
(() => {
    const songThumbnail = (row,css,context='') => {
        if (!row.video_id) return '';
        const fallback='https://i.ytimg.com/vi/'+encodeURIComponent(row.video_id)+'/hqdefault.jpg';
        const node=window.trackThumbnail({...row, thumbnail:row.thumbnail || fallback}, css);
        const image=node.querySelector('img');
        image.dataset.fallback=fallback;
        image.setAttribute('onerror','if(this.src !== this.dataset.fallback) this.src=this.dataset.fallback; else this.remove()');
        node.querySelector('.pl-play').setAttribute('aria-label',
            `Play ${row.name} by ${row.artist}${context ? ` (${context})` : ''} on YouTube Music`);
        return node.outerHTML;
    };

    function retainedGenres(all, counts) {
        const known = all.filter(g => g.name && !g.combined)
            .sort((a, b) => b.hearts - a.hearts || a.name.localeCompare(b.name));
        const genres = known.slice(0, 6);
        const contrast = known.filter(g => g.hearts + g.skulls >= 8 && g.skulls > g.hearts)
            .sort((a, b) => b.skulls / (b.hearts + b.skulls) - a.skulls / (a.hearts + a.skulls))[0];
        if (contrast && !genres.includes(contrast)) genres.push(contrast);
        const remainder = all.filter(g => !genres.includes(g));
        if (remainder.length) genres.push({
            name:'Other genres / untagged',
            hearts:remainder.reduce((n, g) => n + g.hearts, 0),
            skulls:remainder.reduce((n, g) => n + g.skulls, 0),
        });
        if (!genres.length) genres.push({name:'All retained ratings', ...counts});
        return genres;
    }

    window.listeningStory = (story, thumbnail = songThumbnail) => {
        const charts = window.tcStories;
        const counts = story.rating_counts;
        if (story.visual === 'rating_genres') {
            return charts.genreShares(retainedGenres(story.rating_genres || [], counts), counts);
        }
        if (story.visual === 'rating_share') return charts.startingShares(counts, story.stat);

        const days = charts.calendar(story.since, story.until);
        if (story.visual === 'discovery') return charts.discoveryBars(days, story.discovery_days);
        if (story.visual === 'rating_actions') {
            const kinds = [['hearts', 'Hearts'], ['skulls', 'Skulls'], ['clears', 'Unrates'], ['skips', 'Skips']]
                .filter(([key]) => key in counts);
            return charts.ratingBars(days, story.rating_days, kinds, counts);
        }
        if (story.visual === 'formats') return charts.wovenStreams(days, story.bands, story.band_days || []);
        if (story.visual === 'returns') {
            const subjects = story.timeline.slice(0, 5);
            const active = new Set(subjects.flatMap(r => Object.keys(r.counts))).size;
            return charts.returnOrbit(days, subjects, {
                value:story.stat ?? active, label:story.stat_label || 'days you listened', thumbnail,
            });
        }
        if (story.visual === 'decisions') {
            const heart = story.decision ? story.decision === 'heart' : !story.title.includes('line drawn');
            return charts.decisionEngraving(days, story.timeline[0], {heart, decisionDay:story.decision_day, thumbnail});
        }
        return charts.songThreads(days, story.timeline, thumbnail);
    };

    window.listeningEditorial = edition => ({
        observer: null, timers: new Map(), visible: new Set(), sent: new Set(), pending: new Set(),
        flushTimer: null, flushing: false, destroyed: false, onVisibility: null,
        init() {
            this.observer = new IntersectionObserver(entries => {
                for (const entry of entries) {
                    const id = entry.target.dataset.storyId;
                    if (entry.isIntersecting && entry.intersectionRatio >= .35) this.visible.add(id);
                    else this.visible.delete(id);
                }
                this.qualify();
            }, {threshold: [0,.35]});
            this.$nextTick(() => {
                if (!this.destroyed && this.observer) {
                    this.$el.querySelectorAll('[data-story-id]').forEach(el => this.observer.observe(el));
                }
            });
            this.onVisibility = () => this.qualify();
            document.addEventListener('visibilitychange', this.onVisibility);
            this.$watch('view', () => this.qualify());
        },
        storyVisible(id) {
            const el = this.$el?.querySelector('[data-story-id="' + CSS.escape(id) + '"]');
            if (!el || !el.isConnected) return false;
            const rect = el.getBoundingClientRect();
            if (rect.width <= 0 || rect.height <= 0) return false;
            const ix = Math.max(0, Math.min(rect.right, window.innerWidth) - Math.max(rect.left, 0));
            const iy = Math.max(0, Math.min(rect.bottom, window.innerHeight) - Math.max(rect.top, 0));
            return (ix * iy) / (rect.width * rect.height) >= .35;
        },
        clearPending() {
            clearTimeout(this.flushTimer); this.flushTimer = null;
            for (const id of this.pending) this.sent.delete(id);
            this.pending.clear();
        },
        flushImpressions() {
            clearTimeout(this.flushTimer); this.flushTimer = null;
            if (this.destroyed || this.flushing || document.hidden || this.view !== 'home' || !this.pending.size) return;
            const batch = Array.from(this.pending).filter(id => this.visible.has(id) && this.storyVisible(id));
            for (const id of this.pending) {
                if (!this.visible.has(id) || !this.storyVisible(id)) this.sent.delete(id);
            }
            this.pending.clear();
            if (!batch.length) return;
            this.flushing = true;
            fetch('/charts/listening-impressions', {
                method:'POST', headers:{'Content-Type':'application/json'},
                body:JSON.stringify({edition:edition.id, stories:batch}),
            }).then(response => {
                if (!response.ok) throw new Error('Impression write rejected');
            }).catch(() => {
                for (const id of batch) this.sent.delete(id);
            }).finally(() => {
                this.flushing = false;
                if (!this.destroyed && !document.hidden && this.view === 'home' && this.pending.size && !this.flushTimer) {
                    this.flushTimer = setTimeout(() => this.flushImpressions(), 50);
                }
            });
        },
        qualify() {
            for (const [id,timer] of this.timers) {
                if (document.hidden || this.view !== 'home' || !this.visible.has(id)) {
                    clearTimeout(timer); this.timers.delete(id);
                }
            }
            if (document.hidden || this.view !== 'home') {
                this.clearPending();
                return;
            }
            for (const id of this.visible) {
                if (this.sent.has(id) || this.timers.has(id)) continue;
                this.timers.set(id, setTimeout(() => {
                    this.timers.delete(id);
                    if (this.destroyed || document.hidden || this.view !== 'home' || !this.visible.has(id)) return;
                    if (!this.storyVisible(id)) {
                        this.visible.delete(id);
                        return;
                    }
                    // A tab switch can qualify this story again while the response is pending.
                    this.sent.add(id);
                    this.pending.add(id);
                    if (!this.flushTimer && !this.flushing) {
                        this.flushTimer = setTimeout(() => this.flushImpressions(), 50);
                    }
                },1500));
            }
        },
        destroy() {
            this.destroyed = true;
            this.observer?.disconnect(); this.timers.forEach(clearTimeout);
            clearTimeout(this.flushTimer); this.pending.clear();
            document.removeEventListener('visibilitychange',this.onVisibility);
        },
        composition(index) {
            return window.listeningStory(edition.stories[index]);
        }
    });
})();
