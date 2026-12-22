/**
 * The two moving horizons share one small transparent surface. Its origin
 * snaps to CSS pixels, but the camera and the orbit keep subpixel precision.
 */
const TAU = Math.PI * 2;

// Display names only. Identity and search still use the original entities.
export const CORE_NAMES = Object.freeze({ boiser: "BOISER", hakimi: "Hakimi" });

export class BinaryCoreLayer {
  constructor(canvas) {
    this.canvas = canvas;
    this.ctx = canvas?.getContext?.("2d") ?? null;
    this.visible = false;
    this.left = this.top = this.width = this.height = 0;
  }

  begin(cam, width, height, dpr, radius) {
    const { canvas, ctx } = this;
    // A fixed envelope for an entire orbit avoids reallocating the backing
    // store at each angle. Round zoom/resize changes up in small increments.
    const viewW = Number.isFinite(width) && width > 0 ? Math.ceil(width) : 1;
    const viewH = Number.isFinite(height) && height > 0 ? Math.ceil(height) : 1;
    const size = Number.isFinite(radius)
      ? Math.max(1, Math.ceil((Math.max(0, radius) * 2 + 4) / 32) * 32)
      : (radius > 0 ? Infinity : 32);
    const w = Math.max(1, Math.min(viewW, size));
    const h = Math.max(1, Math.min(viewH, size));
    const camX = Number.isFinite(cam?.x) ? cam.x : 0;
    const camY = Number.isFinite(cam?.y) ? cam.y : 0;
    const left = Math.max(0, Math.min(Math.round(camX - w / 2), viewW - w));
    const top = Math.max(0, Math.min(Math.round(camY - h / 2), viewH - h));
    const scale = Number.isFinite(dpr) && dpr > 0 ? dpr : 1;
    const rawPw = Math.round(w * scale);
    const rawPh = Math.round(h * scale);
    const pw = Number.isFinite(rawPw) ? Math.max(1, rawPw) : w;
    const ph = Number.isFinite(rawPh) ? Math.max(1, rawPh) : h;
    if (canvas.width !== pw || canvas.height !== ph) {
      canvas.width = pw;
      canvas.height = ph;
    } else {
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.clearRect(0, 0, pw, ph);
    }
    if (w !== this.width || h !== this.height) {
      canvas.style.width = w + "px";
      canvas.style.height = h + "px";
      this.width = w;
      this.height = h;
    }
    if (!this.visible || left !== this.left || top !== this.top) {
      canvas.style.transform = "translate(" + left + "px, " + top + "px)";
      this.left = left;
      this.top = top;
    }
    if (!this.visible) canvas.hidden = false;
    this.visible = true;
    // Match the device-pixel grid even at fractional DPR.
    const sx = pw / w, sy = ph / h;
    ctx.setTransform(sx, 0, 0, sy, -left * sx, -top * sy);
    return ctx;
  }

  hide() {
    if (this.visible) this.canvas.hidden = true;
    this.visible = false;
  }

  destroy() {
    this.hide();
    if (this.canvas) this.canvas.width = this.canvas.height = 0;
    this.ctx = null;
    this.canvas = null;
  }
}

// One radius is the apparent radius of the black shadow. All fine structure
// is painted just once per colour and resolution, never per animation frame.
export const DISK_EXTENT = 3.25;

const AMBER = { hot: "#fffbea", bright: "#ffdb85", middle: "#ff9c42", cool: "#ec5725", mist: "#91533f" };
const VIOLET = { hot: "#fff7ff", bright: "#efc8ff", middle: "#c281ff", cool: "#7553ff", mist: "#6864db" };

function gradient(ctx, x, y, radius, colors) {
  const g = ctx.createRadialGradient(x, y, 0, x, y, radius);
  for (const [at, color] of colors) g.addColorStop(at, color);
  ctx.fillStyle = g;
  ctx.fillRect(x - radius, y - radius, 2 * radius, 2 * radius);
}

function stroke(ctx, color, width, alpha) {
  ctx.lineWidth = width;
  ctx.strokeStyle = color;
  ctx.globalAlpha = alpha;
  ctx.stroke();
}

// Upper and lower lensed views of the far side of the accretion disc.
// The arcs flatten as they rejoin the near edge on either side of the shadow.
function lensedArc(c, height, side) {
  const y = side * height;
  c.beginPath();
  c.moveTo(-2.42, 0.015);
  c.bezierCurveTo(-1.05, 0.025, -1.3, y, -0.04, y);
  c.bezierCurveTo(1.18, y, 1.09, 0.045, 2.46, 0.015);
}

// The paper theme uses fine engraved contours in place of a light bloom.
export function drawEngravedLensing(ctx, color, alpha) {
  ctx.save();
  ctx.lineCap = "round";
  for (const side of [-1, 1]) {
    const height = side < 0 ? 1.35 : 1.26;
    lensedArc(ctx, height, side);
    stroke(ctx, color, 0.044, alpha * 0.75);
    lensedArc(ctx, height + 0.1, side);
    stroke(ctx, color, 0.022, alpha * 0.4);
  }
  ctx.restore();
}

function band(c, outer, height) {
  c.beginPath();
  c.moveTo(-outer, 0);
  c.bezierCurveTo(-outer * 0.72, height * 0.4, -0.9, height, 0, height);
  c.bezierCurveTo(0.9, height, outer * 0.76, height * 0.48, outer, 0);
}

