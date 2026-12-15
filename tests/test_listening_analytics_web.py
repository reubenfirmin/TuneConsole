"""Prepared analytics routes and the browser worker's range/display contract."""
import pathlib
import subprocess
import json

from fastapi.testclient import TestClient
import pytest

from yt_playlist.repos import recommendation_impressions
from yt_playlist.web.app import create_app
from yt_playlist.composition.playback_feedback import drain
from yt_playlist.rec.listening_calculations import feedback_chart


@pytest.fixture(autouse=True)
def listening_enabled(monkeypatch):
    monkeypatch.setenv('YT_PLAYLIST_LISTENING_CHARTS', '1')


@pytest.mark.parametrize('path',['/charts?view=analytics&window=7d','/charts','/charts?view=home'])
def test_listening_pages_do_not_scan_legacy_charts(store, monkeypatch,path):
    def forbidden(*args, **kwargs):
        raise AssertionError('analytics requested foreground history aggregation')
    monkeypatch.setattr(store.charts, 'history_bounds', forbidden)
    monkeypatch.setattr(store.charts, 'top_tracks', forbidden)
    import json
    store.listening_analytics.publish(json.dumps({'available':True,'id':'edition','stories':[]}),1,'listening_edition')
    with TestClient(create_app(store, lambda: {})) as client:
        response = client.get(path)
        assert response.status_code == 200
        assert 'listening-analytics.js' in response.text
        if path.startswith('/charts?view=analytics'):
            assert 'listeningAnalytics(\'charts\',' in response.text
        else:
            assert 'listeningAnalytics(\'charts\',' not in response.text
            panel = client.get('/charts/panel?view=analytics')
            assert panel.status_code == 200
            assert 'listeningAnalytics(\'charts\',' in panel.text


def test_editorial_exposure_is_queued_only_for_current_edition_stories(store, monkeypatch):
    import json
    store.listening_analytics.publish(json.dumps({'id':'current','stories':[{'id':'lead'},{'id':'support'}]}),1,'listening_edition')
    app = create_app(store, lambda: {})
    monkeypatch.setattr(app.state.ctx, '_apply_observations', lambda: None)
    with TestClient(app,base_url='http://127.0.0.1') as client:
        assert client.post('/charts/listening-impressions',json={'edition':'old','stories':['lead']}).status_code==204
        assert client.post('/charts/listening-impressions',json={'edition':'current','stories':['unknown']}).status_code==204
        assert not store.choice_capture.pending()
        assert client.post('/charts/listening-impressions',json={'edition':'current','stories':['lead','support','unknown']}).status_code==204
        assert store.choice_capture.pending() == 1
        assert set(store.choice_capture.next()['body']['data']['signatures']) == {'lead','hero:lead','support'}
        assert not recommendation_impressions.counts(store.conn, recommendation_impressions.EDITORIAL)
        assert app.state.ctx.work.command(drain, store) == 1
        assert len(recommendation_impressions.counts(store.conn, recommendation_impressions.EDITORIAL)) == 3
        assert client.post('/charts/listening-impressions',json={'edition':'current','stories':[1]}).status_code==400


