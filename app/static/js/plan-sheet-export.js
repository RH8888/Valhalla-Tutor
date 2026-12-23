(function () {
"use strict";
const $ = id => document.getElementById(id);
const payloadEl = $("payload");
if (!payloadEl) return;

const data = JSON.parse(payloadEl.textContent);
const isFa = data.locale !== "en";
const bodyEl = document.body;
const exportFormat = (bodyEl.dataset.exportFormat || "sheet").trim().toLowerCase();
const fontsUrl = bodyEl.dataset.fontsCss || "/static/vendor/splus-export/splus-fonts.css";
const splusUrl = bodyEl.dataset.splusLogo || "/static/vendor/splus-export/splus-logo.webp";
const bookArtUrl = bodyEl.dataset.bookArt || "/static/vendor/splus-export/splus-book-art.jpg";

let splus = splusUrl;
let bookArt = bookArtUrl;
let fontsCssText = "";

const days = Array.isArray(data.days) && data.days.length ? data.days : [];
const rawSubjects = Array.isArray(data.subjects) && data.subjects.length
  ? data.subjects
  : [{ name: isFa ? "عمومی" : "General", mins: 0, icon: "book" }];
const subjects = rawSubjects;
const tasks = days.flatMap(day => day.tasks || []);
const total = subjects.reduce((a, b) => a + (b.mins || 0), 0);
const count = tasks.filter(t => t.done).length;
const ratio = tasks.length ? count / tasks.length : 0;

const title = data.title || (isFa ? "برنامه مطالعاتی ۱۴ روزه من" : "My Study Plan");
const grade = data.grade || "";
const dateRange = data.dateRange || "";
const greg = data.greg || "";
const gregFooter = data.gregFooter || "S+";
const footnote = data.footnote || "";
const fileSlug = data.fileSlug || "SPlus-14-Day-Plan";

const esc = s => String(s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&apos;" }[c]));
const fa = n => isFa
  ? String(n).replace(/[0-9]/g, d => "۰۱۲۳۴۵۶۷۸۹"[+d]).replaceAll(".", "٫")
  : String(n);
const pct = n => isFa ? fa((100 * n).toFixed(1)) + "٪" : (100 * n).toFixed(1) + "%";
const clock = m => {
  const v = Math.max(0, Math.round(m || 0));
  return fa(Math.floor(v / 60) + ":" + String(v % 60).padStart(2, "0"));
};
const dur = m => {
  const v = Math.max(0, Math.round(m || 0));
  if (!isFa) {
    const h = Math.floor(v / 60), r = v % 60;
    if (h && r) return h + "h " + r + "m";
    if (h) return h + "h";
    return r + "m";
  }
  return v === 0 ? "۰ دقیقه" : fa(Math.floor(v / 60)) + " ساعت" + (v % 60 ? " و " + fa(v % 60) + " دقیقه" : "");
};
const tests = t => {
  if (t.tests) {
    if (isFa) return (t.solved !== null && t.solved !== undefined ? fa(t.solved) + " از " : "") + fa(t.tests) + " تست";
    return (t.solved !== null && t.solved !== undefined ? t.solved + "/" : "") + t.tests + " tests";
  }
  if (t.type === "VIDEO" && t.videos) {
    return isFa ? fa(t.videos) + " ویدیو" : t.videos + " videos";
  }
  return "";
};
const done = t => t.done ? (isFa ? "تکمیل شد" : "Completed") : (isFa ? "در انتظار" : "Pending");

const paletteTones = [
  ["#355e4c", "#dbe9df", "#edf5ef", "#42755b", "math"],
  ["#196870", "#d9ede9", "#eff8f7", "#318387", "flask"],
  ["#4f527e", "#e5e6f2", "#f3f3f9", "#67699b", "atom"],
  ["#8b541e", "#f6e8cf", "#fcf6eb", "#c18a40", "geo"],
  ["#85445d", "#f2e3e6", "#fcf4f6", "#ac607b", "stats"],
  ["#465f75", "#dfeaf1", "#f1f6fa", "#6283a2", "book"],
  ["#4e6132", "#e8ecd8", "#f4f6ec", "#6e8847", "book"],
  ["#8a4f3a", "#f3e0d8", "#fbf2ee", "#b86f54", "book"]
];

const ink = "#20382d", pine = "#254934", sub = "#4c6255", line = "#ced8cf",
  gold = "#cca354", dg = "#94681e", foil = "#f2d592", cream = "#fbf8ef", paper = "#ffffff";

const icons = {
  paper: '<path d="M5 2H14L19 7V22H5ZM14 2V7H19M9 11H15M9 15H15"/>',
  grid: '<rect x="3" y="3" width="18" height="18" rx="3"/><path d="M3 9h18M3 15h18M9 9v12M15 9v12"/>',
  list: '<path d="M3 5h12M3 12h12M3 19h12M19 5h2M19 12h2M19 19h2"/>',
  pen: '<path d="M4 20l4.5-.9L21 6.6a1.7 1.7 0 0 0 0-2.4l-1.3-1.3a1.7 1.7 0 0 0-2.4 0L4.9 15.5 4 20ZM14.5 5.8l3.7 3.7M13 21h8"/>',
  save: '<path d="M12 3v12m-5-5 5 5 5-5M4 15v4a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-4"/>',
  printer: '<path d="M6 9V3h12v6M6 17H3V9h18v8h-3M6 14h12v7H6zM17 11.5h1"/>',
  check: '<path d="m5 12 4.6 4.6L19 7.3" stroke-width="3.1"/>',
  cal: '<rect x="3.5" y="5" width="17" height="16" rx="3"/><path d="M3.5 10h17M8 3v4M16 3v4M8 14h1M12 14h1M16 14h.2M8 17h1M12 17h1"/>',
  time: '<circle cx="12" cy="12" r="9"/><path d="M12 6.6V12l3.8 2.2"/>',
  tasks: '<rect x="5" y="4" width="14" height="17" rx="3"/><rect x="9" y="2" width="6" height="4" rx="1.5" fill="white"/><path d="m8.5 13 2.5 2.5 5-5"/>',
  cap: '<path d="M1.5 9 12 4 22.5 9 12 14 1.5 9ZM6 11.5V17q6 4 12 0v-5.5M22 9v7"/>',
  chart: '<path d="M10 3a9 9 0 1 0 11 11H10Z"/><path d="M14 2.8V10h7.3A8.8 8.8 0 0 0 14 2.8Z"/>',
  math: '<path d="M3 17c3 0 3-10 6-10s3 10 6 10 3.6-10 6-10M4 3v18m-2-9h20"/>',
  flask: '<path d="M9 3v7l-5 8q-1.4 3 2 3h12q3.4 0 2-3l-5-8V3M7 3h10M7 14q2-1.4 5 0t5 0"/>',
  atom: '<ellipse cx="12" cy="12" rx="10.6" ry="4" transform="rotate(38 12 12)"/><ellipse cx="12" cy="12" rx="10.6" ry="4" transform="rotate(-38 12 12)"/><circle cx="12" cy="12" r="1"/>',
  geo: '<path d="M3 3v18h18ZM7 13v4h4ZM3 9h2M3 12h1M3 15h2"/>',
  stats: '<path d="M3 20h18M6 16v-5M12 16V4M18 16V8" stroke-width="2.5"/>',
  book: '<path d="M12 6q-4-3-10-1v14q6-2 10 1 4-3 10-1V5q-6-2-10 1Zm0 0v14"/>',
  leaf: '<path d="M4 20c3.5-6.7 7.5-8.6 12-12M6.3 17.4C-.5 3 16 6 21 2c0 7.8-1 21-14.7 15.4Z"/>',
  info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 7.5v.2"/>'
};

const colors = subjects.map((s, idx) => {
  const base = paletteTones[idx % paletteTones.length];
  const icon = s.icon && icons[s.icon] ? s.icon : base[4];
  return [base[0], base[1], base[2], base[3], icon];
});

const shape = (i, color = "currentColor", sw = 1.8) => '<g fill="none" stroke="' + color + '" stroke-width="' + sw + '" stroke-linecap="round" stroke-linejoin="round">' + (icons[i] || icons.book) + '</g>';
const svgIcon = i => '<svg viewBox="0 0 24 24" aria-hidden="true">' + shape(i) + '</svg>';
const ico = (i, x, y, s, c, sw) => '<g transform="translate(' + (x - s / 2) + ' ' + (y - s / 2) + ') scale(' + (s / 24) + ')">' + shape(i, c, sw) + '</g>';
const box = (x, y, w, h, r, fill, stroke = "none", sw = 1, attrs = "") => '<rect x="' + x + '" y="' + y + '" width="' + w + '" height="' + h + '" rx="' + r + '" fill="' + fill + '" stroke="' + stroke + '" stroke-width="' + sw + '" ' + attrs + '/>';
const rule = (x, y, X, Y, c = line, w = 1, dash = "") => '<path d="M' + x + ' ' + y + 'L' + X + ' ' + Y + '" stroke="' + c + '" stroke-width="' + w + '" ' + (dash ? 'stroke-dasharray="' + dash + '"' : '') + '/>';
const dot = (x, y, r, c) => '<circle cx="' + x + '" cy="' + y + '" r="' + r + '" fill="' + c + '"/>';
const mark = (x, y, ok, s = 16) => ok
  ? box(x - s / 2, y - s / 2, s, s, 4, "#315e40") + ico("check", x, y, s * 0.92, "white")
  : box(x - s / 2 + 1, y - s / 2 + 1, s - 2, s - 2, 3.4, "#fff", "#899f8e", 1.5);

const meter = document.createElement("canvas").getContext("2d");
function measure(str, fs, wt = 600) {
  meter.font = wt + " " + fs + "px PlanFa,PlanEn,sans-serif";
  meter.direction = isFa ? "rtl" : "ltr";
  return meter.measureText(String(str)).width;
}
function txt(x, y, str, s = 18, wt = 600, c = ink, anch = "start", dir = null, attr = "") {
  const resolvedDir = dir || (isFa ? "rtl" : "ltr");
  return '<text x="' + x + '" y="' + y + '" font-size="' + s + '" font-weight="' + wt + '" direction="' + resolvedDir + '" unicode-bidi="isolate" text-anchor="' + anch + '" fill="' + c + '" ' + attr + '>' + esc(str) + '</text>';
}
const mid = (x, y, t, s, w, c, dir, a) => txt(x, y, t, s, w, c, "middle", dir, a);
const amount = (x, y, t, s, w, c) => mid(x, y, t, s, w, c, "ltr");
function fit(str, w, s, wt = 600) {
  const l = measure(str, s, wt);
  return l > w && l > 0 ? Math.max(10, Math.floor(s * w / l * 10) / 10) : s;
}
function centerfit(x, y, t, w, s, wt, col) {
  return mid(x, y, t, fit(t, w, s, wt), wt, col);
}
function wrap(str, width, sz, wt, limit = 2) {
  const words = String(str || "").split(/\s+/).filter(Boolean);
  let out = [], ln = "";
  for (const word of words) {
    const test = ln ? ln + " " + word : word;
    if (ln && measure(test, sz, wt) > width) {
      out.push(ln);
      ln = word;
    } else {
      ln = test;
    }
  }
  if (ln) out.push(ln);
  if (out.length > limit && sz > 12.5) return wrap(str, width, sz - 0.3, wt, limit);
  if (out.length > limit) {
    const head = out.slice(0, limit - 1);
    head.push(out.slice(limit - 1).join(" "));
    return { lines: head, size: sz };
  }
  return { lines: out.length ? out : [String(str || "")], size: sz };
}

const brand = (x, y, side) => '<image href="' + esc(splus) + '" x="' + x + '" y="' + y + '" width="' + side + '" height="' + side + '" preserveAspectRatio="xMidYMid meet" role="img" aria-label="S+"><title>S+</title></image>';
const sorted = subjects.map((s, k) => ({ ...s, k })).sort((a, b) => (b.mins || 0) - (a.mins || 0));

function computeColumns() {
  const dayColW = 136;
  const totalColW = 92;
  const area = 1176 - dayColW - totalColW; // 948px
  const n = subjects.length;
  const weights = subjects.map((s, idx) => {
    const subTasks = tasks.filter(t => t.sub === idx);
    const maxLen = subTasks.reduce((m, t) => Math.max(m, String(t.title || "").length), 0);
    const hasTests = subTasks.some(t => Boolean(t.tests));
    const nameFactor = Math.min(22, String(s.name || "").length) * 0.35;
    const lenFactor = Math.min(34, maxLen) * 0.85;
    const densityFactor = Math.min(8, subTasks.length) * 0.7;
    return Math.max(10, 12 + nameFactor + lenFactor + densityFactor + (hasTests ? 6 : 0));
  });
  const minW = Math.max(76, Math.floor(area / Math.max(1, n * 1.75)));
  const wSum = weights.reduce((a, b) => a + b, 0) || 1;
  const rawWidths = weights.map(w => Math.max(minW, Math.round(area * w / wSum)));
  let diff = area - rawWidths.reduce((a, b) => a + b, 0);
  let safety = 0;
  while (diff !== 0 && safety < 2000) {
    const idx = diff > 0
      ? rawWidths.indexOf(Math.min(...rawWidths))
      : rawWidths.indexOf(Math.max(...rawWidths));
    if (diff < 0 && rawWidths[idx] <= minW) {
      // Force shave from widest anyway
      const wIdx = rawWidths.indexOf(Math.max(...rawWidths));
      rawWidths[wIdx] -= 1;
      diff += 1;
    } else {
      rawWidths[idx] += diff > 0 ? 1 : -1;
      diff += diff > 0 ? -1 : 1;
    }
    safety += 1;
  }
  const cols = [dayColW, ...rawWidths, totalColW];
  const bounds = [1218];
  for (const w of cols) bounds.push(bounds[bounds.length - 1] - w);
  return { cols, bounds };
}

const { cols, bounds } = computeColumns();

function computeRowHeights(tall) {
  const targetBody = tall ? 1452 : 1212;
  if (!days.length) return [];
  const desired = days.map(d => {
    if (!d.tasks || d.tasks.length === 0) return tall ? 59 : 47;
    const bySub = new Map();
    let hasRich = false;
    for (const t of d.tasks) {
      bySub.set(t.sub, (bySub.get(t.sub) || 0) + 1);
      if (t.desc || String(t.title || "").length > 26) hasRich = true;
    }
    const maxStack = Math.max(1, ...Array.from(bySub.values()));
    if (maxStack === 1) return (tall ? 89 : 69) + (hasRich ? (tall ? 12 : 10) : 0);
    if (maxStack === 2) return (tall ? 112 : 95) + (hasRich ? (tall ? 10 : 8) : 0);
    if (maxStack === 3) return tall ? 151 : 131;
    return (tall ? 50 : 42) * maxStack;
  });
  const sum = desired.reduce((a, b) => a + b, 0) || 1;
  const maxRow = tall ? 175 : 145;
  const minRest = tall ? 46 : 38;
  const minWork = tall ? 58 : 48;
  let scaled;
  if (sum > targetBody || days.length >= 12) {
    scaled = desired.map((h, i) => {
      const isRest = !days[i].tasks || days[i].tasks.length === 0;
      const floor = isRest ? minRest : minWork;
      return Math.max(floor, Math.round(h * targetBody / sum));
    });
    // Adjust to fit targetBody cleanly
    let diff = targetBody - scaled.reduce((a, b) => a + b, 0);
    let guard = 0;
    while (diff !== 0 && guard < 3000) {
      const i = guard % scaled.length;
      const isRest = !days[i].tasks || days[i].tasks.length === 0;
      const floor = isRest ? minRest : minWork;
      if (diff > 0) {
        scaled[i] += 1;
        diff -= 1;
      } else if (scaled[i] > floor) {
        scaled[i] -= 1;
        diff += 1;
      }
      guard += 1;
    }
  } else {
    scaled = desired.map(h => Math.min(maxRow, h));
  }
  return scaled;
}

let noteLines = [], storeOK = true;
const key = "splus-plan-" + (data.planId || "default") + "-notes-v1";
try {
  const l = JSON.parse(localStorage.getItem(key));
  if (Array.isArray(l) && l.length <= 4 && l.every(x => typeof x === "string")) noteLines = l;
} catch (e) {
  storeOK = false;
}

const diamond = (x, y, s, color) => '<path d="M' + x + ' ' + (y - s) + ' l' + s + ' ' + s + ' -' + s + ' ' + s + ' -' + s + ' -' + s + ' Z" fill="' + color + '"/>';
function ornament(x, y, w, flipped = false) {
  const dir = flipped ? -1 : 1;
  return '<g transform="translate(' + x + ' ' + y + ') scale(' + dir + ' 1)">' + rule(0, 0, w, 0, gold, 1.35) + diamond(w + 7, 0, 3.3, gold) + '<path fill="' + gold + '" d="M0 0q9-8 19 0Q8 9 0 0M9-4Q15-13 26-9Q18-2 9-4M9 4Q15 13 26 9Q18 2 9 4"/></g>';
}
function frame(h) {
  const start = 21, end = 1260 - start, b = h - start;
  let a = '';
  a += '<path fill="none" stroke="#d2b577" stroke-width="1.45" d="M44 21H1216 Q1216 44 1239 44 V' + (b - 23) + ' Q1216 ' + (b - 23) + ' 1216 ' + b + ' H44 Q44 ' + (b - 23) + ' 21 ' + (b - 23) + ' V44 Q44 44 44 21Z"/>';
  for (const [x, y, fx, fy] of [[start, start, 1, 1], [end, start, -1, 1], [start, b, 1, -1], [end, b, -1, -1]]) {
    a += '<g transform="translate(' + x + ' ' + y + ') scale(' + fx + ' ' + fy + ')"><path d="M0 78v-39Q39 39 39 0h36" stroke="' + pine + '" stroke-width="1.7" fill="none"/><path d="M0 0c7 5 15 5 15 15C5 15 5 7 0 0" fill="' + gold + '"/><path d="M24 0C28 8 20 10 20 18C30 14 31 6 24 0M0 24C8 28 10 20 18 20C14 30 6 31 0 24" fill="' + pine + '"/></g>';
  }
  return a;
}

function drawHeader(tall) {
  const y = tall ? 231 : 177, h = tall ? 104 : 75, cy = tall ? 128 : 99;
  const side = tall ? 203 : 157, bookW = tall ? 255 : 222, bookH = bookW * 922 / 1706;
  let a = "";
  a += '<image href="' + esc(bookArt) + '" x="' + ((tall ? 207 : 183) - bookW / 2) + '" y="' + (cy - bookH / 2) + '" width="' + bookW + '" height="' + bookH + '" preserveAspectRatio="xMidYMid meet"/>';
  a += brand((tall ? 1096 : 1106) - side / 2, cy - side / 2, side);
  const cx = tall ? 671 : 668, ey = tall ? 75 : 62;
  a += ornament(cx - 242, ey - 6, 89) + ornament(cx + 242, ey - 6, 89, true);
  a += mid(cx, ey, "STUDY PLANNER", tall ? 20 : 17.6, 700, dg, "ltr", 'font-family="BookSerif,serif" letter-spacing="4.15"');
  const titleSize = fit(title, 540, tall ? 50 : 43, 855);
  a += mid(cx, tall ? 146 : 116, title, titleSize, 855, pine, isFa ? "rtl" : "ltr", 'class="main-title"');
  const metaY = tall ? 192 : 153;
  const subjCountTxt = isFa ? fa(subjects.length) + " درس" : subjects.length + " Subjects";
  const items = [
    [data.name || "", tall ? 24 : 21, 745, pine],
    [grade, tall ? 20 : 18, 590, sub],
    [subjCountTxt, tall ? 20 : 18, 590, sub]
  ].filter(it => Boolean(it[0]));
  const gap = tall ? 40 : 33, widths = items.map(([s, fs, wt]) => measure(s, fs, wt));
  const totalMetaW = widths.reduce((acc, w) => acc + w, 0) + Math.max(0, items.length - 1) * gap;
  if (isFa) {
    let R = cx + totalMetaW / 2;
    items.forEach(([s, fs, wt, c], k) => {
      a += txt(R, metaY, s, fs, wt, c, "start", "rtl");
      R -= widths[k];
      if (k < items.length - 1) {
        a += diamond(R - gap / 2, metaY - 7, 3.8, gold);
        R -= gap;
      }
    });
  } else {
    let L = cx - totalMetaW / 2;
    items.forEach(([s, fs, wt, c], k) => {
      a += txt(L, metaY, s, fs, wt, c, "start", "ltr");
      L += widths[k];
      if (k < items.length - 1) {
        a += diamond(L + gap / 2, metaY - 7, 3.8, gold);
        L += gap;
      }
    });
  }
  const C = y + h / 2;
  a += box(42, y, 1176, h, 0, cream) + rule(42, y, 1218, y, gold, 1.55) + rule(42, y + h, 1218, y + h, gold, 1.55);
  for (const v of [446, 823]) {
    a += rule(v, y + 15, v, C - 8, "#d7bf8f", 1.2) + diamond(v, C, 4.2, gold) + rule(v, C + 8, v, y + h - 15, "#d7bf8f", 1.2);
  }
  const labelY = C - (tall ? 13 : 10), valueY = C + (tall ? 25 : 20), ls = tall ? 17.7 : 16;
  const kpiRows = [
    ["cal", 1197, isFa ? "بازهٔ مطالعه" : "Plan Period", dateRange],
    ["time", 800, isFa ? "مجموع زمان مطالعه" : "Total Study Time", dur(total)]
  ];
  for (const [i, r, name, value] of kpiRows) {
    a += ico(i, r - 20, C, tall ? 37 : 31, pine, 1.55);
    a += txt(r - 55, labelY, name, ls, 625, sub, "start", "rtl");
    if (i === "cal" && greg) {
      a += txt(844, labelY, greg, fit(greg, 175, tall ? 15.8 : 14.8, 580), 580, sub, "end", isFa ? "rtl" : "ltr");
    }
    const maxValW = i === "cal" ? 295 : 290;
    a += txt(r - 55, valueY, value, fit(value, maxValW, tall ? 28 : 25, 795), 795, pine, "start", isFa ? "rtl" : "ltr");
  }
  const scoreR = 416;
  a += txt(scoreR, C - (tall ? 18 : 14), isFa ? "تکالیف تکمیل‌شده" : "Tasks Completed", ls, 625, sub, "start", "rtl");
  const countTxt = isFa ? fa(count) + " از " + fa(tasks.length) : count + " of " + tasks.length;
  a += txt(scoreR, C + (tall ? 17 : 13), countTxt, tall ? 29 : 24.5, 795, pine, "start", isFa ? "rtl" : "ltr");
  const px = 73, py = C + (tall ? 28 : 21), pw = 343;
  a += box(px, py, pw, tall ? 7 : 5, 3.5, "#e4e4d4") + box(scoreR - pw * ratio, py, pw * ratio, tall ? 7 : 5, 3.5, pine);
  a += dot(scoreR - pw * ratio, py + (tall ? 3.5 : 2.5), tall ? 5.8 : 4.3, gold);
  a += txt(px, C + (tall ? 4 : 3), pct(ratio), tall ? 34 : 28, 820, pine, "end", isFa ? "rtl" : "ltr");
  return a;
}

function drawLabels(tall, T, H) {
  const n = subjects.length;
  let a = box(42, T, 1176, H, 0, pine);
  for (let j = 0; j < n + 2; j++) {
    const x = bounds[j + 1], w = cols[j], cx = x + w / 2;
    if (j === 0 || j === n + 1) {
      a += box(x, T, w, H, 0, "#1e3b2b") + ico(j === 0 ? "cal" : "time", cx, T + (tall ? 28 : 21), tall ? 26 : 21, foil);
      const colLbl = j === 0
        ? (isFa ? "روز و تاریخ" : "Day & Date")
        : (isFa ? "جمع روز" : "Daily Total");
      a += mid(cx, T + (tall ? 67 : 53), colLbl, fit(colLbl, w - 10, tall ? 19.5 : 17.2, 730), 730, paper);
    } else {
      const sIdx = j - 1;
      const [, , , , icon] = colors[sIdx], s = subjects[sIdx];
      const baseFs = tall ? 21.5 : 19;
      const singleFits = measure(s.name, tall ? 17.5 : 15.5, 740) <= w - 12;
      if (!singleFits) {
        const wrapped = wrap(s.name, w - 10, tall ? 17 : 15.6, 710, 2);
        const l1 = wrapped.lines[0] || s.name;
        const l2 = wrapped.lines[1] || "";
        a += mid(cx, T + (tall ? 26 : 20), l1, fit(l1, w - 10, wrapped.size, 710), 710, paper);
        if (l2) a += mid(cx, T + (tall ? 49 : 39), l2, fit(l2, w - 10, wrapped.size, 710), 710, paper);
        a += centerfit(cx, T + (tall ? 75 : 59), dur(s.mins), w - 9, tall ? 16.5 : 15, 560, "#f4dead");
      } else {
        if (tall) a += ico(icon, cx, T + 19.5, 21, foil, 1.8);
        a += centerfit(cx, T + (tall ? 51 : 29), s.name, w - 10, baseFs, 740, paper);
        a += centerfit(cx, T + (tall ? 75 : 54), dur(s.mins), w - 9, tall ? 16.5 : 15, 560, "#f4dead");
      }
    }
  }
  a += rule(42, T + H - 1.5, 1218, T + H - 1.5, gold, 3);
  return a;
}

function drawTask(t, x, y, w, h, tall, variant) {
  const [fg] = colors[t.sub] || paletteTones[0];
  const R = x + w, wt = 635;
  const subjName = (subjects[t.sub] && subjects[t.sub].name) || "";
  let a = '<g class="task" data-task="' + t.id + '" ' + (variant === "display" ? 'role="button" tabindex="0" aria-label="' + esc([subjName, t.title, dur(t.mins), tests(t), done(t)].filter(Boolean).join(isFa ? "، " : ", ")) + '"' : "") + '>';
  const pad = tall ? 11 : 9;
  const fs = tall ? 18.3 : 16.8;
  const area = Math.max(40, w - 2 * pad - 1);
  const titleStr = String(t.title || "");
  let lines, size;
  const colonIdx = titleStr.indexOf(": ");
  const f = fit(titleStr, area, fs, wt);
  if (colonIdx > 0 && colonIdx < titleStr.length - 2 && f < (tall ? 15.5 : 14.6)) {
    const p1 = titleStr.slice(0, colonIdx + 1);
    const p2 = titleStr.slice(colonIdx + 2);
    lines = [p1, p2];
    size = Math.min(fit(p1, area, fs, wt), fit(p2, area, fs, wt));
    if (size < (tall ? 13.8 : 13)) {
      ({ size, lines } = wrap(titleStr, area, fs, wt, 2));
    }
  } else if (f >= (tall ? 15.5 : 14.6) || (h < (tall ? 64 : 52) && f >= 13.5)) {
    size = f;
    lines = [titleStr];
  } else {
    ({ size, lines } = wrap(titleStr, area, fs, wt, 2));
  }
  let more = [], ms = tall ? 15.5 : 14.5;
  if (t.desc) {
    const wDesc = wrap(t.desc, area, ms, 540, 2);
    more = wDesc.lines.slice(0, 2);
    ms = Math.min(ms, wDesc.size, ...more.map(s => fit(s, area, ms, 500)));
  }
  if (t.actual !== null && t.actual !== undefined && t.actual !== t.mins) {
    const loggedTxt = (isFa ? "ثبت‌شده " : "Logged ") + dur(t.actual);
    more.push(loggedTxt);
    ms = Math.min(ms, fit(loggedTxt, area, ms, 540));
  }
  let gap = tall ? 6 : 4, meta = tall ? 16 : 14.5;
  const hei = () => lines.length * (size * 1.28) + more.length * (ms * 1.3) + gap + meta * 1.18;
  while (hei() > h - (tall ? 7 : 5) && size > 12.2) {
    gap = Math.max(1, gap - 0.5);
    size = Math.max(11.8, size - 0.25);
    ms = Math.max(11.5, ms - 0.25);
    meta = Math.max(11.8, meta - 0.15);
  }
  let cursor = y + (h - hei()) / 2;
  for (const s of lines) {
    a += txt(R - pad, cursor + size * 0.935, s, size, wt, ink, "start", isFa ? "rtl" : "ltr", 'class="task-title"');
    cursor += size * 1.28;
  }
  for (const m of more) {
    a += txt(R - pad, cursor + ms * 0.97, m, ms, 540, sub, "start", isFa ? "rtl" : "ltr", 'class="description"');
    cursor += ms * 1.3;
  }
  const baseline = cursor + gap + meta * 0.9;
  const time = clock(t.mins), timeWidth = measure(time, meta, 700);
  const statusSize = tall ? 17 : 15;
  a += mark(x + pad + statusSize / 2, baseline - meta * 0.34, t.done, statusSize);
  const extra = tests(t), mspace = Math.max(10, area - timeWidth - statusSize - 17);
  const tm = extra ? Math.min(meta, fit(extra, mspace, meta, 600)) : meta;
  const canClock = area - timeWidth - statusSize - 24 > (extra ? measure(extra, tm, 600) + 21 : 0);
  const tx = R - pad - timeWidth / 2 - (canClock ? meta + 3 : 0);
  if (canClock) a += ico("time", R - pad - meta * 0.5, baseline - meta * 0.34, meta * 0.96, fg, 1.8);
  a += amount(tx, baseline, time, meta, 710, fg);
  if (extra) {
    const divider = tx - timeWidth / 2 - 7;
    if (divider - 7 > x + pad + statusSize + 4) {
      a += rule(divider, baseline - meta * 0.82, divider, baseline + meta * 0.1, "#9fb2b6", 1);
      a += txt(divider - 7, baseline, extra, tm, 620, fg, "start", isFa ? "rtl" : "ltr", 'class="tests"');
    }
  }
  a += box(x + 1.5, y + 1.5, Math.max(0, w - 3), Math.max(0, h - 3), 2, "transparent", "none", 0, 'class="hit"');
  return a + "</g>";
}

function drawDay(day, Y, H, tall, variant) {
  const n = subjects.length;
  const rest = !day.tasks || day.tasks.length === 0, C = Y + H / 2;
  let a = '<g data-day="' + day.id + '">';
  a += box(42, Y, 1176, H, 0, rest ? "#fcf5e3" : day.id % 2 ? "#fff" : "#fbfcfa");
  a += box(bounds[1], Y, cols[0], H, 0, rest ? "#f8efd8" : "#f3f6ef");
  a += box(42, Y, cols[n + 1], H, 0, rest ? "#f8efd8" : "#f8f6ee");
  const num = day.id, bw = tall ? 34 : 31, bh = rest ? (tall ? 40 : 33) : (tall ? 45 : 39);
  const bx = 1207 - bw, by = C - bh / 2;
  a += '<path d="M' + bx + ' ' + by + 'h' + bw + 'v' + bh + 'l-' + (bw / 2) + ' -6 -' + (bw / 2) + ' 6Z" fill="' + (rest ? "#dfbd70" : "#335942") + '"/>';
  a += mid(bx + bw / 2, C + (tall ? 4 : 3), fa(num), tall ? 20 : 18.3, 720, rest ? pine : paper);
  const ax = bx - 11;
  a += txt(ax, C - (tall ? 4 : 3), day.week, fit(day.week, Math.max(30, ax - bounds[1] - 6), tall ? 18.4 : 17, 720), 720, ink, "start", isFa ? "rtl" : "ltr");
  a += txt(ax, C + (tall ? 21 : 18), day.date, fit(day.date, Math.max(30, ax - bounds[1] - 6), tall ? 16.7 : 15.2, 560), 560, sub, "start", isFa ? "rtl" : "ltr");
  a += amount(88, C + (tall ? 7 : 6), clock(day.mins), tall ? 22 : 19.7, 780, rest ? dg : pine);
  if (rest) {
    const cx = (bounds[1] + bounds[n + 1]) / 2;
    a += ornament(cx - 220, C, 111) + ornament(cx + 220, C, 111, true);
    a += mid(cx, C + 6.4, isFa ? "روز استراحت" : "Rest Day", tall ? 21.5 : 18.5, 745, pine);
  } else {
    for (let k = 0; k < n; k++) {
      const x = bounds[k + 2], w = cols[k + 1], list = day.tasks.filter(t => t.sub === k);
      if (list.length === 0) continue;
      const tone = colors[k] || paletteTones[0];
      a += box(x, Y, w, H, 0, tone[2]);
      const weights = list.map(t => 1 + (t.desc ? 0.35 : 0) + (String(t.title || "").length > 26 ? 0.2 : 0));
      const wTotal = weights.reduce((acc, v) => acc + v, 0) || list.length;
      let yy = Y;
      for (let j = 0; j < list.length; j++) {
        const h = H * (weights[j] / wTotal);
        if (j) a += rule(x + 10, yy, x + w - 10, yy, "#a4b8a9", 1, "4 3");
        a += box(x + w - 3.3, yy + 6, 3, Math.max(12, h - 12), 1.5, tone[3]);
        a += drawTask(list[j], x, yy, w, h, tall, variant);
        yy += h;
      }
    }
  }
  return a + '</g>';
}

function drawFooter(tall, Y, which) {
  const n = subjects.length;
  const top = Y + (tall ? 42 : 29);
  let a = "";
  const shareTitle = isFa ? "سهم هر درس از زمان مطالعه" : "Study Time Share by Subject";
  a += mid(630, top, shareTitle, tall ? 22.8 : 19.5, 755, pine);
  const reach = tall ? 162 : 147;
  a += rule(42, top - 7, 630 - reach - 8, top - 7, "#d7bf90") + diamond(630 - reach, top - 7, 3.5, gold);
  a += rule(630 + reach + 8, top - 7, 1218, top - 7, "#d7bf90") + diamond(630 + reach, top - 7, 3.5, gold);
  const step = 1176 / n;
  const w = Math.min(163, Math.max(60, step - 30));
  for (let k = 0; k < n; k++) {
    const s = subjects[k], f = colors[k] || paletteTones[0], cx = 1218 - step * (k + 0.5), x = cx - w / 2;
    let y = top + (tall ? 38 : 28);
    a += centerfit(cx, y, s.name, Math.max(40, step - 14), tall ? 18.8 : 16.7, 700, ink);
    y += tall ? 31 : 24;
    const shareRatio = total > 0 ? (s.mins || 0) / total : 0;
    a += txt(cx + w / 2, y, clock(s.mins), fit(clock(s.mins), w * 0.52, tall ? 20 : 17.7, 740), 740, f[0], "end", "ltr");
    a += txt(x, y, pct(shareRatio), fit(pct(shareRatio), w * 0.45, tall ? 18 : 16.3, 640), 640, sub, "end", isFa ? "rtl" : "ltr");
    const lp = w * shareRatio;
    a += box(x, y + (tall ? 11 : 8), w, tall ? 6 : 4.5, 2.6, "#e7eae2") + box(x + w - lp, y + (tall ? 11 : 8), lp, tall ? 6 : 4.5, 2.6, f[3]);
    if (k < n - 1) a += rule(cx - step / 2, top + (tall ? 19 : 12), cx - step / 2, y + 11, "#e2e5dc", 1.3);
  }
  const notesTop = top + (tall ? 111 : 77), ny = notesTop + (tall ? 27 : 21);
  a += '<g id="notesArea' + (which === "display" ? "" : which) + '" ' + (which === "display" ? 'role="button" tabindex="0" aria-label="' + (isFa ? "ویرایش یادداشت" : "Edit notes") + '"' : "") + '>';
  a += ico("pen", 1197, ny - (tall ? 3 : 5), tall ? 25 : 21, pine);
  a += txt(1176, ny + (tall ? 4 : 1), isFa ? "یادداشت" : "Notes", tall ? 21 : 17.8, 745, pine, "start", isFa ? "rtl" : "ltr");
  a += rule(1074, notesTop + 4, 1074, ny + (tall ? 42 : 30), "#cfb374", 1.3);
  for (let idx = 0; idx < 4; idx++) {
    const r = idx < 2 ? 1053 : 531, ly = ny + ((idx % 2) ? (tall ? 38 : 28) : 0), lw = 487;
    a += rule(r - lw, ly + 4, r, ly + 4, "#94a999", 1.18, "2.6 3.2");
    if (noteLines[idx]) a += txt(r - 3, ly - 3, noteLines[idx], fit(noteLines[idx], lw - 12, tall ? 18 : 16.8, 540), 540, ink, "start", isFa ? "rtl" : "ltr");
  }
  a += box(42, notesTop - 2, 1176, tall ? 84 : 63, 4, "transparent", "none", 0, 'class="hit"') + '</g>';
  const base = (tall ? 2240 : 1782) - (tall ? 49 : 41);
  a += rule(55, base - (tall ? 25 : 21), 1205, base - (tall ? 25 : 21), "#d6c194");
  if (footnote) {
    a += ico("info", 1197, base - 5, 17.5, sub) + txt(1180, base, footnote, fit(footnote, 830, tall ? 15.2 : 14, 495), 495, sub, "start", isFa ? "rtl" : "ltr");
  }
  a += txt(63, base, gregFooter, tall ? 16.5 : 14.5, 700, pine, "start", "ltr", 'letter-spacing="1.65" font-family="BookSerif,serif"');
  return a;
}

function compose(tall, variant) {
  const n = subjects.length;
  const H = tall ? 2240 : 1782, tableY = tall ? 390 : 289, headHeight = tall ? 90 : 69;
  const rows = computeRowHeights(tall);
  const last = tableY + headHeight + rows.reduce((a, b) => a + b, 0);
  const svg = '<svg xmlns="http://www.w3.org/2000/svg" xml:lang="' + (isFa ? "fa" : "en") + '" lang="' + (isFa ? "fa" : "en") + '" width="1260" height="' + H + '" viewBox="0 0 1260 ' + H + '" font-family="PlanFa,PlanEn,sans-serif" role="group" aria-label="' + esc(title) + '">';
  let a = svg + '<title>' + esc(title) + ' | ' + esc(data.name || "") + ' | S+</title>';
  a += box(0, 0, 1260, H, 0, paper) + drawHeader(tall);
  const y = tableY - (tall ? 21 : 13.5);
  a += ico("book", 1205, y - (tall ? 7 : 6), tall ? 25 : 21, pine);
  a += txt(1183, y, isFa ? "برنامهٔ روزانه" : "Daily Schedule", tall ? 22 : 18.5, 745, pine, "start", isFa ? "rtl" : "ltr");
  const f = tall ? 16.5 : 14.6, step = tall ? 16 : 14;
  a += mark(515, y - f * 0.35, true, step) + txt(498, y, isFa ? "تکمیل شد" : "Done", f, 610, sub, "start", isFa ? "rtl" : "ltr")
    + mark(389, y - f * 0.35, false, step) + txt(372, y, isFa ? "در انتظار" : "Pending", f, 610, sub, "start", isFa ? "rtl" : "ltr");
  const legendTxt = isFa ? "زمان برنامه‌ریزی‌شده (ساعت و دقیقه)" : "Planned duration (hh:mm)";
  a += rule(283, y - f, 283, y + 2, "#c3bb9f") + ico("time", 259, y - f * 0.35, step + 2, sub) + txt(243, y, legendTxt, fit(legendTxt, 201, f, 550), 550, sub, "start", isFa ? "rtl" : "ltr");
  a += drawLabels(tall, tableY, headHeight);

  let rowY = tableY + headHeight;
  const rowMeta = [];
  for (let i = 0; i < days.length; i++) {
    const d = days[i];
    const h = rows[i];
    const isRest = !d.tasks || d.tasks.length === 0;
    const prevRest = i > 0 && (!days[i - 1].tasks || days[i - 1].tasks.length === 0);
    a += drawDay(d, rowY, h, tall, variant);
    if (i > 0) {
      const goldRule = isRest || prevRest;
      a += rule(42, rowY, 1218, rowY, goldRule ? "#d4b16a" : line, goldRule ? 1.55 : 1.1);
    }
    rowMeta.push({ y0: rowY, y1: rowY + h, isRest });
    rowY += h;
  }

  for (let j = 1; j <= n + 1; j++) {
    const x = bounds[j];
    a += rule(x, tableY + 9, x, tableY + headHeight - 12, "#63816d", 1.05);
    if (j === 1 || j === n + 1) {
      a += rule(x, tableY + headHeight, x, last, line, 1.3);
    } else {
      // Draw inner subject vertical lines only across contiguous non-rest row segments
      let segStart = null;
      for (let i = 0; i < rowMeta.length; i++) {
        if (!rowMeta[i].isRest && segStart === null) segStart = rowMeta[i].y0;
        const atEnd = i === rowMeta.length - 1;
        if (segStart !== null && (rowMeta[i].isRest || atEnd)) {
          const segEnd = rowMeta[i].isRest ? rowMeta[i - 1].y1 : rowMeta[i].y1;
          a += rule(x, segStart, x, segEnd, line, 1.05);
          segStart = null;
        }
      }
    }
  }
  a += rule(42, tableY + headHeight, 42, last, "#bbc9bf", 1.35) + rule(1218, tableY + headHeight, 1218, last, "#bbc9bf", 1.35) + rule(42, last, 1218, last, pine, 1.65);
  a += drawFooter(tall, last, variant) + frame(H);
  return a + "</svg>";
}

let dailyMode = matchMedia("(max-width: 840px)").matches, paperMode = false, noticeTimer;
const popup = s => {
  clearTimeout(noticeTimer);
  $("notice").textContent = s;
  $("notice").hidden = false;
  noticeTimer = setTimeout(() => $("notice").hidden = true, 4000);
};
function dailyCard(t) {
  const c = colors[t.sub] || paletteTones[0];
  const sName = (subjects[t.sub] && subjects[t.sub].name) || "";
  return '<div class="list-item" style="--tint:' + c[2] + ';--c:' + c[0] + '"><div class="row"><h3>' + esc(sName) + '</h3><span class="state ' + (t.done ? 'ok' : '') + '">' + (t.done ? svgIcon("check") : svgIcon("time")) + done(t) + '</span></div><p>' + esc(t.title) + '</p>' + (t.desc ? '<div class="muted">' + esc(t.desc) + '</div>' : '') + '<div class="meta">' + dur(t.mins) + (tests(t) ? ' · ' + tests(t) : '') + '</div>' + (t.done && t.actual !== null && t.actual !== undefined ? '<div class="meta">' + (isFa ? "زمان ثبت‌شده " : "Logged ") + dur(t.actual) + '</div>' : '') + (t.done && t.stamp ? '<div class="muted">' + esc(t.stamp) + '</div>' : '') + '</div>';
}
function drawDaily() {
  const subjCountTxt = isFa ? fa(subjects.length) + " درس" : subjects.length + " Subjects";
  return '<div class="intro"><div class="intro-art"><img width="640" height="640" class="splus" src="' + esc(splus) + '" alt="S+"><div class="topic"><bdi class="small-cap">STUDY PLANNER</bdi><h1>' + esc(title) + '</h1><div class="student">' + esc(data.name || "") + (grade ? ' · ' + esc(grade) : '') + '</div></div><img class="etched" width="1706" height="922" src="' + esc(bookArt) + '" alt=""></div><div class="identity"><p>' + esc(dateRange) + (greg ? ' <span class="muted">(' + esc(greg) + ')</span>' : '') + '</p><div class="muted">' + subjCountTxt + ' · ' + dur(total) + '</div></div><div class="status"><span>' + (isFa ? fa(count) + " از " + fa(tasks.length) + " تکلیف انجام شده" : count + " of " + tasks.length + " tasks completed") + '</span><span>' + pct(ratio) + '</span></div><div class="track"><i style="width:' + (ratio * 100) + '%"></i></div></div>'
    + days.map(d => '<section class="day"><div class="row day-head"><h2><span>' + (isFa ? "روز " + fa(d.id) : "Day " + d.id) + '</span>' + esc(d.week) + (isFa ? "، " : ", ") + esc(d.date) + '</h2><b>' + dur(d.mins) + '</b></div>' + (d.tasks && d.tasks.length ? '<div class="list">' + d.tasks.map(dailyCard).join("") + '</div>' : '<div class="student">' + (isFa ? "روز استراحت · بدون تکلیف" : "Rest Day · No tasks scheduled") + '</div>') + '</section>').join("")
    + '<section class="summary"><h2>' + (isFa ? "سهم هر درس از زمان مطالعه" : "Study Time Share by Subject") + '</h2>' + sorted.map(s => {
      const sr = total > 0 ? (s.mins || 0) / total : 0;
      const cc = colors[s.k] || paletteTones[0];
      return '<div class="stat"><div class="row"><span style="color:' + cc[0] + '">' + esc(s.name) + '</span><span>' + dur(s.mins) + ' · ' + pct(sr) + '</span></div><div class="track"><i style="width:' + (sr * 100) + '%;background:' + cc[3] + '"></i></div></div>';
    }).join("") + '<div class="note">' + noteLines.map(esc).join("<br>") + '</div><button type="button" class="secondary" id="editDaily">' + svgIcon("pen") + (isFa ? "ویرایش یادداشت" : "Edit Notes") + '</button>' + (footnote ? '<p class="muted">' + esc(footnote) + '</p>' : '') + '</section>';
}
function displayMode(small, paper = false) {
  dailyMode = small;
  if (paperMode !== paper || !$("sheet").innerHTML) {
    paperMode = paper;
    $("sheet").innerHTML = compose(!paperMode, "display");
  }
  $("a4").setAttribute("aria-pressed", String(paper));
  $("download").title = paperMode ? "PNG · A4 · 2520 × 3564" : "PNG · 9:16 · 2520 × 4480";
  $("daily").hidden = !small;
  $("page").hidden = small;
  $("grid").setAttribute("aria-pressed", String(!small && !paper));
  $("cards").setAttribute("aria-pressed", String(small));
}
function modal(head, content) {
  $("head").textContent = head;
  $("detail").innerHTML = content;
  $("info").showModal();
}
function details(id) {
  const t = tasks.find(item => item.id === id);
  const d = days.find(day => (day.tasks || []).includes(t));
  if (!t || !d) return;
  const sName = (subjects[t.sub] && subjects[t.sub].name) || "";
  const item = (a, b) => '<div class="row"><span>' + a + '</span><b>' + esc(b) + '</b></div>';
  modal(
    sName + ' · ' + (isFa ? "روز " + fa(d.id) : "Day " + d.id),
    '<p class="muted">' + esc(d.week) + (isFa ? "، " : ", ") + esc(d.fullDate || d.date) + '</p><h3>' + esc(t.title) + '</h3>' + (t.desc ? '<p>' + esc(t.desc) + '</p>' : '')
    + '<section>'
    + item(isFa ? "وضعیت" : "Status", done(t))
    + item(isFa ? "زمان برنامه‌ریزی‌شده" : "Planned Duration", dur(t.mins))
    + (t.actual !== null && t.actual !== undefined ? item(isFa ? "زمان مطالعهٔ ثبت‌شده" : "Logged Duration", dur(t.actual)) : "")
    + (tests(t) ? item(t.done ? (isFa ? "مقدار انجام‌شده" : "Completed Amount") : (isFa ? "مقدار هدف" : "Target Amount"), tests(t)) : "")
    + (t.stamp ? item(isFa ? "زمان تکمیل" : "Completed At", t.stamp) : "")
    + '</section>'
  );
}
function notes() {
  modal(
    isFa ? "یادداشت" : "Notes",
    '<p class="muted">' + (isFa ? "این متن روی برگهٔ چاپی و تصویر خروجی می‌آید." : "This note appears on the printed sheet and exported image.") + '</p><textarea id="writing" rows="4" spellcheck="false" aria-label="' + (isFa ? "متن یادداشت" : "Note text") + '" placeholder="' + (isFa ? "یادداشت خود را بنویسید…" : "Write your note…") + '"></textarea><div class="muted" id="room" aria-live="polite"></div><button type="button" class="primary" id="keep">' + (isFa ? "ثبت یادداشت" : "Save Note") + '</button>'
  );
  const edit = $("writing");
  edit.value = noteLines.join("\n");
  function test() {
    const res = [];
    if (edit.value) {
      for (const s of edit.value.split("\n")) {
        let ln = "";
        for (const w of s.split(/\s+/u)) {
          const x = ln ? ln + " " + w : w;
          if (measure(x, 17, 530) <= 444) {
            ln = x;
            continue;
          }
          if (ln) res.push(ln);
          if (measure(w, 17, 530) <= 444) {
            ln = w;
          } else {
            ln = "";
            for (const ch of w) {
              if (measure(ln + ch, 17, 530) > 444) {
                res.push(ln);
                ln = "";
              }
              ln += ch;
            }
          }
        }
        res.push(ln);
      }
    }
    $("keep").disabled = res.length > 4;
    $("room").textContent = res.length > 4
      ? (isFa ? "متن بیشتر از ۴ خط است. برای جا شدن در برگه، آن را کوتاه کنید." : "Text exceeds 4 lines. Please shorten it to fit on the sheet.")
      : (isFa ? fa(res.length) + " از ۴ خط" : res.length + " of 4 lines");
    $("room").style.color = res.length > 4 ? "#aa2c35" : "";
    return res;
  }
  edit.addEventListener("input", test);
  test();
  edit.focus();
  $("keep").onclick = () => {
    const lines = test();
    if (lines.length > 4) return;
    noteLines = lines;
    try {
      localStorage.setItem(key, JSON.stringify(noteLines));
      storeOK = true;
    } catch (e) {
      storeOK = false;
    }
    $("info").close();
    render();
    popup(storeOK
      ? (isFa ? "یادداشت در این مرورگر ذخیره شد." : "Note saved in this browser.")
      : (isFa ? "یادداشت فقط تا زمان بستن این صفحه باقی می‌ماند." : "Note will only persist until this tab is closed."));
  };
}
function render() {
  $("sheet").innerHTML = compose(!paperMode, "display");
  $("print").innerHTML = compose(false, "paper");
  $("daily").innerHTML = drawDaily();
  const editDailyBtn = $("editDaily");
  if (editDailyBtn) editDailyBtn.onclick = notes;
  displayMode(dailyMode, paperMode);
}
function loadImage(url) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error("image"));
    img.src = url;
  });
}
function blobToDataUrl(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(new Error("reader"));
    reader.readAsDataURL(blob);
  });
}
async function asPNG(isPaper) {
  const outputHeight = isPaper ? 3564 : 4480;
  const temp = document.createElement("div");
  temp.innerHTML = compose(!isPaper, "export");
  const out = temp.firstElementChild;
  if (fontsCssText) {
    const css = document.createElementNS("http://www.w3.org/2000/svg", "style");
    css.textContent = fontsCssText.replaceAll("font-display:block", "font-display:swap");
    out.insertBefore(css, out.firstChild);
  }
  out.setAttribute("width", "2520");
  out.setAttribute("height", String(outputHeight));
  const xml = new XMLSerializer().serializeToString(out);
  const canvas = document.createElement("canvas");
  canvas.width = 2520;
  canvas.height = outputHeight;
  const ctx = canvas.getContext("2d", { alpha: false });
  const src = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(xml);
  const img = await loadImage(src);
  if (img.decode) {
    try { await img.decode(); } catch (e) {}
  }
  ctx.fillStyle = "#fff";
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.drawImage(img, 0, 0, 2520, outputHeight);
  const blob = await new Promise(resolve => canvas.toBlob(resolve, "image/png"));
  if (!blob) throw new Error("png");
  return blob;
}
async function download(forcePaper) {
  const b = $("download");
  b.disabled = true;
  const label = b.innerHTML;
  b.textContent = isFa ? "در حال آماده‌سازی…" : "Preparing…";
  try {
    const isPaper = typeof forcePaper === "boolean" ? forcePaper : paperMode;
    const blob = await asPNG(isPaper);
    const href = URL.createObjectURL(blob);
    const el = document.createElement("a");
    el.href = href;
    el.download = isPaper ? fileSlug + "-A4.png" : fileSlug + ".png";
    document.body.append(el);
    el.click();
    el.remove();
    setTimeout(() => URL.revokeObjectURL(href), 120000);
    popup(isFa
      ? "تصویر با ابعاد ۲۵۲۰ × " + (isPaper ? "۳۵۶۴" : "۴۴۸۰") + " پیکسل آماده شد."
      : "PNG exported at 2520 × " + (isPaper ? "3564" : "4480") + " px.");
  } catch (e) {
    console.error(e);
    popup(isFa ? "ذخیرهٔ تصویر انجام نشد. دوباره تلاش کنید." : "Failed to save PNG image. Please try again.");
  } finally {
    b.innerHTML = label;
    b.disabled = false;
  }
}

