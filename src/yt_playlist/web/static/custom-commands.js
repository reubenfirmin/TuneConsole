'use strict';

async function commandRequest(path, method = 'GET', body, signal) {
  const response = await fetch(path, {method, cache: 'no-store',
    signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(10000)]) : AbortSignal.timeout(10000),
    ...(body === undefined ? {} : {headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)})});
  const data = await response.json();
  if (!response.ok) {
    const detail = typeof data.detail === 'string' ? data.detail : null;
    throw new Error(detail || 'Request was not confirmed.');
  }
  return data;
}

function commandRun() {
  return {
    tracks: [], definitions: [], command: '', loading: false, busy: false, status: '',
    async show(tracks) {
      if (this.busy) return;
      this.tracks = tracks.map(track => ({recording_id: track.recording_id ?? track.track_id ?? null,
        video_id: track.video_id ?? null, local_id: track.local_id ?? null}));
      this.command = '';
      this.definitions = [];
      this.status = '';
      this.loading = true;
      this.$root.showModal();
      try {
        this.definitions = (await commandRequest('/commands/definitions')).items.filter(item => item.enabled);
      } catch (error) { console.debug('Command definitions unavailable', error); }
      finally { this.loading = false; }
    },
    close() { if (!this.busy) this.tracks = []; },
    async run() {
      if (this.busy || !this.command || !this.tracks.length) return;
      this.busy = true;
      try {
        await commandRequest('/commands/run', 'POST', {command_id: this.command, tracks: this.tracks});
        this.command = '';
        this.$root.close();
        this.tracks = [];
        window.dispatchEvent(new CustomEvent('command-run-queued'));
      } catch (error) {
        console.debug('Command submission unconfirmed', error);
        this.status = 'Submission was not confirmed. Check execution history before trying again.';
        this.command = '';
      } finally { this.busy = false; }
    },
  };
}

