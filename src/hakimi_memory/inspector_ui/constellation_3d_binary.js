// Use the same world-space orbit and zoom limit for projection and cropping.
const ORBIT_RADIUS = 5.72;
export const DISK_RADIUS = 12.4;
const ORBIT_TO_DISK = ORBIT_RADIUS / DISK_RADIUS;

// Fix the orbital plane in galaxy coordinates. Looking down the orbital
// radius now puts one horizon in front of the other, even at close zoom.
export function binaryOffset(basis, phase, z, focalPx, maxRadiusPx) {
  const { forward, eye } = basis;
  const depth = (z - eye[2]) * forward[2] - eye[0] * forward[0] - eye[1] * forward[1];
  // Match the same near-camera cap as the two WebGL disk billboards.
  const radius = Math.min(ORBIT_RADIUS, Math.max(0, depth) * maxRadiusPx / focalPx * ORBIT_TO_DISK);
  const a = 0.54 - phase;
  return [radius * Math.cos(a), radius * Math.sin(a), 0];
}

function ribbon(ctx, gradient, width, opacity) {
  ctx.strokeStyle = gradient;
  ctx.lineWidth = width;
  ctx.globalAlpha = opacity;
  ctx.stroke();
}

// Twin Roche lobes with two counter-flowing strands at the saddle. Build
// the paths in local coordinates along the live, projected binary axis.
function paintWeave(ctx, half, radius, t, alpha, light) {
  const extent = half + radius * 1.52;
  const height = radius * 2.62;
  const w = Math.max(0.6, Math.sqrt(radius / 13));
  const spectrum = ctx.createLinearGradient(-extent, 0, extent, 0);
  spectrum.addColorStop(0, light ? "#b75016" : "#ff8639");
  spectrum.addColorStop(0.30, light ? "#bb610b" : "#ffc76d");
  spectrum.addColorStop(0.5, light ? "#a74b88" : "#fff4de");
  spectrum.addColorStop(0.7, light ? "#8938c8" : "#eca0ff");
  spectrum.addColorStop(1, light ? "#5340ba" : "#8471ff");
  ctx.lineCap = "round";
  for (const scale of [1, 0.91]) {
    const a = extent * scale, b = height * scale;
    ctx.beginPath();
    ctx.moveTo(0, 0);
    for (const s of [1, -1]) {
      ctx.bezierCurveTo(s * a * 0.46, s * b * 0.6, s * a, s * b * 0.82, s * a, 0);
      ctx.bezierCurveTo(s * a, -s * b * 0.82, s * a * 0.46, -s * b * 0.6, 0, 0);
    }
    if (scale === 1) {
      if (!light) ribbon(ctx, spectrum, 6 * w, 0.08 * alpha);
      ribbon(ctx, spectrum, 1.05 * w, 0.29 * alpha);
      ctx.setLineDash([6 * w, 56 * w]);
      ctx.lineDashOffset = -t * 17 * w;
      ribbon(ctx, spectrum, 1.45 * w, 0.46 * alpha);
      ctx.setLineDash([]);
    } else {
      ribbon(ctx, spectrum, 0.7 * w, 0.23 * alpha);
    }
  }
  const span = Math.max(half - radius * 0.82, radius * 0.38);
  for (const sign of [-1, 1]) {
    const amp = sign * radius * (0.47 + 0.07 * Math.sin(t * 2.4));
    const g = ctx.createLinearGradient(-span, 0, span, 0);
    g.addColorStop(0, light ? "#b45309" : sign > 0 ? "#ffbb4c" : "#ffd58f");
    g.addColorStop(0.5, light ? "#9549af" : sign > 0 ? "#fff3b4" : "#ffedff");
    g.addColorStop(1, light ? "#7e22ce" : sign > 0 ? "#ff91d7" : "#be89ff");
    ctx.beginPath();
    ctx.moveTo(-span, -amp * 0.48);
    ctx.bezierCurveTo(-span * 0.38, -amp, span * 0.38, amp, span, amp * 0.48);
    if (!light) ribbon(ctx, g, w * 4.8, 0.18 * alpha);
    ribbon(ctx, g, w * 1.14, 0.84 * alpha);
    ctx.setLineDash([2.8 * w, 12 * w]);
    ctx.lineDashOffset = sign * t * w * 10;
    ribbon(ctx, light ? g : "#fff7eb", w * 1.8, 0.82 * alpha);
    ctx.setLineDash([]);
  }
  if (light) return;
  const r = radius * (0.58 + 0.08 * Math.cos(t * 2.4));
  const flare = ctx.createRadialGradient(0, 0, 0, 0, 0, r);
  flare.addColorStop(0, "#fff6e6d9");
  flare.addColorStop(0.36, "#f7c6f555");
  flare.addColorStop(1, "#b17aff00");
  ctx.globalAlpha = alpha;
  ctx.fillStyle = flare;
  ctx.fillRect(-r, -r, 2 * r, 2 * r);
}

