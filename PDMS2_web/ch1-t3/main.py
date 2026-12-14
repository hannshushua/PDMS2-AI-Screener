import os
import sys

# 沒接住的例外（例如 import torch 失敗）結束碼是 1，會被 web.py 當成 1 分，所以一律改成 -1 回報分析失敗
def _exit_on_crash(*exc_info):
    sys.__excepthook__(*exc_info)
    sys.stdout.flush()
    os._exit(-1)
sys.excepthook = _exit_on_crash

import cv2
import numpy as np
import torch

_original_torch_load = torch.load
def safe_load(*args, **kwargs):
    # 如果呼叫時沒有特別指定 weights_only，就強制設為 False
    kwargs.setdefault('weights_only', False)
    return _original_torch_load(*args, **kwargs)
torch.load = safe_load

from ultralytics import YOLO, SAM
import os
import sys
from pathlib import Path

# 載入側視圖分析所需模組
try:
    from check_gap import CheckGap
    from MaskAnalyzer import MaskAnalyzer
    from StairChecker import StairChecker
    from PyramidChecker import PyramidCheck
    from LayerGrouping import LayerGrouping
except ImportError as e:
    print(f"[ERROR] 缺少側視圖分析所需的模組：{e}")
    sys.exit(-1)

# ================== 模型與環境設定 ==================
device = "cuda" if torch.cuda.is_available() else "cpu"
BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR.parent / ".env"
TOP_MODEL_PATH = BASE_DIR.parent / "models" / "cube_top.pt"    # 俯視圖模型
SIDE_MODEL_PATH = BASE_DIR.parent / "models" / "cube_side.pt"  # 側視圖模型
SAM_CHECKPOINT = BASE_DIR.parent / "models" / "sam2_b.pt"

print(f"[DEBUG] 目前使用設備: {device}", flush=True)

# 初始化 YOLO
try:
    print(f"[DEBUG] 開始加載 YOLO 模型: top={TOP_MODEL_PATH} side={SIDE_MODEL_PATH}", flush=True)
    yolo_top = YOLO(str(TOP_MODEL_PATH))
    yolo_side = YOLO(str(SIDE_MODEL_PATH))
    print("[DEBUG] YOLO 模型加載完成", flush=True)
except Exception as e:
    print(f"[ERROR] YOLO 模型加載失敗：{e}", flush=True)
    sys.exit(-1)

# 初始化 SAM2 (ultralytics)
try:
    print(f"[DEBUG] 開始加載 SAM2 模型: {SAM_CHECKPOINT}", flush=True)
    sam_model = SAM(str(SAM_CHECKPOINT))
    print("[DEBUG] SAM2 模型加載完成", flush=True)
except Exception as e:
    print(f"[ERROR] SAM2 模型加載失敗：{e}", flush=True)
    sys.exit(-1)

MODE_SIDE = 0  # 0 = 階梯, 1 = 金字塔

def return_score(score):
    sys.exit(int(score))

# ================== 通用 SAM 輔助函數 ==================
def get_sam_masks_from_boxes(frame, boxes):
    """ 根據 YOLO 的 boxes 使用 SAM2 生成高品質 Mask，回傳 list[bool HxW] """
    if len(boxes) == 0: return []
    bboxes = np.asarray(boxes, dtype=float)
    results = sam_model.predict(source=frame, bboxes=bboxes, device=device, verbose=False)
    sam_masks = []
    if len(results) > 0 and results[0].masks is not None:
        h, w = frame.shape[:2]
        for m in results[0].masks.data.cpu().numpy():
            mask = m > 0.5
            if mask.shape[:2] != (h, w):
                mask = cv2.resize(mask.astype(np.uint8), (w, h),
                                  interpolation=cv2.INTER_NEAREST).astype(bool)
            sam_masks.append(mask)
    return sam_masks

