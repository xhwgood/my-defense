# -*- coding: utf-8 -*-
"""
auto_battle.py —— “我的防线”自动化战斗脚本。

流程：
  1. 找到“小游戏”或“抖音”窗口，把左上角对齐到屏幕 (0,0)；
  2. 进入主循环：每秒对游戏画面 OCR，判断当前场景，再按场景执行对应逻辑；
  3. 运行中随时按 F6 键可立即停止脚本。

当前已实现的场景检测：统一在 (48,111)-(705,342) 区域 OCR，未命中再在 (213,1407)-(632,1503) OCR 一次；命中对应关键词即判定为对应场景：
  开始界面:   文本含“开始”
  选择卡牌:   文本含“选择卡牌”或“等级提升”
  巡逻:       文本含“巡逻”
  挑战失败:   文本含“失败”
  额外机会:   文本含“额外”或“机会”
  通关:       文本含“通关”或“胜利”，或找到通关按钮颜色

  支持两个客户端窗口：「小游戏」与「抖音」，各有一套窗口定位与点击坐标（见下方 CLIENT_XIAO / CLIENT_DOUYIN）。

用法：
    python auto_battle.py            # 运行检测循环（按 F6 停止）
    python auto_battle.py --probe    # 单次探测：打印规则色值 + OCR 识别结果（不点击）
    python auto_battle.py --cut x1 y1 x2 y2 输出.png   # 抓当前屏幕裁一块模板图

依赖：ctypes（Windows 自带）+ numpy + opencv-python + rapidocr_onnxruntime（OCR）。
"""

import ctypes
import json
import os
import subprocess
import sys
import time
from ctypes import wintypes
from datetime import date, datetime
from pathlib import Path
from typing import NamedTuple, Tuple

import cv2
import numpy as np

from card_policy import CardPolicy
from console_utils import install_color_print

# 修复 Windows 控制台中文乱码
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

install_color_print()

# ---- Win32 常量 ----
SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SW_RESTORE = 9
PW_RENDERFULLCONTENT = 0x00000002
DIB_RGB_COLORS = 0
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
VK_MENU = 0x12  # Alt 键，SetForegroundWindow 失败时兜底
KEYEVENTF_KEYUP = 0x0002
VK_F6 = 0x75  # 按 F6 立即停止脚本
GW_CHILD = 5  # GetWindow 取第一个子窗口
GW_HWNDNEXT = 2  # GetWindow 取同级的下一个窗口

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
kernel32 = ctypes.windll.kernel32

kernel32.SetConsoleTitleW.argtypes = [wintypes.LPCWSTR]
kernel32.SetConsoleTitleW.restype = wintypes.BOOL

user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                wintypes.UINT]
user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.mouse_event.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                               wintypes.DWORD, ctypes.c_ulong]
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
user32.ClientToScreen.restype = wintypes.BOOL
user32.IsZoomed.argtypes = [wintypes.HWND]
user32.IsZoomed.restype = wintypes.BOOL
user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetWindow.restype = wintypes.HWND
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int

EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


class RECT(ctypes.Structure):
    """Windows RECT 结构：窗口/客户区的矩形边界（left/top/right/bottom）。"""
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
user32.GetClientRect.restype = wintypes.BOOL


