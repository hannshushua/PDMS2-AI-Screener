# ch2_sheet.py — ch2-t4/5/6 共用：裁切紙張，並換算裁切圖上 1 公分是幾個像素
import os
import sys
from pathlib import Path

import cv2
import numpy as np
import torch
import segmentation_models_pytorch as smp

ROOT = Path(__file__).resolve().parent
PAPER_MODEL_PATH = ROOT / "models" / "paper_model.pth"
OUT_W, OUT_H = 2100, 1485
A4_CM, A5_CM = 29.7, 21.0  # 橫放時的長邊


def load_unet(path, device):
    # encoder_weights=None：權重全部來自自己的 .pth，不必連網下載 ImageNet 預訓練檔
    model = smp.Unet(encoder_name="resnet34", encoder_weights=None, in_channels=3, classes=1, activation="sigmoid")
    model.load_state_dict(torch.load(path, map_location=device))
    return model.to(device).eval()


def get_red_mask(img, model, device):
    """紅筆跡 = 紅線模型 ∪ 顏色判斷（模型在紅線貼著黑線時會漏抓）"""
    h, w = img.shape[:2]
    mean, std = np.array([0.485, 0.456, 0.406]), np.array([0.229, 0.224, 0.225])
    rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
    mask = np.zeros((h, w), dtype=np.uint8)
    for y in range(0, h, 512):
        for x in range(0, w, 512):
            patch = np.zeros((512, 512, 3), dtype=np.uint8)
            part = rgb[y:y + 512, x:x + 512]
            ph, pw = part.shape[:2]
            patch[:ph, :pw] = part
            t = torch.from_numpy((patch / 255.0 - mean) / std).permute(2, 0, 1).float().unsqueeze(0)
            with torch.no_grad():
                pred = model(t.to(device)).cpu().numpy().squeeze()
            mask[y:y + ph, x:x + pw] = (pred[:ph, :pw] > 0.4) * 255
    return mask | red_by_color(img)


def red_by_color(img, min_sat=60):
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    return (cv2.inRange(hsv, (0, min_sat, 40), (12, 255, 255))
            | cv2.inRange(hsv, (160, min_sat, 40), (180, 255, 255)))


def _read_px2cm():
    """現場機校正過的比例（原始照片 1 公分幾個像素）：先查 machine_configs，再退回 .env"""
    from dotenv import dotenv_values
    env = dotenv_values(ROOT / ".env")
    machine_id = os.environ.get("PDMS2_MACHINE_ID", "").strip() or env.get("MACHINE_ID")
    try:
        import pymysql
        conn = pymysql.connect(host=env["DB_HOST"], port=int(env.get("DB_PORT") or 3306), user=env["DB_USER"],
                               password=env["DB_PASSWORD"], database=env["DB_NAME"], connect_timeout=5)
        with conn, conn.cursor() as cur:
            cur.execute("SELECT px2cm FROM machine_configs WHERE machine_id=%s", (machine_id,))
            row = cur.fetchone()
        if row and row[0]:
            return float(row[0])
    except Exception as e:
        print(f"讀不到 machine_configs，改用 .env 的比例：{e}", file=sys.stderr)
    return float(env.get("PDMS2_PX2CM") or 0)


def _order_points(pts):
    s, d = pts.sum(axis=1), np.diff(pts, axis=1).ravel()
    return np.array([pts[s.argmin()], pts[d.argmin()], pts[s.argmax()], pts[d.argmax()]], dtype="float32")


def _long_short(quad):
    tl, tr, br, bl = quad
    a = (np.linalg.norm(tr - tl) + np.linalg.norm(br - bl)) / 2
    b = (np.linalg.norm(bl - tl) + np.linalg.norm(br - tr)) / 2
    return max(a, b), min(a, b)


def _find_quad(contour):
    """找紙張四個角。手壓到邊、缺角時輪廓不是四邊形，改用外凸輪廓補成四邊形"""
    approx = cv2.approxPolyDP(contour, 0.02 * cv2.arcLength(contour, True), True)
    if len(approx) == 4:
        quad = _order_points(approx.reshape(4, 2))
    else:
        quad = _order_points(cv2.boxPoints(cv2.minAreaRect(contour)))
        if cv2.contourArea(contour) < 0.85 * cv2.contourArea(quad):
            return None
    long_side, short_side = _long_short(quad)
    # A 系列紙長寬比 1.414；差太多代表紙沒拍完整，硬拉成整張會變形
    return quad if 1.25 < long_side / short_side < 1.6 else None