# ================== ROI 裁切設定 (從 .env 載入) ==================
def _read_env_int(key, default=0):
    if not ENV_PATH.exists():
        return default
    try:
        for raw_line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in raw_line:
                continue
            k, v = raw_line.split("=", 1)
            if k.strip() == key:
                return int(v.strip())
    except Exception:
        return default
    return default

TOP_ROI_X  = _read_env_int("PDMS2_ROI_X")
TOP_ROI_Y  = _read_env_int("PDMS2_ROI_Y")
TOP_ROI_W  = _read_env_int("PDMS2_ROI_W")
TOP_ROI_H  = _read_env_int("PDMS2_ROI_H")
SIDE_ROI_X = _read_env_int("PDMS2_SIDE_ROI_X")
SIDE_ROI_Y = _read_env_int("PDMS2_SIDE_ROI_Y")
SIDE_ROI_W = _read_env_int("PDMS2_SIDE_ROI_W")
SIDE_ROI_H = _read_env_int("PDMS2_SIDE_ROI_H")

# ================== 俯視圖 (TOP View) 分析 ==================
CONF_TOP = 0.75

# OFFSET_RATIO：判定「排列有對齊」的容忍度，相對於積木最長邊。
# 中心點在 X 或 Y 其中一軸的標準差小於「積木最長邊 x 此比例」就算對齊。
# 數值越大越寬鬆（原本寫死 1/8 = 0.125，對 3 歲小朋友太嚴）
OFFSET_RATIO = 0.25

