/* Draw prepared listening data. The caller supplies playable or preview artwork. */
window.tcStories = (() => {
    const {escape:esc, tip, columnLayout} = window.tcSeries;
    const dayMs = 86400000;
    const day = value => new Date(value + 'T00:00:00Z').getTime();
    const dateLabel = (value, year=false) => new Date(day(value)).toLocaleDateString(undefined, {month:'short',day:'numeric',...(year ? {year:'numeric'} : {}),timeZone:'UTC'});
    const color = i => `var(--rose-${[2,5,8,3,6,9,0][i%7]})`;
    const plays = n => `${n} ${n === 1 ? 'play' : 'plays'}`;
    const peakCount = rows => Math.max(1, ...rows.flatMap(row => Object.values(row.counts)));
    const repeat = (length, draw) => Array.from({length}, (_, i) => draw(i)).join('');

    function calendar(since, until) {
        const start = day(since);
        const length = Math.max(1, Math.round((day(until) - start) / dayMs));
        return Array.from({length}, (_, i) => new Date(start + i * dayMs).toISOString().slice(0, 10));
    }

    function endDates(days, y, left = 60, year = false) {
        return `<text class="le-svg-date" x="${left}" y="${y}">${esc(dateLabel(days[0], year))}</text>` +
            `<text class="le-svg-date" x="660" y="${y}" text-anchor="end">${esc(dateLabel(days.at(-1), year))}</text>`;
    }

    function legend(entries) {
        const items = entries.map(([label, value, ink], i) =>
            `<span style="--le-ink:${ink ?? color(i)}"><i></i>${esc(label)} <b>${esc(value)}</b></span>`);
        return `<div class="le-format-key">${items.join('')}</div>`;
    }

    function miniPlayer(thumbnail, row, x, y, context = '') {
        const art = row && thumbnail(row, 'le-song-play', context);
        if (!art) return '';
        return `<foreignObject class="le-song-sleeve" x="${x}" y="${y + 28/3}" width="56" height="${112/3}">` +
            `<div xmlns="http://www.w3.org/1999/xhtml">${art}</div></foreignObject>`;
    }

    // Midpoint controls preserve each daily value without overshooting a band.
    const curve = points => points.map(([x,y],i) => {
        if(!i) return `M${x},${y}`;
        const [px,py]=points[i-1], middle=(px+x)/2;
        return `C${middle},${py} ${middle},${y} ${x},${y}`;
    }).join('');

    function wovenStreams(days, bands, observations) {
        const total = bands.reduce((n, b) => n + b.seconds, 0);
        const observed = new Map(observations.map(row => [row.day, row]));
        const daily = days.map(d => bands.map(b => observed.get(d)?.[b.key] || 0));
        const totals = daily.map(values => values.reduce((a, b) => a + b, 0));
        const maximum = Math.max(1, ...totals);
        const guides = repeat(5, i => `<path class="le-weave-line" d="M${60 + i * 150} 30V450"/>`);
        const percent = b => Math.round(b.seconds / total * 100) + '%';
        const layers = bands.map((band, i) => {
            const points = daily.map((values, j) => {
                const above = values.slice(0, i).reduce((a, b) => a + b, 0);
                return {
                    x:60 + j / Math.max(1, days.length - 1) * 600,
                    top:240 - totals[j] / maximum * 190 + above / maximum * 380,
                    height:values[i] / maximum * 380,
                };
            });
            const top = curve(points.map(p => [p.x, p.top]));
            const bottom = curve(points.map(p => [p.x, p.top + p.height]).reverse());
            const outline = top + bottom.replace(/^M/, 'L') + 'Z';
            const threads = repeat(13, j => {
                const path = curve(points.map(p => [p.x, p.top + p.height * j / 12]));
                return `<path class="le-weave-thread" d="${path}"/>`;
            });
            const detail = `${band.name}: ${Math.round(band.seconds / 60)} minutes, ${percent(band)} of recorded time`;
            return `<g class="le-weave-layer" style="--le-ink:${color(i)}" ${tip(detail)}>` +
                `<path class="le-weave" d="${outline}"/>${threads}<path class="le-weave-edge" d="${top}"/></g>`;
        }).join('');
        return '<svg class="le-engraving" viewBox="0 0 720 510" role="img" aria-label="Listening time woven into bands, one band per format">' +
            guides + layers + endDates(days, 480) + '</svg>' + legend(bands.map(b => [b.name, percent(b)]));
    }

    const polar = (radius,angle) => [360+radius*Math.cos(angle*Math.PI/180),360+radius*Math.sin(angle*Math.PI/180)];
    const arc = (radius,start,end) => {
        const a=polar(radius,start),b=polar(radius,end);
        return `M${a}A${radius},${radius} 0 ${end-start>180 ? 1 : 0} 1 ${b}`;
    };

    function orbitMark(radius, start, end, thickness, single, ink, detail) {
        const ribs = single ? repeat(9, i => {
            const r = radius - thickness / 2 + (i + 1) * thickness / 10;
            return `<path class="le-orbit-rib" d="${arc(r, start, end)}"/>`;
        }) : '';
        const echoes = repeat(3, i =>
            `<path class="le-orbit-echo" d="${arc(radius + thickness / 2 + (i + 1) * 5, start, end)}"/>`);
        return `<g style="--le-ink:${ink}" ${tip(detail)}>` +
            `<path class="le-orbit-arc" stroke-width="${thickness}" d="${arc(radius, start, end)}"/>${ribs}${echoes}</g>`;
    }

    function returnOrbit(days, subjects, {value, label, thumbnail}) {
        const single = subjects.length === 1;
        const maximum = peakCount(subjects);
        const slot = 330 / days.length;
        const angle = position => -255 + position * slot;
        const guides = repeat(12, i => `<path class="le-orbit-guide" d="${arc(155 + i * 9, -255, 75)}"/>`);
        const ticks = repeat(days.length, i => {
            const mid = angle(i + .5);
            return `<path class="le-orbit-tick" d="M${polar(271, mid)}L${polar(278, mid)}"/>`;
        });
        const marks = subjects.map((row, i) => {
            const radius = single ? 210 : 170 + i * 20;
            return Object.entries(row.counts).map(([d, n], j) => {
                const position = (day(d) - day(days[0])) / dayMs;
                if (position < 0 || position >= days.length) return '';
                const thickness = single ? 12 + 60 * n / maximum : 4 + 12 * n / maximum;
                return orbitMark(radius, angle(position + .12), angle(position + .88), thickness,
                    single, color(single ? j : i), `${row.name}, ${dateLabel(d)}: ${plays(n)}`);
            }).join('');
        }).join('');
        const players = single ? days.map((d, j) => {
            if (!subjects[0].counts[d]) return '';
            const [x, y] = polar(312, angle(j + .5));
            return miniPlayer(thumbnail, subjects[0].songs?.[d], x - 28, y - 28, dateLabel(d));
        }).join('') : '';
        const key = single ? '' : '<div class="le-subject-key">' + subjects.map((r, i) =>
            `<span style="--le-ink:${color(i)}"><i></i>${thumbnail(r, 'le-mini-play')}${esc(r.name)}</span>`
        ).join('') + '</div>';
        const description = `${value} ${label}. Arcs show the days you listened during this period.`;
        return `<svg viewBox="0 0 720 720" role="group" aria-label="${esc(description)}">${guides}${ticks}${marks}${players}` +
            `<text class="le-orbit-number" x="360" y="370" text-anchor="middle">${esc(value)}</text>` +
            `<text class="le-orbit-label" x="360" y="410" text-anchor="middle">${esc(label)}</text>` +
            `<text class="le-svg-date" x="286" y="642" text-anchor="middle">${esc(dateLabel(days[0]))}</text>` +
            `<text class="le-svg-date" x="434" y="642" text-anchor="middle">${esc(dateLabel(days.at(-1)))}</text></svg>` + key;
    }

    function decisionEngraving(days, song, {heart, decisionDay, thumbnail}) {
        const shape = heart ?
            'M360 433C319 396 156 296 156 194C156 89 300 66 360 168C420 66 564 89 564 194C564 296 401 396 360 433Z' :
            'M205 252C205 42 515 42 515 252V328L454 365V443H266V365L205 328ZM268 226V286H326V226ZM394 226V286H452V226ZM340 329H380L360 296Z';
        const x = d => 60 + ((day(d) - day(days[0])) / dayMs + .5) / days.length * 600;
        const crossYear = days[0].slice(0, 4) !== days.at(-1).slice(0, 4);
        const layers = repeat(22, i => `<path class="le-choice-shape" d="${shape}" fill-rule="evenodd" ` +
            `transform="translate(360 260) scale(${.24 + i * .036}) translate(-360 -260)"/>`);
        const bubbles = Object.entries(song?.counts || {}).map(([d, n]) =>
            `<circle class="le-score-note" data-listening-day="${esc(d)}" cx="${x(d)}" cy="495" ` +
            `r="${4 + Math.sqrt(n) * 3}" ${tip(`${dateLabel(d, true)}: ${plays(n)}`)}/>`).join('');
        const decision = heart && decisionDay ?
            `<g data-decision-day="${esc(decisionDay)}" ${tip(`${dateLabel(decisionDay, true)}: Heart`)}>` +
            `<svg x="${x(decisionDay) - 12}" y="459" width="24" height="24" viewBox="0 0 24 24" aria-hidden="true">` +
            '<path fill="var(--le-ink)" d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z"/></svg></g>' : '';
        return `<svg viewBox="0 0 720 570" style="--le-ink:${heart ? 'var(--danger)' : 'var(--accent-2)'}" role="group" ` +
            `aria-label="${heart ? 'A heart' : 'A skull'}, with plays and the dated rating marked along the bottom">` +
            `<path class="le-choice-halo" d="${shape}" fill-rule="evenodd"/><g class="le-engraving">${layers}</g>` +
            miniPlayer(thumbnail, song, 332, 225) + '<path class="le-orbit-guide" d="M60 495H660"/>' +
            bubbles + decision + endDates(days, 540, 60, crossYear) + '</svg>';
    }

    function songThreads(days, rows, thumbnail) {
        const height = rows.length * 110 + 30, maximum = peakCount(rows);
        const x = j => 134 + (j + .5) / days.length * 526;
        const songs = rows.map((row, i) => {
            const baseline = 90 + i * 110;
            const values = days.map(d => row.counts[d] || 0);
            const points = values.map((n, j) => [x(j), baseline - n / maximum * 36]);
            const edge = curve(points);
            const area = edge + `L${x(days.length - 1)},${baseline}L${x(0)},${baseline}Z`;
            const threads = repeat(9, j => {
                const path = curve(points.map(([px, py]) => [px, baseline + (py - baseline) * (j + 1) / 10]));
                return `<path class="le-thread" d="${path}"/>`;
            });
            const notes = values.map((n, j) => n ?
                `<circle class="le-score-note" cx="${points[j][0]}" cy="${points[j][1]}" r="4" ` +
                `${tip(`${row.name}, ${dateLabel(days[j])}: ${plays(n)}`)}/>` : '').join('');
            const label = row.name.length > 38 ? row.name.slice(0, 37) + '…' : row.name;
            return `<g class="le-song-thread" style="--le-ink:${color(i)}">` +
                miniPlayer(thumbnail, row, 60, baseline - 140/3) +
                `<text class="le-svg-name" x="134" y="${baseline - 50}">${esc(label)}</text>` +
                `<path class="le-thread-fill" d="${area}"/>${threads}<path class="le-thread-edge" d="${edge}"/>${notes}</g>`;
        }).join('');
        return `<svg class="le-engraving" viewBox="0 0 720 ${height}" role="group" ` +
            'aria-label="Songs drawn as lines over time, with taller rises for more plays">' +
            songs + endDates(days, height - 5, 134) + '</svg>';
    }

    function dailyColumns(days, rows, series, {bottom, height, dateY, offset}) {
        const observed = new Map(rows.map(row => [row.day, row]));
        const peak = Math.max(1, ...rows.flatMap(row => series.map(([key]) => row[key])));
        const step = Math.ceil(peak / 4);
        const plot = columnLayout(days.length, step * 4, {bottom, height, left:60, groups:series.length});
        const grid = repeat(5, i => {
            const y = plot.y(i * step);
            return `<path class="le-orbit-guide" d="M60 ${y}H660"/>` +
                `<text class="le-svg-count" x="48" y="${y + 5}" text-anchor="end">${i * step}</text>`;
        });
        const dates = days.map((d, i) => (i % 3 === 0 && i < days.length - 2) || i === days.length - 1 ?
            `<text class="le-svg-date" x="${plot.x(i + offset)}" y="${dateY}" text-anchor="middle">${esc(dateLabel(d))}</text>` : ''
        ).join('');
        return {observed, plot, grid, dates};
    }

    function discoveryBars(days, rows) {
        const series = [['new_tracks', 'plays', 'Songs'], ['new_artists', 'artist_plays', 'Artists']];
        const {observed, plot, grid, dates} = dailyColumns(days, rows, series,
            {bottom:190, height:160, dateY:225, offset:.5});
        const bars = days.map((d, i) => {
            const row = observed.get(d);
            return series.map(([field, denominator, label], s) => {
                const count = row?.[field] || 0, total = row?.[denominator] || 0;
                const rate = total ? Math.round(100 * count / total) : null;
                const context = total ? `${total} plays${s ? ' with known artists' : ''} (${rate}%)` : 'no qualifying plays';
                const detail = `${dateLabel(d)}: ${count} ${label.toLowerCase()} first recorded; ${context}` +
                    (s ? `; ${row?.plays || 0} total plays` : '');
                const x = plot.x(i, s + .5);
                return `<g class="le-count-day" style="--le-ink:${color(s)}" ${tip(detail)}>` +
                    `<rect class="le-count-target" x="${x}" y="30" width="${plot.bar}" height="160"/>` +
                    `<rect class="le-count-bar" x="${x}" y="${plot.y(count)}" width="${plot.width}" height="${plot.height(count)}"/></g>`;
            }).join('');
        }).join('');
        return '<svg viewBox="0 0 720 240" role="group" aria-label="Songs and artists first appearing in your recorded listening history, counted by day.">' +
            '<text class="le-svg-count" x="60" y="18">Count</text>' + grid + bars + dates + '</svg>' +
            legend(series.map(([field,,label]) => [label, rows.reduce((n, row) => n + row[field], 0)]));
    }

    function ratingBars(days, rows, kinds, counts) {
        const {observed, plot, grid, dates} = dailyColumns(days, rows, kinds,
            {bottom:280, height:220, dateY:320, offset:.4});
        const bars = kinds.map(([kind, label], i) => days.map((d, j) => {
            const n = observed.get(d)?.[kind] || 0;
            if (!n) return '';
            return `<rect x="${plot.x(j, i)}" y="${plot.y(n)}" width="${plot.width}" height="${plot.height(n)}" ` +
                `fill="${color(i)}" ${tip(`${dateLabel(d)}: ${n} ${label.toLowerCase()}`)}/>`;
        }).join('')).join('');
        return '<svg viewBox="0 0 720 360" role="group" aria-label="Ratings and skips by date. Unrates count only when the song stays unrated afterward.">' +
            '<text class="le-svg-count" x="60" y="30">Actions</text>' + grid + bars + dates + '</svg>' +
            legend(kinds.map(([key, label]) => [label, counts[key]]));
    }

    function genreShares(genres, counts) {
        const rows = genres.map((g, i) => {
            const y = 70 + i * 72;
            const width = 300 * g.hearts / Math.max(1, g.hearts + g.skulls);
            const label = g.name.length > 14 ? g.name.slice(0, 13) + '…' : g.name;
            const detail = `${g.name}: ${g.hearts} retained hearts, ${g.skulls} retained skulls (${Math.round(width / 3)}% hearts)`;
            return `<g ${tip(detail)}><text class="le-svg-name" x="36" y="${y + 10}">${esc(label)}</text>` +
                `<rect class="le-rating-heart" x="260" y="${y - 8}" width="${width}" height="24"/>` +
                `<rect class="le-rating-skull" x="${260 + width}" y="${y - 8}" width="${300 - width}" height="24"/>` +
                `<text class="le-svg-count" x="700" y="${y + 9}" text-anchor="end">${g.hearts} / ${g.skulls}</text></g>`;
        }).join('');
        return `<svg viewBox="0 0 720 ${110 + genres.length * 72}" role="group" ` +
            'aria-label="Current heart and skull proportions within each genre, with exact counts. These ratings have no known action dates.">' +
            '<text class="le-svg-count" x="260" y="30">Share of ratings</text>' +
            '<text class="le-svg-count" x="700" y="30" text-anchor="end">Counts</text>' + rows +
            `<text class="le-svg-date" x="36" y="${90 + genres.length * 72}">Current ratings · no action dates</text></svg>` +
            legend([['Hearts', counts.hearts], ['Skulls', counts.skulls]]);
    }

    function startingShares(counts, stat) {
        const total = counts.liked + counts.not_liked + counts.unknown;
        const bands = [['Already hearted', counts.liked, color(0)], ['Known, not hearted', counts.not_liked, color(1)],
            ['Unknown at start', counts.unknown, 'var(--border-strong)']];
        let left = 60;
        const bars = bands.map(([label, n, ink]) => {
            const x = left, width = 600 * n / total;
            left += width;
            return `<rect x="${x}" y="240" width="${width}" height="62" fill="${ink}" ` +
                `${tip(`${label}: ${n} of ${total} recorded plays`)}/>`;
        }).join('');
        return `<svg viewBox="0 0 720 430" role="group" aria-label="${esc(stat)}% already hearted among plays with known starting ratings. ` +
            `${counts.unknown} of ${total} plays have unknown starting ratings.">` +
            `<text class="le-orbit-number" x="360" y="150" text-anchor="middle">${esc(stat)}%</text>` +
            '<text class="le-orbit-label" x="360" y="190" text-anchor="middle">of known starting ratings</text>' +
            bars + '</svg>' + legend(bands);
    }

    return {calendar, wovenStreams, returnOrbit, decisionEngraving, songThreads,
        discoveryBars, ratingBars, genreShares, startingShares};
})();
