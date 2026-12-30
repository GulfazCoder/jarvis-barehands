// Unified JARVIS <-> barehands bridge
// Spawns EricTechPro/jarvis's Node.js sidekick (sidekick.mjs) and connects it
// to barehands' state/ files and /cmd board API.
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const STATE_DIR = path.join(HERE, 'state');
const JARVIS_SIDECAR = process.env.JARVIS_SIDECAR ||
  path.resolve(HERE, '..', 'jarvis', 'showcase', 'tauri', 'sidecar');
const BAREHANDS_URL = process.env.BAREHANDS_URL || 'http://127.0.0.1:8794';
const BRIDGE_PORT = Number(process.env.JARVIS_BRIDGE_PORT || 8795);

fs.mkdirSync(STATE_DIR, { recursive: true });

function writeRingState(st, mood = 'green') {
  try { fs.writeFileSync(path.join(STATE_DIR, 'state'), st + '\n'); } catch {}
  try {
    fs.writeFileSync(
      path.join(STATE_DIR, 'mood.json'),
      JSON.stringify({ mood, ts: Date.now() / 1000 })
    );
  } catch {}
}

async function sendBoardCmd(cmd) {
  try {
    await fetch(`${BAREHANDS_URL}/cmd`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(cmd),
    });
  } catch {}
}

const status = {
  ready: false,
  signedIn: false,
  providerLabel: 'Starting…',
  ringState: 'idle',
  lastReply: '',
  history: [],
};

let child = null;
let sayBuf = '';
let sayTimer = null;
const pendingPrompts = [];

function flushSay() {
  const txt = sayBuf.trim();
  sayBuf = '';
  if (!txt) return;
  status.lastReply = txt;
  status.history.push({ role: 'jarvis', text: txt, ts: Date.now() });
  if (status.history.length > 30) status.history.shift();
  writeRingState('speaking', 'green');
  sendBoardCmd({ a: 'markdown', title: 'JARVIS', body: txt });
  setTimeout(() => writeRingState('idle', 'green'), Math.min(4000, Math.max(1200, txt.length * 35)));
}

