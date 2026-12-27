"""Login and cross-page playback controls. Loopback fixtures, no media or external API."""
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

import verify_ui_phase2 as fixture
from ui_navigation import navigate, set_theme
from verify_ui_style_fixes import artwork, settle


VIEWPORTS = ((1440, 900), (390, 844), (320, 640), (730, 800), (731, 800),
             (768, 820), (844, 390), (881, 820), (961, 820), (1024, 768))


def check(page, url, width, theme, capture):
    errors, writes, polls = [], [], []
    metrics = {}
    saving = theme == 'dark'

    def intercept(route):
        path = urlsplit(route.request.url).path
        if path.endswith('/cinema/job'):
            polls.append(path)
            if saving:
                return route.fulfill(json={'code': 0, 'state': 'saving', 'message': '合成任务处理中'})
        if path.endswith('/play'):
            errors.append('unexpected media request')
            return route.abort()
        if route.request.method == 'POST':
            writes.append(path.rsplit('/', 1)[-1])
        artwork(route)

    page.set_default_timeout(12000)
    page.route('**/*', intercept)
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('console', lambda msg: errors.append(msg.text) if msg.type == 'error' else None)
    page.on('response', lambda r: errors.append(r.status) if r.status >= 400 else None)
    page.goto(url + '#cinema')
    page.locator('#token').fill(fixture.TOKEN)
    page.locator('#connect button').click()
    page.locator('.cinema-hero-title').wait_for()
    assert not page.locator('#notice .toast').count()
    set_theme(page, theme)
    settle(page)
    capture('home')
    page.locator('.cinema-hero .button-primary').click()
    episode = page.locator('#cinemaEpisodes button').nth(1)
    episode.click()
    expect(episode).to_have_attribute('aria-pressed', 'true')
    page.locator('#cinemaSmart').click()
    if saving:
        expect(page.locator('#cinemaTaskMessage')).to_contain_text('合成任务处理中')
    else:
        expect(page.locator('#cinemaPreview')).to_be_visible()
    expect(page.locator('.activity-dock')).to_be_visible()
    # Measure after the dock and the dependent footer/notice styles have painted.
    settle(page)
    toast = page.locator('#notice .toast')
    if toast.count():
        metrics['toastGap'] = toast.last.evaluate("""el => {
          const dock = document.querySelector('.activity-dock').getBoundingClientRect();
          return dock.top - el.getBoundingClientRect().bottom;
        }""")
    navigate(page, 'configuration')
    polls_before_return = len(polls)
    row = page.locator('#runtimeCinemaTrigger')
    expect(row).to_be_enabled()
    settle(page)
    capture('configuration')
    trigger = page.locator('.topbar #dock .dock-expand')
    details = page.locator('#dockDetails')
    resume = details.get_by_role('button', name='返回任务')
    expect(trigger).to_have_attribute('aria-expanded', 'false')
    expect(details).to_be_hidden()
    assert page.locator('.activity-dock').count() == 0
    metrics.update(page.locator('.topbar').evaluate("""header => {
      const rect = header.getBoundingClientRect();
      const buttons = [...header.querySelectorAll('a, button')].filter(b => b.offsetWidth);
      const issues = [];
      for (const button of buttons) {
        const box = button.getBoundingClientRect();
        const hit = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
        if (!button.contains(hit) || box.left < 0 || box.right > rect.right + 1 ||
            box.top < 0 || box.bottom > rect.bottom + 1 ||
            button.scrollWidth > button.clientWidth + 1) issues.push(button.className);
      }
      const mark = header.querySelector('.brand').getBoundingClientRect();
      const nav = header.querySelector('.cinema-nav').getBoundingClientRect();
      if (nav.width && nav.left < mark.right) issues.push('brand-overlap');
      const tool = header.querySelector('.dock-expand').getBoundingClientRect();
      if (tool.left < Math.max(nav.right, mark.right)) issues.push('tool-overlap');
      return { issues, toolWidth: tool.width, toolHeight: tool.height,
        overflow: document.documentElement.scrollWidth - innerWidth };
    }"""))
    assert not metrics['issues'] and metrics['overflow'] <= 1, metrics
    assert min(metrics['toolWidth'], metrics['toolHeight']) >= (44 if width <= 881 else 36), metrics
    if width == 1440:
        assert row.evaluate("""e => {
          const r = e.getBoundingClientRect();
          return e.contains(document.elementFromPoint(r.x + r.width/2, r.y + r.height/2));
        }""")
        row.click()
        expect(page.locator('#runtimeCinemaClose')).to_be_visible()
        page.locator('#runtimeCinemaClose').click()
    trigger.focus()
    page.keyboard.press('Enter')
    expect(resume).to_be_visible()
    expect(details).to_contain_text('星际航线')
    expect(details).to_contain_text('保存中' if saving else '播放就绪')
    assert details.evaluate("""e => {
      const r = e.getBoundingClientRect();
      return r.left >= 0 && r.right <= innerWidth && r.bottom <= innerHeight &&
        e.scrollWidth <= e.clientWidth + 1;
    }""")
    capture('expanded')
    page.keyboard.press('Tab')
    expect(resume).to_be_focused()
    page.keyboard.press('Escape')
    expect(trigger).to_be_focused()
    expect(details).to_be_hidden()
    trigger.click()
    expect(details).to_be_visible()
    # Outside the open panel, including narrow screens where it spans the heading.
    page.mouse.click(5, 110)
    expect(details).to_be_hidden()
    if width in (390, 1440):
        page.locator('#integrationSubscriptionsTrigger').click()
        page.locator('#config-rss_url').fill('https://fixture.invalid/unsaved')
        page.locator('#integrationSubscriptionsClose').click()
        trigger.click()
        resume.click()
        page.locator('#confirmDialogCancel').click()
        expect(page).to_have_url(url + '#configuration')
        expect(page.locator('#config-rss_url')).to_have_value('https://fixture.invalid/unsaved')
        expect(resume).to_be_visible()
        saving = False
        resume.click()
        page.locator('#confirmDialogAccept').click()
    else:
        saving = False
        trigger.click()
        resume.click()
    expect(page).to_have_url(url + '#cinema')
    expect(page.locator('#cinemaTaskTitle')).to_contain_text('星际航线')
    expect(page.locator('#cinemaTask')).to_contain_text('j' * 24)
    expect(episode).to_have_attribute('aria-pressed', 'true')
    expect(page.locator('#cinemaPreview')).to_be_visible()
    expect(page.locator('#cinemaPlaybackStatus')).to_be_focused()
    expect(page.locator('#cinemaPlaybackStatus')).to_be_in_viewport()
    expect(page.locator('.activity-dock')).to_be_visible()
    assert not page.locator('#cinemaPlayer').get_attribute('src')
    assert page.evaluate("!JSON.stringify(history.state).includes('星际航线')")
    assert writes.count('add') == 1 and 'replace' not in writes and 'populate' not in writes, writes
    assert len(polls) > polls_before_return > 0
    assert all(path in ('login', 'sources', 'catalogue', 'add') for path in writes), writes
    settle(page)
    bounds = page.locator('.cinema-player-actions').evaluate("""el => {
      const controls = el.getBoundingClientRect();
      const dock = document.querySelector('.activity-dock').getBoundingClientRect();
      const top = document.querySelector('.topbar').getBoundingClientRect().bottom;
      const overlaps = dock.right > controls.left && dock.left < controls.right;
      return {top, bottom: overlaps ? dock.top : innerHeight, y: controls.top, end: controls.bottom};
    }""")
    assert bounds['top'] <= bounds['y'] and bounds['end'] <= bounds['bottom'], bounds
    capture('returned')
    page.evaluate("window.scrollTo({top: document.documentElement.scrollHeight, behavior: 'instant'})")
    settle(page)
    metrics.update(page.locator('.foot').evaluate("""foot => {
      const dock = document.querySelector('.activity-dock').getBoundingClientRect();
      const link = foot.querySelector('#docsLink');
      const rect = link.getBoundingClientRect();
      const hit = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
      const last = Math.max(...Array.from(foot.children, el => el.getBoundingClientRect().bottom));
      return {footerGap: dock.top - last, linkClickable: link.contains(hit)};
    }"""))
    capture('bottom')
    assert metrics['footerGap'] >= 8 and metrics['linkClickable'], metrics
    assert 'toastGap' not in metrics or metrics['toastGap'] >= 8, metrics
    assert not errors, errors
    return {**metrics, 'adds': writes.count('add'), 'polls': len(polls)}


