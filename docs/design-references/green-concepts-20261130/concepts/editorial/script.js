const cards = [...document.querySelectorAll('.source-card')];
const statusCopy = {
  unverified: ['未验源', '尚未打开分享确认文件。'],
  checking: ['检查中', '正在读取分享目录……'],
  verified: ['已确认', '文件与当前集数匹配，可以点播。'],
  mismatch: ['不匹配', '目录有文件，但季集与目标不符。'],
  failed: ['点播失败', '源检查阶段没有确认文件，未提交转存。']
};
function setStatus(card, status, message) {
  card.dataset.status = status;
  const chip = card.querySelector('.status-chip');
  const button = card.querySelector('.source-play');
  const verify = card.querySelector('.verify-button');
  const msg = card.querySelector('.source-message');
  const [label, fallback] = statusCopy[status] || statusCopy.unverified;
  chip.className = `status-chip ${status}-chip`;
  chip.innerHTML = `<i></i> ${label}`;
  msg.textContent = message || (status === 'verified' ? '' : fallback);
  if (status === 'verified') {
    button.disabled = false;
    button.classList.add('primary-play');
    verify.textContent = '重新检查';
  } else {
    button.disabled = true;
    button.classList.remove('primary-play');
    verify.textContent = status === 'mismatch' ? '查看原因' : status === 'failed' ? '重新验源' : '检查文件';
  }
}
function inspect(card) {
  const current = card.dataset.status;
  if (current === 'mismatch') { card.querySelector('.source-message').textContent = '分享目录有 24 个文件，但未找到精确的 S01E01。'; return; }
  setStatus(card, 'checking');
  window.setTimeout(() => {
    if (card.dataset.id === '4') setStatus(card, 'failed', '源检查超时：未能读取分享目录。');
    else setStatus(card, 'verified', '已找到：爱你.S01E01.1080p.WEB-DL.mkv');
  }, 650);
}
cards.forEach(card => {
  card.querySelector('.verify-button').addEventListener('click', () => inspect(card));
  card.querySelector('.source-play').addEventListener('click', () => {
    if (card.dataset.status !== 'verified') return;
    card.querySelector('.source-message').textContent = '已提交合成点播任务 · 正在准备播放入口';
    card.querySelector('.source-play').textContent = '任务已提交';
    card.querySelector('.source-play').disabled = true;
  });
});
document.querySelectorAll('.pill').forEach(pill => pill.addEventListener('click', () => {
  pill.parentElement.querySelectorAll('.pill').forEach(other => other.classList.remove('active'));
  pill.classList.add('active');
}));
document.getElementById('smartButton').addEventListener('click', () => {
  const verified = cards.find(card => card.dataset.status === 'verified');
  if (verified) verified.querySelector('.source-play').click();
  else { const first = cards[0]; inspect(first); }
});
document.getElementById('refreshButton').addEventListener('click', (event) => {
  const button = event.currentTarget;
  button.textContent = '正在查找…';
  window.setTimeout(() => {
    button.textContent = '重新查找';
    document.querySelector('.empty-hint p').textContent = '已刷新 4 个候选。未验源的项目仍需检查文件后才能点播。';
  }, 550);
});
document.getElementById('themeToggle').addEventListener('click', () => document.body.classList.toggle('dark'));