class BITMAPINFOHEADER(ctypes.Structure):
    """BITMAPINFOHEADER 结构：描述 GetDIBits 读取像素位图的格式。"""
    _fields_ = [
        ("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long), ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


# ---- 场景定义 ----
# 场景名常量：detect_scene() 的返回值，同时是 HANDLERS 字典的键。
SCENE_UNKNOWN = "未知"
SCENE_START = "开始界面"
SCENE_CHOOSE_CARD = "选择卡牌"
SCENE_PATROL = "巡逻"
SCENE_FAILED = "挑战失败"
SCENE_EXTRA = "额外机会"
SCENE_CLEAR = "通关"


# 统一场景检测：先 OCR 主区域，未命中再用备选区域 OCR 一次；命中对应关键词即判定为对应场景。
SCENE_OCR_REGION = (48, 111, 705, 342)
SCENE_OCR_REGION_FALLBACK = (213, 1334, 632, 1541)

# 通关/失败场景中的奖励图标检查区域与匹配阈值。
REWARD_SCAN_REGION = (65, 491, 863, 840)
REWARD_MATCH_THRESHOLD = 0.8
REWARD_CLICK = (824, 1341)
REWARD_DAILY_LIMIT = 3
REWARD_STATE_PATH = Path(__file__).with_name("logs") / "reward_click_state.json"
_reward_state_date = None
_reward_click_count = None
_reward_cache_unavailable = False
# 失败/通关按钮 OCR 区域
OVER_COLOR_SCAN_REGION = (209, 1307, 941, 1414)
BUTTON_COLOR_TOLERANCE = 10
# x 轴偏移
OFFSET_X = 35
# y 轴偏移
OFFSET_Y = 15

# 场景名 → 触发关键词（顺序越靠前优先级越高；OCR 文本命中任一关键词即判定为该场景）。
SCENE_KEYWORDS = (
    (SCENE_START, ("开始",)),
    (SCENE_CHOOSE_CARD, ("选择卡牌", "等级提升", "临时")),
    (SCENE_PATROL, ("巡逻",)),
    (SCENE_FAILED, ("失败",)),
    (SCENE_EXTRA, ("额外", "机会")),
    (SCENE_CLEAR, ("完美", "完成")),
)

# 同一已识别场景连续检测达到次数且持续达到时长后发送告警邮件；未知场景使用独立时长阈值。
SCENE_REPEAT_ALERT_COUNT = 10
SCENE_REPEAT_ALERT_SECONDS = 60.0

# 未知画面持续超过该秒数时发送一次告警邮件。
UNKNOWN_ALERT_SECONDS = 180

# 统一动作坐标（两个客户端通用，不再按客户端区分）。
START_BTN = (303, 1376)                        # 开始按钮点击
START_CURRENCY_CLICK = (813, 320)              # 开始界面包含人民币符号时的额外点击
PATROL_CLICK = (735, 1277)                     # 巡逻场景 点击
EXTRA_CLICK_FIRST = (159, 795)                 # 额外机会 第 1张牌
EXTRA_CLICK_SECOND = (423, 786)                   # 额外机会 第 2张牌
EXTRA_CLICK_THIRD = (759, 786)                   # 额外机会 第 3张牌
EXTRA_CHECK_POINT = (515, 1542)                # 额外机会 结束


# ---- 客户端查找配置 ----
# 两个客户端（“小游戏”/“抖音”）各一套窗口定位与点击坐标；keyword 用于定位窗口。
# 坐标 = 窗口内物理像素；窗口对齐到 (0,0) 后即屏幕坐标。
class ClientConfig(NamedTuple):
    """一个客户端的窗口定位与点击坐标（场景检测与通用动作坐标已统一，不再按客户端区分）。"""
    keyword: str
    window_class: str                                     # 窗口类名（空串表示不按类名过滤）
    first_child: bool                                     # 是否从可见子控件中选择最大画面
    failed_click: Tuple[int, int]                         # 挑战失败 点击
    card_ocr_regions: Tuple[Tuple[int, int, int, int], ...]   # 三个卡牌 OCR 区域
    card_click_points: Tuple[Tuple[int, int], ...]        # 与 OCR 区域对应的点击坐标
    card_fallback_click: Tuple[int, int]                  # 一张都识别不到时的兜底点击
    clear_click: Tuple[int, int]                          # 通关 点击


# 客户端「抖音windows - 小游戏」：当前生效的查找配置。
CLIENT_XIAO = ClientConfig(
    keyword="小游戏",
    window_class="",
    first_child=False,
    failed_click=(531, 1287),
    card_ocr_regions=(
        (41, 700, 249, 745),    # 卡牌1 文字区域
        (317, 700, 528, 745),   # 卡牌2 文字区域
        (588, 700, 809, 745),   # 卡牌3 文字区域
    ),
    card_click_points=(
        (152, 835),
        (426, 835),
        (702, 835),
    ),
    card_fallback_click=(150, 840),
    clear_click=(304, 1317),
)

# 客户端「抖音安卓」：坐标暂与「小游戏」相同，待按抖音实际画面修改。
CLIENT_DOUYIN = ClientConfig(
    keyword="抖音",
    window_class="Qt5152QWindowIcon",
    first_child=True,
    failed_click=(524, 1311),
    card_ocr_regions=(
        (41, 730, 287, 775),
        (317, 730, 584, 775),
        (626, 730, 888, 775),
    ),
    card_click_points=(
        (152, 835),
        (426, 835),
        (702, 835),
    ),
    card_fallback_click=(150, 840),
    clear_click=(302, 1317),
)

# 当前生效的客户端配置：入口（main / --probe / --cut）按找到的窗口关键字选定。
CFG = CLIENT_XIAO

# ---- 基础工具 ----
def _set_dpi_aware():
    """让本进程 DPI 感知，保证截图尺寸与屏幕物理像素一致。"""
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass


def find_window(keyword, wclass=None):
    """枚举可见顶层窗口，返回标题含 keyword（且类名含 wclass，若给定）的第一个句柄。"""
    found = []

    def callback(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        if wclass is not None:
            cb = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cb, 256)
            if wclass not in cb.value:
                return True
        n = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        if buf.value and keyword in buf.value:
            found.append(hwnd)
        return True

    user32.EnumWindows(EnumProc(callback), 0)
    return found[0] if found else None


def resolve_game_window(cfg):
    """按配置找到窗口，返回 (game, top)。

    game：截图/坐标基准窗口（抖音为面积最大的可见子控件）；top：切前台/移动用的顶层窗口。
    找不到返回 (None, None)。
    """
    top = find_window(cfg.keyword, cfg.window_class or None)
    if top is None:
        return None, None
    game = top
    if cfg.first_child:
        child = user32.GetWindow(top, GW_CHILD)
        largest_visible_child = None
        largest_visible_area = 0
        while child:
            if user32.IsWindowVisible(child):
                rect = RECT()
                if user32.GetClientRect(child, ctypes.byref(rect)):
                    area = max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)
                    if area > largest_visible_area:
                        largest_visible_child = child
                        largest_visible_area = area
            child = user32.GetWindow(child, GW_HWNDNEXT)
        if largest_visible_child:
            game = largest_visible_child
    return game, top


def find_client_window():
    """按“小游戏”→“抖音”顺序查找可用客户端窗口，返回 (game, top, ClientConfig)。

    都找不到时返回 (None, None, None)。
    """
    for cfg in (CLIENT_XIAO, CLIENT_DOUYIN):
        game, top = resolve_game_window(cfg)
        if game is not None:
            return game, top, cfg
    return None, None, None


def _client_screen_origin(hwnd):
    """返回 hwnd 客户区左上角在屏幕上的坐标 (x, y)。"""
    pt = wintypes.POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(pt))
    return pt.x, pt.y


def move_to_origin(top_hwnd, game_hwnd):
    """把顶层窗口左上角移到屏幕 (0,0)，返回游戏画面客户区的屏幕原点。

    移动的是顶层窗口 top_hwnd（子控件随之移动）。不要按 game_hwnd 的原点反推位置：
    子窗口可能位于顶层窗口内部较深处，按其偏移对齐会把顶层窗口大幅移出屏幕。
    """
    if user32.IsIconic(top_hwnd):
        user32.ShowWindow(top_hwnd, SW_RESTORE)
        time.sleep(0.3)
    if user32.IsZoomed(top_hwnd):
        user32.ShowWindow(top_hwnd, SW_RESTORE)
        time.sleep(0.3)

    user32.SetWindowPos(top_hwnd, 0, 0, 0, 0, 0, SWP_NOSIZE | SWP_NOZORDER)
    return _client_screen_origin(game_hwnd)


