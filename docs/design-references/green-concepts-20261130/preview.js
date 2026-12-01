const concepts = {
  editorial: {
    title: '选片简报',
    description: '把作品范围、候选和验源结论放在同一条阅读线上。',
    path: './concepts/editorial/index.html',
    frameTitle: '选片简报交互概念',
  },
  ops: {
    title: '验源操作台',
    description: '把搜索、核对、转存和播放串成有明确门槛的阶段流程。',
    path: './concepts/ops/index.html',
    frameTitle: '验源操作台交互概念',
  },
  media: {
    title: '片场详情',
    description: '作品与季集先行，候选状态、文件匹配和点播动作贴近内容。',
    path: './concepts/media/index.html',
    frameTitle: '片场详情交互概念',
  },
};

const tabs = [...document.querySelectorAll('[data-concept]')];
const frame = document.querySelector('#conceptFrame');
const title = document.querySelector('#activeTitle');
const description = document.querySelector('#activeDescription');
const openStandalone = document.querySelector('#openStandalone');

function selectConcept(key, updateHash = true) {
  const concept = concepts[key] || concepts.editorial;
  for (const tab of tabs) {
    const active = tab.dataset.concept === key;
    tab.classList.toggle('active', active);
    tab.setAttribute('aria-selected', String(active));
    tab.tabIndex = active ? 0 : -1;
  }
  frame.src = concept.path;
  frame.title = concept.frameTitle;
  title.textContent = concept.title;
  description.textContent = concept.description;
  openStandalone.href = concept.path;
  if (updateHash) history.replaceState(null, '', `#${key}`);
}

for (const tab of tabs) {
  tab.addEventListener('click', () => selectConcept(tab.dataset.concept));
  tab.addEventListener('keydown', event => {
    if (!['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
    event.preventDefault();
    const index = tabs.indexOf(tab);
    const offset = event.key === 'ArrowRight' ? 1 : -1;
    const next = tabs[(index + offset + tabs.length) % tabs.length];
    selectConcept(next.dataset.concept);
    next.focus();
  });
}

window.addEventListener('hashchange', () => selectConcept(location.hash.slice(1), false));
selectConcept(location.hash.slice(1) || 'editorial', false);
