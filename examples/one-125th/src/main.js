import * as THREE from 'three';
import { LineSegments2 } from 'three/addons/lines/LineSegments2.js';
import { LineSegmentsGeometry } from 'three/addons/lines/LineSegmentsGeometry.js';
import { LineMaterial } from 'three/addons/lines/LineMaterial.js';
import { buildCamera, AXIS_Y, CHAIR } from './camera.js';

const $ = (s, r = document) => r.querySelector(s), $$ = (s, r = document) => [...r.querySelectorAll(s)];
const clamp = (v, a = 0, b = 1) => Math.min(b, Math.max(a, v)), lerp = (a, b, t) => a + (b - a) * t;
const smooth = (a, b, v) => { const t = clamp((v - a) / (b - a)); return t * t * (3 - 2 * t); };
const reduced = matchMedia('(prefers-reduced-motion: reduce)'), narrow = matchMedia('(max-width: 899px)');
const opened = performance.now();
const still = /[?&]still/.test(location.search); // centred framing, used to make the fallback pictures

/* Poses: one per section. Between sections every number is interpolated.
   az/el/dist place the viewer, sx/sy shift the picture, lx/bx take the lens and body apart,
   fx pushes everything in front of the iris away, fz everything in front of the shutter. */
const base = { tx: 0, ty: AXIS_Y, tz: 0, az: 0, el: 0, dist: 34, sx: 0, sy: 0, top: 0, lx: 0, bx: 0, fx: 0, fz: 0, rays: 0, beams: 0, glow: 0, shadow: 1, zoom: 1 };
const YELLOW = ['#f2b91d', '#191610'], GREY = ['#aab9be', '#12171a'], DARK = ['#131719', '#e6e9e6'], RED = ['#a9211a', '#fbeee6'];
const poses = [
  { ...base, ty: 0, tz: 1.4, az: 30, el: 15, dist: 36, sx: 0.12, sy: 0.12, zoom: 0.98, col: YELLOW },
  { ...base, tx: 0.6, ty: 3.2, az: 20, el: 25, dist: 39, sx: 0.17, sy: -0.05, top: 3.6, beams: 1, shadow: 0.8, zoom: 0.9, col: GREY },
  { ...base, tz: 8.2, az: 56, el: 13, dist: 47, sy: -0.15, sx: 0.03, lx: 1, rays: 1, shadow: 0, zoom: 1.2, col: DARK },
  { ...base, tz: 11.4, az: -17, el: 5, dist: 17, sx: -0.2, lx: 1, fx: 24, shadow: 0, zoom: 0.72, col: DARK },
  { ...base, tz: -0.5, az: 15, el: 7, dist: 30, sx: 0.19, lx: 1, bx: 1, fz: 46, glow: 1, shadow: 0, zoom: 0.78, col: RED },
  { ...base, tz: 7.4, az: 52, el: 17, dist: 55, sy: -0.15, sx: 0.01, lx: 1, bx: 1, fz: 4, rays: 1, shadow: 0, zoom: 1.2, col: GREY },
  { ...base, ty: 0.4, tz: 1, az: -24, el: 20, dist: 37, sx: 0.2, sy: 0.02, zoom: 0.86, col: YELLOW },
].map((p) => ({ ...p, bg: new THREE.Color(p.col[0]), ink: new THREE.Color(p.col[1]) }));
const LX = { mount: 1, focus: 2.5, e4: 5.5, e3: 6.6, iris: 7.9, aperture: 9.1, e2: 10.6, e1: 11.8, bezel: 13.6 };

const sections = $$('[data-scene]'), stage = $('.stage'), numeral = $('.numeral');
const ui = { fstop: 2, focus: 0.35, speed: 125 };
let target = 0, now = 0, dirty = true;

// On narrow screens the stage covers the top half, so the text is read lower down.
const eyeLine = () => innerHeight * (narrow.matches ? 0.73 : 0.5);
const middle = (s) => { const r = (narrow.matches ? $('.copy', s) : s).getBoundingClientRect(); return r.top + r.height / 2; };

