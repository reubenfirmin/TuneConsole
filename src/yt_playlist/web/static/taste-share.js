(() => {
  let selected = [];
  const element = id => document.getElementById(id);

  const statusText = result => {
    if (result.status === 'playing') return 'Playing guest music.';
    // Dispatch completes the action; independent player observations confirm
    // audio. Clear the existing action status while that observation arrives.
    if (result.status === 'dispatched') return '';
    if (result.status === 'saved') {
      if ('added' in result) return `Saved ${result.added} songs. ${result.already_present || 0} already present; ${result.unavailable || 0} unavailable.`;
      return 'Saved to your music.';
    }
    if (result.status === 'already_present') return `${result.already_present || 1} already in your music.`;
    if (result.status === 'unconfirmed') return 'The action is still unconfirmed. Check your music before trying again.';
    return 'This music is unavailable right now.';
  };
  async function post(path, body, output) {
    output.textContent = 'Working…';
    try {
      const response = await fetch(path, {method: 'POST', body});
      const result = await response.json();
      output.textContent = statusText(result);
      return result;
    } catch (error) {
      output.textContent = 'The action is still unconfirmed. Check your music before trying again.';
      return null;
    }
  }
  function showCopyResult(result, output) {
    if (!result || !result.destination || !result.tracks) return;
    output.replaceChildren();
    const destination = document.createElement('p');
    destination.className = 'taste-share-copy-destination';
    destination.textContent = result.destination.id
      ? `Playlist: ${result.destination.title}` : 'No playlist was created';
    output.append(destination);
    for (const [key, label] of [
      ['added', 'Added'], ['already_present', 'Already in playlist'], ['unavailable', 'Unavailable']
    ]) {
      const songs = result.tracks[key];
      if (!songs.length) continue;
      const section = document.createElement('section');
      const heading = document.createElement('h3');
      heading.textContent = `${label} (${songs.length})`;
      const list = document.createElement('ol');
      for (const song of songs) {
        const item = document.createElement('li');
        if (song.video_id) item.dataset.curveVideo = song.video_id;
        item.textContent = song.artist ? `${song.title} · ${song.artist}` : song.title;
        list.append(item);
      }
      section.append(heading, list);
      output.append(section);
    }
  }
  function openCopy(source, title, songs = []) {
    selected = songs;
    const copyPanel = element('taste-share-copy');
    if (!copyPanel) return;
    element('taste-share-copy-source').value = source;
    element('taste-share-copy-name').value = title;
    element('taste-share-copy-label').textContent = title;
    element('taste-share-copy-result').textContent = '';
    copyPanel.hidden = false;
    copyPanel.scrollIntoView({behavior: 'smooth', block: 'center'});
  }
  async function loadCollection(details, page = 1, more = null) {
    if (details.dataset.loading) return;
    details.dataset.loading = 'true';
    try {
      const query = new URLSearchParams({source: details.dataset.collectionSource, page: String(page)});
      const response = await fetch(`/share/collection?${query}`);
      if (!response.ok) throw new Error(`Collection response ${response.status}`);
      const html = await response.text();
      if (more) more.closest('li').remove();
      const list = details.querySelector('.taste-share-songs');
      if (page === 1) list.innerHTML = html;
      else list.insertAdjacentHTML('beforeend', html);
      details.dataset.loaded = 'true';
    } catch (error) {
      console.warn('Guest collection could not load', error);
    } finally {
      delete details.dataset.loading;
    }
  }
  let collectionFilter = 'all';
  let collectionLimit = 24;
  function showCollections() {
    const collectionSearch = element('taste-share-collection-search');
    if (!collectionSearch) return;
    const collectionCards = [...document.querySelectorAll('.taste-share-collection-card')];
    const query = collectionSearch.value.trim().toLocaleLowerCase();
    const matches = collectionCards.filter(card =>
      (collectionFilter === 'all' || card.dataset.collectionType === collectionFilter) &&
      card.querySelector('.taste-share-collection-name').textContent.toLocaleLowerCase().includes(query));
    collectionCards.forEach(card => { card.hidden = true; });
    matches.slice(0, collectionLimit).forEach(card => { card.hidden = false; });
    element('taste-share-collection-count').textContent =
      `Showing ${Math.min(matches.length, collectionLimit)} of ${matches.length} collections`;
    element('taste-share-collection-empty').hidden = !collectionCards.length || matches.length > 0;
    element('taste-share-collection-more').hidden = matches.length <= collectionLimit;
  }
  document.addEventListener('input', event => {
    if (event.target.id === 'taste-share-collection-search') {
      collectionLimit = 24;
      showCollections();
    }
  });
  window.addEventListener('app-page-changed', () => {
    collectionFilter = 'all';
    collectionLimit = 24;
    showCollections();
  });
  showCollections();
  document.addEventListener('toggle', event => {
    const details = event.target;
    if (details.matches?.('[data-collection-source]') && details.open && !details.dataset.loaded)
      loadCollection(details);
  }, true);
  document.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button) return;
    if (button.dataset.collectionFilter) {
      collectionFilter = button.dataset.collectionFilter;
      collectionLimit = 24;
      document.querySelectorAll('[data-collection-filter]').forEach(filter =>
        filter.setAttribute('aria-pressed', String(filter === button)));
      showCollections();
      return;
    }
    if (button.id === 'taste-share-collection-more') {
      collectionLimit += 24;
      showCollections();
      return;
    }
    if (button.dataset.collectionMore) {
      loadCollection(button.closest('[data-collection-source]'), Number(button.dataset.collectionMore), button);
      return;
    }
    if (button.dataset.copySource) openCopy(button.dataset.copySource, button.dataset.copyTitle || 'Shared music');
    if (button.dataset.addVideo) openCopy('selection', 'Guest song', [button.dataset.addVideo]);
    if (button.id === 'taste-share-copy-selection') {
      const songs = [...document.querySelectorAll('#taste-share-selection input[name=selected]:checked')].map(input => input.value);
      if (songs.length) openCopy('selection', 'Selected guest songs', songs);
      else element('taste-share-action-result').textContent = 'Choose songs to copy.';
    }
    if (button.dataset.playSource || button.dataset.playVideo) {
      const body = new FormData();
      if (button.dataset.playSource) body.set('source', button.dataset.playSource);
      if (button.dataset.playVideo) body.set('video_id', button.dataset.playVideo);
      post('/share/play', body, element('taste-share-action-result'));
    }
    if (button.dataset.likeVideo) {
      const body = new FormData(); body.set('video_id', button.dataset.likeVideo);
      post('/share/like', body, element('taste-share-action-result'));
    }
    if (button.dataset.saveAlbum) {
      const body = new FormData(); body.set('browse', button.dataset.saveAlbum);
      post('/share/save-album', body, element('taste-share-action-result'));
    }
  });
  document.addEventListener('change', event => {
    if (event.target.id === 'taste-share-copy-target')
      element('taste-share-copy-name-label').hidden = event.target.value !== 'new';
  });
  document.addEventListener('submit', async event => {
    if (event.target.id !== 'taste-share-copy-form') return;
    event.preventDefault();
    const body = new FormData(event.target);
    selected.forEach(video => body.append('selected', video));
    const output = element('taste-share-copy-result');
    showCopyResult(await post('/share/copy', body, output), output);
  });
})();
