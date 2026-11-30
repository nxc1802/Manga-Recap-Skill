# V7.2 Refactor Benchmark & Validation Report: Merge Panel Decision into VLM Authoring

## Summary

- **Objective:** Remove `gemini-decision-1` from the default `prepare` pipeline and unify panel classification (`active` / `context_only` / `skip`) and 4-sided display crop decisions into VLM authoring (`panel_plan.json` + `manga-recap repack`).
- **API Calls:** **100% reduction** in Gemini Decision API calls (from `123`–`188` calls per chapter to `0`, with `GEMINI_API_KEY` unset).
- **Stage 2 (`prepare`) Latency:** Pure local VCS segmentation + contact sheet generation completed in **6.93s** (202 raw pages, 118 panels) and **7.80s** (226 raw pages, 188 panels), eliminating all network round-trips and retry/rate-limit overhead.
- **Metadata-only `repack` Latency:** **1.69s** and **1.85s** respectively to apply VLM classification, 4-sided `display_crop`, and deterministic `tall_motion_hint` + regenerate filtered contact sheets.

## Sample Chapter Comparison

| Metric | `v71-accept-local` (Ch. 1) | `bac-si-hoi-quy-chi-muon-song-yen-binh` (Ch. 1) |
| --- | --- | --- |
| Raw pages | 202 | 226 |
| Segmented panels | 118 | 188 |
| Old Decision API cache entries | 123 | 188 |
| New Decision API calls | **0** | **0** |
| New `prepare` latency (s) | **6.934s** | **7.801s** |
| New `repack` latency (s) | **1.692s** | **1.854s** |
| Repack group counts | `active: 79, context_only: 15, skip: 24` | `active: 102, context_only: 36, skip: 50` |
| `validate --pacing` + `generate_visual_plan` | `ok` (`79` shots, `65` `slow_pan_down`) | `repack` + `prepare` `ok`; old `script.json` referenced `panel_054` from a prior 192-panel split |

## Key Observations

1. **Zero API Dependency:** `prepare` and `repack` run deterministically offline without `GEMINI_API_KEY`.
2. **Crop & Motion Parity:** In `v71-accept-local` Ch. 1, VLM-authored `crop_edges_pct` and `display_crop` compiled cleanly into `VisualPlan` with `79` shots (`65` `slow_pan_down`, `14` `static`).
3. **Fail-Closed Safety Preserved:** In `bac-si-hoi-quy-chi-muon-song-yen-binh` Ch. 1, `generate_visual_plan` correctly rejected `panel_054` (`short_sliver`) when an un-split 188-panel manifest was paired with a script authored for a 192-panel split.
