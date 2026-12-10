const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const { test } = require('node:test');
const { runInNewContext } = require('node:vm');

const html = readFileSync(resolve(__dirname, '../../viewer/index.html'), 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const prefix = 'merit.viewer.';
const apiBase = 'https://api.example.test';
const otherBase = 'https://other.example.test';
const key = 'fixture-key';

function load({ search = '', env = {}, storage = new Map() } = {}) {
  const inputs = new Map();
  const requests = [];
  const mapEvents = {};
  const layer = { addTo() { return this; }, setUrl() {}, clearLayers() {} };
  const context = {
    URL,
    URLSearchParams,
    window: {
      location: { search },
      MERIT_CONFIG: env,
      localStorage: {
        getItem: (name) => storage.get(name) ?? null,
        setItem: (name, value) => storage.set(name, value),
        removeItem: (name) => storage.delete(name)
      }
    },
    document: {
      baseURI: 'https://viewer.example.test/',
      getElementById(id) {
        if (!inputs.has(id)) {
          inputs.set(id, { value: '', addEventListener(event, handler) { this[event] = handler; } });
        }
        return inputs.get(id);
      }
    },
    L: {
      map: () => ({
        setView() { return this; },
        addControl() {},
        on(event, handler) { mapEvents[event] = handler; }
      }),
      tileLayer: () => layer,
      layerGroup: () => layer,
      control: { layers: () => layer },
      Control: { extend: () => class {} }
    },
    setTimeout(callback) { context.timer = callback; return 1; },
    async fetch(url, options) {
      requests.push({ url, options });
      return { ok: false };
    }
  };
  runInNewContext(script, context);
  return {
    set(name, value) { inputs.get(name).value = value; },
    get(name) { return inputs.get(name).value; },
    save() { inputs.get('cfgSave').click(); },
    reset() { inputs.get('cfgReset').click(); },
    async cursor() {
      mapEvents.mousemove({ latlng: { lat: 46, lng: -72 } });
      await context.timer();
      const request = requests.at(-1);
      return { url: request.url, key: request.options.headers['X-API-Key'] };
    },
    lastRequest() { return requests.at(-1); }
  };
}

test('saved key stays bound to the saved origin across reloads', async () => {
  const storage = new Map();
  const viewer = load({ storage });
  viewer.set('cfgApiBase', apiBase);
  viewer.set('cfgApiKey', key);
  viewer.save();
  assert.deepEqual(await load({ storage }).cursor(), { url: `${apiBase}/elevations`, key });
  const sameOrigin = load({ storage, search: `?apiBase=${apiBase}/v2` });
  assert.deepEqual(await sameOrigin.cursor(), { url: `${apiBase}/v2/elevations`, key });
  const changedOrigin = load({ storage, search: `?apiBase=${otherBase}` });
  assert.equal(changedOrigin.get('cfgApiKey'), '');
  assert.deepEqual(await changedOrigin.cursor(), { url: `${otherBase}/elevations`, key: undefined });
  for (const base of ['http://api.example.test', `${apiBase}:8443`]) {
    assert.deepEqual(await load({ storage, search: `?apiBase=${base}` }).cursor(), {
      url: `${base}/elevations`, key: undefined
    });
  }
});

test('preconfigured key is only used at its configured origin', async () => {
  const env = { API_BASE: apiBase, API_KEY: key };
  assert.deepEqual(await load({ env }).cursor(), { url: `${apiBase}/elevations`, key });
  assert.deepEqual(await load({ env, search: `?apiBase=${otherBase}` }).cursor(), {
    url: `${otherBase}/elevations`, key: undefined
  });
  assert.deepEqual(await load({ env, search: `?apiBase=${otherBase}&apiKey=new-key` }).cursor(), {
    url: `${otherBase}/elevations`, key: 'new-key'
  });
});

test('changing origin in the panel clears an inherited key until explicitly entered', async () => {
  const storage = new Map();
  const viewer = load({ storage, env: { API_BASE: apiBase, API_KEY: key } });
  viewer.set('cfgApiBase', `${apiBase}/v2`);
  viewer.save();
  assert.deepEqual(await viewer.cursor(), { url: `${apiBase}/v2/elevations`, key });
  viewer.set('cfgApiBase', otherBase);
  viewer.save();
  assert.equal(viewer.get('cfgApiKey'), '');
  assert.deepEqual(await viewer.cursor(), { url: `${otherBase}/elevations`, key: undefined });
  viewer.set('cfgApiKey', key);
  viewer.save();
  assert.deepEqual(await load({ storage }).cursor(), { url: `${otherBase}/elevations`, key });
  viewer.reset();
  assert.deepEqual(await viewer.cursor(), { url: `${apiBase}/elevations`, key });
  assert.equal(storage.size, 0);
});

test('legacy unbound keys are ignored', async () => {
  const storage = new Map([[`${prefix}apiBase`, apiBase], [`${prefix}apiKey`, key]]);
  assert.deepEqual(await load({ storage }).cursor(), { url: `${apiBase}/elevations`, key: undefined });
});

test('authenticated elevation requests do not follow redirects', async () => {
  const viewer = load({ env: { API_BASE: apiBase, API_KEY: key } });
  await viewer.cursor();
  assert.equal(viewer.lastRequest().options.redirect, 'error');
  const anonymous = load({ env: { API_BASE: apiBase } });
  await anonymous.cursor();
  assert.equal(anonymous.lastRequest().options.redirect, 'follow');
});
