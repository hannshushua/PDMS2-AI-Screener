# main.py — ch2-t5 兩線間塗色評分（PDMS-2 第 71 題，標準見 RAG/PDMS2.md）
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

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from ch2_sheet import crop_sheet, red_by_color, find_black_lines, fit_line, count_events

CROSS_CM = 0.1    # 超出黑線外緣這個距離才算越線一次（筆尖碰到線不算）
MIN_FILL = 0.75   # 標準：塗滿 3/4


def analyze(img, px_per_cm):
    """2 分：塗滿 3/4 且越線不超過 2 次；1 分：越線 3-4 次或沒塗滿；0 分：越線超過 4 次或幾乎沒塗"""
    result = img.copy()
    lines = find_black_lines(img, 2)
    if len(lines) < 2:
        return -1, "Detection Failed: lines not found", result
    red = red_by_color(img, 90) > 0
    x0, x1 = max(l[1] for l in lines) + 15, min(l[2] for l in lines) - 15

    edges, count = [], 0
    for (line, _, _), sign in zip(lines, (-1, 1)):  # 上線往上、下線往下才算出界
        xs = [x for x in range(x0, x1) if line[:, x].any()]
        p = fit_line(xs, [np.where(line[:, x])[0][0 if sign < 0 else -1] for x in xs])
        over = np.zeros(x1 - x0)
        for i, x in enumerate(range(x0, x1)):
            d = (np.where(red[:, x])[0] - np.polyval(p, x)) * sign
            d = d[(d > 0) & (d < 3 * px_per_cm)]
            if len(d):
                over[i] = d.max() / px_per_cm
            if over[i] > CROSS_CM:
                y = int(np.polyval(p, x))
                cv2.line(result, (x, y), (x, int(y + sign * over[i] * px_per_cm)), (255, 0, 255), 1)
        count += count_events(over > CROSS_CM)
        cv2.line(result, (x0, int(np.polyval(p, x0))), (x1, int(np.polyval(p, x1))), (255, 255, 0), 2)
        edges.append(np.polyval(p, (x0 + x1) / 2))

    margin = int(0.3 * px_per_cm)  # 扣掉黑線本身的粗細
    fill = red[int(edges[0]) + margin:int(edges[1]) - margin, x0:x1].mean()
    if count > 4 or fill < 0.2:
        score = 0
    elif count <= 2 and fill >= MIN_FILL:
        score = 2
    else:
        score = 1
    return score, f"Score: {score} | Fill: {fill:.0%} | Over: {count}", result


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
