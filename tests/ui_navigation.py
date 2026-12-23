"""Use the current shell's visible controls in synthetic browser checks."""
from playwright.sync_api import expect


def menu(page):
    toggle = page.locator('#mobileNavToggle')
    if toggle.get_attribute('aria-expanded') != 'true':
        toggle.click()
    panel = page.locator('#' + toggle.get_attribute('aria-controls'))
    expect(panel).to_be_visible()
    return panel


def navigate(page, tab):
    if page.locator('#panel-' + tab).is_visible():
        return
    direct = page.locator('#tab-' + tab)
    if direct.is_visible() and not direct.evaluate('e => Boolean(e.closest("[inert]"))'):
        direct.click()
    else:
        panel = menu(page)
        if tab == 'cinema':
            panel.get_by_role('button', name='今日', exact=True).click()
        elif panel.get_attribute('id') == 'launcherPanel':
            label = direct.locator('.rail-page-title').text_content()
            panel.get_by_role('button', name=label, exact=True).click()
        else:
            direct.click()
    expect(page.locator('#panel-' + tab)).to_be_visible()
    expect(page.locator('#mobileNavToggle')).to_have_attribute('aria-expanded', 'false')


def cinema_section(page, section):
    navigate(page, 'cinema')
    back = page.locator('#cinemaBackToLibrary')
    if back.is_visible():
        back.click()
    label = {'today': '今日', 'library': '片库', 'discover': '发现', 'following': '追更'}[section]
    desktop = page.locator('.topbar .cinema-nav').get_by_role('button', name=label, exact=True)
    bottom = page.locator('.mobile-bottom').get_by_role('button', name=label, exact=True)
    if desktop.is_visible():
        desktop.click()
    elif bottom.is_visible():
        bottom.click()
    else:
        menu(page).get_by_role('button', name=label, exact=True).click()
    expect(page.locator('.cinema-hero' if section == 'today' else '.cinema-browse-header')).to_be_visible()


def set_theme(page, theme):
    if page.locator('html').get_attribute('data-theme') != theme:
        toggle = page.locator('#themeToggle')
        if toggle.is_visible():
            toggle.click()
        else:
            panel = menu(page)
            label = '浅色主题' if theme == 'light' else '深色主题'
            panel.get_by_role('button', name=label, exact=True).click()
            page.locator('#mobileNavClose').click()
    expect(page.locator('html')).to_have_attribute('data-theme', theme)
