# main.py — ch2-t6 兩點連線評分（PDMS-2 第 67 題，標準見 RAG/PDMS2.md）
import os
import sys

# 沒接住的例外（例如 import torch 失敗）結束碼是 1，會被 web.py 當成 1 分，所以一律改成 -1 回報分析失敗
def _exit_on_crash(*exc_info):
    sys.__excepthook__(*exc_info)
    sys.stdout.flush()
    os._exit(-1)
sys.excepthook = _exit_on_crash

from pathlib import Path

import cv2
import numpy as np
import torch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from ch2_sheet import crop_sheet, load_unet, get_red_mask

LINE_MODEL_PATH = ROOT / "models" / "line_model.pth"
SCORE2_CM = 0.7  # 標準 0.6 + 量測誤差緩衝 0.1
SCORE1_CM = 1.3  # 標準 1.2 + 緩衝 0.1


def find_two_dots(img):
    """開運算先把碰到圓點的細紅線削掉，剩下的圓形就是印刷圓點"""
    h, w = img.shape[:2]
    dark = (cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) < 135).astype(np.uint8) * 255
    m = int(0.08 * w)  # 排除紙張邊緣與影印外框
    dark[:m] = dark[h - m:] = 0
    dark[:, :m] = dark[:, w - m:] = 0
    dark = cv2.morphologyEx(dark, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (35, 35)))
    _, _, stats, centers = cv2.connectedComponentsWithStats(dark)
    dots = [i for i in range(1, len(stats))
            if min(stats[i][2:4]) / max(stats[i][2:4]) > 0.7 and stats[i][4] < 9000]
    dots = sorted(dots, key=lambda i: -stats[i][4])[:2]
    return sorted((centers[i] for i in dots), key=lambda c: c[0])


def analyze(img, px_per_cm):
    """量兩點之間紅線離「兩點直線」的最大距離"""
    result = img.copy()
    dots = find_two_dots(img)
    if len(dots) < 2:
        return -1, "Detection Failed: dots not found", result
    a, b = dots
    length = np.linalg.norm(b - a)
    along = (b - a) / length
    normal = np.array([-along[1], along[0]])

    device = "cuda" if torch.cuda.is_available() else "cpu"
    ys, xs = np.where(get_red_mask(img, load_unet(LINE_MODEL_PATH, device), device))
    pts = np.c_[xs, ys] - a
    pos, off = pts @ along, pts @ normal
    near = np.abs(off) < 3 * px_per_cm
    pos, off = pos[near], off[near]

    steps = np.arange(0, length, 10)
    centers = [(s, off[(pos >= s) & (pos < s + 10)].mean()) for s in steps if ((pos >= s) & (pos < s + 10)).any()]
    cv2.line(result, tuple(int(v) for v in a), tuple(int(v) for v in b), (255, 255, 0), 3)
    for s, o in centers:
        cv2.circle(result, tuple(int(v) for v in a + along * s + normal * o), 4, (0, 255, 255), -1)
    if len(centers) < 0.5 * len(steps):
        return -1, "Detection Failed: no red line", result

    max_dist = max(abs(o) for _, o in centers) / px_per_cm
    score = 2 if max_dist < SCORE2_CM else (1 if max_dist <= SCORE1_CM else 0)
    return score, f"Score: {score} | Max: {max_dist:.2f}cm", result


def main():
    if len(sys.argv) < 3:
        print("用法：python main.py <uid> <img_id>", file=sys.stderr)
        sys.exit(-1)
    folder = ROOT / "kid" / sys.argv[1]
    img_id = sys.argv[2]
    cropped_path = folder / f"{img_id}_cropped.jpg"
    result_path = folder / f"{img_id}_result.jpg"

    px_per_cm = crop_sheet(folder / f"{img_id}.jpg", cropped_path)
    if px_per_cm is None:
        sys.exit(-1)
    score, text, result_img = analyze(cv2.imread(str(cropped_path)), px_per_cm)

    color = (0, 0, 255) if score < 0 else (0, 160, 0)
    cv2.putText(result_img, text, (50, 120), cv2.FONT_HERSHEY_SIMPLEX, 2, color, 5)
    cv2.imwrite(str(result_path), result_img)
    print(f"結果圖已儲存：{result_path} | {text} | 得分：{score}")
    sys.exit(score)


if __name__ == "__main__":
    main()
