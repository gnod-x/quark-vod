// Read rendered heights so wrapped controls and touch layouts keep the first row visible.
export function scrollToListStart(content: HTMLElement | null, controls: HTMLElement | null) {
  if (!content || !controls) return;
  const header = document.querySelector('.topbar')?.getBoundingClientRect().bottom || 0;
  const stuck = getComputedStyle(controls).position === 'sticky';
  const inset = header + (stuck ? controls.getBoundingClientRect().height : 0) + 12;
  window.scrollTo({ top: Math.max(0, window.scrollY + content.getBoundingClientRect().top - inset), behavior: 'instant' });
}