_stop = False
_foreground_hwnd = None   # 切前台用的顶层窗口句柄
_click_origin = (0, 0)    # 游戏画面客户区在屏幕上的原点，点击时加该偏移


def check_f6():
    """查询 F6 是否被按下；按下则置位停止标记 _stop（含按下沿与按住）。"""
    global _stop
    if (user32.GetAsyncKeyState(VK_F6) & 0x8001) != 0:
        _stop = True


def set_console_title(title):
    if not kernel32.SetConsoleTitleW(title):
        print("[!] 更新终端标题失败")


def format_battle_counts(scene_counts):
    return (
        f"胜利：{scene_counts[SCENE_CLEAR]}次，"
        f"失败：{scene_counts[SCENE_FAILED]}次"
    )


def sleep_check(seconds):
    """分片休眠（每 50ms 检查一次 F6），期间按下 F6 则打印提示并返回 True。"""
    steps = max(1, int(seconds / 0.05))
    for _ in range(steps):
        check_f6()
        if _stop:
            print("[!] 检测到 F6，停止脚本")
            return True
        time.sleep(0.05)
    return False


def wait_scene_change(hwnd, from_scene, timeout=2.0):
    """快速轮询（每 0.1 秒），直到画面离开 from_scene（转场动画）或超时。
    返回离开后的场景名；超时或按 F6 停止则返回 from_scene。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        check_f6()
        if _stop:
            return from_scene
        cap = capture_window(hwnd)
        if cap is None:
            time.sleep(0.1)
            continue
        w, h, buf = cap
        s, _ = detect_scene(buf, w, h)
        if s != from_scene:
            return s
        time.sleep(0.1)
    return from_scene


def capture_window(hwnd):
    """后台截图，返回 (宽, 高, BGRA 字节串)，失败返回 None。"""
    if user32.IsIconic(hwnd):
        return None

    rect = RECT()
    user32.GetClientRect(hwnd, ctypes.byref(rect))
    w = rect.right - rect.left
    h = rect.bottom - rect.top
    if w <= 0 or h <= 0:
        return None

    hdc = user32.GetDC(hwnd)
    hdc_mem = gdi32.CreateCompatibleDC(hdc)
    bmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
    gdi32.SelectObject(hdc_mem, bmp)

    ok = user32.PrintWindow(hwnd, hdc_mem, PW_RENDERFULLCONTENT)

    bmi = BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.biWidth = w
    bmi.biHeight = -h  # top-down
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bmi.biCompression = 0  # BI_RGB

    buf = ctypes.create_string_buffer(w * h * 4)
    gdi32.GetDIBits(hdc_mem, bmp, 0, h, buf, ctypes.byref(bmi), DIB_RGB_COLORS)

    gdi32.DeleteObject(bmp)
    gdi32.DeleteDC(hdc_mem)
    user32.ReleaseDC(hwnd, hdc)

    if not ok:
        return None
    return w, h, buf.raw


def cut_template(hwnd, x1, y1, x2, y2, out_path):
    """抓当前屏幕，把 [x1,y1,x2,y2] 区域裁出来存成模板图（支持中文路径）。"""
    cap = capture_window(hwnd)
    if cap is None:
        print("[!] 截图失败（窗口可能被最小化）")
        return
    w, h, buf = cap
    img = np.frombuffer(buf, np.uint8).reshape(h, w, 4)[:, :, :3]
    crop = img[y1:y2, x1:x2]
    ok, data = cv2.imencode(".png", crop)
    if not ok:
        print("[!] 编码失败")
        return
    with open(out_path, "wb") as f:
        f.write(data.tobytes())
    print(f"[+] 已保存模板 {out_path}  尺寸 {crop.shape[1]}x{crop.shape[0]}")


def save_frame_png(w, h, buf, out_path):
    """把截图缓冲区的整帧保存成 PNG（支持中文路径），返回是否成功。"""
    img = np.frombuffer(buf, np.uint8).reshape(h, w, 4)[:, :, :3]
    ok, data = cv2.imencode(".png", img)
    if not ok:
        return False
    with open(out_path, "wb") as f:
        f.write(data.tobytes())
    return True


def _ocr_region(buf, w, h, region):
    """OCR 识别指定区域 region，返回文本。"""
    import ocr_utils
    img = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 4)[:, :, :3]  # BGRA -> BGR
    return ocr_utils.recognize(img, region)


def _ocr_region_with_boxes(buf, w, h, region):
    """OCR 识别指定区域并返回文字框中心坐标。"""
    import ocr_utils
    img = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 4)[:, :, :3]  # BGRA -> BGR
    return ocr_utils.recognize_with_boxes(img, region)


def _match_scene(text):
    """按 SCENE_KEYWORDS 把 OCR 文本映射成场景名；匹配不到返回 SCENE_UNKNOWN。"""
    # "普通关卡" contains "通关" as a substring, but is not a clear result.
    text = text.replace("普通关卡", "")
    for scene, keywords in SCENE_KEYWORDS:
        if any(k in text for k in keywords):
            return scene
    return SCENE_UNKNOWN


def _find_button_color(buf, w, h, color):
    x1, y1, x2, y2 = OVER_COLOR_SCAN_REGION
    if not (0 <= x1 < x2 <= w and 0 <= y1 < y2 <= h):
        return None

    img = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 4)[:, :, :3]
    region = img[y1:y2, x1:x2].astype(np.int16)
    target = np.asarray(color, dtype=np.int16)
    matches = np.argwhere(
        np.all(np.abs(region - target) <= BUTTON_COLOR_TOLERANCE, axis=2)
    )
    if not matches.size:
        return None

    y, x = matches[0]
    return x1 + int(x) + OFFSET_X, y1 + int(y) + OFFSET_Y


def detect_scene(buf, w, h):
    """统一场景检测：OCR 两个区域，并用通关按钮颜色补充确认。

    返回 (scene, text)：scene 为场景名，text 为命中的 OCR 文本（未命中时为空串）。
    本函数静默，不打印——打印交给调用方在「场景变化」时进行，避免每秒刷屏。
    """
    text = _ocr_region(buf, w, h, SCENE_OCR_REGION)
    scene = _match_scene(text)
    if scene != SCENE_UNKNOWN:
        return scene, text

    text2 = _ocr_region(buf, w, h, SCENE_OCR_REGION_FALLBACK)
    scene2 = _match_scene(text2)
    if scene2 != SCENE_UNKNOWN:
        return scene2, text2
    # 两个区域都没命中关键词时才用按钮颜色兜底，避免颜色判定抢在 OCR 之前把选卡等画面误判成通关。
    if _find_button_color(buf, w, h, (0xBF, 0xA3, 0x3D)) is not None:
        return SCENE_CLEAR, text2
    return SCENE_UNKNOWN, text2


def get_today_reward_click_count():
    """读取本地缓存中的今日奖励点击数；缓存损坏时返回 None 并停止自动领取。"""
    global _reward_state_date, _reward_click_count, _reward_cache_unavailable
    today = date.today().isoformat()
    if _reward_state_date == today:
        return _reward_click_count

    _reward_state_date = today
    _reward_click_count = 0
    _reward_cache_unavailable = False
    try:
        state = json.loads(REWARD_STATE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return 0
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        print(f"[!] 读取今日奖励缓存失败，暂停自动领取：{type(exc).__name__}: {exc}")
        _reward_click_count = None
        _reward_cache_unavailable = True
        return None

    if not isinstance(state, dict):
        print("[!] 今日奖励缓存格式无效，暂停自动领取")
        _reward_click_count = None
        _reward_cache_unavailable = True
        return None
    if state.get("date") != today:
        return 0

    count = state.get("count")
    if type(count) is not int or count < 0:
        print("[!] 今日奖励缓存次数无效，暂停自动领取")
        _reward_click_count = None
        _reward_cache_unavailable = True
        return None

    _reward_click_count = count
    return count


def _record_reward_click():
    """将本次奖励点击写入本地缓存；写入失败时暂停本进程的后续自动领取。"""
    global _reward_click_count, _reward_cache_unavailable
    count = get_today_reward_click_count()
    if count is None or _reward_cache_unavailable:
        return False
    _reward_click_count = count + 1
    today = date.today().isoformat()
    try:
        REWARD_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        REWARD_STATE_PATH.write_text(
            json.dumps({"date": today, "count": _reward_click_count}, indent=2),
            encoding="utf-8",
        )
    except OSError as exc:
        _reward_cache_unavailable = True
        print(f"[!] 保存今日奖励缓存失败，暂停后续自动领取：{type(exc).__name__}: {exc}")
        return False
    return True


def reward_match_threshold(template_name, now=None, remaining_count=None):
    """根据当前时间和今日剩余次数计算奖励模板匹配阈值。"""
    if template_name not in ("blue.png", "purple.png", "gold.png"):
        raise ValueError(f"未知奖励模板: {template_name}")
    if now is None:
        now = datetime.now()
    if remaining_count is None:
        clicked_count = get_today_reward_click_count()
        if clicked_count is None:
            return None
        remaining_count = max(0, REWARD_DAILY_LIMIT - clicked_count)

    threshold = 0.9 if template_name == "blue.png" else REWARD_MATCH_THRESHOLD
    reductions = (
        now.hour >= 19 and remaining_count >= 3,
        now.hour >= 20 and remaining_count >= 2,
        now.hour >= 21 and remaining_count >= 1,
    )
    return round(threshold - 0.1 * sum(reductions), 2)


def click_reward_if_found(hwnd, buf, w, h):
    """在通关/失败画面查找奖励图标，命中后点击领取。"""
    count = get_today_reward_click_count()
    if count is None or _reward_cache_unavailable:
        print("  → 今日奖励缓存不可用，跳过奖励识别")
        return False
    if count >= REWARD_DAILY_LIMIT:
        print(f"  → 今日奖励点击已达上限（{count}/{REWARD_DAILY_LIMIT}），跳过奖励识别")
        return False

    x1, y1, x2, y2 = REWARD_SCAN_REGION
    img = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 4)[:, :, :3]
    search_area = img[y1:y2, x1:x2]
    match_time = datetime.now()
    template_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "find_pic")
    for template_name in ("purple.png", "gold.png", "blue.png"):
        template_path = os.path.join(template_dir, template_name)
        template = cv2.imread(template_path, cv2.IMREAD_COLOR)
        if template is None:
            print(f"[!] 奖励图标模板读取失败: {template_path}")
            continue
        template_h, template_w = template.shape[:2]
        if template_h > search_area.shape[0] or template_w > search_area.shape[1]:
            print(f"[!] 奖励图标模板大于检查区域: {template_path}")
            continue

        result = cv2.matchTemplate(search_area, template, cv2.TM_CCOEFF_NORMED)
        _, confidence, _, _ = cv2.minMaxLoc(result)
        threshold = reward_match_threshold(
            template_name,
            now=match_time,
            remaining_count=REWARD_DAILY_LIMIT - count,
        )
        if threshold is None:
            print("  → 今日奖励次数无法读取，跳过奖励识别")
            return False
        if confidence >= threshold:
            print(f"  → 找到奖励图标 {template_name}（匹配度 {confidence:.2f}，阈值 {threshold:.2f}），点击 {REWARD_CLICK}")
            foreground_click(hwnd, REWARD_CLICK[0], REWARD_CLICK[1])
            if _stop:
                return False
            _record_reward_click()
            if _reward_click_count is not None:
                print(f"  → 今日奖励点击次数：{_reward_click_count}/{REWARD_DAILY_LIMIT}")
            return True
    return False


# ---- OCR 识别：封装在 ocr_utils.py（recognize / recognize_regions），供多个脚本复用 ----


# ---- 前台鼠标点击 ----
def bring_to_foreground(hwnd):
    """把窗口切到前台（最小化则先还原），失败时用 Alt 键兜底。"""
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
        time.sleep(0.1)
    if not user32.SetForegroundWindow(hwnd):
        user32.keybd_event(VK_MENU, 0, 0, 0)
        user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
        user32.SetForegroundWindow(hwnd)
    time.sleep(0.1)


def foreground_click(hwnd, x, y):
    """前台真实鼠标点击。x,y 是截图（客户区）坐标，点击时加上游戏画面的屏幕原点偏移。"""
    check_f6()
    if _stop:
        return
    bring_to_foreground(_foreground_hwnd)
    ox, oy = _click_origin
    user32.SetCursorPos(ox + x, oy + y)
    time.sleep(0.1)
    user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    time.sleep(0.08)
    user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)


def on_start(hwnd, buf, w, h):
    print(f"  → 检测到开始界面，点击开始按钮 {START_BTN}")
    foreground_click(hwnd, START_BTN[0], START_BTN[1])
    time.sleep(0.8)

    x1, y1, x2, y2 = 302, 980, 876, 1331
    cap = capture_window(hwnd)
    if cap is None:
        print("[!] 体力补给区域截图失败，跳过 OCR")
        return False
    fresh_w, fresh_h, fresh_buf = cap
    text = _ocr_region(fresh_buf, fresh_w, fresh_h, (x1, y1, x2, y2))
    print(f"  → 体力补给区域 OCR 结果：{text}")
    if "自主" in text or "补给" in text:
        print("  → 识别到「自主」或「补给」，点击 (416, 1184)")
        foreground_click(hwnd, 416, 1184)
        time.sleep(0.5)
        # 跳过体力
        foreground_click(hwnd, 852, 297)
        time.sleep(0.5)
        # 点击关闭
        foreground_click(hwnd, 852, 297)
        return True
    return False


def on_patrol(hwnd, buf, w, h):
    print(f"  → 检测到巡逻场景，点击 {PATROL_CLICK}")
    foreground_click(hwnd, PATROL_CLICK[0], PATROL_CLICK[1])
    time.sleep(0.8)
    foreground_click(hwnd, PATROL_CLICK[0], PATROL_CLICK[1])


# 卡牌选择策略：全局优先级 + 局内构筑评分，并记录决策日志（详见 card_policy.py）。
POLICY = CardPolicy()

# 选卡界面「刷新」按钮的点击坐标（客户区坐标）。待补充实际坐标后填写；为 None 时不刷新。
CARD_REFRESH_CLICK = (500, 1422)  # 填入刷新按钮坐标，例如 (x, y)
CARD_REFRESH_COUNT = 2          # 每局最多刷新几次
CARD_REFRESH_SCORE_THRESHOLD = 0.85  # 选中卡评分低于该值就刷新
_refresh_used = 0               # 本局已刷新次数；通关/挑战失败后归零


def _format_candidates(decision):
    return "，".join(
        f"{c['name']}(Lv{c['level']},{c['family']},{c['score']:.2f})" for c in decision["candidates"]
    )


def click_card(hwnd, x, y):
    """点击某张卡牌，并连点两次（跳过卡牌进阶动画）。"""
    foreground_click(hwnd, x, y)
    time.sleep(0.6)
    foreground_click(hwnd, x, y)


def ocr_choose(img):
    """OCR 识别一次卡牌并评分，返回 (texts, decision)；不点击、不记录。"""
    import ocr_utils
    texts = ocr_utils.recognize_regions(img, CFG.card_ocr_regions)
    print(f"  → OCR 结果：{texts}")
    decision = POLICY.choose(texts, CFG.card_click_points, record=False)
    if decision is not None:
        print(f"  → 候选评分：{_format_candidates(decision)}")
    return texts, decision


def on_choose_card(hwnd, buf, w, h):
    """选择卡牌：只 OCR 识别一次；未识别出卡牌或最高分低于阈值时，点刷新后再识别。"""
    global _refresh_used
    print("  → 检测到选择卡牌场景，OCR 识别卡牌文字…")
    texts, decision = None, None
    for attempt in range(CARD_REFRESH_COUNT + 1):
        cap = capture_window(hwnd)
        if cap is None:
            print("  → 截图失败")
            break
        w, h, buf = cap
        img = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 4)[:, :, :3]  # BGRA -> BGR

        texts, decision = ocr_choose(img)
        if decision is not None and decision["score"] >= CARD_REFRESH_SCORE_THRESHOLD:
            break
        if _refresh_used >= CARD_REFRESH_COUNT:
            break
        if CARD_REFRESH_CLICK is None:
            print("  → 未配置刷新坐标，跳过刷新")
            break
        print(f"  → 识别结果不合格，点击刷新 {CARD_REFRESH_CLICK}")
        _refresh_used += 1
        foreground_click(hwnd, CARD_REFRESH_CLICK[0], CARD_REFRESH_CLICK[1])
        if sleep_check(0.5):
            return

    if decision is None:
        print(f"  → OCR 未识别出卡牌，点击兜底坐标 {CFG.card_fallback_click}")
        click_card(hwnd, CFG.card_fallback_click[0], CFG.card_fallback_click[1])
        return

    best = POLICY.choose(texts, CFG.card_click_points, record=True)
    print(f"  → 选卡「{best['name']}」Lv{best['level']}（{best['family']}，"
          f"得分 {best['score']:.2f}），点击 {best['click']}")
    click_card(hwnd, best["click"][0], best["click"][1])


def on_failed(hwnd, buf, w, h):
    click_reward_if_found(hwnd, buf, w, h)
    for text, click in _ocr_region_with_boxes(buf, w, h, OVER_COLOR_SCAN_REGION):
        if "再" in text or "来" in text:
            print(f"  → OCR 找到按钮文字「{text}」，点击文字中心 {click}")
            foreground_click(hwnd, click[0], click[1])
            return

    print(f"  → OCR 未找到「再」或「来」，点击兜底坐标 {CFG.failed_click}")
    foreground_click(hwnd, CFG.failed_click[0], CFG.failed_click[1])


def on_extra(hwnd, buf, w, h):
    print("  → 检测到额外机会场景")
    print(f"  → 点击 {EXTRA_CLICK_FIRST}")
    foreground_click(hwnd, EXTRA_CLICK_FIRST[0], EXTRA_CLICK_FIRST[1])
    print(f"  → 点击 {EXTRA_CLICK_SECOND}")
    foreground_click(hwnd, EXTRA_CLICK_SECOND[0], EXTRA_CLICK_SECOND[1])
    print(f"  → 点击 {EXTRA_CLICK_THIRD}")
    foreground_click(hwnd, EXTRA_CLICK_THIRD[0], EXTRA_CLICK_THIRD[1])

    print(f"  → 点击 {EXTRA_CHECK_POINT}")
    foreground_click(hwnd, EXTRA_CHECK_POINT[0], EXTRA_CHECK_POINT[1])
    sleep_check(0.6)
    print(f"  → 再次点击，跳过进阶的动画")
    foreground_click(hwnd, EXTRA_CHECK_POINT[0], EXTRA_CHECK_POINT[1])


def on_clear(hwnd, buf, w, h):
    click_reward_if_found(hwnd, buf, w, h)
    sleep_check(0.5)
    for text, click in _ocr_region_with_boxes(buf, w, h, OVER_COLOR_SCAN_REGION):
        if "返" in text or "回" in text:
            print(f"  → OCR 找到通关按钮文字「{text}」，点击文字中心 {click}")
            foreground_click(hwnd, click[0], click[1])
            return

    print(f"  → OCR 未找到「返」或「回」，点击兜底坐标 {CFG.clear_click}")
    foreground_click(hwnd, CFG.clear_click[0], CFG.clear_click[1])


HANDLERS = {
    SCENE_START: on_start,
    SCENE_CHOOSE_CARD: on_choose_card,
    SCENE_PATROL: on_patrol,
    SCENE_FAILED: on_failed,
    SCENE_EXTRA: on_extra,
    SCENE_CLEAR: on_clear,
}


def probe(hwnd):
    """单次探测：OCR 识别场景区域 + 三张卡牌文字（不点击），用于校准关键词/坐标。"""
    cap = capture_window(hwnd)
    if cap is None:
        print("[!] 截图失败（窗口可能被最小化）")
        return
    w, h, buf = cap
    print(f"[+] 截图尺寸: {w}x{h}")

    print("[*] 场景区域 OCR（不点击）：")
    text = _ocr_region(buf, w, h, SCENE_OCR_REGION)
    print(f"  [ ] 主区域 {SCENE_OCR_REGION} 识别为「{text}」→ {_match_scene(text)}")
    text2 = _ocr_region(buf, w, h, SCENE_OCR_REGION_FALLBACK)
    print(f"  [ ] 备选区域 {SCENE_OCR_REGION_FALLBACK} 识别为「{text2}」→ {_match_scene(text2)}")

    print("[*] 卡牌 OCR dry-run（不点击，当前构筑为空，仅展示评分）：")
    import ocr_utils
    img = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 4)[:, :, :3]  # BGRA -> BGR
    texts = ocr_utils.recognize_regions(img, CFG.card_ocr_regions)
    decision = POLICY.choose(texts, CFG.card_click_points, record=False)
    for i, (text, reg, pt) in enumerate(zip(texts, CFG.card_ocr_regions, CFG.card_click_points)):
        print(f"  [ ] 区域{i} {reg} 识别为「{text}」，点击坐标 {pt}")
    if decision is not None:
        print(f"  [+] 候选评分：{_format_candidates(decision)}")
        print(f"  [+] 当前构筑为空时将选「{decision['name']}」Lv{decision['level']}，点击 {decision['click']}")
    else:
        print("  [!] 三个区域都没命中优先级数组里的卡牌，将点击兜底坐标")


def _is_admin():
    """当前进程是否以管理员权限运行（即 High 完整性级别）。"""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _relaunch_as_admin():
    """以管理员身份重新启动本脚本（弹出 UAC）。成功返回 True，此时当前进程应退出。"""
    try:
        shell32 = ctypes.windll.shell32
        shell32.ShellExecuteW.restype = ctypes.c_void_p
        script = os.path.abspath(sys.argv[0])
        params = subprocess.list2cmdline(sys.argv[1:])
        cmd = f'"{script}"' + (f' {params}' if params else '')
        ret = shell32.ShellExecuteW(None, "runas", sys.executable, cmd, os.getcwd(), 1)
        # ShellExecute 成功时返回值 > 32
        return bool(ret) and ret > 32
    except Exception:
        return False


def main():
    global CFG, _foreground_hwnd, _click_origin, _refresh_used
    started_at = time.time()
    started_monotonic = time.monotonic()
    autonomous_supply_count = 0

    def format_elapsed(seconds):
        hours, remainder = divmod(int(seconds), 3600)
        minutes, seconds = divmod(remainder, 60)
        hours_text = f"{hours}小时" if hours else ""
        return f"{hours_text}{minutes}分{seconds}秒"

    def log_stopped():
        stopped_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        elapsed = time.monotonic() - started_monotonic
        print(f"[*] 脚本停止时间：{stopped_at}，共运行 {format_elapsed(elapsed)}")
        print(f"[*] 自主补给次数：{autonomous_supply_count}")

    def send_alert_email(email_notify, subject, body):
        sending_at = time.time()
        elapsed = time.monotonic() - started_monotonic
        sending_time = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(sending_at))
        print(f"[*] 邮件发送时间：{sending_time}，脚本已运行 {format_elapsed(elapsed)}")
        subject = f"{subject} | 自主补给 {autonomous_supply_count} 次"
        reward_click_count = get_today_reward_click_count()
        if reward_click_count is None:
            reward_clicks = "未知（本地缓存不可用）"
        else:
            reward_clicks = f"{reward_click_count}/{REWARD_DAILY_LIMIT} 次"
        body += (
            f"\n脚本启动时间：{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(started_at))}\n"
            f"邮件发送时间：{sending_time}\n"
            f"脚本已运行：{format_elapsed(elapsed)}\n"
            f"今日奖励点击次数：{reward_clicks}"
        )
        return email_notify.send_alert_email(subject, body)

    print(f"[*] 脚本启动时间：{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(started_at))}")
    reward_click_count = get_today_reward_click_count()
    if reward_click_count is None:
        print("[!] 今日奖励点击次数未知；为避免超过上限，自动奖励识别已暂停")
    else:
        print(f"[*] 今日奖励点击次数：{reward_click_count}/{REWARD_DAILY_LIMIT}")
    _set_dpi_aware()

    game_hwnd, top_hwnd, cfg = find_client_window()
    if game_hwnd is None:
        print('[!] 未找到“小游戏”或“抖音”窗口，请先打开游戏。')
        log_stopped()
        sys.exit(1)
    CFG = cfg
    _foreground_hwnd = top_hwnd

    _click_origin = move_to_origin(top_hwnd, game_hwnd)
    print(f'[+] 找到窗口「{CFG.keyword}」(顶层句柄 {top_hwnd:#010x}，画面句柄 {game_hwnd:#010x})，客户区原点 {_click_origin}')
    if _click_origin != (0, 0):
        print(f'[!] 游戏画面未对齐到 (0,0)，点击将按偏移 {_click_origin} 补偿')

    hwnd = game_hwnd

    print("[*] 开始场景检测（每秒一次，按 F6 停止）...")
    last_scene = None
    scene_counts = {SCENE_FAILED: 0, SCENE_CLEAR: 0}
    battle_result_counted = False
    repeated_scene = None
    repeated_scene_count = 0
    repeated_scene_started_at = None
    repeated_scene_alert_sent = False
    unknown_start = None
    unknown_dumped = False
    unknown_last_log = None
    unknown_email_sent = False
    while True:
        check_f6()
        if _stop:
            print("[!] 检测到 F6，停止脚本")
            break

        cap = capture_window(hwnd)
        if cap is None:
            if last_scene != "截图中断":
                print("[!] 截图失败（窗口可能被最小化），继续等待…")
                last_scene = "截图中断"
            repeated_scene = None
            repeated_scene_count = 0
            repeated_scene_started_at = None
            repeated_scene_alert_sent = False
            if sleep_check(1.0):
                break
            continue

        w, h, buf = cap
        scene, scene_text = detect_scene(buf, w, h)
        result_confirmed = scene == SCENE_FAILED or (
            scene == SCENE_CLEAR
            and any(keyword in scene_text for keyword in ("挑战完成", "通关", "胜利"))
        )
        if result_confirmed:
            if not battle_result_counted:
                scene_counts[scene] += 1
                battle_result_counted = True
                print(f"[统计] {format_battle_counts(scene_counts)}")
                set_console_title(format_battle_counts(scene_counts))
        elif scene not in scene_counts and scene != SCENE_UNKNOWN:
            # 已确认离开结果页才允许下次计数；未知转场及颜色误判的通关画面不复位。
            battle_result_counted = False

        if scene == repeated_scene:
            repeated_scene_count += 1
        else:
            repeated_scene = scene
            repeated_scene_count = 1
            repeated_scene_started_at = time.monotonic()
            repeated_scene_alert_sent = False

        repeated_scene_elapsed = time.monotonic() - repeated_scene_started_at
        if scene != SCENE_UNKNOWN:
            print(
                f"[检测] 场景「{scene}」连续检测 "
                f"{repeated_scene_count}/{SCENE_REPEAT_ALERT_COUNT} 次，"
                f"持续 {repeated_scene_elapsed:.1f}/{SCENE_REPEAT_ALERT_SECONDS:.0f} 秒"
            )

        # 0:00（含）至 6:00（不含）不触发重复场景告警，保持运行。
        if (scene != SCENE_UNKNOWN
                and datetime.now().hour >= 6
                and repeated_scene_count >= SCENE_REPEAT_ALERT_COUNT
                and repeated_scene_elapsed >= SCENE_REPEAT_ALERT_SECONDS
                and not repeated_scene_alert_sent):
            print(
                f"[告警] 场景「{scene}」连续检测 {repeated_scene_count} 次，"
                f"持续 {repeated_scene_elapsed:.1f} 秒"
            )
            import email_notify
            battle_counts = format_battle_counts(scene_counts)
            subject = f"【自动战斗告警】{battle_counts}"
            body = (
                f"自动战斗脚本连续 {repeated_scene_count} 次、持续 "
                f"{repeated_scene_elapsed:.1f} 秒检测到场景「{scene}」。\n"
                f"最近一次 OCR 识别结果：「{scene_text}」\n"
                f"{battle_counts}"
            )
            email_sent = send_alert_email(email_notify, subject, body)
            repeated_scene_alert_sent = True
            # 任一告警邮件发送成功后立即停止，避免未知画面告警等再次触发导致重复发信。
            if email_sent:
                print("[!] 告警邮件发送成功，停止脚本")
                break

        if scene != last_scene:
            print(f"[场景] → {scene}（OCR「{scene_text}」）")
            last_scene = scene
            # 卡牌策略的每局边界：开始界面开新局，通关/挑战失败归档本局结果（写进决策日志）。
            if scene == SCENE_START:
                if any(symbol in scene_text for symbol in ("￥", "¥")):
                    print(f"  → 开始界面 OCR 包含人民币符号，先点击 {START_CURRENCY_CLICK}")
                    foreground_click(hwnd, START_CURRENCY_CLICK[0], START_CURRENCY_CLICK[1])
                POLICY.start_run()
            elif scene == SCENE_FAILED:
                POLICY.end_run("lose", f"挑战失败时 OCR「{scene_text}」")
                _refresh_used = 0
            elif scene == SCENE_CLEAR:
                POLICY.end_run("clear", f"通关时 OCR「{scene_text}」")
                _refresh_used = 0
            # 只在进入新场景时执行一次动作，避免每秒重复点击
            handler = HANDLERS.get(scene)
            if handler:
                # 进入场景后延迟 2 秒再执行，等画面稳定
                if sleep_check(2):
                    break
                handler_result = handler(hwnd, buf, w, h)
                if scene == SCENE_START and handler_result:
                    autonomous_supply_count += 1
                    print(f"[统计] 自主补给：{autonomous_supply_count} 次")
                # 场景脚本结束后先停 1.5 秒，再检测其他场景
                if sleep_check(1.5):
                    break
                # 动作执行后快速轮询，等画面切走（转场动画），
                # 结束后重置 last_scene，让下一个画面（无论是否与当前同场景）
                # 都被重新识别并处理
                new_scene = wait_scene_change(hwnd, scene)
                # 额外机会是固定点击序列，画面文字易残留；超时未切走时保留 last_scene 防止重复触发。
                # 其余场景（如选择卡牌）动作未使画面切走时需要重试，因此清空 last_scene。
                last_scene = scene if (scene == SCENE_EXTRA and new_scene == scene) else None

        # 未知画面：持续超过 3 秒时打印各规则点实际色值并保存整屏截图，方便定位未建模的画面；
        # 之后每 10 秒再打一次，提示脚本仍在运行（未知场景无对应动作，会一直停留）。
        if scene == SCENE_UNKNOWN:
            if unknown_start is None:
                unknown_start = time.time()
            else:
                elapsed = time.time() - unknown_start
                if not unknown_dumped and elapsed >= 3.0:
                    print(f"[调试] 未知画面已持续 {elapsed:.1f} 秒，场景区域 OCR 结果：「{_ocr_region(buf, w, h, SCENE_OCR_REGION)}」")
                    if save_frame_png(w, h, buf, "_debug_unknown.png"):
                        print("[调试] 已保存未知画面整屏截图 _debug_unknown.png，可打开确认当前场景")
                    unknown_dumped = True
                    unknown_last_log = time.time()
                elif unknown_dumped and time.time() - unknown_last_log >= 10.0:
                    print(f"[调试] 仍在未知画面，已持续 {elapsed:.0f} 秒（无对应动作，等待人工处理）")
                    unknown_last_log = time.time()

                # 未知画面持续超过阈值时发送一次告警邮件（避免每秒重复发送）。
                if not unknown_email_sent and elapsed >= UNKNOWN_ALERT_SECONDS:
                    import email_notify
                    battle_counts = format_battle_counts(scene_counts)
                    subject = f"【自动战斗告警】{battle_counts}"
                    body = battle_counts
                    email_sent = send_alert_email(email_notify, subject, body)
                    unknown_email_sent = True
                    if email_sent:
                        print("[!] 告警邮件发送成功，停止脚本")
                        break

        else:
            unknown_start = None
            unknown_dumped = False
            unknown_email_sent = False

        if sleep_check(1.0):
            break

    print(format_battle_counts(scene_counts))
    log_stopped()


if __name__ == "__main__":
    _set_dpi_aware()
    # 抖音窗口以 High 完整性运行，普通（Medium）进程被 UIPI 拦截，无法移动/前置它；
    # 先尝试提权到管理员（High），否则抖音窗口永远移不到 (0,0)、也无法可靠置前。
    if not _is_admin():
        print("[*] 当前非管理员权限，尝试以管理员身份重新启动（请在弹出的 UAC 窗口点“是”）…")
        if _relaunch_as_admin():
            sys.exit(0)
        print("[!] 提权失败或被取消，继续以普通权限运行（抖音窗口可能无法移动/置前）")

    argv = sys.argv[1:]

    if len(argv) > 0 and argv[0] == "--probe":
        game_hwnd, top_hwnd, cfg = find_client_window()
        if game_hwnd is None:
            print('[!] 未找到“小游戏”或“抖音”窗口，请先打开游戏。')
            sys.exit(1)
        CFG = cfg
        _foreground_hwnd = top_hwnd
        _click_origin = move_to_origin(top_hwnd, game_hwnd)
        probe(game_hwnd)
    elif len(argv) >= 6 and argv[0] == "--cut":
        # 用法: python auto_battle.py --cut x1 y1 x2 y2 输出.png
        game_hwnd, top_hwnd, cfg = find_client_window()
        if game_hwnd is None:
            print('[!] 未找到“小游戏”或“抖音”窗口，请先打开游戏。')
            sys.exit(1)
        CFG = cfg
        x1, y1, x2, y2 = map(int, argv[1:5])
        cut_template(game_hwnd, x1, y1, x2, y2, argv[5])
    else:
        try:
            main()
        except KeyboardInterrupt:
            print("\n[!] 检测到 Ctrl+C，停止脚本")
