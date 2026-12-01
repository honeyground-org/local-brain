#!/usr/bin/env python3
"""The EmbeddingGemma runner gives its accelerator cache back while it waits (runtime/embeddinggemma/idle.py).

Synthetic encoder, no model: the release is counted, not measured (the measurement is in idle.py's docstring).
  ① a service that never worked releases nothing; after work and IDLE_SECONDS without any, exactly one release, on the
    model's own worker thread, never while an encode runs; then none until the next work
  ② a burst of work shorter apart than IDLE_SECONDS releases nothing in the middle
  ③ the vectors are the ones service.Runtime returns, and the identity is still service.py's text
  ④ the release cannot be asked for over HTTP; the installer starts idle.py
"""
import hashlib
import http.server
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
FAILED = []


def check(name, ok, detail=''):
    print(('  ok  ' if ok else '  FAIL') + ' ' + name + ((' — ' + str(detail)[:300]) if detail and not ok else ''))
    if not ok:
        FAILED.append(name)


class Tokenizer:
    def encode(self, text, **kw):
        return [0] * (len(text.encode('utf-8')) + 2)


class Encoder:
    tokenizer = Tokenizer()

    def __init__(self, seconds=0.0):
        self.seconds, self.busy, self.calls = seconds, False, 0

    def encode(self, texts, **kw):
        self.busy = True
        self.calls += 1
        time.sleep(self.seconds)
        out = []
        for text in texts:
            raw = hashlib.sha256(text.encode('utf-8')).digest()
            out.append([(raw[i % len(raw)] + 1) / 256 for i in range(768)])
        self.busy = False
        return out


def body(text, space):
    return {'input': [text], 'side': 'doc', 'titles': [''], 'dimensions': 768, 'space': space}


def wait_for(condition, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


def main():
    spec = importlib.util.spec_from_file_location('egm_idle', ROOT / 'runtime/embeddinggemma/idle.py')
    idle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(idle)
    service = idle.service
    manifest = {'model': 'google/embeddinggemma-300m', 'space': 'a' * 64, 'max_batch': 4}
    with tempfile.TemporaryDirectory(prefix='brain-egm-idle-') as folder:
        seen = []
        model = Encoder(seconds=0.05)

        def release():
            seen.append((threading.current_thread().name, model.busy))

        runtime = idle.IdleReleasingRuntime(model, manifest, os.path.join(folder, 'idle.sqlite'), idle_seconds=0.3,
                                            check_seconds=0.02, release=release)
        print('① release after idle, on the worker thread')
        time.sleep(0.5)
        check('a service that never worked releases nothing (control)', seen == [], seen)
        got = runtime.submit('embeddings', body('alpha', manifest['space']))
        check('…work done', len(got['embeddings']) == 1 and got['computed'] == 1, got.get('computed'))
        check('then, idle past IDLE_SECONDS: exactly one release', wait_for(lambda: len(seen) == 1, 2) and len(seen) == 1,
              seen)
        check("…run by the model's worker thread, not beside an encode", seen and seen[0] == ('embeddinggemma', False),
              seen)
        time.sleep(0.6)
        check('…and none again without new work', len(seen) == 1 and runtime.releases == 1, (seen, runtime.releases))
        runtime.submit('embeddings', body('beta', manifest['space']))
        check('new work: released once more after idle', wait_for(lambda: len(seen) == 2, 2) and len(seen) == 2, seen)

        print('② a burst keeps its cache')
        before = len(seen)
        for i in range(10):
            runtime.submit('embeddings', body('burst %d' % i, manifest['space']))
            time.sleep(0.1)
        check('ten jobs 0.1 s apart (idle point 0.3 s): no release in the middle', len(seen) == before, seen[before:])
        check('…one after it', wait_for(lambda: len(seen) == before + 1, 2) and all(not busy for _, busy in seen), seen)

        print('③ the same vectors, the same identity')
        plain = service.Runtime(Encoder(), manifest, os.path.join(folder, 'plain.sqlite'))
        a = runtime.submit('embeddings', body('gamma', manifest['space']))['embeddings']
        b = plain.submit('embeddings', body('gamma', manifest['space']))['embeddings']
        check('a vector from idle.py is the one service.Runtime returns', a == b)
        check("the identity still hashes service.py's own text (main() reads service.__file__)",
              Path(service.__file__).name == 'service.py'
              and "Path(__file__).read_text(encoding='utf-8') + Path(embedplan.__file__)" in Path(service.__file__).read_text(encoding='utf-8'))
        chosen = []
        original = service.main
        service.main = lambda: chosen.append(service.Runtime)
        try:
            idle.main()
        finally:
            service.main, service.Runtime = original, chosen[0].__mro__[1] if chosen else service.Runtime
        check("idle.main() runs service.main() with the idle runtime", chosen == [idle.IdleReleasingRuntime], chosen)

        print('④ not over HTTP; the installer starts idle.py')
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), service.handler(runtime))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        request = urllib.request.Request('http://127.0.0.1:%d/v1/%s' % (server.server_address[1], idle.RELEASE),
                                         data=json.dumps({'space': manifest['space']}).encode(),
                                         headers={'Content-Type': 'application/json'})
        before = runtime.releases
        try:
            urllib.request.urlopen(request, timeout=5)
            status = 200
        except urllib.error.HTTPError as error:
            status = error.code
        check('POST /v1/__release__ is refused and releases nothing', status == 400 and runtime.releases == before,
              (status, runtime.releases))
        server.shutdown()
        from brain import embedruntime
        argv = embedruntime.service_argv('/snap', 'mps')
        check('the installer starts runtime/embeddinggemma/idle.py', argv[1].endswith(os.path.join(
            'runtime', 'embeddinggemma', 'idle.py')), argv[:2])
        runtime.close()
        plain.close()
    print('\n' + ('FAIL ' + ', '.join(FAILED) if FAILED else 'all checks passed'))
    return 1 if FAILED else 0


if __name__ == '__main__':
    sys.exit(main())
