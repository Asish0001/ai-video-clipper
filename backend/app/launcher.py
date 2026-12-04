import errno
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import socket
import subprocess
import sys


HOST = '127.0.0.1'
PORT = 8000
FRONTEND = Path(__file__).resolve().parents[2] / 'frontend'


def clipper_is_running(port):
    # The OpenAPI document also identifies Clipper versions already running
    # from before this launcher was installed.
    connection = HTTPConnection(HOST, port, timeout=2)
    try:
        connection.request('GET', '/openapi.json')
        response = connection.getresponse()
        if response.status != 200:
            return False
        schema = json.loads(response.read(1024 * 1024))
        return (schema['info']['title'] == 'AI Video Clipper'
                and 'get' in schema['paths']['/api/workspace']
                and 'post' in schema['paths']['/api/videos/{ident}/analyze'])
    except (HTTPException, OSError, ValueError, KeyError, TypeError):
        return False
    finally:
        connection.close()


def main(port=PORT):
    url = f'http://{HOST}:{port}'
    # Hand Uvicorn the same socket so the port stays reserved through startup.
    try:
        listener = socket.create_server((HOST, port))
    except OSError as error:
        if error.errno == errno.EADDRINUSE:
            if clipper_is_running(port):
                print(f'Clipper is already running at {url}.')
                return 0
            print(f'Port {port} is already in use. Clipper could not start at {url}.', file=sys.stderr)
        else:
            print(f'Could not listen at {url} ({error}).', file=sys.stderr)
        return 1

    with listener:
        try:
            if not (FRONTEND / 'dist' / 'index.html').is_file():
                print('Building frontend...', flush=True)
                subprocess.run(['npm', 'ci'], cwd=FRONTEND, check=True)
                subprocess.run(['npm', 'run', 'build'], cwd=FRONTEND, check=True)

            import uvicorn

            print(f'Starting Clipper at {url}. Press Control-C to stop.', flush=True)
            server = uvicorn.Server(uvicorn.Config('app.main:app', host=HOST, port=port, lifespan='on'))
            server.run(sockets=[listener])
            return 0 if server.started else 1
        except KeyboardInterrupt:
            return 0
        except (OSError, subprocess.CalledProcessError) as error:
            print(f'Could not start Clipper ({error}).', file=sys.stderr)
            return 1


if __name__ == '__main__':
    sys.exit(main())
