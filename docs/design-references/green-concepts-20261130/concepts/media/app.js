const cards = [...document.querySelectorAll('.source-card')];
const episodeButtons = [...document.querySelectorAll('.episode')];
const filters = [...document.querySelectorAll('.filter')];
const toast = document.querySelector('#toast');
const dialog = document.querySelector('#play-dialog');
const dialogTitle = document.querySelector('#dialog-title');
const dialogCopy = document.querySelector('#dialog-copy');
const dialogSteps = document.querySelector('#dialog-steps');

let selectedEpisode = 1;
let toastTimer;
let playbackTimer;
const verifiedFor = new Set();
const attempts = new Map();
const initialStatus = {
  1: { a: 'unchecked', b: 'ready', c: 'rejected' },
  2: { a: 'unchecked', b: 'rejected', c: 'ready' },
  3: { a: 'unchecked', b: 'rejected', c: 'ready' },
};

function cardStatus(card) {
  const id = card.dataset.id;
  return verifiedFor.has(`${selectedEpisode}:${id}`)
    ? 'ready'
    : initialStatus[selectedEpisode][id];
}

function statusLabel(status, id, episode) {
  if (status === 'unchecked') return ['尚未核验', '目录和集数尚未检查', '?'];
  if (status === 'ready') return ['可点播', `已确认：第 1 季 · 第 ${episode} 集`, '✓'];
  if (id === 'a' && (attempts.get(`${episode}:a`) || 0) === 1) {
    return ['暂时不可核验', '目录未完整返回，尚不能判断是否有源', '…'];
  }
  const found = id === 'c' && episode > 1 ? episode : id === 'c' ? 3 : 1;
  return ['不匹配', `不匹配：分享内找到第 ${found} 集`, '!'];
}

function updateCard(card) {
  const id = card.dataset.id;
  const status = cardStatus(card);
  const [label, message, mark] = statusLabel(status, id, selectedEpisode);
  const candidateEpisode = id === 'b' && status !== 'ready'
    ? 1
    : id === 'c' && status === 'rejected' && selectedEpisode === 1
      ? 3
      : selectedEpisode;
  card.querySelector('.file-name').textContent = id === 'b'
    ? `爱你_S01E${String(candidateEpisode).padStart(2, '0')}_${status === 'ready' ? '正片' : '其他集'}_1080P.mp4`
    : `爱你.S01E${String(candidateEpisode).padStart(2, '0')}.${id === 'c' ? '2160p' : '1080p'}.WEB-DL.mkv`;
  card.dataset.status = status;
  card.classList.remove('source-unchecked', 'source-ready', 'source-rejected');
  card.classList.add(`source-${status}`);

  const pill = card.querySelector('.state-pill');
  pill.className = `state-pill state-${status}`;
  pill.innerHTML = `<i></i>${label}`;

  const result = card.querySelector('[data-result]');
  result.className = 'source-result';
  if (status === 'ready') result.classList.add('result-ready');
  if (status === 'rejected') result.classList.add('result-rejected');
  result.querySelector('.result-mark').textContent = mark;
  result.lastChild.textContent = ` ${message}`;

  const action = card.querySelector('.source-actions .button');
  if (id === 'a') {
    if (status === 'ready') {
      action.className = 'button button-primary play-source';
      action.textContent = '演示点播';
      action.disabled = false;
    } else {
      action.className = 'button button-quiet verify-source';
      action.textContent = (attempts.get(`${selectedEpisode}:a`) || 0) === 1 ? '再次核验' : '核验此资源';
      action.disabled = false;
    }
  } else if (status === 'ready') {
    action.className = 'button button-primary play-source';
    action.textContent = '演示点播';
    action.disabled = false;
  } else {
    action.className = 'button button-disabled';
    action.textContent = '不能点播';
    action.disabled = true;
  }

  const detail = card.querySelector('.source-details');
  if (id === 'a') {
    detail.children[0].textContent = status === 'ready'
      ? `已确认：作品《爱你》、第 1 季、第 ${selectedEpisode} 集`
      : '分享目录尚未完成核验，不能据搜索标题判断资源可用';
    detail.children[1].textContent = status === 'ready'
      ? '点击“演示点播”只展示假数据流程'
      : '核验失败或未完成时，不会提交转存';
  } else if (id === 'b') {
    detail.children[0].textContent = `匹配依据：作品、季集、视频类型`;
    detail.children[1].textContent = '该“可点播”状态仅属于合成演示';
  } else {
    detail.children[0].textContent = `目标：第 1 季 · 第 ${selectedEpisode} 集`;
    detail.children[1].textContent = `找到：第 1 季 · 第 ${statusLabel(status, id, selectedEpisode)[1].match(/第 (\d+) 集/)?.[1] || selectedEpisode} 集；未提交转存`;
  }
}