def analyze_image_top(frame, model, initial_get_point=2):
    # === 暫時停用俯視圖 ROI 裁切，直接分析整張原圖 ===
    # 要恢復裁切：把下面四行的註解拿掉，並移除 cropped = frame.copy()
    # if TOP_ROI_W > 0 and TOP_ROI_H > 0:
    #     cropped = frame[TOP_ROI_Y:TOP_ROI_Y+TOP_ROI_H, TOP_ROI_X:TOP_ROI_X+TOP_ROI_W].copy()
    # else:
    #     cropped = frame.copy()
    cropped = frame.copy()

    results = model.predict(source=cropped, conf=CONF_TOP, verbose=False)
    yolo_boxes = results[0].boxes.xyxy.cpu().numpy() if results[0].boxes is not None else []
    
    # 使用 SAM 優化分割
    masks = get_sam_masks_from_boxes(cropped, yolo_boxes)

    centers = []
    max_mask_side = 0
    rotate_ok_list = []
    GET_POINT = initial_get_point

    for mask in masks:
        binary_mask = (mask * 255).astype(np.uint8)
        contours, _ = cv2.findContours(binary_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        for cnt in contours:
            if cv2.contourArea(cnt) < 300: continue
            x, y, w, h = cv2.boundingRect(cnt)
            max_mask_side = max(max_mask_side, max(w, h))

            M = cv2.moments(cnt)
            if M["m00"] != 0:
                cx, cy = int(M["m10"] / M["m00"]), int(M["m01"] / M["m00"])
                centers.append((cx, cy))
                cv2.circle(cropped, (cx, cy), 5, (0, 0, 0), -1)

            if len(cnt) >= 5:
                rect = cv2.minAreaRect(cnt)
                box = np.intp(cv2.boxPoints(rect))
                edge1 = box[1] - box[0]
                edge2 = box[2] - box[1]
                angle = np.arctan2(edge1[1], edge1[0]) * 180 / np.pi if np.linalg.norm(edge1) > np.linalg.norm(edge2) else np.arctan2(edge2[1], edge2[0]) * 180 / np.pi
                
                angle_diff = abs(angle) % 90
                rotate_ok = (angle_diff <= 30 or angle_diff >= 60)
                rotate_ok_list.append(rotate_ok)
                cv2.drawContours(cropped, [box], 0, (0, 255, 0) if rotate_ok else (0, 0, 255), 2)

    # === 暫時停用 offset(對齊) 判斷，只保留旋轉判斷 ===
    # offset = False
    # if len(centers) >= 2 and max_mask_side > 0:
    #     threshold = max_mask_side * OFFSET_RATIO
    #     std_x = np.std([p[0] for p in centers])
    #     std_y = np.std([p[1] for p in centers])
    #     offset = std_x < threshold or std_y < threshold
    # print(f"[DEBUG] offset 檢查：積木最長邊={max_mask_side}, 容忍門檻={threshold:.2f} ({OFFSET_RATIO} 邊長), std_x={std_x:.2f}, std_y={std_y:.2f} -> {'對齊 OK' if offset else 'Offset NG'}", flush=True)
    offset = True  # 停用中：一律視為對齊合格

    is_rotate_ng = not all(rotate_ok_list) if rotate_ok_list else False
    is_offset_ng = not offset
    # if is_offset_ng or is_rotate_ng: GET_POINT = 1
    if is_rotate_ng: GET_POINT = 1
    
    # summary = f"{'Offset !' if is_offset_ng else 'No Offset'} | {'Rotate !' if is_rotate_ng else 'No Rotate'}"
    summary = f"{'Rotate !' if is_rotate_ng else 'No Rotate'}"
    cv2.putText(cropped, summary, (20, 50), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (0,0,255) if GET_POINT==1 else (0,0,0), 3)
    return cropped, summary, GET_POINT

# ================== 側視圖 (SIDE View) 分析 ==================
CONF_SIDE = 0.75
# GAP_RATIO：縫隙需超過積木寬度的幾成才算「有縫隙」，數值越大越不敏感
# 注意：本關（階梯）有縫隙會扣分，此值調低會變嚴格（與 ch1-t4 統一為 0.08；ch1-t2 有縫才得分，已改 0.05）
GAP_RATIO = 0.08

def analyze_image_side(img_path, model):
    frame = cv2.imread(img_path)
    if frame is None: raise ValueError(f"讀不到圖片：{img_path}")
    if SIDE_ROI_W > 0 and SIDE_ROI_H > 0:
        frame = frame[SIDE_ROI_Y:SIDE_ROI_Y+SIDE_ROI_H, SIDE_ROI_X:SIDE_ROI_X+SIDE_ROI_W].copy()
    frame = cv2.flip(frame, 1) # 左右翻面

    annotated = frame.copy()
    instance_mask_canvas = np.zeros_like(frame)

    results = model.predict(source=frame, conf=CONF_SIDE, verbose=False)
    yolo_boxes = results[0].boxes.xyxy.cpu().numpy() if results[0].boxes is not None else []
    
    # 使用 SAM 精細分割
    masks = get_sam_masks_from_boxes(frame, yolo_boxes)
    
    centroids = []
    SCORE = 2
    IS_GAP = False

    for i, mask in enumerate(masks):
        mask_uint8 = (mask * 255).astype(np.uint8)
        M = cv2.moments(mask_uint8)
        color = np.random.randint(0, 255, (3,)).tolist()
        
        # 繪製半透明遮罩與純遮罩圖
        annotated[mask] = annotated[mask] * 0.4 + np.array(color) * 0.6
        instance_mask_canvas[mask] = color

        if M["m00"] != 0:
            cx, cy = M["m10"] / M["m00"], M["m01"] / M["m00"]
            # 中心點統一由下面那個迴圈收集，這裡不要重複加入
            cv2.circle(annotated, (int(cx), int(cy)), 10, (255, 255, 255), -1)

    # 結構判斷 (使用精確的質心)
    grouper = LayerGrouping(layer_ratio=0.5)
    mask_data = []
    # 1. 取得所有中心點，先不繪製顏色
    for i, mask in enumerate(masks):
        mask_uint8 = (mask * 255).astype(np.uint8)
        M = cv2.moments(mask_uint8)
        if M["m00"] != 0:
            cx, cy = M["m10"] / M["m00"], M["m01"] / M["m00"]
            centroids.append((cx, cy))
            mask_data.append({
                "mask": mask, 
                "centroid": (cx, cy), 
                "index": i
            })

    layers = grouper.group_by_y(centroids, boxes=yolo_boxes)
    # 用中位數而非平均，避免單一個偵測歪掉的框拉走整體寬度
    avg_w = np.median([b[2]-b[0] for b in yolo_boxes]) if len(yolo_boxes) > 0 else 1.0
    gap_checker = CheckGap(gap_ratio=GAP_RATIO)
    gap_pairs = gap_checker.check(layers, avg_w)
    if gap_pairs:
        print(f"[DEBUG] 發現 {len(gap_pairs) // 2} 組縫隙，積木寬度: {avg_w:.2f}, 縫隙閾值: {GAP_RATIO * avg_w:.2f} ({GAP_RATIO:.2f} W)", flush=True)
        for pair in gap_pairs[::2]:
            print(f"[DEBUG]   縫隙寬 {pair[2]:.2f}px = {pair[2] / avg_w:.2f} W", flush=True)
    
    # 3. 為每一層隨機生成一種專屬顏色 (RGB)
    layer_colors = {}
    for layer_idx in range(len(layers)):
        # 避免顏色太暗，下限設為 50
        layer_colors[layer_idx] = np.random.randint(50, 255, (3,)).tolist()

    # 4. 根據所屬層級繪製 Mask 與標註文字
    for item in mask_data:
        mask = item["mask"]
        cx, cy = item["centroid"]
        idx_label = item["index"]
        
        # 尋找該積木屬於哪一 Layer
        current_layer_idx = 0
        for l_idx, layer in enumerate(layers):
            if (cx, cy) in layer:
                current_layer_idx = l_idx
                break
        
        # 取得該層專屬顏色
        color = layer_colors.get(current_layer_idx, [255, 255, 255])
        
        # 將 Mask 疊加到影像上
        annotated[mask] = annotated[mask] * 0.4 + np.array(color) * 0.6
        instance_mask_canvas[mask] = color

        # 標註中心點
        cv2.circle(annotated, (int(cx), int(cy)), 10, (255, 255, 255), -1)
        
        # 標註層級與編號 (例如：L1-0 代表第 1 層的第 0 號積木)
        text = f"L{current_layer_idx + 1}-{idx_label}"
        cv2.putText(annotated, text, (int(cx) - 25, int(cy) - 15), 
                    cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)

    if gap_pairs:
        IS_GAP = True
        for p1, p2, _ in gap_pairs:
            cv2.line(annotated, (int(p1[0]), int(p1[1])), (int(p2[0]), int(p2[1])), (0,0,255), 3)
        if MODE_SIDE == 0: SCORE = 1
    else:
        if MODE_SIDE == 1: SCORE = 1

    
    
    msg = "OK"
    if MODE_SIDE == 0:
        res, msg = StairChecker().check(layers)
        if not res: SCORE = 0
    else:
        res, msg = PyramidCheck().check_pyramid(layers, avg_w//2, IS_GAP)
        if not res: SCORE = 0

    cv2.putText(annotated, f"Score: {SCORE}/2 | {msg}", (10, 40), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 255, 255), 2)
    
    # 水平合併結果圖 (原圖+遮罩 | 純實例遮罩)
    combined = np.hstack((cv2.resize(annotated, (0,0), fx=0.5, fy=0.5), 
                          cv2.resize(instance_mask_canvas, (0,0), fx=0.5, fy=0.5)))
    return combined, SCORE

# ================== 主程式執行區塊 ==================
# ================== 測試模式輔助 ==================
def _show_result(title, img, save_path=None):
    """把結果圖顯示出來（太大就自動縮小），順便存一份檔案。"""
    if img is None:
        print(f"[TEST] {title}：沒有結果圖", flush=True)
        return
    if save_path:
        cv2.imwrite(save_path, img)
        print(f"[TEST] 結果已存到：{save_path}", flush=True)
    h, w = img.shape[:2]
    scale = min(1.0, 1280 / max(w, 1), 720 / max(h, 1))
    view = cv2.resize(img, (int(w * scale), int(h * scale))) if scale < 1.0 else img
    try:
        cv2.imshow(title, view)
        print("[TEST] 按任意鍵繼續／關閉視窗...", flush=True)
        cv2.waitKey(0)
        cv2.destroyAllWindows()
    except cv2.error as e:
        print(f"[TEST] 這個環境無法開視窗（{e}），請直接看存檔。", flush=True)


def _result_path(src_path):
    base, ext = os.path.splitext(src_path)
    return f"{base}_result{ext or '.jpg'}"


if __name__ == "__main__":
    print("[DEBUG] ch1-t3 main.py 開始執行", flush=True)
    # ===== 測試模式：python main.py --test <側視圖> [俯視圖] =====
    if len(sys.argv) > 1 and sys.argv[1] in ("--test", "-t"):
        if len(sys.argv) < 3:
            print("用法：python main.py --test <側視圖路徑> [俯視圖路徑]", flush=True)
            sys.exit(-1)
        side_path = sys.argv[2]
        top_path = sys.argv[3] if len(sys.argv) > 3 else None

        print(f"[TEST] 分析側視圖：{side_path}（MODE_SIDE={MODE_SIDE}）", flush=True)
        result_side, s_side = analyze_image_side(side_path, yolo_side)
        print(f"[TEST] 側視圖得分：{s_side}", flush=True)
        _show_result(f"ch1-t3 side  score={s_side}", result_side, _result_path(side_path))

        if top_path:
            print(f"[TEST] 分析俯視圖：{top_path}", flush=True)
            frame_top = cv2.imread(top_path)
            if frame_top is None:
                print(f"[TEST] 讀不到俯視圖：{top_path}", flush=True)
            else:
                result_top, summary, s_top = analyze_image_top(frame_top, yolo_top)
                print(f"[TEST] 俯視圖得分：{s_top}", flush=True)
                _show_result(f"ch1-t3 top  score={s_top}", result_top, _result_path(top_path))
        sys.exit(0)


    if len(sys.argv) <= 2:
        print("缺少參數 uid, img_id")
        sys.exit(-1)
        
    uid, img_id = sys.argv[1], sys.argv[2]
    SIDE_IMG_PATH = os.path.join("kid", uid, f"{img_id}-side.jpg")
    TOP_IMG_PATH = os.path.join("kid", uid, f"{img_id}-top.jpg")

    try:
        # 1. 執行側視圖分析
        print(f"[DEBUG] 分析側視圖: {SIDE_IMG_PATH}", flush=True)
        result_side, s_side = analyze_image_side(SIDE_IMG_PATH, yolo_side)
        side_res_path = os.path.join("kid", uid, f"{img_id}-side_result.jpg")
        cv2.imwrite(side_res_path, result_side)
        print(f"側視圖得分: {s_side}")

        # 2. 執行俯視圖分析
        print(f"[DEBUG] 分析俯視圖: {TOP_IMG_PATH}", flush=True)
        frame_top = cv2.imread(TOP_IMG_PATH)
        if frame_top is None: raise ValueError("讀取俯視圖失敗")
        
        result_top, summary, s_top = analyze_image_top(frame_top, yolo_top)
        top_res_path = os.path.join("kid", uid, f"{img_id}-top_result.jpg")
        cv2.imwrite(top_res_path, result_top)
        print(f"俯視圖得分: {s_top}")

        # 3. 輸出最終計分
        final_score = min([s for s in [s_side, s_top] if s != -1])
        print(f"最終最低得分：{final_score}")
        print("[DEBUG] ch1-t3 main.py 執行完成", flush=True)
        return_score(final_score)
        
    except Exception as e:
        print(f"[ERROR] 執行出錯: {e}")
        import traceback
        traceback.print_exc()
        return_score(-1)