export function paintDiskTexture(ctx, size, gold) {
  const ink = gold ? AMBER : VIOLET;
  const u = size / (2 * DISK_EXTENT);
  ctx.save();
  const baseAlpha = Number.isFinite(ctx.globalAlpha) ? ctx.globalAlpha : 1;
  const paintStroke = (color, width, alpha) => stroke(ctx, color, width, alpha * baseAlpha);
  ctx.translate(size / 2, size / 2);
  ctx.scale(gold ? u : -u, u);
  ctx.lineCap = "round";
  ctx.globalAlpha = baseAlpha;
  gradient(ctx, 0, 0, DISK_EXTENT, [
    [0, ink.middle + "8c"], [0.32, ink.middle + "78"], [0.44, ink.cool + "40"],
    [0.72, ink.mist + "15"], [1, ink.mist + "00"],
  ]);
  // The approaching limb is hotter and brighter than the receding one.
  const spectral = ctx.createLinearGradient(-2.55, 0, 2.55, 0);
  for (const [stop, color] of [
    [0, ink.cool + "00"], [0.14, ink.cool + "86"], [0.36, ink.middle],
    [0.58, ink.bright], [0.73, ink.hot], [0.86, ink.middle], [1, ink.cool + "00"],
  ]) spectral.addColorStop(stop, color);

  for (const side of [-1, 1]) {
    const height = side < 0 ? 1.23 : 1.1;
    lensedArc(ctx, height, side);
    paintStroke(spectral, 0.55, 0.1);
    paintStroke(spectral, 0.31, 0.17);
    paintStroke(spectral, 0.16, 0.32);
    paintStroke(spectral, 0.078, 0.68);
    for (let i = 0; i < 24; i++) {
      lensedArc(ctx, height * (0.91 + i * 0.01), side);
      paintStroke(spectral, i === 8 ? 0.028 : 0.008, i === 8 ? 1 : 0.16 + 0.32 * Math.sin(i * 8) ** 2);
    }
  }
  ctx.globalAlpha = baseAlpha;
  gradient(ctx, 0, 0, 1.28, [
    [0, "#000003"], [0.73, "#000003"], [0.78, "#02030c"], [0.79, ink.bright],
    [0.81, ink.middle + "99"], [1, ink.cool + "00"],
  ]);
  ctx.beginPath();
  ctx.arc(0, 0, 1.015, 0, TAU);
  paintStroke(spectral, 0.055, 0.92);
  ctx.beginPath();
  ctx.arc(0, 0, 1.012, -1.36, 0.89);
  paintStroke(ink.hot, 0.036, 0.98);

  // Perspective-compressed near side. Layered, nonuniform filaments give the
  // band depth even when its width projects to just two or three pixels.
  band(ctx, 2.48, 0.26);
  paintStroke(spectral, 0.66, 0.1);
  paintStroke(spectral, 0.42, 0.17);
  paintStroke(spectral, 0.27, 0.25);
  for (let i = 0; i < 53; i++) {
    const p = (i - 26) / 26;
    const heat = Math.exp(-4.8 * p * p);
    band(ctx, 2.05 + 0.45 * Math.sin(i * 7.23), 0.26 + p * 0.21);
    paintStroke(spectral, 0.008 + 0.018 * heat, (0.09 + heat * 0.84) * (0.74 + 0.26 * Math.cos(i * 9.1)));
  }
  band(ctx, 2.5, 0.246);
  paintStroke(spectral, 0.072, 0.95);
  band(ctx, 1.78, 0.246);
  paintStroke(ink.hot, 0.027, 0.98);
  ctx.globalAlpha = baseAlpha;
  gradient(ctx, 1.12, 0.158, 0.67, [
    [0, ink.hot], [0.085, ink.bright + "e8"], [0.3, ink.middle + "6a"], [1, ink.cool + "00"],
  ]);
  ctx.restore();
}

// Project hot patches around the disk. The rear arc is seen over the shadow
// and the near side crosses it. Foreshortening comes from angular motion.
export function drawDiskFlow(ctx, seconds, gold, light, alpha) {
  const phase = (gold ? 1 : -1) * seconds * TAU / (gold ? 10.5 : 13.2) + (gold ? 0 : 1.1);
  ctx.save();
  ctx.lineCap = "round";
  const color = light ? (gold ? "#b45d14" : "#7e22ce") : (gold ? AMBER.hot : VIOLET.hot);
  const rx = light ? 2.18 : 2.07;
  const ry = light ? 0.56 : 0.258;
  for (let i = 0; i < 3; i++) {
    const a = phase + i * TAU / 3;
    const front = Math.sin(a) >= 0;
    if (light && !front) continue;
    const brightness = Math.abs(Math.sin(a));
    const tailStart = gold ? a - 0.34 * brightness : a - 0.05;
    const tailEnd = gold ? a + 0.05 : a + 0.34 * brightness;
    ctx.beginPath();
    ctx.ellipse(0, 0, front ? rx : 1.45, front ? ry : 1.22, 0, tailStart, tailEnd);
    stroke(ctx, color, light ? 0.069 : 0.052, alpha * brightness * (i === 0 ? 0.95 : 0.45));
    if (i !== 0 || light) continue;
    const headStart = gold ? a - 0.05 : a - 0.03;
    const headEnd = gold ? a + 0.03 : a + 0.05;
    ctx.beginPath();
    ctx.ellipse(0, 0, front ? rx : 1.45, front ? ry : 1.22, 0, headStart, headEnd);
    stroke(ctx, color, 0.105, alpha * brightness);
  }
  ctx.restore();
}
