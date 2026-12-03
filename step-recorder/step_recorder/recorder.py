"""
Core recording engine: coordinates input listeners (mouse/keyboard),
screen capture, annotations, active window tracking, and step queues.
"""

import os
import sys
import time
import shutil
import tempfile
import threading
import queue
import platform
import functools
from datetime import datetime
from typing import Optional, List, Callable, Tuple, Set, Any
from PIL import Image

from pynput import mouse, keyboard

from .models import Step, SessionMetadata
from .config import RecorderConfig
from .capture import ScreenCapture
from .annotator import annotate_screenshot, has_ui_changed, draw_drag_arrow, generate_focus_crop
from .window_info import get_active_window_info, is_focused_element_password
from .i18n import t, I18nManager


def safe_print(msg: str) -> None:
    """Print to stdout safely handling any Windows console encoding limitations."""
    try:
        print(msg)
    except Exception:
        try:
            enc = getattr(sys.stdout, "encoding", "utf-8") or "utf-8"
            clean_msg = msg.encode(enc, errors="replace").decode(enc)
            print(clean_msg)
        except Exception:
            pass


# Spool folders older than this are leftovers from sessions that never closed cleanly
STALE_SPOOL_MAX_AGE_SECONDS = 3 * 24 * 3600

_MODIFIER_KEYS = {
    "ctrl": "ctrl", "ctrl_l": "ctrl", "ctrl_r": "ctrl",
    "alt": "alt", "alt_l": "alt", "alt_r": "alt", "alt_gr": "altgr",
    "shift": "shift", "shift_l": "shift", "shift_r": "shift",
    "cmd": "cmd", "cmd_l": "cmd", "cmd_r": "cmd",
}


def _key_letter(key) -> Optional[str]:
    """Base letter/digit of a key, even when Ctrl turns its char into a control code."""
    vk = getattr(key, "vk", None)
    if vk is not None and (0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A or 0x61 <= vk <= 0x7A):
        return chr(vk).lower()
    ch = getattr(key, "char", None)
    if ch and ch.isprintable():
        return ch.lower()
    return None


class _TypingContext:
    """Window details and pre-typing snapshot for one typing burst, gathered off the input hook."""

    def __init__(self, cursor_pos: Optional[Tuple[int, int]]):
        self.cursor_pos = cursor_pos
        self.win_details: Any = None
        self.snapshot: Optional[Image.Image] = None
        self.is_password = False
        self.ready = threading.Event()