def main():
    out = Path(os.environ['VOD_UI_EVIDENCE'])
    out.mkdir(parents=True, exist_ok=True)
    results = []
    widths = os.environ.get('VOD_UI_WIDTHS', '').split(',')
    with fixture.serve_fixture() as (url, backend), sync_playwright() as pw:
        for engine in os.environ.get('VOD_UI_ENGINES', 'chromium,webkit').split(','):
            browser = getattr(pw, engine).launch()
            for width, height in VIEWPORTS:
                if widths != [''] and str(width) not in widths:
                    continue
                for theme in ('light', 'dark'):
                    page = browser.new_page(viewport={'width': width, 'height': height}, locale='zh-CN',
                                            has_touch=width <= 881, color_scheme=theme, reduced_motion='reduce')

                    def capture(step):
                        # WebKit screenshots inject a style element even with caret='initial'.
                        if engine == 'chromium' and os.environ.get('VOD_UI_CAPTURE') == '1' and width in (320, 390, 1440):
                            page.screenshot(path=out / f'{engine}-{width}-{theme}-{step}.png',
                                            scale='css', caret='initial')

                    try:
                        row = dict(engine=engine, width=width, theme=theme)
                        row.update(check(page, url, width, theme, capture))
                        results.append(row)
                        print(json.dumps(row), flush=True)
                    finally:
                        page.close()
            browser.close()
        assert not backend.failures, backend.failures
    (out / 'tasks.json').write_text(json.dumps(results, indent=2) + '\n')


if __name__ == '__main__':
    main()
