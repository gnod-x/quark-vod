/* Shared geometry checks: evaluate in Chromium after fixtures and fonts settle. */
() => {
  const issues = [];
  const visible = element => element.checkVisibility({checkVisibilityCSS: true})
    && !element.closest('[inert]');
  const box = element => element.getBoundingClientRect();
  const describe = element => element.id || `${element.tagName}.${element.className}`;
  const report = (kind, element, detail) => issues.push({kind, element: describe(element), detail});
  const inside = (child, parent) => child.left >= parent.left - 1 && child.right <= parent.right + 1
    && child.top >= parent.top - 1 && child.bottom <= parent.bottom + 1;
  const overlap = (a, b) => Math.min(a.right, b.right) - Math.max(a.left, b.left) > 1
    && Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top) > 1;
  const textBoxes = element => {
    const range = document.createRange();
    range.selectNodeContents(element);
    return [...range.getClientRects()];
  };

  if (document.documentElement.scrollWidth > document.documentElement.clientWidth) {
    report('page-overflow', document.documentElement, document.documentElement.scrollWidth);
  }
  for (const grid of document.querySelectorAll('.cinema-poster-grid')) {
    if (!visible(grid)) continue;
    const cards = [...grid.querySelectorAll('.cinema-poster-card')];
    if (!cards.length) continue;
    const firstRow = cards.filter(card => Math.abs(box(card).top - box(cards[0]).top) < 1);
    const inSearchSheet = Boolean(grid.closest('.search-sheet-dialog'));
    if (inSearchSheet || innerWidth === 320 || innerWidth === 390) {
      const columns = inSearchSheet ? (box(grid).width >= 440 ? 3 : 2) : innerWidth === 320 ? 2 : 3;
      const expected = Math.min(columns, cards.length);
      if (firstRow.length !== expected) report('grid-columns', grid, {actual: firstRow.length, expected});
    }
    cards.forEach((card, index) => {
      for (const other of cards.slice(index + 1)) {
        if (overlap(box(card), box(other))) report('card-overlap', card, describe(other));
      }
      for (const child of card.querySelectorAll('*')) {
        if (visible(child) && !inside(box(child), box(card))) {
          report('card-child-overflow', child, child.textContent.slice(0, 70));
        }
      }
      const visual = card.querySelector('.cinema-poster-visual');
      if (Math.abs(box(visual).height - box(visual).width * 1.5) > 1) {
        report('poster-ratio', visual, {width: box(visual).width, height: box(visual).height});
      }
    });
    for (const card of cards) {
      const first = cards.find(other => Math.abs(box(other).top - box(card).top) < 1);
      for (const selector of ['.cinema-item-title', '.cinema-item-meta']) {
        if (Math.abs(box(card.querySelector(selector)).top - box(first.querySelector(selector)).top) > 1) {
          report('card-row-alignment', card, selector);
        }
      }
    }
  }
  for (const visual of document.querySelectorAll('.cinema-poster-visual, .cinema-poster-frame')) {
    if (!visible(visual)) continue;
    const parts = [...visual.querySelectorAll('.cinema-cover-type > *, .cinema-poster-rating, .cinema-poster-saved')];
    const painted = element => element.matches('small, .cinema-cover-letter') ? textBoxes(element) : [box(element)];
    parts.forEach((part, index) => {
      for (const rect of painted(part)) {
        if (!inside(rect, box(visual))) report('cover-text-clipped', part, part.textContent);
        for (const other of parts.slice(index + 1)) {
          if (painted(other).some(otherRect => overlap(rect, otherRect))) {
            report('poster-content-overlap', part, other.textContent);
          }
        }
      }
    });
  }

  // Ellipsis and line-clamp are intentional only when a complete line fits.
  // All other text in these content/control surfaces must be fully readable.
  const texts = document.querySelectorAll('.cinema-poster-card span, .cinema-poster-card strong, '
    + '.cinema-poster-card small, .cinema-cover-type > *, .chip, #cinemaTitle, #cinemaOverview, button, summary');
  for (const element of texts) {
    if (!visible(element) || !element.textContent.trim() || element.children.length) continue;
    const style = getComputedStyle(element);
    const clamped = Number(style.webkitLineClamp) > 0;
    const ellipsis = style.textOverflow === 'ellipsis' && style.whiteSpace === 'nowrap';
    const rect = box(element);
    if (clamped || ellipsis) {
      if (rect.height + 1 < parseFloat(style.lineHeight)) report('partial-text-line', element, rect.height);
      if (clamped && element.scrollHeight > element.clientHeight + 1
          && Math.abs(rect.height / parseFloat(style.lineHeight) - Math.round(rect.height / parseFloat(style.lineHeight))) > .08) {
        report('partial-clamp-line', element, rect.height);
      }
    } else if (['hidden', 'clip'].includes(style.overflow)
        && (element.scrollWidth > element.clientWidth + 1 || element.scrollHeight > element.clientHeight + 1)) {
      report('text-overflow', element, element.textContent.slice(0, 70));
    }
  }
  const season = document.querySelector('#cinemaSeason');
  const variant = document.querySelector('#cinemaVariant');
  if (season && variant && visible(season) && visible(variant)
      && Math.abs(box(season).top - box(variant).top) > 1) {
    report('season-version-row', season, {seasonTop: box(season).top, variantTop: box(variant).top});
  }

  // Compare controls that occupy the same visual row, not separate wrapped rows.
  for (const selector of ['#cinemaSearch', '.cinema-scope', '.cinema-secondary-actions', '.cinema-source .row-actions', '.cinema-library-tabs']) {
    for (const row of document.querySelectorAll(selector)) {
      const controls = [...row.querySelectorAll('button, input, select, summary')].filter(visible);
      controls.forEach((control, index) => {
        const a = box(control);
        for (const other of controls.slice(index + 1)) {
          const b = box(other);
          if (Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top) > Math.min(a.height, b.height) / 2
              && Math.abs((a.top + a.bottom - b.top - b.bottom) / 2) > 1) {
            report('control-row-alignment', control, describe(other));
          }
        }
      });
    }
  }
  return issues;
}
