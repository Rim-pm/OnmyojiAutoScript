import os
import time
from collections import deque
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from module.base.decorator import cached_property
from module.base.timer import Timer
from module.base.utils import get_color, image_size, limit_in, save_image
from module.device.env import IS_WINDOWS
from module.device.method.adb import Adb
from module.device.method.windows import Window
from module.device.method.droidcast import DroidCast
from module.device.method.scrcpy import Scrcpy
from module.device.method.nemu_ipc import NemuIpc
from module.device.method.utils import (is_blank_screenshot, frame_signature,
                                        frame_similarity, frame_signature_distance)
from module.exception import RequestHumanTakeover, ScriptError
from module.logger import logger


class Screenshot(Adb, DroidCast, Scrcpy, Window, NemuIpc):
    _screen_size_checked = False
    _screen_black_checked = False
    _minicap_uninstalled = False
    _screenshot_interval = Timer(0.1)
    _last_save_time = {}
    image: np.ndarray

    # 连续空帧达到阈值且窗口自身重绘也救不回来时，改走与 serial 绑定的 ADB 截图
    BLANK_FRAME_FALLBACK_THRESHOLD = 10
    # 兜底状态下每隔多久试一次原截图方法，恢复后自动切回
    FALLBACK_RECHECK_INTERVAL = 60
    # 一次兜底探测失败后的冷却时间
    FALLBACK_PROBE_COOLDOWN = 30

    # ---- 虚拟屏帧校验 ----------------------------------------------------
    # `is_blank_screenshot` 只认整屏单色。UU 虚拟屏启动模拟器时 BitBlt 还会
    # 返回「有内容但失真」的帧：冻结的旧画面、桌面残留、被缩放/错位的画面。
    # 这类帧 std 并不低，页面识别却连续 `Page detect miss`，且不会打出任何
    # blank/PrintWindow 告警（11-12 御魂3、11-13 御魂2 的卡死会话即如此）。
    # 用 ADB `screencap`（直接读 Android framebuffer，不受 DWM/虚拟屏影响）
    # 作为真值帧做结构比对，才能把这一类也捞出来。
    # 窗口帧与 ADB 真值帧的结构相似度下限，低于它判为窗口通道失真。
    # 实测：同一画面（含 10px 偏移 / 噪声 / 亮度 / 通道顺序差异）> 0.95；
    # 缩放裁切 0.80、上下错位 20px 0.86、纯色空帧 0.08、异页面 < 0.55。
    FRAME_SIMILARITY_THRESHOLD = 0.90
    # 相邻两帧缩略图的平均绝对差低于此值视为「截图通道没在更新」
    FRAME_STALL_MAD = 0.4
    # 连续多少帧几乎不变触发一次真值校验（0.3s/帧时约 6 秒）
    FRAME_STALL_VERIFY_FRAMES = 20
    # 稳态下每隔多久做一次真值校验
    FRAME_VERIFY_INTERVAL = 30
    # 两次真值校验的最小间隔，ADB 抓帧有成本
    FRAME_VERIFY_COOLDOWN = 8
    # 启动后前 N 帧内最多做几次真值校验（虚拟屏问题都发生在启动期）
    FRAME_VERIFY_START_FRAMES = 30
    FRAME_VERIFY_START_TRIES = 2
    # 单次 ADB 真值抓帧超时；校验是旁路探测，必须快速失败
    FRAME_VERIFY_ADB_TIMEOUT = 3

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        super(Window, self).__init__(*args, **kwargs)

    @cached_property
    def screenshot_methods(self):
        return {
            'ADB': self.screenshot_adb,
            'ADB_nc': self.screenshot_adb_nc,
            'uiautomator2': self.screenshot_uiautomator2,
            # 'aScreenCap': self.screenshot_ascreencap,
            # 'aScreenCap_nc': self.screenshot_ascreencap_nc,
            'DroidCast': self.screenshot_droidcast,
            'DroidCast_raw': self.screenshot_droidcast_raw,
            'scrcpy': self.screenshot_scrcpy,
            'window_background': self.screenshot_window_background if IS_WINDOWS else None,
            'nemu_ipc': self.screenshot_nemu_ipc
        }

    def _log_throttled(self, attr, interval, message, level='warning'):
        """同类告警按时间间隔限频，避免空帧时每帧刷屏。"""
        now = time.time()
        if now - getattr(self, attr, 0) > interval:
            setattr(self, attr, now)
            getattr(logger, level)(message)

    @property
    def _active_screenshot_method(self):
        """当前实际使用的截图方法；默认取配置，异常时被兜底逻辑改写成 'ADB'。"""
        return getattr(self, '_screenshot_method_active', None) \
            or self.config.script.device.screenshot_method

    def _adb_truth_frame(self):
        """抓一张不受虚拟屏 / DWM 影响的 ADB 真值帧。

        刻意绕开 `screenshot_adb()` 的 retry 装饰器：真值校验是每帧链路上的
        旁路探测，adb 未就绪时必须快速失败，不能重试到超时把主循环卡死。
        返回值统一转成 RGB，可直接赋给 self.image。

        Returns:
            np.ndarray | None: 真值不可用（adb 异常、游戏自身黑屏）时 None
        """
        try:
            data = self.adb_shell(['screencap', '-p'], stream=True,
                                  timeout=self.FRAME_VERIFY_ADB_TIMEOUT)
            if not data or len(data) < 500:
                return None
            # adb shell 会把数据里的 \n 转成 \r\n / \r\r\n，解码前按需还原，
            # 与 `screenshot_adb()` 的多方案解码保持一致
            image = None
            for candidate in (data, data.replace(b'\r\n', b'\n'),
                              data.replace(b'\r\r\n', b'\n')):
                image = cv2.imdecode(np.frombuffer(candidate, np.uint8),
                                     cv2.IMREAD_COLOR)
                if image is not None:
                    break
            if image is None:
                return None
            # imdecode 返回 BGR，项目其它截图链路是 RGB
            image = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
        except Exception as e:
            self._log_throttled(
                '_frame_verify_adb_error_at', 30,
                f'ADB truth frame unavailable, skip frame verification: {e}')
            return None
        if is_blank_screenshot(image):
            # 游戏自己黑屏 / 还没启动，真值不可用，不能据此判定窗口通道坏了
            return None
        return image

    def _frame_matches_adb(self, image):
        """窗口帧是否与 ADB 真值帧一致。

        Returns:
            bool | None: None 表示真值不可用、无法判断
        """
        truth = self._adb_truth_frame()
        if truth is None:
            return None
        return frame_similarity(image, truth) >= self.FRAME_SIMILARITY_THRESHOLD

    def _window_frame_recovered(self, image):
        """覆盖 Window 层默认实现：虚拟屏恢复探测必须与真值帧比对。

        `is_blank_screenshot` 会把「非纯色但失真」的虚拟屏帧误判成恢复，
        导致刚切好的 PrintWindow / ADB 兜底立刻被切回失效通道。真值不可用时
        保守地认为还没恢复，维持兜底状态。
        """
        if is_blank_screenshot(image):
            return False
        match = self._frame_matches_adb(image)
        return False if match is None else match

    def _save_frame_mismatch(self, window_frame, truth_frame):
        """首次检出失真时留证，便于复盘虚拟屏下 BitBlt 到底拿到了什么。"""
        now = time.time()
        if now - getattr(self, '_frame_mismatch_saved_at', 0) < 300:
            return
        self._frame_mismatch_saved_at = now
        try:
            folder = Path('./log/error') / f'frame_mismatch_{int(now * 1000)}'
            folder.mkdir(parents=True, exist_ok=True)
            save_image(window_frame, folder / 'window.png')
            save_image(truth_frame, folder / 'adb.png')
            logger.warning(f'Frame mismatch snapshots saved to {folder}')
        except Exception as e:
            logger.warning(f'Failed to save frame mismatch snapshots: {e}')

    def _verify_window_frame(self):
        """虚拟屏启动期的窗口帧校验与自愈。

        触发时机：启动后前若干帧、帧内容长期完全不变、或稳态定时轮询。
        检出失真后按「PrintWindow → ADB 截图」逐级降级，两者都保持 1280x720
        的资产坐标空间，不需要重启模拟器。
        """
        count = getattr(self, '_screenshot_frame_count', 0)
        sig = frame_signature(self.image)
        prev = getattr(self, '_frame_signature_prev', None)
        stall = getattr(self, '_frame_stall_streak', 0)
        if sig is not None and prev is not None \
                and frame_signature_distance(sig, prev) < self.FRAME_STALL_MAD:
            stall += 1
        else:
            stall = 0
        self._frame_stall_streak = stall
        self._frame_signature_prev = sig

        now = time.time()
        last = getattr(self, '_frame_verify_at', 0)
        start_tries = getattr(self, '_frame_start_verify_count', 0)
        due = (
            (count <= self.FRAME_VERIFY_START_FRAMES
             and start_tries < self.FRAME_VERIFY_START_TRIES)
            or stall >= self.FRAME_STALL_VERIFY_FRAMES
            or now - last > self.FRAME_VERIFY_INTERVAL
        )
        if not due or (last > 0 and now - last < self.FRAME_VERIFY_COOLDOWN):
            return
        stalled = stall >= self.FRAME_STALL_VERIFY_FRAMES
        self._frame_verify_at = now
        self._frame_start_verify_count = start_tries + 1
        self._frame_stall_streak = 0

        truth = self._adb_truth_frame()
        if truth is None:
            return
        similarity = frame_similarity(self.image, truth)
        truth_distance = frame_signature_distance(self.image, truth)
        # 窗口帧连续 N 帧几乎完全不动、却又不是 ADB 真值帧的当前画面：截图通道
        # 冻结在旧的（或被合成器丢弃的）帧上，即便结构相似度仍不低也必须切走。
        # 两帧完全一致时说明游戏本身就停在静态页面，不切；误切的代价也仅是
        # 暂时改走 ADB 截图，原通道每隔 FALLBACK_RECHECK_INTERVAL 会再探测。
        frozen = stalled and truth_distance > self.FRAME_STALL_MAD
        if similarity >= self.FRAME_SIMILARITY_THRESHOLD and not frozen:
            return

        window_method = self.screenshot_methods.get('window_background')
        if not frozen and window_method is not None:
            # 画面可能恰好在切换 / 过渡动画中：隔一帧再比对一次，避免误降级。
            # 真实故障（冻结帧、桌面残留、几何错位）在两次抓帧里都会不一致。
            confirm_truth = self._adb_truth_frame()
            confirm_window = None
            try:
                confirm_window = window_method()
            except Exception:
                pass
            if confirm_truth is not None and confirm_window is not None \
                    and frame_similarity(confirm_window, confirm_truth) \
                    >= self.FRAME_SIMILARITY_THRESHOLD:
                self._log_throttled(
                    '_frame_verify_transient_at', 30,
                    'Frame mismatch was transient (page transition), '
                    'keeping window screenshots', level='info')
                return
            # 二次抓到的才是当前帧，后续 PrintWindow 重试与留证都用它
            if confirm_truth is not None and confirm_window is not None:
                self.image = confirm_window
                truth = confirm_truth

        reason = 'stale/frozen frame' if frozen else 'stale or distorted frame'
        logger.warning(
            f'Window screenshot differs from ADB truth frame '
            f'(similarity={similarity:.2f}, distance={truth_distance:.1f}, {reason}); '
            'virtual/remote display is not giving usable window frames')
        self._save_frame_mismatch(self.image, truth)

        # 先让 Window 层改走 PrintWindow(PW_RENDERFULLCONTENT)：它绕开桌面合成器，
        # 且保持与窗口消息点击一致的坐标空间（11-12 已验证虚拟屏下有效）。
        if window_method is not None and not getattr(self, 'is_desktop_window', False):
            self._print_window_fallback = True
            self._print_window_recheck_at = now
            try:
                retry = window_method()
                if not is_blank_screenshot(retry) \
                        and frame_similarity(retry, truth) >= self.FRAME_SIMILARITY_THRESHOLD:
                    self.image = retry
                    logger.warning(
                        'Switched window screenshots to '
                        'PrintWindow(PW_RENDERFULLCONTENT)')
                    return
            except Exception as e:
                logger.warning(f'PrintWindow retry failed: {e}')

        # PrintWindow 也救不回来：直接用真值帧并切到 ADB 截图通道
        self.image = truth
        self._screenshot_method_active = 'ADB'
        self._fallback_recheck_at = now
        logger.warning(
            'PrintWindow did not recover the frame, switched to ADB screenshot '
            f'for serial {getattr(self, "serial", "device")}. '
            f'Original method will be rechecked every '
            f'{self.FALLBACK_RECHECK_INTERVAL}s')

    def _check_frame_health(self):
        """每帧健康检查。

        `check_screen_black()` 只在实例生命周期里检查一次（且只认纯黑），
        虚拟屏产生的坏帧会静默进入页面识别，表现为无限 `Page detect miss`。
        这里逐帧判断：
          1. 纯色空帧 -> 累计到阈值后切 ADB 兜底（原有逻辑）；
          2. 非纯色但失真的帧 -> 与 ADB 真值帧比对后逐级降级（虚拟屏主因）；
        并在原通道真正恢复后自动切回。

        Returns:
            bool: 当前 self.image 是否为有效帧
        """
        configured = self.config.script.device.screenshot_method
        active = self._active_screenshot_method
        valid = not is_blank_screenshot(self.image)
        self._screenshot_frame_count = getattr(self, '_screenshot_frame_count', 0) + 1

        if active != configured:
            now = time.time()
            if now - getattr(self, '_fallback_recheck_at', 0) > self.FALLBACK_RECHECK_INTERVAL:
                self._fallback_recheck_at = now
                original = self.screenshot_methods.get(configured)
                if original is not None:
                    try:
                        probe = original()
                        # 虚拟屏下窗口帧可以「非纯色但失真」，只看 std 会把坏帧
                        # 误判成已恢复，必须在恢复探测里也做真值比对
                        if configured == 'window_background':
                            recovered = self._window_frame_recovered(probe)
                        else:
                            recovered = not is_blank_screenshot(probe)
                        if recovered:
                            self._screenshot_method_active = configured
                            self._print_window_fallback = False
                            logger.info(
                                f'Screenshot method {configured} recovered, '
                                f'switching back from {active}')
                    except Exception as e:
                        logger.warning(f'Recheck of {configured} failed: {e}')
            return valid

        if valid:
            self._blank_frame_streak = 0
            # 只有 window_background 走 Windows 桌面合成，才会在虚拟屏下失真；
            # 桌面客户端没有 ADB 设备，跳过真值校验。
            if configured == 'window_background' \
                    and not getattr(self, 'is_desktop', False) \
                    and not getattr(self, 'is_desktop_window', False):
                self._verify_window_frame()
            return True

        self._blank_frame_streak = getattr(self, '_blank_frame_streak', 0) + 1
        if self._blank_frame_streak < self.BLANK_FRAME_FALLBACK_THRESHOLD:
            return False

        self._blank_frame_streak = 0
        now = time.time()
        if now - getattr(self, '_fallback_probe_at', 0) < self.FALLBACK_PROBE_COOLDOWN:
            return False
        self._fallback_probe_at = now
        # 用轻量真值抓帧而不是带 retry 的 screenshot_adb()：兜底探测在每帧
        # 链路上，adb 未就绪时不能重试到超时把主循环卡死
        probe = self._adb_truth_frame()
        if probe is None:
            # 窗口是空帧，ADB 也拿不到有效帧：游戏本身黑屏/未启动，切过去没意义
            self._log_throttled(
                '_all_blank_warn_at', 30,
                'Window frame is blank and ADB truth frame is unavailable, '
                'the emulator may be showing a blank screen itself')
            return False

        self.image = probe
        self._screenshot_method_active = 'ADB'
        self._fallback_recheck_at = now
        logger.warning(
            f'Screenshot method {configured} returned '
            f'{self.BLANK_FRAME_FALLBACK_THRESHOLD} blank frames in a row '
            f'(virtual/remote display?). Switched to ADB screenshot, '
            f'which reads frames directly from {getattr(self, "serial", "device")}.')
        return True

    def screenshot(self):
        """
        Returns:
            np.ndarray:
        """
        self._screenshot_interval.wait()
        self._screenshot_interval.reset()

        for _ in range(2):
            method_name = self._active_screenshot_method
            method = self.screenshot_methods.get(method_name) or self.screenshot_adb
            try:
                self.image = method()
            except Exception as e:
                logger.warning(f'Screenshot method {method_name} failed: {e}, using ADB')
                self._screenshot_method_active = 'ADB'
                self.image = self.screenshot_adb()

            # if self.config.Emulator_ScreenshotDedithering:
            #     # This will take 40-60ms
            #     cv2.fastNlMeansDenoising(self.image, self.image, h=17, templateWindowSize=1, searchWindowSize=2)
            # self.image = self._handle_orientated_image(self.image)

            # if self.config.Error_SaveError:
            if self.config.script.error.save_error:
                self.screenshot_deque.append({'time': datetime.now(), 'image': self.image})

            if self.check_screen_size() and self.check_screen_black() and self._check_frame_health():
                break
            else:
                continue

        return self.image

    def _handle_orientated_image(self, image):
        """
        Args:
            image (np.ndarray):

        Returns:
            np.ndarray:
        """
        width, height = image_size(self.image)
        if width == 1280 and height == 720:
            return image

        # Rotate screenshots only when they're not 1280x720
        if self.orientation == 0:
            pass
        elif self.orientation == 1:
            image = cv2.rotate(image, cv2.ROTATE_90_COUNTERCLOCKWISE)
        elif self.orientation == 2:
            image = cv2.rotate(image, cv2.ROTATE_180)
        elif self.orientation == 3:
            image = cv2.rotate(image, cv2.ROTATE_90_CLOCKWISE)
        else:
            raise ScriptError(f'Invalid device orientation: {self.orientation}')

        return image

    @cached_property
    def screenshot_deque(self):
        # return deque(maxlen=int(self.config.Error_ScreenshotLength))
        return deque(maxlen=int(self.config.script.error.screenshot_length))

    def save_screenshot(self, genre='items', interval=None, to_base_folder=False):
        """Save a screenshot. Use millisecond timestamp as file name.

        Args:
            genre (str, optional): Screenshot type.
            interval (int, float): Seconds between two save. Saves in the interval will be dropped.
            to_base_folder (bool): If save to base folder.

        Returns:
            bool: True if save succeed.
        """
        now = time.time()
        if interval is None:
            interval = 1  # 可改

        if now - self._last_save_time.get(genre, 0) > interval:
            fmt = 'png'
            file: str = '%s.%s' % (int(now * 1000), fmt)

            folder = Path('./log/screenshots')
            folder.mkdir(parents=True, exist_ok=True)
            file: Path = folder / file
            file = file.resolve()
            # folder = os.path.join(folder, genre)
            # if not os.path.exists(folder):
            #     os.mkdir(folder)

            # file = os.path.join(folder, file)
            self.image_save(file)
            self._last_save_time[genre] = now
            return True
        else:
            self._last_save_time[genre] = now
            return False

    def screenshot_last_save_time_reset(self, genre):
        self._last_save_time[genre] = 0

    def screenshot_interval_set(self, interval=None):
        """
        Args:
            interval (int, float, str):
                Minimum interval between 2 screenshots in seconds.
                Or None for Optimization_ScreenshotInterval, 'combat' for Optimization_CombatScreenshotInterval
        """
        if interval is None:
            origin = self.config.script.optimization.screenshot_interval
            # 分支判断放在夹取之前：写回发生在各自的 clamp 之后，先夹取会按错误的
            # 区间改写用户配置。桌面模式 BitBlt 单帧约 5ms，允许更小间隔
            if getattr(self, 'is_desktop', False):
                interval = limit_in(origin, 0.05, 0.3)
            elif self.config.Emulator_ScreenshotMethod == 'nemu_ipc':
                # nemu_ipc 截图便宜，允许更小默认
                interval = limit_in(origin, 0.1, 0.2)
            else:
                interval = limit_in(origin, 0.1, 0.3)
            if interval != origin:
                logger.warning(f'Optimization.ScreenshotInterval {origin} is revised to {interval}')
                self.config.script.optimization.screenshot_interval = interval
        elif interval == 'combat':
            origin = self.config.script.optimization.combat_screenshot_interval
            if getattr(self, 'is_desktop', False):
                # 桌面模式战斗轮询不受 adb 成本约束，允许更小间隔
                interval = limit_in(origin, 0.1, 1.0)
            else:
                interval = limit_in(origin, 0.3, 1.0)
            if interval != origin:
                logger.warning(f'Optimization.CombatScreenshotInterval {origin} is revised to {interval}')
                self.config.script.optimization.combat_screenshot_interval = interval
        elif isinstance(interval, (int, float)):
            # No limitation for manual set in code
            pass
        else:
            logger.warning(f'Unknown screenshot interval: {interval}')
            raise ScriptError(f'Unknown screenshot interval: {interval}')
        # Screenshot interval in scrcpy is meaningless,
        # video stream is received continuously no matter you use it or not.
        # if self.config.script.device.screenshot_method == 'scrcpy':
        if self.config.script.device.screenshot_method == 'scrcpy':
            interval = 0.1

        if interval != self._screenshot_interval.limit:
            logger.info(f'Screenshot interval set to {interval}s')
            self._screenshot_interval.limit = interval

    def image_show(self, image=None):
        if image is None:
            image = self.image
        Image.fromarray(image).show()

    def image_save(self, file):
        save_image(self.image, file)

    def check_screen_size(self):
        """
        Screen size must be 1280x720.
        Take a screenshot before call.
        """
        if self._screen_size_checked:
            return True

        orientated = False
        for _ in range(2):
            # Check screen size
            width, height = image_size(self.image)
            logger.attr('Screen_size', f'{width}x{height}')
            if width == 1280 and height == 720:
                self._screen_size_checked = True
                return True
            elif not orientated and (width == 720 and height == 1280):
                logger.info('Received orientated screenshot, handling')
                self.get_orientation()
                self.image = self._handle_orientated_image(self.image)
                orientated = True
                width, height = image_size(self.image)
                if width == 720 and height == 1280:
                    logger.info('Unable to handle orientated screenshot, continue for now')
                    return True
                else:
                    continue
            # elif self.config.Emulator_Serial == 'wsa-0':
            #     self.display_resize_wsa(0)
            #     return False
            elif hasattr(self, 'app_is_running') and not self.app_is_running():
                logger.warning('Received orientated screenshot, game not running')
                return True
            else:
                logger.critical(f'Resolution not supported: {width}x{height}')
                logger.critical('Please set emulator resolution to 1280x720')
                raise RequestHumanTakeover

    def check_screen_size_sample(self):
        return self.image.shape  == (720, 1280, 3)

    def check_screen_black(self):
        if self._screen_black_checked:
            return True
        # Check screen color
        # May get a pure black screenshot on some emulators.
        color = get_color(self.image, area=(0, 0, 1280, 720))
        if sum(color) < 1:
            # if self.config.Emulator_Serial == 'wsa-0':
            #     for _ in range(2):
            #         display = self.get_display_id()
            #         if display == 0:
            #             return True
            #     logger.info(f'Game running on display {display}')
            #     logger.warning('Game not running on display 0, will be restarted')
            #     self.app_stop_uiautomator2()
            #     return False
            if self.config.script.device.screenshot_method == 'uiautomator2':
                logger.warning(f'Received pure black screenshots from emulator, color: {color}')
                logger.warning('Uninstall minicap and retry')
                self.uninstall_minicap()
                self._screen_black_checked = False
                return False
            else:
                logger.warning(f'Received pure black screenshots from emulator, color: {color}')
                logger.warning(f'Screenshot method {self.config.script.device.screenshot_method}'
                               f'may not work on emulator `{self.serial}`, or the emulator is not fully started')
                if self.is_mumu_family:
                    if self.config.script.device.screenshot_method == 'DroidCast':
                        self.droidcast_stop()
                    else:
                        logger.warning('If you are using MuMu X, please upgrade to version >= 12.1.5.0')
                self._screen_black_checked = False
                return False
        else:
            self._screen_black_checked = True
            return True


if __name__ == "__main__":
    s = Screenshot(config="oas1")
    s.screenshot()

    s.image_show()
