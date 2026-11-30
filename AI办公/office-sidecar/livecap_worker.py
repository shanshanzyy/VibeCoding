"""实时字幕 sidecar worker（P3）：WASAPI loopback/麦克风采集 + FunASR 流式转写。

用法：
    python livecap_worker.py <output_json> [--source loopback|mic] [--device N]
                             [--seconds N] [--file wav_path]

持续把状态 JSON 原子写入 output_json（编排层轮询取增量字幕）：
    {"ok": true, "status": "running|stopped|failed", "source": "loopback",
     "started": epoch, "updated": epoch, "elapsed": 秒,
     "lines": [{"start": 1.2, "end": 5.6, "text": "..."}],
     "partial": "正在说的半句…", "error": ""}

--file 为测试模式：读 wav 按实时节奏灌入同一条流式管线（无硬件环境可验证）。

依赖（系统 python）：pyaudiowpatch, funasr, torch, numpy, soundfile(--file 时)
"""

import json
import sys
import time
from pathlib import Path

_TARGET_RATE = 16000


def write_state(out_path: Path, state: dict) -> None:
    """原子写状态文件；Windows 下读方可能短暂占用目标文件，重试后退回直写。"""
    payload = json.dumps(state, ensure_ascii=False)
    tmp = out_path.with_suffix(".tmp")
    tmp.write_text(payload, encoding="utf-8")
    for _ in range(5):
        try:
            tmp.replace(out_path)
            return
        except PermissionError:
            time.sleep(0.2)
    try:
        out_path.write_text(payload, encoding="utf-8")
        tmp.unlink(missing_ok=True)
    except PermissionError:
        pass  # 下一轮循环会再写


def pick_device(pa, source: str, device_index):
    """解析采集设备：loopback 取默认输出设备的回环，mic 取默认输入。"""
    if source == "loopback":
        if device_index is None:
            info = pa.get_default_wasapi_loopback()
        else:
            info = pa.get_device_info_by_index(device_index)
        return int(info["index"]), int(info["defaultSampleRate"]), max(1, int(info["maxInputChannels"]))
    info = pa.get_default_input_device_info()
    return int(info["index"]), int(info["defaultSampleRate"]), max(1, int(info["maxInputChannels"]))


def to_mono_16k(samples, channels: int, rate: int):
    """多声道→单声道，任意采样率→16k（线性插值，600ms 粒度足够）。"""
    import numpy as np

    if channels > 1:
        n = len(samples) // channels * channels
        samples = samples[:n].reshape(-1, channels).mean(axis=1)
    if rate != _TARGET_RATE:
        target = int(len(samples) * _TARGET_RATE / rate)
        x_old = np.linspace(0.0, 1.0, len(samples), endpoint=False)
        x_new = np.linspace(0.0, 1.0, target, endpoint=False)
        samples = np.interp(x_new, x_old, samples)
    return samples.astype("float32")


