# Hanegraaff-Wouter-J-Esotericism-and-the-academy-_-rejected-knowledge-in-western--44df361d — conversion report

## Classification
- Route: text
- Language: en
- Pages: 480
- Force OCR: False
- Oversample: -

| metric | value |
| --- | --- |
| density_median | 2886.5 |
| raster_cov | 0.0 |
| column_score | 0.08333333333333333 |
| low_yield | False |

## Attempts
1. text force_ocr=False oversample=- 472.7s chars/page=2950.5 -> ok
   Warnings: to convert document batch...
   Warnings: INFO docling.document_converter: Initializing pipeline for StandardPdfPipeline with options hash d434e68d08269f3006709a1f412cf2e7
   Warnings: INFO docling.models.inference_engines.object_detection.transformers_engine: Initializing Transformers object-detection engine
   Warnings: INFO docling.models.inference_engines.common.hf_vision_base: Downloading object-detection model from HuggingFace: docling-project/docling-layout-heron@main
   Warnings: INFO docling.models.utils.hf_model_download: Fetching model docling-project/docling-layout-heron (revision: main)...
   Warnings: INFO httpx2: HTTP Request: GET https://huggingface.co/api/models/docling-project/docling-layout-heron/revision/main "HTTP/1.1 200 OK"
   Warnings: INFO docling.models.utils.hf_model_download: Model docling-project/docling-layout-heron already cached at /models/hf/hub/models--docling-project--docling-layout-heron/snapshots/8f39ad3c0b4c58e9c2d2c84a38465abf757272d8
   Warnings: INFO docling.utils.accelerator_utils: Accelerator device: 'cpu'
   Warnings: Loading weights:   0%|          | 0/770 [00:00<?, ?it/s]
   Warnings: Loading weights:  58%|█████▊    | 445/770 [00:00<00:00, 4444.71it/s]
   Warnings: Loading weights: 100%|██████████| 770/770 [00:00<00:00, 4005.70it/s]
   Warnings: INFO docling.models.inference_engines.object_detection.transformers_engine: Transformers engine ready (device=cpu, dtype=torch.float32)
   Warnings: INFO docling.models.factories.base_factory: Loading plugin 'docling_defaults'
   Warnings: INFO docling.models.factories: Registered table structure engines: ['docling_tableformer', 'docling_tableformer_v2', 'granite_vision_table']
   Warnings: INFO docling.pipeline.base_pipeline: Processing document Hanegraaff, Wouter J-Esotericism and the academy _ rejected knowledge in western culture-Cambridge University Press (2012).pdf
   Warnings: INFO docling.document_converter: Finished converting document Hanegraaff, Wouter J-Esotericism and the academy _ rejected knowledge in western culture-Cambridge University Press (2012).pdf in 450.49 sec.
   Warnings: WARNING __main__: exported HTML has no data-page attributes: heading staging will no-op

## Gate
Gate: 0 errors / 0 warnings

## Outcome
Published: /library/Hanegraaff-Wouter-J-Esotericism-and-the-academy-_-rejected-knowledge-in-western--44df361d.epub
