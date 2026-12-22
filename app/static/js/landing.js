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
    const x = points[index].cx.baseVal.value;
    const y = points[index].cy.baseVal.value;
    cursor.style.transform = `translate(${x}px, ${y}px)`;
  }
  scores.forEach((button, i) => {
    button.disabled = false;
    button.addEventListener('click', () => selectScore(i));
  });
  selectScore(scores.length - 1);
  chart.addEventListener('click', event => {
    const rect = chart.getBoundingClientRect();
    const relative = (event.clientX - rect.left) / rect.width;
    scores[Math.min(scores.length - 1, Math.floor(clamp(rtl ? 1 - relative : relative) * scores.length))].click();
  });

  const book = document.querySelector('.orbital-visual');
  const canvas = book.querySelector('canvas');
  const ctx = canvas.getContext('2d');
  const pause = book.querySelector('.motion-control');
  const pauseLabel = pause.getAttribute('aria-label');
  const meta = document.querySelector('meta[name="theme-color"]');
  const closing = document.querySelector('.closing');
  const narrow = matchMedia('(max-width: 700px)');
  const lightDevice = navigator.hardwareConcurrency <= 4 || navigator.deviceMemory <= 2;
  let paused = false;
  let frame = 0;
  let visible = true;
  let scrollPending = true;
  let clock = 0;
  let previous = 0;
  let needsPaint = true;
  let turn = 0;
  let pointer = 0;
  let target = 0;
  let theme;

  function requestFrame() {
    if (!frame && !document.hidden) frame = requestAnimationFrame(render);
  }

  function resizeBook() {
    if (!ctx) return;
    const ratio = Math.min(devicePixelRatio, lightDevice ? 1.25 : 2);
    canvas.width = Math.round(book.clientWidth * ratio);
    canvas.height = Math.round(book.clientHeight * ratio);
    needsPaint = true;
    ctx.setTransform(canvas.width / 640, 0, 0, canvas.height / 540, 0, 0);
    requestFrame();
  }

  // Each half has seven leaves. Project a curved page from its spine to its
  // fore edge, using the same curve for the paper and the printed rulings.
  function drawBook() {
    const dark = theme === 'dark';
    const phase = clock * .001;
    const sweep = .5 - .5 * Math.cos(phase * .86);
    const open = ease(clamp(1 - turn));
    const spread = .5 + .5 * Math.sin(phase * 1.45);
    const flip = ease(clamp(turn * 1.65 + (reduced.matches ? 0 : .21 * spread)));
    const wave = Math.sin(phase * 1.35);
    const ink = dark ? '#fff' : '#000';
    ctx.clearRect(0, 0, 640, 540);
    ctx.save();
    ctx.translate(320, 0);
    ctx.transform(1, pointer * .035, 0, 1, 0, 0);
    ctx.lineJoin = 'round';
    for (const side of [-1, 1]) {
      ctx.save();
      ctx.scale(side, 1);
      const tilt = side * pointer;
      for (let page = 0; page < 7; page++) {
        const f = page / 6;
        const lift = f * (open * 88 + 11) + f * (Math.sin(phase * 1.65 + f * 3 + side) * 11 + tilt * 16);
        const width = 294 - f * (open * 68 + 7) + tilt * 8;
        const edge = 450 - lift;
        const curl = 54 + lift * .66 + (wave * 12 + tilt * 16) * f;
        const depth = 96 + 17 * f;
        // The narrow rear edge and the broad front edge share a vanishing point.
        function curve(z, reverse) {
          const x = width * (1 - .22 * z);
          const y = edge - z * depth;
          const spine = 468 - z * 130 - 3 * page;
          if (reverse) {
            ctx.lineTo(x, y);
            ctx.bezierCurveTo(x * .70, y - 10, x * .26, spine - curl, 0, spine);
          } else {
            ctx.moveTo(0, spine);
            ctx.bezierCurveTo(x * .26, spine - curl, x * .70, y - 10, x, y);
          }
        }
        const shade = ctx.createLinearGradient(0, 0, width, 0);
        shade.addColorStop(0, dark ? '#090909' : '#222');
        shade.addColorStop(.21, `hsl(0 0% ${(dark ? 9 : 18) + f * 22}%)`);
        shade.addColorStop(.77, `hsl(0 0% ${(dark ? 20 : 32) + f * 31}%)`);
        shade.addColorStop(1, dark ? '#ddd' : '#f5f5f5');
        ctx.fillStyle = shade;
        ctx.strokeStyle = ink;
        ctx.lineWidth = 1.25;
        ctx.beginPath();
        curve(0, false);
        curve(1, true);
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
        const lines = page === 6 ? 14 : 6;
        ctx.beginPath();
        for (let j = 1; j < lines; j++) curve(j / lines, false);
        ctx.strokeStyle = '#ffffff99';
        ctx.lineWidth = .86;
        ctx.stroke();

        if (page === 6) {
          ctx.beginPath();
          for (let k = 1; k < 18; k++) {
            const t = k / 18;
            const x = width * (3 * (1 - t) ** 2 * t * .26 + 3 * (1 - t) * t * t * .70 + t ** 3);
            const y = 450 - 3 * (1 - t) ** 2 * t * curl - t * t * (3 - 2 * t) * lift - 30 * (1 - t) * t * t;
            ctx.moveTo(x, y);
            ctx.lineTo(x * .78, y - 130 + (130 - depth) * t * t * (3 - 2 * t));
          }
          ctx.strokeStyle = '#ffffff88';
          ctx.stroke();
        }
      }
      ctx.restore();
    }

    // A curling leaf travels over the binding. Its two edges follow the same
    // changing angle, with a shorter radius along the far edge.
    if (flip > .001 && flip < .999) {
      ctx.save();
      ctx.scale(rtl ? -1 : 1, 1);
      const bend = Math.sin(flip * Math.PI);
      const side = Math.cos(flip * Math.PI);
      const height = 97 + 60 * bend;
      const paper = ctx.createLinearGradient(0, 425, 0, 195);
      paper.addColorStop(0, '#383838');
      paper.addColorStop(.7, dark ? '#bbb' : '#b0b0b0');
      paper.addColorStop(1, '#fff');
      const leaf = (z, back) => {
        const radius = 218 - 48 * z;
        const y = 450 - z * 130;
        const end = y - height + 17 * z;
        const x = radius * side;
        const control = radius * (.26 * side + .28 * bend);
        if (back) {
          ctx.lineTo(x, end);
          ctx.bezierCurveTo(x * .7 + bend * 18, end - 10, control, y - height - 23, 0, y);
        } else {
          ctx.moveTo(0, y);
          ctx.bezierCurveTo(control, y - height - 23, x * .7 + bend * 18, end - 10, x, end);
        }
      };
      ctx.beginPath();
      leaf(0, false);
      leaf(1, true);
      ctx.closePath();
      ctx.globalAlpha = Math.min(1, flip * 18, (1 - flip) * 18);
      ctx.fillStyle = paper;
      ctx.fill();
      ctx.lineWidth = 1;
      ctx.strokeStyle = ink;
      ctx.stroke();
      ctx.beginPath();
      for (let k = 1; k < 14; k++) leaf(k / 14, false);
      ctx.strokeStyle = '#ffffffac';
      ctx.stroke();
      ctx.restore();
    }

    // One point crosses the fourteen day marks. On scroll it retraces the arc.
    const position = clamp(sweep * (1 - turn) + turn);
    const a = Math.PI * (rtl ? 2 - position : 1 + position);
    const x = Math.cos(a) * 250;
    const y = 274 + Math.sin(a) * 250;
    ctx.translate(x, y);
    ctx.fillStyle = ink;
    ctx.beginPath();
    for (let i = 0; i < 8; i++) {
      const r = i % 2 ? 3.2 : 14;
      ctx.lineTo(Math.cos(i * Math.PI / 4) * r, Math.sin(i * Math.PI / 4) * r);
    }
    ctx.closePath();
    ctx.fill();
    ctx.restore();
    if (!book.classList.contains('painted')) book.classList.add('painted');
  }

  function syncMotion() {
    pause.hidden = reduced.matches || !ctx;
    pause.setAttribute('aria-label', paused ? pause.dataset.play : pauseLabel);
    pause.classList.toggle('paused', paused);
    previous = 0;
    needsPaint = true;
    scrollPending = true;
    requestFrame();
  }
  function syncTheme() {
    theme = root.dataset.theme;
    needsPaint = true;
    meta.content = theme === 'dark' ? '#000000' : '#ffffff';
    requestFrame();
  }
  new MutationObserver(syncTheme).observe(root, { attributes: true, attributeFilter: ['data-theme'] });
  syncTheme();
  pause.addEventListener('click', () => {
    paused = !paused;
    syncMotion();
  });
  reduced.addEventListener('change', syncMotion);
  book.addEventListener('pointermove', event => {
    if (event.pointerType !== 'mouse' || reduced.matches || paused) return;
    const bounds = book.getBoundingClientRect();
    target = 2 * (event.clientX - bounds.left) / bounds.width - 1;
  });
  book.addEventListener('pointerleave', () => { target = 0; });
  if ('IntersectionObserver' in window) {
    new IntersectionObserver(([entry]) => {
      visible = entry.isIntersecting;
      needsPaint = true;
      previous = 0;
      requestFrame();
    }).observe(book);
  }
  const planBounds = plan.querySelector('.tasks');
  const clockFace = document.querySelector('.clock-demo');
  const scoreArea = chart.querySelector('.score-area');
  const index = document.querySelector('.hero-index');
  const hero = document.querySelector('.hero');
  const nav = document.querySelector('.nav');
  let activeChapter = -1;
  function scrollStep() {
    const height = innerHeight;
    const top = nav.offsetHeight;
    const positions = chapters.map(chapter => chapter.getBoundingClientRect().top);
    const art = book.getBoundingClientRect();
    const heroBox = hero.getBoundingClientRect();
    const rows = planBounds.getBoundingClientRect();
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
    const travel = Math.max(1, heroBox.height - height + top);
    const pinned = innerWidth > 850 && height >= 740;
    if (still) turn = 0;
    else if (!paused) turn = pinned
      ? clamp((top - heroBox.top) / (travel + art.height * .56))
      : clamp((top - art.top + art.height * .35) / art.height);
    book.style.setProperty('--turn', turn);
    book.style.setProperty('--sweep', (turn * (rtl ? -68 : 68)) + 'deg');
    index.style.setProperty('--index', still ? 1 : Math.min(1, .5 + turn));
    const enter = rect => still ? 1 : ease(clamp((height - rect.top) / Math.min(height * .76, rect.height * .9 + height * .12)));
    plan.style.setProperty('--fold', (1 - enter(rows)) * 55 + 'deg');
    dialProgress = enter(dialBox);
    planned.setAttribute('stroke-dasharray', (45 * dialProgress) + ' 60');
    logged.setAttribute('stroke-dasharray', (time.valueAsNumber * dialProgress) + ' 60');
    const progress = enter(graph);
    line.style.strokeDashoffset = 1 - progress;
    scoreArea.style.opacity = progress;
    points.forEach((point, i) => {
      point.style.opacity = clamp((progress - (i + .25) / points.length) * 8);
    });
    cursor.style.opacity = progress;
    closing.style.setProperty('--unfold', .22 + .78 * enter(end));
  }
  function render(now) {
    frame = 0;
    if (scrollPending) {
      scrollStep();
      scrollPending = false;
    }
    if (!ctx || !visible) return;
    const animate = !paused && !reduced.matches;
    if (!animate && !needsPaint) return;
    needsPaint = false;
    const elapsed = previous ? now - previous : 0;
    if (animate && previous && (narrow.matches || lightDevice) && elapsed < 31) {
      requestFrame();
      return;
    }
    previous = now;
    if (animate) clock += Math.min(elapsed, 50);
    if (animate) pointer += (target - pointer) * .1;
    else if (reduced.matches) pointer = 0;
    drawBook();
    if (animate) requestFrame();
  }

  function onScroll() {
    scrollPending = true;
    requestFrame();
  }
  window.addEventListener('scroll', onScroll, { passive: true });
  window.addEventListener('resize', () => {
    resizeBook();
    onScroll();
  });
  document.addEventListener('visibilitychange', syncMotion);
  resizeBook();
  syncMotion();
})();
