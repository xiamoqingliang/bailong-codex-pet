"""Exercise the production WebM mixin in real Qt without a desktop connection."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from animation_stream import FrameStream, StreamedAnimations, WebMDecode, frame_count


class StreamHeaderTests(unittest.TestCase):
    def test_constant_rate_and_unknown_headers(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'action.webm'
            for interval, duration, expected in ((41_666_666, 4042, 97), (33_333_333, 9100, 273),
                                                 (0, 4000, None), (41_666_666, 999999, None)):
                path.write_bytes(b'\x23\xe3\x83\x84' + interval.to_bytes(4, 'big'))
                self.assertEqual(frame_count(path, {'durationMs': duration}), expected)
            path.write_bytes(b'\x23\xe3\x83\x84\x01')
            self.assertIsNone(frame_count(path, {'durationMs': 4000}))

    def test_no_io_for_cancelled_work_or_pending_paint(self):
        job = WebMDecode(256, 96)
        job.cancel()
        with patch('animation_stream.subprocess.Popen') as popen:
            job.decode(Path('unused.webm'))
        popen.assert_not_called()
        previous = object()
        clip = FrameStream(job, previous, {})
        self.assertIs(clip[0], previous)
        self.assertIs(clip[95], previous)
        with self.assertRaises(IndexError):
            clip[96]


class StreamPlaybackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ['QT_QPA_PLATFORM'] = 'offscreen'
        from bridge_loader import load_original_module
        from asset_source import configure_asset_source
        original = load_original_module()
        from PySide6.QtCore import QSettings
        cls.app = original.QApplication.instance() or original.QApplication(['stream-test'])
        cls.folder = tempfile.TemporaryDirectory(prefix='bailong-stream-')
        cls.addClassCleanup(cls.folder.cleanup)
        settings = QSettings(str(Path(cls.folder.name) / 'test.ini'), QSettings.Format.IniFormat)

        class Pet(StreamedAnimations, original.Pet):
            pass

        assets = patch.object(original, 'ASSETS', original.ASSETS)
        assets.start()
        cls.addClassCleanup(assets.stop)
        configure_asset_source(original)
        cls.preload_calls = []
        iter_raw = WebMDecode.iter_raw

        def track_preload(job, path):
            cls.preload_calls.append(path.name)
            return iter_raw(job, path)

        with patch.object(original, 'QSettings', return_value=settings), \
                patch.object(WebMDecode, 'iter_raw', track_preload):
            cls.pet = Pet()
        cls.pet.tick.stop()
        cls.pet.visibility_timer.stop()
        cls.pet.desktop_sync.stop()
        cls.pet.sound_disabled = True

    @classmethod
    def tearDownClass(cls):
        cls.pet.close_decoder()
        cls.pet.close()
        cls.app.processEvents()

    def setUp(self):
        self.pet.play(self.pet.idles[0], 'idle')
        self.pet.decode_errors = 0

    def tearDown(self):
        self.pet.play(self.pet.idles[0], 'idle')
        self.pet.close_decoder()

    def test_startup_pins_only_idle_and_drag_actions(self):
        status = self.pet.animation_status()
        self.assertEqual(status['pinnedAnimations'], 4)
        self.assertEqual(status['onDemandAnimations'], 31)
        self.assertEqual(status['loadedFrames'], 336)
        self.assertEqual(set(status['framesByAnimation']),
                         {'idle.webm', 'idle2.webm', 'drag.webm', 'landing.webm'})
        self.assertCountEqual(self.preload_calls, status['framesByAnimation'].keys())

    def test_unknown_frame_rate_decodes_to_eof_and_reuses_result(self):
        pet = self.pet
        item = dict(pet.idles[0], durationMs=None)
        with patch.object(pet, '_preloading', True), patch.object(pet, 'pinned_frames', {}):
            frames = pet.load(item)
            self.assertEqual(len(frames), 96)
            with patch('animation_stream.subprocess.Popen', side_effect=AssertionError('duplicate decode')):
                self.assertIs(pet.load(item), frames)

    def test_damaged_idle_cannot_block_stderr_or_cache_a_partial_clip(self):
        pet = self.pet
        item = pet.idles[0]
        # Retain the real header. Corruption produces more diagnostics than
        # a Windows anonymous pipe can hold if stderr is left unread.
        data = bytearray(pet.asset_path(item).read_bytes())
        for start in range(2048, len(data) - 100, 1800):
            data[start:start + 60] = bytes(60)
        damaged = Path(self.folder.name) / 'damaged.webm'
        damaged.write_bytes(data)
        with patch.object(pet, '_preloading', True), patch.object(pet, 'asset_path', return_value=damaged), \
                patch('animation_stream.subprocess.Popen', wraps=subprocess.Popen) as launch:
            with self.assertRaises(ValueError):
                pet.load(item)
        self.assertEqual(launch.call_args.kwargs['stderr'], subprocess.DEVNULL)
        self.assertNotIn(str(damaged), pet.pinned_frames)

    def test_early_consumer_close_reaps_process_without_buffering_clip(self):
        job = WebMDecode(self.pet.frame_size, None)
        frames = job.iter_raw(self.pet.asset_path(self.pet.idles[0]))
        try:
            next(frames)
            process = job._process
            self.assertEqual(job.raw, [])
        finally:
            frames.close()
        self.assertIsNone(job._process)
        self.assertIsNotNone(process.poll())

    def test_timeout_interrupts_a_blocked_eager_read(self):
        launcher = subprocess.Popen
        children = []

        def stalled(args, **options):
            child = launcher([sys.executable, '-c', 'import time; time.sleep(5)'], **options)
            children.append(child)
            return child

        job = WebMDecode(self.pet.frame_size, None)
        with patch('animation_stream.DECODE_TIMEOUT', .2), \
                patch('animation_stream.subprocess.Popen', side_effect=stalled):
            with self.assertRaises(ValueError):
                list(job.iter_raw(Path('unused.webm')))
        self.assertIsNone(job._process)
        self.assertNotIn(children[0].poll(), (None, 0))

    def test_decodes_transparent_frames_and_returns_to_pinned_idle(self):
        pet = self.pet
        pet.play(pet.variants[0], 'variant')
        clip, future = pet._decode_job
        future.result(timeout=18)
        self.assertIs(pet.frames, clip)
        self.assertEqual(len(clip.job.raw), len(clip))
        pet.started -= 30
        pet.animate()
        self.assertEqual(pet.index, 0, 'Decode time must not skip the start of the action')
        self.assertEqual(clip[0].toImage().pixelColor(0, 0).alpha(), 0)
        pet.started -= pet.current['durationMs'] / 2000
        pet.animate()
        self.assertAlmostEqual(pet.index, len(clip) // 2, delta=1)
        self.assertEqual(pet.animation_status()['loadedAnimations'], 5)
        pet.play(pet.idles[0], 'idle')
        self.assertIsNone(pet._decode_job)
        self.assertEqual(pet.animation_status()['loadedAnimations'], 4)

    def test_pending_switches_keep_the_previous_pose_and_scale(self):
        from threading import Event
        gate = Event()
        pet = self.pet
        before = pet.snapshot_frame().toImage()
        with patch.object(WebMDecode, 'decode', side_effect=lambda path: gate.wait(3)):
            try:
                for action in (pet.manifest['quotaAnimation'], pet.variants[0]):
                    pet.play(action, 'variant')
                    self.assertEqual(pet.snapshot_frame().toImage(), before)
                    self.assertIs(pet.current, action)
            finally:
                gate.set()

    def test_broken_decoder_falls_back_to_idle_and_can_retry(self):
        pet = self.pet
        with patch.object(WebMDecode, 'decode', side_effect=ValueError('bad clip')):
            pet.play(pet.variants[0], 'variant')
            future = pet._decode_job[1]
            self.assertIsInstance(future.exception(timeout=3), ValueError)
            pet.animate()
        self.assertEqual(pet.mode, 'idle')
        self.assertEqual(pet.decode_errors, 1)
        self.assertIsNone(pet._decode_job)
        pet.play(pet.variants[0], 'variant')
        pet._decode_job[1].result(timeout=18)
        pet.animate()
        self.assertEqual(pet.mode, 'variant')

    def test_rapid_switch_and_shutdown_reap_the_decoder(self):
        pet = self.pet
        futures = []
        for item in pet.variants[:10]:
            pet.play(item, 'variant')
            futures.append(pet._decode_job[1])
        clip, future = pet._decode_job
        deadline = time.monotonic() + 5
        while clip.job._process is None and not future.done() and time.monotonic() < deadline:
            time.sleep(.001)
        child = clip.job._process
        self.assertIsNotNone(child)
        pet.close_decoder()
        self.assertTrue(all(f.done() for f in futures))
        self.assertIsNotNone(child.poll())
        self.assertIsNone(pet._decode_job)
        self.assertEqual(pet.decode_errors, 0)
