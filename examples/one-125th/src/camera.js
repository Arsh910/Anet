import * as THREE from 'three';
import { toCreasedNormals } from 'three/addons/utils/BufferGeometryUtils.js';

// One unit is 10 mm. The lens points along +z; light travels towards -z.
export const AXIS_Y = -0.5;
export const CHAIR = 'M-26 -62 L-22 60 M-26 -62 Q0 -74 26 -62 L22 60 M-25 -36 Q0 -45 25 -36 M-24 -14 Q0 -22 24 -14 M-36 8 L36 8 L30 -2 L-30 -2 Z M-34 8 L-38 72 M34 8 L38 72 M-36 38 L36 38';
const { PI, cos, sin, sqrt } = Math;

function canvasTexture(w, h, draw) {
  const c = document.createElement('canvas'); c.width = w; c.height = h;
  draw(c.getContext('2d'), w, h);
  const t = new THREE.CanvasTexture(c); t.colorSpace = THREE.SRGBColorSpace; t.anisotropy = 8;
  return t;
}

function materials() {
  let s = 7; const rnd = () => (s = (s * 16807) % 2147483647) / 2147483647;
  const grain = canvasTexture(512, 512, (g, w, h) => {
    g.fillStyle = '#000'; g.fillRect(0, 0, w, h);
    for (let i = 0; i < 5200; i++) {
      const x = rnd() * w, y = rnd() * h, r = 4 + rnd() * 5;
      for (const ox of [-w, 0, w]) for (const oy of [-h, 0, h]) {
        if (x + ox < -r || x + ox > w + r || y + oy < -r || y + oy > h + r) continue;
        const gr = g.createRadialGradient(x + ox, y + oy, 0, x + ox, y + oy, r);
        gr.addColorStop(0, 'rgba(255,255,255,.75)'); gr.addColorStop(1, 'rgba(60,60,60,0)');
        g.fillStyle = gr; g.fillRect(x + ox - r, y + oy - r, r * 2, r * 2);
      }
    }
  });
  grain.colorSpace = THREE.NoColorSpace;
  grain.wrapS = grain.wrapT = THREE.RepeatWrapping; grain.repeat.set(0.42, 0.42);
  const M = (color, metalness, roughness, extra) => new THREE.MeshStandardMaterial({ color, metalness, roughness, ...extra });
  return {
    chrome: M('#d9d8d3', 1, 0.3), polished: M('#eceae4', 1, 0.13), steel: M('#8d8f90', 1, 0.42),
    brass: M('#c79a4b', 1, 0.3), black: M('#17181a', 0.55, 0.46), matte: M('#101112', 0.1, 0.85),
    leather: M('#1b1b1c', 0.05, 0.56, { bumpMap: grain, bumpScale: 2.2 }),
    blade: M('#34373a', 0.9, 0.38, { side: THREE.DoubleSide }),
    cloth: M('#26262a', 0, 0.92), redDot: M('#c8321f', 0, 0.4),
    window: new THREE.MeshPhysicalMaterial({ color: '#0b1114', metalness: 0.2, roughness: 0.05, clearcoat: 1 }),
    frosted: M('#b9bfbd', 0.1, 0.5),
  };
}

function glass(tint, coat) {
  const m = new THREE.MeshPhysicalMaterial({
    color: tint, roughness: 0.02, metalness: 0, ior: 1.95, specularColor: coat,
    transparent: true, depthWrite: false, side: THREE.DoubleSide, envMapIntensity: 1.5,
  });
  // Clear in the middle, opaque where it reflects: ordinary opacity would dim the highlights too.
  m.onBeforeCompile = (sh) => {
    sh.fragmentShader = sh.fragmentShader.replace('#include <opaque_fragment>', `
      float fr = pow(1.0 - abs(dot(normalize(normal), normalize(vViewPosition))), 2.2);
      float sp = dot(reflectedLight.directSpecular + reflectedLight.indirectSpecular, vec3(0.333));
      diffuseColor.a = clamp(0.10 + fr * 0.5 + sp * 1.5, 0.0, 0.94);
      #include <opaque_fragment>`);
  };
  return m;
}

const crease = (g, a = 0.5) => toCreasedNormals(g, a);

