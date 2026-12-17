#!/usr/bin/env node
// Real end-to-end loop: virtual mouse -> kb2pad.py -> uinput pad -> browser Gamepad API.
// Drives the HTML controller tester in headless Chromium and asserts on the live
// right-stick signal that a Roblox/Sober game would see.
import { spawn } from 'node:child_process';
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createRequire } from 'node:module';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, '..');
const PY = path.join(ROOT, '.venv', 'bin', 'python');

function loadPlaywright() {
  const candidates = [
    ROOT,
    '/home/codersoft/.fleet/cli/wcli/package.json',
    '/home/codersoft/.fleet/cli/imgtl/package.json',
  ];
  for (const c of candidates) {
    try {
      const require = createRequire(c.endsWith('.json') ? c : path.join(c, 'package.json'));
      return require('playwright-core');
    } catch {}
  }
  throw new Error('playwright-core not found');
}
const { firefox } = loadPlaywright();
const FIREFOX = [
  '/home/codersoft/.cache/ms-playwright/firefox-1532/firefox/firefox',
].find(p => fs.existsSync(p));
if (!FIREFOX) throw new Error('no firefox executable found');

const GAME_DEADZONE = 0.10;
const GAME_CURVE = 2.0;
function gameCamera(s) {
  const a = Math.abs(s);
  if (a <= GAME_DEADZONE || a < 1e-12) return 0;
  const f = Math.min((a - GAME_DEADZONE) / (1 - GAME_DEADZONE), 1);
  return Math.sign(s) * (Math.exp(GAME_CURVE * f) - 1) / (Math.exp(GAME_CURVE) - 1);
}

class Injector {
  constructor() {
    this.proc = spawn(PY, [path.join(__dirname, 'input_injector.py')], {
      stdio: ['pipe', 'pipe', 'inherit'],
    });
    this.pending = [];
    this.buf = '';
    this.proc.stdout.on('data', chunk => {
      this.buf += chunk.toString();
      let nl;
      while ((nl = this.buf.indexOf('\n')) >= 0) {
        const line = this.buf.slice(0, nl);
        this.buf = this.buf.slice(nl + 1);
        if (!line.trim()) continue;
        const resolve = this.pending.shift();
        if (resolve) resolve(JSON.parse(line));
      }
    });
  }
  next() {
    return new Promise(resolve => this.pending.push(resolve));
  }
  async send(cmd) {
    const p = this.pending.length === 0 ? this.next() : null;
    const wait = p || new Promise(resolve => this.pending.push(resolve));
    this.proc.stdin.write(JSON.stringify(cmd) + '\n');
    return wait;
  }
  kill() {
    try { this.proc.stdin.write('{"op":"quit"}\n'); } catch {}
    setTimeout(() => { try { this.proc.kill(); } catch {} }, 100);
  }
}

function startServer() {
  const html = fs.readFileSync(path.join(__dirname, 'controller_tester.html'));
  return new Promise(resolve => {
    const srv = http.createServer((req, res) => {
      if (req.url === '/' || req.url.startsWith('/index')) {
        res.setHeader('Content-Type', 'text/html; charset=utf-8');
        res.end(html);
      } else {
        res.statusCode = 404;
        res.end('not found');
      }
    });
    srv.listen(0, '127.0.0.1', () => resolve({ srv, port: srv.address().port }));
  });
}

async function startApp(kbPath, mousePath, extraArgs = []) {
  const args = [
    path.join(ROOT, 'kb2pad.py'),
    '--kbd', kbPath, '--mouse', mousePath,
    '--no-grab', '--start-on', '--auto-release', '90',
    ...extraArgs,
  ];
  const proc = spawn(PY, args, {
    stdio: ['ignore', 'pipe', 'pipe'],
    env: { ...process.env, PYTHONUNBUFFERED: '1' },
  });
  proc.stdoutText = '';
  proc.stderrText = '';
  proc.stdout.on('data', d => {
    proc.stdoutText += d.toString();
  });
  proc.stderr.on('data', d => { proc.stderrText += d.toString(); });
  // must have entered capture mode
  const deadline = Date.now() + 4000;
  while (Date.now() < deadline) {
    if (/\[ON \]/.test(proc.stdoutText)) return proc;
    if (proc.exitCode !== null) {
      throw new Error(`kb2pad exited (${proc.exitCode}):\n${proc.stdoutText}\n${proc.stderrText}`);
    }
    await new Promise(r => setTimeout(r, 25));
  }
  proc.kill();
  throw new Error(`kb2pad did not enable:\n${proc.stdoutText}\n${proc.stderrText}`);
}

