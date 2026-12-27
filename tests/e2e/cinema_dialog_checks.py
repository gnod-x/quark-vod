"""Native cinema dialog geometry and focus contracts, using synthetic data only."""
import os
from pathlib import Path


def check_cinema_dialogs(page, inspect, *, width, theme, scenario='chromium'):
    """Starts with an inspected files dialog; leaves the candidate list usable."""
    files = page.locator('#cinemaFiles')
    # On wide viewports the fixture response can settle between the caller's
    # result wait and this helper. Reopen the same stable trigger if React has
    # already completed that transient render.
    if not files.is_visible():
        trigger = page.locator('#cinemaSources').get_by_role('button', name='检查包内文件', exact=True).first
        trigger.wait_for(state='visible')
        if not trigger.is_disabled():
            trigger.click()
    files.wait_for(state='visible')
    assert files.evaluate('(e) => e instanceof HTMLDialogElement && e.open')
    inspect('查包内弹窗')

    def geometry(selector):
        result = page.locator(selector).evaluate('''e => {
          const r = e.getBoundingClientRect();
          return {left:r.left, right:r.right, bottom:r.bottom, width:r.width,
            scroll:e.scrollWidth, client:e.clientWidth, viewport:innerWidth};
        }''')
        assert result['left'] >= -.5 and result['right'] <= result['viewport'] + .5, result
        assert result['scroll'] <= result['client'] + 1, result

    geometry('#cinemaFiles')
    evidence = os.environ.get('VOD_UX_SCREENSHOTS')

    def shot(name):
        if evidence and width == 390 and scenario in ('chromium', 'webkit-iphone'):
            destination = Path(evidence)
            destination.mkdir(parents=True, exist_ok=True)
            # WebKit's top layer can be visible to DOM queries before its first
            # composited frame. Wait for paint rather than capturing stale pixels.
            page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
            page.screenshot(path=str(destination / f'{scenario}-{theme}-{name}.png'),
                            full_page=False, animations='allow', caret='initial', scale='css')

    shot('files')
    page.locator('#cinemaFilesClose').click()
    files.wait_for(state='detached')
    trigger = page.locator('#cinemaSources').get_by_role('button', name='检查包内文件', exact=True).first
    assert trigger.evaluate('e => e === document.activeElement')
    assert '找到 1 个文件' in page.locator('#cinemaSources').inner_text()
    trigger.click()
    files.wait_for(state='visible')
    page.keyboard.press('Escape')
    files.wait_for(state='detached')
    # Escape can close the loading dialog while the trigger is still disabled.
    page.wait_for_function("() => document.activeElement === document.querySelector('#cinemaSources button[aria-label=\"检查包内文件\"]') && !document.activeElement.disabled")
    assert trigger.evaluate('e => e === document.activeElement')
    # A click on the content never dismisses; a click on the backdrop does.
    trigger.click()
    files.wait_for(state='visible')
    page.locator('#cinemaFilesTitle').click()
    assert files.is_visible()
    page.mouse.click(2, 2)
    files.wait_for(state='detached')
    more = page.locator('#cinemaSources .source-more').first
    more.locator('summary').click()
    actions = more.locator('.source-more-actions')
    alignment = actions.locator('button').evaluate_all('''buttons => buttons.map(e => {
      const r=e.getBoundingClientRect(); return {center:r.y+r.height/2, height:r.height};
    })''')
    # TV candidates add a third action. It may wrap below copy/replace while
    # the original pair stays aligned and every button remains unobstructed.
    assert len(alignment) >= 2, alignment
    assert abs(alignment[0]['center'] - alignment[1]['center']) <= 1, alignment
    for button in actions.locator('button').all():
        button.scroll_into_view_if_needed()
        assert button.evaluate('''element => {
          const r = element.getBoundingClientRect();
          const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
          return element === hit || element.contains(hit);
        }'''), button.inner_text()
    assert all(row['height'] >= 44 for row in alignment), alignment
    inspect('候选更多对齐')
    more.scroll_into_view_if_needed()
    shot('more')
    replace = actions.get_by_role('button', name='换用此源', exact=True)
    replace.click()
    replacement = page.locator('#cinemaReplacement')
    replacement.wait_for(state='visible')
    assert replacement.evaluate('(e) => e instanceof HTMLDialogElement && e.open')
    geometry('#cinemaReplacement')
    inspect('换源弹窗')
    shot('replacement')
    page.locator('#cinemaReason').select_option('wrong_audio')
    page.locator('#cinemaReplace').click()
    page.locator('#confirmDialog').wait_for(state='visible')
    assert replacement.is_visible()
    assert '音轨不符' in page.locator('#confirmDialog').inner_text()
    page.locator('#confirmDialogCancel').click()
    page.locator('#confirmDialog').wait_for(state='hidden')
    page.wait_for_function("() => document.activeElement?.id === 'cinemaReplace' && !document.activeElement.disabled")
    assert replacement.is_visible()
    page.keyboard.press('Escape')
    replacement.wait_for(state='detached')
    assert replace.evaluate('e => e === document.activeElement')
    replace.click()
    page.locator('#cinemaReplacementClose').click()
    replacement.wait_for(state='detached')
    assert replace.evaluate('e => e === document.activeElement')
    more.locator('summary').click()