def crop_sheet(in_path, out_path):
    """裁切紙張並存檔，回傳裁切圖 1 公分的像素數；失敗回傳 None"""
    img = cv2.imread(str(in_path))
    if img is None:
        print(f"圖片讀取失敗：{in_path}", file=sys.stderr)
        return None

    device = "cuda" if torch.cuda.is_available() else "cpu"
    model = load_unet(PAPER_MODEL_PATH, device)
    h, w = img.shape[:2]
    small = cv2.cvtColor(cv2.resize(img, (512, 512)), cv2.COLOR_BGR2RGB) / 255.0
    small = (small - [0.485, 0.456, 0.406]) / [0.229, 0.224, 0.225]
    with torch.no_grad():
        pred = model(torch.from_numpy(small).permute(2, 0, 1).unsqueeze(0).float().to(device))
    mask = cv2.resize((pred.squeeze().cpu().numpy() > 0.5).astype(np.uint8) * 255, (w, h),
                      interpolation=cv2.INTER_NEAREST)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        print("AI 找不到紙張輪廓", file=sys.stderr)
        return None
    contour = max(contours, key=cv2.contourArea)
    px2cm = _read_px2cm()
    quad = _find_quad(contour)
    if quad is None:
        # 模型框到桌面或缺角時，改用亮度找白紙再試一次（桌面是黑的）
        _, bright = cv2.threshold(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        contours, _ = cv2.findContours(bright, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        contour = max(contours, key=cv2.contourArea)
        quad = _find_quad(contour)

    if quad is not None:
        dst = np.array([[0, 0], [OUT_W - 1, 0], [OUT_W - 1, OUT_H - 1], [0, OUT_H - 1]], dtype="float32")
        cv2.imwrite(str(out_path), cv2.warpPerspective(img, cv2.getPerspectiveTransform(quad, dst), (OUT_W, OUT_H)))
        paper_cm = A4_CM
        if px2cm > 0:
            measured = _long_short(quad)[0] / px2cm
            paper_cm = min((A4_CM, A5_CM), key=lambda c: abs(measured - c))
            print(f"紙張長邊約 {measured:.1f} 公分，判定為 {'A4' if paper_cm == A4_CM else 'A5'}")
        return OUT_W / paper_cm

    # 紙張沒拍完整：不拉正，直接用校正比例放大，紙張以外塗成紙的顏色以免被當成黑線
    if px2cm <= 0:
        print("紙張沒拍完整，也沒有校正比例，無法評分", file=sys.stderr)
        return None
    print("紙張沒拍完整，改用校正比例換算", file=sys.stderr)
    paper = np.zeros((h, w), dtype=np.uint8)
    cv2.drawContours(paper, [contour], -1, 255, -1)
    paper = cv2.erode(paper, np.ones((7, 7), np.uint8), borderValue=255)
    filled = img.copy()
    filled[paper == 0] = np.median(img[paper > 0], axis=0)
    px_per_cm = OUT_W / A4_CM
    scale = px_per_cm / px2cm
    cv2.imwrite(str(out_path), cv2.resize(filled, None, fx=scale, fy=scale, interpolation=cv2.INTER_LINEAR))
    return px_per_cm


def fit_line(xs, ys):
    """直線擬合，反覆剔除離群點（筆跡蓋到黑線的地方）"""
    xs, ys = np.array(xs, float), np.array(ys, float)
    p = np.polyfit(xs, ys, 1)
    for _ in range(5):
        r = np.abs(np.polyval(p, xs) - ys)
        keep = r <= max(3, 2.5 * np.median(r))
        p = np.polyfit(xs[keep], ys[keep], 1)
    return p


def find_black_lines(img, count):
    """找印刷的水平黑線，由上到下回傳 [(該線遮罩, x 起點, x 終點)]，數量不足時回傳較少筆"""
    h, w = img.shape[:2]
    dark = (img.max(axis=2) < 100).astype(np.uint8) * 255  # 三個通道都暗才是黑，紅筆的 R 很高不會混進來
    my, mx = int(0.06 * h), int(0.06 * w)  # 排除紙張邊緣
    dark[:my] = dark[h - my:] = 0
    dark[:, :mx] = dark[:, w - mx:] = 0
    dark = cv2.morphologyEx(dark, cv2.MORPH_CLOSE, np.ones((5, 61), np.uint8))
    dark = cv2.morphologyEx(dark, cv2.MORPH_OPEN, np.ones((1, 81), np.uint8))
    _, labels, stats, _ = cv2.connectedComponentsWithStats(
        cv2.morphologyEx(dark, cv2.MORPH_CLOSE, np.ones((15, 121), np.uint8)))
    found = [i for i in range(1, len(stats)) if stats[i][2] > 0.15 * w and stats[i][2] > 4 * stats[i][3]]
    found = sorted(found, key=lambda i: -stats[i][2])[:count]
    return [(dark * (labels == i), int(stats[i][0]), int(stats[i][0] + stats[i][2]))
            for i in sorted(found, key=lambda i: stats[i][1])]


def count_events(flags, min_len=5):
    """連續 True 算一次，太短的視為雜訊"""
    edges = np.diff(np.r_[0, np.asarray(flags, int), 0])
    return int(sum(e - s >= min_len for s, e in zip(np.where(edges == 1)[0], np.where(edges == -1)[0])))
