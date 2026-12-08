// Verified local runtime shared by production inference and parity checks.
self.loadAudioRuntime = async function () {
  const bundle = await fetch('vendor/bundle.json').then(r => r.json());
  const response = await fetch('vendor/runtime.json');
  if (!response.ok) throw Error('Cannot read rebuilt runtime manifest');
  const rebuilt = await response.json();
  if (rebuilt.runtime !== 'essentia-csp-audio-2'
      || !rebuilt.flags.includes('-sDYNAMIC_EXECUTION=0')) throw Error('Unexpected rebuilt runtime');
  const verify = async (name, files = bundle.files) => {
    const expected = files.find(file => file.path === name);
    const response = await fetch('vendor/' + name);
    if (!response.ok) throw Error('Missing audio artifact: ' + name);
    const bytes = await response.arrayBuffer();
    const hash = await crypto.subtle.digest('SHA-256', bytes);
    const digest = Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, '0')).join('');
    if (!expected || bytes.byteLength !== expected.bytes || digest !== expected.sha256) throw Error('Audio artifact changed: ' + name);
  };
  await verify('essentia-csp.js', rebuilt.files);
  importScripts('vendor/essentia-csp.js');
  const runtime = await self.EssentiaCSP();
  return {runtime, verify, bundle: {...bundle, runtime_build: rebuilt,
    installed_total_bytes: bundle.total_bytes + rebuilt.files.reduce((sum, file) => sum + file.bytes, 0)},
    runtime_version: rebuilt.runtime,
    essentia: new runtime.EssentiaJS(false)};
};
