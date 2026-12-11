// The call-page orb: a glowing, wavy shape that stands in for David. It only reflects the
// call status (read from the status pill); it does not analyse audio.
const canvas = document.getElementById("orb");
const statusEl = document.getElementById("status");
const ctx = canvas.getContext("2d");
const reduced = matchMedia("(prefers-reduced-motion: reduce)");

// [ripple size, speed] per status
const MOODS = {
  idle: [0.35, 0.3], ended: [0.25, 0.2], error: [0.2, 0.15],
  connecting: [0.55, 1.1], connected: [0.7, 0.8], speaking: [1, 1.9],
};
let [amp, speed] = MOODS.idle;
let t = 0, last = 0, frame = 0;

const mood = () => MOODS[statusEl.dataset.status] || MOODS.idle;

function outline(scale, phase) {
  ctx.beginPath();
  for (let i = 0; i <= 140; i++) {
    const a = (i / 140) * Math.PI * 2;
    const r = 195 * scale * (1 + amp * (0.13 * Math.sin(3 * a + t * 1.6)
      + 0.09 * Math.sin(5 * a - t * 2.1 + phase * 3) + 0.05 * Math.sin(7 * a + t + phase * 5)));
    const x = 330 + r * Math.cos(a), y = 330 + r * Math.sin(a) * 0.94;
    if (i) ctx.lineTo(x, y); else ctx.moveTo(x, y);
  }
  ctx.closePath();
}

function paint() {
  ctx.clearRect(0, 0, 660, 660);
  const fill = ctx.createRadialGradient(300, 290, 20, 330, 330, 260);
  fill.addColorStop(0, "#1a0503");
  fill.addColorStop(0.55, "#5a1208");
  fill.addColorStop(1, "#e4531f");
  ctx.shadowColor = "#ff6a1f";
  ctx.shadowBlur = 50;
  outline(1, 1);
  ctx.fillStyle = fill;
  ctx.fill();
  ctx.shadowBlur = 0;
  ctx.setLineDash([]);
  ctx.lineWidth = 4;
  ctx.strokeStyle = "#ffb347";
  ctx.stroke();
  ctx.setLineDash([2, 7]);
  ctx.lineWidth = 2.4;
  for (let n = 1; n < 15; n++) {
    const scale = 1 - n * 0.064;
    outline(scale, scale);
    ctx.strokeStyle = `rgba(255, ${190 - n * 7}, 70, ${0.95 - n * 0.05})`;
    ctx.stroke();
  }
}

function tick(now) {
  const dt = Math.min((now - last) / 1000, 0.05);
  last = now;
  const [toAmp, toSpeed] = mood();
  amp += (toAmp - amp) * 0.06;
  speed += (toSpeed - speed) * 0.06;
  t += dt * speed;
  paint();
  frame = requestAnimationFrame(tick);
}

function run() {
  cancelAnimationFrame(frame);
  if (reduced.matches) paint();           // a still shape, no motion
  else frame = requestAnimationFrame(tick);
}

reduced.addEventListener("change", run);
paint();
run();
