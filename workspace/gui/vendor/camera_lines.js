// Camera lines — the scene's CAD edges as a real camera sees them, to lie
// over its live picture: hidden edges left out, bent as its lens bends.
//
//   const lines = new CameraLines(renderer, view, "#0a84ff");
//   view: {size: [w, h], K, D, lens} as GET /lens_view answers (Inspection.
//   lens_view): OpenCV's K and D for a w x h photo, the lens's pose [x, y, z,
//   a, b, c] in its component's body
//   lines.render(scene, bodyMatrix)      the scene's own materials draw it:
//                                        SURFACE for faces, LINE_COLOR for edges
//
// A lens bends straight lines and a graphics card draws only straight ones.
// So the scene is drawn straight first (a picture a little larger than the
// camera's), and that picture is laid on a fine net whose knots sit where
// the lens puts them. All of it on the viewing device; the camera's unit
// does nothing.

import * as THREE from "three";

// Faces hide what is behind them and are not seen; they sit a hair back, so
// an edge is never hidden by its own faces.
export const SURFACE = new THREE.MeshBasicMaterial({ colorWrite: false, side: THREE.DoubleSide,
  polygonOffset: true, polygonOffsetFactor: 1, polygonOffsetUnits: 4 });
export const LINE_COLOR = 0xffffff;      // what is an edge; its colour comes with the bending

const NEAR = 60, FAR = 20000;            // mm; nearer is the camera's own housing
const NET = [64, 48];
const MARGIN = 0.02;
const FULL = 1200;                       // px: a picture this wide has lines at their full width

// OpenCV's lens model: where a ray (x, y, 1) lands, in focal lengths.
function bend(x, y, [k1 = 0, k2 = 0, p1 = 0, p2 = 0, k3 = 0, k4 = 0, k5 = 0, k6 = 0, s1 = 0, s2 = 0, s3 = 0, s4 = 0]) {
  const r = x * x + y * y, q = r * r;
  const f = (1 + k1 * r + k2 * q + k3 * q * r) / (1 + k4 * r + k5 * q + k6 * q * r);
  return [x * f + 2 * p1 * x * y + p2 * (r + 2 * x * x) + s1 * r + s2 * q,
          y * f + p1 * (r + 2 * y * y) + 2 * p2 * x * y + s3 * r + s4 * q];
}
// The other way, by Newton from a ray close to it.
export function unbend(u, v, D, [x, y]) {
  const h = 1e-5;
  for (let i = 0; i < 20; i++) {
    const [a, b] = bend(x, y, D), [ax, bx] = bend(x + h, y, D), [ay, by] = bend(x, y + h, D);
    const xx = (ax - a) / h, yx = (bx - b) / h, xy = (ay - a) / h, yy = (by - b) / h, det = xx * yy - xy * yx;
    const du = u - a, dv = v - b;
    x += (yy * du - xy * dv) / det;
    y += (xx * dv - yx * du) / det;
    if (Math.abs(du) + Math.abs(dv) < 1e-9) break;
  }
  return [x, y];
}

// How far out the model holds: [ray, where it lands]. A wide lens's is fitted
// to where the calibration had points; further out its curve flattens, then
// turns back. Nothing is drawn there: the corners of such a picture.
const FLAT = 0.3;                        // of the middle's slope
function reach(D) {
  const step = 0.01, at = (r) => bend(r, 0, D)[0];
  let r = 0;
  while (r < 4 && at(r + step) - at(r) > FLAT * step) r += step;
  return [r, at(r)];
}

const VERT = `
  attribute vec2 ray; attribute float known; varying float ok; uniform vec4 box; varying vec2 at;
  void main() { ok = known; at = (vec2(ray.x, -ray.y) - box.xy) / box.zw; gl_Position = vec4(position.xy, 0., 1.); }`;
// an edge about 1.5 px wide, thinner on a small picture, with a soft dark
// rim: it reads on white and on black
const FRAG = `
  uniform sampler2D drawn; uniform vec2 px; uniform vec3 color; varying vec2 at; varying float ok;
  float ring(float r) {
    float m = 0.;
    for (int i = 0; i < 8; i++) { float a = float(i) * .7853982; m = max(m, texture2D(drawn, at + r * px * vec2(cos(a), sin(a))).a); }
    return m;
  }
  void main() {
    if (ok < .999) { gl_FragColor = vec4(0.); return; }
    float line = max(texture2D(drawn, at).a, .8 * ring(.8)), rim = .4 * ring(2.);
    float a = line + rim * (1. - line);
    gl_FragColor = vec4(color * line, a);
  }`;

