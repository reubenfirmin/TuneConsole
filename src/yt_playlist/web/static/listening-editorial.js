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
        observer: null, timers: new Map(), visible: new Set(), sent: new Set(), onVisibility: null,
        init() {
            this.observer = new IntersectionObserver(entries => {
                for (const entry of entries) {
                    const id = entry.target.dataset.storyId;
                    if (entry.isIntersecting && entry.intersectionRatio >= .35) this.visible.add(id);
                    else this.visible.delete(id);
                }
                this.qualify();
            }, {threshold: [0,.35]});
            this.$el.querySelectorAll('[data-story-id]').forEach(el => this.observer.observe(el));
            this.onVisibility = () => this.qualify();
            document.addEventListener('visibilitychange', this.onVisibility);
            this.$watch('view', () => this.qualify());
        },
        qualify() {
            for (const [id,timer] of this.timers) {
                if (document.hidden || this.view !== 'home' || !this.visible.has(id)) {
                    clearTimeout(timer); this.timers.delete(id);
                }
            }
            if (document.hidden || this.view !== 'home') return;
            for (const id of this.visible) {
                if (this.sent.has(id) || this.timers.has(id)) continue;
                this.timers.set(id, setTimeout(async () => {
                    this.timers.delete(id);
                    if (document.hidden || this.view !== 'home' || !this.visible.has(id)) return;
                    // A tab switch can qualify this story again while the response is pending.
                    this.sent.add(id);
                    try {
                        const response = await fetch('/charts/listening-impressions', {method:'POST',
                            headers:{'Content-Type':'application/json'}, body:JSON.stringify({edition:edition.id,stories:[id]})});
                        if (response.ok) return;
                    } catch (_) { /* A later visible reading can retry. */ }
                    this.sent.delete(id);
                },1500));
            }
        },
        destroy() {
            this.observer?.disconnect(); this.timers.forEach(clearTimeout);
            document.removeEventListener('visibilitychange',this.onVisibility);
        },
        composition(index) {
            return window.listeningStory(edition.stories[index]);
        }
    });
})();