async function waitForPad(page, injector, app) {
  const deadline = Date.now() + 6000;
  let i = 0;
  while (Date.now() < deadline) {
    const info = await page.evaluate(() => window.tester.padInfo());
    const pad = info.find(p => (p.id || '').toLowerCase().includes('kb2pad'));
    if (pad) return pad;
    // Generate a little traffic so the Gamepad API exposes the device.
    await injector.send({ op: 'move', dx: (i++ % 2 ? -40 : 40), dy: 0 });
    await new Promise(r => setTimeout(r, 100));
  }
  throw new Error(
    'kb2pad virtual pad never appeared in browser Gamepad API\n' +
    `app stdout:\n${app?.stdoutText}\napp stderr:\n${app?.stderrText}\n` +
    `pads: ${JSON.stringify(await page.evaluate(() => window.tester.padInfo()))}`
  );
}

function analyze(samples, opts) {
  // samples: [{t, axes}], t in ms
  const out = [];
  for (let i = 1; i < samples.length; i++) {
    out.push({
      dt: (samples[i].t - samples[i - 1].t) / 1000,
      t: (samples[i].t - samples[0].t) / 1000,
      rx: samples[i].axes[2],
      ry: samples[i].axes[3],
      cx: gameCamera(samples[i].axes[2]),
      cy: gameCamera(samples[i].axes[3]),
    });
  }
  return out;
}

function steadyStats(frames, t0, t1) {
  const vals = frames.filter(f => f.t >= t0 && f.t <= t1).map(f => f.cx);
  if (!vals.length) return { n: 0 };
  const mean = vals.reduce((a, b) => a + b, 0) / vals.length;
  const sd = Math.sqrt(vals.reduce((a, b) => a + (b - mean) ** 2, 0) / vals.length);
  return {
    n: vals.length,
    mean,
    min: Math.min(...vals),
    max: Math.max(...vals),
    cv: mean ? sd / mean : 0,
    zeros: vals.filter(v => Math.abs(v) < 1e-6).length,
  };
}

function streamEvents(duration, hz, countsPerSecond, axis = 'x') {
  const dt = 1 / hz;
  const n = Math.round(duration * hz);
  const per = countsPerSecond * dt;
  const events = [];
  for (let i = 0; i < n; i++) {
    const dx = axis === 'x' ? per : 0;
    const dy = axis === 'y' ? per : 0;
    events.push([i === 0 ? 0 : dt, dx, dy]);
  }
  return events;
}

function fractionalStream(duration, hz, countsPerSecond, axis = 'x') {
  // Like a real mouse: integer counts per report, possibly 0/1/2, preserving total.
  const dt = 1 / hz;
  const n = Math.round(duration * hz);
  const total = countsPerSecond * duration;
  let sent = 0;
  const events = [];
  for (let i = 0; i < n; i++) {
    const target = Math.round(total * (i + 1) / n);
    const d = target - sent;
    sent = target;
    events.push([i === 0 ? 0 : dt, axis === 'x' ? d : 0, axis === 'y' ? d : 0]);
  }
  return events;
}

async function medianSteady(page, injector, name, events, opts = {}) {
  // Take the median of three captures so a one-off host scheduling hiccup
  // cannot masquerade as a stick glitch (a real engine fault affects all runs).
  const runs = [];
  for (const leadMs of [40, 44, 48]) {
    const { frames } = await runScenario(page, injector, name, events, { ...opts, leadMs });
    runs.push({ frames, stats: steadyStats(frames, opts.t0 ?? 0.25, opts.t1 ?? 1.15) });
  }
  const sorted = [...runs].sort((a, b) => a.stats.cv - b.stats.cv);
  const med = sorted[Math.floor(sorted.length / 2)];
  return { stats: med.stats, runs: runs.map(r => r.stats), frames: med.frames };
}

async function runScenario(page, injector, name, events, opts = {}) {
  // Let the stick settle to neutral before recording.
  await new Promise(r => setTimeout(r, 300));
  await page.evaluate(() => window.tester.startRecording());
  await new Promise(r => setTimeout(r, opts.leadMs ?? 40));
  const tSend = Date.now();
  await injector.send({ op: 'stream', events });
  const sendDuration = (Date.now() - tSend) / 1000;
  await new Promise(r => setTimeout(r, opts.tailMs ?? 500));
  const rec = await page.evaluate(() => window.tester.stopRecording());
  const frames = analyze(rec.samples);
  return { rec, frames, sendDuration };
}

