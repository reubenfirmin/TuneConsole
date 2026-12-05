/* All aggregation, parsing and partition caching stays off the UI thread. */
'use strict';
const metrics = ['plays','sightings','new_tracks','new_artists','artist_plays','liked','rated','seconds','hearts','skulls','recent_discoveries','clears','skips','discovery_tracks','discovery_artists'];
const empty = () => Object.fromEntries(metrics.map(k => [k,0]));
const date = day => new Date(day + 'T00:00:00Z');
const stamp = d => d.toISOString().slice(0,10);
const shift = (day,n) => { const d=date(day); d.setUTCDate(d.getUTCDate()+n); return stamp(d); };
class SelectionError extends RangeError {}
function bucket(day,period) {
    const d=date(day);
    if (period === 'month') d.setUTCDate(1);
    if (period === 'week') d.setUTCDate(d.getUTCDate()-(d.getUTCDay()+6)%7);
    return stamp(d);
}
function range(data,filters) {
    const n={'7d':7,'30d':30,'90d':90}[filters.window];
    return {start:n ? shift(data.today,1-n) : null,end:shift(data.today,1)};
}
function grouping(start,end,requested) {
    const span=Math.max(0,(date(end)-date(start))/86400000);
    return ['day','week','month'].includes(requested) ? requested : span>1260 ? 'month' : span>180 ? 'week' : 'day';
}
function seriesFor(start,end,period,buckets) {
    const series=[], cursor=date(bucket(start,period)), last=bucket(shift(end,-1),period);
    while(stamp(cursor)<=last && series.length<12000) {
        const key=stamp(cursor); series.push(buckets.get(key) || {day:key,...empty()});
        if(period === 'month') cursor.setUTCMonth(cursor.getUTCMonth()+1);
        else cursor.setUTCDate(cursor.getUTCDate()+(period === 'week' ? 7 : 1));
    }
    if(stamp(cursor)<=last) throw new SelectionError('This selection has more than 12,000 periods. Choose a shorter range or a wider grouping.');
    return series;
}
function repeatGrid(subjects) {
    const introduced=subjects.length, maxAge=Math.max(0,...subjects.map(c=>c.age));
    const ends=[0,3,7,14,30,90,180,365].filter(n=>n<maxAge);
    ends.push(maxAge);
    const columns=ends.map((end,i)=>({end,start:i ? ends[i-1]+1 : 0,observed:0}));
    const counts=columns.map(column=>{
        const values=new Map();
        for(const song of subjects) {
            // A song younger than this endpoint has no outcome yet. It must
            // never inflate the zero-repeat row for a future observation age.
            if(song.age<column.end) continue;
            column.observed++;
            const repeats=song.repeats.reduce((n,[day,count])=>n+(day<=column.end ? count : 0),0);
            values.set(repeats,(values.get(repeats) || 0)+1);
        }
        return values;
    });
    const maximum=Math.max(0,...counts.flatMap(values=>[...values.keys()]));
    const bands=[{start:0,end:0},{start:1,end:1}];
    for(let start=2;start<=maximum;start*=2) {
        bands.push({start,end:start===64 ? null : start*2-1});
        if(start===64) break;
    }
    const rows=bands.filter(band=>band.start<=maximum).map(band=>({...band,
        cells:counts.map(values=>[...values].reduce((n,[repeats,count])=>n+(repeats>=band.start && (band.end===null || repeats<=band.end) ? count : 0),0))}));
    return {introduced,columns,rows};
}
function summarize(data,filters) {
    const bounds=range(data,filters), catalog=data.catalog || {};
    const selected=[];
    const total=empty();
    let earliest=data.today;
    for (const row of data.rows) {
        const r=Object.fromEntries(data.columns.map((k,i)=>[k,row[i]]));
        for (const k of metrics) r[k]=Number(r[k]) || 0;
        const aid=String(r.artist_id || r.artist || '@unknown'), name=r.artist || 'Unknown artist';
        if (r.day >= bounds.end || r.day > data.today) continue;
        if (bounds.start && r.day < bounds.start) continue;
        earliest=r.day < earliest ? r.day : earliest;
        selected.push({...r,aid,name});
        for (const k of metrics) total[k]+=r[k];
    }
    const period=grouping(bounds.start || earliest,bounds.end,filters.period);
    const buckets=new Map(), groups=new Map();
    const bin = key => ({day:key,...empty()});
    const historyMetric=!total.plays && total.sightings ? 'sightings' : 'plays';
    const measure=['minutes','share'].includes(filters.measure) ? filters.measure : 'counts';
    for (const r of selected) {
        const key=bucket(r.day,period);
        if (!buckets.has(key)) buckets.set(key,bin(key));
        const b=buckets.get(key);
        for (const k of metrics) b[k]+=r[k];
        const group=filters.overlay === 'genre' ? r.genre || 'Unknown' : r.aid;
        if (!groups.has(group)) groups.set(group,{id:group,name:filters.overlay === 'genre' ? r.genre || 'Unknown' : r.name,bins:{},...empty()});
        const g=groups.get(group);
        for (const k of metrics) g[k]+=r[k];
        g.bins[key]=(g.bins[key] || 0)+(measure === 'minutes' ? r.seconds/60 : r[historyMetric]);
    }
    const series=seriesFor(bounds.start || earliest,bounds.end,period,buckets);
    const overlays=[...groups.values()].filter(g=>measure === 'minutes' ? g.seconds : g[historyMetric])
        .sort((a,b)=>(measure === 'minutes' ? b.seconds-a.seconds : b[historyMetric]-a[historyMetric]) || a.name.localeCompare(b.name)).slice(0,30)
        .map(g=>({...g,count:measure === 'minutes' ? g.seconds/60 : g[historyMetric],values:series.map(s=>{
            const value=g.bins[s.day] || 0;
            return measure === 'share' ? (s[historyMetric] ? value/s[historyMetric]*100 : 0) : value;
        })}));
    const discoveryTotal=empty(), discoveryBins=new Map();
    const discoveryStart=bounds.start && bounds.start>data.discovery_start ? bounds.start : data.discovery_start || data.today;
    const discoveryPeriod=grouping(discoveryStart,bounds.end,filters.period);
    for(const row of selected) {
        if(row.day<discoveryStart) continue;
        const key=bucket(row.day,discoveryPeriod);
        if(!discoveryBins.has(key)) discoveryBins.set(key,bin(key));
        const sourced={...row,new_tracks:row.discovery_tracks,new_artists:row.discovery_artists};
        for(const metric of metrics) {discoveryTotal[metric]+=sourced[metric]; discoveryBins.get(key)[metric]+=sourced[metric];}
    }
    const discovery={start:discoveryStart,period:discoveryPeriod,total:discoveryTotal,
        series:seriesFor(discoveryStart,bounds.end,discoveryPeriod,discoveryBins)};
    const populated=Object.values(total).some(Boolean);
    // The two introduction curves and this grid share Discovery provenance.
    // Full-life repeat counts travel with the first-listen partition, so a
    // selected introduction period still includes subsequent listening.
    const cohortSubjects=[...new Set(selected.filter(r=>r.discovery_tracks).map(r=>r.track))]
        .map(key=>catalog[key]?.cohort).filter(c=>Array.isArray(c?.repeats));
    const cohorts=repeatGrid(cohortSubjects);
    return {total,retained:data.retained || {hearts:0,skulls:0},series,overlays,period,historyMetric,measure,cohorts,discovery,available:populated,
        modules:{activity:!!(total.plays || total.sightings || total.seconds),discovery:!!discoveryTotal.new_tracks,
            feedback:!!(total.hearts || total.skulls || total.clears || total.rated)},
        start:bounds.start || earliest,end:bounds.end,
        timezone:data.timezone || 'UTC',builtAt:data.built_at,today:data.today};
}
let manifest, pending;
const cache=new Map(); let bytes=0;
async function prepared(filters,signal) {
    const bounds=range(manifest,filters);
    const start=bounds.start;
    const chunks=manifest.chunks.filter(c=>(!start || c.until>=start) && c.from<bounds.end);
    const data={...manifest,rows:[],catalog:{}};
    for(const chunk of chunks) {
        signal.throwIfAborted();
        let item=cache.get(chunk.key);
        if(!item) {
            const deadline=AbortSignal.any([signal,AbortSignal.timeout(20000)]);
            const response=await fetch('/charts/listening-chunk/'+chunk.key, {signal:deadline});
            if(!response.ok) throw new Error('Listening chunk read failed: '+response.status);
            const encoded=await response.text();
            deadline.throwIfAborted();
            item={data:JSON.parse(encoded),bytes:encoded.length*2};
            if(item.bytes>1048576) throw new Error('Oversized listening partition');
            cache.set(chunk.key,item); bytes+=item.bytes;
        } else { cache.delete(chunk.key); cache.set(chunk.key,item); }
        data.rows.push(...item.data.rows); Object.assign(data.catalog,item.data.catalog);
        while(bytes>8*1024*1024 && cache.size>1) {
            const key=cache.keys().next().value; bytes-=cache.get(key).bytes; cache.delete(key);
        }
    }
    return summarize(data,filters);
}
if(typeof self!=='undefined') self.onmessage=async event=>{
    pending?.abort();
    const controller=pending=new AbortController(), signal=controller.signal;
    const {id,encoded,filters}=event.data;
    try {
        if(encoded) manifest=JSON.parse(encoded);
        if(!manifest || manifest.schema!==2) throw new Error('Unsupported listening data');
        const result=await prepared(filters,signal);
        if(!signal.aborted) self.postMessage({id,result});
    } catch(error) {
        if(signal.aborted) return;
        if(error instanceof SelectionError) self.postMessage({id,error:error.message});
        else {
            console.debug('[Listening analytics] chart read unavailable',error);
            self.postMessage({id,unavailable:true});
        }
    } finally {
        if(pending===controller) pending=null;
    }
};
if(typeof module!=='undefined') module.exports={summarize,range};