function stadiumShape(w, d) {
  const r = d / 2, x = w / 2 - r, s = new THREE.Shape();
  s.moveTo(-x, -r); s.lineTo(x, -r); s.absarc(x, 0, r, -PI / 2, PI / 2, false);
  s.lineTo(-x, r); s.absarc(-x, 0, r, PI / 2, PI * 1.5, false);
  return s;
}
function slab(shape, y0, y1, b = 0.08) {
  const g = new THREE.ExtrudeGeometry(shape, { depth: y1 - y0 - 2 * b, bevelEnabled: b > 0, bevelSize: b, bevelOffset: -b, bevelThickness: b, bevelSegments: 4, curveSegments: 40 });
  g.translate(0, 0, b); g.rotateX(-PI / 2); g.translate(0, y0, 0);
  return crease(g);
}
function roundRect(w, h, r, C = THREE.Shape) {
  const s = new C(), x = w / 2, y = h / 2;
  s.moveTo(-x + r, -y); s.lineTo(x - r, -y); s.absarc(x - r, -y + r, r, -PI / 2, 0, false);
  s.lineTo(x, y - r); s.absarc(x - r, y - r, r, 0, PI / 2, false);
  s.lineTo(-x + r, y); s.absarc(-x + r, y - r, r, PI / 2, PI, false);
  s.lineTo(-x, -y + r); s.absarc(-x + r, -y + r, r, PI, PI * 1.5, false);
  return s;
}
function plate(shape, depth, b = 0.03) {
  return crease(new THREE.ExtrudeGeometry(shape, { depth: depth - 2 * b, bevelEnabled: b > 0, bevelSize: b, bevelOffset: -b, bevelThickness: b, bevelSegments: 3, curveSegments: 48 }).translate(0, 0, b));
}
// Hollow ring around z, from z0 to z1.
function ring(ro, ri, z0, z1, c = 0.05) {
  const p = [[ri, z0], [ri, z1], [ro - c, z1], [ro, z1 - c], [ro, z0 + c], [ro - c, z0], [ri, z0]].map(([r, z]) => new THREE.Vector2(r, -z));
  return crease(new THREE.LatheGeometry(p, 128).rotateX(-PI / 2), 0.4);
}
function toothed(radius, ri, depth, b = 0.04, steps = 360) {
  const s = new THREE.Shape();
  for (let i = 0; i < steps; i++) {
    const a = i / steps * PI * 2, r = radius(a);
    if (i) s.lineTo(r * cos(a), r * sin(a)); else s.moveTo(r, 0);
  }
  s.closePath();
  if (ri) { const h = new THREE.Path(); h.absarc(0, 0, ri, 0, PI * 2, true); s.holes.push(h); }
  return crease(new THREE.ExtrudeGeometry(s, { depth: depth - 2 * b, bevelEnabled: true, bevelSize: b, bevelOffset: -b, bevelThickness: b, bevelSegments: 2, curveSegments: 64 }).translate(0, 0, b), 0.35);
}
const knurl = (R, n, d) => (a) => R - d * Math.abs(((a * n / (2 * PI)) % 1) * 2 - 1);

const sag = (R, y) => (R > 0 ? R - sqrt(R * R - y * y) : -(-R - sqrt(R * R - y * y)));
function lensGeometry(r, R1, R2, t) {
  const p = [], N = 28;
  for (let i = 0; i <= N; i++) { const y = Math.max(r * i / N, 1e-4); p.push(new THREE.Vector2(y, t / 2 + sag(R2, y))); }
  for (let i = N; i >= 0; i--) { const y = Math.max(r * i / N, 1e-4); p.push(new THREE.Vector2(y, -t / 2 + sag(R1, y))); }
  return crease(new THREE.LatheGeometry(p.reverse(), 96).rotateX(-PI / 2), 0.6);
}

