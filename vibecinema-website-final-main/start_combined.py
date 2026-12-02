"""Supervise Express and a loopback-only FastAPI service inside one container."""
import os
import signal
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit


def main():
    required = ('DATABASE_URL', 'TMDB_API_KEY', 'YOUTUBE_API_KEY',
                'VITE_FIREBASE_API_KEY', 'VITE_FIREBASE_AUTH_DOMAIN',
                'VITE_FIREBASE_PROJECT_ID', 'VITE_FIREBASE_APP_ID',
                'SENTIMENT_API_URL', 'SENTIMENT_API_KEY')
    missing = [name for name in required if not os.getenv(name, '').strip()]
    if missing:
        print('Missing environment variables: ' + ', '.join(missing), flush=True)
        return 2
    url = urlsplit(os.environ['SENTIMENT_API_URL'])
    if url.scheme != 'https' or not url.hostname or url.username or url.password:
        print('SENTIMENT_API_URL must be the HTTPS base URL of the deployed model.', flush=True)
        return 2
    children = []
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    cache_port = int(os.environ.get('CACHE_SERVICE_PORT', '8100'))
    env = dict(os.environ, CACHE_SERVICE_URL=f'http://127.0.0.1:{cache_port}')
    try:
        cache = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'cache-service.main:app',
                                  '--host', '127.0.0.1', '--port', str(cache_port),
                                  '--workers', '1', '--no-access-log'], env=env)
        children.append(cache)
        # Start only once the cache has completed its startup lifespan.
        deadline = time.monotonic() + 120
        while not stopping:
            if cache.poll() is not None:
                raise RuntimeError('Cache process exited during startup')
            try:
                with socket.create_connection(('127.0.0.1', cache_port), timeout=1):
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError('Cache did not start within 120 seconds')
                time.sleep(.25)
        if stopping:
            return 0
        children.append(subprocess.Popen(['node', 'server/index.js'], env=env))
        while not stopping:
            for child in children:
                if child.poll() is not None:
                    raise RuntimeError(f'Child process exited: {child.args[0]} ({child.returncode})')
            time.sleep(.25)
        return 0
    except Exception as exc:
        print(f'Startup/runtime failure: {exc}', flush=True)
        return 1
    finally:
        for child in reversed(children):
            if child.poll() is None:
                child.terminate()
        for child in reversed(children):
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == '__main__':
    sys.exit(main())