async function main() {
  const injector = new Injector();
  const paths = await injector.next();
  const { srv, port } = await startServer();
  let app, browser;
  const results = {};
  try {
    app = await startApp(paths.kb, paths.mouse);
    browser = await firefox.launch({
      executablePath: FIREFOX,
      headless: true,
    });
    const page = await browser.newPage();
    page.on('pageerror', e => console.error('[pageerror]', e.message));
    await page.goto(`http://localhost:${port}/`);
    await page.mouse.click(50, 50);
    await waitForPad(page, injector, app);
    console.log('[loop] pad visible in browser:', (await page.evaluate(() => window.tester.padInfo())).map(p => p.id).join(', '));
    await new Promise(r => setTimeout(r, 300));

    // ---- Scenario 1: steady 125 Hz mouse stream (typical USB gaming mouse)
    {
      const duration = 1.2;
      const events = streamEvents(duration, 125, 250, 'x');
      const { stats, runs, frames } = await medianSteady(page, injector, 'steady125', events);
      results.steady125 = { stats, runs, frames: frames.map(f => ({ t: +f.t.toFixed(3), rx: +f.rx.toFixed(4), cx: +f.cx.toFixed(5) })) };
      console.log('[scenario steady125]', JSON.stringify({ stats, cvs: runs.map(s => +s.cv.toFixed(4)) }));
    }

    // ---- Scenario 2: steady 1000 Hz mouse stream
    {
      const duration = 1.2;
      const events = fractionalStream(duration, 1000, 500, 'x');
      const { stats, runs } = await medianSteady(page, injector, 'steady1000', events);
      results.steady1000 = { stats, runs };
      console.log('[scenario steady1000]', JSON.stringify({ stats, cvs: runs.map(s => +s.cv.toFixed(4)) }));
    }

    // ---- Scenario 3: jittered 125 Hz report timing (real USB jitter)
    {
      const duration = 1.2;
      const pattern = [0.006, 0.010, 0.007, 0.009, 0.008, 0.008];
      let t = 0, i = 0;
      const events = [];
      while (t < duration) {
        const dt = pattern[i++ % pattern.length];
        t += dt;
        events.push([dt, 2, 0]);
      }
      const { stats, runs } = await medianSteady(page, injector, 'jitter', events);
      results.jitter = { stats, runs };
      console.log('[scenario jitter]', JSON.stringify({ stats, cvs: runs.map(s => +s.cv.toFixed(4)) }));
    }

    // ---- Scenario 4: fast flick + stop (tail check + response latency)
    // Repeated at several frame phases: a sub-frame flick is quantized by the
    // game's 60 Hz sampling, so the phase-averaged displacement is what must
    // match the 300 counts of mouse movement.
    {
      const events = [];
      // 300 integer counts in 24 ms (1000 reports/s)
      const n = 24, perDt = 0.001;
      let sent = 0;
      for (let i = 0; i < n; i++) {
        const target = Math.round(300 * (i + 1) / n);
        events.push([i === 0 ? 0 : perDt, target - sent, 0]);
        sent = target;
      }
      const expected = 300 / 12000;
      const moveEnd = 0.024;
      const runs = [];
      for (const leadMs of [40, 44, 48, 52, 56, 60]) {
        const { frames } = await runScenario(page, injector, 'flick', events, { tailMs: 500, leadMs });
        const firstMove = frames.find(f => Math.abs(f.cx) > 1e-6);
        // Motion lasts 24 ms and the smoothing window is 25 ms; allow three
        // extra display frames for sampling phase, then there must be no tail.
        const tailStart = (firstMove?.t ?? 0.05) + moveEnd + 0.025 + 3 / 60;
        const tail = frames.filter(f => f.t > tailStart && Math.abs(f.cx) > 1e-4).length;
        const peak = Math.max(0, ...frames.map(f => Math.abs(f.cx)));
        const integral = frames.reduce((a, f) => a + f.cx * f.dt, 0);
        runs.push({ firstMoveT: firstMove?.t ?? null, firstMoveCx: firstMove?.cx ?? 0,
          peak, integral, tailFrames: tail,
          samples: frames.slice(0, 12).map(f => ({ t: +f.t.toFixed(3), cx: +f.cx.toFixed(4) })) });
      }
      const avgIntegral = runs.reduce((a, r) => a + r.integral, 0) / runs.length;
      results.flick = {
        expected, avgIntegral, runs: runs.map(r => ({
          firstMoveT: r.firstMoveT, firstMoveCx: r.firstMoveCx, peak: r.peak,
          integral: r.integral, tailFrames: r.tailFrames, samples: r.samples,
        })),
        samples: runs[0].samples,
      };
      console.log('[scenario flick]', JSON.stringify({ expected, avgIntegral,
        runs: runs.map(r => ({ integral: +r.integral.toFixed(5), peak: +r.peak.toFixed(3), tailFrames: r.tailFrames })) }));
    }

    // ---- Scenario 5: small slow move (game deadzone survival)
    // Repeated at several frame phases, like the flick, because 20 counts/s
    // is sparse enough that a single run's 60 Hz sample phase is noisy.
    {
      const duration = 0.4;
      const events = fractionalStream(duration, 125, 20, 'x'); // 8 counts total
      const expected = 8 / 12000;
      const runs = [];
      let zeros = 0, nsamples = 0, peak = 0;
      for (const leadMs of [40, 44, 48, 52, 56]) {
        const { frames } = await runScenario(page, injector, 'micro', events, { tailMs: 500, leadMs });
        const integral = frames.reduce((a, f) => a + f.cx * f.dt, 0);
        const stats = steadyStats(frames, 0.1, 0.4);
        const runPeak = Math.max(0, ...frames.map(f => Math.abs(f.cx)));
        runs.push({ integral, stats, peak: runPeak });
        zeros += stats.zeros;
        nsamples += stats.n;
        peak = Math.max(peak, runPeak);
      }
      const integral = runs.reduce((a, r) => a + r.integral, 0) / runs.length;
      const stats = { n: nsamples, zeros, zeroFrac: nsamples ? zeros / nsamples : 1 };
      results.micro = { integral, expected, peak, stats, runs };
      console.log('[scenario micro]', JSON.stringify({
        integral, expected, peak, stats,
        runs: runs.map(r => ({ integral: +r.integral.toFixed(6), zeros: r.stats.zeros, n: r.stats.n, peak: +r.peak.toFixed(5) })),
      }));
    }

    const checks = [];
    function check(name, ok, detail) {
      checks.push({ name, ok: !!ok, detail });
      console.log(`[${ok ? 'PASS' : 'FAIL'}] ${name}: ${detail}`);
    }
    {
      const s = results.steady125.stats;
      check('steady125_zero_frames', s.zeros === 0, `zeros=${s.zeros}`);
      check('steady125_smooth_60hz', s.cv < 0.020, `cv=${s.cv.toFixed(4)} (<0.020)`);
    }
    {
      const s = results.steady1000.stats;
      check('steady1000_zero_frames', s.zeros === 0, `zeros=${s.zeros}`);
      check('steady1000_smooth_60hz', s.cv < 0.015, `cv=${s.cv.toFixed(4)} (<0.015)`);
    }
    {
      const s = results.jitter.stats;
      check('jitter_zero_frames', s.zeros === 0, `zeros=${s.zeros}`);
      check('jitter_smooth_60hz', s.cv < 0.07, `cv=${s.cv.toFixed(4)} (<0.07)`);
    }
    {
      const f = results.flick;
      const rel = Math.abs(f.avgIntegral - f.expected) / f.expected;
      const peaks = f.runs.map(r => r.peak).sort((a, b) => a - b);
      const medianPeak = (peaks[2] + peaks[3]) / 2;
      check('flick_avg_displacement', rel < 0.20,
        `avg=${f.avgIntegral.toFixed(5)} expected=${f.expected.toFixed(5)} err=${(rel * 100).toFixed(1)}% (<20%)`);
      check('flick_no_tail', f.runs.every(r => r.tailFrames === 0),
        `tailFrames=${f.runs.map(r => r.tailFrames).join(',')}`);
      check('flick_responds', medianPeak >= 0.4 && f.runs.every(r => r.firstMoveT !== null),
        `medianPeak=${medianPeak.toFixed(2)} peaks=${f.runs.map(r => r.peak.toFixed(2)).join(',')} firstMoveT=${f.runs.map(r => r.firstMoveT?.toFixed(3)).join(',')}`);
    }
    {
      const m = results.micro;
      const expected = m.expected;
      const zeroFrac = m.stats.zeroFrac;
      check('micro_displacement', m.integral > 0.72 * expected && m.integral < 1.25 * expected,
        `integral=${m.integral.toFixed(6)} expected=${expected.toFixed(6)} ratio=${(m.integral / expected).toFixed(2)}`);
      check('micro_no_spike', m.peak <= 0.006,
        `peak=${m.peak.toFixed(5)} (<=0.006)`);
      check('micro_no_long_zeros', zeroFrac < 0.70,
        `zeroFrames=${m.stats.zeros}/${m.stats.n}=${zeroFrac.toFixed(2)} (<0.70)`);
    }
    const failed = checks.filter(c => !c.ok);
    results.checks = checks;
    fs.writeFileSync('/tmp/opencode/loop_result.json', JSON.stringify(results, null, 2));
    console.log('[loop] wrote /tmp/opencode/loop_result.json');
    if (failed.length) {
      console.error(`[loop] ${failed.length} check(s) failed`);
      process.exitCode = 1;
    } else {
      console.log(`[loop] all ${checks.length} checks passed`);
    }
  } finally {
    try { await browser?.close(); } catch {}
    try { app?.kill(); } catch {}
    try { srv.close(); } catch {}
    injector.kill();
  }
}

main().catch(e => { console.error(e); process.exit(1); });