def test_worker_calendar_boundaries_and_removed_filters():
    worker = pathlib.Path(__file__).parents[1] / 'src/yt_playlist/web/static/listening-analytics-worker.js'
    result = subprocess.run(['node', '-e', r"""
const assert = require('node:assert/strict');
const {summarize} = require(process.argv[1]);
const columns = ['day','artist','genre','format','plays','sightings','new_tracks','new_artists','artist_plays','liked','rated','seconds','hearts','skulls'];
const data = {schema:1,today:'2026-10-24',built_at:10,columns,rows:[
 ['2026-09-01','A','Techno','mixes',10,2,1,1,10,0,0,300,4,0],
 ['2026-10-17','A','Techno','mixes',3,0,0,0,3,1,2,60,0,0],
 ['2026-10-18','A','Techno','mixes',4,0,0,0,4,2,4,90,0,0],
 ['2026-10-24','B','Jazz','albums',2,1,1,1,2,0,1,30,0,1],
 ['2026-10-25','B','Jazz','albums',100,0,0,0,100,0,0,100,0,0]]};
const filters = {window:'7d',period:'day',overlay:'artist'};
const seven = summarize(data,filters);
assert.deepEqual(summarize(data,{...filters,compare:true}),seven);
assert.equal(seven.total.plays,6); assert.equal(seven.total.seconds,120);
assert.equal(seven.series.length,7); assert.equal(seven.series[0].day,'2026-10-18');
assert.equal(seven.total.hearts,0); assert.equal(seven.total.skulls,1);
assert.deepEqual(seven.overlays.map(x=>x.name),['A','B']);
assert.equal(seven.overlays[0].count,4);
assert.equal(seven.series[0].seconds,90);
assert.equal('secondsByFormat' in seven.series[0],false);
assert.equal(seven.available,true);
assert.equal('details' in seven,false);
assert.deepEqual(summarize(data,{...filters,historyMetric:'sightings'}),seven);
const imported = summarize({...data,rows:[['2026-10-24','Imported','Jazz','other',0,3,0,0,0,0,0,0,0,0]]},filters);
assert.equal(imported.historyMetric,'sightings'); assert.equal(imported.overlays[0].count,3);
assert.deepEqual(summarize(data,{...filters,artist:'A',genre:'Jazz',format:'mixes',track:['missing']}),seven);
assert.equal(summarize(data,{...filters,window:'all'}).total.plays,19);
const weeks = summarize(data,{...filters,period:'week'});
assert.equal(weeks.series[0].day,'2026-10-12');
assert.equal(weeks.series[0].plays,4); assert.equal(weeks.series[1].plays,2);
const none = summarize({...data,rows:[]},filters);
assert.equal(none.total.plays,0); assert.equal(none.series.length,7);
assert.equal(none.available,false);
const long = summarize({...data,rows:[['2000-01-01','A','Techno','mixes',1,0,1,1,1,0,0,0,0,0]]}, {...filters,window:'all',period:'auto'});
assert.equal(long.period,'month'); assert.equal(long.total.plays,1);
const explicit = summarize({...data,rows:[['2000-01-01','A','Techno','mixes',1,0,1,1,1,0,0,0,0,0]]}, {...filters,window:'all',period:'day'});
assert.equal(explicit.period,'day');
assert.throws(()=>summarize({...data,rows:[['1900-01-01','A','Techno','mixes',1,0,1,1,1,0,0,0,0,0]]}, {...filters,window:'all',period:'day'}),/shorter range/);
const unknown={...data,rows:[['2026-10-24','','','other',1,0,0,0,0,0,0,0,0,0]]};
assert.equal(summarize(unknown,filters).overlays[0].id,'@unknown');
assert.equal('options' in seven,false);
const unsupported=summarize(data,{...filters,window:'custom',start:'2026-10-17',end:'2026-10-24'});
assert.deepEqual(unsupported,summarize(data,{...filters,window:'all'}));
assert.equal(seven.modules.feedback,true);
assert.equal(imported.modules.discovery,false); assert.equal('formats' in imported.modules,false);
""", str(worker)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_discovery_plot_preserves_gaps_zeros_and_isolated_activity():
    component = pathlib.Path(__file__).parents[1] / 'src/yt_playlist/web/static/listening-analytics.js'
    result = subprocess.run(['node', '-e', r"""
const assert=require('node:assert/strict');
global.window={}; global.document={currentScript:{src:'http://localhost/static/listening-analytics.js'}};
require(process.argv[2]);
require(process.argv[1]);
const charts=window.tcSeries;
const paired=charts.columnLayout(4, 8, {groups:2, left:60, bottom:190, height:160});
assert.deepEqual([paired.bar, paired.x(0,.5), paired.x(0,1.5), paired.y(4)], [50,85,135,110]);
const sparks=charts.alignedSparks([{values:[4]}, {values:[8]}]);
assert.equal(sparks.maximum,8);
assert.equal(sparks.plots[0].path,'M0,20.5 L600,20.5');
assert.equal(sparks.plots[1].path,'M0,3 L600,3');
assert.deepEqual(charts.historyAxis([]),[]);
assert.equal(charts.stemTimeline([]),'');
const view=window.listeningAnalytics('charts');
const series=[
 {day:'2026-10-20',plays:1,artist_plays:1,new_tracks:1,new_artists:1},
 {day:'2026-10-21',plays:1,artist_plays:1,new_tracks:0,new_artists:0},
 {day:'2026-10-22',plays:0,artist_plays:0,new_tracks:0,new_artists:0},
 {day:'2026-10-23',plays:2,artist_plays:0,new_tracks:2,new_artists:0},
 {day:'2026-10-24',plays:0,artist_plays:0,new_tracks:0,new_artists:0}];
view.result={series,historyMetric:'plays',overlays:[],modules:{discovery:true},
 discovery:{series,total:{plays:4,artist_plays:2,new_tracks:3,new_artists:1}},
 cohorts:{columns:[],rows:[]}};
view.draw();
const [songs,artists]=view.discovery;
assert.equal(songs.maximum,2); assert.equal(artists.maximum,2);
// The zero remains connected to its preceding observed day. Missing days
// break both the line and fill; the isolated introduction remains visible.
assert.equal(songs.path,'M0,47 L150,81M450,81 L450,13');
assert.equal(artists.path,'M0,47 L150,81');
assert.equal((songs.area.match(/Z/g)||[]).length,2);
assert.equal((artists.area.match(/Z/g)||[]).length,1);
view.selectDiscovery(1);
assert.equal(songs.point.known,true); assert.equal(songs.point.y,81);
assert.equal(view.discoveryDetail,'Oct 21, 2026 · 0 new songs · 0 new artists');
view.selectDiscovery(2);
assert.equal(songs.point.known,false); assert.equal(artists.point.known,false);
assert.equal(view.discoveryDetail,'Oct 22, 2026 · — new songs · — new artists');
view.selectDiscovery(3);
assert.equal(songs.point.known,true); assert.equal(artists.point.known,false);
assert.equal(view.discoveryDetail,'Oct 23, 2026 · 2 new songs · — new artists');
view.result.series=view.result.discovery.series=[series[3]];
view.draw(); view.selectDiscovery(0);
assert.equal(view.discovery[0].path,'M300,81 L300,13');
assert.equal(view.discoveryX,300);
view.clearDiscovery();
assert.equal(view.discoveryActive,null); assert.equal(view.discoveryDetail,'');
view.result.series=[];
view.draw();
assert.equal(view.totalMarkup,'');
assert.deepEqual(view.discovery,[]);
assert.equal(view.returnMarkup,'');
""", str(component), str(component.with_name('chart-series.js'))], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_obsolete_subject_filters_are_ignored_and_not_written_back():
    component=pathlib.Path(__file__).parents[1]/'src/yt_playlist/web/static/listening-analytics.js'
    result=subprocess.run(['node','-e',r"""
const assert=require('node:assert/strict');
global.window={}; global.document={currentScript:{src:'http://localhost/static/listening-analytics.js'}};
require(process.argv[1]);
const view=window.listeningAnalytics('charts');
global.location={search:'?view=analytics&window=7d&artist=42&genre=Jazz&format=albums&track=one&historyMetric=sightings&measure=minutes'};
view.readURL();
const url=new URL(view.queryURL(view.filters()),'http://localhost');
for(const field of ['artist','genre','format','track','historyMetric']) {
    assert.equal(field in view.filters(),false);
    assert.equal(field in view,false);
    assert.equal(url.searchParams.has(field),false);
}
assert.equal(url.searchParams.get('measure'),'minutes');
assert.equal(url.searchParams.has('compare'),false);
assert.equal(url.searchParams.get('window'),'7d');
assert.equal(url.searchParams.has('start'),false);
assert.equal(url.searchParams.has('end'),false);
global.location={search:'?view=analytics&window=custom&start=2026-10-17&end=2026-10-24&compare=true'};
const restored=window.listeningAnalytics('charts','all'); restored.readURL();
assert.equal(restored.window,'all');
assert.equal('start' in restored.filters(),false);
assert.equal('end' in restored.filters(),false);
assert.equal('compare' in restored.filters(),false);
""",str(component)],capture_output=True,text=True)
    assert result.returncode==0,result.stderr


def test_discovery_requires_its_own_provenance_without_arbitrary_history_gates():
    worker = pathlib.Path(__file__).parents[1] / 'src/yt_playlist/web/static/listening-analytics-worker.js'
    result = subprocess.run(['node', '-e', r"""
const assert=require('node:assert/strict');
const {summarize}=require(process.argv[1]);
const columns=['day','track','plays','new_tracks','new_artists','artist_plays','discovery_tracks','discovery_artists'];
const data={today:'2026-10-24',discovery_start:'2026-10-24',columns,rows:[['2026-10-24','library',100,20,20,100,0,0]],catalog:{}};
const filters={window:'all',period:'day'};
const fresh=summarize(data,filters);
assert.equal(fresh.total.plays,100);
assert.equal(fresh.modules.activity,true);
assert.equal(fresh.modules.discovery,false);
assert.equal(fresh.discovery.total.new_tracks,0);
const sourced={...data,rows:[...data.rows,['2026-10-24','discovery',1,1,1,1,1,1]],
 catalog:{discovery:{cohort:{first:'2026-10-24',age:0,repeats:[]}}}};
const heard=summarize(sourced,filters);
assert.equal(heard.modules.discovery,true); // even a new user can hear a discovery
assert.equal(heard.total.plays,101); // other charts retain the whole selected record
assert.equal(heard.discovery.total.new_tracks,1);
assert.equal(heard.discovery.total.new_artists,1);
assert.equal(heard.cohorts.introduced,1);
const oldOutput=summarize({...data,columns:columns.slice(0,6)},filters);
assert.equal(oldOutput.modules.discovery,false); // an older publication cannot claim Library songs
""", str(worker)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_discovery_calendar_is_independent_of_imported_history_and_keeps_range_controls():
    worker = pathlib.Path(__file__).parents[1] / 'src/yt_playlist/web/static/listening-analytics-worker.js'
    result = subprocess.run(['node', '-e', r"""
const assert=require('node:assert/strict');
const {summarize}=require(process.argv[1]);
const data={today:'2026-10-24',discovery_start:'2026-10-14',
 columns:['day','plays','artist_plays','discovery_tracks','discovery_artists'],rows:[
 ['2001-01-01',100,100,0,0],['2026-10-01',7,7,0,0],
 ['2026-10-15',10,10,0,0],['2026-10-22',2,2,1,1],['2026-10-24',1,1,1,0]]};
const all=summarize(data,{window:'all',period:'auto'});
assert.equal(all.start,'2001-01-01'); assert.equal(all.total.plays,120);
assert.equal(all.period,'month');
assert.equal(all.discovery.start,'2026-10-14');
assert.equal(all.discovery.period,'day');
assert.equal(all.discovery.series.length,11);
assert.equal(all.discovery.series[0].day,'2026-10-14'); // generated before any introduction
assert.equal(all.discovery.series.at(-1).day,'2026-10-24');
assert.equal(all.discovery.total.new_tracks,2); assert.equal(all.discovery.total.new_artists,1);
assert.equal(all.discovery.total.plays,13);
const other=summarize({...data,discovery_start:'2026-09-14'},{window:'all',period:'auto'});
assert.equal(other.discovery.start,'2026-09-14'); assert.equal(other.discovery.series.length,41);
const recent=summarize(data,{window:'7d',period:'day'});
assert.equal(recent.discovery.start,'2026-10-18'); assert.equal(recent.discovery.series.length,7);
const before=summarize(data,{window:'30d',period:'day'});
assert.equal(before.discovery.start,'2026-10-14'); assert.equal(before.discovery.series.length,11);
for(const [period,first] of [['week','2026-10-12'],['month','2026-10-01']]) {
 const result=summarize(data,{window:'all',period});
 assert.equal(result.discovery.period,period); assert.equal(result.discovery.series[0].day,first);
 assert.equal(result.discovery.total.plays,13); // no pre-generation plays from a partial month
 assert.equal(result.discovery.total.new_tracks,2);
}
const none=summarize({...data,discovery_start:null,rows:[data.rows[0]]},{window:'all',period:'auto'});
assert.equal(none.modules.discovery,false); assert.equal(none.discovery.series.length,1);
assert.equal(none.discovery.total.plays,0);
""", str(worker)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_return_grid_buckets_replays_and_observed_ages_for_the_selected_discoveries():
    worker = pathlib.Path(__file__).parents[1] / 'src/yt_playlist/web/static/listening-analytics-worker.js'
    result = subprocess.run(['node', '-e', r"""
const assert=require('node:assert/strict');
const {summarize}=require(process.argv[1]);
const subjects={
  replayed:{first:'2026-09-24',age:30,repeats:[[0,2],[3,1],[7,1],[20,5],[30,70]]},
  none:{first:'2026-09-24',age:30,repeats:[]},
  young:{first:'2026-10-23',age:1,repeats:[[1,1]]},
  today:{first:'2026-10-24',age:0,repeats:[]},
  library:{first:'2026-10-24',age:0,repeats:[[0,100]]}
};
const rows=Object.entries(subjects).map(([key,cohort])=>[cohort.first,key,1,1,key==='library' ? 0 : 1]);
rows.push(['2026-10-24','replayed',70,0,0]);
const data={today:'2026-10-24',discovery_start:'2026-09-24',columns:['day','track','plays','new_tracks','discovery_tracks'],rows,
  catalog:Object.fromEntries(Object.entries(subjects).map(([key,cohort])=>[key,{cohort}]))};
const result=summarize(data,{window:'all',period:'month'}), cohorts=result.cohorts;
assert.equal(cohorts.introduced,4);
assert.equal(cohorts.introduced,result.discovery.total.new_tracks);
assert.deepEqual(cohorts.columns.map(c=>c.end),[0,3,7,14,30]);
assert.deepEqual(cohorts.columns.map(c=>c.observed),[4,2,2,2,2]);
assert.deepEqual(cohorts.rows.map(r=>r.start),[0,1,2,4,8,16,32,64]);
assert.deepEqual(cohorts.rows[0].cells,[3,1,1,1,1]);
assert.deepEqual(cohorts.rows.find(r=>r.start===2).cells,[1,1,0,0,0]);
assert.deepEqual(cohorts.rows.find(r=>r.start===4).cells,[0,0,1,1,0]);
assert.deepEqual(cohorts.rows.find(r=>r.start===64).cells,[0,0,0,0,1]);
cohorts.columns.forEach((column,i)=>assert.equal(cohorts.rows.reduce((n,row)=>n+row.cells[i],0),column.observed));
const short=summarize(data,{window:'7d',period:'day'}).cohorts;
assert.equal(short.introduced,2); // the old song's replay is not a new introduction
assert.deepEqual(short.columns,[{start:0,end:0,observed:2},{start:1,end:1,observed:1}]);
assert.deepEqual(short.rows.map(r=>r.cells),[[2,0],[0,1]]);
""", str(worker)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('first', ['2026-10-01', '2026-01-01', '2000-01-01'])
def test_home_feedback_counts_known_ratings_on_the_existing_calendar(first):
    worker = pathlib.Path(__file__).parents[1] / 'src/yt_playlist/web/static/listening-analytics-worker.js'
    data = {'today': '2026-10-24', 'columns': ['day', 'plays', 'liked', 'rated', 'hearts', 'skulls', 'clears'],
            'rows': [[first, 3, 1, 2, 1, 0, 0], ['2026-10-24', 2, 0, 1, 0, 1, 1],
                     ['2026-10-25', 100, 100, 100, 100, 100, 100]]}
    expected = subprocess.run(['node', '-e', r'''
        const {summarize}=require(process.argv[1]), data=JSON.parse(process.argv[2]);
        // The rating chart uses only the known subset of playback history.
        data.rows.forEach(row=>row[1]=row[3]);
        const result=summarize(data,{window:'all',period:'auto'});
        const fields=['plays','liked','rated','hearts','skulls','clears'];
        const counts=row=>Object.fromEntries(fields.map(key=>[key,row[key]]));
        process.stdout.write(JSON.stringify({total:counts(result.total),period:result.period,
            series:result.series.map(row=>({day:row.day,...counts(row)}))}));
    ''', str(worker), json.dumps(data)], capture_output=True, text=True, check=True)
    prepared = feedback_chart(data)
    assert prepared.pop('available')
    assert prepared == json.loads(expected.stdout)


def test_home_feedback_ignores_unknown_history_before_and_after_capture_began():
    data = {'today': '2026-10-24', 'columns': ['day', 'plays', 'liked', 'rated', 'hearts', 'skulls', 'clears'],
            'rows': [['2016-01-01', 20000, 0, 0, 0, 0, 0],
                     ['2026-07-01', 1000, 0, 0, 0, 0, 0],
                     ['2026-10-22', 10, 1, 2, 1, 0, 0],
                     ['2026-10-23', 50, 0, 0, 0, 0, 0],
                     ['2026-10-24', 7, 2, 3, 0, 1, 0]]}
    chart = feedback_chart(data)
    assert chart['available'] and chart['period'] == 'day'
    assert [row['day'] for row in chart['series']] == ['2026-10-22', '2026-10-23', '2026-10-24']
    assert chart['total'] == dict(plays=5, liked=3, rated=5, hearts=1, skulls=1, clears=0)
    assert chart['series'][1] == dict(day='2026-10-23', plays=0, liked=0, rated=0, hearts=0, skulls=0, clears=0)
