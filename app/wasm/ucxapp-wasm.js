/* u-connectXpressApp in the browser. The app runs as WebAssembly in this tab: it answers the page's /api calls
   and events here (no server), and reaches the NORA module over Web Serial (Chrome or Edge), or a virtual
   module from the vucx test profiles (VIRTUAL below) when there is no hardware. */
(() => {
  'use strict';
  const realFetch = window.fetch.bind(window), RealEventSource = window.EventSource;
  let M = null, port = null, writer = null, reader = null, loop = null, reading = false, virt = null, opening = false, closing = null;
  const LAST_PORT = 'ucxapp.lastPort';
  const LAST_VIRTUAL = 'ucxapp.lastVirtual';   /* the virtual module last connected, reopened at load as an EVK is */

  /* Without cross-origin isolation (first visit, before the service worker reloads the page) threads cannot start.
     One tab at a time (Web Locks): two would share the serial port and overwrite each other's storage/. */
  const single = !navigator.locks ? Promise.resolve(true) : new Promise(res => navigator.locks.request('ucxapp',
    { ifAvailable: true }, lock => { res(!!lock); return lock ? new Promise(() => {}) : null; }));
  const ready = !self.crossOriginIsolated ? new Promise(() => {}) : single.then(mine => !mine ? otherTab() : createUcxapp({
    print: t => console.log(t),
    printErr: t => console.warn(t),
    preRun: [m => { mod = m; m.ucxStoreChanged = storeChanged; m.addRunDependency('opfs'); opfsLoad(m).finally(() => m.removeRunDependency('opfs')); }],
  })).then(m => { M = m; m.ucxSerialWrite = serialWrite; m.ucxSerialOpen = pickedOpen; m.ucxSerialClose = pickedClose; keepAwake(); return m; });

  function otherTab() {
    const show = () => {
      const d = document.createElement('div');
      d.id = 'wstab';
      d.textContent = 'u-connectXpressApp is already open in another tab or window: use that one, or close it and reload.';
      d.style.cssText = 'background:#7a2e48;color:#fff;padding:.6rem 1rem;font-weight:600';
      document.body.prepend(d);
    };
    if (document.body) show(); else document.addEventListener('DOMContentLoaded', show);
    return new Promise(() => {});
  }

  /* The screen (and with it the tab) stays awake while a command runs: a sleeping tab would stop fw.flash halfway. */
  function keepAwake() {
    if (!navigator.wakeLock) return;
    let lock = null, asking = false;
    setInterval(async () => {
      const busy = M._ucxapp_web_local_busy() !== 0;
      if (busy && (!lock || lock.released) && !asking && document.visibilityState === 'visible') {
        asking = true;
        lock = await navigator.wakeLock.request('screen').catch(() => null);
        asking = false;
      } else if (!busy && lock && !lock.released) {
        lock.release().catch(() => {});
        lock = null;
      }
    }, 1000);
  }

  /* ---- storage/ lives in the browser's private file system (OPFS), so files and settings outlast the tab ---- */
  const STORE = 'storage';
  let opfsQueue = Promise.resolve(), mod = null;
  async function opfsDir(create) {
    if (!navigator.storage || !navigator.storage.getDirectory) return null;
    try { return await (await navigator.storage.getDirectory()).getDirectoryHandle(STORE, { create }); } catch { return null; }
  }
  async function opfsCopyIn(m, dir, path) {
    m.FS.mkdirTree(path);
    for await (const [name, h] of dir.entries()) {
      if (h.kind === 'directory') await opfsCopyIn(m, h, path + '/' + name);
      else if (path === '/' + STORE && name === INSTALL_KEY) await keyIn(m, new Uint8Array(await (await h.getFile()).arrayBuffer()));
      else if (!name.endsWith('.part')) m.FS.writeFile(path + '/' + name, new Uint8Array(await (await h.getFile()).arrayBuffer()));
    }
  }
  /* The install key (ucxapp.key), which seals every *.key file and secret in storage/, never lies in OPFS as it is:
     there it is sealed with AES-256-GCM under a WebCrypto key that is not extractable and lives in IndexedDB, so
     the page can use it but no script and no copy of OPFS can read it out (the browser's DPAPI). Where WebCrypto or
     IndexedDB is missing the install key stays in memory only: sealed files then do not open after a reload,
     which is safer than a key lying next to them. */
  const INSTALL_KEY = 'ucxapp.key', WRAP_MAGIC = [0x55, 0x43, 0x58, 0x57, 0x01];   /* "UCXW", 1 */
  let wrapKey = null;
  function wrapper() {
    return wrapKey || (wrapKey = new Promise(done => {
      if (!self.indexedDB || !self.crypto || !crypto.subtle) return done(null);
      const req = indexedDB.open('ucxapp-keys', 1);
      req.onupgradeneeded = () => req.result.createObjectStore('keys');
      req.onerror = () => done(null);
      req.onsuccess = () => {
        const db = req.result, get = db.transaction('keys').objectStore('keys').get('install');
        get.onerror = () => done(null);
        get.onsuccess = async () => {
          if (get.result) return done(get.result);
          try {
            const k = await crypto.subtle.generateKey({ name: 'AES-GCM', length: 256 }, false, ['encrypt', 'decrypt']);
            const put = db.transaction('keys', 'readwrite').objectStore('keys').put(k, 'install');
            put.onsuccess = () => done(k); put.onerror = () => done(null);
          } catch { done(null); }
        };
      };
    }));
  }
  let keyRewrap = false;
  async function keyIn(m, data) {
    const magic = data.length > 17 && WRAP_MAGIC.every((b, i) => data[i] === b);
    if (!magic) { m.FS.writeFile('/' + STORE + '/' + INSTALL_KEY, data); keyRewrap = true; return; }   /* older, plain: seal it */
    const k = await wrapper();
    if (!k) return;
    try {
      const plain = await crypto.subtle.decrypt({ name: 'AES-GCM', iv: data.slice(5, 17) }, k, data.slice(17));
      m.FS.writeFile('/' + STORE + '/' + INSTALL_KEY, new Uint8Array(plain));
    } catch { console.warn('OPFS: ' + INSTALL_KEY + ' does not open with this browser\'s key'); }
  }
  async function keyOut(data) {
    const k = await wrapper();
    if (!k) return null;
    const iv = crypto.getRandomValues(new Uint8Array(12));
    const sealed = new Uint8Array(await crypto.subtle.encrypt({ name: 'AES-GCM', iv }, k, data));
    const out = new Uint8Array(17 + sealed.length);
    out.set(WRAP_MAGIC); out.set(iv, 5); out.set(sealed, 17);
    return out;
  }
  async function opfsLoad(m) {
    /* best effort: without it the browser may clear storage/ (keys, certificates, firmware) when the disk runs low */
    if (navigator.storage && navigator.storage.persist) navigator.storage.persist().catch(() => {});
    const dir = await opfsDir(false);
    try { if (dir) await opfsCopyIn(m, dir, '/' + STORE); } catch (e) { console.warn('OPFS: cannot load storage/', e); }
    if (keyRewrap) { keyRewrap = false; storeChanged(INSTALL_KEY, false); }
  }
  /* Called by the store after a file is committed or removed; name is relative to storage/. Writes run in order. */
  function storeChanged(name, removed) {
    let data = null;
    if (!removed) { try { data = mod.FS.readFile('/' + STORE + '/' + name); } catch { removed = true; } }
    opfsQueue = opfsQueue.then(async () => {
      let dir = await opfsDir(true);
      if (!dir) return;
      const parts = name.split('/'), leaf = parts.pop();
      for (const p of parts) dir = await dir.getDirectoryHandle(p, { create: !removed });
      if (removed) { await dir.removeEntry(leaf).catch(() => {}); return; }
      if (name === INSTALL_KEY && !(data = await keyOut(data))) { await dir.removeEntry(leaf).catch(() => {}); return; }
      const w = await (await dir.getFileHandle(leaf, { create: true })).createWritable();
      await w.write(data); await w.close();
    }).catch(e => console.warn('OPFS: cannot save ' + name, e));
  }

  /* ---- the page's /api calls go to the app ---- */
  async function local(method, url, body) {
    await ready;
    const u = new URL(url, location.href);
    const data = body == null ? new Uint8Array(0) : new Uint8Array(await new Response(body).arrayBuffer());
    const p = M._malloc(data.length + 1);
    M.HEAPU8.set(data, p);
    const status = M.ccall('ucxapp_web_local_request', 'number', ['string', 'string', 'string', 'number', 'number'],
      [method, u.pathname, u.search.slice(1), p, data.length]);
    M._free(p);
    const ptr = M._ucxapp_web_local_body(), len = M._ucxapp_web_local_length();
    const reply = M.HEAPU8.slice(ptr, ptr + len);   /* a copy: the heap is shared memory */
    return new Response(status === 204 ? null : reply,
      { status, headers: { 'Content-Type': M.UTF8ToString(M._ucxapp_web_local_type()) || 'text/plain' } });
  }

  /* demo and usecase.demo need a virtual module: drop the real one and connect the picked virtual one first */
  async function demoNeedsVirtual(u) {
    if (u.pathname !== '/api/exec' || !/^\s*(demo|usecase\.demo)(\s|$)/.test(u.searchParams.get('cmd') || '')) return;
    if (!virt) {
      await disconnect();
      const pick = document.getElementById('wsvm');
      await connectVirtual(pick ? pick.value : VIRTUAL[0][0], true);
    }
    for (let i = 0; M._ucxapp_web_local_busy() && i < 300; i++) await new Promise(r => setTimeout(r, 100));
  }

  window.fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : input.url;
    const u = new URL(url, location.href);
    if (!u.pathname.startsWith('/api/')) return realFetch(input, init);
    await demoNeedsVirtual(u);
    return local(((init && init.method) || 'GET').toUpperCase(), url, init && init.body);
  };

  /* ---- the event stream is polled from the app; a worker keeps the time, as a hidden tab runs the page's
     own timers only once a second (once a minute after five) ---- */
  class LocalEvents {
    constructor() {
      this.l = {};
      ready.then(() => {
        if (this.onopen) this.onopen();
        try {
          this.w = new Worker(URL.createObjectURL(new Blob(['setInterval(() => postMessage(0), 25)'])));
          this.w.onmessage = () => this.poll();
        } catch (e) {
          this.t = setInterval(() => this.poll(), 25);
        }
      });
    }
    addEventListener(name, fn) { (this.l[name] = this.l[name] || []).push(fn); }
    close() {
      if (this.w) this.w.terminate();
      clearInterval(this.t);
    }
    poll() {
      for (const line of M.UTF8ToString(M._ucxapp_web_local_poll()).split('\n')) {
        const i = line.indexOf('\t');
        if (i > 0) (this.l[line.slice(0, i)] || []).forEach(fn => fn({ data: line.slice(i + 1) }));
        if (i > 0) tap(line.slice(0, i), line.slice(i + 1));
      }
    }
  }
  window.EventSource = function (url, opts) {
    return new URL(url, location.href).pathname === '/events' ? new LocalEvents() : new RealEventSource(url, opts);
  };

  /* ---- what the page's address asks for. ?run=<command>: a first command, run once the module is connected
     (a click on a connect button says yes to it; a module that connects by itself asks first). ?link=<name>:
     another page of this site may listen to the app and run commands in it, over the BroadcastChannel
     'ucxapp-<name>'. It hears {ev:'out'|'evt', data: text}, {ev:'done', data: exit code}, {ev:'module', on},
     {ev:'ran', run} for a command of its own that started and {ev:'busy', run} for one that could not; it says
     {run: '<command>'} or {ask: 'module'}. A command from either is typed into the command line, so it is in
     the log, a dangerous one asks as always, and web.* is refused. A page that has the app in a frame, out of
     sight, connects for it: {connect: {index, vid, pid}} opens a serial port the site was granted (that page
     showed the browser's list; the port is found as the remembered one is), {connect: 'virtual'} or one of the
     virtual modules' files a virtual module, {disconnect: true} is the Disconnect button. The answer is
     {ev:'module', on}, with why when a port did not open. {port: {index, vid, pid}} gives another granted port
     (a GNSS receiver, an IMU, a modem) a name for a command, as a command's Pick port does: the answer is
     {ev:'port', name: 'serial1', label, what, baud} (what it was heard to be, null when silent) or
     {ev:'port', why}. ---- */
  /* kept for the tab: the page takes its query off the address, and the first visit reloads for isolation */
  if (location.search.length > 1) sessionStorage.setItem('ucxq', location.search);
  const ASKED = new URLSearchParams(sessionStorage.getItem('ucxq') || '');
  const line = t => (typeof t === 'string' && t.length <= 200 && !/[\x00-\x1f]/.test(t) ? t.trim() : '');
  const LINK = /^[a-z0-9-]{1,24}$/.test(ASKED.get('link') || '') && window.BroadcastChannel
    ? new BroadcastChannel('ucxapp-' + ASKED.get('link')) : null;
  let first = line(ASKED.get('run')), clicked = false, connecting = false, moduleOn = false;

  /* true when the command line took it: the page runs one command at a time */
  function type(text) {
    const cmd = document.getElementById('cmd'), run = document.getElementById('run');
    if (!M || !cmd || !run || run.disabled || M._ucxapp_web_local_busy()) return false;
    cmd.value = text;
    run.click();
    return true;
  }
  function module(on) {
    moduleOn = on;
    if (LINK) LINK.postMessage({ ev: 'module', on });
  }
  async function runFirst() {
    const c = first;
    first = '';
    const note = document.getElementById('wsrun');
    if (note) note.remove();
    if (!c) return;
    if (!clicked && !(window.ucxAsk && await window.ucxAsk('The link that opened this page asks to run "' + c +
      '" now that the module is connected.', { ok: 'Run', cancel: true }))) return;
    for (let i = 0; !type(c) && i < 50; i++) await new Promise(r => setTimeout(r, 100));
  }
  /* every event of the app's stream passes here, after the page has had it */
  function tap(name, data) {
    if (LINK && (name === 'out' || name === 'evt')) {
      try { LINK.postMessage({ ev: name, data: JSON.parse(data) }); } catch (e) { /* not text: the page's own */ }
    }
    if (name !== 'done') return;
    if (LINK) LINK.postMessage({ ev: 'done', data: +data });
    if (connecting) {
      connecting = false;
      module(+data === 0 && !!(port || virt));
      if (moduleOn) runFirst();
    }
  }
  if (LINK) {
    LINK.onmessage = e => {
      const d = e.data || {}, c = line(d.run);
      if (d.ask === 'module') LINK.postMessage({ ev: 'module', on: moduleOn });
      else if (d.connect) linkConnect(d.connect);
      else if (d.port) linkPort(d.port);
      else if (d.disconnect === true) disconnect(true);
      else if (c) LINK.postMessage({ ev: type(c) ? 'ran' : 'busy', run: c });
    };
  }

  /* ---- Web Serial: the module's UART ---- */
  function serialWrite(ptr, len, n) {
    const bytes = M.HEAPU8.slice(ptr, ptr + len);
    M._free(ptr);
    if (n) { if (picked[n] && picked[n].writer) picked[n].writer.write(bytes).catch(e => console.warn('serial write', e)); }
    else if (virt) virtWrite(bytes);
    else if (writer) writer.write(bytes).catch(e => console.warn('serial write', e));
  }

  function rx(bytes) {
    const p = M._malloc(bytes.length);
    M.HEAPU8.set(bytes, p);
    M._ucxapp_webserial_rx(p, bytes.length);
    M._free(p);
  }

  /* ---- the virtual module: exact command or * ? pattern [state] -> response lines, then URCs; lists of lists
     answer in turn, \x01 starts binary data (like tests/harness/vucx) */
  function lookup(v, table, cmd) {
    /* the module takes "ati9" as well as "ATI9"; parameters keep their case */
    if (/^at/i.test(cmd)) cmd = cmd.replace(/^[^=?]*/, s => s.toUpperCase());
    for (const exact of [true, false]) {
      for (const [key, lines] of Object.entries(table || {})) {
        const at = key.indexOf(' ['), pattern = at < 0 ? key : key.slice(0, at);
        const cond = at < 0 ? [] : key.slice(at + 2, -1).split(' ').filter(Boolean);
        const re = '^' + pattern.replace(/[.+^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*').replace(/\?/g, '.') + '$';
        if (!(exact ? pattern === cmd : new RegExp(re).test(cmd))) continue;
        if (!cond.every(c => (v.state[c.split('=')[0]] || '') === c.slice(c.indexOf('=') + 1))) continue;
        if (lines.length && lines.every(Array.isArray)) {
          const n = v.turn[key] || 0;
          v.turn[key] = n + 1;
          return lines[n % lines.length];
        }
        return lines;
      }
    }
    return null;
  }

  function virtSend(v, lines) {
    if (virt !== v) return;
    const enc = new TextEncoder(), out = [];
    for (const line of lines) {
      if (Array.isArray(line)) {   /* [text, bytes]: binary data from a socket read */
        out.push(...enc.encode('\r\n' + line[0]), 1, line[1].length >> 8, line[1].length & 0xff, ...line[1]);
        continue;
      }
      const i = line.indexOf('\x01'), text = i < 0 ? line : line.slice(0, i);
      out.push(...enc.encode('\r\n' + text));
      if (i >= 0) {
        const data = Array.from(line.slice(i + 1), c => c.charCodeAt(0) & 0xff);   /* latin-1, like the harness */
        out.push(1, data.length >> 8, data.length & 0xff, ...data);
      }
    }
    out.push(13, 10);
    rx(new Uint8Array(out));
  }

  /* uploaded certificates by name; the fingerprint is the SHA-256 of the DER, as the module and the harness give */
  function certHandle(v, cmd, data) {
    let m = /^AT\+USECUB=\d+,"([^"]+)"/.exec(cmd);
    if (m && data.length) {
      (v.certs = v.certs || {})[m[1]] = data;
      return null;
    }
    m = /^AT\+USECD="([^"]+)",0$/.exec(cmd);
    const cert = m && v.certs && v.certs[m[1]];
    if (!cert || !crypto.subtle) return null;
    const pem = /-----BEGIN [^-]+-----([\s\S]*?)-----END/.exec(String.fromCharCode(...cert));
    const der = pem ? Uint8Array.from(atob(pem[1].replace(/\s+/g, '')), c => c.charCodeAt(0)) : cert;
    return crypto.subtle.digest('SHA-256', der).then(h =>
      ['+USECD:0,' + Array.from(new Uint8Array(h), x => x.toString(16).padStart(2, '0')).join('').toUpperCase(), 'OK']);
  }

  /* our own GATT server (gatt_server in the profile), as GattServer in tests/harness/vucx: handles count up from 40
     since the last reboot (a service on the next multiple of 20, a characteristic declaration/value/CCCD, a descriptor
     one); URC lines name the first characteristic matching {h:uuid} or {c:uuid} (its CCCD) and are left out when there
     is none; those of AT+UBTGSA only see the services being activated */
  function gattHandle(v, cmd) {
    const g = v.gatt = v.gatt || { next: 40, chars: [], active: 0 };
    if (cmd.startsWith('AT+UBTGS=')) {
      const service = Math.ceil(g.next / 20) * 20;
      g.next = service + 1;
      return ['+UBTGS:' + service, 'OK'];
    }
    const m = /^AT\+UBTG(C|HCC)=([0-9A-Fa-f]*)/.exec(cmd);
    if (m) {
      const value = g.next + 1, cccd = g.next + 2;
      g.next += 3;
      g.chars.push([m[2].toUpperCase(), value, cccd]);
      return ['+UBTG' + m[1] + ':' + value + ',' + cccd, 'OK'];
    }
    if (!cmd.startsWith('AT+UBTGD=')) return null;
    g.next++;
    return ['+UBTGD:' + (g.next - 1), 'OK'];
  }

  function gattFill(v, lines, cmd) {
    if (!v.gatt_server || !lines) return lines;
    const g = v.gatt || { chars: [], active: 0 };
    const chars = cmd === 'AT+UBTGSA' ? g.chars.slice(g.active) : g.chars;
    const out = [];
    for (const line of lines) {
      let missing = false;
      const text = typeof line !== 'string' ? line : line.replace(/\{([hc]):([0-9A-Fa-f]+)\}/g, (all, kind, prefix) => {
        const hit = chars.find(c => c[0] && c[0].startsWith(prefix.toUpperCase()));
        if (!hit) missing = true;
        return hit ? String(hit[kind === 'h' ? 1 : 2]) : all;
      });
      if (!missing) out.push(text);
    }
    return out;
  }
  function virtWrite(bytes) {
    const v = virt, b = new Uint8Array(v.buf.length + bytes.length);
    b.set(v.buf);
    b.set(bytes, v.buf.length);
    v.buf = b;
    for (;;) {
      const cr = v.buf.indexOf(13), soh = v.buf.indexOf(1);
      let end, next, data = new Uint8Array(0);
      if (soh >= 0 && (cr < 0 || soh < cr)) {
        if (v.buf.length < soh + 3) break;
        next = soh + 3 + (v.buf[soh + 1] << 8 | v.buf[soh + 2]);   /* binary data follows the command */
        if (v.buf.length < next) break;
        end = soh;
        data = v.buf.slice(soh + 3, next);
      } else if (cr >= 0) {
        end = cr;
        next = cr + 1;
      } else {
        break;
      }
      const cmd = new TextDecoder().decode(v.buf.slice(0, end)).trim();
      v.buf = v.buf.slice(next);
      if (!cmd) continue;
      const cert = certHandle(v, cmd, data);
      if (cert) {
        cert.then(lines => soon(() => virtSend(v, lines)));
        continue;
      }
      const net = cmd.startsWith('AT') ? ftBle(v, cmd) || (v.net ? netHandle(v, cmd, data) : null) : null;
      Object.assign(v.state, lookup(v, v.state_set, cmd) || {});
      const reply = net ? net[0] : lookup(v, v.commands, cmd) || (v.gatt_server && gattHandle(v, cmd)) || v.default;
      if (cmd === 'AT+CPWROFF') v.gatt = null;
      const urcs = gattFill(v, net ? (net[1].length ? net[1] : null) : lookup(v, v.urcs, cmd), cmd);
      if (cmd === 'AT+UBTGSA' && v.gatt) v.gatt.active = v.gatt.chars.length;
      /* not setTimeout: a hidden tab runs those once a second (once a minute after five), and every AT
         command would wait that long */
      soon(() => {
        virtSend(v, reply);
        if (urcs) soon(() => virtSend(v, urcs));
      });
    }
  }

  const soonQueue = [], soonChannel = new MessageChannel();
  soonChannel.port1.onmessage = () => { const f = soonQueue.shift(); if (f) f(); };
  function soon(f) {
    soonQueue.push(f);
    soonChannel.port2.postMessage(0);
  }

  /* ---- the network behind the virtual module (AT+USO*), as Network in tests/harness/vucx: an echo, a CoAP
     server or an NTRIP caster (its test stream, then an RTCM 1005 once a second) at the far end ---- */
  const unhex = h => new Uint8Array((String(h || '').match(/../g) || []).map(x => parseInt(x, 16)));

  function netNew(v, proto, port) {
    let n = 0;
    while (v.socks[n]) n++;
    v.socks[n] = { proto, port: port || 0, rx: [], state: 0, status: 1 };
    return n;
  }

  function netAvail(v, n) {
    const s = v.socks[n], len = s ? s.rx.reduce((a, x) => a + x[2].length, 0) : 0;
    return len ? [`+UESODA:${n},${len}`] : [];
  }

  function netServe(v, n, s, data, ip = '192.168.1.10', port = s.port) {
    const kind = v.net.servers[String(s.port)] || 'echo';
    if (kind === 'ntrip' && s.state === 0) {
      const head = new TextEncoder().encode('ICY 200 OK\r\n\r\n'), body = unhex(v.net.ntrip), b = new Uint8Array(head.length + body.length);
      b.set(head);
      b.set(body, head.length);
      s.state = 1;
      s.rx.push([ip, port, b]);
      s.timer = setInterval(() => {
        if (virt !== v || v.socks[n] !== s) { clearInterval(s.timer); return; }
        s.rx.push([ip, port, unhex(v.net.rtcm)]);
        virtSend(v, netAvail(v, n));
      }, 1000);
    } else if (kind === 'coap' && data.length >= 4) {
      const tkl = data[0] & 0x0f, type = (data[0] >> 4) & 3;
      const head = [0x40 | ((type === 0 ? 2 : 1) << 4) | tkl, 0x45, ...data.slice(2, 4 + tkl)];
      s.rx.push([ip, port, new Uint8Array([...head, 0xff, ...new TextEncoder().encode('21.5')])]);
    } else if (kind === 'ntp' && data.length >= 48) {
      const b = new Uint8Array(48), sec = (Math.floor(Date.now() / 1000) + 2208988800) >>> 0;
      b[0] = 0x24;
      b[1] = 2;
      new DataView(b.buffer).setUint32(40, sec);
      s.rx.push([ip, port, b]);
    } else if (kind === 'tftp' && data.length >= 4) {
      const op = (data[0] << 8) | data[1];
      if (op === 1) {   /* RRQ: one short DATA block is the whole file */
        const end = data.indexOf(0, 2), name = String.fromCharCode(...data.slice(2, end < 0 ? data.length : end));
        s.rx.push([ip, port, new Uint8Array([0, 3, 0, 1, ...new TextEncoder().encode(`vucx demo file ${name}\n`)])]);
      } else if (op === 2 || op === 3) {   /* WRQ, DATA: acknowledge */
        s.rx.push([ip, port, new Uint8Array([0, 4, op === 3 ? data[2] : 0, op === 3 ? data[3] : 0])]);
      }
    } else if (kind === 'http') {
      const head = String.fromCharCode(...data.slice(0, 5)) === 'HEAD ';
      s.rx.push([ip, port, new TextEncoder().encode(`HTTP/1.1 200 OK\r\nDate: ${new Date().toUTCString()}\r\n` +
        'Content-Type: text/html\r\nContent-Length: 17\r\nConnection: close\r\n\r\n' + (head ? '' : '<html>vucx</html>'))]);
    } else if (kind === 'ft') {   /* [len u16][channel][packet] frames both ways; the replies go as one read */
      let acc = s.acc = concat(s.acc || new Uint8Array(0), data);
      const out = [];
      while (acc.length >= 3 && acc.length >= 3 + (acc[0] | acc[1] << 8)) {
        const n = 3 + (acc[0] | acc[1] << 8);
        for (const [isData, pkt] of ftPacket(v, s, acc[2] === 1, acc.slice(3, n))) {
          out.push(pkt.length & 0xff, pkt.length >> 8, isData ? 1 : 0, ...pkt);
        }
        acc = s.acc = acc.slice(n);
      }
      if (out.length) s.rx.push([ip, port, new Uint8Array(out)]);
    } else if (kind === 'echo') {
      s.rx.push([ip, port, data]);
    }
  }

  /* the ft file server (ft.on on the other module), as FtServer in tests/harness/vucx: one client packet in, the
     replies out as [data, packet]: a whole window of blocks, the next on each ACK, an ACK every 8 upload blocks */
  const concat = (a, b) => { const c = new Uint8Array(a.length + b.length); c.set(a); c.set(b, a.length); return c; };
  const le16 = x => [x & 0xff, (x >> 8) & 0xff], le32 = x => [x & 0xff, (x >> 8) & 0xff, (x >> 16) & 0xff, (x >>> 24) & 0xff];
  let crcTable = null;
  function crc32(b) {
    if (!crcTable) {
      crcTable = new Uint32Array(256);
      for (let i = 0; i < 256; i++) {
        let c = i;
        for (let k = 0; k < 8; k++) c = c & 1 ? 0xEDB88320 ^ (c >>> 1) : c >>> 1;
        crcTable[i] = c >>> 0;
      }
    }
    let c = 0xffffffff;
    for (const x of b) c = crcTable[(c ^ x) & 0xff] ^ (c >>> 8);
    return (c ^ 0xffffffff) >>> 0;
  }

  function ftWindow(st, base) {
    const out = [], blocks = Math.floor(st.body.length / st.blk) + 1;
    for (let b = base; b < Math.min(base + 8, blocks); b++) {
      out.push([true, new Uint8Array([...le16(b), ...st.body.slice(b * st.blk, (b + 1) * st.blk)])]);
    }
    return out;
  }

  function ftPacket(v, link, isData, pkt) {
    const ft = v.ft = v.ft || {
      files: { 'notes.txt': new TextEncoder().encode('notes.txt: a demo file on the virtual ft server\n'),
               'big.bin': Uint8Array.from({ length: 20000 }, (_, i) => (i * 7 + (i >> 8)) & 0xff) },
      links: new Map() };
    if (!ft.links.has(link)) ft.links.set(link, {});
    const st = ft.links.get(link), u16 = a => pkt[a] | pkt[a + 1] << 8;
    const u32 = a => (pkt[a] | pkt[a + 1] << 8 | pkt[a + 2] << 16 | pkt[a + 3] << 24) >>> 0;
    const text = a => String.fromCharCode(...pkt.slice(a)), clear = () => Object.keys(st).forEach(k => delete st[k]);
    const ctrl = bytes => [false, new Uint8Array(bytes)];
    if (isData) {
      if (st.mode !== 'put' || pkt.length < 2) return [];
      if (u16(0) !== st.want) return [ctrl([0x85, ...le16(st.want)])];
      st.buf = concat(st.buf, pkt.slice(2));
      st.want++;
      st.since++;
      if (pkt.length - 2 < st.blk) {   /* the short block ends the file */
        const ok = st.buf.length === st.size && crc32(st.buf) === st.crc;
        if (ok) ft.files[st.name] = st.buf;
        const out = [ctrl([0x85, ...le16(st.want)]), ctrl([0x87, ok ? 0 : 6])];
        clear();
        return out;
      }
      if (st.since >= 8) {
        st.since = 0;
        return [ctrl([0x85, ...le16(st.want)])];
      }
      return [];
    }
    if (!pkt.length) return [];
    const op = pkt[0];
    if (op === 0x01 || op === 0x07) {   /* GET, GET from an offset */
      const hdr = op === 0x07 ? 7 : 3, f = ft.files[text(hdr)], off = op === 0x07 ? u32(3) : 0;
      if (!f || off > f.length || u16(1) < 16) return [ctrl([0x81, f ? 4 : 1])];
      clear();
      Object.assign(st, { mode: 'get', body: f.slice(off), blk: u16(1) });
      return [ctrl([0x81, 0, ...le32(f.length), ...le32(crc32(f))])].concat(ftWindow(st, 0));
    }
    if (op === 0x05 && st.mode === 'get') {
      if (u16(1) > Math.floor(st.body.length / st.blk)) { clear(); return []; }
      return ftWindow(st, u16(1));
    }
    if (op === 0x02 || op === 0x08) {   /* PUT, PUT resume (no .part is kept: it starts over) */
      if (pkt.length < 12 || u16(1) < 16) return [ctrl([0x80 | op, 4])];
      clear();
      Object.assign(st, { mode: 'put', blk: u16(1), size: u32(3), crc: u32(7), name: text(11), buf: new Uint8Array(0),
                          want: 0, since: 0 });
      return [ctrl(op === 0x08 ? [0x88, 0, 0, 0, 0, 0] : [0x82, 0])];
    }
    if (op === 0x03) {
      return Object.entries(ft.files).map(([n, f]) => ctrl([0x83, 0, ...le32(f.length), ...new TextEncoder().encode(n)]))
        .concat([ctrl([0x83, 0xff])]);
    }
    if (op === 0x04) {
      const name = text(1), had = name in ft.files;
      delete ft.files[name];
      return [ctrl([0x84, had ? 0 : 1])];
    }
    if (op === 0x06) clear();
    return [];
  }

  /* a write to the BLE peer's ft CTRL/DATA characteristic: the replies come back as notifications */
  function ftBle(v, cmd) {
    const m = /^AT\+UBTGWNR=(\d+),(\d+),([0-9A-Fa-f]*)$/.exec(cmd);
    if (!m || !v.ft_peer || !v.ft_peer.includes(+m[2])) return null;
    const [ctrlH, dataH] = v.ft_peer, hex = b => Array.from(b, x => x.toString(16).padStart(2, '0')).join('').toUpperCase();
    const out = ftPacket(v, 'ble', +m[2] === dataH, unhex(m[3]));
    return [['OK'], out.map(([d, p]) => `+UEBTGCN:${m[1]},${d ? dataH : ctrlH},${hex(p)}`)];
  }

  /* [response lines, URC lines] for a socket command, null for any other command */
  function netHandle(v, cmd, data) {
    let m;
    if ((m = /^AT\+USOCR=(\d+)(?:,\d+)?$/.exec(cmd))) return [[`+USOCR:${netNew(v, +m[1])}`, 'OK'], []];
    if ((m = /^AT\+USOC=(\d+),"?([^",]*)"?,(\d+)$/.exec(cmd)) && v.socks[m[1]]) {
      Object.assign(v.socks[m[1]], { port: +m[3], status: 2 });
      return [['OK'], [`+UESOC:${m[1]}`]];
    }
    if ((m = /^AT\+USOWB=(\d+),?$/.exec(cmd)) && v.socks[m[1]]) {
      netServe(v, +m[1], v.socks[m[1]], data);
      return [[`+USOWB:${m[1]},${data.length}`, 'OK'], netAvail(v, m[1])];
    }
    if ((m = /^AT\+USOSTB=(\d+),([\d.]+),(\d+),?$/.exec(cmd)) && v.socks[m[1]]) {
      netServe(v, -1, Object.assign({}, v.socks[m[1]], { port: +m[3] }), data, m[2], +m[3]);
      return [[`+USOSTB:${m[1]},${data.length}`, 'OK'], netAvail(v, m[1])];
    }
    if ((m = /^AT\+USOR(F?)B=(\d+),(\d+)$/.exec(cmd)) && v.socks[m[2]]) {
      const rx = v.socks[m[2]].rx, size = +m[3];
      let [ip, port, chunk] = rx.length ? rx.shift() : ['0.0.0.0', 0, new Uint8Array(0)];
      if (chunk.length > size && !m[1]) rx.unshift([ip, port, chunk.slice(size)]);
      chunk = chunk.slice(0, size);
      return [[[m[1] ? `+USORFB:${m[2]},${ip},${port}` : `+USORB:${m[2]}`, chunk], 'OK'], []];
    }
    if ((m = /^AT\+USOCL=(\d+)$/.exec(cmd))) {
      const s = v.socks[m[1]];
      if (s) { clearInterval(s.timer); delete v.socks[m[1]]; }
      return [[s ? 'OK' : 'ERROR'], []];
    }
    if ((m = /^AT\+USO([BL])=(\d+)(?:,(\d+))?$/.exec(cmd)) && v.socks[m[2]]) {
      const port = +(m[3] || 0);
      Object.assign(v.socks[m[2]], { port, status: m[1] === 'L' ? 3 : 1 });
      if (m[1] === 'L' && v.net.accept.includes(port)) return [['OK'], [`+UESOIC:${netNew(v, 6, port)},192.168.1.10,${m[2]}`]];
      if (m[1] === 'B' && v.socks[m[2]].proto === 17 && v.net.accept.includes(port)) {
        v.socks[m[2]].rx.push(['192.168.1.10', 50000, new TextEncoder().encode('hello from the vucx demo client')]);
        return [['OK'], netAvail(v, m[2])];
      }
      return [['OK'], []];
    }
    if (cmd === 'AT+USOST?') return [Object.entries(v.socks).map(([n, s]) => `+USOST:${n},${s.proto},${s.status}`).concat(['OK']), []];
    /* SPS: the BLE peer echoes (perf.echo sps on module B) */
    const sps = v.sps = v.sps || {};
    if ((m = /^AT\+USPSC=(\d+)(?:,\d+)?$/.exec(cmd))) {
      sps[m[1]] = new Uint8Array(0);
      return [['OK'], [`+UESPSC:${m[1]}`]];
    }
    if ((m = /^AT\+USPSWB=(\d+),?$/.exec(cmd)) && sps[m[1]]) {
      const b = new Uint8Array(sps[m[1]].length + data.length);
      b.set(sps[m[1]]);
      b.set(data, sps[m[1]].length);
      sps[m[1]] = b;
      return [[`+USPSWB:${m[1]},${data.length}`, 'OK'], [`+UESPSDA:${m[1]},${b.length}`]];
    }
    if ((m = /^AT\+USPSRB=(\d+),(\d+)$/.exec(cmd)) && sps[m[1]]) {
      const chunk = sps[m[1]].slice(0, +m[2]);
      sps[m[1]] = sps[m[1]].slice(+m[2]);
      return [[[`+USPSRB:${m[1]}`, chunk], 'OK'], []];
    }
    return null;
  }

  async function readLoop() {
    while (port && port.readable && reading) {
      reader = port.readable.getReader();
      try {
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          rx(value);
        }
      } catch (e) {
        /* overrun, framing, parity and break errors are recoverable: port.readable is a new stream and the
           loop goes on; a lost port (unplugged) leaves port.readable null and ends it */
        if (reading) console.warn('serial read', e);
      } finally {
        reader.releaseLock();
        reader = null;
      }
    }
    if (reading) disconnect();   /* unplugged or failed */
  }

  function exec(cmd) {
    return local('POST', '/api/exec?cmd=' + encodeURIComponent(cmd));
  }

  /* ---- more serial ports: a GNSS receiver, an IMU, a modem. The user picks one in a command's port field (the
     browser's own list of ports), it gets a name, serial1 to serial3, and the app opens it by that name at the
     baud rate its command asks for (u_port_uart_webserial.c). ---- */
  const picked = [null, null, null, null];   /* [n] = { port, label, writer, reader, loop, reading, q } */
  function pickedOpen(n, baud) {
    const x = picked[n];
    if (!x) { M._ucxapp_webserial_port_ready(n, -1); return; }
    x.q = x.q.then(async () => {
      try {
        await x.port.open({ baudRate: baud, bufferSize: 65536 });
      } catch (e) {
        console.warn('serial' + n + ' open', e);
        M._ucxapp_webserial_port_ready(n, -1);
        return;
      }
      x.writer = x.port.writable.getWriter();
      x.reading = true;
      M._ucxapp_webserial_port_ready(n, 1);
      x.loop = (async () => {
        while (x.reading && x.port.readable) {
          x.reader = x.port.readable.getReader();
          try {
            for (;;) {
              const { value, done } = await x.reader.read();
              if (done) break;
              if (value && value.length) {
                const p = M._malloc(value.length);
                M.HEAPU8.set(value, p);
                M._ucxapp_webserial_port_rx(n, p, value.length);
                M._free(p);
              }
            }
          } catch (e) {
            if (x.reading) console.warn('serial' + n + ' read', e);   /* an overrun: the port has a new stream */
          } finally {
            x.reader.releaseLock();
            x.reader = null;
          }
        }
        if (x.reading) { x.reading = false; M._ucxapp_webserial_port_ready(n, 0); }   /* unplugged */
      })();
    });
  }
  function pickedClose(n) {
    const x = picked[n];
    if (!x) return;
    x.q = x.q.then(async () => {
      const step = async f => { try { await f(); } catch (e) { /* a lost port rejects: it is closed all the same */ } };
      x.reading = false;
      if (x.reader) await step(() => x.reader.cancel());
      if (x.loop) await step(() => x.loop);
      if (x.writer) { await step(() => x.writer.close()); await step(() => x.writer.releaseLock()); }
      x.writer = x.loop = null;
      await step(() => x.port.close());
    });
  }
  /* What a port's USB ids say of it, as ucxapp.py's detector reads them. A page is told the ids and nothing
     more: not the description, the serial number or which port of a two-port bridge it is. */
  const UBLOX = 0x1546, FTDI = 0x0403;
  function portKind(info) {
    const v = info.usbVendorId, pr = info.usbProductId, hex = n => (n || 0).toString(16).padStart(4, '0');
    if (v === UBLOX && pr >= 0x01A4 && pr <= 0x01A9) return 'u-blox GNSS, generation ' + (pr - 0x01A0);
    if (v === UBLOX) return 'u-blox ' + hex(pr);
    if (v === FTDI && EVK_FILTERS.some(f => f.usbProductId === pr)) return 'FTDI bridge (an EVK)';
    if (v === 0x1915 && pr === 0xC00A) return 'PPK2';
    return v ? 'USB ' + hex(v) + ':' + hex(pr) : 'a serial port';
  }
  /* The ports a command's field is most likely for come first; cancelling that list, or Shift, shows all. */
  function portFilters(cmd) {
    if (/^gnss\./.test(cmd)) return [{ usbVendorId: UBLOX }];
    if (/^cell\./.test(cmd)) return [{ usbVendorId: UBLOX }, { usbVendorId: FTDI }];
    if (/^ppk\./.test(cmd)) return [{ usbVendorId: 0x1915, usbProductId: 0xC00A }];
    /* an IMU sits behind a USB-UART bridge: WCH (CH340), Silicon Labs (CP210x), FTDI, Prolific */
    if (/^imu\./.test(cmd)) return [0x1A86, 0x10C4, FTDI, 0x067B].map(usbVendorId => ({ usbVendorId }));
    if (/^fw\./.test(cmd)) return EVK_FILTERS;
    return null;
  }
  /* What the ids cannot say, a second of listening can: a receiver talks unasked (NMEA, UBX), an AT port answers
     AT. Tried at the usual baud rates; the first that makes sense is the port's. null for a port that is silent. */
  const LISTEN_BAUDS = [38400, 9600, 115200, 460800];
  async function listen(p, baud, ask) {
    let reader = null, got = new Uint8Array(0);
    try {
      await p.open({ baudRate: baud, bufferSize: 65536 });
      if (ask) {
        const w = p.writable.getWriter();
        await w.write(new TextEncoder().encode('AT\r'));
        w.releaseLock();
      }
      reader = p.readable.getReader();
      const end = Date.now() + (ask ? 600 : 1200);
      while (Date.now() < end && got.length < 4096) {
        const left = end - Date.now();
        const r = await Promise.race([reader.read(), new Promise(res => setTimeout(() => res(null), left))]);
        if (!r || r.done) break;
        const all = new Uint8Array(got.length + r.value.length);
        all.set(got); all.set(r.value, got.length);
        got = all;
      }
    } catch (e) {
      got = new Uint8Array(0);   /* busy, or lost: nothing is known of it */
    }
    try { if (reader) { await reader.cancel(); reader.releaseLock(); } } catch (e) { /* closing */ }
    try { await p.close(); } catch (e) { /* not open */ }
    const text = new TextDecoder('latin1').decode(got);
    if (/\$(G[A-Z]|P)[A-Z]{3},[^\r\n]*\*[0-9A-F]{2}/.test(text)) return 'NMEA';
    if (/\xB5\x62[\s\S]{6}/.test(text)) return 'UBX';
    if (ask && /(^|\r|\n)OK\r/.test(text)) return 'AT';
    return null;
  }
  async function portTalks(p) {
    for (const baud of LISTEN_BAUDS) {
      const what = await listen(p, baud, false);
      if (what) return { what, baud };
    }
    return await listen(p, 115200, true) ? { what: 'AT', baud: 115200 } : null;
  }
  /* A port of this site gets the first free name, serial1 to serial3, or the name it had, and one that is new is
     listened to for what it is. named(n, listens) is called once it has its name, before the listening. */
  async function takePort(p, named) {
    if (p === port) return { why: 'That is the module\'s port: it is the one Connect module has open.' };
    let n = picked.findIndex(x => x && x.port === p);
    if (n < 0) n = picked.findIndex((x, i) => i > 0 && !x);
    if (n < 0) return { why: 'Three ports are picked already (serial1 to serial3): reload the page to pick others.' };
    const fresh = !picked[n];
    const x = picked[n] = picked[n] || { port: p, label: portKind(p.getInfo()), q: Promise.resolve(), talks: null };
    const listened = fresh && !x.writer;
    portList();
    if (named) named(n, listened);
    if (listened) {
      x.q = x.q.then(async () => { x.talks = await portTalks(p); });
      await x.q;
      x.label += x.talks ? ': ' + x.talks.what + ' at ' + x.talks.baud + ' baud' : ': silent';
      portList();
    }
    return { n, x, listened };
  }
  /* The browser's list of ports; the one picked gets the first free name, or the name it had, is listened to, and
     the baud rate found goes into the form's baud field when that is empty. */
  async function pickPort(input, e) {
    const form = input.closest('.c'), name = form && form.querySelector('b'), btn = e && e.currentTarget;
    const filters = !(e && e.shiftKey) && portFilters(name ? name.textContent : '');
    let p;
    try {
      p = await navigator.serial.requestPort(filters ? { filters } : {});
    } catch (err) {
      if (!filters) return;   /* none picked */
      try { p = await navigator.serial.requestPort({}); } catch (err2) { return; }
    }
    const took = await takePort(p, (n, listens) => {
      input.value = 'serial' + n;
      input.dispatchEvent(new Event('input', { bubbles: true }));
      if (listens && btn) { btn.disabled = true; btn.textContent = 'Listening...'; }
    });
    if (took.why) {
      (window.ucxAsk || alert)(took.why);
      return;
    }
    if (!took.listened) return;   /* known already, or open in the app */
    if (btn) { btn.disabled = false; btn.textContent = 'Pick port'; }
    const n = took.n, x = took.x, talks = x.talks;
    const baud = form && [...form.querySelectorAll('input')].find(i => /^baud/.test(i.placeholder || ''));
    if (talks && baud && !baud.value) {
      baud.value = String(talks.baud);
      baud.dispatchEvent(new Event('input', { bubbles: true }));
    }
    input.title = 'serial' + n + ': ' + x.label;
  }
  function portList() {
    let list = document.getElementById('wsports');
    if (!list) {
      list = document.createElement('datalist');
      list.id = 'wsports';
      document.body.appendChild(list);
    }
    list.replaceChildren(...picked.map((x, n) => x && new Option(x.label, 'serial' + n)).filter(Boolean));
  }
  /* The commands whose port is a serial port of this computer (elsewhere a port is a TCP or UDP one): the port
     field of their form gets the picked ports as its list and a button for the browser's list. */
  const SERIAL_CMDS = /^((gnss|imu|cell|ppk)\.(open|detect)|fw\.bootloader)$/;
  function portFields() {
    if (!navigator.serial) return;
    const dress = () => {
      for (const form of document.querySelectorAll('.c:not([data-wsp])')) {
        const name = form.querySelector('b');
        const input = name && SERIAL_CMDS.test(name.textContent) &&
          [...form.querySelectorAll('input')].find(i => /^port\b/.test(i.placeholder || ''));
        if (!name) continue;
        form.dataset.wsp = '1';
        if (!input) continue;
        input.dataset.wsp = '1';
        input.setAttribute('list', 'wsports');
        const pick = document.createElement('button');
        pick.type = 'button';
        pick.className = 'wspick';
        pick.textContent = 'Pick port';
        pick.title = 'Pick a serial port from the browser\'s list (a GNSS receiver, an IMU, a modem): it gets a ' +
          'name, serial1 to serial3, for this field, and is listened to for what it is and its baud rate. The list ' +
          'shows the likely ports first; Shift+click shows every serial port';
        pick.style.cssText = 'margin-left:0;flex:0 0 auto';
        pick.onclick = e => pickPort(input, e);
        input.before(pick);
      }
    };
    new MutationObserver(dress).observe(document.body, { childList: true, subtree: true });
    dress();
  }

  function connected(yes) {
    document.getElementById('wsc').textContent = yes ? 'Disconnect module' : 'Connect module';
    document.getElementById('wsv').hidden = yes;
    document.getElementById('wsvm').hidden = yes;
  }

  async function devConnect(quiet) {
    const mine = port || virt;
    connected(true);
    await closing;
    if ((port || virt) !== mine) return;   /* closed again while the previous close finished */
    M._ucxapp_webserial_ready(1);
    if (quiet) return exec('dev.connect webserial');   /* the caller's own command is about to run */
    const cmd = document.getElementById('cmd'), run = document.getElementById('run');
    connecting = true;   /* its 'done' says whether the module is there (tap) */
    if (cmd && run) { cmd.value = 'dev.connect webserial'; run.click(); } else exec('dev.connect webserial');
  }

  /* The app sees a dead port first (writes fail, reads end), then dev.disconnect closes its side. */
  async function disconnect(forget) {
    if (!port && !virt) return;
    if (forget === true) {
      if (port) localStorage.removeItem(LAST_PORT);
      localStorage.removeItem(LAST_VIRTUAL);
    }
    const p = port, w = writer;
    reading = false;
    port = writer = virt = null;
    M._ucxapp_webserial_ready(0);
    connected(false);
    connecting = false;
    if (moduleOn) module(false);
    /* a command still running on the dead port (dev.summary times out) answers 409: retry until it is
       queued, then wait until it has run; the next connect waits for this so it finds the module closed */
    const wait = () => new Promise(r => setTimeout(r, 100));
    closing = (async () => {
      /* each step on its own: a dead port rejects the writer's close, and the port only closes once the
         writer's lock is released */
      const step = async (what, f) => { try { await f(); } catch (e) { console.warn('serial close: ' + what, e); } };
      if (reader) await step('reader', () => reader.cancel());
      await step('loop', () => loop);
      if (w) {
        await step('writer', () => w.close());
        await step('writer lock', () => w.releaseLock());
      }
      if (p) await step('port', () => p.close());
      for (let i = 0; (await exec('dev.disconnect')).status === 409 && i < 600; i++) await wait();
      for (let i = 0; M._ucxapp_web_local_busy() && i < 600; i++) await wait();
    })();
    await closing;
  }

  async function connectVirtual(file, quiet) {
    await ready;
    try {
      const r = await realFetch(file);
      const t = await r.json();
      virt = Object.assign(t, { state_set: t.state, state: {}, turn: {}, buf: new Uint8Array(0), net: t.sockets, socks: {} });
    } catch (e) {
      (window.ucxAsk || alert)('Could not load the virtual module: ' + e.message);
      return;
    }
    if (!quiet) localStorage.setItem(LAST_VIRTUAL, file);   /* not the demo's: it borrows one for a run */
    await devConnect(quiet);
  }

  async function openPort(p) {
    await closing;   /* a close still under way holds the port: opening it now fails with 'already open' */
    await p.open({ baudRate: 115200, bufferSize: 65536 });
    port = p;
    localStorage.removeItem(LAST_VIRTUAL);
    const ports = await navigator.serial.getPorts(), info = p.getInfo();
    localStorage.setItem(LAST_PORT, JSON.stringify({ index: ports.indexOf(p), vid: info.usbVendorId,
      pid: info.usbProductId }));
    writer = port.writable.getWriter();
    reading = true;
    loop = readLoop();
    devConnect();
  }

  /* A port this site was granted before: the one at that index if it is still the same USB device, else the
     first one with the same vendor and product id. */
  async function grantedPort(want) {
    if (!want || !navigator.serial) return null;
    const ports = await navigator.serial.getPorts();
    const same = p => { const i = p.getInfo(); return i.usbVendorId === want.vid && i.usbProductId === want.pid; };
    return ports[want.index] && same(ports[want.index]) ? ports[want.index] : ports.find(same) || null;
  }
  async function lastPort() {
    let last;
    try {
      last = JSON.parse(localStorage.getItem(LAST_PORT));
    } catch (e) {
      last = null;
    }
    return grantedPort(last);
  }

  function isPort(want) {
    const id = n => n === undefined || (Number.isInteger(n) && n >= 0 && n <= 0xFFFF);
    return !!want && typeof want === 'object' && Number.isInteger(want.index) && want.index >= 0 && id(want.vid) && id(want.pid);
  }
  /* A port for a command, asked for over the link: it gets its name as one picked in a command's port field does */
  async function linkPort(want) {
    const say = d => LINK.postMessage(Object.assign({ ev: 'port' }, d));
    if (!isPort(want)) return say({ why: 'not a port' });
    const p = await grantedPort(want);
    if (!p) return say({ why: 'this site was not granted that port' });
    const took = await takePort(p);
    if (took.why) return say({ why: took.why });
    const talks = took.x.talks;
    say({ name: 'serial' + took.n, label: took.x.label, what: talks ? talks.what : null, baud: talks ? talks.baud : null });
  }

  /* A connect asked for over the link (above). With a module already there, or on its way, the answer is how it
     stands: the link is told when it has come. */
  async function linkConnect(want) {
    const say = why => LINK.postMessage(why ? { ev: 'module', on: false, why } : { ev: 'module', on: moduleOn });
    if (port || virt || opening) return say();
    if (typeof want === 'string') {
      const pick = document.getElementById('wsvm');
      const file = want === 'virtual' ? (pick ? pick.value : VIRTUAL[0][0]) : want;
      if (!VIRTUAL.some(v => v[0] === file)) return say('no such virtual module');
      if (pick && pick.value !== file) { pick.value = file; pick.onchange(); }
      return connectVirtual(file);
    }
    if (!isPort(want)) return say('not a port');
    opening = true;
    try {
      await ready;
      const p = await grantedPort(want);
      if (!p) throw new Error('this site was not granted that port');
      await openPort(p);
    } catch (e) {
      port = null;
      say('could not open the port: ' + e.message);
    } finally {
      opening = false;
    }
  }

  async function reopen() {
    if (port || virt || opening) return;
    opening = true;
    try {
      await ready;
      const p = await lastPort();
      /* After a reload the old page may still hold the port for a moment: retry before giving up. */
      for (let i = 0; p && !port && !virt; i++) {
        try {
          await openPort(p);
        } catch (e) {
          port = null;
          if (i >= 20) throw e;
          await new Promise(r => setTimeout(r, 150));
        }
      }
    } catch (e) {
      port = null;
      console.warn('reopen last port', e);   /* busy in another tab or app: the button still works */
    } finally {
      opening = false;
    }
  }

  /* What the picker lists first: the EVKs' USB serial bridges (as ucxapp.py's detector: FTDI on the EVKs, u-blox) */
  const EVK_FILTERS = [0x6010, 0x6011, 0x6014, 0x601C, 0x6015].map(pid => ({ usbVendorId: 0x0403, usbProductId: pid }))
    .concat([{ usbVendorId: 0x1546 }]);

  /* The picker shows the known EVKs; Shift+click, or cancelling it and asking for all, lists every serial port. */
  async function connect(e) {
    if (port || virt) return disconnect(true);
    clicked = true;
    if (!navigator.serial) {
      (window.ucxAsk || alert)(noSerialReason());
      return;
    }
    if (opening) return;   /* a second click while the port opens */
    opening = true;
    try {
      await ready;
      let all = !!(e && e.shiftKey);
      for (;;) {
        try {
          await openPort(await navigator.serial.requestPort(all ? {} : { filters: EVK_FILTERS }));
          return;
        } catch (err) {
          port = null;
          if (err.name !== 'NotFoundError') {
            (window.ucxAsk || alert)('Could not open the port: ' + err.message);
            return;
          }
          if (all || !window.ucxAsk || !await window.ucxAsk('No u-connectXpress EVK picked. The list only shows ' +
            'known EVK USB bridges (FTDI, u-blox); a module on another USB-UART is in the full list.',
            { ok: 'Show all ports', cancel: true })) return;
          all = true;
        }
      }
    } finally {
      opening = false;
    }
  }

  function addButton(id, text, title, onclick) {
    const files = document.getElementById('more') || document.getElementById('files');
    const btn = document.createElement('button');
    btn.id = id;
    btn.textContent = text;
    btn.title = title;
    btn.onclick = onclick;
    files.parentNode.insertBefore(btn, files);
  }

  /* Web Serial is Chromium only (Chrome, Edge, Opera) and needs https or localhost. */
  function noSerialReason() {
    if (navigator.serial) return '';
    if (!window.isSecureContext) return 'Web Serial needs https or localhost.';
    return 'This browser has no Web Serial (Firefox, Safari and phones), so this is a virtual module. Use Chrome ' +
      'or Edge on a desktop to connect a real one.';
  }

  /* [site file, radios for the label, matching modules for the tooltip]; the first is the default */
  const VIRTUAL = [
    ['valma-w1.json', 'Wi-Fi + BLE + Thread', 'ALMA-W1 with Thread firmware'],
    ['vnora-w36.json', 'Wi-Fi + BLE', 'NORA-W36'],
    ['vnora-b26-thread.json', 'BLE + Thread', 'NORA-B26 with Thread firmware'],
    ['vnora-b26.json', 'BLE', 'NORA-B26'],
  ];

  /* Files dropped on the page, or opened with the installed app (manifest file_handlers), go into storage/ through
     the page's own upload, one after the other. */
  async function importFiles(files) {
    const up = document.getElementById('up'), open = document.getElementById('files');
    if (!up || !up.onchange || !files.length) return;
    await ready;
    if (open && !document.getElementById('fd').open) open.click();
    for (const f of files) {
      const dt = new DataTransfer();
      dt.items.add(f);
      up.files = dt.files;
      await up.onchange();
    }
  }
  function addImport() {
    document.addEventListener('dragover', e => { if (e.dataTransfer.types.includes('Files')) e.preventDefault(); });
    document.addEventListener('drop', e => {
      if (!e.dataTransfer.files.length) return;
      e.preventDefault();
      importFiles([...e.dataTransfer.files]);
    });
    if (window.launchQueue) {
      window.launchQueue.setConsumer(async p => importFiles(await Promise.all((p.files || []).map(h => h.getFile()))));
    }
  }

  function addButtons() {
    addImport();
    const files = document.getElementById('more') || document.getElementById('files');
    if (!files) return;
    const reason = noSerialReason();
    addButton('wsc', 'Connect module', reason || 'Pick the EVK serial port (Web Serial, 115200 baud); the list shows ' +
      'known EVKs, Shift+click shows every serial port', connect);
    const pick = document.createElement('select');
    pick.id = 'wsvm';
    pick.title = VIRTUAL[0][2];
    for (const [file, label, radios] of VIRTUAL) {
      const o = new Option(label, file);
      o.title = radios;
      pick.add(o);
    }
    pick.onchange = () => { pick.title = VIRTUAL.find(v => v[0] === pick.value)[2]; };
    addButton('wsv', 'Virtual module', 'No hardware: a simulated module with the radios picked next to it',
      () => { clicked = true; connectVirtual(pick.value); });
    files.parentNode.insertBefore(pick, files);
    if (first || LINK) {
      const note = document.createElement('span');
      note.id = first ? 'wsrun' : 'wslink';
      note.textContent = first ? 'on connect: ' + first : 'linked: ' + ASKED.get('link');
      note.title = first ? 'The link that opened this page asks to run this once the module is connected'
        : 'Another page of this site listens to this app and may run commands in it';
      note.style.cssText = 'color:#b45309;font-size:12px;margin:0 6px';
      files.parentNode.insertBefore(note, files);
    }
    if (reason) {
      const note = document.createElement('span');
      note.id = 'wsnote';
      note.textContent = reason;
      note.style.cssText = 'color:#b45309;font-size:12px;margin:0 6px';
      files.parentNode.insertBefore(note, files);
      if (window.isSecureContext) connectVirtual(pick.value);   /* nothing else works here: start without a click */
    }
    const lastVirtual = localStorage.getItem(LAST_VIRTUAL);
    const wantVirtual = !reason && VIRTUAL.some(v => v[0] === lastVirtual);
    if (wantVirtual) {
      pick.value = lastVirtual;
      pick.onchange();
      connectVirtual(lastVirtual);
    }
    portFields();
    if (navigator.serial) {
      navigator.serial.addEventListener('disconnect', e => { if (e.target === port) disconnect(); });
      navigator.serial.addEventListener('connect', reopen);   /* the remembered EVK plugged back in */
      window.addEventListener('pagehide', () => {
        reading = false;
        try { if (reader) reader.cancel(); if (writer) writer.releaseLock(); if (port) port.close(); } catch (e) { /* unloading */ }
      });
      if (!wantVirtual) reopen();
    }
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', addButtons);
  else addButtons();
})();