export class CameraLines {
  constructor(renderer, { size: [w, h], K, D, lens }, color) {
    this.renderer = renderer;
    this.focal = K[0][0] / w;                       // in picture widths
    const [a, b, c] = lens.slice(3).map((d) => d * Math.PI / 180), angle = Math.hypot(a, b, c);
    const q = new THREE.Quaternion();
    if (angle > 1e-12) q.setFromAxisAngle(new THREE.Vector3(a / angle, b / angle, c / angle), angle);
    // OpenCV looks along +z with y down, three.js along -z with y up
    this.lens = new THREE.Matrix4().compose(new THREE.Vector3(...lens), q, new THREE.Vector3(1, 1, 1))
      .multiply(new THREE.Matrix4().makeScale(1, -1, -1));

    const [nx, ny] = NET, knot = [], ray = [], known = [], index = [], [most, lands] = reach(D);
    for (let j = 0; j <= ny; j++) for (let i = 0; i <= nx; i++) {
      const u = (i / nx * w - K[0][2]) / K[0][0], v = (j / ny * h - K[1][2]) / K[1][1], out = Math.hypot(u, v);
      known.push(out < lands ? 1 : 0);
      // outwards from the middle, a short way at a time
      let at = [0, 0];
      if (out < lands) for (let k = 1; k <= 5; k++) at = unbend(u * k / 5, v * k / 5, D, at);
      else at = [u / out * most, v / out * most];
      ray.push(at);
      knot.push(2 * i / nx - 1, 1 - 2 * j / ny, 0);
      if (i < nx && j < ny) { const o = j * (nx + 1) + i, b = o + nx + 1; index.push(o, b, o + 1, o + 1, b, b + 1); }
    }
    const xs = ray.map((r) => r[0]), ys = ray.map((r) => -r[1]);
    const box = [Math.min(...xs) - MARGIN, Math.min(...ys) - MARGIN, Math.max(...xs) + MARGIN, Math.max(...ys) + MARGIN];
    this.span = [box[2] - box[0], box[3] - box[1]];

    this.camera = new THREE.Camera();
    this.camera.matrixAutoUpdate = this.camera.matrixWorldAutoUpdate = false;
    this.camera.projectionMatrix.makePerspective(box[0] * NEAR, box[2] * NEAR, box[3] * NEAR, box[1] * NEAR, NEAR, FAR);
    this.camera.projectionMatrixInverse.copy(this.camera.projectionMatrix).invert();

    this.straight = new THREE.WebGLRenderTarget(1, 1, { samples: 4 });
    const net = new THREE.BufferGeometry();
    net.setAttribute("position", new THREE.Float32BufferAttribute(knot, 3));
    net.setAttribute("ray", new THREE.Float32BufferAttribute(ray.flat(), 2));
    net.setAttribute("known", new THREE.Float32BufferAttribute(known, 1));
    net.setIndex(index);
    this.px = new THREE.Vector2();
    const mesh = new THREE.Mesh(net, new THREE.ShaderMaterial({ vertexShader: VERT, fragmentShader: FRAG,
      blending: THREE.NoBlending, depthTest: false, depthWrite: false, uniforms: {
        drawn: { value: this.straight.texture }, px: { value: this.px },
        box: { value: new THREE.Vector4(box[0], box[1], ...this.span) },
        color: { value: new THREE.Color().setStyle(color, THREE.LinearSRGBColorSpace) } } }));   // as written: no colour management
    mesh.frustumCulled = false;
    this.picture = new THREE.Scene().add(mesh);
    this._size = new THREE.Vector2();
  }

  render(scene, bodyMatrix) {
    const { renderer, camera, straight } = this;
    renderer.getDrawingBufferSize(this._size);
    const f = this.focal * this._size.x, w = Math.round(this.span[0] * f), h = Math.round(this.span[1] * f);
    if (straight.width !== w || straight.height !== h) straight.setSize(w, h);
    const ratio = renderer.getPixelRatio();
    this.px.set(1 / w, 1 / h).multiplyScalar(ratio * Math.min(1, this._size.x / ratio / FULL));
    camera.matrixWorld.multiplyMatrices(bodyMatrix, this.lens);
    camera.matrixWorldInverse.copy(camera.matrixWorld).invert();
    renderer.setClearColor(0x000000, 0);
    renderer.setRenderTarget(straight);
    renderer.render(scene, camera);
    renderer.setRenderTarget(null);
    renderer.render(this.picture, camera);
  }
}