class RecordingEngine:
    """Manages active capture session and event hooks."""

    def __init__(self, config: Optional[RecorderConfig] = None):
        self.config = config or RecorderConfig()
        I18nManager.set_language(getattr(self.config, "language", "vi"))
        self.capture = ScreenCapture()
        
        self.state = "idle"  # "idle", "recording", "paused", "stopped"
        self.steps: List[Step] = []
        self.metadata: Optional[SessionMetadata] = None
        
        self._mouse_listener: Optional[mouse.Listener] = None
        self._keyboard_listener: Optional[keyboard.Listener] = None
        
        # Debouncing & double-click tracking
        self._last_click_time = 0.0
        self._last_click_pos = (0, 0)
        self._last_click_button = None
        
        # UI ignore bounds (x1, y1, x2, y2) so recorder doesn't record clicks on its own window
        self._ignore_bounds: List[Tuple[int, int, int, int]] = []
        
        # Callbacks for UI updates
        self.on_step_added: Optional[Callable[[Step], None]] = None
        self.on_state_changed: Optional[Callable[[str], None]] = None
        
        self._lock = threading.Lock()
        self._apps_used: Set[str] = set()
        self._click_counter = 0
        self._step_counter = 0

        # Sequential background worker queue for strictly monotonic FIFO step execution
        self._event_queue: queue.Queue = queue.Queue()
        self._worker_thread: Optional[threading.Thread] = None
        self._worker_stop_event = threading.Event()

        # Smart Keystroke Aggregator
        self._text_buffer: List[str] = []
        self._text_buffer_lock = threading.Lock()
        self._text_flush_timer: Optional[threading.Timer] = None
        self._typing_win_details = None
        self._typing_cursor_pos: Optional[Tuple[int, int]] = None

        # Tiered Storage & L2 Disk Spooling
        self._spool_dir: Optional[str] = None
        # Every spool folder this engine created. Steps of an earlier session (e.g. still open
        # in the editor) keep reading from theirs, so all are removed together on close().
        self._spool_dirs: List[str] = []

        # After stop_recording() has drained in-flight work, late events must not add steps
        self._accept_pending_steps = False

        # Typing context for the current keystroke burst (filled in a background thread)
        self._typing_ctx: Optional[_TypingContext] = None

        # Keyboard modifiers currently held, and app hotkeys that must not be recorded as steps
        self._held_modifiers: Set[str] = set()
        self._suppressed_keys: Set[str] = set()
        self._suppressed_ctrl_alt_chars: Set[str] = set()

        # Tracking active asynchronous background tasks (clicks, drag, typing flush)
        self._active_async_tasks = 0
        self._async_tasks_lock = threading.Lock()

        # Mouse gesture & drag-and-drop state machine
        self._mouse_down_pos: Optional[Tuple[int, int]] = None
        self._mouse_down_time: float = 0.0
        self._mouse_down_button: Optional[mouse.Button] = None

        # Keystroke early snapshot
        self._typing_early_snapshot: Optional[Image.Image] = None
        self._typing_mon_left: int = 0
        self._typing_mon_top: int = 0

        # Scroll debounce tracker
        self._scroll_accum_dy: int = 0
        self._scroll_flush_timer: Optional[threading.Timer] = None
        self._scroll_cursor_pos: Optional[Tuple[int, int]] = None

        # Interval timer capture
        self._interval_timer_thread: Optional[threading.Thread] = None
        self._interval_stop_event = threading.Event()
        self._last_screen_for_timer: Optional[Image.Image] = None

    def _async_task_started(self) -> None:
        """Mark an asynchronous event capture task as started."""
        with self._async_tasks_lock:
            self._active_async_tasks += 1

    def _async_task_done(self) -> None:
        """Mark an asynchronous event capture task as completed."""
        with self._async_tasks_lock:
            self._active_async_tasks = max(0, self._active_async_tasks - 1)

    def _reserve_step_id(self) -> Optional[int]:
        """Atomically reserve the next monotonic step_id if within max_steps."""
        with self._lock:
            # "paused"/"stopped" still accept work that began while recording (a click waiting
            # for its result shot, typing flushed by the pause); new events are gated by the
            # listeners, which only act while recording.
            if self.state not in ("recording", "paused", "stopped"):
                return None
            if self.state == "stopped" and not self._accept_pending_steps:
                return None
            if self._step_counter >= self.config.max_steps:
                return None
            self._step_counter += 1
            return self._step_counter

    def _worker_loop(self) -> None:
        """Background worker processing events strictly sequentially in FIFO order."""
        while not self._worker_stop_event.is_set() or not self._event_queue.empty():
            try:
                task = self._event_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                if callable(task):
                    task()
            except Exception as e:
                safe_print(f"[StepRecorder] Worker error processing step: {e}")
            finally:
                self._event_queue.task_done()

    def drain_queue(self, timeout: float = 10.0) -> None:
        """Wait until all queued capture processing tasks and background dispatchers are completed."""
        start = time.time()
        while True:
            with self._async_tasks_lock:
                active = self._active_async_tasks
            unfinished = self._event_queue.unfinished_tasks
            if unfinished == 0 and active == 0:
                break
            if time.time() - start > timeout:
                safe_print("[StepRecorder] Warning: Timed out waiting for processing queue to drain.")
                break
            time.sleep(0.01)

    def _enqueue_or_execute(self, task_fn: Callable[[], Any], sync: bool = False) -> Any:
        """If worker thread is active, enqueue task; if sync requested, wait for queue. Otherwise run immediately."""
        if self._worker_thread and self._worker_thread.is_alive():
            self._event_queue.put(task_fn)
            if sync:
                self.drain_queue()
            return None
        else:
            return task_fn()

    def _commit_step(
        self,
        step_id: int,
        action_type: str,
        description: str,
        window_title: str,
        process_name: str,
        pid: Optional[int],
        ui_control: Optional[str],
        control_rect: Optional[Tuple[int, int, int, int]],
        window_rect: Optional[Tuple[int, int, int, int]],
        relative_cursor: Optional[Tuple[int, int]],
        cursor_x: Optional[int],
        cursor_y: Optional[int],
        raw_img: Image.Image,
        rel_cursor: Optional[Tuple[int, int]] = None,
        highlight_rect: Optional[Tuple[int, int, int, int]] = None,
        typed_text: Optional[str] = None,
        user_comment: Optional[str] = None,
        is_section_header: bool = False,
        section_title: Optional[str] = None,
        section_description: Optional[str] = None,
        drag_start: Optional[Tuple[int, int]] = None,
        drag_end: Optional[Tuple[int, int]] = None,
        drag_start_rel: Optional[Tuple[int, int]] = None,
        drag_end_rel: Optional[Tuple[int, int]] = None,
        image_before: Optional[Image.Image] = None,
        image_after: Optional[Image.Image] = None,
        log_tag: str = ""
    ) -> Step:
        """
        Unified step commit pipeline:
        Annotate screenshot, generate thumbnail & focus crop, spool to disk/RAM,
        append final Step to self.steps, print log, and notify listeners.
        """
        if process_name and process_name != "Unknown":
            self._apps_used.add(process_name)

        # 1. Annotate
        if action_type == "drag_and_drop" and drag_start_rel and drag_end_rel:
            annotated_img = draw_drag_arrow(
                raw_img,
                start_pos=drag_start_rel,
                end_pos=drag_end_rel,
                color_hex=self.config.highlight_color,
                step_id=step_id,
                show_badge=self.config.show_step_badge_on_screenshot
            )
        else:
            annotated_img = annotate_screenshot(
                raw_img,
                cursor_pos=rel_cursor,
                step_id=step_id,
                highlight_rect=highlight_rect,
                color_hex=self.config.highlight_color,
                radius=self.config.highlight_radius,
                style=self.config.highlight_style,
                show_badge=self.config.show_step_badge_on_screenshot
            )

        # 2. Focus Zoom Crop
        focus_crop_img: Optional[Image.Image] = None
        focus_center = rel_cursor or drag_end_rel or drag_start_rel
        if getattr(self.config, "enable_focus_zoom_crop", True) and focus_center:
            try:
                cw = getattr(self.config, "focus_crop_width", 440)
                ch = getattr(self.config, "focus_crop_height", 260)
                focus_crop_img = generate_focus_crop(annotated_img, focus_center, crop_size=(cw, ch))
            except Exception:
                focus_crop_img = None

        # 3. Thumbnail
        thumb_img = self.capture.create_thumbnail(annotated_img)

        # 4. Spool images
        (
            spool_raw, spool_ann, spool_thumb, spool_bef, spool_crop,
            raw_b, ann_b, thumb_b, bef_b, crop_b, mime
        ) = self._spool_step_images(
            step_id, raw_img, annotated_img, thumb_img,
            image_before=image_before, focus_crop=focus_crop_img
        )

        step = Step(
            step_id=step_id,
            timestamp=datetime.now(),
            action_type=action_type,
            description=description,
            window_title=window_title,
            process_name=process_name,
            pid=pid,
            ui_control=ui_control,
            control_rect=control_rect,
            window_rect=window_rect,
            relative_cursor=relative_cursor,
            cursor_x=cursor_x,
            cursor_y=cursor_y,
            drag_start=drag_start,
            drag_end=drag_end,
            image_cursor=rel_cursor,
            image_drag_start=drag_start_rel,
            image_drag_end=drag_end_rel,
            highlight_rect=highlight_rect,
            typed_text=typed_text,
            user_comment=user_comment,
            is_section_header=is_section_header,
            section_title=section_title,
            section_description=section_description,
            spool_raw_path=spool_raw,
            spool_annotated_path=spool_ann,
            spool_thumb_path=spool_thumb,
            spool_before_path=spool_bef,
            spool_focus_crop_path=spool_crop,
            raw_image_bytes=raw_b,
            annotated_image_bytes=ann_b,
            thumbnail_bytes=thumb_b,
            image_before_bytes=bef_b,
            focus_crop_bytes=crop_b,
            image_mime_type=mime
        )

        # Steps can finish out of order (a click waits for its result shot while a later key
        # press is processed), so insert by step_id to keep the list in event order.
        with self._lock:
            idx = len(self.steps)
            while idx > 0 and self.steps[idx - 1].step_id > step_id:
                idx -= 1
            self.steps.insert(idx, step)

        tag_str = f" ({log_tag})" if log_tag else ""
        safe_print(f"[StepRecorder] Step #{step_id}{tag_str}: {description}")

        if self.on_step_added:
            self.on_step_added(step)

        return step

    def _spool_step_images(
        self,
        step_id: int,
        raw_img: Image.Image,
        annotated_img: Image.Image,
        thumb_img: Image.Image,
        image_before: Optional[Image.Image] = None,
        focus_crop: Optional[Image.Image] = None
    ) -> Tuple[
        Optional[str], Optional[str], Optional[str], Optional[str], Optional[str],
        Optional[bytes], Optional[bytes], Optional[bytes], Optional[bytes], Optional[bytes], str
    ]:
        """
        Handle Tiered Storage for step screenshots:
        - If disk spooling enabled: save raw, annotated, before & crop to SSD temp files.
        - If disk spooling disabled: keep all bytes in RAM.
        """
        fmt = getattr(self.config, "image_format", "WEBP").upper()
        ext = "webp" if fmt == "WEBP" else "png"
        mime_type = "image/webp" if fmt == "WEBP" else "image/png"
        quality = getattr(self.config, "image_quality", 85)

        thumb_bytes = self.capture.image_to_bytes(thumb_img, format=fmt, quality=quality)

        if self._spool_dir and getattr(self.config, "enable_disk_spooling", True):
            raw_path = os.path.join(self._spool_dir, f"raw_step_{step_id:04d}.{ext}")
            ann_path = os.path.join(self._spool_dir, f"annotated_step_{step_id:04d}.{ext}")
            bef_path = None
            crop_path = None

            self.capture.save_image_to_file(raw_img, raw_path, format=fmt, quality=quality)
            self.capture.save_image_to_file(annotated_img, ann_path, format=fmt, quality=quality)

            if image_before:
                bef_path = os.path.join(self._spool_dir, f"before_step_{step_id:04d}.{ext}")
                self.capture.save_image_to_file(image_before, bef_path, format=fmt, quality=quality)

            if focus_crop:
                crop_path = os.path.join(self._spool_dir, f"crop_step_{step_id:04d}.{ext}")
                self.capture.save_image_to_file(focus_crop, crop_path, format=fmt, quality=quality)

            return (raw_path, ann_path, None, bef_path, crop_path, None, None, thumb_bytes, None, None, mime_type)
        else:
            raw_bytes = self.capture.image_to_bytes(raw_img, format=fmt, quality=quality)
            ann_bytes = self.capture.image_to_bytes(annotated_img, format=fmt, quality=quality)
            bef_bytes = self.capture.image_to_bytes(image_before, format=fmt, quality=quality) if image_before else None
            crop_bytes = self.capture.image_to_bytes(focus_crop, format=fmt, quality=quality) if focus_crop else None
            return (None, None, None, None, None, raw_bytes, ann_bytes, thumb_bytes, bef_bytes, crop_bytes, mime_type)

    def cleanup_spool(self, force: bool = False) -> None:
        """Remove every temporary disk spool directory this engine created."""
        dirs = list(self._spool_dirs)
        if self._spool_dir and self._spool_dir not in dirs:
            dirs.append(self._spool_dir)
        for d in dirs:
            try:
                if os.path.exists(d):
                    shutil.rmtree(d, ignore_errors=True)
            except Exception as e:
                safe_print(f"[StepRecorder] Warning cleaning spool dir: {e}")
        self._spool_dirs = []
        self._spool_dir = None

    @staticmethod
    def _sweep_stale_spools(base_dir: str) -> None:
        """Delete spool folders left behind by sessions that crashed or were never closed."""
        try:
            now = time.time()
            for name in os.listdir(base_dir):
                if not name.startswith("steprec_spool_"):
                    continue
                path = os.path.join(base_dir, name)
                try:
                    if os.path.isdir(path) and now - os.path.getmtime(path) > STALE_SPOOL_MAX_AGE_SECONDS:
                        shutil.rmtree(path, ignore_errors=True)
                except OSError:
                    pass
        except OSError:
            pass

    def close(self) -> None:
        """Release capture driver, drain worker queue, and clean up temporary spool resources."""
        self._stop_listeners()
        self.flush_text_buffer()
        self.drain_queue(timeout=5.0)
        self._worker_stop_event.set()
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=1.0)
            self._worker_thread = None
        if hasattr(self, "capture") and self.capture:
            try:
                self.capture.close()
            except Exception:
                pass
        self.cleanup_spool()

    def set_ignore_bounds(self, bounds: List[Tuple[int, int, int, int]]) -> None:
        """Set window regions where clicks should NOT trigger recordings."""
        with self._lock:
            valid_bounds = []
            for (x1, y1, x2, y2) in bounds:
                if x1 >= 0 and y1 >= 0 and x2 > x1 and y2 > y1:
                    valid_bounds.append((x1, y1, x2, y2))
            self._ignore_bounds = valid_bounds

    def is_in_ignored_region(self, x: int, y: int) -> bool:
        """Check if coordinates fall inside any ignored region (e.g. app toolbar)."""
        with self._lock:
            for (x1, y1, x2, y2) in self._ignore_bounds:
                if x1 <= x <= x2 and y1 <= y <= y2:
                    return True
        return False

    def start_recording(self, title: str = "Problem Steps Recording", description: str = "") -> None:
        """Start a new recording session and start sequential background worker."""
        if self.state == "recording":
            return

        self.steps.clear()
        self._apps_used.clear()
        self._click_counter = 0
        self._step_counter = 0
        self._accept_pending_steps = True
        self._last_screen_for_timer = None
        self._held_modifiers.clear()
        with self._text_buffer_lock:
            self._text_buffer.clear()
            self._typing_ctx = None

        # Reset and start the sequential processing worker
        while not self._event_queue.empty():
            try:
                self._event_queue.get_nowait()
                self._event_queue.task_done()
            except Exception:
                break

        self._worker_stop_event.clear()
        self._worker_thread = threading.Thread(
            target=self._worker_loop,
            name="StepRecorderWorker",
            daemon=True
        )
        self._worker_thread.start()

        session_id = datetime.now().strftime("rec_%Y%m%d_%H%M%S")
        if getattr(self.config, "enable_disk_spooling", True):
            base_dir = self.config.disk_spool_dir or tempfile.gettempdir()
            self._sweep_stale_spools(base_dir)
            self._spool_dir = os.path.join(base_dir, f"steprec_spool_{session_id}_{os.getpid()}")
            os.makedirs(self._spool_dir, exist_ok=True)
            if self._spool_dir not in self._spool_dirs:
                self._spool_dirs.append(self._spool_dir)
        else:
            self._spool_dir = None

        self.metadata = SessionMetadata(
            session_id=session_id,
            title=title,
            description=description,
            start_time=datetime.now(),
            os_name=f"{platform.system()} {platform.release()}",
            screen_resolution=self.capture.get_screen_resolution_str(),
            monitors_info=self.capture.get_detailed_monitors_info()
        )
        
        self.state = "recording"
        self._start_listeners()
        
        if self.on_state_changed:
            self.on_state_changed(self.state)

    def pause_recording(self) -> None:
        """Pause active recording."""
        if self.state == "recording":
            self.state = "paused"
            self.flush_text_buffer()
            self.drain_queue(timeout=5.0)
            if self.on_state_changed:
                self.on_state_changed(self.state)

    def resume_recording(self) -> None:
        """Resume active recording."""
        if self.state == "paused":
            self.state = "recording"
            if self.on_state_changed:
                self.on_state_changed(self.state)

    def stop_recording(self) -> None:
        """Stop and finalize active recording, draining sequential worker queue."""
        if self.state in ("recording", "paused"):
            self.state = "stopped"
            self.flush_text_buffer()
            self._stop_listeners()

            # Ensure all queued frames are fully processed and saved before returning
            self.drain_queue(timeout=10.0)
            self._accept_pending_steps = False
            self._worker_stop_event.set()
            if self._worker_thread and self._worker_thread.is_alive():
                self._worker_thread.join(timeout=2.0)
                self._worker_thread = None

            if self.metadata:
                self.metadata.end_time = datetime.now()
                self.metadata.total_steps = len(self.steps)
                self.metadata.apps_used = sorted(list(self._apps_used))
            
            if self.on_state_changed:
                self.on_state_changed(self.state)

    def add_comment(
        self,
        comment_text: str,
        highlight_rect: Optional[Tuple[int, int, int, int]] = None,
        is_section_header: bool = False,
        section_title: Optional[str] = None,
        section_description: Optional[str] = None
    ) -> None:
        """Manually insert a user comment/note step with a screenshot and optional section header."""
        if self.state in ("stopped", "idle"):
            return

        try:
            # Cursor pos if available
            try:
                m_ctrl = mouse.Controller()
                cur_x, cur_y = int(m_ctrl.position[0]), int(m_ctrl.position[1])
            except Exception:
                cur_x, cur_y = None, None

            win_details = get_active_window_info(cursor_pos=(cur_x, cur_y) if (cur_x is not None and cur_y is not None) else None)
            raw_img, mon_left, mon_top = self.capture.capture_for_event(
                cursor_pos=(cur_x, cur_y) if (cur_x is not None and cur_y is not None) else None,
                window_rect=win_details.window_rect,
                scope=getattr(self.config, "capture_scope", "cursor_monitor"),
                padding=getattr(self.config, "active_window_padding", 24)
            )

            step_id = self._reserve_step_id()
            if step_id is None:
                return
            
            adj_rect = None
            if highlight_rect:
                rx1, ry1, rx2, ry2 = highlight_rect
                adj_rect = (rx1 - mon_left, ry1 - mon_top, rx2 - mon_left, ry2 - mon_top)

            task = lambda: self._commit_step(
                step_id=step_id,
                action_type="comment",
                description=f"User Comment: {comment_text}",
                window_title=win_details.title,
                process_name=win_details.process_name,
                pid=win_details.pid,
                ui_control=win_details.ui_control,
                control_rect=getattr(win_details, "control_rect", None),
                window_rect=win_details.window_rect,
                relative_cursor=win_details.relative_cursor,
                cursor_x=cur_x,
                cursor_y=cur_y,
                raw_img=raw_img,
                highlight_rect=adj_rect,
                user_comment=comment_text,
                is_section_header=is_section_header,
                section_title=section_title,
                section_description=section_description,
                log_tag="Comment"
            )
            self._enqueue_or_execute(task, sync=True)
        except Exception as e:
            safe_print(f"[StepRecorder] Error adding comment: {e}")

    def flush_text_buffer(self, trigger_key: Optional[str] = None, sync: bool = False) -> None:
        """Flush any aggregated typing into a unified 'type_text' step."""
        with self._text_buffer_lock:
            if self._text_flush_timer:
                try:
                    self._text_flush_timer.cancel()
                except Exception:
                    pass
                self._text_flush_timer = None

            if not self._text_buffer:
                return

            typed_str = "".join(self._text_buffer).strip()
            self._text_buffer.clear()
            typing_ctx = self._typing_ctx
            win_details = self._typing_win_details
            cursor_pos = typing_ctx.cursor_pos if typing_ctx else self._typing_cursor_pos
            early_snapshot = self._typing_early_snapshot
            self._typing_ctx = None
            self._typing_win_details = None
            self._typing_cursor_pos = None
            self._typing_early_snapshot = None

        if not typed_str:
            return

        # Text typed while recording is kept even if it is flushed by a pause or a stop
        if self.state == "idle":
            return

        if sync or (self._worker_thread is None or not self._worker_thread.is_alive()):
            self._process_type_text_step(typed_str, trigger_key, win_details, cursor_pos, early_snapshot=early_snapshot, sync=True, typing_ctx=typing_ctx)
        else:
            self._async_task_started()
            def _runner():
                try:
                    self._process_type_text_step(typed_str, trigger_key, win_details, cursor_pos, early_snapshot=early_snapshot, sync=False, typing_ctx=typing_ctx)
                finally:
                    self._async_task_done()
            threading.Thread(target=_runner, daemon=True).start()

    def _fill_typing_context(self, ctx: _TypingContext) -> None:
        """Gather window details, password state and the pre-typing snapshot off the input hook."""
        try:
            ctx.win_details = get_active_window_info(cursor_pos=ctx.cursor_pos)
            ctx.is_password = bool(getattr(ctx.win_details, "is_password", False)) or is_focused_element_password()
            try:
                ctx.snapshot, _, _ = self.capture.capture_for_event(
                    cursor_pos=ctx.cursor_pos,
                    window_rect=ctx.win_details.window_rect if ctx.win_details else None,
                    scope=getattr(self.config, "capture_scope", "cursor_monitor"),
                    padding=getattr(self.config, "active_window_padding", 24)
                )
            except Exception:
                ctx.snapshot = None
        except Exception as e:
            safe_print(f"[StepRecorder] Error preparing typing context: {e}")
        finally:
            ctx.ready.set()

    def _process_type_text_step(
        self,
        typed_str: str,
        trigger_key: Optional[str],
        win_details: Optional[Any],
        cursor_pos: Optional[Tuple[int, int]],
        early_snapshot: Optional[Image.Image] = None,
        sync: bool = False,
        typing_ctx: Optional[_TypingContext] = None
    ) -> None:
        """Create and record an aggregated type_text step."""
        try:
            ctx_pwd = False
            if typing_ctx is not None:
                typing_ctx.ready.wait(timeout=3.0)
                win_details = typing_ctx.win_details or win_details
                early_snapshot = typing_ctx.snapshot if typing_ctx.snapshot is not None else early_snapshot
                ctx_pwd = typing_ctx.is_password
            if not win_details:
                win_details = get_active_window_info(cursor_pos)

            # Mask if either the field focused when typing began or the one focused now is a password
            # field. The control under the mouse cursor is not a reliable signal for keyboard input.
            is_pwd = ctx_pwd or getattr(win_details, "is_password", False) or is_focused_element_password()
            display_text = "••••••••" if is_pwd else typed_str

            step_id = self._reserve_step_id()
            if step_id is None:
                return

            raw_img, mon_left, mon_top = self.capture.capture_for_event(
                cursor_pos=cursor_pos,
                window_rect=win_details.window_rect,
                scope=getattr(self.config, "capture_scope", "cursor_monitor"),
                padding=getattr(self.config, "active_window_padding", 24)
            )

            control_label = win_details.ui_control
            key_suffix = f" ({trigger_key.upper()})" if trigger_key in ("enter", "tab") else ""
            if control_label:
                desc = t("action_type_text_control", text=display_text + key_suffix, control=control_label, window=win_details.title)
            else:
                desc = t("action_type_text", text=display_text + key_suffix, window=win_details.title)

            adj_rect = None
            ctrl_rect = getattr(win_details, "control_rect", None)
            if ctrl_rect:
                rx, ry, rw, rh = ctrl_rect
                adj_rect = (rx - mon_left, ry - mon_top, rx + rw - mon_left, ry + rh - mon_top)

            rel_cursor = (cursor_pos[0] - mon_left, cursor_pos[1] - mon_top) if cursor_pos else None

            task = lambda: self._commit_step(
                step_id=step_id,
                action_type="type_text",
                description=desc,
                window_title=win_details.title,
                process_name=win_details.process_name,
                pid=win_details.pid,
                ui_control=win_details.ui_control,
                control_rect=ctrl_rect,
                window_rect=win_details.window_rect,
                relative_cursor=win_details.relative_cursor,
                cursor_x=cursor_pos[0] if cursor_pos else None,
                cursor_y=cursor_pos[1] if cursor_pos else None,
                raw_img=raw_img,
                rel_cursor=rel_cursor,
                highlight_rect=adj_rect,
                typed_text=display_text,
                image_before=early_snapshot,
                log_tag="Type Text"
            )
            self._enqueue_or_execute(task, sync=sync)
        except Exception as e:
            safe_print(f"[StepRecorder] Error processing type text: {e}")

    # Internal listeners and handlers
    def _start_listeners(self) -> None:
        """Initialize and start input event listeners."""
        if self.config.capture_clicks:
            listeners_kwargs = {"on_click": self._on_mouse_click}
            if getattr(self.config, "enable_scroll_capture", False):
                listeners_kwargs["on_scroll"] = self._on_mouse_scroll
            self._mouse_listener = mouse.Listener(**listeners_kwargs)
            self._mouse_listener.daemon = True
            self._mouse_listener.start()

        if self.config.capture_keys:
            self._keyboard_listener = keyboard.Listener(
                on_press=self._on_key_press,
                on_release=self._on_key_release
            )
            self._keyboard_listener.daemon = True
            self._keyboard_listener.start()

        if getattr(self.config, "interval_capture_seconds", 0) > 0:
            self._start_interval_timer()

    def _stop_listeners(self) -> None:
        """Stop input listeners and periodic timers."""
        self._stop_interval_timer()
        if self._mouse_listener:
            try:
                self._mouse_listener.stop()
            except Exception:
                pass
            self._mouse_listener = None

        if self._keyboard_listener:
            try:
                self._keyboard_listener.stop()
            except Exception:
                pass
            self._keyboard_listener = None

    def _on_mouse_click(self, x: int, y: int, button: mouse.Button, pressed: bool) -> None:
        """Triggered on mouse click event."""
        if self.state != "recording":
            return
        with self._lock:
            if self._step_counter >= self.config.max_steps:
                return

        if self.is_in_ignored_region(x, y):
            return

        # Flush any pending text before processing mouse actions
        self.flush_text_buffer()

        if getattr(self.config, "enable_mouse_up_trigger", True):
            if pressed:
                # Mouse Down: record start position & timestamp
                self._mouse_down_pos = (x, y)
                self._mouse_down_time = time.time()
                self._mouse_down_button = button
                return
            else:
                # Mouse Up: evaluate gesture (Click vs Drag)
                down_pos = self._mouse_down_pos or (x, y)
                down_time = self._mouse_down_time or time.time()
                self._mouse_down_pos = None

                dx = x - down_pos[0]
                dy = y - down_pos[1]
                dist = (dx * dx + dy * dy) ** 0.5
                threshold = getattr(self.config, "drag_threshold_px", 10)

                if getattr(self.config, "enable_drag_capture", True) and dist >= threshold:
                    self._click_counter += 1
                    click_id = self._click_counter
                    self._async_task_started()
                    def _drag_runner():
                        try:
                            self._process_drag_event(down_pos, (x, y), button, click_id, sync=False)
                        finally:
                            self._async_task_done()
                    threading.Thread(target=_drag_runner, daemon=True).start()
                    return

                # Regular click upon release
                now = time.time()
                is_double_click = False
                if (
                    self.config.capture_double_clicks
                    and button == self._last_click_button
                    and (now - self._last_click_time) < 0.38
                    and abs(x - self._last_click_pos[0]) < 8
                    and abs(y - self._last_click_pos[1]) < 8
                ):
                    is_double_click = True

                self._last_click_time = now
                self._last_click_pos = (x, y)
                self._last_click_button = button

                self._click_counter += 1
                click_id = self._click_counter

                self._async_task_started()
                def _click_runner():
                    try:
                        self._process_click_event(x, y, button, is_double_click, click_id, sync=False)
                    finally:
                        self._async_task_done()
                threading.Thread(target=_click_runner, daemon=True).start()
        else:
            # Legacy mode: trigger on Mouse Down
            if not pressed:
                return
            now = time.time()
            is_double_click = False
            if (
                self.config.capture_double_clicks
                and button == self._last_click_button
                and (now - self._last_click_time) < 0.38
                and abs(x - self._last_click_pos[0]) < 8
                and abs(y - self._last_click_pos[1]) < 8
            ):
                is_double_click = True

            self._last_click_time = now
            self._last_click_pos = (x, y)
            self._last_click_button = button

            self._click_counter += 1
            click_id = self._click_counter

            self._async_task_started()
            def _legacy_click_runner():
                try:
                    self._process_click_event(x, y, button, is_double_click, click_id, sync=False)
                finally:
                    self._async_task_done()
            threading.Thread(target=_legacy_click_runner, daemon=True).start()

    def _process_drag_event(
        self,
        start_pos: Tuple[int, int],
        end_pos: Tuple[int, int],
        button: mouse.Button,
        click_id: int = 0,
        sync: bool = False
    ) -> None:
        """Process Drag & Drop action step with directional trajectory arrow."""
        try:
            win_details = get_active_window_info(cursor_pos=start_pos)
            raw_img, mon_left, mon_top = self.capture.capture_for_event(
                cursor_pos=end_pos,
                window_rect=win_details.window_rect,
                scope=getattr(self.config, "capture_scope", "cursor_monitor"),
                padding=getattr(self.config, "active_window_padding", 24)
            )

            step_id = self._reserve_step_id()
            if step_id is None:
                return

            rel_start = (start_pos[0] - mon_left, start_pos[1] - mon_top)
            rel_end = (end_pos[0] - mon_left, end_pos[1] - mon_top)

            if win_details.ui_control:
                desc = t("action_drag_and_drop_control", control=win_details.ui_control, x1=start_pos[0], y1=start_pos[1], x2=end_pos[0], y2=end_pos[1], window=win_details.title)
            else:
                desc = t("action_drag_and_drop", x1=start_pos[0], y1=start_pos[1], x2=end_pos[0], y2=end_pos[1], window=win_details.title)

            task = lambda: self._commit_step(
                step_id=step_id,
                action_type="drag_and_drop",
                description=desc,
                window_title=win_details.title,
                process_name=win_details.process_name,
                pid=win_details.pid,
                ui_control=win_details.ui_control,
                control_rect=getattr(win_details, "control_rect", None),
                window_rect=win_details.window_rect,
                relative_cursor=win_details.relative_cursor,
                cursor_x=end_pos[0],
                cursor_y=end_pos[1],
                raw_img=raw_img,
                rel_cursor=rel_end,
                drag_start=start_pos,
                drag_end=end_pos,
                drag_start_rel=rel_start,
                drag_end_rel=rel_end,
                log_tag="Drag & Drop"
            )
            self._enqueue_or_execute(task, sync=sync)
        except Exception as e:
            safe_print(f"[StepRecorder] Error processing drag: {e}")

    def _on_mouse_scroll(self, x: int, y: int, dx: int, dy: int) -> None:
        """Triggered on mouse scroll event."""
        if self.state != "recording":
            return
        if not getattr(self.config, "enable_scroll_capture", False):
            return

        with self._lock:
            if self._step_counter >= self.config.max_steps:
                return

        self._scroll_accum_dy += dy
        self._scroll_cursor_pos = (x, y)

        if self._scroll_flush_timer:
            try:
                self._scroll_flush_timer.cancel()
            except Exception:
                pass

        self._scroll_flush_timer = threading.Timer(0.45, self._flush_scroll_event)
        self._scroll_flush_timer.daemon = True
        self._scroll_flush_timer.start()

    def _flush_scroll_event(self) -> None:
        """Flush debounced scroll into a single step."""
        accum = self._scroll_accum_dy
        pos = self._scroll_cursor_pos
        self._scroll_accum_dy = 0
        if accum == 0 or self.state != "recording":
            return

        direction = "Xuống (Down)" if accum < 0 else "Lên (Up)"
        win_details = get_active_window_info(cursor_pos=pos)

        raw_img, mon_left, mon_top = self.capture.capture_for_event(
            cursor_pos=pos,
            window_rect=win_details.window_rect,
            scope=getattr(self.config, "capture_scope", "cursor_monitor"),
            padding=getattr(self.config, "active_window_padding", 24)
        )

        step_id = self._reserve_step_id()
        if step_id is None:
            return

        rel_pos = (pos[0] - mon_left, pos[1] - mon_top) if pos else None
        desc = t("action_scroll", direction=direction, window=win_details.title)

        task = lambda: self._commit_step(
            step_id=step_id,
            action_type="scroll",
            description=desc,
            window_title=win_details.title,
            process_name=win_details.process_name,
            pid=win_details.pid,
            ui_control=win_details.ui_control,
            control_rect=getattr(win_details, "control_rect", None),
            window_rect=win_details.window_rect,
            relative_cursor=win_details.relative_cursor,
            cursor_x=pos[0] if pos else None,
            cursor_y=pos[1] if pos else None,
            raw_img=raw_img,
            rel_cursor=rel_pos,
            log_tag="Scroll"
        )
        self._enqueue_or_execute(task, sync=False)

    def _start_interval_timer(self) -> None:
        """Start background interval timer capture thread (keeps running across pause/resume)."""
        interval = getattr(self.config, "interval_capture_seconds", 0)
        if interval <= 0:
            return
        # Each timer thread owns its stop event, so a thread from a previous session that is
        # still waiting can never be revived by the next start_recording().
        stop_evt = threading.Event()
        self._interval_stop_event = stop_evt
        self._last_screen_for_timer = None

        def _loop():
            while not stop_evt.wait(interval):
                if self.state != "recording":
                    continue  # paused: skip this tick, resume capturing after resume_recording()
                try:
                    win_details = get_active_window_info()
                    raw_img, mon_left, mon_top = self.capture.capture_for_event(
                        scope=getattr(self.config, "capture_scope", "cursor_monitor")
                    )
                    if self._last_screen_for_timer is not None:
                        if not has_ui_changed(self._last_screen_for_timer, raw_img, win1=win_details.title, win2=win_details.title):
                            continue
                    self._last_screen_for_timer = raw_img.copy()

                    step_id = self._reserve_step_id()
                    if step_id is None:
                        continue

                    desc = t("action_timer_capture", window=win_details.title)
                    task = functools.partial(
                        self._commit_step,
                        step_id=step_id,
                        action_type="timer_capture",
                        description=desc,
                        window_title=win_details.title,
                        process_name=win_details.process_name,
                        pid=win_details.pid,
                        ui_control=None,
                        control_rect=None,
                        window_rect=win_details.window_rect,
                        relative_cursor=None,
                        cursor_x=None,
                        cursor_y=None,
                        raw_img=raw_img,
                        log_tag=f"Timer {interval}s"
                    )
                    self._enqueue_or_execute(task, sync=False)
                except Exception as e:
                    safe_print(f"[StepRecorder] Error in interval timer capture: {e}")

        self._interval_timer_thread = threading.Thread(target=_loop, daemon=True)
        self._interval_timer_thread.start()

    def _stop_interval_timer(self) -> None:
        """Stop background interval timer capture thread."""
        self._interval_stop_event.set()
        self._interval_timer_thread = None

    def _process_click_event(
        self,
        x: int,
        y: int,
        button: mouse.Button,
        is_double_click: bool,
        click_id: int = 0,
        sync: bool = True
    ) -> None:
        """Fast capture dispatcher: immediate screen grab, delayed 2nd grab if enabled, then enqueue to sequential worker."""
        try:
            # 1. Single capture mode delay if dual capture is disabled
            if not getattr(self.config, "dual_capture_on_click", True):
                if self.config.screenshot_delay_ms > 0:
                    time.sleep(self.config.screenshot_delay_ms / 1000.0)

            # Rich window and control inspection at click moment
            win_details = get_active_window_info(cursor_pos=(x, y))
            window_title = win_details.title
            process_name = win_details.process_name

            # 2. First capture: Immediate screen at the moment of click
            raw_img, mon_left, mon_top = self.capture.capture_for_event(
                cursor_pos=(x, y),
                window_rect=win_details.window_rect,
                scope=getattr(self.config, "capture_scope", "cursor_monitor"),
                padding=getattr(self.config, "active_window_padding", 24)
            )

            # Atomically reserve step ID
            step_id = self._reserve_step_id()
            if step_id is None:
                return

            rel_x = x - mon_left
            rel_y = y - mon_top

            btn_name = "Left" if button == mouse.Button.left else ("Right" if button == mouse.Button.right else "Middle")
            action_type = "double_click" if is_double_click else (f"{btn_name.lower()}_click")

            # Localized enriched action description (PSR style)
            if is_double_click:
                if win_details.ui_control:
                    desc = t("action_double_click_control", control=win_details.ui_control, x=x, y=y, window=window_title)
                else:
                    desc = t("action_double_click", x=x, y=y, window=window_title)
            elif button == mouse.Button.right:
                if win_details.ui_control:
                    desc = t("action_right_click_control", control=win_details.ui_control, x=x, y=y, window=window_title)
                else:
                    desc = t("action_right_click", x=x, y=y, window=window_title)
            else:
                if win_details.ui_control:
                    desc = t("action_left_click_control", control=win_details.ui_control, x=x, y=y, window=window_title)
                else:
                    desc = t("action_left_click", x=x, y=y, window=window_title)

            # Check if Unified Dual Capture is active
            use_unified = getattr(self.config, "unified_dual_capture", True)

            # If dual capture is disabled, commit task1 immediately and return
            if not getattr(self.config, "dual_capture_on_click", True):
                task1 = lambda: self._commit_step(
                    step_id=step_id,
                    action_type=action_type,
                    description=desc,
                    window_title=window_title,
                    process_name=process_name,
                    pid=win_details.pid,
                    ui_control=win_details.ui_control,
                    control_rect=getattr(win_details, "control_rect", None),
                    window_rect=win_details.window_rect,
                    relative_cursor=win_details.relative_cursor,
                    cursor_x=x,
                    cursor_y=y,
                    raw_img=raw_img,
                    rel_cursor=(rel_x, rel_y),
                    log_tag="Click"
                )
                self._enqueue_or_execute(task1, sync=sync)
                return

            # Dual Capture enabled: wait delay_ms and capture result
            delay_ms = getattr(self.config, "second_capture_delay_ms", 20)
            if delay_ms > 0:
                time.sleep(delay_ms / 1000.0)

            # The click itself was captured above and its step_id is reserved, so it must be
            # committed. Only the delayed "result" shot is skipped when recording is no longer
            # active or the user has already clicked again (the next click shows the result).
            superseded = click_id > 0 and self._click_counter > click_id
            if self.state != "recording" or superseded:
                task_action_only = lambda: self._commit_step(
                    step_id=step_id,
                    action_type=action_type,
                    description=desc,
                    window_title=window_title,
                    process_name=process_name,
                    pid=win_details.pid,
                    ui_control=win_details.ui_control,
                    control_rect=getattr(win_details, "control_rect", None),
                    window_rect=win_details.window_rect,
                    relative_cursor=win_details.relative_cursor,
                    cursor_x=x,
                    cursor_y=y,
                    raw_img=raw_img,
                    rel_cursor=(rel_x, rel_y),
                    log_tag="Click"
                )
                self._enqueue_or_execute(task_action_only, sync=sync)
                return

            # Capture 2: Result screen after delay
            win_details2 = get_active_window_info(cursor_pos=(x, y))
            win2_title = win_details2.title
            proc2_name = win_details2.process_name

            raw_img2, mon_left2, mon_top2 = self.capture.capture_for_event(
                cursor_pos=(x, y),
                window_rect=win_details2.window_rect,
                scope=getattr(self.config, "capture_scope", "cursor_monitor"),
                padding=getattr(self.config, "active_window_padding", 24)
            )

            # Smart Auto-Detection: Check if UI actually changed
            has_change = True
            if getattr(self.config, "dual_capture_smart_detect", True):
                has_change = has_ui_changed(
                    raw_img, raw_img2,
                    click_pos=(rel_x, rel_y),
                    win1=window_title,
                    win2=win2_title
                )

            if not has_change:
                safe_print(f"[StepRecorder] Giao diện không đổi -> Tự động giữ 1 ảnh cho Bước #{step_id}.")
                task_single = lambda: self._commit_step(
                    step_id=step_id,
                    action_type=action_type,
                    description=desc,
                    window_title=window_title,
                    process_name=process_name,
                    pid=win_details.pid,
                    ui_control=win_details.ui_control,
                    control_rect=getattr(win_details, "control_rect", None),
                    window_rect=win_details.window_rect,
                    relative_cursor=win_details.relative_cursor,
                    cursor_x=x,
                    cursor_y=y,
                    raw_img=raw_img,
                    rel_cursor=(rel_x, rel_y),
                    log_tag="Click"
                )
                self._enqueue_or_execute(task_single, sync=sync)
                return

            if use_unified:
                # UNIFIED MODE: Commit 1 step with image_before=raw_img, main image=raw_img2
                task_unified = lambda: self._commit_step(
                    step_id=step_id,
                    action_type=action_type,
                    description=desc,
                    window_title=win2_title or window_title,
                    process_name=proc2_name or process_name,
                    pid=win_details2.pid or win_details.pid,
                    ui_control=win_details.ui_control,
                    control_rect=getattr(win_details, "control_rect", None),
                    window_rect=win_details2.window_rect or win_details.window_rect,
                    relative_cursor=win_details.relative_cursor,
                    cursor_x=x,
                    cursor_y=y,
                    raw_img=raw_img2,
                    rel_cursor=(rel_x, rel_y),
                    image_before=raw_img,
                    image_after=raw_img2,
                    log_tag="Unified Click (Action+Result)"
                )
                self._enqueue_or_execute(task_unified, sync=sync)
            else:
                # LEGACY 2-STEP MODE: Commit Task 1 (Action), then Task 2 (Result)
                task1 = lambda: self._commit_step(
                    step_id=step_id,
                    action_type=action_type,
                    description=desc,
                    window_title=window_title,
                    process_name=process_name,
                    pid=win_details.pid,
                    ui_control=win_details.ui_control,
                    control_rect=getattr(win_details, "control_rect", None),
                    window_rect=win_details.window_rect,
                    relative_cursor=win_details.relative_cursor,
                    cursor_x=x,
                    cursor_y=y,
                    raw_img=raw_img,
                    rel_cursor=(rel_x, rel_y),
                    log_tag="Click 1/2 - Chụp ngay"
                )
                self._enqueue_or_execute(task1, sync=False)

                step_id2 = self._reserve_step_id()
                if step_id2 is not None:
                    if win2_title and win2_title != window_title:
                        desc2 = t("action_click_result_switched", delay=delay_ms, window=win2_title)
                    else:
                        desc2 = t("action_click_result", delay=delay_ms, window=window_title)

                    task2 = lambda: self._commit_step(
                        step_id=step_id2,
                        action_type="click_result",
                        description=desc2,
                        window_title=win2_title,
                        process_name=proc2_name,
                        pid=win_details2.pid,
                        ui_control=win_details2.ui_control,
                        control_rect=None,
                        window_rect=win_details2.window_rect,
                        relative_cursor=win_details2.relative_cursor,
                        cursor_x=None,
                        cursor_y=None,
                        raw_img=raw_img2,
                        rel_cursor=None,
                        log_tag=f"Click 2/2 - Kết quả sau {delay_ms}ms"
                    )
                    self._enqueue_or_execute(task2, sync=sync)

        except Exception as e:
            safe_print(f"[StepRecorder] Error processing click: {e}")

    def set_suppressed_hotkeys(self, key_names, ctrl_alt_chars) -> None:
        """Keys the app uses as its own hotkeys (e.g. "f9", Ctrl+Alt+"c"): never recorded as steps."""
        self._suppressed_keys = {k.lower() for k in key_names}
        self._suppressed_ctrl_alt_chars = {c.lower() for c in ctrl_alt_chars}

    def _on_key_release(self, key) -> None:
        """Track modifier release so shortcuts can be told apart from typing."""
        name = getattr(key, "name", None) if isinstance(key, keyboard.Key) else None
        mod = _MODIFIER_KEYS.get(name or "")
        if mod:
            self._held_modifiers.discard(mod)

    def _on_key_press(self, key) -> None:
        """
        Triggered on key press event.

        Runs inside the OS keyboard hook: anything slow here (UI Automation, screen capture)
        delays the user's typing and can make Windows silently remove the hook, so that
        work is handed to background threads.
        """
        key_name = ""
        is_special = False

        try:
            if isinstance(key, keyboard.Key):
                key_name = key.name
                is_special = True
            elif hasattr(key, "char") and key.char:
                key_name = key.char
        except Exception:
            return

        mod = _MODIFIER_KEYS.get(key_name) if is_special else None
        if mod:
            self._held_modifiers.add(mod)
            return

        if self.state != "recording":
            return
        with self._lock:
            if self._step_counter >= self.config.max_steps:
                return

        held = self._held_modifiers
        # AltGr reports Ctrl+Alt on Windows but types characters, so it is not a shortcut
        is_shortcut = (not is_special) and bool(held & {"ctrl", "alt", "cmd"}) and "altgr" not in held
        letter = _key_letter(key) if not is_special else None

        # The app's own hotkeys (F7..F11, Ctrl+Alt+S/P/C/M/R/O) control the recorder: not steps
        if is_special and key_name.lower() in self._suppressed_keys:
            self.flush_text_buffer()
            return
        if is_shortcut and {"ctrl", "alt"} <= held and letter in self._suppressed_ctrl_alt_chars:
            self.flush_text_buffer()
            return

        if is_shortcut:
            # Ctrl+C and the like: record the shortcut, never add its control code to typed text
            order = [m for m in ("ctrl", "alt", "shift", "cmd") if m in held]
            key_name = "+".join(order + [letter or key_name])
            is_special = True

        # Always capture current mouse cursor position so key presses also have coordinates
        try:
            m_ctrl = mouse.Controller()
            cur_x, cur_y = int(m_ctrl.position[0]), int(m_ctrl.position[1])
        except Exception:
            cur_x, cur_y = None, None

        # Smart Keystroke Aggregator
        if getattr(self.config, "enable_keystroke_aggregator", True):
            # Normal printable characters or space
            if not is_special or key == keyboard.Key.space:
                char_to_add = " " if key == keyboard.Key.space else key_name
                with self._text_buffer_lock:
                    if self._text_flush_timer:
                        try:
                            self._text_flush_timer.cancel()
                        except Exception:
                            pass
                    if not self._text_buffer:
                        cursor_tuple = (cur_x, cur_y) if (cur_x is not None and cur_y is not None) else None
                        ctx = _TypingContext(cursor_tuple)
                        self._typing_ctx = ctx
                        threading.Thread(target=self._fill_typing_context, args=(ctx,), daemon=True).start()
                    self._text_buffer.append(char_to_add)
                    timeout_sec = getattr(self.config, "keystroke_flush_timeout_ms", 1200) / 1000.0
                    self._text_flush_timer = threading.Timer(timeout_sec, lambda: self.flush_text_buffer())
                    self._text_flush_timer.daemon = True
                    self._text_flush_timer.start()
                return

            # Backspace inside buffer
            if key == keyboard.Key.backspace:
                with self._text_buffer_lock:
                    if self._text_buffer:
                        self._text_buffer.pop()
                        if self._text_flush_timer:
                            try:
                                self._text_flush_timer.cancel()
                            except Exception:
                                pass
                        timeout_sec = getattr(self.config, "keystroke_flush_timeout_ms", 1200) / 1000.0
                        self._text_flush_timer = threading.Timer(timeout_sec, lambda: self.flush_text_buffer())
                        self._text_flush_timer.daemon = True
                        self._text_flush_timer.start()
                        return

            # Enter / Tab commits typed text with suffix
            if key in (keyboard.Key.enter, keyboard.Key.tab):
                with self._text_buffer_lock:
                    has_buffered = len(self._text_buffer) > 0
                if has_buffered:
                    self.flush_text_buffer(trigger_key=key_name)
                    return

        # Flush any remaining buffer before special standalone keys
        self.flush_text_buffer()

        if self.config.special_keys_only and not is_special:
            return

        self._async_task_started()

        def _key_runner():
            try:
                self._process_key_event(key_name, cur_x, cur_y, sync=False, mask_if_password=not is_special)
            finally:
                self._async_task_done()

        threading.Thread(target=_key_runner, daemon=True).start()

    def _process_key_event(
        self,
        key_name: str,
        cur_x: Optional[int],
        cur_y: Optional[int],
        sync: bool = True,
        mask_if_password: bool = False
    ) -> None:
        """Process keyboard action step."""
        try:
            # Never log individual characters typed into a password field
            if mask_if_password and is_focused_element_password():
                key_name = "•"

            if self.config.screenshot_delay_ms > 0:
                time.sleep(self.config.screenshot_delay_ms / 1000.0)

            cursor_tuple = (cur_x, cur_y) if (cur_x is not None and cur_y is not None) else None
            win_details = get_active_window_info(cursor_pos=cursor_tuple)

            raw_img, mon_left, mon_top = self.capture.capture_for_event(
                cursor_pos=cursor_tuple,
                window_rect=win_details.window_rect,
                scope=getattr(self.config, "capture_scope", "cursor_monitor"),
                padding=getattr(self.config, "active_window_padding", 24)
            )

            step_id = self._reserve_step_id()
            if step_id is None:
                return

            desc = t("action_key_press", key=key_name.upper(), window=win_details.title)
            rel_cursor = (cur_x - mon_left, cur_y - mon_top) if cursor_tuple else None

            task = lambda: self._commit_step(
                step_id=step_id,
                action_type="key_press",
                description=desc,
                window_title=win_details.title,
                process_name=win_details.process_name,
                pid=win_details.pid,
                ui_control=win_details.ui_control,
                control_rect=getattr(win_details, "control_rect", None),
                window_rect=win_details.window_rect,
                relative_cursor=win_details.relative_cursor,
                cursor_x=cur_x,
                cursor_y=cur_y,
                raw_img=raw_img,
                rel_cursor=rel_cursor
            )
            self._enqueue_or_execute(task, sync=sync)
        except Exception as e:
            safe_print(f"[StepRecorder] Error processing key: {e}")
