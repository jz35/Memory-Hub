"""Real browser acceptance for device names and desktop folder UI using synthetic data.

The browser substitutes only the native OS picker result and native drop event;
the page, authentication, project operations and persistence use the real service.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import socket
import tempfile

from playwright.sync_api import expect, sync_playwright

from memory_hub.config import HubConfig
from memory_hub.desktop.service import DesktopService
from memory_hub.storage.store import HubStore


def run():
    output = Path('work/device-folder-ui').resolve()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='fixture-', dir=output) as temporary:
        root = Path(temporary)
        folders = [root / '中文 Project One', root / "Project 'Two'"]
        for folder in folders:
            folder.mkdir()
        config = HubConfig.initialize(root / 'data')
        config.codex_sessions, config.cursor_projects = str(root / 'codex'), str(root / 'cursor')
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            config.port = listener.getsockname()[1]
        config.save()
        with closing(HubStore(config.db_path)) as hub:
            pid = hub.create_project('既有项目', [str(root)])
            hub.add_message(pid, 'session', 'codex', '1', 'user', '用于设备名称验收的人工记录',
                            source='synthetic', position=0)
            hub.db.execute('INSERT INTO device_names VALUES(?,?,0)', (hub.local_device_id, 'Windows 验收机'))
            hub.db.execute('INSERT INTO sync_devices VALUES(?)', ('remote-browser-device',))
            hub.db.execute('INSERT INTO device_names VALUES(?,?,0)', ('remote-browser-device', 'MacBook 验收机'))
        service = DesktopService(config)
        try:
            launch = service.start()
            with sync_playwright() as playwright:
                legacy = Path(os.environ.get('LOCALAPPDATA', '')) / 'ms-playwright/chromium-1243/chrome-win64/chrome.exe'
                executable = os.environ.get('MH_BROWSER_EXECUTABLE') or (str(legacy) if legacy.is_file() else shutil.which('chromium'))
                browser = playwright.chromium.launch(headless=True, **({'executable_path': executable} if executable else {}))
                page = browser.new_page(viewport={'width': 1440, 'height': 1040})
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.add_init_script('window.__foldersToPick=[]; window.pywebview={api:{choose_directories:async()=>window.__foldersToPick}};')
                page.goto(launch)
                page.wait_for_load_state('networkidle')

                def choose(paths):
                    page.evaluate('(paths)=>window.__foldersToPick=paths', [str(p) for p in paths])
                    page.get_by_role('button', name='选择文件夹', exact=True).click()

                def drop(zone, paths=None, error=None):
                    zone.scroll_into_view_if_needed()
                    box = zone.bounding_box()
                    detail = {'x': box['x'] + box['width'] / 2, 'y': box['y'] + box['height'] / 2}
                    detail.update({'error': error} if error else {'paths': [str(p) for p in paths]})
                    page.evaluate('(detail)=>window.dispatchEvent(new CustomEvent("memoryhub:folders",{detail}))', detail)

                def capture(name):
                    page.evaluate('window.scrollTo(0,0)')
                    page.screenshot(path=str(output / name), full_page=True)
                    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth+1')
                    actions = page.locator('.sidebar > .new-project')
                    boxes = [actions.nth(i).bounding_box() for i in range(actions.count())]
                    for i, box in enumerate(boxes):
                        for other in boxes[i+1:]:
                            assert (box['x'] + box['width'] <= other['x'] or other['x'] + other['width'] <= box['x']
                                    or box['y'] + box['height'] <= other['y'] or other['y'] + other['height'] <= box['y']), 'sidebar buttons overlap'

                page.get_by_role('button', name='新建项目', exact=True).click()
                choose([folders[0]])
                expect(page.get_by_label('本地项目目录', exact=True)).to_have_value(str(folders[0]))
                expect(page.get_by_label('项目名称', exact=True)).to_have_value(folders[0].name)
                choose([])
                expect(page.get_by_label('本地项目目录', exact=True)).to_have_value(str(folders[0]))
                capture('project-desktop.png')
                page.set_viewport_size({'width': 390, 'height': 844})
                capture('project-mobile.png')
                page.set_viewport_size({'width': 1440, 'height': 1040})
                page.get_by_role('dialog').get_by_role('button', name='创建项目', exact=True).click()
                expect(page.get_by_role('status')).to_contain_text('项目已创建，接下来接入工具')
                page.get_by_role('button', name='新建项目', exact=True).click()
                choose([folders[0]])
                page.get_by_role('dialog').get_by_role('button', name='打开项目', exact=True).click()
                expect(page.get_by_role('status')).to_contain_text('已打开已有项目')
                assert page.locator('nav[aria-label="项目"] button').count() == 2

                page.get_by_role('button', name='新建项目', exact=True).click()
                zone = page.get_by_role('group', name='本地项目目录文件夹导入')
                drop(zone, folders)
                expect(page.get_by_text('请一次选择一个项目文件夹', exact=True)).to_be_visible()
                drop(zone, [folders[1]])
                expect(page.get_by_label('本地项目目录', exact=True)).to_have_value(str(folders[1]))
                expect(page.get_by_label('项目名称', exact=True)).to_have_value(folders[1].name)
                page.get_by_label('项目名称', exact=True).fill('自定义项目名称')
                choose([folders[0]])
                expect(page.get_by_label('项目名称', exact=True)).to_have_value('自定义项目名称')
                drop(zone, error='请选择文件夹')
                expect(page.get_by_text('请选择文件夹', exact=True)).to_be_visible()
                page.get_by_role('button', name='关闭新建项目').click()

                page.get_by_role('button', name='自动识别与全局接入', exact=True).click()
                choose([*folders, folders[0]])
                assert page.locator('.folder-paths li').count() == 2
                page.get_by_role('button', name=f'移除目录 {folders[1]}', exact=True).click()
                assert page.locator('.folder-paths li').count() == 1
                drop(page.get_by_role('group', name='项目根目录文件夹导入'), [folders[1]])
                assert page.locator('.folder-paths li').count() == 2
                page.get_by_role('button', name='保存', exact=True).click()
                expect(page.get_by_role('status')).to_contain_text('已保存并完成一次扫描')
                page.get_by_text('手动填写路径', exact=True).click()
                page.get_by_label('项目根目录（每行一个，留空则关闭）', exact=True).fill(str(folders[0]) + '\n' + str(folders[1]))
                page.get_by_role('button', name='保存', exact=True).click()
                expect(page.get_by_role('status')).to_contain_text('已保存并完成一次扫描')
                capture('roots-desktop.png')
                page.set_viewport_size({'width': 390, 'height': 844})
                capture('roots-mobile.png')
                page.set_viewport_size({'width': 1440, 'height': 1040})

                page.get_by_role('button', name='多设备同步', exact=True).click()
                page.get_by_role('button', name='重命名设备 Windows 验收机', exact=True).click()
                page.get_by_label('新的设备名称', exact=True).fill('我的 Windows 台式机')
                page.get_by_role('button', name='保存名称', exact=True).click()
                expect(page.get_by_role('button', name='重命名设备 我的 Windows 台式机', exact=True)).to_be_visible()
                page.get_by_role('button', name='重命名设备 MacBook 验收机', exact=True).click()
                page.get_by_label('新的设备名称', exact=True).fill('我的 MacBook')
                page.get_by_role('button', name='保存名称', exact=True).click()
                expect(page.get_by_role('button', name='重命名设备 我的 MacBook', exact=True)).to_be_visible()
                capture('devices-desktop.png')
                page.set_viewport_size({'width': 390, 'height': 844})
                capture('devices-mobile.png')
                page.reload()
                page.wait_for_load_state('networkidle')
                page.get_by_role('button', name='多设备同步', exact=True).click()
                expect(page.get_by_role('button', name='重命名设备 我的 Windows 台式机', exact=True)).to_be_visible()
                page.locator('nav[aria-label="项目"] button').filter(has_text='既有项目').click()
                expect(page.locator('.session-meta')).to_contain_text('我的 Windows 台式机')
                assert not errors, errors
                browser.close()
        finally:
            service.stop()
    (output / 'result.json').write_text(json.dumps({'passed': True, 'browser_errors': errors,
        'checks': ['picker and cancellation', 'project reuse', 'native drop UI', 'multiple roots and removal',
                   'manual multiline roots', 'local and remote rename persistence', 'conversation device label',
                   '390px and 1440px layouts']}, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'Browser acceptance passed: {output}')


if __name__ == '__main__':
    run()
