"""One Dictate-compatible WebSocket per manual recording."""

from __future__ import annotations

import base64
import json
import logging
import queue
import threading
import time
from concurrent.futures import Future
from urllib.parse import urlsplit

import numpy as np
import soxr
from websockets.sync.client import connect

from justsayit._http import UNREACHABLE_SECONDS, drop_when_unreachable
from justsayit.config import Config, resolve_secret

log = logging.getLogger(__name__)


def _receive(ws, kind: str, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        event = json.loads(ws.recv(timeout=max(0, deadline - time.monotonic())))
        if event['type'] == kind:
            return event
        if event['type'] in ('error', 'conversation.item.input_audio_transcription.failed'):
            raise RuntimeError(f"Realtime transcription failed: {event.get('error')}")


class RealtimeSession:
    def __init__(self, cfg: Config):
        self._cfg = cfg
        self._result: Future[str] = Future()
        self._blocks: queue.Queue[np.ndarray | None] = queue.Queue(maxsize=1024)
        self._aborted = threading.Event()
        threading.Thread(target=self._run, name='realtime-asr', daemon=True).start()

    def append(self, block: np.ndarray | None) -> None:
        # Capture owns immutable blocks. Never wait for the network on its thread.
        if self._aborted.is_set() or self._result.done():
            return
        try:
            self._blocks.put_nowait(block)
        except queue.Full:
            self._aborted.set()

    def abort(self) -> None:
        self._result.cancel()
        self._aborted.set()
        try:
            self._blocks.put_nowait(None)
        except queue.Full:
            pass

    def finish(self) -> Future[str]:
        self.append(None)
        return self._result

    def _run(self) -> None:
        try:
            text = self._stream()
        except Exception as exc:
            if self._result.set_running_or_notify_cancel():
                self._result.set_exception(exc)
        else:
            if self._result.set_running_or_notify_cancel():
                self._result.set_result(text)

    def _stream(self) -> str:
        model = self._cfg.model
        key = resolve_secret(model.openai_api_key, model.openai_api_key_env)
        if not key:
            raise RuntimeError('Missing realtime transcription API key')
        base = urlsplit(model.openai_endpoint)
        scheme = {'https': 'wss', 'http': 'ws'}[base.scheme]
        url = base._replace(scheme=scheme, path=base.path.rstrip('/') + '/realtime',
                            query='intent=transcription').geturl()
        transcription = {'model': model.openai_model, 'keywords': model.openai_hotwords}
        if model.openai_language:
            transcription['languages'] = [model.openai_language]
        audio = {'format': {'type': 'audio/pcm', 'rate': 24000},
                 'transcription': transcription, 'turn_detection': None}
        converter = soxr.ResampleStream(self._cfg.audio.sample_rate, 24000, 1, dtype='float32')
        with connect(url, additional_headers={'Authorization': f'Bearer {key}'},
                     compression=None, open_timeout=UNREACHABLE_SECONDS, close_timeout=1) as ws:
            drop_when_unreachable(ws.socket)
            ws.send(json.dumps({'type': 'session.update', 'session': {
                'type': 'transcription', 'audio': {'input': audio}}}))
            _receive(ws, 'session.updated', 15)
            log.info('realtime transcription connected (%d hotwords)', len(model.openai_hotwords))
            while True:
                block = self._blocks.get()
                if self._aborted.is_set():
                    raise RuntimeError('Realtime audio queue overflow or cancellation')
                last = block is None
                samples = converter.resample_chunk(np.empty(0, np.float32) if last else block, last=last)
                if len(samples):
                    pcm = np.clip(samples * 32768, -32768, 32767).astype('<i2')
                    ws.send(json.dumps({'type': 'input_audio_buffer.append',
                                        'audio': base64.b64encode(pcm).decode('ascii')}))
                if last:
                    break
            ws.send(json.dumps({'type': 'input_audio_buffer.commit'}))
            event = _receive(ws, 'conversation.item.input_audio_transcription.completed',
                             model.openai_timeout)
            return event['transcript'].strip()
