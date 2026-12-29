"""Drives the whole UI in a phone-sized Chromium against the real engine."""
import os
import subprocess
import sys
import time
import urllib.request

from playwright.sync_api import expect, sync_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
SHOTS = os.environ.get('SHOTS', os.path.join(HERE, '..', 'build', 'screens'))
SITE = 'http://127.0.0.1:8801'
os.makedirs(SHOTS, exist_ok=True)
problems = []


def main():
    env = {k: v for k, v in os.environ.items() if 'proxy' not in k.lower()}
    server = subprocess.Popen([sys.executable, os.path.join(HERE, 'devserver.py')], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    try:
        server.stdout.readline()
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open('http://127.0.0.1:8800/index.html', timeout=5)
        import threading
        threading.Thread(target=lambda: [None for _ in server.stdout], daemon=True).start()
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(viewport={'width': 412, 'height': 892}, device_scale_factor=2, is_mobile=True, has_touch=True)
            expect.set_options(timeout=40000)
            page.on('console', lambda m: m.type == 'error' and problems.append(m.text))
            page.on('pageerror', lambda e: problems.append(str(e)))
            run(page)
            browser.close()
    finally:
        server.terminate()
        server.wait(timeout=10)
    if problems:
        raise SystemExit('Console errors:\n' + '\n'.join(problems))
    print('UI: all flows passed')


def shot(page, name):
    time.sleep(0.4)
    page.screenshot(path=os.path.join(SHOTS, name + '.png'))


def no_overflow(page, where):
    wide = page.evaluate('''() => { const m = document.querySelector('main'); return m.scrollWidth - m.clientWidth; }''')
    assert wide <= 1, f'{where}: page scrolls sideways by {wide}px'


def nav(page, name):
    page.click(f'.tabbar [data-arg="{name}"]')


def step(name):
    print('  ·', name, flush=True)


def run(page):
    page.goto('http://127.0.0.1:8800/index.html')
    expect(page.locator('#jobs')).to_contain_text('No jobs yet')

    step('job from the home screen')
    page.fill('#newSites', SITE)
    page.fill('#newLimit', '20')
    page.click('#newRender [data-v="off"]')
    page.click('[data-action="startJob"]')
    expect(page.locator('#jobs .badge.completed')).to_be_visible()
    no_overflow(page, 'home')
    shot(page, '01-home')
    page.click('#jobs [data-action="zipJob"]')
    page.click('#sheetBody [data-arg^="clean|"]')
    expect(page.locator('#sheetBody [data-action="fileSave"]')).to_be_visible()
    page.click('[data-action="fileSave"]')
    assert page.evaluate('window.__delivered')[1].endswith('.zip')
    page.click('[data-action="closeSheet"]')

    step('deep scan, details, export, download by type')
    nav(page, 'tools')
    page.fill('#scanSite', SITE)
    page.fill('#scanPages', '30')
    page.select_option('#scanRender', 'off')
    page.uncheck('#scanArchives')
    page.click('[data-action="startScan"]')
    expect(page.locator('#scanResults')).to_be_visible()
    page.check('#scanTypes input[value="documents"]')
    page.click('#scanDetailsBox summary')
    expect(page.locator('#dList')).to_contain_text('report.pdf')
    page.fill('#dQ', 'story')
    expect(page.locator('#dList')).not_to_contain_text('report.pdf')
    no_overflow(page, 'scan')
    shot(page, '02-scan')
    page.click('[data-action="scanExport"][data-arg="csv"]')
    expect(page.locator('#sheetTitle')).to_contain_text('.csv')
    page.click('[data-action="closeSheet"]')
    page.click('[data-action="downloadTypes"]')
    expect(page.locator('#jobs .badge.completed')).to_have_count(2)

    step('fast grab: form, ZIP and command line')
    nav(page, 'tools')
    page.click('#toolTabs [data-v="grab"]')
    page.fill('#gUrls', '\n'.join(f'{SITE}/story/{n}' for n in range(1, 8)))
    page.select_option('#gMode', 'fast')
    page.fill('#gBrowsers', '5')
    page.fill('#gTabs', '10')
    page.click('[data-action="grabStart"]')
    expect(page.locator('#gSummary .badge.done')).to_be_visible()
    expect(page.locator('#gSummary')).to_contain_text('7 of 7 pages')
    shot(page, '02b-grab')
    page.click('[data-action="grabExport"]')
    expect(page.locator('#sheetTitle')).to_contain_text('.zip')
    page.click('[data-action="closeSheet"]')
    page.click('[data-tool="grab"] summary:has-text("Command line")')
    page.fill('#gCmd', 'help')
    page.click('[data-action="grabCommand"]')
    expect(page.locator('#gOut')).to_contain_text('grab 8x20')
    no_overflow(page, 'grab')

    step('story extractor')
    nav(page, 'tools')
    page.click('#toolTabs [data-v="stories"]')
    page.fill('#bUrls', SITE + '/list')
    page.fill('#bMin', '20')
    page.select_option('#bRender', 'off')
    page.click('[data-action="bulkStart"]')
    expect(page.locator('#bSummary .badge.done')).to_be_visible()
    expect(page.locator('#bSummary .stats')).to_contain_text('7')
    page.click('#bItemsBox summary')
    expect(page.locator('#bList')).to_contain_text('Story 7 of the river town')
    shot(page, '03-stories')
    page.select_option('#bFmt', 'parquet')
    page.click('[data-action="bulkExport"]')
    expect(page.locator('#sheetTitle')).to_contain_text('.parquet')
    page.click('[data-action="closeSheet"]')
    no_overflow(page, 'stories')

    step('links only, then extract them')
    page.check('#bLinks')
    expect(page.locator('[data-action="bulkStart"]')).to_have_text('Collect links only')
    page.click('[data-action="bulkStart"]')
    expect(page.locator('#bExtractNow')).to_be_visible()
    expect(page.locator('#bSummary')).to_contain_text('links collected')
    expect(page.locator('#bSummary')).to_contain_text('stories are not opened')
    shot(page, '03b-links-only')
    page.click('#bExtractNow')
    expect(page.locator('#bExtractNow')).to_be_hidden()
    expect(page.locator('#bSummary .badge.done')).to_be_visible()

    step('import a file too large for the text box')
    rows = ''.join(f'{SITE}/story/{n % 7 + 1}?copy={n},{SITE}/list,pending,Imported story {n},,,\n' for n in range(8000))
    page.set_input_files('input[data-fill="bUrls"]', files=[{
        'name': 'stories.csv', 'mimeType': 'text/csv',
        'buffer': ('url,list_url,status,title,subtitle,published,author\n' + rows).encode()}])
    expect(page.locator('#bFileName')).to_contain_text('is ready')
    page.click('[data-action="bulkStart"]')
    expect(page.locator('#bSummary .stats')).to_contain_text('8,000')
    page.click('[data-action="clearImport"]')
    page.uncheck('#bLinks')
    expect(page.locator('#bFile')).to_be_hidden()

    step('inspect, sitemap, screenshot')
    page.click('#toolTabs [data-v="inspect"]')
    page.fill('#iUrl', SITE + '/story/2')
    page.select_option('#iRender', 'off')
    page.click('[data-action="inspect"]')
    expect(page.locator('#iResult .preview')).to_contain_text('river town')
    shot(page, '04-inspect')
    page.fill('#iUrl', SITE)
    page.click('[data-action="sitemap"]')
    expect(page.locator('#iResult')).to_contain_text('/story/7')
    page.fill('#iUrl', SITE + '/story/3')
    page.click('[data-action="capture"][data-arg="png"]')
    expect(page.locator('#iResult')).to_contain_text('Saved to Library')

    step('library preview')
    nav(page, 'library')
    expect(page.locator('#tree .folder').first).to_be_visible()
    page.fill('#libFind', '.md')
    page.locator('#tree .file').first.click()
    expect(page.locator('#sheetBody .preview').first).to_be_visible()
    shot(page, '05-preview')
    page.click('[data-action="viewMode"][data-arg="split"]')
    expect(page.locator('#sheetBody .split .preview')).to_have_count(2)
    page.click('[data-action="closeSheet"]')
    page.fill('#libFind', '')
    no_overflow(page, 'library')
    shot(page, '06-library')

    step('network: import, connect through a proxy, disconnect')
    nav(page, 'network')
    page.click('details[data-provider="proxy"] summary')
    page.fill('#imp-proxy', 'http://127.0.0.1:8802 | IN | local\nnot a proxy')
    page.click('[data-action="importCfg"][data-arg="proxy"]')
    expect(page.locator('details[data-provider="proxy"]')).to_contain_text('local')
    page.click('details[data-provider="proxy"] [data-action="connect"]')
    expect(page.locator('#netStatus .badge.connected')).to_be_visible()
    expect(page.locator('#netchip')).to_contain_text('proxy')
    no_overflow(page, 'network')
    shot(page, '07-network')
    page.click('#netStatus [data-arg="test"]')
    page.click('#netStatus [data-arg="disconnect"]')
    expect(page.locator('#netchip')).to_contain_text('Direct')
    page.click('details[data-provider="wireguard"] summary')
    page.click('[data-action="importCfg"][data-arg="wireguard"]')
    expect(page.locator('#toast.bad')).to_be_visible()

    step('every settings page, saving, themes')
    nav(page, 'settings')
    shot(page, '08-settings')
    for name in ('appearance', 'engine', 'performance', 'checks', 'output', 'storage', 'network', 'notify', 'background', 'privacy', 'logs', 'about', 'danger'):
        page.click(f'#settingsMenu [data-arg="{name}"]')
        expect(page.locator(f'[data-page="{name}"]')).to_be_visible()
        no_overflow(page, name)
        if name == 'performance':
            page.fill('[data-cfg="workers"]', '6')
            page.press('[data-cfg="workers"]', 'Tab')
            expect(page.locator('#toast')).to_contain_text('Saved')
        if name == 'engine':
            page.select_option('[data-cfg="http_client"]', 'requests')
            expect(page.locator('#toast')).to_contain_text('Saved')
        if name == 'logs':
            expect(page.locator('#engines')).to_contain_text('trafilatura')
            expect(page.locator('#engines .kv', has_text='Encryption')).to_contain_text('available')
        if name == 'performance':
            expect(page.locator('#tabInfo')).to_contain_text('Requested pages at once')
        if name == 'checks':
            expect(page.locator('[data-cfg="challenge_ask"]')).not_to_be_checked()
            expect(page.locator('[data-cfg="obey_robots"]')).to_be_checked()
            page.fill('[data-cfg="challenge_wait"]', '5')
            page.press('[data-cfg="challenge_wait"]', 'Tab')
            expect(page.locator('#toast')).to_contain_text('Saved')
            shot(page, '08b-checks')
        if name == 'storage':
            page.fill('#hfKey', 'short')
            page.click('[data-action="keySave"]')
            expect(page.locator('#toast')).to_contain_text('8 characters')
            page.fill('#hfKey', 'my own long passphrase')
            page.click('[data-action="keySave"]')
            expect(page.locator('#toast')).to_contain_text('Encryption key saved')
            expect(page.locator('#keyStatus')).to_contain_text('Key saved')
            shot(page, '08c-storage')
        page.click('#backBtn')
    page.click('#settingsMenu [data-arg="performance"]')
    expect(page.locator('[data-cfg="workers"]')).to_have_value('6')
    page.click('#backBtn')
    page.click('#settingsMenu [data-action="forceQuit"]')
    expect(page.locator('#sheetBody')).to_contain_text('closes the app')
    page.click('[data-action="closeSheet"]')
    page.click('#settingsMenu [data-arg="appearance"]')
    page.click('#themeSeg [data-v="dark"]')
    page.click('#accentSeg [data-v="blue"]')
    shot(page, '09-appearance-dark')
    page.click('#accentSeg [data-v="green"]')
    nav(page, 'home')
    shot(page, '10-home-dark')
    nav(page, 'network')
    shot(page, '11-network-dark')
    nav(page, 'settings')
    page.click('#settingsMenu [data-arg="appearance"]')
    page.click('#sizeSeg [data-v="large"]')
    nav(page, 'home')
    no_overflow(page, 'large text')
    assert page.evaluate('window.__back()') is False

    step('reload keeps theme; reset')
    page.reload()
    expect(page.locator('#jobs .card').first).to_be_visible()
    assert page.evaluate('document.documentElement.dataset.theme') == 'dark'
    nav(page, 'tools')
    page.click('#toolTabs [data-v="stories"]')
    expect(page.locator('#bMin')).to_have_value('20')  # the form is still filled in
    nav(page, 'settings')
    page.click('#settingsMenu [data-arg="danger"]')
    expect(page.locator('#keepToken')).to_be_checked()
    expect(page.locator('#keepKey')).to_be_checked()
    expect(page.locator('#backupFirst')).not_to_be_checked()
    shot(page, '12-delete')
    page.fill('#resetWord', 'RESET')
    page.click('[data-action="reset"]')
    expect(page.locator('#toast')).to_contain_text('deleted')
    nav(page, 'home')
    expect(page.locator('#jobs')).to_contain_text('No jobs yet')


if __name__ == '__main__':
    main()
