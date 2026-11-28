---
name: hybrid-photo-colab
description: >-
  Architectural standards and operational constraints for this project's hybrid
  local-UI + Google Drive + Google Colab photo-processing workflow. Use this
  skill when designing, editing, or troubleshooting local UI/file-monitoring
  code, rclone/Drive sync scripts, or Colab GPU processing notebooks/scripts.
---

# Hybrid Photo Processing Architecture (Local + Google Drive + Colab)

Follow these architectural rules whenever implementing features, sync pipelines,
or compute scripts in this repository.

## 1. Architecture Overview

This project splits responsibilities across three layers:

1. **Local Machine**: Interactive UI, file monitoring, staging, and batch sync.
2. **Google Drive (15 TB)**: Shared storage backbone for source photos, model
   weights, checkpoints, and final outputs.
3. **Google Colab**: On-demand cloud GPU compute for heavy photo/AI processing.

---

## 2. Local Side (UI, Monitoring & Batch Sync)

- **Responsibilities**:
  - Handle user-facing UI operations (e.g., `tkinter`, `Pillow` previews, job
    configuration) and local directory/file monitoring.
  - Do **not** run heavy GPU inference locally unless explicitly requested.
- **Syncing with Google Drive (15 TB)**:
  - Transfer photo batches between local storage and Google Drive using
    `rclone` or dedicated batch sync scripts.
  - Prefer resumable, idempotent sync operations (e.g., checksum/size checks,
    manifest tracking) to avoid re-transferring already synced files.
- **Daily Transfer Quota Guardrail (~750 GB/day)**:
  - Respect Google Drive's daily download/transfer cap of approximately
    **750 GB per day** (note: daily upload limits are also ~750 GB).
  - Design batch transfers with configurable caps/throttling (such as `rclone`
    `--max-transfer`, `--bwlimit`, or job chunking) and clear resume state so
    large libraries can span multiple days safely without hitting rate bans.

---

## 3. Cloud Side (Google Colab Compute)

- **Drive Mounting (Zero API Quota Consumption)**:
  - Access Drive files directly by mounting Google Drive in Colab
    (`google.colab.drive.mount('/content/drive')`) rather than downloading via
    the Drive REST API, so Colab file access does **not** consume Google Drive
    API quota.
- **Dynamic GPU/VRAM & ~12–13 GB System RAM**:
  - GPU model and VRAM are **dynamically allocated** per Colab session. Detect
    available GPU/VRAM at runtime and adapt batch size / precision dynamically
    instead of hardcoding a single GPU profile.
  - System RAM is typically limited to **~12–13 GB**. Process large photo sets
    in bounded batches/streams, close image handles promptly, and release memory
    explicitly (`del`, `gc.collect()`, `torch.cuda.empty_cache()` when using
    PyTorch) to prevent OOM runtime crashes.
- **Ephemeral Runtime & Persistence**:
  - Colab runtime restarts or disconnects **wipe all local temporary files**
    (e.g., `/content`).
  - Always persist **model weights**, **job progress/checkpoints**, and
    **processed outputs** to Google Drive—or provide an idempotent startup
    script that automatically restores weights and resumes from the latest
    checkpoint on Drive.
  - Keep short-lived scratch files on local Colab disk (`/content/tmp`) for I/O
    speed, then flush completed outputs and checkpoint metadata to Drive in
    batches.

---

## 4. Billing & Resource Cost Awareness

- **Separate Billing**: **Google AI Pro** and **Google Colab compute** are
  **billed separately**. Never assume a Google AI Pro subscription covers Colab
  compute units.
- **Cost-Efficient Execution**:
  - Design Colab jobs to be resumable and checkpointed so partial progress is
    never lost on idle timeouts or preemption.
  - Release/unassign GPU runtimes once batch processing completes, and avoid
    using GPU runtimes for pure file organization or lightweight metadata tasks.

---

## 5. Implementation Checklist

Before finalizing changes to sync scripts, UI workflows, or Colab notebooks:

- [ ] Local sync scripts support resumable batching and respect the ~750 GB/day
      download/transfer guardrail.
- [ ] Colab code mounts Google Drive directly instead of consuming Drive API
      quota for bulk media I/O.
- [ ] Colab code adapts to dynamic GPU/VRAM and stays safely within ~12–13 GB
      system RAM.
- [ ] Model weights, checkpoints, and final outputs survive Colab runtime
      restarts (persisted on Drive or auto-restored by script).
- [ ] Large media files, model weights, and local credentials remain excluded
      from Git via `.gitignore`.