export function buildCamera() {
  const mat = materials(), root = new THREE.Group(), P = {};
  const part = (name, parent = root) => { const g = new THREE.Group(); parent.add(g); P[name] = g; return g; };
  const add = (g, geo, m, x = 0, y = 0, z = 0) => {
    const o = new THREE.Mesh(geo, m); o.position.set(x, y, z);
    o.castShadow = o.receiveShadow = !m.transparent; g.add(o); return o;
  };
  const anchors = {};
  const anchor = (id, g, x, y, z) => { const o = new THREE.Object3D(); o.position.set(x, y, z); g.add(o); anchors[id] = o; };
  const W = 13.8, D = 3.3, R = D / 2, X = W / 2 - R, Y0 = -3.2, Y1 = 2.0;

  // Chassis, gate and shutter
  const chassis = part('chassis'), gy = AXIS_Y;
  add(chassis, slab(stadiumShape(W, D), -3.8, Y0, 0.07), mat.chrome);
  add(chassis, slab(stadiumShape(W - 0.1, D - 0.1), Y1 - 0.02, Y1 + 0.1, 0.02), mat.black);
  const gateShape = roundRect(7.8, 4.95, 0.1);
  gateShape.holes.push(roundRect(3.6, 2.4, 0.06, THREE.Path));
  add(chassis, plate(gateShape, 0.16), mat.black, 0, gy - 0.1, -0.5);
  const lip = roundRect(3.86, 2.66, 0.1); lip.holes.push(roundRect(3.6, 2.4, 0.06, THREE.Path));
  add(chassis, plate(lip, 0.1), mat.steel, 0, gy - 0.1, -0.36);
  for (const x of [-2.75, 2.75]) {
    add(chassis, new THREE.CylinderGeometry(0.3, 0.3, 4.4, 40), mat.brass, x, gy, -0.05);
    add(chassis, new THREE.CylinderGeometry(0.315, 0.315, 2.7, 40), mat.cloth, x, gy, -0.05);
    for (const y of [-2.1, 2.1]) add(chassis, new THREE.CylinderGeometry(0.42, 0.42, 0.18, 40), mat.steel, x, gy + y, -0.05);
  }
  for (const x of [-3.6, 3.6]) for (const y of [-2.2, 2.0]) {
    add(chassis, new THREE.CylinderGeometry(0.13, 0.13, 0.1, 24).rotateX(PI / 2), mat.polished, x, gy + y, -0.32);
    add(chassis, new THREE.BoxGeometry(0.2, 0.03, 0.02), mat.matte, x, gy + y, -0.265).rotation.z = x * y;
  }
  [[0.42, -1.5], [0.28, -0.82], [0.36, -0.2], [0.22, 0.36], [0.34, 0.9]].forEach(([r, x], i) => {
    add(chassis, toothed(knurl(r, 18 + i * 4, 0.05), 0.07, 0.1, 0.01), i % 2 ? mat.steel : mat.brass, x, 1.42, -0.3);
  });
  // Each curtain runs from its drum to its moving edge, so scaling a unit box winds it.
  const strip = (w, d, m, z) => add(chassis, new THREE.BoxGeometry(w, 2.7, d), m, 0, gy - 0.1, z);
  P.curtain1 = strip(1, 0.03, mat.cloth, -0.56); P.curtain2 = strip(1, 0.03, mat.cloth, -0.6);
  P.edge1 = strip(0.07, 0.05, mat.polished, -0.55); P.edge2 = strip(0.07, 0.05, mat.polished, -0.58);
  P.slit = new THREE.Mesh(new THREE.PlaneGeometry(1, 2.5), new THREE.MeshBasicMaterial({ color: '#fff3cf', transparent: true, toneMapped: false }));
  P.slit.position.set(0, gy - 0.1, -0.64); chassis.add(P.slit);
  anchor('curtains', chassis, 1.2, gy + 1.2, -0.4);

  // Front shell and back door
  const halfShell = (g, front) => {
    const s = new THREE.Shape();
    s.absarc(0, 0, R, 0, PI / 2, false); s.absarc(0, 0, R - 0.16, PI / 2, 0, true);
    const geo = crease(new THREE.ExtrudeGeometry(s, { depth: Y1 - Y0, bevelEnabled: false, curveSegments: 32 }).rotateX(-PI / 2).translate(0, Y0, 0));
    const right = add(g, geo, mat.leather, X), left = add(g, geo, mat.leather, -X); // geometry covers +x, -z
    if (front) { right.rotation.y = -PI / 2; left.rotation.y = PI; } else left.rotation.y = PI / 2;
  };
  const shell = part('shell'); halfShell(shell, true);
  const face = new THREE.Shape();
  face.moveTo(-X, Y0); face.lineTo(X, Y0); face.lineTo(X, Y1); face.lineTo(-X, Y1); face.closePath();
  const hole = new THREE.Path(); hole.absarc(0, AXIS_Y, 2.3, 0, PI * 2, true); face.holes.push(hole);
  add(shell, new THREE.ExtrudeGeometry(face, { depth: 0.16, bevelEnabled: false, curveSegments: 64 }), mat.leather, 0, 0, R - 0.16);
  add(shell, ring(2.62, 2.2, R - 0.1, R + 0.1), mat.chrome, 0, AXIS_Y);
  add(shell, new THREE.CylinderGeometry(0.36, 0.36, 0.22, 48).rotateX(PI / 2), mat.chrome, -3.9, 0.3, R + 0.11);
  add(shell, plate(roundRect(0.34, 1.6, 0.16), 0.12), mat.chrome, -3.9, -0.35, R + 0.14);
  anchor('shell', shell, 4.6, Y1, R);

  const back = part('back'); halfShell(back, false);
  add(back, new THREE.BoxGeometry(X * 2, Y1 - Y0, 0.16), mat.leather, 0, (Y0 + Y1) / 2, -R + 0.08);
  add(back, plate(roundRect(5.2, 3.5, 0.12), 0.14), mat.black, 0, gy - 0.1, -R + 0.3);
  anchor('back', back, 0, Y1, -R);

  // Film
  const film = part('film');
  const filmTex = canvasTexture(2048, 896, (g, w, h) => { // 80 x 35 mm
    const u = w / 80; g.fillStyle = '#6d6a72'; g.fillRect(0, 0, w, h);
    g.save(); g.translate(40 * u, 17.5 * u); g.scale(-1, -1); // the lens turns the picture over
    g.beginPath(); g.rect(-18 * u, -12 * u, 36 * u, 24 * u); g.clip();
    g.fillStyle = '#e2dccf'; g.fillRect(-18 * u, -12 * u, 36 * u, 24 * u);
    g.fillStyle = '#9a9387'; g.fillRect(-18 * u, 6 * u, 36 * u, 7 * u);
    g.scale(u * 0.135, u * 0.135); g.lineWidth = 6; g.lineJoin = 'round'; g.strokeStyle = '#1b1a1a'; g.stroke(new Path2D(CHAIR));
    g.restore();
    g.globalCompositeOperation = 'destination-out';
    for (let x = 1; x < 80; x += 4.75) for (const y of [2, 30.2]) { g.beginPath(); g.roundRect(x * u, y * u, 2 * u, 2.8 * u, 0.5 * u); g.fill(); }
  });
  add(film, new THREE.PlaneGeometry(8, 3.5), new THREE.MeshStandardMaterial({ map: filmTex, alphaTest: 0.5, roughness: 0.35, side: THREE.DoubleSide }), 0, gy - 0.1, -0.9);
  const can = new THREE.Group(); can.position.set(5.25, gy - 0.1, -0.05); film.add(can);
  const label = canvasTexture(1024, 512, (g, w, h) => {
    g.fillStyle = '#f2b91d'; g.fillRect(0, 0, w, h); g.fillStyle = '#191712'; g.fillRect(0, 0, w, 90); g.fillRect(0, h - 60, w, 60);
    g.font = '800 190px Archivo, sans-serif'; for (const x of [60, 570]) g.fillText('400', x, 330);
    g.font = '600 42px Archivo, sans-serif'; for (const x of [66, 576]) g.fillText('36 exposures', x, 405);
  });
  add(can, new THREE.CylinderGeometry(1.2, 1.2, 4.2, 64, 1, true), new THREE.MeshStandardMaterial({ map: label, roughness: 0.4, metalness: 0.2 }));
  for (const y of [-2.13, 2.13]) add(can, new THREE.CylinderGeometry(1.25, 1.25, 0.14, 64), mat.matte, 0, y);
  add(can, new THREE.CylinderGeometry(0.4, 0.4, 4.9, 32), mat.matte);
  const spool = new THREE.Group(); spool.position.set(-5.25, gy - 0.1, -0.05); film.add(spool);
  add(spool, new THREE.CylinderGeometry(0.95, 0.95, 3.5, 64), new THREE.MeshStandardMaterial({ color: '#4b484f', roughness: 0.35 }));
  for (const y of [-1.95, 1.95]) add(spool, new THREE.CylinderGeometry(1.2, 1.2, 0.16, 64), mat.matte, 0, y);
  add(spool, new THREE.CylinderGeometry(0.3, 0.3, 4.6, 32), mat.steel);
  anchor('film', film, 5.25, gy + 2.3, 0);

  // Top plate and its controls
  const top = part('top'), Ty = 3.55;
  add(top, slab(stadiumShape(W, D), Y1 + 0.1, Ty, 0.13), mat.chrome);
  const win = (x, w, h, m, y = 2.82) => {
    const f = roundRect(w + 0.24, h + 0.24, 0.14); f.holes.push(roundRect(w, h, 0.07, THREE.Path));
    add(top, plate(f, 0.12), mat.polished, x, y, R - 0.02);
    add(top, new THREE.ShapeGeometry(roundRect(w, h, 0.07)), m, x, y, R + 0.015);
  };
  win(4.7, 1.45, 0.86, mat.window); win(1.9, 1.5, 0.56, mat.frosted); win(-1.1, 0.5, 0.4, mat.window);
  for (let i = -6; i <= 6; i++) add(top, new THREE.BoxGeometry(0.03, 0.56, 0.03), mat.steel, 1.9 + i * 0.11, 2.82, R + 0.03);
  const turned = (r, n, d, h = 0.5) => toothed(knurl(r, n, d), 0, h, 0.05, 480).rotateX(-PI / 2);
  const dial = part('dial', top); dial.position.set(-2.4, Ty, 0);
  add(dial, new THREE.CylinderGeometry(0.98, 1.0, 0.08, 64), mat.polished, 0, 0.03);
  add(dial, turned(0.9, 60, 0.05), mat.chrome, 0, 0.06);
  const dialTex = canvasTexture(512, 512, (g, w) => {
    g.translate(w / 2, w / 2); g.textAlign = 'center'; g.textBaseline = 'middle'; g.font = '600 46px Archivo, sans-serif';
    ['B', '1', '2', '4', '8', '15', '30', '60', '125', '250', '500', '1000'].forEach((t, i) => {
      g.save(); g.rotate((i - 8) * PI / 6); g.translate(0, -190); g.fillStyle = t === '60' ? '#b3261a' : '#17171a'; g.fillText(t, 0, 0); g.restore();
    });
    g.beginPath(); g.arc(0, 0, 105, 0, 7); g.lineWidth = 3; g.stroke();
  });
  add(dial, new THREE.CircleGeometry(0.84, 64).rotateX(-PI / 2), new THREE.MeshStandardMaterial({ map: dialTex, transparent: true, roughness: 0.5 }), 0, 0.565);
  const lever = part('lever', top); lever.position.set(-5.2, Ty, -0.3);
  add(lever, turned(0.72, 1, 0, 0.3), mat.chrome);
  const arm = new THREE.Shape();
  arm.moveTo(-0.5, 0.45); arm.quadraticCurveTo(1.0, 1.0, 2.5, 1.15); arm.quadraticCurveTo(2.8, 1.05, 2.65, 0.8); arm.quadraticCurveTo(1.3, 0.5, 0.55, -0.3); arm.closePath();
  add(lever, slab(arm, 0.3, 0.46, 0.04), mat.chrome);
  const release = part('release', top); release.position.set(-3.85, Ty, 0.7);
  add(top, new THREE.CylinderGeometry(0.34, 0.38, 0.14, 48), mat.polished, -3.85, Ty + 0.07, 0.7);
  add(release, new THREE.CylinderGeometry(0.22, 0.22, 0.34, 48), mat.chrome, 0, 0.14);
  add(top, turned(0.82, 48, 0.06), mat.chrome, 5.15, Ty, 0);
  add(top, new THREE.CylinderGeometry(0.5, 0.55, 0.14, 48), mat.polished, 5.15, Ty + 0.55, 0);
  for (const s of [-1, 1]) {
    add(top, new THREE.BoxGeometry(0.1, 0.22, 1.8), mat.chrome, 1.3 + s * 0.98, Ty + 0.1, -0.1);
    add(top, new THREE.BoxGeometry(0.34, 0.06, 1.8), mat.chrome, 1.3 + s * 0.85, Ty + 0.22, -0.1);
  }
  add(top, new THREE.BoxGeometry(1.95, 0.05, 1.8), mat.steel, 1.3, Ty + 0.02, -0.1);
  anchor('dial', top, -2.4, Ty + 0.55, 0);

  // Rangefinder
  const finder = part('finder'), fy = 2.82;
  add(finder, plate(roundRect(9.6, 1.9, 0.1), 0.14).rotateX(-PI / 2), mat.steel, 1.3, Y1 + 0.1, 0);
  add(finder, new THREE.BoxGeometry(1.05, 1.05, 1.05), glass('#bfe0e2', '#ffffff'), 4.7, fy, 0.1);
  add(finder, new THREE.PlaneGeometry(1.46, 1.02), new THREE.MeshStandardMaterial({ color: '#e0b55c', metalness: 1, roughness: 0.15, transparent: true, opacity: 0.6, side: THREE.DoubleSide }), 4.7, fy, 0.1).rotation.y = PI / 4;
  const mirror = part('mirror', finder); mirror.position.set(-1.1, fy, 0.1);
  add(mirror, new THREE.BoxGeometry(1.15, 0.9, 0.1), mat.polished).rotation.y = PI / 4;
  add(mirror, new THREE.CylinderGeometry(0.34, 0.34, 0.16, 40), mat.brass, 0, -0.5);
  add(mirror, new THREE.BoxGeometry(2.2, 0.1, 0.2), mat.brass, -1.0, -0.5, 0.1);
  add(finder, ring(0.52, 0.38, -1.5, -0.7), mat.brass, 4.7, fy);
  const mask = roundRect(1.5, 0.9, 0.04); mask.holes.push(roundRect(1.1, 0.6, 0.03, THREE.Path));
  add(finder, plate(mask, 0.06, 0.01), mat.black, 1.9, fy, 0.75);
  for (const x of [0.3, 3.2]) add(finder, new THREE.CylinderGeometry(0.14, 0.14, 0.2, 24), mat.brass, x, Y1 + 0.28, -0.7);
  anchor('cube', finder, 4.7, fy + 0.52, 0.1); anchor('mirror', finder, -1.1, fy + 0.45, 0.1);

  // Lens
  const lens = part('lens'); lens.position.y = AXIS_Y;
  const band = (g, r, z0, z1, draw) => { // engraved numerals wrapped round a ring
    const geo = new THREE.CylinderGeometry(r, r, z1 - z0, 128, 1, true).rotateX(PI / 2);
    add(g, geo, new THREE.MeshStandardMaterial({ map: canvasTexture(4096, 160, draw), transparent: true, roughness: 0.5, metalness: 0.2 }), 0, 0, (z0 + z1) / 2);
  };
  const ink = (g, size) => { g.font = `600 ${size}px Archivo, sans-serif`; g.textAlign = 'center'; g.textBaseline = 'middle'; g.fillStyle = '#18181a'; };

  const mount = part('mount', lens);
  add(mount, ring(2.4, 1.75, 1.72, 2.0), mat.polished);
  for (let i = 0; i < 3; i++) {
    const s = new THREE.Shape(), a = i * PI * 2 / 3;
    s.absarc(0, 0, 2.18, a, a + 0.9, false); s.absarc(0, 0, 1.8, a + 0.9, a, true);
    add(mount, plate(s, 0.14, 0.02), mat.steel, 0, 0, 1.5);
  }
  add(mount, new THREE.SphereGeometry(0.1, 24, 16), mat.redDot, 0, 2.38, 1.88);
  anchor('mount', mount, 0, 2.4, 1.8);

  const focus = part('focus', lens);
  add(focus, ring(1.95, 1.55, 1.9, 3.5), mat.brass);
  add(focus, toothed((a) => 2.34 - 0.13 * Math.pow(Math.max(0, cos(a * 9)), 0.6), 1.96, 0.95, 0.06, 720), mat.chrome, 0, 0, 2.02);
  add(focus, ring(2.2, 1.96, 2.97, 3.5), mat.chrome);
  band(focus, 2.206, 3.0, 3.46, (g, w, h) => {
    ink(g, 92); ['0.7', '0.8', '1', '1.2', '1.5', '2', '3', '5', '10', '∞'].forEach((t, i) => g.fillText(t, w * (0.1 + i * 0.09), h / 2));
  });
  anchor('focus', focus, 0, 2.34, 2.5);

  const aperture = part('aperture', lens);
  add(aperture, toothed(knurl(2.16, 90, 0.05), 1.96, 0.34, 0.03, 720), mat.chrome, 0, 0, 3.54);
  add(aperture, ring(2.08, 1.96, 3.86, 4.24), mat.chrome);
  band(aperture, 2.086, 3.88, 4.22, (g, w, h) => {
    ink(g, 104); for (const o of [0.02, 0.52]) ['2', '2.8', '4', '5.6', '8', '11', '16'].forEach((t, i) => g.fillText(t, w * (o + 0.03 + i * 0.066), h / 2));
  });

  const bezel = part('bezel', lens);
  add(bezel, ring(2.02, 1.62, 4.26, 5.1, 0.07), mat.chrome);
  add(bezel, crease(new THREE.LatheGeometry([[1.5, 4.72], [1.64, 5.06], [1.95, 5.112]].map(([r, z]) => new THREE.Vector2(r, -z)), 128).rotateX(-PI / 2)), new THREE.MeshStandardMaterial({ color: '#141516', roughness: 0.5, metalness: 0.4, side: THREE.DoubleSide }));
  const nameTex = canvasTexture(1024, 1024, (g, w) => {
    g.translate(w / 2, w / 2); ink(g, 64); g.fillStyle = '#e9e6dc';
    const write = (t, mid) => [...t].forEach((ch, i) => { g.save(); g.rotate(mid + (i - (t.length - 1) / 2) * 0.1); g.translate(0, -466); g.fillText(ch, 0, 0); g.restore(); });
    write('50 mm   1:2', 0); write('OSTREL', PI);
  });
  add(bezel, new THREE.RingGeometry(1.62, 1.95, 128), new THREE.MeshStandardMaterial({ map: nameTex, transparent: true, roughness: 0.5 }), 0, 0, 5.12);

  anchor('bezel', bezel, 0, 2.02, 4.7);

  const element = (name, z, items) => {
    const g = part(name, lens); let edge = 0; g.userData.z = z;
    for (const [r, R1, R2, t, dz, tint, coat] of items) { add(g, lensGeometry(r, R1, R2, t), glass(tint, coat), 0, 0, z + dz).renderOrder = 2; edge = Math.max(edge, r); }
    add(g, ring(edge + 0.1, edge + 0.005, z - 0.16, z + 0.16, 0.025), mat.brass);
    anchor(name, g, 0, edge + 0.1, z);
  };
  const clear = '#cfe6ea', warm = '#e8dcc0', amber = '#ffd9a0', violet = '#d9b8ff';
  element('e1', 4.55, [[1.45, 3.2, 12, 0.36, 0, clear, amber]]);
  element('e2', 4.05, [[1.2, 1.9, 6, 0.5, 0.075, clear, violet], [1.2, 6, 1.6, 0.15, -0.25, warm, amber]]);
  element('e3', 2.95, [[1.15, -1.5, 8, 0.15, 0.275, warm, amber], [1.15, 8, -2.1, 0.55, -0.075, clear, violet]]);
  element('e4', 2.3, [[1.25, 10, -3.2, 0.44, 0, clear, amber]]);

  // Ten crescents, each pinned at one end. Swinging them in closes the hole.
  const iris = part('iris', lens); iris.userData.z = 3.55;
  add(iris, ring(1.94, 1.84, 3.4, 3.7, 0.02), mat.brass); add(iris, ring(1.9, 1.2, 3.4, 3.45, 0.01), mat.black);
  const RB = 1.5, RIN = 1.15, blade = new THREE.Shape(), blades = [];
  blade.absarc(0, 0, 1.83, -0.12, 2.75, false); blade.absarc(0, 0, RIN, 2.75, -0.12, true);
  const bladeGeo = new THREE.ShapeGeometry(blade, 48).translate(-RB, 0, 0);
  for (let i = 0; i < 10; i++) {
    const a = new THREE.Group(), t = new THREE.Group(); a.rotation.z = i * PI / 5; iris.add(a);
    t.position.set(RB, 0, 3.53); t.rotation.x = 0.045; a.add(t); blades.push(add(t, bladeGeo, mat.blade));
    add(a, new THREE.CylinderGeometry(0.06, 0.06, 0.06, 16).rotateX(PI / 2), mat.polished, RB, 0, 3.58);
  }
  P.setIris = (r) => { const th = 2 * Math.asin((RIN - r) / (2 * RB)); for (const b of blades) b.rotation.z = th; };
  anchor('iris', iris, 0, 1.94, 3.55);

  P.setCurtains = (p1, p2) => { // trailing edge of the first curtain, leading edge of the second
    const a = Math.max(2.72 - p1, 0.001), b = Math.max(p2 + 2.72, 0.001);
    P.curtain1.scale.x = a; P.curtain1.position.x = p1 + a / 2; P.edge1.position.x = p1;
    P.curtain2.scale.x = b; P.curtain2.position.x = p2 - b / 2; P.edge2.position.x = p2;
    P.slit.scale.x = Math.max(p1 - p2, 0.0001); P.slit.position.x = (p1 + p2) / 2;
  };
  return { root, P, anchors };
}