function updateFilters() {
  const counts = { all: cards.length, unchecked: 0, ready: 0, rejected: 0 };
  for (const card of cards) counts[cardStatus(card)] += 1;
  for (const filter of filters) {
    const key = filter.dataset.filter;
    const count = filter.querySelector('span');
    if (count) count.textContent = counts[key];
  }
  const good = counts.ready;
  document.querySelector('#available-count').textContent = `${good} 個已確認`;
  document.querySelector('.section-heading h2 span').textContent = String(cards.length).padStart(2, '0');
  const pending = counts.unchecked;
  document.querySelector('#episode-note').textContent = pending
    ? `第 ${selectedEpisode} 集 · ${pending} 个候选待核验，${good} 个已确认`
    : `第 ${selectedEpisode} 集 · ${good} 个候选已确认，其他资源不匹配`;
}

function applyFilter(key) {
  for (const filter of filters) {
    const active = filter.dataset.filter === key;
    filter.classList.toggle('active', active);
    filter.setAttribute('aria-pressed', String(active));
  }
  for (const card of cards) {
    card.hidden = key !== 'all' && cardStatus(card) !== key;
  }
}

function showToast(message) {
  toast.textContent = message;
  toast.classList.add('visible');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.classList.remove('visible'), 2800);
}

function openPlaybackDemo() {
  dialogTitle.textContent = '开始演示点播';
  dialogCopy.textContent = '已核验样例资源。接下来只演示状态变化，不会访问夸克或生成真实播放入口。';
  dialogSteps.innerHTML = '<span class="step-done">文件已核验</span><span>模拟转存</span><span>播放入口</span>';
  dialog.showModal();
  clearTimeout(playbackTimer);
  playbackTimer = setTimeout(() => {
    if (!dialog.open) return;
    dialogTitle.textContent = '演示流程已走完';
    dialogCopy.textContent = '这个状态由本地样例生成，不代表真实转存或播放成功。';
    dialogSteps.innerHTML = '<span class="step-done">样例已核验</span><span class="step-done">演示转存完成</span><span class="step-done">演示入口就绪</span>';
  }, 1100);
}

function verifyCard(card) {
  const key = `${selectedEpisode}:${card.dataset.id}`;
  const attempt = (attempts.get(key) || 0) + 1;
  attempts.set(key, attempt);
  if (attempt === 1) {
    showToast('演示：分享目录未完整返回，状态保持待核验；未提交转存。');
  } else {
    verifiedFor.add(key);
    showToast(`演示：已确认符合第 ${selectedEpisode} 集，现在可继续演示点播。`);
  }
  updateCard(card);
  updateFilters();
  const active = document.querySelector('.filter.active')?.dataset.filter || 'all';
  applyFilter(active);
}

for (const filter of filters) {
  filter.addEventListener('click', () => applyFilter(filter.dataset.filter));
}

for (const button of episodeButtons) {
  button.addEventListener('click', () => {
    selectedEpisode = Number(button.dataset.episode);
    for (const item of episodeButtons) {
      const active = item === button;
      item.classList.toggle('selected', active);
      item.setAttribute('aria-pressed', String(active));
    }
    document.querySelector('#current-episode').textContent = `第 ${selectedEpisode} 集`;
    for (const card of cards) updateCard(card);
    updateFilters();
    applyFilter('all');
  });
}

document.querySelector('#next-episode').addEventListener('click', () => {
  const next = episodeButtons.find(button => Number(button.dataset.episode) === selectedEpisode + 1);
  if (next) next.click();
});

for (const card of cards) {
  card.querySelector('[data-expand]').addEventListener('click', event => {
    const expanded = card.classList.toggle('expanded');
    card.querySelector('.source-details').hidden = !expanded;
    event.currentTarget.setAttribute('aria-expanded', String(expanded));
  });
  card.addEventListener('click', event => {
    if (event.target.closest('.verify-source')) verifyCard(card);
    if (event.target.closest('.play-source')) openPlaybackDemo();
  });
}

document.querySelector('#refresh-sources').addEventListener('click', () => {
  showToast('演示：重新查找会刷新候选列表；没有请求真实搜索服务。');
});

document.querySelector('#reset-demo').addEventListener('click', () => {
  selectedEpisode = 1;
  verifiedFor.clear();
  attempts.clear();
  episodeButtons[0].click();
  applyFilter('all');
  showToast('已重置所有合成候选状态。');
});

document.querySelector('#close-dialog').addEventListener('click', () => dialog.close());
document.querySelectorAll('[data-demo-link]').forEach(link => {
  link.addEventListener('click', event => {
    event.preventDefault();
    showToast('这个原型只演示影院页面。');
  });
});

for (const card of cards) updateCard(card);
updateFilters();