function startSidekick() {
  const entry = path.join(JARVIS_SIDECAR, 'sidekick.mjs');
  if (!fs.existsSync(entry)) {
    status.providerLabel = `sidekick.mjs not found at ${entry}`;
    return;
  }
  child = spawn(process.execPath, [entry], {
    cwd: JARVIS_SIDECAR,
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  status.ready = true;
  const rl = createInterface({ input: child.stdout });
  rl.on('line', (line) => {
    if (!line.trim()) return;
    let pkt;
    try { pkt = JSON.parse(line); } catch { return; }
    if (pkt.type === 'menu' && Array.isArray(pkt.items)) {
      const st = pkt.items.find((x) => x.id === 'status');
      if (st) {
        status.providerLabel = st.label || 'Unknown';
        status.signedIn = !/not signed in/i.test(status.providerLabel);
      }
    } else if (pkt.type === 'ui' && pkt.msg) {
      const m = pkt.msg;
      if (m.kind === 'ask' && m.id && pendingPrompts.length) {
        const nextText = pendingPrompts.shift();
        child.stdin.write(JSON.stringify({ type: 'answer', id: m.id, text: nextText }) + '\n');
      } else if (m.kind === 'thinking' || m.kind === 'tool') {
        status.ringState = 'thinking';
        writeRingState('thinking', 'amber');
      } else if (m.kind === 'agent' && m.e) {
        if (m.e.type === 'start') {
          status.ringState = 'thinking';
          writeRingState('thinking', 'amber');
        } else if (m.e.type === 'text_delta' && m.e.delta) {
          sayBuf += m.e.delta;
          clearTimeout(sayTimer);
          sayTimer = setTimeout(flushSay, 350);
        } else if (m.e.type === 'error' && m.e.message) {
          sayBuf = '';
          clearTimeout(sayTimer);
          status.lastReply = m.e.message;
          status.ringState = 'idle';
          writeRingState('idle', 'red');
          sendBoardCmd({ a: 'markdown', title: 'JARVIS (Error)', body: m.e.message });
        }
      } else if (m.kind === 'say' && m.text) {
        sayBuf += (sayBuf ? '\n' : '') + m.text;
        clearTimeout(sayTimer);
        sayTimer = setTimeout(flushSay, 250);
      } else if (m.kind === 'speech' && m.text) {
        sayBuf += m.text;
        clearTimeout(sayTimer);
        sayTimer = setTimeout(flushSay, m.end ? 60 : 350);
      }
    } else if (pkt.type === 'onboard' && pkt.msg?.text) {
      sayBuf += (sayBuf ? '\n' : '') + pkt.msg.text;
      clearTimeout(sayTimer);
      sayTimer = setTimeout(flushSay, 250);
    }
  });
  child.on('exit', () => {
    status.ready = false;
    writeRingState('idle', 'red');
    setTimeout(startSidekick, 2500);
  });
  child.stdin.write(JSON.stringify({ type: 'ui_ready' }) + '\n');
  writeRingState('idle', 'green');
}

// Local built-in board intents so voice/text commands work immediately even
// before signing into an LLM provider in Jarvis.
function handleLocalBoardIntent(text) {
  const q = text.trim().toLowerCase();
  if (/^(clear|wipe)( the)? board$/.test(q)) {
    sendBoardCmd({ a: 'clear' });
    return 'Cleared the board.';
  }
  if (/^(reset|center)( the)? (board|ring)$/.test(q)) {
    sendBoardCmd({ a: 'reset' });
    return 'Centered the JARVIS ring.';
  }
  if (/^(show |open )?(a )?clock$/.test(q)) {
    sendBoardCmd({ a: 'widget', w: 'clock', title: 'Clock' });
    return 'Staged the live clock widget.';
  }
  if (/^(show |open )?(a )?timer/.test(q)) {
    const m = q.match(/(\d+)/);
    const sec = m ? Number(m[1]) : 60;
    sendBoardCmd({ a: 'widget', w: 'timer', title: 'Timer', seconds: sec });
    return `Started a ${sec}-second timer.`;
  }
  if (/^(show |open )?(system|sys)( stats)?$/.test(q)) {
    sendBoardCmd({ a: 'widget', w: 'sys', title: 'System' });
    return 'Staged system stats.';
  }
  if (/^(open |show )?whiteboard$/.test(q)) {
    sendBoardCmd({ a: 'whiteboard', title: 'Whiteboard' });
    return 'Opened the whiteboard.';
  }
  if (/^(show |open )?(media|music|player)( controls)?$/.test(q)) {
    sendBoardCmd({ a: 'media_ctrl', title: 'Media Controls' });
    return 'Staged media controls.';
  }
  if (/^(show |open )?(live )?logs$/.test(q)) {
    sendBoardCmd({ a: 'logs_card', title: 'Live Logs' });
    return 'Staged live logs.';
  }
  const ytMatch = text.match(/^(?:play|open|watch)\s+youtube(?:\s+(.+))?$/i);
  if (ytMatch) {
    const qyt = (ytMatch[1] || '').trim();
    sendBoardCmd({ a: 'youtube', title: 'YouTube', query: qyt });
    return qyt ? `Opened YouTube: "${qyt}"` : 'Opened YouTube player.';
  }
  const noteMatch = text.match(/^(?:take a note|save note|note)\s*[:\-]?\s+(.+)/i);
  if (noteMatch) {
    const body = noteMatch[1].trim();
    const notePath = path.join(HERE, 'sample-notes', 'JARVIS-Notes.md');
    const stamp = new Date().toLocaleString();
    fs.appendFileSync(notePath, `\n- [${stamp}] ${body}\n`, 'utf8');
    sendBoardCmd({ a: 'add_card', title: 'Note Saved', body });
    return `Saved note: "${body}"`;
  }
  const remMatch = text.match(/^remind me in (\d+)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes)\s+(?:to\s+)?(.+)/i);
  if (remMatch) {
    const n = Number(remMatch[1]);
    const unit = remMatch[2].toLowerCase().startsWith('m') ? 60000 : 1000;
    const what = remMatch[3].trim();
    setTimeout(() => {
      writeRingState('speaking', 'amber');
      sendBoardCmd({ a: 'present', title: 'REMINDER', body: what });
      setTimeout(() => writeRingState('idle', 'green'), 2500);
    }, Math.min(n * unit, 86400000));
    return `Reminder set for ${n}${unit === 60000 ? 'm' : 's'}: "${what}"`;
  }
  return null;
}

function sendPromptToJarvis(text, context) {
  status.history.push({ role: 'user', text, ts: Date.now() });
  if (status.history.length > 30) status.history.shift();
  const localReply = handleLocalBoardIntent(text);
  if (localReply) {
    status.lastReply = localReply;
    writeRingState('speaking', 'green');
    setTimeout(() => writeRingState('idle', 'green'), 1200);
    return { ok: true, local: true, reply: localReply };
  }
  if (!child || !child.stdin.writable) {
    return { ok: false, error: 'Jarvis sidekick is not running' };
  }
  writeRingState('thinking', 'amber');
  if (!status.signedIn) {
    const msg = 'Jarvis LLM is not signed in yet (`~/.gg/auth.json`). Local commands like "show clock", "take a note: ...", "remind me in 10s to ...", "media controls", "open whiteboard", and "clear board" work right now.';
    status.lastReply = msg;
    sendBoardCmd({ a: 'markdown', title: 'JARVIS', body: msg });
    setTimeout(() => writeRingState('idle', 'green'), 1500);
    return { ok: true, local: true, reply: msg };
  }
  const fullPrompt = context ? `[Context: ${context}]\n${text}` : text;
  pendingPrompts.push(fullPrompt);
  child.stdin.write(JSON.stringify({ type: 'menu', id: 'ask' }) + '\n');
  return { ok: true, local: false };
}

const server = http.createServer((req, res) => {
  const json = (obj, code = 200) => {
    const body = Buffer.from(JSON.stringify(obj));
    res.writeHead(code, { 'Content-Type': 'application/json', 'Content-Length': body.length });
    res.end(body);
  };
  if (req.method === 'GET' && req.url === '/status') {
    return json(status);
  }
  if (req.method === 'POST' && req.url === '/ask') {
    let buf = '';
    req.on('data', (c) => { buf += c; });
    req.on('end', () => {
      try {
        const d = JSON.parse(buf || '{}');
        const text = String(d.text || '').trim();
        if (!text) return json({ error: 'empty prompt' }, 400);
        return json(sendPromptToJarvis(text, d.context ? String(d.context).slice(0, 600) : ''));
      } catch (e) {
        return json({ error: e.message }, 400);
      }
    });
    return;
  }
  if (req.method === 'POST' && req.url === '/stop') {
    if (child && child.stdin.writable) {
      child.stdin.write(JSON.stringify({ type: 'menu', id: 'stop' }) + '\n');
    }
    writeRingState('idle', 'green');
    return json({ ok: true });
  }
  json({ error: 'not found' }, 404);
});

server.listen(BRIDGE_PORT, '127.0.0.1', () => {
  console.error(`[jarvis-bridge] listening on http://127.0.0.1:${BRIDGE_PORT}`);
  startSidekick();
});
