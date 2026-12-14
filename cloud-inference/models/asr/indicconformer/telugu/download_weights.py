"""Reproducible, resumable downloader for AI4Bharat IndicConformer Telugu (.nemo) weights."""

import hashlib
import os
import sys
from pathlib import Path

from huggingface_hub import hf_hub_download
from huggingface_hub.utils import GatedRepoError, HfHubHTTPError

REPO_ID = os.getenv("ASR_TE_MODEL_ID", "ai4bharat/indicconformer_stt_te_hybrid_rnnt_large")
FILENAME = os.getenv("ASR_TE_MODEL_FILENAME", "indicconformer_stt_te_hybrid_rnnt_large.nemo")
EXPECTED_SHA256 = os.getenv("ASR_TE_MODEL_SHA256", "").strip().lower()
DEFAULT_WEIGHTS_DIR = Path(__file__).resolve().parent / "weights"


def compute_sha256(file_path: Path) -> str:
    h = hashlib.sha256()
    with file_path.open("rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def download_weights(weights_dir: Path = DEFAULT_WEIGHTS_DIR) -> Path:
    weights_dir.mkdir(parents=True, exist_ok=True)
    target_path = weights_dir / FILENAME
    token = os.getenv("HF_TOKEN") or os.getenv("HUGGING_FACE_HUB_TOKEN")

    if target_path.exists() and target_path.stat().st_size > 0:
        if EXPECTED_SHA256:
            actual = compute_sha256(target_path)
            if actual == EXPECTED_SHA256:
                print(f"[OK] Verified existing checkpoint: {target_path} (sha256={actual})")
                return target_path
            print(f"[WARN] Checksum mismatch for {target_path}: expected {EXPECTED_SHA256}, got {actual}. Re-downloading...")
            target_path.unlink()
        else:
            print(f"[OK] Existing checkpoint found: {target_path} ({target_path.stat().st_size} bytes)")
            return target_path

    print(f"[INFO] Downloading {REPO_ID}/{FILENAME} into {weights_dir}...")
    try:
        downloaded = hf_hub_download(
            repo_id=REPO_ID,
            filename=FILENAME,
            local_dir=str(weights_dir),
            token=token,
        )
    except GatedRepoError as exc:
        print(
            f"[ERROR] {REPO_ID} is a gated Hugging Face repository. "
            "Accept the license at https://huggingface.co/ai4bharat/indicconformer_stt_te_hybrid_rnnt_large "
            "and set HF_TOKEN before running this script.",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc
    except HfHubHTTPError as exc:
        print(f"[ERROR] Failed to download {REPO_ID}/{FILENAME}: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    downloaded_path = Path(downloaded)
    if not downloaded_path.exists() or downloaded_path.stat().st_size == 0:
        print(f"[ERROR] Downloaded file is missing or empty: {downloaded_path}", file=sys.stderr)
        raise SystemExit(1)

    actual_sha256 = compute_sha256(downloaded_path)
    if EXPECTED_SHA256 and actual_sha256 != EXPECTED_SHA256:
        print(
            f"[ERROR] SHA256 verification failed for {downloaded_path}: "
            f"expected {EXPECTED_SHA256}, got {actual_sha256}",
            file=sys.stderr,
        )
        raise SystemExit(1)

    print(
        f"[OK] Downloaded {downloaded_path} "
        f"({downloaded_path.stat().st_size} bytes, sha256={actual_sha256})"
    )
    return downloaded_path


if __name__ == "__main__":
    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_WEIGHTS_DIR
    download_weights(out_dir)
