(() => {
  const root = document.documentElement;
  const themeColor = document.querySelector('meta[name="theme-color"]');
  function syncThemeColor() {
    themeColor.content = root.dataset.theme === 'dark' ? '#10192b' : '#ffffff';
  }
  syncThemeColor();
  new MutationObserver(syncThemeColor).observe(root, { attributes: true, attributeFilter: ['data-theme'] });

  const plan = document.querySelector('.app-frame');
  const days = [...plan.querySelectorAll('.days button')];
  const tasks = [...plan.querySelectorAll('input')];
  const topics = [...plan.querySelectorAll('[data-topics]')];
  const output = plan.querySelector('output');
  let selected = days.findIndex(button => button.getAttribute('aria-pressed') === 'true');
  const completed = days.map((_, day) => tasks.map(task => day < selected || (day === selected && task.checked)));

  function updateProgress() {
    const count = completed[selected].filter(Boolean).length;
    const day = days[selected].querySelector('span').textContent;
    const status = window.vtIsRtl()
      ? `${day}، ${count} از ${tasks.length} تکلیف`
      : `${day} · ${count} of ${tasks.length} tasks`;
    output.textContent = window.vtDigits(status);
    plan.style.setProperty('--progress', count / tasks.length);
  }

  days.forEach((button, index) => {
    button.addEventListener('click', () => {
      days[selected].setAttribute('aria-pressed', 'false');
      selected = index;
      button.setAttribute('aria-pressed', 'true');
      tasks.forEach((task, row) => {
        task.checked = completed[selected][row];
        topics[row].textContent = JSON.parse(topics[row].dataset.topics)[selected];
      });
      updateProgress();
    });
  });
  tasks.forEach((task, row) => {
    task.addEventListener('change', () => {
      completed[selected][row] = task.checked;
      updateProgress();
    });
  });
  updateProgress();
})();
