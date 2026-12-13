"""A persistent local llama.cpp server for text and image prompts.

Loading a 4B model takes far longer than answering a short prompt, so the
server starts once on first use and stays loaded on the GPU until shutdown.
"""
import base64
import json
import logging
import os
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request

log = logging.getLogger('clipper')

VISION_MODEL = 'Qwen3VL-4B-Instruct-Q4_K_M.gguf'
VISION_PROJECTOR = 'mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf'
TEXT_MODEL = 'Qwen3-4B-Instruct-2507-Q4_K_M.gguf'
STARTUP_SECONDS = 90


def model_files(root):
    """Return (model, projector). The projector is None for a text-only model."""
    configured = os.environ.get('CLIPPER_TEXT_MODEL')
    if configured:
        projector = os.environ.get('CLIPPER_MMPROJ')
        return Path(configured).expanduser(), Path(projector).expanduser() if projector else None
    models = Path(root) / 'models'
    if (models / VISION_MODEL).is_file() and (models / VISION_PROJECTOR).is_file():
        return models / VISION_MODEL, models / VISION_PROJECTOR
    return models / TEXT_MODEL, None


def image_part(jpeg):
    return {'type': 'image_url',
            'image_url': {'url': 'data:image/jpeg;base64,' + base64.b64encode(jpeg).decode()}}


class LocalModel:
    def __init__(self, root):
        self.root = Path(root)
        self.lock = threading.Lock()
        self.process = None
        self.port = None
        self.files = None

    def ready(self):
        model, projector = model_files(self.root)
        return model.is_file() and (projector is None or projector.is_file()) and bool(shutil.which('llama-server'))

    def sees_images(self):
        return self.ready() and model_files(self.root)[1] is not None

    def _alive(self):
        return self.process is not None and self.process.poll() is None

    def _start(self, deadline, check):
        files = model_files(self.root)
        if self._alive() and self.files == files:
            return
        self._stop()
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
        model, projector = files
        # Prompts stay under about 1,500 tokens. A small context and no prompt cache keep the
        # server's memory near the model's size, which matters on an 8 GB Mac.
        args = ['llama-server', '-m', str(model), '--host', '127.0.0.1', '--port', str(port),
                '-c', '4096', '--cache-ram', '0', '-ngl', '99', '-np', '1', '--no-webui']
        if projector:
            # Bound the cost of each frame so several fit in one prompt.
            args += ['--mmproj', str(projector), '--image-max-tokens', '256']
        log_path = self.root / 'temp' / 'llama-server.log'
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open('w') as output:
            self.process = subprocess.Popen(args, stdout=output, stderr=subprocess.STDOUT,
                                            stdin=subprocess.DEVNULL, start_new_session=True)
        self.port, self.files = port, files
        limit = min(deadline, time.monotonic() + STARTUP_SECONDS)
        while time.monotonic() < limit:
            check()
            if not self._alive():
                tail = log_path.read_text(errors='replace')[-1500:]
                self._stop()
                raise RuntimeError(f'The local model server stopped while loading.\n{tail}')
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=2) as response:
                    if response.status == 200:
                        log.info('Local model server ready: %s', model.name)
                        return
            except (urllib.error.URLError, OSError):
                pass
            time.sleep(.25)
        self._stop()
        raise TimeoutError('The local model took too long to load.')

    def complete(self, content, schema, *, tokens, temperature, deadline, check=lambda: None):
        """Send one user message (a string or a list of content parts) and return parsed JSON."""
        with self.lock:
            self._start(deadline, check)
            port = self.port
        body = json.dumps({
            'messages': [{'role': 'user', 'content': content}],
            'max_tokens': tokens,
            'temperature': temperature,
            'response_format': {'type': 'json_schema', 'json_schema': {'name': 'result', 'schema': schema}},
        }).encode()
        request = urllib.request.Request(f'http://127.0.0.1:{port}/v1/chat/completions', data=body,
                                         headers={'Content-Type': 'application/json'})
        result = {}

        def send():
            try:
                with urllib.request.urlopen(request, timeout=max(1, deadline - time.monotonic())) as response:
                    result['data'] = json.load(response)
            except Exception as error:  # Reported on the calling thread.
                result['error'] = error

        # The request runs on a helper thread so cancellation and deadlines stay responsive.
        thread = threading.Thread(target=send, daemon=True)
        thread.start()
        while thread.is_alive():
            check()
            if time.monotonic() >= deadline:
                raise TimeoutError('The local model ran out of time.')
            thread.join(.2)
        if 'error' in result:
            raise RuntimeError(f'The local model request failed: {result["error"]}')
        try:
            return json.loads(result['data']['choices'][0]['message']['content'])
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise RuntimeError('The local model did not return a usable result.') from error

    def _stop(self):
        if self._alive():
            self.process.terminate()
            try:
                self.process.wait(5)
            except subprocess.TimeoutExpired:
                self.process.kill()
        self.process = None

    def stop(self):
        with self.lock:
            self._stop()
