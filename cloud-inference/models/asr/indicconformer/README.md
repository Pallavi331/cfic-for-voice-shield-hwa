# IndicConformer Telugu & Hindi ASR Services

## Official Model Sources

- **Telugu (`model-asr-te`, port `8312`)**:
  - Repository: [`ai4bharat/indicconformer_stt_te_hybrid_rnnt_large`](https://huggingface.co/ai4bharat/indicconformer_stt_te_hybrid_rnnt_large)
  - Checkpoint: `indicconformer_stt_te_hybrid_rnnt_large.nemo`
  - Architecture: Conformer-Large Hybrid CTC-RNNT (16 kHz mono WAV)
  - License: MIT (gated on Hugging Face — accept terms on the model page before downloading)
- **Hindi (`model-asr-hi`, port `8313`)**:
  - Repository: [`ai4bharat/indicconformer_stt_hi_hybrid_rnnt_large`](https://huggingface.co/ai4bharat/indicconformer_stt_hi_hybrid_rnnt_large)
  - Checkpoint: `indicconformer_stt_hi_hybrid_rnnt_large.nemo`
  - Architecture: Conformer-Large Hybrid CTC-RNNT (16 kHz mono WAV)
  - License: MIT (gated on Hugging Face — accept terms on the model page before downloading)

## Downloading Weights

1. Accept the model license on Hugging Face for both repositories above.
2. Export your Hugging Face token:
   ```bash
   export HF_TOKEN=hf_...
   ```
3. Run the reproducible download scripts:
   ```bash
   python cloud-inference/models/asr/indicconformer/telugu/download_weights.py
   python cloud-inference/models/asr/indicconformer/hindi/download_weights.py
   ```

Expected weight paths:
- `cloud-inference/models/asr/indicconformer/telugu/weights/indicconformer_stt_te_hybrid_rnnt_large.nemo`
- `cloud-inference/models/asr/indicconformer/hindi/weights/indicconformer_stt_hi_hybrid_rnnt_large.nemo`

## Docker Deployment

Mock mode is **disabled by default** (`ASR_TE_USE_MOCK=false`, `ASR_HI_USE_MOCK=false`).

```bash
docker compose build model-asr-te model-asr-hi
docker compose up -d model-asr-te model-asr-hi
```

## Health & Inference Verification

- Health endpoints return HTTP `200` with `"ready": true` only after the `.nemo` checkpoint is loaded, and HTTP `503` while loading or if weights are missing/invalid:
  - `GET http://localhost:8312/health`
  - `GET http://localhost:8313/health`
- Inference:
  - `POST http://localhost:8312/transcribe` (multipart `file`)
  - `POST http://localhost:8313/transcribe` (multipart `file`)
