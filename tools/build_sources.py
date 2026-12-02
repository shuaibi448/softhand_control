"""Record exactly which existing files and public assets were copied."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = ROOT.parents[1]


def main():
    copied = []
    manifest = ROOT / "SOURCES.json"
    previous_manifest = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {}
    recorded = {item["destination"]: item for item in previous_manifest.get("copied_files", [])}
    pairs = [("Projects/Project10_软体手控制/5.13.py", "vendor/project10/control_core.py"),
             ("Projects/Project10_软体手控制/config/servo_grip_config.json", "vendor/project10/config/servo_grip_config.json"),
             ("Projects/Project10_软体手控制/docs/TECHNICAL.md", "vendor/project10/TECHNICAL.md"),
             ("Projects/yolov8_/soft_arm_vision/vision_common.py", "vendor/vision_common_reference.py")]
    pairs.extend((f"Projects/Project10_软体手控制/scservo_sdk/{p.name}", f"vendor/project10/scservo_sdk/{p.name}")
                 for p in sorted((ROOT / "vendor/project10/scservo_sdk").glob("*.py")))
    for source, destination in pairs:
        content = (ROOT / destination).read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        source_digest = hashlib.sha256((WORKSPACE / source).read_bytes()).hexdigest()
        entry = dict(source=source, destination=destination, sha256=digest)
        previous = recorded.get(destination, {})
        if previous.get("local_modifications"):
            if source_digest != previous.get("source_sha256"):
                raise ValueError(f"本地补丁的原始来源已变更，需人工核对：{source}")
            entry.update(source_sha256=source_digest, local_modifications=previous["local_modifications"])
        elif source_digest != digest:
            raise ValueError(f"源文件与副本不一致且未登记本地改动：{source}")
        copied.append(entry)
    assets = []
    for name, url in (("models/gesture_recognizer.task", "https://storage.googleapis.com/mediapipe-models/gesture_recognizer/gesture_recognizer/float16/1/gesture_recognizer.task"),
                      ("tests/fixtures/thumb_up.jpg", "https://storage.googleapis.com/mediapipe-assets/thumb_up.jpg")):
        path = ROOT / name
        assets.append(dict(path=name, url=url, size=path.stat().st_size, sha256=hashlib.sha256(path.read_bytes()).hexdigest()))
    downloads_dir = ROOT / "downloads"
    if downloads_dir.exists():
        wheels = [dict(file=p.name, size=p.stat().st_size, sha256=hashlib.sha256(p.read_bytes()).hexdigest())
                  for p in sorted(downloads_dir.glob("*.whl"))]
    else:
        # downloads/ 已删除（2026-10-26）：无法重算哈希，沿用上次登记的 wheel 清单
        wheels = previous_manifest.get("wheels", [])
    result = dict(recorded_date="2026-10-23", copied_files=copied, assets=assets, wheels=wheels,
                  references=["https://developers.google.com/edge/mediapipe/solutions/vision/gesture_recognizer/python",
                              "https://github.com/google-ai-edge/mediapipe-samples/blob/main/examples/gesture_recognizer/raspberry_pi/recognize.py",
                              "https://github.com/ftservo/FTServo_Arduino/blob/main/README.md"])
    (ROOT / "SOURCES.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    patched = sum(bool(item.get("local_modifications")) for item in copied)
    print(f"Source hashes verified: {len(copied) - patched} unchanged copies, {patched} local patches, {len(assets)} assets, {len(wheels)} wheels")


if __name__ == "__main__":
    main()
