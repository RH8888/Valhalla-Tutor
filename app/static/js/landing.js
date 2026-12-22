(() => {
  const root = document.documentElement;
  const themeToggle = document.querySelector('[data-action="theme"]');
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  themeToggle.addEventListener('click', () => {
    const bounds = themeToggle.getBoundingClientRect();
    root.style.setProperty('--origin-x', (bounds.left + bounds.width / 2) + 'px');
  });
  const menu = document.querySelector('.menu-button');
  const navigation = document.querySelector('#primary-nav');
  themeToggle.hidden = false;
  menu.hidden = false;
  function closeMenu() {
    menu.setAttribute('aria-expanded', 'false');
  }
  menu.addEventListener('click', () => {
    menu.setAttribute('aria-expanded', String(menu.getAttribute('aria-expanded') !== 'true'));
  });
  document.addEventListener('click', event => {
    if (!menu.contains(event.target)) closeMenu();
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && menu.getAttribute('aria-expanded') === 'true') {
      closeMenu();
      menu.focus();
    }
  });
  document.addEventListener('focusin', event => {
    if (!navigation.contains(event.target) && event.target !== menu) closeMenu();
  });

  const plan = document.querySelector('.app-frame');
  const dayPicker = plan.querySelector('.days');
  const days = [...dayPicker.querySelectorAll('button')];
  const tasks = [...plan.querySelectorAll('input[type="checkbox"]')];
  const topicLabels = [...plan.querySelectorAll('[data-topics]')];
  const topics = topicLabels.map(label => JSON.parse(label.dataset.topics));
  const output = plan.querySelector('output');
  const rtl = root.dir === 'rtl';
  const number = new Intl.NumberFormat(rtl ? 'fa-IR' : 'en');
  let selected = days.findIndex(button => button.getAttribute('aria-pressed') === 'true');
  const completed = days.map((_, day) => tasks.map(task => day < selected || (day === selected && task.checked)));

  function updateProgress() {
    const count = completed[selected].filter(Boolean).length;
    const day = days[selected].querySelector('.weekday').textContent;
    const completeCount = number.format(count);
    const taskCount = number.format(tasks.length);
    output.textContent = rtl
      ? `${day}، ${completeCount} از ${taskCount} تکلیف`
      : `${day} · ${completeCount} of ${taskCount} tasks`;
    plan.style.setProperty('--progress', count / tasks.length);
  }

  days.forEach((button, index) => {
    button.disabled = false;
    button.addEventListener('click', () => {
      if (selected === index) return;
      days[selected].setAttribute('aria-pressed', 'false');
      selected = index;
      button.setAttribute('aria-pressed', 'true');
      tasks.forEach((task, row) => {
        task.checked = completed[selected][row];
        topicLabels[row].textContent = topics[row][selected];
      });
      updateProgress();
    });
  });
  tasks.forEach((task, row) => {
    task.disabled = false;
    task.addEventListener('change', () => {
      completed[selected][row] = task.checked;
      updateProgress();
    });
  });
  updateProgress();

  const time = document.querySelector('.log-panel input');
  const logged = document.querySelector('.logged');
  const planned = document.querySelector('.planned');
  const reading = document.querySelector('.clock-reading strong');
  const chart = document.querySelector('.score-plot');
  const cursor = chart.querySelector('.score-cursor');
  const delta = document.querySelector('.score-delta');
  const points = chart.querySelectorAll(':scope > circle');
  const scores = document.querySelectorAll('.scores button');
  const line = chart.querySelector('.score-line');
  const chapters = [...document.querySelectorAll('.chapter')];
  const links = [...document.querySelectorAll('.chapter-nav a')];
  const clamp = x => Math.max(0, Math.min(1, x));
  const ease = x => x * x * (3 - 2 * x);
  let dialProgress = 1;

  function setTime() {
    reading.textContent = number.format(time.valueAsNumber);
    logged.setAttribute('stroke-dasharray', (time.valueAsNumber * dialProgress) + ' 60');
    time.setAttribute('aria-valuetext', reading.textContent + (rtl ? ' دقیقه' : ' minutes'));
  }
  time.addEventListener('input', setTime);
  time.hidden = false;
  setTime();

  function selectScore(index) {
    scores.forEach((button, i) => button.setAttribute('aria-pressed', String(i === index)));
    const difference = Number(scores[index].value) - Number(scores[Math.max(index - 1, 0)].value);
    const change = number.format(Math.abs(difference));
    if (index === 0) delta.textContent = rtl ? 'اولین آزمون ثبت‌شده' : 'First recorded exam';
    else if (rtl) delta.textContent = change + (difference > 0 ? ' امتیاز بیشتر' : ' امتیاز کمتر') + ' از آزمون قبل';
    else delta.textContent = change + (difference > 0 ? ' points above' : ' points below') + ' the previous exam';
    const x = curve[index * 6];
    const y = curve[index * 6 + 1];
    cursor.style.transform = `translate(${x}px, ${y}px)`;
  }
  scores.forEach((button, i) => {
    button.disabled = false;
    button.addEventListener('click', () => selectScore(i));
  });

  chart.addEventListener('click', event => {
    const rect = chart.getBoundingClientRect();
    const relative = (event.clientX - rect.left) / rect.width;
    scores[Math.min(scores.length - 1, Math.floor(clamp(rtl ? 1 - relative : relative) * scores.length))].click();
  });

  const voyage = document.querySelector('.voyage');
  const horizon = voyage.querySelector('.horizon');
  const sky = voyage.querySelector('.sky');
  const sun = voyage.querySelector('.sun');
  const ship = sun.querySelector('svg');
  const passage = voyage.querySelector('.passage');
  const pause = voyage.querySelector('.motion-control');
  const pauseLabel = pause.getAttribute('aria-label');
  const meta = document.querySelector('meta[name="theme-color"]');
  const sea = voyage.querySelector('canvas').getContext('2d');
  const closing = document.querySelector('.closing');
  const home = closing.querySelector('.home-ship');
  const wake = closing.querySelector('canvas').getContext('2d');
  const lightDevice = navigator.hardwareConcurrency <= 4 || navigator.deviceMemory <= 2;
  const tall = matchMedia('(min-height: 740px) and (min-width: 360px)');
  const tau = 2 * Math.PI;
  let ink, paper, frame, last = 0, clock = 0, paused = false;
  let position = 0, target = 0, lean = 0, visible = true, dirty = true;
  let width, height, radius, endWidth, endHeight, travel, header;

  function size(context, w, h) {
    if (!context) return;
    const ratio = Math.min(devicePixelRatio, lightDevice || w > 1800 ? 1.15 : 1.65);
    context.canvas.width = Math.round(w * ratio);
    context.canvas.height = Math.round(h * ratio);
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
  }

  function resize() {
    root.classList.toggle('sailing', Boolean(sea && tall.matches && !reduced.matches));
    width = horizon.clientWidth;
    height = horizon.clientHeight;
    radius = sun.offsetWidth / 2;
    endWidth = closing.clientWidth;
    endHeight = closing.clientHeight;
    travel = voyage.offsetHeight - height;
    header = nav.offsetHeight;
    size(sea, width, height);
    size(wake, endWidth, endHeight);
    onScroll();
  }

  // The compass and the tide share the same vanishing point. Each contour
  // is sampled once, then bent from a wave into a ring and back into a line.
  function drawSea(ctx, w, h, p, returning = false) {
    const dive = returning ? 0 : phaseAt(p, .29, .64);
    const land = returning ? 0 : phaseAt(p, .73, 1);
    const time = returning ? p * 3 : clock;
    const rows = lightDevice || w < 700 ? 42 : 84;
    const samples = w < 700 ? 88 : 144;
    const cx = w * .5;
    const cy = h * .5;
    const shift = returning ? 0 : lean * (1 - dive);
    ctx.clearRect(0, 0, w, h);
    if (!returning && dive < 1) {
      ctx.save();
      ctx.translate(cx, h * .59);
      ctx.rotate(.045 * time + p * 2);
      ctx.strokeStyle = ink;
      ctx.globalAlpha = .5 * (1 - dive);
      ctx.lineWidth = 1;
      ctx.beginPath();
      for (let i = 0; i < 168; i++) {
        const a = i * tau / 168;
        const r = radius + 9;
        const length = i % 14 ? 4 : 15;
        ctx.moveTo(Math.cos(a) * r, Math.sin(a) * r);
        ctx.lineTo(Math.cos(a) * (r + length), Math.sin(a) * (r + length));
      }
      ctx.stroke();
      ctx.restore();
    }

    const horizonY = returning ? .86 - p * .085 : .66;
    ctx.fillStyle = ink;
    ctx.strokeStyle = paper;
    ctx.lineJoin = 'round';
    for (let i = 0; i < rows; i++) {
      const z = i / (rows - 1);
      const depth = z * z;
      const t = z * 7 + time * .74;
      const r = Math.min(w, h) * .265 + depth * Math.hypot(w, h) * .54;
      const bend = .24 * Math.sin(t * .7) + p * 3.8;
      const drift = Math.sin(t * .52) * z * w * .075;
      ctx.beginPath();
      for (let j = 0; j <= samples; j++) {
        const u = j / samples;
        const x = u - .5;
        const side = Math.abs(x * 2);
        const swell = Math.sin(10 * x + t + shift) * .078 +
          Math.sin(19 * x - t * .63) * .048 + Math.cos(x * 6 - t * .48) * .074;
        const ridge = side * (swell - .175) * (1 - z) + .018 * Math.sin(t + x * 8);
        let y = h * (horizonY + depth * .49 + ridge * (returning ? .29 : 1));
        let px = w * u;
        if (dive > 0) {
          const a = tau * u + bend;
          const ripple = 1 + .095 * Math.sin(3 * a + t) + .058 * Math.cos(5 * a - t);
          px = mix(px, cx + drift + r * ripple * Math.sin(a), dive);
          y = mix(y, cy + r * ripple * Math.cos(a), dive);
          px = mix(px, w * u, land);
          y = mix(y, h * (.31 + z * .48 + .065 * Math.sin(t + u * tau)), land);
        }
        ctx.lineTo(px, y);
      }
      // Fill the silhouette once. The remaining lines engrave the surface.
      if (!dive && i === 0) {
        ctx.lineTo(w + 2, h + 2);
        ctx.lineTo(-2, h + 2);
        ctx.globalAlpha = 1;
        ctx.fill();
        continue;
      }
      ctx.lineWidth = .65 + depth * 1.6;
      ctx.globalAlpha = (.18 + .74 * Math.pow(.5 + .5 * Math.cos(t * 2.8), 2)) *
        (1 - phaseAt(z, .42, .69) * (1 - dive)) * (1 - land);
      ctx.stroke();
    }
    ctx.globalAlpha = 1;
    if (returning) return;

    // Keep the type and controls clear as the contours sweep past.
    if (dive > 0) {
      const unit = Math.min(w, h);
      const shade = ctx.createRadialGradient(cx, cy, unit * .18, cx, cy, unit * .34);
      shade.addColorStop(0, ink);
      shade.addColorStop(1, 'transparent');
      ctx.globalAlpha = dive;
      ctx.fillStyle = shade;
      ctx.fillRect(0, 0, w, h);
    }
    const foot = ctx.createLinearGradient(0, h * .79, 0, h * .91);
    foot.addColorStop(0, 'transparent');
    foot.addColorStop(1, ink);
    ctx.globalAlpha = 1;
    ctx.fillStyle = foot;
    ctx.fillRect(0, h * .79, w, h * .21);
    if (!land) return;

    // Split the timeline into the two weeks. The first seven markers remain lit.
    const spacing = Math.min(w / 18, h / 13);
    ctx.fillStyle = paper;
    for (let i = 0; i < 14; i++) {
      const offset = (i - 6.5 + (i < 7 ? -.35 : .35)) * (rtl ? -1 : 1);
      const progress = phaseAt(land, i * .035, .54 + i * .035);
      ctx.globalAlpha = progress * (i < 7 ? 1 : .35);
      ctx.fillRect(cx + offset * spacing - 1, h * .77, 2, -spacing * .75 * progress);
    }
    ctx.globalAlpha = 1;
  }

  const planBounds = plan.querySelector('.tasks');
  const clockFace = document.querySelector('.clock-demo');
  const scoreArea = chart.querySelector('.score-area');
  const nav = document.querySelector('.nav');
  const pages = dayPicker.querySelectorAll('.page-grid path');
  const strips = clockFace.querySelectorAll('.dial-strips path');
  const achievements = [...document.querySelectorAll('.achievements .resource-list > div')];
  const mix = (a, b, t) => a + (b - a) * t;
  const phaseAt = (value, start, end) => ease(clamp((value - start) / (end - start)));

  // Unfold the seven curves on each side of the spine into the seven day columns.
  let previousWeek;
  function unfoldWeek(progress) {
    if (previousWeek === progress) return;
    previousWeek = progress;
    dayPicker.style.setProperty('--paper', 1 - phaseAt(progress, .8, 1));
    dayPicker.style.setProperty('--days', .3 + .7 * phaseAt(progress, .62, .96));
    if (progress === 1) return;
    pages.forEach((path, i) => {
      const t = phaseAt(progress, i * .025, .81 + i * .025);
      const left = (rtl ? 6 - i : i) * 100 + 2;
      const y = mix(90 - i * 6, 0, t);
      const x = mix(350, left + 48, t);
      const l = mix(27 + i * 16, left, t);
      const r = mix(673 - i * 16, left + 96, t);
      const bend = (1 - t) * (65 + 6 * i);
      const shape = 'M' + l + ' ' + y + ' Q' + (l+x)/2 + ' ' + (y-bend) + ' ' + x + ' ' + y +
        ' Q' + (r+x)/2 + ' ' + (y-bend) + ' ' + r + ' ' + y + 'V100H' + l + 'Z';
      path.setAttribute('d', shape);
    });
  }

  // Bend the straight marks into seven contiguous sectors of the minute hand's track.
  let previousDial;
  function windDial(progress) {
    if (previousDial === progress) return;
    previousDial = progress;
    const blend = phaseAt(progress, .43, .76);
    clockFace.style.setProperty('--dial', blend);
    dialProgress = phaseAt(progress, .36, 1);
    planned.setAttribute('stroke-dasharray', (45 * dialProgress) + ' 60');
    logged.setAttribute('stroke-dasharray', (time.valueAsNumber * dialProgress) + ' 60');
    strips.forEach((strip, i) => {
      strip.style.opacity = 1 - blend;
      if (blend === 1) return;
      const t = phaseAt(progress, 0, .6);
      let path = '';
      for (let k = 0; k <= 8; k++) {
        const u = (i + .05 + k * .1125) / strips.length;
        const angle = u * Math.PI * 2;
        const x = mix(18 + 264 * u, 150 + 120 * Math.sin(angle), t);
        const y = mix(150, 150 - 120 * Math.cos(angle), t);
        path += (k ? 'L' : 'M') + (rtl ? 300 - x : x) + ' ' + y;
      }
      strip.setAttribute('d', path);
    });
  }

  // Three quarter-circle Béziers open into the three intervals between exams.
  const arc = [240, 16, 288, 16, 327, 55, 327, 103, 327, 151, 288, 190, 240, 190, 192, 190, 153, 151, 153, 103];
  const curve = [60, 160, 110, 160, 130, 91, 180, 91, 230, 91, 250, 139, 300, 139, 350, 139, 370, 22, 420, 22];
  selectScore(scores.length - 1);
  let previousChart;
  function unwindChart(progress) {
    if (previousChart === progress) return;
    previousChart = progress;
    const t = phaseAt(progress, .06, .94);
    const coords = arc.map((value, i) => mix(value, curve[i], t));
    const path = 'M' + coords.slice(0, 2).join(' ') + 'C' + coords.slice(2).join(' ');
    line.setAttribute('d', path);
    scoreArea.setAttribute('d', path + 'V205H' + coords[0] + 'Z');
    scoreArea.style.opacity = phaseAt(t, .7, 1);
    points.forEach((point, i) => {
      point.setAttribute('cx', coords[i * 6]);
      point.setAttribute('cy', coords[i * 6 + 1]);
    });
    cursor.style.opacity = phaseAt(t, .92, 1);
  }

  const resources = [...document.querySelectorAll('.resources details')];
  const strokes = document.querySelectorAll('.resource-drawing path');
  function illustrateResource(active) {
    strokes.forEach((stroke, i) => {
      const x = (i - 20) / 20;
      const amplitude = [
        .85 - .55 * Math.abs(x) - .2 * Math.cos(x * 5),
        .12 + .8 * ((i % 10) / 10),
        .1 + .88 * Math.abs(Math.sin(i * 1.7) * Math.cos(i * .24))
      ];
      stroke.style.setProperty('--amplitude', amplitude[active] ?? .05);
      stroke.style.setProperty('--angle', active === 0 ? x * 24 + 'deg' : '0deg');
      stroke.style.transitionDelay = Math.abs(i - 20) * 9 + 'ms';
    });
  }
  resources.forEach((item, i) => item.addEventListener('toggle', () => {
    illustrateResource(item.open ? i : resources.findIndex(other => other.open));
    onScroll();
  }));
  illustrateResource(0);

  let activeChapter = -1;
  function scrollStep() {
    const height = innerHeight;
    const top = nav.offsetHeight;
    const positions = chapters.map(chapter => chapter.getBoundingClientRect().top);
    const start = voyage.getBoundingClientRect().top;
    const rows = planBounds.getBoundingClientRect();
    const week = dayPicker.getBoundingClientRect();
    const records = achievements.map(item => item.getBoundingClientRect());
    const dialBox = clockFace.getBoundingClientRect();
    const graph = chart.getBoundingClientRect();
    const end = closing.getBoundingClientRect();
    const current = positions.reduce((index, y, i) => y <= top + Math.max(105, height * .32) ? i : index, 0);
    if (current !== activeChapter) {
      links.forEach((link, i) => {
        if (i === current) link.setAttribute('aria-current', 'location');
        else link.removeAttribute('aria-current');
      });
      activeChapter = current;
    }
    const still = reduced.matches;
    visible = start + travel + horizon.clientHeight > top && start < height;
    position = travel > 0 && !still ? clamp((header - start) / travel) : 0;
    const departure = phaseAt(position, 0, .22);
    const eclipse = phaseAt(position, .07, .285);
    const arrival = phaseAt(position, .37, .65);
    const zoom = Math.hypot(width / 2, horizon.clientHeight * .6) / Math.max(1, radius) + .1;
    sky.style.opacity = 1 - departure;
    sky.style.transform = 'translateY(' + (-90 * departure) + '%) scale(' + (1 + departure * .38) + ')';
    sun.style.transform = 'scale(' + mix(1, zoom, eclipse) + ')';
    ship.style.opacity = 1 - phaseAt(position, .04, .16);
    passage.style.opacity = arrival;
    passage.style.transform = 'scale(' + mix(.15, 1, arrival) + ')';
    const enter = rect => still ? 1 : clamp((height - rect.top) / Math.min(height * .62, rect.height + height * .18));
    positions.forEach((y, i) => {
      const tilt = still ? 0 : phaseAt(y / height, .26, 1);
      stages[i].style.transform = 'perspective(1300px) rotateX(' + tilt * 26 + 'deg) rotateY(' + (rtl ? -1 : 1) * tilt * 14 + 'deg)';
    });
    unfoldWeek(dayPicker.contains(document.activeElement) ? 1 : enter(week));
    plan.style.setProperty('--fold', (1 - ease(enter(rows))) * 44 + 'deg');
    windDial(time === document.activeElement ? 1 : enter(dialBox));
    unwindChart(chart.closest('.review-panel').contains(document.activeElement) ? 1 : enter(graph));
    records.forEach((rect, i) => {
      achievements[i].style.setProperty('--reveal', ease(enter(rect)));
    });
    if (wake && end.top < height && end.bottom > 0) {
      const progress = still ? 1 : phaseAt(height - end.top, 0, Math.min(height, end.height));
      home.style.transform = 'translate(' + ((rtl ? 1 : -1) * (1 - progress) * 32) + 'vw,' +
        (1 - progress) * -10 + 'vh) rotate(' + (1 - progress) * -16 + 'deg)';
      drawSea(wake, endWidth, endHeight, progress, true);
    }
  }

  const stages = chapters.map(chapter => chapter.querySelector('.stage'));
  function requestFrame() {
    if (!frame && !document.hidden) frame = requestAnimationFrame(render);
  }
  function onScroll() {
    dirty = true;
    requestFrame();
  }
  function render(now) {
    frame = 0;
    const changed = dirty;
    if (dirty) scrollStep();
    dirty = false;
    if (!sea || !visible) return;
    const moving = !paused && !reduced.matches && position < 1;
    const dt = now - last;
    if (moving) requestFrame();
    if (!changed && (!moving || dt < (lightDevice || width < 700 ? 32 : 15))) return;
    last = now;
    if (moving) {
      clock += Math.min(dt, 50) * .001;
      lean += (target - lean) * .09;
    }
    const bob = reduced.matches ? 0 : Math.sin(clock * 1.65);
    ship.style.transform = 'translateY(' + bob * 4 + '%) rotate(' + (bob * 5 + lean * 7) + 'deg)';
    drawSea(sea, width, height, position);
  }
  function syncTheme() {
    ink = root.dataset.theme === 'dark' ? '#fff' : '#000';
    paper = ink === '#fff' ? '#000' : '#fff';
    meta.content = paper;
    onScroll();
  }
  function syncMotion() {
    pause.hidden = !sea || reduced.matches;
    pause.classList.toggle('paused', paused);
    pause.setAttribute('aria-label', paused ? pause.dataset.play : pauseLabel);
    resize();
  }
  if (wake) wake.canvas.hidden = false;
  pause.addEventListener('click', () => {
    paused = !paused;
    syncMotion();
  });
  horizon.addEventListener('pointermove', event => {
    if (event.pointerType === 'mouse') target = event.clientX / width * 2 - 1;
  });
  horizon.addEventListener('pointerleave', () => { target = 0; });
  new MutationObserver(syncTheme).observe(root, { attributes: true, attributeFilter: ['data-theme'] });
  reduced.addEventListener('change', syncMotion);
  document.addEventListener('visibilitychange', onScroll);
  document.addEventListener('focusin', onScroll);
  document.addEventListener('focusout', onScroll);
  window.addEventListener('scroll', onScroll, { passive: true });
  window.addEventListener('resize', resize);
  document.fonts.ready.then(resize);
  syncTheme();
  syncMotion();
})();
