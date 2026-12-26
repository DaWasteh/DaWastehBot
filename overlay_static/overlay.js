"use strict";

(() => {
  const VIRTUAL_W = 1000;
  const VIRTUAL_H = 562;
  const PALETTE = ["#38bdf8", "#f472b6", "#facc15", "#34d399", "#a78bfa"];
  const canvas = document.getElementById("overlay-canvas");
  const captionLayer = document.getElementById("caption-layer");
  const raidLayer = document.getElementById("raid-layer");
  const ctx = canvas.getContext("2d");

  const drawings = [];
  const clickEffects = [];
  let audioCtx = null;

  const SYNTH_PATTERNS = {
    raid_fanfare: [
      [523.25, 0.0, 0.14, "triangle", 0.16],
      [659.25, 0.13, 0.14, "triangle", 0.16],
      [783.99, 0.26, 0.16, "triangle", 0.18],
      [1046.5, 0.42, 0.42, "triangle", 0.2],
    ],
    chime: [
      [880.0, 0.0, 0.22, "sine", 0.14],
      [1318.5, 0.12, 0.3, "sine", 0.12],
    ],
    pop: [[420.0, 0.0, 0.09, "sine", 0.16]],
    coin: [
      [987.77, 0.0, 0.09, "square", 0.09],
      [1318.51, 0.09, 0.26, "square", 0.09],
    ],
    boing: [
      [220.0, 0.0, 0.12, "sine", 0.16],
      [340.0, 0.08, 0.22, "sine", 0.14],
    ],
    magic: [
      [659.25, 0.0, 0.12, "sine", 0.11],
      [880.0, 0.08, 0.14, "sine", 0.11],
      [1174.66, 0.16, 0.2, "sine", 0.12],
      [1567.98, 0.24, 0.28, "sine", 0.1],
    ],
    laser: [
      [1100.0, 0.0, 0.08, "sawtooth", 0.09],
      [480.0, 0.06, 0.14, "sawtooth", 0.08],
    ],
  };

  function resizeCanvas() {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.floor(window.innerWidth * dpr);
    canvas.height = Math.floor(window.innerHeight * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  function mapX(vx) {
    return (vx / VIRTUAL_W) * window.innerWidth;
  }

  function mapY(vy) {
    return (vy / VIRTUAL_H) * window.innerHeight;
  }

  function mapScale(val) {
    return (val / VIRTUAL_W) * window.innerWidth;
  }

  function resumeAudioIfSuspended(ac) {
    if (ac && ac.state === "suspended") {
      ac.resume().catch(() => {});
    }
    return ac;
  }

  function ensureAudioContext() {
    if (!audioCtx && window.AudioContext) {
      audioCtx = new window.AudioContext();
    }
    return resumeAudioIfSuspended(audioCtx);
  }

  function playTone(ac, note) {
    const osc = ac.createOscillator();
    const gain = ac.createGain();
    const start = ac.currentTime + note[1];
    osc.type = note[3];
    osc.frequency.setValueAtTime(note[0], start);
    gain.gain.setValueAtTime(note[4], start);
    gain.gain.exponentialRampToValueAtTime(0.001, start + note[2]);
    osc.connect(gain);
    gain.connect(ac.destination);
    osc.start(start);
    osc.stop(start + note[2]);
  }

  function playSynth(name) {
    const notes = SYNTH_PATTERNS[name];
    const ac = ensureAudioContext();
    if (!ac || !notes) {
      return;
    }
    notes.forEach((note) => playTone(ac, note));
  }

  function playFileSound(filename) {
    const audio = new Audio(`/sounds/${encodeURIComponent(filename)}`);
    audio.volume = 0.7;
    audio.play().catch(() => {});
  }

  function playSound(soundSpec) {
    if (typeof soundSpec !== "string") {
      return;
    }
    if (soundSpec.startsWith("synth:")) {
      playSynth(soundSpec.slice(6));
    } else if (soundSpec.startsWith("file:")) {
      playFileSound(soundSpec.slice(5));
    }
  }

  function createCaptionBadge(text, durationMs) {
    if (!text) {
      return;
    }
    const el = document.createElement("div");
    el.className = "draw-badge";
    el.textContent = text;
    captionLayer.appendChild(el);
    window.setTimeout(() => el.classList.add("fading"), Math.max(800, durationMs - 700));
    window.setTimeout(() => el.remove(), durationMs + 100);
  }

  function buildRaidText(payload) {
    const viewers = Number(payload.viewers || 0);
    const suffix = payload.game ? ` • zuletzt in ${payload.game}` : "";
    return `Willkommen an alle ${viewers} Raider!${suffix}`;
  }

  function showRaidBanner(payload) {
    const el = document.createElement("div");
    el.className = "raid-banner";
    const title = document.createElement("div");
    title.className = "raid-title";
    title.textContent = `RAID ALERT: ${payload.raider || "Unbekannt"}`;
    const sub = document.createElement("div");
    sub.className = "raid-sub";
    sub.textContent = buildRaidText(payload);
    el.appendChild(title);
    el.appendChild(sub);
    raidLayer.appendChild(el);

    const holdMs = Math.max(4000, Number(payload.duration_ms || 9000));
    window.setTimeout(() => el.classList.add("fading"), holdMs - 800);
    window.setTimeout(() => el.remove(), holdMs);
  }

  function applyShapeStyle(shape) {
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    ctx.strokeStyle = shape.stroke || "#38bdf8";
    ctx.fillStyle = shape.fill || "transparent";
    ctx.lineWidth = Math.max(1.5, mapScale(shape.width || 4));
  }

  function finishFillAndStroke(shape, readyToFill) {
    if (shape.fill && readyToFill) {
      ctx.fill();
    }
    if (shape.stroke) {
      ctx.stroke();
    }
  }

  function renderCircle(shape, progress) {
    const cx = mapX(shape.cx);
    const cy = mapY(shape.cy);
    const r = mapScale(shape.r);
    const endAngle = Math.PI * 2 * progress;
    ctx.beginPath();
    ctx.arc(cx, cy, r, 0, endAngle);
    finishFillAndStroke(shape, progress >= 0.98);
    return [cx + Math.cos(endAngle) * r, cy + Math.sin(endAngle) * r];
  }

  function renderEllipse(shape, progress) {
    const cx = mapX(shape.cx);
    const cy = mapY(shape.cy);
    const rx = mapScale(shape.rx);
    const ry = mapScale(shape.ry);
    const endAngle = Math.PI * 2 * progress;
    ctx.beginPath();
    ctx.ellipse(cx, cy, rx, ry, 0, 0, endAngle);
    finishFillAndStroke(shape, progress >= 0.98);
    return [cx + Math.cos(endAngle) * rx, cy + Math.sin(endAngle) * ry];
  }

  function renderRect(shape, progress) {
    const x = mapX(shape.x);
    const y = mapY(shape.y);
    const w = mapScale(shape.w);
    const h = mapScale(shape.h);
    const r = Math.min(mapScale(shape.radius || 0), w / 2, h / 2);
    ctx.beginPath();
    ctx.roundRect(x, y, w * progress, h, r);
    finishFillAndStroke(shape, progress >= 0.95);
    return [x + w * progress, y + h / 2];
  }

  function renderLine(shape, progress) {
    const x1 = mapX(shape.x1);
    const y1 = mapY(shape.y1);
    const x2 = x1 + (mapX(shape.x2) - x1) * progress;
    const y2 = y1 + (mapY(shape.y2) - y1) * progress;
    ctx.beginPath();
    ctx.moveTo(x1, y1);
    ctx.lineTo(x2, y2);
    ctx.stroke();
    return [x2, y2];
  }

  function tracePolySegments(pts, fullCount) {
    ctx.beginPath();
    ctx.moveTo(mapX(pts[0][0]), mapY(pts[0][1]));
    let tip = [mapX(pts[0][0]), mapY(pts[0][1])];
    const limit = Math.min(fullCount, pts.length - 1);
    for (let i = 1; i <= limit; i += 1) {
      tip = [mapX(pts[i][0]), mapY(pts[i][1])];
      ctx.lineTo(tip[0], tip[1]);
    }
    return tip;
  }

  function tracePolyFraction(pts, fullCount, frac, fallbackTip) {
    if (fullCount + 1 >= pts.length || frac <= 0) {
      return fallbackTip;
    }
    const a = pts[fullCount];
    const b = pts[fullCount + 1];
    const tip = [mapX(a[0] + (b[0] - a[0]) * frac), mapY(a[1] + (b[1] - a[1]) * frac)];
    ctx.lineTo(tip[0], tip[1]);
    return tip;
  }

  function finalizePoly(shape, progress) {
    const closed = shape.type === "polygon" && progress >= 0.98;
    if (closed) {
      ctx.closePath();
    }
    finishFillAndStroke(shape, closed);
  }

  function renderPoly(shape, progress) {
    const pts = shape.points || [];
    if (pts.length < 2) {
      return null;
    }
    const maxSeg = (pts.length - 1) * progress;
    const fullCount = Math.floor(maxSeg);
    const tip = tracePolyFraction(
      pts,
      fullCount,
      maxSeg - fullCount,
      tracePolySegments(pts, fullCount)
    );
    finalizePoly(shape, progress);
    return tip;
  }

  function renderArc(shape, progress) {
    const cx = mapX(shape.cx);
    const cy = mapY(shape.cy);
    const r = mapScale(shape.r);
    const start = (shape.start_angle * Math.PI) / 180;
    const deg = shape.start_angle + (shape.end_angle - shape.start_angle) * progress;
    const end = (deg * Math.PI) / 180;
    ctx.beginPath();
    ctx.arc(cx, cy, r, start, end);
    ctx.stroke();
    return [cx + Math.cos(end) * r, cy + Math.sin(end) * r];
  }

  function renderBezier(shape, progress) {
    const x1 = mapX(shape.x1);
    const y1 = mapY(shape.y1);
    const cx = mapX(shape.cx);
    const cy = mapY(shape.cy);
    const x2 = mapX(shape.x2);
    const y2 = mapY(shape.y2);
    const steps = Math.max(4, Math.floor(24 * progress));
    ctx.beginPath();
    ctx.moveTo(x1, y1);
    let tip = [x1, y1];
    for (let i = 1; i <= steps; i += 1) {
      const t = i / 24;
      const u = 1 - t;
      tip = [
        u * u * x1 + 2 * u * t * cx + t * t * x2,
        u * u * y1 + 2 * u * t * cy + t * t * y2,
      ];
      ctx.lineTo(tip[0], tip[1]);
    }
    ctx.stroke();
    return tip;
  }

  function renderText(shape, progress) {
    const x = mapX(shape.x);
    const y = mapY(shape.y);
    const size = Math.max(14, mapScale(shape.size || 24));
    ctx.font = `700 ${size}px "Segoe UI", system-ui, sans-serif`;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    const text = String(shape.text || "");
    const visible = text.slice(0, Math.max(1, Math.ceil(text.length * progress)));
    ctx.strokeStyle = "rgba(15, 23, 42, 0.85)";
    ctx.lineWidth = Math.max(3, size * 0.14);
    ctx.strokeText(visible, x, y);
    ctx.fillStyle = shape.color || "#f8fafc";
    ctx.fillText(visible, x, y);
    return [x, y];
  }

  const SHAPE_RENDERERS = {
    circle: renderCircle,
    ellipse: renderEllipse,
    rect: renderRect,
    line: renderLine,
    polyline: renderPoly,
    polygon: renderPoly,
    arc: renderArc,
    bezier: renderBezier,
    text: renderText,
  };

  function drawShape(shape, progress) {
    const renderer = SHAPE_RENDERERS[shape.type];
    if (!renderer) {
      return null;
    }
    applyShapeStyle(shape);
    return renderer(shape, progress);
  }

  function renderBrushCursor(tip) {
    if (!tip) {
      return;
    }
    ctx.save();
    ctx.beginPath();
    ctx.arc(tip[0], tip[1], 7, 0, Math.PI * 2);
    ctx.fillStyle = "#fde047";
    ctx.shadowColor = "#38bdf8";
    ctx.shadowBlur = 16;
    ctx.fill();
    ctx.restore();
  }

  function drawShapesUpToAge(shapes, age, perShapeMs) {
    let activeTip = null;
    for (let i = 0; i < shapes.length; i += 1) {
      const startMs = i * perShapeMs;
      if (age < startMs) {
        break;
      }
      const p = Math.min(1, (age - startMs) / perShapeMs);
      const tip = drawShape(shapes[i], p);
      if (p < 1) {
        activeTip = tip;
      }
    }
    return activeTip;
  }

  function renderDrawingItem(item, now) {
    const age = now - item.createdAt;
    if (age >= item.totalMs) {
      return false;
    }
    const fadeStart = item.totalMs - 1400;
    const alpha = age > fadeStart ? Math.max(0, (item.totalMs - age) / 1400) : 1;
    const perShapeMs = Math.max(120, Math.min(340, 2600 / Math.max(1, item.shapes.length)));

    ctx.save();
    ctx.globalAlpha = alpha;
    ctx.shadowColor = "rgba(15, 23, 42, 0.55)";
    ctx.shadowBlur = 8;
    renderBrushCursor(drawShapesUpToAge(item.shapes, age, perShapeMs));
    ctx.restore();
    return true;
  }

  function renderPawClick(fx, x, y, progress) {
    const r = 13 + progress * 6;
    ctx.fillStyle = fx.color;
    ctx.beginPath();
    ctx.ellipse(x, y + 6, r * 0.95, r * 0.72, 0, 0, Math.PI * 2);
    ctx.fill();
    const toes = [
      [-r * 0.85, -r * 0.45],
      [-r * 0.3, -r * 0.9],
      [r * 0.3, -r * 0.9],
      [r * 0.85, -r * 0.45],
    ];
    toes.forEach(([dx, dy]) => {
      ctx.beginPath();
      ctx.arc(x + dx, y + dy, r * 0.34, 0, Math.PI * 2);
      ctx.fill();
    });
  }

  function renderSparkleClick(fx, x, y, progress) {
    const spread = 12 + progress * 44;
    ctx.strokeStyle = fx.color;
    ctx.lineWidth = 3;
    for (let i = 0; i < 8; i += 1) {
      const angle = (Math.PI * 2 * i) / 8 + progress * 0.5;
      ctx.beginPath();
      ctx.moveTo(x + Math.cos(angle) * (spread * 0.35), y + Math.sin(angle) * (spread * 0.35));
      ctx.lineTo(x + Math.cos(angle) * spread, y + Math.sin(angle) * spread);
      ctx.stroke();
    }
  }

  function renderSplatClick(fx, x, y, progress) {
    ctx.fillStyle = fx.color;
    ctx.beginPath();
    ctx.arc(x, y, 16 + progress * 8, 0, Math.PI * 2);
    ctx.fill();
    fx.drops.forEach((drop) => {
      ctx.beginPath();
      ctx.arc(x + drop[0] * (0.4 + progress), y + drop[1] * (0.4 + progress), drop[2], 0, Math.PI * 2);
      ctx.fill();
    });
  }

  function renderRippleClick(fx, x, y, progress) {
    ctx.strokeStyle = fx.color;
    ctx.lineWidth = 3.5;
    ctx.beginPath();
    ctx.arc(x, y, 10 + progress * 48, 0, Math.PI * 2);
    ctx.stroke();
  }

  const CLICK_RENDERERS = {
    paw: renderPawClick,
    sparkle: renderSparkleClick,
    splat: renderSplatClick,
    ripple: renderRippleClick,
  };

  function renderClickUserLabel(user, x, y, progress) {
    if (!user) {
      return;
    }
    ctx.font = '700 14px "Segoe UI", system-ui, sans-serif';
    ctx.textAlign = "center";
    ctx.fillStyle = "#ffffff";
    ctx.shadowColor = "rgba(0,0,0,0.9)";
    ctx.shadowBlur = 6;
    ctx.fillText(user, x, y - 24 - progress * 14);
  }

  function renderClickEffect(fx, now) {
    const age = now - fx.createdAt;
    if (age >= fx.durationMs) {
      return false;
    }
    const progress = age / fx.durationMs;
    const x = fx.x * window.innerWidth;
    const y = fx.y * window.innerHeight;
    const renderer = CLICK_RENDERERS[fx.style] || renderRippleClick;

    ctx.save();
    ctx.globalAlpha = Math.max(0, 1 - progress);
    renderer(fx, x, y, progress);
    renderClickUserLabel(fx.user, x, y, progress);
    ctx.restore();
    return true;
  }

  function pruneAndRender(list, renderFn, now) {
    for (let i = list.length - 1; i >= 0; i -= 1) {
      if (!renderFn(list[i], now)) {
        list.splice(i, 1);
      }
    }
  }

  function frame(now) {
    ctx.clearRect(0, 0, window.innerWidth, window.innerHeight);
    pruneAndRender(drawings, renderDrawingItem, now);
    pruneAndRender(clickEffects, renderClickEffect, now);
    window.requestAnimationFrame(frame);
  }

  function makeSplatDrops() {
    const drops = [];
    for (let i = 0; i < 6; i += 1) {
      const a = (Math.PI * 2 * i) / 6 + (i % 2) * 0.25;
      drops.push([Math.cos(a) * 26, Math.sin(a) * 26, 4 + (i % 3) * 2]);
    }
    return drops;
  }

  function onDrawMessage(msg) {
    if (!Array.isArray(msg.shapes)) {
      return;
    }
    const totalMs = Math.max(4000, Number(msg.duration_s || 25) * 1000);
    createCaptionBadge(msg.caption || "", totalMs);
    drawings.push({ shapes: msg.shapes, createdAt: performance.now(), totalMs });
    playSound(msg.sound);
  }

  function clampUnit(value) {
    return Math.max(0, Math.min(1, Number(value ?? 0.5)));
  }

  function onHeatClickMessage(msg) {
    const color = PALETTE[Math.floor(Math.random() * PALETTE.length)];
    clickEffects.push({
      x: clampUnit(msg.x),
      y: clampUnit(msg.y),
      style: msg.style || "paw",
      user: msg.user || "",
      color,
      drops: makeSplatDrops(),
      createdAt: performance.now(),
      durationMs: 1800,
    });
  }

  function onRaidMessage(msg) {
    showRaidBanner(msg);
    playSound(msg.sound);
  }

  function onClearMessage() {
    drawings.length = 0;
    clickEffects.length = 0;
    captionLayer.textContent = "";
    raidLayer.textContent = "";
  }

  const MESSAGE_HANDLERS = {
    draw: onDrawMessage,
    heat_click: onHeatClickMessage,
    raid: onRaidMessage,
    sound: (msg) => playSound(msg.sound),
    clear: onClearMessage,
  };

  function handleMessage(raw) {
    let msg;
    try {
      msg = JSON.parse(raw);
    } catch {
      return;
    }
    const handler = msg && MESSAGE_HANDLERS[msg.type];
    if (handler) {
      handler(msg);
    }
  }

  function connectSocket() {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${window.location.host}/ws`);
    ws.addEventListener("message", (event) => handleMessage(event.data));
    ws.addEventListener("close", () => window.setTimeout(connectSocket, 2000));
    ws.addEventListener("error", () => ws.close());
  }

  window.addEventListener("resize", resizeCanvas);
  resizeCanvas();
  connectSocket();
  window.requestAnimationFrame(frame);
})();
