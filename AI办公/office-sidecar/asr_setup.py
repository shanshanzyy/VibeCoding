# 一次性准备脚本：下载 FunASR 中文转写所需模型（Paraformer + VAD + 标点 + 声纹）
# 运行: python asr_setup.py  （用系统 python，funasr/torch 已装）
from funasr import AutoModel

MODELS = [
    ("paraformer-zh", "iic/speech_paraformer-large_asr_nat-zh-cn-16k-common-vocab8404-pytorch"),
    ("fsmn-vad", "iic/speech_fsmn_vad_zh-cn-16k-common-pytorch"),
    ("ct-punc", "iic/punc_ct-transformer_zh-cn-common-vocab272727-pytorch"),
    ("cam++", "iic/speech_campplus_speaker-diarization_common"),
]

for name, mid in MODELS:
    print(f"[asr_setup] downloading {name} ({mid}) ...", flush=True)
    AutoModel(model=mid, disable_update=True)
    print(f"[asr_setup] {name} OK", flush=True)

print("[asr_setup] ALL MODELS READY", flush=True)