function readScroll() {
  const mid = eyeLine(), c = sections.map(middle);
  let i = 0; while (i < c.length - 2 && c[i + 1] < mid) i++;
  const u = clamp((mid - c[i]) / (c[i + 1] - c[i]));
  // Hold each pose while its text is in view, then move.
  target = reduced.matches ? i + (u > 0.5 ? 1 : 0) : i + smooth(0.2, 0.8, u);
  if (reduced.matches) now = target;
  numeral.style.transform = `translate3d(0,${-scrollY * (narrow.matches ? 0.5 : 0.8)}px,0)`;
  dirty = true;
}

function paint(i, e) {
  const a = poses[i], b = poses[Math.min(i + 1, poses.length - 1)], root = document.documentElement.style;
  const bg = a.bg.clone().lerp(b.bg, e), k = smooth(0.35, 0.65, e), ink = a.ink.clone().lerp(b.ink, k);
  root.setProperty('--bg', bg.getStyle()); root.setProperty('--ink', ink.getStyle());
  const at = Math.round(i + e);
  $$('nav a').forEach((n) => { if (+n.dataset.to === at) n.setAttribute('aria-current', 'true'); else n.removeAttribute('aria-current'); });
}

/* ---------- 3D ---------- */
function start3D() {
  const canvas = $('canvas');
  const renderer = new THREE.WebGLRenderer({ canvas, alpha: true, antialias: true, powerPreference: 'high-performance' });
  renderer.toneMapping = THREE.ACESFilmicToneMapping; renderer.toneMappingExposure = 1.02;
  renderer.shadowMap.enabled = true; renderer.shadowMap.type = THREE.PCFShadowMap;
  const scene = new THREE.Scene(), cam = new THREE.PerspectiveCamera(24, 1, 0.1, 300);

  // A small studio of softboxes, baked into the reflections.
  const studio = new THREE.Scene(); studio.background = new THREE.Color(0.16, 0.16, 0.17);
  const box = (w, h, x, y, z, v) => {
    const m = new THREE.Mesh(new THREE.PlaneGeometry(w, h), new THREE.MeshBasicMaterial({ color: new THREE.Color(v, v, v * 0.97), side: THREE.DoubleSide }));
    m.position.set(x, y, z); m.lookAt(0, 0, 0); studio.add(m);
  };
  box(16, 9, 0, 12, 3, 6); box(3, 14, -13, 2, 6, 9); box(4, 12, 13, 3, 2, 5); box(7, 4, 4, 6, 13, 3); box(14, 3, 0, 3, -13, 4); box(26, 26, 0, -12, 0, 0.3);
  const pm = new THREE.PMREMGenerator(renderer); scene.environment = pm.fromScene(studio, 0.015).texture; scene.environmentIntensity = 0.95; pm.dispose();

  const key = new THREE.DirectionalLight('#fff6e8', 2.4); key.position.set(-11, 19, 17); key.castShadow = true;
  key.shadow.mapSize.set(2048, 2048); key.shadow.radius = 5; key.shadow.bias = -0.0006; key.shadow.normalBias = 0.03;
  Object.assign(key.shadow.camera, { left: -15, right: 15, top: 15, bottom: -15, near: 1, far: 90 });
  scene.add(key, key.target);

  const { root, P, anchors } = buildCamera(); scene.add(root);

  const sc = document.createElement('canvas'); sc.width = 512; sc.height = 256;
  const g = sc.getContext('2d'); g.filter = 'blur(26px)'; g.fillStyle = '#000'; g.beginPath(); g.roundRect(80, 92, 352, 72, 36); g.fill();
  const floor = new THREE.Mesh(new THREE.PlaneGeometry(21, 10.5).rotateX(-Math.PI / 2), new THREE.MeshBasicMaterial({ map: new THREE.CanvasTexture(sc), transparent: true, depthWrite: false }));
  floor.position.set(0, -3.86, 0.6); scene.add(floor);

  const line = (color, width, n) => {
    const geo = new LineSegmentsGeometry(); const data = new Float32Array(n * 6); geo.setPositions(data);
    const m = new LineSegments2(geo, new LineMaterial({ color, linewidth: width, transparent: true, depthWrite: false }));
    m.frustumCulled = false; m.renderOrder = 3; scene.add(m);
    let k = 0; const buf = geo.attributes.instanceStart.data;
    return {
      m, reset() { k = 0; buf.array.fill(0); },
      seg(a, b) { buf.array.set(a, k); buf.array.set(b, k + 3); k += 6; },
      end(opacity) { buf.needsUpdate = true; m.visible = opacity > 0.01; m.material.opacity = opacity; },
    };
  };
  const rays = line('#f2b91d', 2, 80), beams = line('#c22a1c', 2.5, 8);

  const rayDark = new THREE.Color('#f2b91d'), rayLight = new THREE.Color('#b3261a');

  /* Shutter timing, in this camera: the curtains cover 38 mm in about 17 ms. */
  const V = 0.225, EDGE = 1.9; let run = null;
  const halfway = () => { const w = V * 1000 / ui.speed; return [Math.min(w / 2, EDGE), Math.max(-w / 2, -EDGE)]; };
  function shutter(t) {
    if (!run) { P.setCurtains(...halfway()); return; }
    const ms = (t - run.t0) / 100, E = 1000 / ui.speed; // a hundred times slower than life
    const p1 = clamp(-EDGE + V * ms, -EDGE, EDGE), p2 = clamp(-EDGE + V * (ms - E), -EDGE, EDGE), over = ms - E - 2 * EDGE / V;
    if (over < 5) P.setCurtains(p1, p2);
    else { const [h1, h2] = halfway(), k = smooth(5, 11, over); P.setCurtains(lerp(EDGE, h1, k), lerp(EDGE, h2, k)); if (k === 1) run = null; }
    dirty = true;
  }
  let press = -1e9;
  document.addEventListener('shutter', () => { if (!reduced.matches) run = { t0: performance.now() }; dirty = true; });
  document.addEventListener('press', () => { press = performance.now(); dirty = true; });

  const labels = $$('[data-label]').map((el) => ({ el, at: anchors[el.dataset.label], scene: +el.dataset.in, rise: +el.dataset.rise || 60 }));
  let W = 1, H = 1; const pointer = { x: 0, y: 0, cx: 0, cy: 0 };
  function resize() {
    W = stage.clientWidth; H = stage.clientHeight;
    renderer.setPixelRatio(Math.min(devicePixelRatio, 2)); renderer.setSize(W, H, false); readScroll();
  }
  new ResizeObserver(resize).observe(stage);
  if (matchMedia('(hover: hover)').matches) addEventListener('pointermove', (e) => { pointer.x = e.clientX / innerWidth - 0.5; pointer.y = e.clientY / innerHeight - 0.5; dirty = true; }, { passive: true });

  const v = new THREE.Vector3(), w = new THREE.Vector3(); let irisR = 1.1, mirrorA = 0, last = 0;
  function frame(t) {
    requestAnimationFrame(frame);
    const dt = Math.min((t - last) / 1000, 0.05); last = t;
    if (!dirty) return; dirty = false;
    const ease = (a, b, r) => { const d = b - a; if (Math.abs(d) < 2e-4) return b; dirty = true; return reduced.matches ? b : a + d * (1 - Math.exp(-r * dt)); };
    now = ease(now, target, 9);
    if (!reduced.matches) { pointer.cx = ease(pointer.cx, pointer.x, 4); pointer.cy = ease(pointer.cy, pointer.y, 4); }

    const i = Math.min(Math.floor(now), poses.length - 2), e = now - i, s = {};
    for (const k in base) s[k] = lerp(poses[i][k], poses[i + 1][k], e);
    // From the iris to the shutter the viewer travels down the optical axis, through the hole.
    let through = 0;
    if (i === 3) { through = smooth(0, 0.16, e) * (1 - smooth(0.6, 0.98, e)); s.az *= 1 - through; s.el *= 1 - through; }
    paint(i, e);

    for (const n in LX) P[n].position.z = LX[n] * s.lx + s.fz * s.bx + (n === 'aperture' || n === 'e2' || n === 'e1' || n === 'bezel' ? s.fx : 0);
    P.shell.position.z = s.fz * s.bx; P.film.position.z = -2.6 * s.bx * (1 - s.glow); P.back.position.z = -5.6 * s.bx * (1 - s.glow);
    P.top.position.y = s.top; P.finder.visible = s.top > 0.01;
    P.focus.rotation.z = (ui.focus - 0.75) * 1.6;
    mirrorA = ease(mirrorA, (0.767 - ui.focus) * 0.16, 10); P.mirror.rotation.y = mirrorA;
    irisR = ease(irisR, lerp(2.2 / ui.fstop, 1.1, through), 10); P.setIris(clamp(irisR, 0.12, 1.12));
    shutter(t);
    const since = (t - press) / 1000;
    P.release.position.y = 3.55 - (since < 0.22 ? 0.14 * Math.sin(Math.PI * since / 0.22) : 0);
    P.lever.rotation.y = since > 0.45 && since < 1.35 && !reduced.matches ? -1.5 * Math.sin(Math.PI * (since - 0.45) / 0.9) : 0;
    if (since < 1.5) dirty = true;
    P.slit.material.opacity = s.glow; P.slit.visible = s.glow > 0.01;
    floor.material.opacity = 0.5 * s.shadow; floor.visible = s.shadow > 0.01;
    scene.environmentIntensity = 0.95 - 0.25 * s.glow;

    if (still) s.sx = s.sy = 0;
    const aspect = W / H, small = narrow.matches;
    const dist = s.dist * Math.max(0.94, 1.6 / aspect * (small ? 0.66 * s.zoom : 1));
    const az = THREE.MathUtils.degToRad(s.az + pointer.cx * 7 * (1 - through)), el = THREE.MathUtils.degToRad(s.el + pointer.cy * 5 * (1 - through));
    v.set(s.tx, s.ty, s.tz);
    cam.position.set(v.x + dist * Math.sin(az) * Math.cos(el), v.y + dist * Math.sin(el), v.z + dist * Math.cos(az) * Math.cos(el));
    cam.lookAt(v); cam.aspect = aspect;
    cam.setViewOffset(W, H, small ? 0 : -s.sx * W, small ? 0 : -s.sy * H, W, H);
    key.target.position.set(0, 0, s.tz); key.position.set(-11, 19, s.tz + 17);
    cam.updateMatrixWorld(); root.updateMatrixWorld(true);

    rays.reset();
    if (s.rays > 0.01) {
      const z = (n) => P[n].position.z + P[n].userData.z, film = P.film.position.z - 0.9;
      const stops = [[z('e1') + 9, 1], [z('e1'), 1], [z('e2'), 0.82], [z('iris'), 0.7], [z('e3'), 0.74], [z('e4'), 0.7], [film, 0]];
      for (let r = -3; r <= 3; r++) {
        const h = r * 0.42, cut = Math.abs(h) * 0.7 > irisR; // rays outside the hole stop at the blades
        for (let q = 0; q < (cut ? 3 : 6); q++) rays.seg([0, AXIS_Y + h * stops[q][1], stops[q][0]], [0, AXIS_Y + h * stops[q + 1][1], stops[q + 1][0]]);
      }
    }
    rays.m.material.color.copy(rayDark).lerp(rayLight, smooth(3.6, 4.4, now)); rays.end(s.rays * 0.9);
    beams.reset(); const by = 2.82, tilt = (1 - ui.focus) * 1.43 * 0.58 * 9; // nearer subject, steeper second beam
    beams.seg([4.7, by, 14], [4.7, by, -5]);
    beams.seg([Math.min(-1.1 + tilt, 3.4), by, 14], [-1.1, by, 0.1]); beams.seg([-1.1, by, 0.1], [4.7, by, 0.1]);
    beams.end(s.beams);
    for (const l of [rays, beams]) l.m.material.resolution.set(W, H);

    renderer.render(scene, cam);

    const placed = [];
    for (const l of labels) {
      const on = small ? 0 : 1 - smooth(0.06, 0.2, Math.abs(now - l.scene)); l.el.style.opacity = on; l.el.style.visibility = on ? 'visible' : 'hidden';
      if (!on) continue;
      l.at.getWorldPosition(w).project(cam); placed.push(w.x);
      l.el.style.transform = `translate3d(${(w.x * 0.5 + 0.5) * W}px,${(0.5 - w.y * 0.5) * H}px,0)`; l.el.style.setProperty('--rise', l.rise + 'px');
    }
  }
  requestAnimationFrame(frame);
}

