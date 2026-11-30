"""会议纪要 sidecar worker（P2/P3）：FunASR 离线转写 + 声纹分离 + SRT 导出。

用法：
    python meeting_worker.py transcribe <audio_path> <output_json> [--diarize]
    python meeting_worker.py export-srt <transcript_json> <output_srt>

输出（transcribe）：
    {"ok": true, "segments": [{"start": 0.0, "end": 2.5, "text": "...",
      "speaker": "说话人1"(仅 --diarize)}, ...], "duration": 64.8, "elapsed": 4.8}

声纹分离（P3）：funasr cam++ 说话人嵌入 + sklearn 层次聚类（余弦距离 0.55）。
不用 modelscope speaker-diarization pipeline——其 onnxruntime 在本机挂起/极慢。

依赖（系统 python，非 sidecar venv）：
    funasr, torch, soundfile, numpy；--diarize 额外：scikit-learn
"""

import json
import subprocess
import sys
import time
from pathlib import Path


def _diarize_segments(data, sr: int, segments: list) -> None:
    """声纹分离（P3，进程内 funasr 栈）：cam++ 嵌入 + 层次聚类，原地贴 speaker 标签。

    阈值标定（官方样例）：同人余弦相似度 0.69，异人 ≈0.0 → 距离阈值 0.55。
    失败静默降级（不影响转写产物）。
    """
    import numpy as np
    from funasr import AutoModel

    try:
        sv = AutoModel(model="iic/speech_campplus_sv_zh-cn_16k-common", disable_update=True)
        embs, used = [], []
        for idx, seg in enumerate(segments):
            s = int(float(seg["start"]) * sr)
            e = min(len(data), int(float(seg["end"]) * sr))
            if e - s < int(0.5 * sr):  # <0.5s 片段嵌入不可靠，跳过
                continue
            res = sv.generate(input=data[s:e], fs=sr)
            emb = res[0]["spk_embedding"]
            emb = emb.detach().cpu().numpy().flatten().astype("float32")
            norm = float(np.linalg.norm(emb)) + 1e-8
            embs.append(emb / norm)
            used.append(idx)
        if not embs:
            return
        if len(embs) == 1:
            segments[used[0]]["speaker"] = "说话人1"
            return
        from sklearn.cluster import AgglomerativeClustering

        labels = AgglomerativeClustering(
            n_clusters=None, metric="cosine", linkage="average",
            distance_threshold=0.55,
        ).fit_predict(np.vstack(embs))
        for li, idx in enumerate(used):
            segments[idx]["speaker"] = f"说话人{int(labels[li]) + 1}"
    except Exception as exc:
        print(f"[warn] 声纹分离失败（降级为无说话人）: {exc}", file=sys.stderr)


def transcribe(audio_path: Path, output_json: Path, do_diarize: bool = False) -> None:
    """FunASR 离线转写：VAD 分段 + Paraformer + 标点（带时间戳）；可选声纹分离。"""
    import numpy as np
    import soundfile as sf
    from funasr import AutoModel

    t0 = time.time()

    # 加载音频（soundfile 读 wav/flac/mp3 等）
    try:
        data, sr = sf.read(str(audio_path))
    except Exception as exc:
        result = {"ok": False, "error": f"音频加载失败: {exc}"}
        output_json.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        sys.exit(1)

    if data.ndim > 1:
        # 多声道转单声道（取第一列）
        data = data[:, 0]
    data = data.astype("float32")

    # 1. VAD 分段拿时间区间
    vad = AutoModel(model="iic/speech_fsmn_vad_zh-cn-16k-common-pytorch", disable_update=True)
    vad_res = vad.generate(input=data, fs=sr)
    intervals = []
    if vad_res and isinstance(vad_res, list):
        intervals = vad_res[0].get("value", [])
    if not intervals:
        # 无 VAD 结果：整段作为一条
        intervals = [[0, int(len(data) / sr * 1000)]]

    # 2. Paraformer + 标点逐段转写
    model = AutoModel(
        model="iic/speech_paraformer-large_asr_nat-zh-cn-16k-common-vocab8404-pytorch",
        punc_model="iic/punc_ct-transformer_zh-cn-common-vocab272727-pytorch",
        disable_update=True,
    )

    segments = []
    for start_ms, end_ms in intervals:
        s = max(0, int(start_ms * sr / 1000))
        e = min(len(data), int(end_ms * sr / 1000))
        if e - s < int(0.2 * sr):  # 跳过 <0.2s 的碎段
            continue
        chunk = data[s:e]
        res = model.generate(input=chunk, fs=sr)
        text = ""
        if res and isinstance(res, list):
            text = res[0].get("text", "").strip()
        if text:
            segments.append({
                "start": round(start_ms / 1000, 2),
                "end": round(end_ms / 1000, 2),
                "text": text,
            })

    elapsed = round(time.time() - t0, 1)
    duration = round(segments[-1]["end"], 1) if segments else round(len(data) / sr, 1)

    # 3. 声纹分离（P3）：进程内 cam++ 嵌入 + 聚类，给每条 ASR 段贴说话人标签
    if do_diarize and segments:
        t1 = time.time()
        _diarize_segments(data, sr, segments)
        elapsed = round(time.time() - t0, 1)
        print(f"[info] diarize done {round(time.time() - t1, 1)}s", file=sys.stderr)

    result = {
        "ok": True,
        "segments": segments,
        "duration": duration,
        "elapsed": elapsed,
    }
    output_json.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    # 标准输出一行 JSON 供编排层解析
    print(json.dumps({"ok": True, "duration": result["duration"], "elapsed": elapsed}, ensure_ascii=False))


def export_srt(transcript_json: Path, output_srt: Path) -> None:
    """将转写结果导出为 SRT 字幕文件。"""
    data = json.loads(transcript_json.read_text(encoding="utf-8"))
    segments = data.get("segments", [])

    def _fmt_time(seconds: float) -> str:
        h = int(seconds // 3600)
        m = int((seconds % 3600) // 60)
        s = int(seconds % 60)
        ms = int((seconds % 1) * 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    lines = []
    for i, seg in enumerate(segments, 1):
        start = _fmt_time(seg["start"])
        end = _fmt_time(seg["end"])
        text = seg["text"]
        if seg.get("speaker"):
            text = f"[{seg['speaker']}] {text}"
        lines.append(f"{i}\n{start} --> {end}\n{text}\n")

    output_srt.write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({"ok": True, "count": len(segments)}, ensure_ascii=False))


if __name__ == "__main__":
    if len(sys.argv) < 4:
        print("Usage: meeting_worker.py <transcribe|export-srt> <input> <output> [--diarize]", file=sys.stderr)
        sys.exit(1)

    cmd = sys.argv[1]
    input_path = Path(sys.argv[2])
    output_path = Path(sys.argv[3])
    flags = set(sys.argv[4:])

    if cmd == "transcribe":
        transcribe(input_path, output_path, do_diarize="--diarize" in flags)
    elif cmd == "export-srt":
        export_srt(input_path, output_path)
    else:
        print(f"Unknown command: {cmd}", file=sys.stderr)
        sys.exit(1)