document.querySelectorAll("[data-symbol]").forEach(b => b.insertAdjacentHTML("afterbegin", svgIcon(b.dataset.symbol)));
$("grid").onclick = () => { displayMode(false, false); window.scrollTo(0, 0); };
$("a4").onclick = () => { displayMode(false, true); window.scrollTo(0, 0); };
$("cards").onclick = () => { displayMode(true, paperMode); window.scrollTo(0, 0); };
$("memo").onclick = notes;
$("press").onclick = () => window.print();
$("download").onclick = () => download();
$("info").querySelector(".close").onclick = () => $("info").close();
$("info").addEventListener("click", e => {
  if (e.target === $("info")) {
    const b = e.target.getBoundingClientRect();
    if (e.clientX < b.left || e.clientX > b.right || e.clientY < b.top || e.clientY > b.bottom) $("info").close();
  }
});
function activate(e) {
  const task = e.target.closest(".task"), note = e.target.closest("#notesArea");
  if (task) details(+task.dataset.task);
  if (note) notes();
}
$("sheet").addEventListener("click", activate);
$("sheet").addEventListener("keydown", e => {
  if (e.key === "Enter" || e.key === " ") {
    e.preventDefault();
    activate(e);
  }
});

(async function init() {
  try {
    const [cssRes, logoRes, bookRes] = await Promise.all([
      fetch(fontsUrl, { credentials: "same-origin" }),
      fetch(splusUrl, { credentials: "same-origin" }),
      fetch(bookArtUrl, { credentials: "same-origin" })
    ]);
    if (cssRes.ok) fontsCssText = await cssRes.text();
    if (logoRes.ok) splus = await blobToDataUrl(await logoRes.blob());
    if (bookRes.ok) bookArt = await blobToDataUrl(await bookRes.blob());
  } catch (e) {
    console.error("Failed to inline S+ export assets", e);
  }
  await Promise.allSettled([
    document.fonts.load('600 17px PlanFa', 'برنامه فارسی ۱۲۳'),
    document.fonts.load('800 42px PlanFa', '۱۴ روزه'),
    document.fonts.load('700 17px PlanEn', 'S+'),
    document.fonts.load('700 18px BookSerif', 'STUDY PLANNER'),
    loadImage(bookArt),
    loadImage(splus)
  ]);
  await document.fonts.ready;
  render();
  $("splash").hidden = true;
  $("download").disabled = false;
  $("press").disabled = false;

  if (exportFormat === "png") {
    displayMode(false, false);
    requestAnimationFrame(() => setTimeout(() => download(false), 120));
  } else if (exportFormat === "pdf") {
    requestAnimationFrame(() => setTimeout(() => window.print(), 180));
  }
})();
})();