function customCommands() {
  return {
    labels: {}, definitions: [], loading: true, draft: {}, triggerOpen: false, saving: false, editStatus: '',
    workspaceOpen: false, previewTracks: [],
    previewTrack: null, previewSelection: null, previewKind: 'manual', previewPlaylist: '', previewPlaylists: [],
    previewJson: '', previewStatus: '', previewSequence: 0, previewContext: '{}', previewLoadedTrack: null,
    previewAbort: null,
    runs: [], historyPage: 0, historyMore: false, historyLoading: false, historyTimer: null, historyAbort: null,
    async init() {
      // A restored document can retain a dialog's open attribute without its
      // prior Alpine task state. Keep the ordinary page closed on entry.
      if (this.$refs.editor?.open) this.$refs.editor.close();
      if (this.$refs.workspace?.open) this.$refs.workspace.close();
      this.labels = JSON.parse(document.getElementById('command-trigger-labels').textContent);
      await Promise.allSettled([this.load(), this.history(0)]);
    },
    async load() {
      try { this.definitions = (await commandRequest('/commands/definitions')).items; }
      catch (error) { console.debug('Command definitions unavailable', error); }
      finally { this.loading = false; }
    },
    triggerLabel(trigger) {
      return trigger.kind === 'command_exit'
        ? `${this.labels[trigger.kind]} · ${this.definitions.find(def => def.id === trigger.command_id)?.name || 'Removed command'} · exit ${trigger.exit_code}`
        : this.labels[trigger.kind];
    },
    triggerSummary(item) {
      const count = item.triggers.length;
      const summary = count > 2 ? `${count} events` : item.triggers.map(trigger => this.triggerLabel(trigger)).join(', ') || this.labels.manual;
      return item.enabled ? summary : `Disabled · ${summary}`;
    },
    selectedTriggers() {
      const kinds = this.draft.kinds || [];
      return kinds.length > 2 ? `${kinds.length} events selected` : kinds.map(kind => this.labels[kind]).join(', ') || this.labels.manual;
    },
    triggerSelected(kind) {
      return kind === 'manual' ? !this.draft.kinds?.length : !!this.draft.kinds?.includes(kind);
    },
    edit(item) {
      this.triggerOpen = false;
      const upstream = item?.triggers.find(trigger => trigger.kind === 'command_exit');
      this.draft = item ? {id: item.id, name: item.name, executable: item.argv[0], arguments: item.argv.slice(1).join('\n'),
        enabled: item.enabled, kinds: item.triggers.map(trigger => trigger.kind), upstream: upstream?.command_id || '', exit_code: upstream?.exit_code ?? 0} :
        {id: null, name: '', executable: '', arguments: '', enabled: true, kinds: [], upstream: '', exit_code: 0};
      this.editStatus = '';
      this.$nextTick(() => this.$refs.editor.showModal());
    },
    closeEditor() {
      if (this.saving) return;
      this.triggerOpen = false;
      this.$refs.editor.close();
    },
    openTrigger() {
      this.triggerOpen = true;
      this.$nextTick(() => {
        const choices = [...this.$refs.triggerOptions.querySelectorAll('.command-trigger-choice')];
        (choices.find(choice => this.triggerSelected(choice.dataset.kind)) || choices[0])?.focus();
      });
    },
    closeTrigger() {
      this.triggerOpen = false;
      this.$refs.triggerButton.focus();
    },
    selectTrigger(kind) {
      if (kind === 'manual') this.draft.kinds = [];
      else if (this.draft.kinds.includes(kind)) this.draft.kinds = this.draft.kinds.filter(value => value !== kind);
      else this.draft.kinds.push(kind);
    },
    focusTrigger(index) {
      const choices = [...this.$refs.triggerOptions.querySelectorAll('.command-trigger-choice')];
      choices[index === -1 ? choices.length - 1 : index]?.focus();
    },
    moveTrigger(delta) {
      const choices = [...this.$refs.triggerOptions.querySelectorAll('.command-trigger-choice')];
      const index = choices.indexOf(document.activeElement);
      choices[(index + delta + choices.length) % choices.length]?.focus();
    },
    async save() {
      if (this.saving) return;
      this.saving = true;
      const {id, name, executable, arguments: args, enabled, kinds, upstream, exit_code} = this.draft;
      const body = {name, argv: [executable, ...(args === '' ? [] : args.split('\n'))], enabled,
        triggers: kinds.map(kind => ({kind, ...(kind === 'command_exit' ? {command_id: upstream, exit_code} : {})}))};
      try {
        await commandRequest('/commands/definitions' + (id ? '/' + encodeURIComponent(id) : ''), id ? 'PUT' : 'POST', body);
        await this.load();
        this.$refs.editor.close();
      } catch (error) {
        console.debug('Command save unconfirmed', error);
        this.editStatus = 'The save was not confirmed. Check the command list and trigger before trying again.';
        // A lost create response may still have saved: reconcile, never replay.
        await this.load();
      } finally { this.saving = false; }
    },
    async remove() {
      if (this.saving) return;
      this.saving = true;
      try {
        await commandRequest('/commands/definitions/' + encodeURIComponent(this.draft.id), 'DELETE');
        await this.load();
        this.$refs.editor.close();
      } catch (error) {
        console.debug('Command removal unconfirmed', error);
        this.editStatus = 'Removal was not confirmed. Check the list and whether another command depends on it.';
        await this.load();
      } finally { this.saving = false; }
    },
    openWorkspace() {
      this.workspaceOpen = true;
      this.$nextTick(() => {
        this.$refs.workspace.showModal();
        this.$refs.workspace.querySelector('input[type="search"]').focus();
        window.dispatchEvent(new CustomEvent('command-preview-open'));
        if (this.previewTrack) this.preview();
      });
    },
    closeWorkspace() {
      this.invalidatePreview();
      this.$refs.workspace.close();
      this.workspaceOpen = false;
      window.dispatchEvent(new CustomEvent('command-preview-close'));
    },
    choosePreview(track) {
      if (track && !this.previewTracks.some(item => item.track_id === track.track_id)) this.previewTracks.push(track);
      this.previewSelection = track || null;
      this.previewTrack = track?.track_id ?? null;
      this.preview();
    },
    invalidatePreview(status = '') {
      ++this.previewSequence;
      this.previewAbort?.abort();
      this.previewAbort = null;
      this.previewJson = '';
      this.previewStatus = status;
    },
    destroy() {
      this.invalidatePreview();
      clearTimeout(this.historyTimer);
      this.historyAbort?.abort();
    },
    async preview() {
      this.invalidatePreview();
      if (!this.previewTrack) return;
      const sequence = this.previewSequence;
      const track = this.previewTrack;
      const kind = this.previewKind;
      const controller = new AbortController();
      this.previewAbort = controller;
      try {
        let context;
        try { context = JSON.parse(this.previewContext); }
        catch { this.previewStatus = 'Enter a JSON object for the extra test fields.'; return; }
        if (!context || Array.isArray(context) || typeof context !== 'object') {
          this.previewStatus = 'Enter a JSON object for the extra test fields.';
          return;
        }
        this.previewStatus = 'Preparing preview…';
        if (this.previewLoadedTrack !== track) {
          this.previewPlaylist = '';
          this.previewPlaylists = [];
          if (kind === 'playlist_changed') {
            const metadata = await commandRequest('/api/music/tracks/' + track, 'GET', undefined, controller.signal);
            if (sequence !== this.previewSequence) return;
            this.previewPlaylists = [...new Map((metadata.playlists || []).map(item => [item.id, item])).values()];
            this.previewLoadedTrack = track;
          }
        }
        const result = await commandRequest('/commands/preview', 'POST', {track: {recording_id: track},
          trigger: kind, playlist_id: this.previewPlaylist ? Number(this.previewPlaylist) : null, context}, controller.signal);
        if (sequence !== this.previewSequence) return;
        if (result.metadata) {
          this.previewPlaylists = [...new Map((result.metadata.playlists || []).map(item => [item.id, item])).values()];
          this.previewLoadedTrack = track;
        }
        this.previewJson = JSON.stringify(result, null, 2);
        this.previewStatus = '';
      } catch (error) {
        if (sequence !== this.previewSequence) return;
        console.debug('Command preview unavailable', error);
        this.previewStatus = 'Preview is unavailable. Choose Update preview to try again.';
      } finally {
        if (sequence === this.previewSequence) this.previewAbort = null;
      }
    },
    async copy() {
      if (!this.previewJson) return;
      const sequence = this.previewSequence;
      try {
        await navigator.clipboard.writeText(this.previewJson);
        if (sequence === this.previewSequence) this.previewStatus = 'JSON copied.';
      }
      catch (error) { console.debug('Clipboard unavailable', error); }
    },
    async history(page) {
      clearTimeout(this.historyTimer);
      if (!this.$root.isConnected) return;
      if (this.historyLoading) {
        this.historyTimer = setTimeout(() => this.history(page), 500);
        return;
      }
      this.historyLoading = true;
      const controller = new AbortController();
      this.historyAbort = controller;
      try {
        const result = await commandRequest('/commands/history?page=' + page, 'GET', undefined, controller.signal);
        if (!this.$root.isConnected) return;
        this.runs = result.items;
        this.historyPage = page;
        this.historyMore = result.has_more;
        if (result.pending && page === 0) this.historyTimer = setTimeout(() => this.history(0), 500);
      } catch (error) { console.debug('Command history unavailable', error); }
      finally { this.historyLoading = false; this.historyAbort = null; }
    },
  };
}
