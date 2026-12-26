"""On-demand transparent WebM playback for the v051 bridge.

The engine indexes frames by elapsed time. Keep its two idles and the two
drag actions immediately available. Only the current other clip has decoded
pixels. The worker handles bytes and the GUI thread owns every QPixmap.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import subprocess
import threading
import time

DECODE_TIMEOUT = 15
MAX_FRAMES = 300


def frame_count(path, item):
    """Read the constant-rate track used by the project's single-track WebMs.

    DefaultDuration (23 E3 83, four-byte value) is in nanoseconds. The two
    flight clips use 30 fps. Unknown layouts are decoded eagerly to EOF.
    """
    duration = item.get('durationMs')
    if path.suffix.lower() != '.webm' or type(duration) is not int or duration <= 0:
        return None
    with path.open('rb') as stream:
        header = stream.read(4096)
    marker = b'\x23\xe3\x83\x84'
    offset = header.find(marker)
    if offset < 0 or offset + 8 > len(header):
        return None
    interval = int.from_bytes(header[offset + 4:offset + 8], 'big')
    if interval not in (41_666_666, 33_333_333):
        return None
    count = round(duration * 1_000_000 / interval)
    return count if 1 <= count <= MAX_FRAMES else None


class WebMDecode:
    """One bounded worker job. No Qt references cross the thread boundary."""

    def __init__(self, size, count):
        self.size = size
        self.count = count
        self.raw = []
        self._cancelled = threading.Event()
        self._process = None

    def cancel(self):
        self._cancelled.set()
        self._kill()

    def _kill(self):
        process = self._process
        if process is not None and process.poll() is None:
            process.kill()

    def decode(self, path):
        with closing(self.iter_raw(path)) as frames:
            self.raw.extend(frames)

    def iter_raw(self, path):
        """Share the cancellable decoder with the GUI's eager loading path."""
        if self._cancelled.is_set():
            return
        from video_frames import ffmpeg_path
        # Match video_frames.rgba_frames exactly. Avoid a second pipe that
        # can fill up on a corrupt clip, and allow shutdown during a read.
        args = [ffmpeg_path(), '-hide_banner', '-loglevel', 'error', '-threads', '2',
                '-c:v', 'libvpx-vp9', '-i', str(path), '-an', '-vf',
                f'scale={self.size}:{self.size}:flags=lanczos',
                '-pix_fmt', 'rgba', '-f', 'rawvideo', 'pipe:1']
        stride = self.size * self.size * 4
        seen = 0
        with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as process:
            self._process = process
            deadline = threading.Timer(DECODE_TIMEOUT, self._kill)
            try:
                deadline.start()
                while not self._cancelled.is_set():
                    raw = process.stdout.read(stride)
                    if not raw or self._cancelled.is_set():
                        break
                    seen += 1
                    if len(raw) != stride or seen > (self.count or MAX_FRAMES):
                        raise ValueError('Unexpected animation frame size or count')
                    yield raw
                if not self._cancelled.is_set() and (process.wait() or not seen
                                                      or self.count is not None and seen != self.count):
                    raise ValueError('Incomplete animation')
            finally:
                deadline.cancel()
                self._kill()
                self._process = None


def _pixmap(raw, size):
    from PySide6.QtGui import QImage, QPixmap
    image = QImage(raw, size, size, size * 4, QImage.Format.Format_RGBA8888)
    return QPixmap.fromImage(image.copy())


class FrameStream:
    """Present the original engine's indexed frame interface on the GUI thread."""

    def __init__(self, job, previous, previous_item):
        self.job = job
        self._pixmap = previous
        self.previous_item = previous_item
        self._index = -1
        self.started = False

    def __len__(self):
        return self.job.count

    def __getitem__(self, index):
        if not 0 <= index < len(self):
            raise IndexError(index)
        # Do not wait for I/O in paintEvent. Hold the last available pose.
        index = min(index, len(self.job.raw) - 1) if self.started else -1
        if index != self._index:
            self._pixmap = _pixmap(self.job.raw[index], self.job.size)
            self._index = index
        return self._pixmap