/* ---------- Controls ---------- */
function controls() {
  $$('.chair').forEach((p) => p.setAttribute('d', CHAIR));
  const focus = $('#focus'), ghost = $('#ghost'), readout = $('#focus-out');
  const setFocus = () => {
    ui.focus = focus.value / 100;
    const inv = (1 - ui.focus) / 0.7, d = 1 / inv, off = (inv - 1 / 3) * 62;
    ghost.setAttribute('transform', `translate(${off.toFixed(2)} 0)`);
    const label = d > 30 ? 'infinity' : `${d < 3.5 ? d.toFixed(1) : Math.round(d)} m`, hit = Math.abs(off) < 1.2;
    readout.textContent = hit ? 'Focused at 3 m. The two chairs are one.' : `Focused at ${label}. The chair is at 3 m.`;
    focus.setAttribute('aria-valuetext', label); dirty = true;
  };
  focus.addEventListener('input', setFocus); setFocus();

  const STOPS = [2, 2.8, 4, 5.6, 8, 11, 16], LIGHT = ['all of it', 'a half', 'a quarter', 'an eighth', 'a 16th', 'a 32nd', 'a 64th'];
  const stop = $('#fstop');
  const setStop = () => {
    const i = +stop.value; ui.fstop = STOPS[i];
    $('#f-name').textContent = `f/${STOPS[i]}`; $('#f-mm').textContent = `${(50 / STOPS[i]).toFixed(1)} mm`; $('#f-light').textContent = LIGHT[i];
    stop.setAttribute('aria-valuetext', `f/${STOPS[i]}`); dirty = true;
  };
  stop.addEventListener('input', setStop); setStop();

  const setSpeed = (fire) => {
    ui.speed = +$('input[name=speed]:checked').value;
    const mm = 2250 / ui.speed;
    $('#slit').textContent = mm >= 36 ? 'the whole frame' : `${mm.toFixed(mm < 10 ? 1 : 0)} mm`; $('#open').textContent = `${+(1000 / ui.speed).toFixed(1)} ms`;
    if (fire) document.dispatchEvent(new Event('shutter')); dirty = true;
  };
  $$('input[name=speed]').forEach((r) => r.addEventListener('change', () => setSpeed(true)));
  $('#run').addEventListener('click', () => setSpeed(true)); setSpeed(false);

  let left = 36, audio;
  $('#release').addEventListener('click', () => {
    left = left > 0 ? left - 1 : 36;
    const s = Math.round((performance.now() - opened) / 1000), m = Math.floor(s / 60), time = m ? `${m} min ${s % 60} s` : `${s} seconds`;
    $('#after').textContent = left === 36 ? 'New roll loaded. 36 frames left.' : `That was it. You have been on this page for ${time}, long enough for ${(s * 125).toLocaleString('en')} of those. ${left} ${left === 1 ? 'frame' : 'frames'} left.`;
    document.dispatchEvent(new Event('press'));
    try {
      audio ||= new AudioContext();
      for (const [at, f, vol] of [[0, 2600, 0.5], [0.03, 1500, 0.35]]) {
        const n = audio.createBuffer(1, audio.sampleRate * 0.05, audio.sampleRate), d = n.getChannelData(0);
        for (let i = 0; i < d.length; i++) d[i] = (Math.random() * 2 - 1) * Math.exp(-i / d.length * 9);
        const src = audio.createBufferSource(), bp = audio.createBiquadFilter(), gn = audio.createGain();
        src.buffer = n; bp.type = 'bandpass'; bp.frequency.value = f; gn.gain.value = vol;
        src.connect(bp).connect(gn).connect(audio.destination); src.start(audio.currentTime + at);
      }
    } catch { /* silent is fine */ }
  });

  $$('a[data-to]').forEach((a) => a.addEventListener('click', (ev) => {
    ev.preventDefault();
    const s = sections[+a.dataset.to], h = $('h1,h2', s);
    scrollTo({ top: scrollY + middle(s) - eyeLine(), behavior: reduced.matches ? 'auto' : 'smooth' });
    history.replaceState(null, '', a.getAttribute('href')); h.focus({ preventScroll: true });
  }));
}

controls(); readScroll();
addEventListener('scroll', readScroll, { passive: true }); addEventListener('resize', readScroll);
reduced.addEventListener('change', readScroll);

const flat = () => {
  document.documentElement.classList.add('flat');
  const tick = () => paint(Math.min(Math.floor(target), poses.length - 2), target - Math.min(Math.floor(target), poses.length - 2));
  addEventListener('scroll', tick, { passive: true }); tick();
};
document.fonts.load('600 40px Archivo').catch(() => {}).then(() => {
  try { if (/[?&]flat/.test(location.search)) throw new Error('flat view requested'); start3D(); document.documentElement.classList.add('live'); } catch (err) { console.info('Showing still pictures:', err.message); flat(); }
});
