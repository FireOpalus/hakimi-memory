// Fix the orbital plane in galaxy coordinates. Looking down the orbital
// radius now puts one horizon in front of the other, even at close zoom.
export function binaryOffset(basis, phase, z, focalPx, maxRadiusPx) {
  const { forward, eye } = basis;
  const depth = (z - eye[2]) * forward[2] - eye[0] * forward[0] - eye[1] * forward[1];
  // Match the same near-camera cap as the two WebGL disk billboards.
  const radius = Math.min(5.72, Math.max(0, depth) * maxRadiusPx / focalPx * (5.72 / 12.4));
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

// The graph already owns a small transparent canvas between WebGL and the
// labels. Reuse it while 2D is suspended. Only this surface stays animated
// at rest, without re-projecting the graph or touching the GL buffers.
export class BinaryWeave {
  frame = null;
  raf = null;
  seconds = 0;
  last = null;

  update(view, gold, violet, alpha) {
    const layer = view.graph._coreLayer;
    if (!layer?.ctx || !view.graph.externalRendererActive || !gold?.visible || !violet?.visible) {
      this.clear();
      return;
    }
    const dx = violet.sx - gold.sx, dy = violet.sy - gold.sy;
    const half = Math.hypot(dx, dy) * 0.5;
    const radius = (gold.radiusPx + violet.radiusPx) * 0.5;
    if (radius < 2 || half <= radius || half > 2.6 * radius) {
      this.clear();
      return;
    }
    // Transfer the light to the two discs as the central gap closes.
    const t = Math.min(1, (half / radius - 1) / 0.30);
    this.frame = { view, layer, gold, violet, alpha: alpha * t * t * (3 - 2 * t), radius, half, angle: Math.atan2(dy, dx),
      center: { x: (gold.sx + violet.sx) / 2, y: (gold.sy + violet.sy) / 2 } };
    this.paint(performance.now());
  }

  paint(now) {
    const { view, layer, gold, violet, alpha, radius, half, angle, center } = this.frame;
    if (!view.graph.physicsPaused && !view.graph.reducedMotion && this.last !== null) {
      this.seconds += Math.min(0.1, Math.max(0, now - this.last) / 1000);
    }
    this.last = now;
    const ctx = layer.begin(center, view.width, view.height, view.dpr, half + radius * 2.1);
    ctx.save();
    ctx.translate(center.x, center.y);
    ctx.rotate(angle);
    // Clip the central shadows so plasma never paints across a black disk.
    const size = half + radius * 3;
    ctx.beginPath();
    ctx.rect(-size, -size, size * 2, size * 2);
    ctx.moveTo(-half + gold.radiusPx, 0);
    ctx.arc(-half, 0, gold.radiusPx, 0, 2 * Math.PI);
    ctx.moveTo(half + violet.radiusPx, 0);
    ctx.arc(half, 0, violet.radiusPx, 0, 2 * Math.PI);
    ctx.clip("evenodd");
    paintWeave(ctx, half, radius, this.seconds, alpha, view._theme === "light");
    ctx.restore();
  }

  idle = (now) => {
    this.raf = null;
    const view = this.frame?.view;
    if (!view?._idleSleeping || !view._active || view._docHidden || view._suspended ||
        view._contextLost || view.graph.reducedMotion || view.graph.physicsPaused ||
        !view.graph.externalRendererActive || !this.frame.layer.visible) return;
    if (now - this.last >= 1000 / 30 - 1) this.paint(now);
    this.raf = requestAnimationFrame(this.idle);
  };

  stop() {
    if (this.raf !== null) cancelAnimationFrame(this.raf);
    this.raf = null;
    this.last = null;
  }

  clear() {
    this.stop();
    this.frame?.layer.hide();
    this.frame = null;
  }
}