class StreamedAnimations:
    """Mixin for the original Pet, which calls load() for every item at startup."""

    def __init__(self, *args, **kwargs):
        self._preloading = True
        self._deferred = {}
        self._decoder = None
        self._decode_job = None
        self.decode_errors = 0
        super().__init__(*args, **kwargs)
        # The upstream constructor inserts every load() result in this map.
        for key in self._deferred:
            self.pinned_frames.pop(key, None)
        self._preloading = False

    def load(self, item):
        path = self.asset_path(item)
        key = str(path)
        if not self._preloading:
            self.cancel_decode()
        if path.suffix.lower() != '.webm':
            return super().load(item)
        # Pet plays one idle before walking its preload list. Cache that first
        # result immediately, and never publish a partially decoded clip.
        if key in self.pinned_frames:
            return self.pinned_frames[key]
        if key not in self._deferred:
            count = frame_count(path, item)
            if (self._preloading and count and self.frames and item not in self.idles
                    and item not in (self.manifest.get('dragAnimation'), self.manifest.get('landingAnimation'))):
                self._deferred[key] = count
                return ()
            # Produce pixmaps one frame at a time, without retaining the raw
            # bytes of the whole clip or using the upstream stderr pipe.
            job = WebMDecode(self.frame_size, count)
            with closing(job.iter_raw(path)) as raw:
                frames = [_pixmap(frame, self.frame_size) for frame in raw]
            if self._preloading:
                self.pinned_frames[key] = frames
            return frames
        if self._decoder is None:
            self._decoder = ThreadPoolExecutor(max_workers=1, thread_name_prefix='bailong-webm')
        job = WebMDecode(self.frame_size, self._deferred[key])
        previous = self.current
        if isinstance(self.frames, FrameStream) and not self.frames.started:
            previous = self.frames.previous_item
        clip = FrameStream(job, self.frames[self.index], previous)
        self._decode_job = (clip, self._decoder.submit(job.decode, path))
        return clip

    def draw_frame(self, painter, canvas):
        if not isinstance(self.frames, FrameStream) or self.frames.started:
            return super().draw_frame(painter, canvas)
        # Pet.play has already selected the next action. Keep the old scale
        # and offsets with its pixels until the first new frame is ready.
        current = self.current
        try:
            self.current = self.frames.previous_item
            return super().draw_frame(painter, canvas)
        finally:
            self.current = current

    def animate(self):
        if self._decode_job is not None:
            clip, future = self._decode_job
            if future.done() and future.exception() is not None:
                self.decode_errors += 1
                self.play(self.idles[0], 'idle')
                return
            if not clip.started:
                if not clip.job.raw:
                    return
                # Start the original timeline at frame zero, including movement.
                clip.started = True
                self.started = time.monotonic()
                self.update_frame()
        super().animate()

    def cancel_decode(self):
        if self._decode_job is not None:
            clip, future = self._decode_job
            self._decode_job = None
            if not future.cancel() and not future.done():
                clip.job.cancel()

    def close_decoder(self):
        self.cancel_decode()
        if self._decoder is not None:
            self._decoder.shutdown(wait=True, cancel_futures=True)
            self._decoder = None

    def animation_status(self):
        loaded = {path: len(frames) for path, frames in self.pinned_frames.items()}
        if isinstance(self.frames, FrameStream) and self.frames.job.raw:
            loaded[str(self.asset_path(self.current))] = len(self.frames.job.raw)
        return {'loadedAnimations': len(loaded), 'loadedFrames': sum(loaded.values()),
                'framesByAnimation': {Path(key).name: count for key, count in loaded.items()},
                'animationDecodeErrors': self.decode_errors,
                'pinnedAnimations': len(self.pinned_frames), 'onDemandAnimations': len(self._deferred)}
