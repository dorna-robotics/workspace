// Model instances — a bench is thousands of parts from a few dozen models,
// and one draw command per part is what a tablet cannot keep up with (1,920
// tubes: 7,850 commands a picture). Here every part of the same model is
// drawn by the same command: one for its surface, one for its outline.
//
// The objects themselves stay plain three.js trees, in a group of their own
// that is never drawn: position them, pick them, hang data on them as ever.
//   add(root, model)   draw `model` (a copy, its meshes) at `root`
//   place(root)        `root` moved, or its `visible` changed
//   remove(root)       stop drawing it
// Copies of a model share geometry and material: that is what makes them
// one command, so a part cannot be restyled on its own. All of them can:
// `surface`, one material in the place of the models' own (camera_lines.js).

import * as THREE from "three";

const OUTLINE_ANGLE = 75;                // degrees between faces that make an edge
const HIDDEN = new THREE.Matrix4().makeScale(0, 0, 0);
const _m = new THREE.Matrix4();

// All parts that share one geometry and one material.
class Batch {
  constructor(scene, geometry, material, outlineMaterial, outlines) {
    this.surface = new THREE.InstancedMesh(geometry, material, 1);
    // three.js has instanced meshes only, but draws any object that says it
    // is one: the outline is the same instances, as lines
    this.outline = new THREE.LineSegments(new THREE.EdgesGeometry(geometry, OUTLINE_ANGLE), outlineMaterial);
    this.outline.isInstancedMesh = true;
    this.outline.instanceMatrix = this.surface.instanceMatrix;
    this.outline.instanceColor = null;
    this.outline.renderOrder = 10;
    this.outline.visible = outlines;
    this.parts = [];                     // slot → part
    for (const o of [this.surface, this.outline]) {
      o.count = 0;
      o.frustumCulled = false;           // its parts are all over the bench
      o.matrixAutoUpdate = false;
      scene.add(o);
    }
  }
  add(part) {
    const room = this.surface.instanceMatrix.count;
    if (this.parts.length === room) {
      const more = new THREE.InstancedBufferAttribute(new Float32Array(room * 2 * 16), 16);
      more.array.set(this.surface.instanceMatrix.array);
      for (const o of [this.surface, this.outline]) o.dispatchEvent({ type: "dispose" });   // frees the old buffer
      this.surface.instanceMatrix = this.outline.instanceMatrix = more;
    }
    part.batch = this;
    part.slot = this.parts.push(part) - 1;
    this.surface.count = this.outline.count = this.parts.length;
  }
  remove(part) {                         // the last one takes its slot
    const last = this.parts.pop();
    if (last !== part) {
      this.surface.getMatrixAt(last.slot, _m);
      last.slot = part.slot;
      this.parts[last.slot] = last;
      this.set(last, _m);
    }
    this.surface.count = this.outline.count = this.parts.length;
  }
  set(part, matrix) {
    this.surface.setMatrixAt(part.slot, matrix);
    this.surface.instanceMatrix.needsUpdate = true;
  }
}

export class ModelInstances {
  constructor(scene, outlineColor, surface = null) {
    this.scene = scene;
    this.surface = surface;
    this.outlineMaterial = new THREE.LineBasicMaterial({ color: outlineColor, toneMapped: false });
    this.outlines = true;
    this.batches = new Map();            // geometry → Map(material → Batch)
    this.parts = new Map();              // root → its parts
  }
  add(root, model) {
    const parts = [];
    model.updateMatrixWorld(true);       // not under root yet: places within the model
    model.traverse((o) => {
      if (!o.isMesh) return;
      const material = this.surface || o.material;
      let byMaterial = this.batches.get(o.geometry);
      if (!byMaterial) this.batches.set(o.geometry, byMaterial = new Map());
      let batch = byMaterial.get(material);
      if (!batch) byMaterial.set(material, batch = new Batch(this.scene, o.geometry, material, this.outlineMaterial, this.outlines));
      const part = { local: o.matrixWorld.clone() };
      batch.add(part);
      parts.push(part);
    });
    this.parts.set(root, parts);
    root.add(model);
    this.place(root);
  }
  place(root) {
    root.updateMatrixWorld(true);        // picking reads the tree: it moves with the picture
    for (const p of this.parts.get(root) || [])
      p.batch.set(p, root.visible ? _m.multiplyMatrices(root.matrixWorld, p.local) : HIDDEN);
  }
  remove(root) {
    for (const p of this.parts.get(root) || []) p.batch.remove(p);
    this.parts.delete(root);
  }
  showOutlines(on) {
    this.outlines = on;
    for (const m of this.batches.values()) for (const b of m.values()) b.outline.visible = on;
  }
}
