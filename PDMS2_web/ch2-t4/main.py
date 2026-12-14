# main.py — ch2-t4 描水平線評分（PDMS-2 第 63 題，標準見 RAG/PDMS2.md）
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
from ch2_sheet import crop_sheet, load_unet, get_red_mask, find_black_lines, fit_line, count_events

LINE_MODEL_PATH = ROOT / "models" / "line_model.pth"
OFF_LINE_CM = 0.2     # 紅線中心離黑線中心超過這個距離才算偏離（含筆寬與量測誤差的緩衝）
MIN_RED_RATIO = 0.05  # 紅色至少要出現在黑線長度的這個比例，否則視為沒找到筆跡
MAX_DIST_CM = 1.3     # 標準 1.2 + 緩衝 0.1


def analyze(img, px_per_cm):
    """2 分：偏離不超過 2 次且都在距離內；1 分：偏離 3-4 次或距離過大；0 分：超過 4 次"""
    result = img.copy()
    lines = find_black_lines(img, 1)
    if not lines:
        return -1, "Detection Failed: no black line", result
    line, x0, x1 = lines[0]
    xs = [x for x in range(x0, x1) if line[:, x].any()]
    p = fit_line(xs, [np.where(line[:, x])[0].mean() for x in xs])

    device = "cuda" if torch.cuda.is_available() else "cpu"
    red = get_red_mask(img, load_unet(LINE_MODEL_PATH, device), device)
    dist = np.zeros(x1 - x0)  # 看不到紅色的地方 = 紅線被黑線蓋住 = 沒有偏離
    red_cols = 0
    for i, x in enumerate(range(x0, x1)):
        y_line = np.polyval(p, x)
        ys = np.where(red[:, x])[0]
        ys = ys[np.abs(ys - y_line) < 2.5 * px_per_cm]
        if len(ys):
            red_cols += 1
            dist[i] = abs(ys.mean() - y_line) / px_per_cm
            cv2.circle(result, (x, int(ys.mean())), 2, (0, 255, 255), -1)
    cv2.line(result, (x0, int(np.polyval(p, x0))), (x1, int(np.polyval(p, x1))), (255, 255, 0), 2)
    if red_cols < MIN_RED_RATIO * len(dist):
        return -1, "Detection Failed: no red line", result

    count, max_dist = count_events(dist > OFF_LINE_CM), dist.max()
    if count > 4:
        score = 0
    elif count <= 2 and max_dist < MAX_DIST_CM:
        score = 2
    else:
        score = 1
    return score, f"Score: {score} | Off: {count} | Max: {max_dist:.2f}cm", result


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