// The discs and plasma share the graph's small, transparent core layer.
// A detached WebGL surface runs just the original lensing shader. The
// full-size context stays asleep, including when the discs eclipse.
export class BinaryOrbit {
  frame = null;
  raf = null;
  last = null;

  init(view, createProgram) {
    const layer = view.graph._coreLayer;
    if (layer?.ctx && view.canvas.ownerDocument) {
      const tile = view.canvas.ownerDocument.createElement("canvas");
      try {
        const gl = tile.getContext("webgl2", {
          alpha: true, premultipliedAlpha: true, antialias: false, depth: false, stencil: false,
        });
        if (gl && !gl.isContextLost?.()) {
          this.tile = tile;
          this._initProgram(gl, createProgram);
          // Browsers can evict an independent context under GPU pressure.
          // Fall back to the main surface without interrupting the camera.
          tile.addEventListener("webglcontextlost", () => {
            if (this.tile !== tile) return;
            this.destroy();
            if (!view.gl || view._destroyed || view._contextLost || view.gl.isContextLost?.()) return;
            this._initProgram(view.gl, createProgram);
            view.wakeAmbient(0);
          }, { once: true });
          return;
        }
      } catch {
        this.destroy();
      }
    }
    this._initProgram(view.gl, createProgram);
  }

