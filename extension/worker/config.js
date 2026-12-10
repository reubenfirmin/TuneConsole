// Shared constants only. Modules own their mutable state inside factory closures.
const TC_CONFIG = Object.freeze({
  musicOrigin: "https://music.youtube.com",
  appOrigin: "http://127.0.0.1:8765",
  bridgeUrl: "ws://127.0.0.1:8765/bridge/ws",
  sensorVersion: 4,
  sensorRevision: 29,
  receiverRevision: 33,
  accountBoundNextRevision: 32,
  minimumSensorRevision: 8,
  minimumReceiverRevision: 7,
});

function createBridgeWarnings() {
  const times = new Map();
  return (message, ...details) => {
    const now = Date.now();
    if (times.has(message) && now - times.get(message) < 60000) return;
    times.set(message, now);
    console.warn("[TuneConsole]", message, ...details);
  };
}

function isMissingReceiver(error) {
  return String(error && error.message ? error.message : error)
    === "Could not establish connection. Receiving end does not exist.";
}

async function sendWithInject({tabId, send, inject, onlyMissing = true, shouldRetry = () => true, onMissing = () => {}}) {
  try { return await send(); }
  catch (error) {
    if (onlyMissing && !isMissingReceiver(error)) throw error;
    onMissing(error);
    const installed = await inject(tabId);
    if (installed && installed.ok === false) throw error;
    if (!shouldRetry()) return {aborted: true};
    return await send();
  }
}

async function ensureReadySensor({tabId, probe, ready, inject, current = () => true}) {
  let result = await probe();
  if (!current()) return {aborted: true, result};
  if (!ready(result)) {
    await inject(tabId);
    if (!current()) return {aborted: true, result};
    result = await probe();
  }
  return {aborted: !current(), result};
}
