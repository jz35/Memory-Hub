import os
from pathlib import Path
import subprocess
import sys
import time

import httpx
import psutil

BASE = Path(os.environ.get('MH_ACCEPTANCE_ROOT', str(Path(__file__).resolve().parents[1] / 'work/browser-acceptance')))
SCRIPT = Path(__file__).with_name('browser_acceptance.py')
data = BASE / ('browser-data' + os.environ.get('MH_BROWSER_RUN', ''))
os.environ['CLAUDE_CONFIG_DIR'] = str((BASE / ('claude-profile' + os.environ.get('MH_BROWSER_RUN', ''))).resolve())
for process in psutil.process_iter(['name', 'cmdline']):
    args = process.info['cmdline'] or []
    if process.info['name'].lower().startswith('python') and '-m' in args and '--data-dir' in args:
        index = args.index('--data-dir')
        if index + 1 < len(args) and str(args[index + 1]).replace('\\', '/').startswith(str(BASE).replace('\\', '/') + '/browser-data'):
            for child in process.children(recursive=True):
                child.kill()
            process.kill()
subprocess.run([sys.executable, str(SCRIPT), '--setup', *sys.argv[1:]], check=True)
BASE.mkdir(parents=True,exist_ok=True)
with (BASE / 'browser-server.log').open('w', encoding='utf-8') as log:
    process = subprocess.Popen([sys.executable, '-m', 'memory_hub', '--data-dir', str(data), 'serve'],
                               stdout=log, stderr=log, creationflags=0x08000000 if os.name == 'nt' else 0)
    try:
        with httpx.Client(trust_env=False, timeout=1) as http:
            for _ in range(100):
                if process.poll() is not None:
                    raise RuntimeError('test server exited; see browser-server.log')
                try:
                    if http.get('http://127.0.0.1:11641/health').status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(.1)
            else:
                raise RuntimeError('test server did not start')
        result = subprocess.run([sys.executable, str(SCRIPT), *sys.argv[1:]])
    finally:
        try:
            owned = psutil.Process(process.pid)
            children = owned.children(recursive=True)
            for child in children:
                child.terminate()
            owned.terminate()
            psutil.wait_procs([owned, *children], timeout=5)
        except psutil.NoSuchProcess:
            pass
sys.exit(result.returncode)
