"""军标排版 worker（P2 差异化钩子①）：python-docx 后处理。

属于 AI 推理 sidecar，**不在 agent-core 仓库内**，允许 import python-docx。
agent-core 只通过子进程调用本脚本。

用法：python gjb_worker.py apply <input.docx|txt|md> <output.docx> <rules.json>
输出 JSON 到 stdout：{"ok":true} 或 {"ok":false,"error":"..."}

规则 JSON 结构（见 agent_core/office/gjb.py 的 _DEFAULT_RULES）：
  margins: {top,bottom,left,right} mm
  classification: {enabled,text,pages:"all"|"first",size_pt,bold}
  page_number: {enabled,size_pt}
  title: {enabled,size_pt,bold,font}
  body: {font,size_pt}
"""

import json
import re
import sys


def _set_run_font(run, name=None, size_pt=None, bold=None):
    from docx.shared import Pt
    from docx.oxml.ns import qn

    if name:
        run.font.name = name
        rpr = run._element.get_or_add_rPr()
        rfonts = rpr.find(qn("w:rFonts"))
        if rfonts is None:
            from docx.oxml import OxmlElement

            rfonts = OxmlElement("w:rFonts")
            rpr.append(rfonts)
        rfonts.set(qn("w:eastAsia"), name)
    if size_pt is not None:
        run.font.size = Pt(size_pt)
    if bold is not None:
        run.font.bold = bold


def _build_from_text(path):
    """txt/md → Document：首个非空行为标题，其余为正文段落。"""
    from docx import Document

    text = open(path, "r", encoding="utf-8", errors="replace").read()
    doc = Document()
    title_done = False
    for raw in text.splitlines():
        line = raw.strip()
        # 轻剥 markdown 标记（#、*、-、数字列表符保留文字）
        line = re.sub(r"^#{1,6}\s*", "", line)
        line = re.sub(r"^[-*]\s+", "", line)
        line = line.replace("**", "")
        if not line:
            continue
        p = doc.add_paragraph()
        if not title_done:
            p.add_run(line)
            title_done = True
        else:
            p.add_run(line)
    if not doc.paragraphs:
        doc.add_paragraph("")
    return doc


def _apply_margins(doc, m):
    from docx.shared import Mm

    for section in doc.sections:
        section.top_margin = Mm(float(m.get("top", 25)))
        section.bottom_margin = Mm(float(m.get("bottom", 25)))
        section.left_margin = Mm(float(m.get("left", 28)))
        section.right_margin = Mm(float(m.get("right", 25)))


def _apply_classification(section, cls, pages):
    """页眉注入密级标识（左上角，加粗）。"""
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt

    header = section.first_page_header if pages == "first" else section.header
    header.is_linked_to_previous = False
    p = header.paragraphs[0] if header.paragraphs else header.add_paragraph()
    p.text = ""
    p.alignment = WD_ALIGN_PARAGRAPH.LEFT
    run = p.add_run(str(cls.get("text", "")))
    _set_run_font(run, name="黑体", size_pt=float(cls.get("size_pt", 14)),
                  bold=bool(cls.get("bold", True)))


def _apply_page_number(section, pn):
    """页脚居中页码：- 1 -（PAGE 域）。"""
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt

    footer = section.footer
    footer.is_linked_to_previous = False
    p = footer.paragraphs[0] if footer.paragraphs else footer.add_paragraph()
    p.text = ""
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    size = Pt(float(pn.get("size_pt", 10.5)))
    pre = p.add_run("- ")
    pre.font.size = size
    run = p.add_run()
    run.font.size = size
    fld_begin = OxmlElement("w:fldChar")
    fld_begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = " PAGE "
    fld_end = OxmlElement("w:fldChar")
    fld_end.set(qn("w:fldCharType"), "end")
    run._r.append(fld_begin)
    run._r.append(instr)
    run._r.append(fld_end)
    post = p.add_run(" -")
    post.font.size = size


def _apply_title(doc, t):
    if not t.get("enabled", True):
        return
    for p in doc.paragraphs:
        if p.text.strip():
            from docx.enum.text import WD_ALIGN_PARAGRAPH

            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            for run in p.runs:
                _set_run_font(run, name=t.get("font"), size_pt=t.get("size_pt"),
                              bold=t.get("bold", True))
            break


def _apply_body(doc, b):
    from docx.shared import Pt

    style = doc.styles["Normal"]
    if b.get("font"):
        style.font.name = b["font"]
        from docx.oxml.ns import qn

        rpr = style.element.get_or_add_rPr()
        rfonts = rpr.find(qn("w:rFonts"))
        if rfonts is None:
            from docx.oxml import OxmlElement

            rfonts = OxmlElement("w:rFonts")
            rpr.append(rfonts)
        rfonts.set(qn("w:eastAsia"), b["font"])
    if b.get("size_pt"):
        style.font.size = Pt(float(b["size_pt"]))


def apply(src, out, rules):
    ext = re.search(r"\.\w+$", src)
    ext = ext.group(0).lower() if ext else ""
    if ext == ".docx":
        from docx import Document

        doc = Document(src)
    else:
        doc = _build_from_text(src)

    _apply_margins(doc, rules.get("margins", {}))
    _apply_body(doc, rules.get("body", {}))
    _apply_title(doc, rules.get("title", {}))

    cls = rules.get("classification", {})
    if cls.get("enabled") and str(cls.get("text", "")).strip():
        pages = cls.get("pages", "all")
        for section in doc.sections:
            if pages == "first":
                section.different_first_page_header_footer = True
            _apply_classification(section, cls, pages)

    pn = rules.get("page_number", {})
    if pn.get("enabled", True):
        for section in doc.sections:
            _apply_page_number(section, pn)

    doc.save(out)


def main():
    if len(sys.argv) < 5 or sys.argv[1] != "apply":
        print(json.dumps({"ok": False, "error": "用法: gjb_worker.py apply <in> <out.docx> <rules.json>"}))
        return 1
    try:
        with open(sys.argv[4], "r", encoding="utf-8") as f:
            rules = json.load(f)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"规则 JSON 读取失败: {exc}"}))
        return 1
    try:
        apply(sys.argv[2], sys.argv[3], rules)
    except Exception as exc:
        import traceback

        traceback.print_exc(file=sys.stderr)
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps({"ok": True}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