def run(out_path: Path, source: str, device_index, max_seconds: int, wav_file) -> None:
    import numpy as np
    import pyaudiowpatch as pa

    state = {
        "ok": True, "status": "running", "source": source,
        "started": time.time(), "updated": time.time(), "elapsed": 0.0,
        "lines": [], "partial": "", "error": "",
    }

    pa_inst = pa.PyAudio()
    if wav_file:
        # 测试模式：固定 16k 单声道灌入
        in_rate, channels, stream, device = _TARGET_RATE, 1, None, -1
    else:
        device, in_rate, channels = pick_device(pa_inst, source, device_index)
        chunk_frames = int(in_rate * 0.6)
        stream = pa_inst.open(
            format=pa.paInt16, channels=channels, rate=in_rate,
            input=True, input_device_index=device, frames_per_buffer=chunk_frames,
        )
        state["device"] = pa_inst.get_device_info_by_index(device)["name"]
    write_state(out_path, state)

    from funasr import AutoModel

    model = AutoModel(model="paraformer-zh-streaming", disable_update=True)
    chunk_size = [0, 10, 5]  # 官方推荐：600ms 左看 / 300ms 右看
    cache = {}

    stop_flag = out_path.with_suffix(".stop")
    t0 = time.time()
    partial, partial_start, last_voice = "", None, t0
    chunk_frames = int(in_rate * 0.6)

    def flush():
        """收尾：把未成句的 partial 落为一条字幕。

        注：funasr 1.3.1 的流式 generate 不支持 input=None 的 final 调用，
        is_final=True 需随最后一个音频块传入（见 _feed）。
        """
        nonlocal partial, partial_start
        now = time.time() - t0
        if partial:
            state["lines"].append({
                "start": round(partial_start if partial_start is not None else now, 1),
                "end": round(now, 1), "text": partial,
            })
        partial, partial_start = "", None
        state["partial"] = ""

    def _feed(chunk, rms, final=False) -> bool:
        """喂一块 16k 音频给流式模型，维护 partial/lines。返回 False 表示应退出。"""
        nonlocal partial, partial_start, last_voice
        now = time.time() - t0
        res = model.generate(input=chunk, cache=cache, is_final=final,
                             chunk_size=chunk_size,
                             encoder_chunk_look_back=4, decoder_chunk_look_back=1)
        text = ""
        if res:
            text = str(res[0].get("text", "")).replace("▁", "").strip()
        if text:
            if partial_start is None:
                partial_start = now
            partial += text
            last_voice = time.time()
            state["partial"] = partial
            if len(partial) >= 40:  # 长句兜底断行（流式模型无标点，纯静音切分不可靠）
                state["lines"].append({
                    "start": round(partial_start, 1), "end": round(now, 1), "text": partial,
                })
                partial, partial_start = "", None
                state["partial"] = ""
        elif partial and rms < 0.01 and time.time() - last_voice > 1.2:
            state["lines"].append({
                "start": round(partial_start if partial_start is not None else now, 1),
                "end": round(now, 1), "text": partial,
            })
            partial, partial_start = "", None
            state["partial"] = ""
        state["updated"] = time.time()
        state["elapsed"] = round(now, 1)
        write_state(out_path, state)
        return True

    try:
        if wav_file:
            import soundfile as sf

            data, sr = sf.read(str(wav_file))
            if data.ndim > 1:
                data = data[:, 0]
            data = data.astype("float32")
            step = int(sr * 0.6)
            total = len(data)
            for i in range(0, total, step):
                if stop_flag.exists():
                    break
                chunk = to_mono_16k(data[i:i + step], 1, sr)
                rms = float(np.sqrt(np.mean(chunk ** 2))) if len(chunk) else 0.0
                if not _feed(chunk, rms, final=(i + step) >= total):
                    break
                time.sleep(min(0.6, max(0.0, t0 + i / sr + 0.6 - time.time())))
        else:
            while True:
                if stop_flag.exists() or time.time() - t0 > max_seconds:
                    break
                raw = stream.read(chunk_frames, exception_on_overflow=False)
                samples = np.frombuffer(raw, dtype=np.int16).astype("float32") / 32768.0
                chunk = to_mono_16k(samples, channels, in_rate)
                rms = float(np.sqrt(np.mean(chunk ** 2))) if len(chunk) else 0.0
                if not _feed(chunk, rms):
                    break

        flush()
        state["status"] = "stopped"
    except Exception as exc:
        state["status"] = "failed"
        state["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if stream is not None:
            try:
                stream.stop_stream()
                stream.close()
            except Exception:
                pass
        pa_inst.terminate()
        state["updated"] = time.time()
        state["elapsed"] = round(time.time() - t0, 1)
        write_state(out_path, state)

    print(json.dumps({"ok": state["status"] == "stopped",
                      "lines": len(state["lines"])}, ensure_ascii=False))


def parse_args(argv):
    out_path = Path(argv[0])
    source, device, seconds, wav = "loopback", None, 3600, None
    i = 1
    while i < len(argv):
        key = argv[i]
        if key == "--source" and i + 1 < len(argv):
            source = argv[i + 1]; i += 2
        elif key == "--device" and i + 1 < len(argv):
            device = int(argv[i + 1]); i += 2
        elif key == "--seconds" and i + 1 < len(argv):
            seconds = int(argv[i + 1]); i += 2
        elif key == "--file" and i + 1 < len(argv):
            wav = Path(argv[i + 1]); i += 2
        else:
            i += 1
    return out_path, source, device, seconds, wav


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: livecap_worker.py <output_json> [--source loopback|mic] "
              "[--device N] [--seconds N] [--file wav]", file=sys.stderr)
        sys.exit(1)
    out, src, dev, secs, wf = parse_args(sys.argv[1:])
    if src not in ("loopback", "mic"):
        print(f"Unknown source: {src}", file=sys.stderr)
        sys.exit(1)
    run(out, src, dev, secs, wf)
