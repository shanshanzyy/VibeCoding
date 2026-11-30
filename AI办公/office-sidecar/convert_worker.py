"""文档转换 worker（P1.6）：PDF/图片 → 可编辑 .docx。

属于 AI 推理 sidecar（与未来 FunASR 共用运行时），**不在 agent-core 仓库内**，
因此允许 import 重依赖（fitz/pdf2docx/paddlex）。agent-core 只通过子进程调用本脚本。

用法：python convert_worker.py <input> <output.docx> [mode]
  mode = auto(默认) | direct | ocr
  - direct：电子版 PDF（有文字层）→ pdf2docx 版式级直转
  - ocr：扫描件/图片 → PaddleX PP-StructureV3 结构级重建
输出 JSON 到 stdout：{"ok":true,"mode":"direct|ocr"} 或 {"ok":false,"error":"..."}
"""

import json
import os
import sys
import tempfile

# paddlepaddle 2.6 与系统 protobuf 7.x 不兼容，强制走纯 Python 实现（慢但可用）。
# 必须在任何 paddle/paddlex 相关 import 之前设置。
os.environ.setdefault("PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION", "python")

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"}


def _has_text_layer(pdf_path: str) -> bool:
    import fitz

    doc = fitz.open(pdf_path)
    try:
        for page in doc:
            if len(page.get_text().strip()) > 10:
                return True
        return False
    finally:
        doc.close()


def _direct(pdf_path: str, out_docx: str) -> None:
    from pdf2docx import Converter

    cv = Converter(pdf_path)
    try:
        cv.convert(out_docx)
    finally:
        cv.close()


def _ocr(input_path: str, out_docx: str) -> None:
    """PaddleX PP-StructureV3 → save_to_word。图片直接喂；PDF 先渲染成页图。

    注意：paddle 3.0.0 CPU 静态图对超大输入（长边 >~2300px）会内存/内核崩溃
    （RuntimeError / ACCESS_VIOLATION），故页图按 72dpi 渲染（长边 ≤1653px），
    实测该尺寸推理稳定且 OCR 精度足够。
    """
    from paddlex import create_pipeline

    imgs = []
    tmpdir = None
    try:
        import fitz

        tmpdir = tempfile.mkdtemp(prefix="p16-render-")
        ext = os.path.splitext(input_path)[1].lower()
        if ext == ".pdf":
            doc = fitz.open(input_path)
            try:
                for i, page in enumerate(doc):
                    pix = page.get_pixmap(dpi=72)
                    p = os.path.join(tmpdir, f"page_{i}.png")
                    pix.save(p)
                    imgs.append(p)
            finally:
                doc.close()
        else:
            # 图片：用 fitz 统一转成限长边的 PNG，避免超大原图触发内核崩溃
            src = fitz.open(input_path)
            try:
                for i, page in enumerate(src):
                    rect = page.rect
                    long_side = max(rect.width, rect.height)
                    scale = min(1.0, 1653.0 / long_side) if long_side > 0 else 1.0
                    mat = fitz.Matrix(scale, scale)
                    pix = page.get_pixmap(matrix=mat, dpi=72)
                    p = os.path.join(tmpdir, f"page_{i}.png")
                    pix.save(p)
                    imgs.append(p)
            finally:
                src.close()

        pipeline = create_pipeline("PP-StructureV3")
        # save_to_word 对多图一次 predict 会按页合并到一个 docx
        outdir = os.path.dirname(out_docx) or "."
        stem = os.path.splitext(os.path.basename(out_docx))[0]
        merged_dir = os.path.join(outdir, f"{stem}_ocr")
        first = True
        for img in imgs:
            for res in pipeline.predict(img):
                if first:
                    res.save_to_word(merged_dir)
                    first = False
                else:
                    res.save_to_word(os.path.join(outdir, f"{stem}_ocr_p{imgs.index(img)}"))
        # 取第一页产物重命名为目标文件名
        produced = None
        if os.path.isdir(merged_dir):
            for f in sorted(os.listdir(merged_dir)):
                if f.endswith(".docx"):
                    produced = os.path.join(merged_dir, f)
                    break
        if produced is None:
            raise RuntimeError("save_to_word 未产出 docx 文件")
        os.replace(produced, out_docx)
    finally:
        if tmpdir:
            import shutil

            shutil.rmtree(tmpdir, ignore_errors=True)


def main() -> int:
    if len(sys.argv) < 3:
        print(json.dumps({"ok": False, "error": "用法: convert_worker.py <input> <output.docx> [mode]"}))
        return 2
    src, dst = sys.argv[1], sys.argv[2]
    mode = sys.argv[3] if len(sys.argv) > 3 else "auto"
    ext = os.path.splitext(src)[1].lower()
    try:
        if mode == "auto":
            if ext == ".pdf":
                mode = "direct" if _has_text_layer(src) else "ocr"
            elif ext in IMAGE_EXTS:
                mode = "ocr"
            else:
                print(json.dumps({"ok": False, "error": f"不支持的文件类型 {ext}"}, ensure_ascii=False))
                return 1
        if mode == "direct":
            _direct(src, dst)
        else:
            _ocr(src, dst)
        print(json.dumps({"ok": True, "mode": mode}, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"[:500]}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