  _initProgram(gl, createProgram) {
    this.gl = gl;
    this.program = createProgram(gl);
    this.vao = gl.createVertexArray();
    this.buffer = gl.createBuffer();
    const corners = [-1, -1, 1, -1, 1, 1, -1, -1, 1, 1, -1, 1];
    gl.bindVertexArray(this.vao);
    gl.bindBuffer(gl.ARRAY_BUFFER, this.buffer);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(corners), gl.STATIC_DRAW);
    const loc = this.program.attribs.aCorner;
    gl.enableVertexAttribArray(loc);
    gl.vertexAttribPointer(loc, 2, gl.FLOAT, false, 0, 0);
    gl.bindVertexArray(null);
  }

  draw(view, pose, frame) {
    const { gold, violet, axis = -0.24, front } = pose;
    const holes = [gold, violet].filter(p => p?.visible);
    if (!holes.length) {
      this.clear();
      return 0;
    }
    const { gl, tile, program } = this;
    const layer = view.graph._coreLayer;
    const center = { x: holes[0].sx, y: holes[0].sy };
    let half = 0;
    if (holes.length === 2) {
      center.x = (gold.sx + violet.sx) / 2;
      center.y = (gold.sy + violet.sy) / 2;
      half = Math.hypot(gold.sx - violet.sx, gold.sy - violet.sy) * 0.5;
    }
    this.frame = frame;
    frame.view = view;
    frame.layer = layer;
    frame.center = center;
    let left = 0, top = 0, width = view.width, height = view.height;
    if (tile) {
      // Cover one orbital radius plus the disc, including its outer glow.
      const extent = Math.max(frame.capPx * (1 + ORBIT_TO_DISK), half + Math.max(...holes.map(h => h.radiusPx)) * 3.25);
      layer.begin(center, width, height, view.dpr, extent);
      ({ left, top, width, height } = layer);
      if (tile.width !== layer.canvas.width || tile.height !== layer.canvas.height) {
        tile.width = layer.canvas.width;
        tile.height = layer.canvas.height;
      }
      gl.viewport(0, 0, tile.width, tile.height);
      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT);
      gl.enable(gl.BLEND);
      gl.blendFuncSeparate(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA, gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
    } else {
      gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
    }

    const u = program.uniforms;
    gl.useProgram(program.program);
    gl.uniform1f(u.uPairAngle, axis);
    gl.uniform1f(u.uTime, view._clockSec);
    gl.uniform1f(u.uCamPitch, view.camera.pitch);
    gl.uniform1f(u.uIsLight, view._theme === "light" ? 1 : 0);
    gl.uniform1f(u.uReducedMotion, view.graph.reducedMotion ? 1 : 0);
    gl.uniform1f(u.uAlpha, view._coreAlpha);
    gl.bindVertexArray(this.vao);
    // Both the pointer and the shader use the same projected radius. The
    // front horizon occludes the rear disc even when their centers coincide.
    if (holes[0] === front) holes.reverse();
    for (const hole of holes) {
      const r = hole.radiusPx * 3.25;
      gl.uniform3f(u.uCenter, (hole.sx - left) * 2 / width - 1, 1 - (hole.sy - top) * 2 / height, hole === gold ? 0 : 1);
      gl.uniform2f(u.uRadius, r * 2 / width, r * 2 / height);
      gl.drawArrays(gl.TRIANGLES, 0, 6);
    }
    gl.bindVertexArray(null);
    if (tile) layer.ctx.drawImage(tile, left, top, width, height);
    if (layer?.ctx && view.graph.externalRendererActive) {
      const radius = (gold?.radiusPx + violet?.radiusPx) * 0.5;
      if (holes.length === 2 && radius >= 2 && half > radius && half <= 2.6 * radius) {
        const ctx = tile ? layer.ctx : layer.begin(center, width, height, view.dpr, half + radius * 2.1);
        // Fade the transfer light, never the orbit clock, at conjunction.
        const t = Math.min(1, (half / radius - 1) / 0.30);
        ctx.save();
        ctx.translate(center.x, center.y);
        ctx.rotate(Math.atan2(violet.sy - gold.sy, violet.sx - gold.sx));
        const size = half + radius * 3;
        ctx.beginPath();
        ctx.rect(-size, -size, size * 2, size * 2);
        ctx.moveTo(-half + gold.radiusPx, 0);
        ctx.arc(-half, 0, gold.radiusPx, 0, Math.PI * 2);
        ctx.moveTo(half + violet.radiusPx, 0);
        ctx.arc(half, 0, violet.radiusPx, 0, Math.PI * 2);
        ctx.clip("evenodd");
        paintWeave(ctx, half, radius, view._clockSec, view._coreAlpha * t * t * (3 - 2 * t), view._theme === "light");
        ctx.restore();
      } else if (!tile) layer.hide();
    }
    return holes.length;
  }

  _canAnimate() {
    const view = this.frame?.view;
    return view?._idleSleeping && view._active && !view._docHidden && !view._suspended &&
      !view._contextLost && !view.graph.reducedMotion && !view.graph.physicsPaused &&
      view.graph.externalRendererActive && typeof requestAnimationFrame === "function";
  }

  schedule(now) {
    if (this.raf !== null || !this._canAnimate()) return;
    this.last = now;
    this.raf = requestAnimationFrame(this.idle);
  }

  idle = now => {
    this.raf = null;
    if (!this._canAnimate()) return;
    const { view } = this.frame;
    const elapsed = now - this.last;
    if (elapsed >= 1000 / 30 - 1) {
      const dt = Math.min(0.08, elapsed / 1000);
      view._clockSec += dt;
      view._effectSec += dt;
      this.last = now;
      if (this.tile) view._renderOrbit(this.frame);
      else view._renderFrame();
    }
    this.schedule(this.last);
  };

  stop() {
    if (this.raf !== null) cancelAnimationFrame(this.raf);
    this.raf = null;
    this.last = null;
  }

  clear() {
    this.stop();
    this.frame?.layer?.hide();
    this.frame = null;
  }

  destroy() {
    this.clear();
    if (this.gl && !this.gl.isContextLost?.()) {
      if (this.program) this.gl.deleteProgram(this.program.program);
      if (this.buffer) this.gl.deleteBuffer(this.buffer);
      if (this.vao) this.gl.deleteVertexArray(this.vao);
      if (this.tile) this.gl.getExtension?.("WEBGL_lose_context")?.loseContext();
    }
    this.gl = this.tile = this.program = this.buffer = this.vao = null;
  }
}
