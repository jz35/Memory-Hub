"""Real WKWebView/controller acceptance, using only temporary synthetic sources.

Run with Python 3.11+ and .[desktop,dev] inside an active macOS graphical session.
This checks the Cocoa event callbacks; packaged Finder/Dock behavior is separate.
"""

import argparse
import asyncio
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time

from memory_hub import __version__
from memory_hub.models import Source
from memory_hub.config import HubConfig, InstanceLock
from memory_hub.desktop.app import DesktopApp
from memory_hub.desktop.check import check_mcp
from memory_hub.desktop.instance import DesktopActivation, activate_existing
from memory_hub.desktop.service import DesktopService
from memory_hub.storage.store import HubStore


def wait_for(predicate, timeout=15, label='acceptance condition'):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.1)
    raise RuntimeError(label + ' timed out')


def run(report):
    import webview
    from PyObjCTools import AppHelper
    from webview.platforms import cocoa

    checks, errors = [], []
    with tempfile.TemporaryDirectory(prefix='memory-hub-cocoa-') as temporary:
        root = Path(temporary)
        config = HubConfig.initialize(root / '数据 空格')
        config.codex_sessions = str(root / 'empty-codex')
        config.cursor_projects = str(root / 'empty-cursor')
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            config.port = listener.getsockname()[1]
        source = root / 'controlled.jsonl'
        source.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': 'cocoa-test'}}) + '\n')
        with_store = HubStore(config.db_path)
        project_root = root / 'project'
        project_root.mkdir()
        project = with_store.create_project('Mac 桌面验收', [str(project_root)])
        with_store.add_message(project, 'synthetic', 'codex', 'first', 'user', '桌面自检验证码',
                               source='synthetic', position=0)
        handoffs = {
            target: with_store.create_handoff(project, f'桌面交接 {target}', '合成验收记录', [], [], target)['id']
            for target in ('codex', 'cursor')
        }
        with_store.close()
        config.sources = [Source('codex', str(source), project)]
        config.save()
        service = DesktopService(config)
        app = DesktopApp(service, webview)
        started = threading.Event()

        def ui(callback):
            done = threading.Event()
            values = []
            def call():
                try:
                    values.append(callback())
                except Exception as exc:
                    values.append(exc)
                finally:
                    done.set()
            AppHelper.callAfter(call)
            if not done.wait(5):
                raise RuntimeError('Cocoa dispatch timed out')
            if isinstance(values[0], Exception):
                raise values[0]
            return values[0]

        def exercise():
            if started.is_set():
                return
            started.set()
            def js(script):
                # Native WK evaluation avoids pywebview.evaluate_js's eval() wrapper;
                # production deliberately keeps CSP script-src 'self' without unsafe-eval.
                done = threading.Event()
                values = []
                def completed(value, error):
                    values.extend((value, error))
                    done.set()
                view = cocoa.BrowserView.instances[app.window.uid].webview
                AppHelper.callAfter(view.evaluateJavaScript_completionHandler_, script, completed)
                if not done.wait(5):
                    raise RuntimeError('WK evaluation timed out')
                if values[1]:
                    raise RuntimeError(str(values[1]))
                return values[0]

            def click(selector):
                js(f'document.querySelector({json.dumps(selector)}).scrollIntoView({{block:"center"}})')
                bounds = json.loads(js(f'JSON.stringify((() => {{const r=document.querySelector({json.dumps(selector)})'
                                      '.getBoundingClientRect(); return {x:r.x+r.width/2,y:r.y+r.height/2};})())'))
                def send():
                    kit = cocoa.AppKit
                    view = cocoa.BrowserView.instances[app.window.uid].webview
                    cocoa.BrowserView.app.activateIgnoringOtherApps_(True)
                    app.window.native.makeKeyAndOrderFront_(None)
                    y = bounds['y'] if view.isFlipped() else view.bounds().size.height - bounds['y']
                    point = view.convertPoint_toView_(kit.NSMakePoint(bounds['x'], y), None)
                    for kind in (kit.NSLeftMouseDown, kit.NSLeftMouseUp):
                        event = kit.NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
                            kind, point, 0, time.monotonic(), app.window.native.windowNumber(), None, 0, 1, 1)
                        app.window.native.sendEvent_(event)
                ui(send)

            def titlebar_matches_palette():
                native = app.window.native
                kit = cocoa.AppKit
                color = native.backgroundColor().colorUsingColorSpace_(kit.NSColorSpace.sRGBColorSpace())
                rgb = tuple(round(component * 255) for component in
                            (color.redComponent(), color.greenComponent(), color.blueComponent()))
                webview = cocoa.BrowserView.instances[app.window.uid].webview
                native.contentView().layoutSubtreeIfNeeded()
                content_height = native.contentLayoutRect().size.height
                return (native.titlebarAppearsTransparent()
                        and native.styleMask() & kit.NSWindowStyleMaskFullSizeContentView
                        and rgb == (239, 242, 236)
                        and abs(webview.frame().size.height - content_height) < 1
                        and native.contentView().bounds().size.height > content_height)

            def clipboard_text():
                return cocoa.AppKit.NSPasteboard.generalPasteboard().stringForType_(
                    cocoa.AppKit.NSPasteboardTypeString)

            try:
                wait_for(lambda: js('document.body.innerText.includes("Mac 桌面验收")'))
                checks.append('react_authenticated_in_wkwebview')
                wait_for(lambda: ui(titlebar_matches_palette), timeout=3, label='native title bar palette')
                assert ui(lambda: all(
                    not app.window.native.standardWindowButton_(kind).isHidden()
                    for kind in (cocoa.AppKit.NSWindowCloseButton, cocoa.AppKit.NSWindowMiniaturizeButton,
                                 cocoa.AppKit.NSWindowZoomButton)))
                checks.append('native_title_bar_matches_workspace_and_keeps_window_controls')
                assert js('document.querySelector(".sidebar-footer small").textContent'
                          f'.endsWith({json.dumps("v" + __version__)})')
                checks.append('app_version_rendered_in_wkwebview')
                wait_for(lambda: js('!document.dispatchEvent(new DragEvent("dragover", '
                                    '{bubbles:true,cancelable:true}))'), label='native folder bridge')
                checks.append('native_folder_bridge_loaded_before_exercise')
                js('window.addEventListener("memoryhub:folders", e => window.acceptanceFolderDrop=e.detail, '
                   '{once:true})')
                app._folders._drop({'clientX': 1, 'clientY': 1, 'dataTransfer': {'files': [
                    {'pywebviewFullPath': str(project_root)}]}})
                assert js('window.acceptanceFolderDrop.paths[0]') == str(project_root.resolve())
                checks.append('native_folder_event_dispatch_under_csp')
                assert js('!!navigator.clipboard && window.isSecureContext')
                checks.append('secure_clipboard_api_available')
                click('.tabs button:nth-child(3)')
                wait_for(lambda: js('document.querySelectorAll(".handoff-list .session-card").length === 2'))
                for target, label in (('codex', 'Codex'), ('cursor', 'Cursor')):
                    title = json.dumps(f'桌面交接 {target}')
                    js(f'Array.from(document.querySelectorAll(".handoff-list .session-card"))'
                       f'.find(button => button.querySelector("strong").textContent === {title}).id = "{target}-handoff"')
                    click(f'#{target}-handoff')
                    wait_for(lambda title=title: js(
                        f'document.querySelector(".handoff-detail h2")?.textContent === {title}'))
                    assert js('document.querySelector(".handoff-detail-header button").textContent') == (
                        f'复制给 {label} 的指令')
                    click('.handoff-detail-header button')
                    wait_for(lambda label=label: js(
                        'document.querySelector(".handoff-detail [role=status]")?.textContent') ==
                        f'已复制，可粘贴到 {label}。')
                    assert handoffs[target] in ui(clipboard_text)
                checks.append('native_handoff_copy_uses_selected_target')
                click('.tabs button:nth-child(4)')
                wait_for(lambda: js('!!document.querySelector(".tool-panel")'))
                assert js('document.querySelectorAll(".tool-panel input[name=root]")[1].value === ""')
                assert js('Array.from(document.querySelectorAll(".candidate")).every(b=>b.disabled)')
                assert js('document.querySelectorAll(".tool-panel form")[1].querySelector("button.button").disabled')
                checks.append('missing_cursor_directory_is_not_selected_or_submitted')
                click('.tabs button:nth-child(2)')
                asyncio.run(check_mcp(config, project))
                checks.append('real_mcp_search')
                wait_for(lambda: js('!!document.querySelector(".session-card")'))
                click('.session-card')
                wait_for(lambda: js('!!document.querySelector(".message details summary")'))
                click('.message details summary')
                expected_id = js('document.querySelector(".message details code").textContent')
                click('.message details button')
                wait_for(lambda: ui(clipboard_text) == expected_id)
                checks.append('native_click_copies_message_id')
                click('.tabs button:last-child')
                wait_for(lambda: js('document.body.innerText.includes("导出项目 JSON")'), label='project settings')
                js('Array.from(document.querySelectorAll("button")).find(b=>b.textContent==="导出项目 JSON").id="test-export"')
                click('#test-export')
                wait_for(lambda: ui(lambda: cocoa.BrowserView.app.modalWindow() is not None), label='save dialog')
                checks.append('native_export_save_dialog_shown')
                ui(lambda: cocoa.BrowserView.app.modalWindow().cancel_(None))
                wait_for(lambda: ui(lambda: cocoa.BrowserView.app.modalWindow() is None), label='dialog cancel')
                exported = root / 'mac-export.json'
                download_started = threading.Event()
                download_errors = []
                # Verify real WK download bytes separately from the remote system
                # panel, whose programmatic filename/OK actions are not reliable on
                # macOS 15. Only this test delegate chooses a temporary destination.
                class AcceptanceDownloadDestination(cocoa.BrowserView.DownloadDelegate):
                    def download_decideDestinationUsingResponse_suggestedFilename_completionHandler_(
                        self, download, response, filename, completion
                    ):
                        download_started.set()
                        completion(cocoa.Foundation.NSURL.fileURLWithPath_(str(exported)))

                    def download_didFailWithError_resumeData_(self, download, error, resume):
                        download_errors.append(str(error))
                original_download_delegate = cocoa.BrowserView.DownloadDelegate
                ui(lambda: setattr(cocoa.BrowserView, 'DownloadDelegate', AcceptanceDownloadDestination))
                js('document.getElementById("test-export").click()')
                wait_for(download_started.is_set, label='WK download destination callback')
                wait_for(lambda: exported.is_file() or download_errors, label='exported JSON file')
                if download_errors:
                    raise RuntimeError(download_errors[0])
                assert '桌面自检验证码' in exported.read_text()
                ui(lambda: setattr(cocoa.BrowserView, 'DownloadDelegate', original_download_delegate))
                checks.append('wk_download_writes_project_json_to_test_destination')
                ui(lambda: app.window.native.performClose_(None))
                wait_for(lambda: ui(lambda: not app.window.native.isVisible()))
                assert service.owned
                checks.append('red_close_hides_service_stays_alive')
                record = {'type': 'response_item', 'payload': {'id': 'while-hidden', 'type': 'message',
                          'role': 'user', 'content': [{'type': 'input_text', 'text': '隐藏窗口后自动采集验证码'}]}}
                with source.open('a') as stream:
                    stream.write(json.dumps(record, ensure_ascii=False) + '\n')
                wait_for(lambda: service.admin_request('status')['messages'] == 2)
                checks.append('collector_runs_while_window_hidden')
                assert activate_existing(config.data_dir)
                wait_for(lambda: ui(lambda: bool(app.window.native.isVisible())))
                checks.append('authenticated_second_process_activation')
                ui(lambda: app.window.native.performClose_(None))
                wait_for(lambda: ui(lambda: not app.window.native.isVisible()))
                ui(lambda: cocoa.BrowserView.app.delegate().applicationShouldHandleReopen_hasVisibleWindows_(
                    cocoa.BrowserView.app, False))
                wait_for(lambda: ui(lambda: bool(app.window.native.isVisible())))
                checks.append('dock_reopen_callback_restores_window')
                js('window.acceptanceBeforeRelogin = true; true')
                app.relogin()
                wait_for(lambda: js('!window.acceptanceBeforeRelogin && '
                                    'document.body.innerText.includes("Mac 桌面验收")'))
                checks.append('relogin')
                click('.tabs button:nth-child(2)')
                wait_for(lambda: js('!!document.querySelector(".session-card")'), label='reopened conversation list')
                writer = HubStore(config.db_path)
                try:
                    for i in range(32):
                        last = writer.add_message(project, f'pagination-{i}', 'codex', 'one', 'user',
                                                  f'Mac 分页验收 {i}', source='synthetic', position=0)
                    wait_for(lambda: js('document.querySelectorAll(".session-card").length') == 30,
                             timeout=25, label='background conversation refresh')
                    js('''window.acceptanceFetch = window.fetch.bind(window);
                        window.acceptanceConversationRequests = 0;
                        window.acceptanceHoldRefresh = true;
                        window.fetch = (input, options) => {
                            if (String(input).startsWith('/api/ui/conversations?')) {
                                window.acceptanceConversationRequests++;
                                if (window.acceptanceHoldRefresh) {
                                    window.acceptanceHoldRefresh = false;
                                    return new Promise(resolve => {
                                        window.acceptanceReleaseRefresh = () =>
                                            resolve(window.acceptanceFetch(input, options));
                                    });
                                }
                            }
                            return window.acceptanceFetch(input, options);
                        }; true;''')
                    writer.add_message(project, 'pagination-extra', 'codex', 'one', 'user',
                                       'Mac 刷新竞态人工记录', source='synthetic', position=0)
                    wait_for(lambda: js('typeof window.acceptanceReleaseRefresh === "function"'),
                             timeout=25, label='held background list refresh')
                    js('document.querySelector(".load-more").click(); true')
                    assert js('window.acceptanceConversationRequests') == 1, 'stale pagination request sent'
                    js('window.acceptanceReleaseRefresh(); window.fetch=window.acceptanceFetch; true')
                    wait_for(lambda: js('!document.querySelector(".load-more").disabled'))
                    checks.append('background_refresh_does_not_request_old_pagination_snapshot')
                    js('document.querySelector(".load-more").click(); true')
                    wait_for(lambda: js('document.querySelectorAll(".session-card").length') == 35,
                             label='fresh snapshot pagination')
                    time.sleep(16)  # Observe one normal state poll without content changes.
                    assert js('document.querySelectorAll(".session-card").length') == 35
                    checks.append('background_append_refreshes_list_and_quiet_poll_preserves_pagination')
                    js('Array.from(document.querySelectorAll(".session-card"))'
                       '.find(b=>b.textContent.includes("Mac 分页验收 31")).id="acceptance-revision"')
                    js('document.getElementById("acceptance-revision").click(); true')
                    wait_for(lambda: js('Array.from(document.querySelectorAll(".message-text"))'
                                        '.some(e=>e.textContent.includes("Mac 分页验收 31"))'),
                             label='selected reader before background revision')
                    writer.add_message(project, 'pagination-31', 'codex', 'one', 'user',
                                       'Mac 修订自动刷新', source='synthetic', position=0)
                    wait_for(lambda: js('Array.from(document.querySelectorAll(".message-text"))'
                                        '.some(e=>e.textContent.includes("Mac 修订自动刷新"))'),
                             timeout=25, label='background revision refresh')
                    checks.append('background_revision_refreshes_open_reader_without_changing_message_count')
                    writer.delete_messages(project, [last])
                    wait_for(lambda: js('!Array.from(document.querySelectorAll(".message-text"))'
                                        '.some(e=>e.textContent.includes("Mac 修订自动刷新"))'),
                             timeout=25, label='background deletion refresh')
                    checks.append('background_deletion_removes_open_reader_content')
                finally:
                    writer.close()
            except Exception as exc:
                errors.append(type(exc).__name__ + ': ' + str(exc))
            finally:
                def dismiss_modal():
                    panel = cocoa.BrowserView.app.modalWindow()
                    if panel:
                        panel.cancel_(None)
                ui(dismiss_modal)
                app.quit()

        # Capture the actual window before run() enters Cocoa's main loop.
        original_create = webview.create_window
        def create(*args, **kwargs):
            window = original_create(*args, **kwargs)
            # pywebview invokes loaded handlers serially on one callback thread.
            # Let the production folder bridge initialize while we exercise UI.
            def loaded():
                threading.Thread(target=exercise, name='macos-acceptance', daemon=True).start()
            window.events.loaded += loaded
            return window
        webview.create_window = create
        with DesktopActivation(config.data_dir, app.show):
            app.run()
        assert not service.owned
        with InstanceLock(config.data_dir):
            checks.append('owned_service_stopped_and_lock_released')
        result = {'passed': not errors, 'gui_tested': True, 'platform': 'macOS',
                  'checks': checks, 'errors': errors, 'personal_sources_read': False}
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(json.dumps(result, ensure_ascii=False, indent=2))
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result['passed'] else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--report', type=Path, default=Path('work/macos-gui-check.json'))
    args = parser.parse_args()
    if sys.platform != 'darwin':
        parser.error('this check requires an active macOS graphical session')
    raise SystemExit(run(args.report))
