/* Drawing only. Callers supply ordered bins, comparable series and labels. */
window.tcSeries = (() => {
    const escape = value => String(value).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    const tip = description => `tabindex="0" aria-label="${escape(description)}" data-tip="${escape(JSON.stringify({text:description}))}"`;
    const quarters = [0, .25, .5, .75, 1];
    const periodX = (i, length) => length === 1 ? 300 : i / (length - 1) * 600;
    const discoveryY = (value, maximum) => 81 - value / maximum * 68;

    function historyAxis(series) {
        if (!series.length) return [];
        const long = series.at(-1).day.slice(0, 4) !== series[0].day.slice(0, 4);
        return quarters.map(f => {
            const i = Math.round(f * (series.length - 1));
            const label = new Date(series[i].day + 'T00:00:00Z').toLocaleDateString(undefined,
                {month:'short', ...(long ? {year:'2-digit'} : {day:'numeric'}), timeZone:'UTC'});
            return {i, x:f * 100, label};
        }).filter((tick, i, all) => !i || all[i - 1].i !== tick.i);
    }

    // Null splits the stroke and the fill. An observed zero stays on the line.
    function lineArea(values, baseline, y) {
        let path = '', area = '', segment = [];
        function finish() {
            if (!segment.length) return;
            const line = segment.map(({x,y}, i) => (i ? ' L' : 'M') + x + ',' + y).join('');
            const first = segment[0], last = segment.at(-1);
            path += segment.length === 1 ? `M${first.x},${baseline} L${first.x},${first.y}` : line;
            area += line + ` L${last.x},${baseline} L${first.x},${baseline} Z`;
            segment = [];
        }
        values.forEach((value, i) => {
            if (value == null) finish();
            else segment.push({x:periodX(i, values.length), y:y(value)});
        });
        finish();
        return {path, area};
    }

    function alignedSparks(rows, height = 38) {
        const maximum = rows.reduce((peak, row) => row.values.reduce((n, v) => Math.max(n, v), peak), 1);
        const y = value => height - value / maximum * (height - 3);
        const plots = rows.map(row => {
            // A single complete bin fills the strip, unlike an isolated Discovery sample.
            const values = row.values.length === 1 ? [row.values[0], row.values[0]] : row.values;
            return {...row, ...lineArea(values, height, y)};
        });
        return {maximum, plots};
    }

    function discoveryLines(series, curves) {
        const maximum = series.reduce((peak, bin) => Math.max(peak, bin.new_tracks, bin.new_artists), 1);
        return curves.map(curve => {
            const values = series.map(bin => bin[curve.denominator] > 0 ? bin[curve.field] : null);
            const geometry = lineArea(values, 81, value => discoveryY(value, maximum));
            return {...curve, ...geometry, point:{known:false, y:81}, maximum};
        });
    }

    // A single count and a stack occupy the same time slot. Grouped columns
    // divide that slot between series, reserving space for the gap.
    function columnLayout(length, maximum, {bottom = 158, height = 132, left = 0, groups = 0} = {}) {
        const slot = 600 / Math.max(length, 1);
        const bar = slot / (groups + 1);
        const width = groups ? bar - 1 : Math.max(.5, bar - .7);
        return {
            slot, bar, width,
            x: (index, group = 0) => left + index * slot + group * bar,
            y: count => bottom - count / maximum * height,
            height: count => count / maximum * height,
        };
    }

    function countBars(values) {
        const plot = columnLayout(values.length, values.reduce((peak, v) => Math.max(peak, v), 1));
        return values.map((value, i) => value ?
            `<rect class="lp-total-bar" x="${plot.x(i)}" y="${plot.y(value)}" width="${plot.width}" height="${plot.height(value)}"/>` : '').join('');
    }

    function stackedBars(series, describe) {
        const plot = columnLayout(series.length, series.reduce((peak, bin) => Math.max(peak, bin.rated), 1));
        return series.map((bin, i) => {
            if (!bin.rated) return '';
            const rect = (kind, top, count) =>
                `<rect class="lp-feedback-${kind}" x="${plot.x(i)}" y="${plot.y(top)}" width="${plot.width}" height="${plot.height(count)}"/>`;
            return `<g ${tip(describe(bin))}>${rect('liked', bin.liked, bin.liked)}${rect('known', bin.rated, bin.rated - bin.liked)}</g>`;
        }).join('');
    }

    function cohortGrid(cohort, count) {
        const bandLabel = band => band.end === null ? `${count(band.start)}+` :
            band.start === band.end ? count(band.start) : `${count(band.start)}–${count(band.end)}`;
        const maximum = Math.max(0, ...cohort.rows.flatMap(row => row.cells));
        return '<span class="lp-return-corner">Repeat listens</span>'+
            cohort.columns.map(column=>`<span class="lp-return-column">${bandLabel(column)}</span>`).join('')+
            cohort.rows.map(row=>`<span class="lp-return-row">${bandLabel(row)}</span>`+row.cells.map((value,i)=>{
                const column=cohort.columns[i];
                const description=`By day ${count(column.end)} after first listen · ${bandLabel(row)} repeat listens · ${count(value)} songs of ${count(column.observed)} observed this long`;
                const ink=value ? 12+Math.sqrt(value/maximum)*68 : 0;
                return `<span class="lp-return-cell${value ? ' is-populated' : ''}" style="--lp-cell-ink:${ink}%" ${tip(description)}>${count(value)}</span>`;
            }).join('')).join('')+
            '<span class="lp-return-corner lp-return-observed">Songs observed</span>'+
            cohort.columns.map(column=>`<span class="lp-return-observed">${count(column.observed)}</span>`).join('');
    }

    function stemTimeline(entries) {
      if (!entries.length) return '';
      const first = entries[0][0], last = entries.at(-1)[0];
      const length = Math.round((last - first) / 86400000) + 1;
      const slot = 880 / length;
      const maximum = Math.max(...entries.map(([, times]) => times.length));
      const top = maximum <= 4 ? maximum : Math.ceil(maximum / 4) * 4;
      const x = day => 60 + ((day - first) / 86400000 + .5) * slot;
      const label = day => new Date(day).toLocaleDateString(undefined,
        {year: 'numeric', month: 'short', day: 'numeric', timeZone: 'UTC'});
      const ticks = [...new Set(quarters.map(f => Math.round(f * (length - 1))))];
      const grid = [...new Set([0, Math.round(top / 2), top])].map(count => {
        const y = 180 - count / top * 150;
        return `<line class="track-history-grid" x1="60" x2="940" y1="${y}" y2="${y}"/>` +
          `<text class="track-history-axis" x="46" y="${y + 4}" text-anchor="end">${count}</text>`;
      }).join('');
      const marks = entries.map(([day, times], index) => {
        const center = x(day), y = 180 - times.length / top * 150;
        // Split the whole plot at adjacent dates' midpoints: hovering a gap
        // selects its nearest recorded day, even across years of sparse history.
        const left = index ? (x(entries[index - 1][0]) + center) / 2 : 60;
        const right = index + 1 < entries.length ? (center + x(entries[index + 1][0])) / 2 : 940;
        const dates = times.sort((a, b) => a - b).map(at => at.toLocaleString(undefined,
          {year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit'}));
        const description = `${times.length} ${times.length === 1 ? 'listen' : 'listens'} · ${dates.join('; ')}`;
        return `<g class="track-history-day" tabindex="0" aria-label="${escape(description)}" ` +
          `data-day="${new Date(day).toISOString().slice(0, 10)}" data-count="${times.length}" ` +
          `data-tip="${escape(JSON.stringify({text: description}))}">` +
          `<rect class="track-history-hit" x="${left}" y="25" width="${right - left}" height="155"/>` +
          `<line class="track-history-stem" x1="${center}" x2="${center}" y1="${y}" y2="180"/>` +
          `<circle class="track-history-point" cx="${center}" cy="${y}" r="5"/></g>`;
      }).join('');
      const axis = ticks.map((offset, index) => {
        const day = first + offset * 86400000;
        const anchor = ticks.length === 1 ? 'middle' : index === 0 ? 'start' : index === ticks.length - 1 ? 'end' : 'middle';
        return `<text class="track-history-axis" x="${x(day)}" y="210" text-anchor="${anchor}">${escape(label(day))}</text>`;
      }).join('');
      return `<svg viewBox="0 0 1000 230" role="group" aria-label="Listening history by date">${grid}${marks}${axis}</svg>`;
    }

    return {escape, tip, historyAxis, periodX, discoveryY, alignedSparks, discoveryLines,
        columnLayout, countBars, stackedBars, cohortGrid, stemTimeline};
})();
