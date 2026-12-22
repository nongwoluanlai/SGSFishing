# -*- coding: utf-8 -*-
"""程序入口。

    python app.py              桌面窗口（pywebview + WebView2）
    python app.py --browser    没有可用窗口环境时，用默认浏览器打开同一个界面
    python app.py --serve      只启动本地服务并打印地址（做界面调试用）
    python app.py --selfcheck  不开窗口，检查依赖和资源是否齐全
    python app.py --uitest     打开窗口做一次界面自检后退出（验证打包产物）

界面是 web/ 下的静态页面，通过本地 HTTP 接口（ui.py）和 Python 通信。
"""
import os
import sys
import tempfile
import threading
import webbrowser

APP_NAME = '三国杀助手'


def _log_path():
    base = os.environ.get('LOCALAPPDATA') or tempfile.gettempdir()
    folder = os.path.join(base, 'SGSHelper')
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, 'app.log')
    try:
        if os.path.exists(path) and os.path.getsize(path) > 2_000_000:
            os.replace(path, path + '.1')
    except OSError:
        pass
    return path


def _fatal(title, text):
    """没有任何界面时把致命错误弹出来"""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, text, title, 0x10)
    except Exception:  # noqa: BLE001
        pass


def _confirm_close(title, text):
    """使用原生 Win32 MessageBox 确认关闭，避免在 WebView2 closing 回调里调 evaluate_js('confirm') 导致 UI 线程死锁"""
    if os.name != 'nt':
        return True
    try:
        import ctypes
        # MB_YESNO (0x04) | MB_ICONQUESTION (0x20) | MB_DEFBUTTON2 (0x100) | MB_TOPMOST (0x40000)
        res = ctypes.windll.user32.MessageBoxW(0, text, title, 0x04 | 0x20 | 0x100 | 0x40000)
        return res == 6  # IDYES
    except Exception:  # noqa: BLE001
        return True


def run(argv):
    from manual import APP_DATE, APP_VERSION
    from ui import FishingApp

    app = FishingApp(log_file=_log_path())
    app.install_log_tee()

    def on_error(exc_type, exc, tb):
        import traceback
        app.log('未捕获的异常：' + ''.join(traceback.format_exception(exc_type, exc, tb)), 'err')

    sys.excepthook = on_error
    threading.excepthook = lambda args: on_error(args.exc_type, args.exc_value, args.exc_traceback)

    app.serve()
    app.log(f'{APP_NAME} V{APP_VERSION} ({APP_DATE}) 启动，本地服务端口 {app.port}')
    if '--serve' in argv:
        print(f'URL={app.url}', flush=True)
        app.wait()
        app.close()
        return 0

    try:
        import webview
    except Exception as e:  # noqa: BLE001
        app.log(f'桌面窗口组件不可用（{e}），改用浏览器打开', 'warn')
        webview = None
    if webview is None or '--browser' in argv:
        webbrowser.open(app.url)
        app.wait()
        app.close()
        return 0

    window = webview.create_window(f'{APP_NAME} V{APP_VERSION} ({APP_DATE})', app.url, width=1200, height=820,
                                   min_size=(920, 640), background_color='#f5f5f7', text_select=True)
    force_close = threading.Event()

    def _destroy_window():
        force_close.set()
        try:
            window.destroy()
        except Exception:  # noqa: BLE001
            pass

    app.on_quit = _destroy_window

    def on_closing():
        if not force_close.is_set() and app.status in ('connecting', 'running', 'stopping', 'preview'):
            if not _confirm_close(APP_NAME, '正在运行中，确定要停止并退出吗？'):
                return False
        force_close.set()
        threading.Thread(target=app.shutdown, daemon=True).start()
        return True

    window.events.closing += on_closing
    result = {}

    def ui_selftest():
        import time
        time.sleep(3)
        try:
            result['dom'] = window.evaluate_js(
                "document.getElementById('statusText').textContent + '|' + document.querySelectorAll('#settingsForm .field').length"
                " + '|' + document.querySelectorAll('#manualBody.manual .card').length + '|' + document.querySelectorAll('#stepper .step').length")
            window.evaluate_js("fetch('/api/state',{headers:{'X-Token':new URLSearchParams(location.search).get('t')}})"
                               ".then(r=>r.json()).then(s=>{window.__st=JSON.stringify(s)}); 1")
            import time as _t
            _t.sleep(0.6)
            result['api'] = window.evaluate_js('window.__st')
        except Exception as e:  # noqa: BLE001
            result['error'] = repr(e)
        window.destroy()

    if '--uitest' in argv:
        window.events.loaded += lambda: threading.Thread(target=ui_selftest, daemon=True).start()
    try:
        webview.start(gui='edgechromium', debug='--debug' in argv)
    except Exception as e:  # noqa: BLE001
        app.log(f'桌面窗口启动失败（{e}），改用浏览器打开', 'err')
        webbrowser.open(app.url)
        app.wait()
    app.shutdown(wait_timeout=1.5)
    app.close()
    if '--uitest' in argv:
        print('UITEST', result, flush=True)
        return 0 if result.get('dom') and result.get('api') and 'error' not in result else 1
    # 兜底退出，避免残留的 ADB/Win32 后台守护线程拖住进程不释放
    os._exit(0)


def main():
    argv = sys.argv[1:]
    if '--selfcheck' in argv:
        import selfcheck
        return selfcheck.run()
    try:
        return run(argv)
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        _fatal(APP_NAME, f'程序启动失败：{e}')
        return 1


if __name__ == '__main__':
    sys.exit(main())
