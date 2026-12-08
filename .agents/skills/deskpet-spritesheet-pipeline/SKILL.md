---
name: deskpet-spritesheet-pipeline
description: >-
  Use when generating AI character sheets or converting raw images into
  deskpet v2 spritesheets (1536x2288 RGBA WebP) under pets/<id>/. Covers
  reference+row generation layout, perimeter BFS background removal, and
  grid slicing without rounding drift.
---

# Deskpet Spritesheet Pipeline

## 1. AI Image Generation Strategy

- Never generate all 88 frames (`8 cols x 11 rows`) in a single image; cells shrink to ~85x93 px and lose facial/hand detail.
- Generate a `3:4` base character reference on solid `#FFFFFF` first, then generate `16:9` multi-row sheets (`3x2` or `4x2` per row) in lossless PNG so each cell keeps `>= 192x208` detail.

## 2. Background Removal & Slicing Rules

- **Never use global dark/light pixel thresholding** (e.g., `r < 18 & g < 18 & b < 18`), which erases dark outlines, hair, and eyes inside the character.
- Use perimeter-seeded BFS flood-fill + 1 px edge defringing against the detected background color.
- Slice non-multiple grid dimensions with `round(col * w / cols)` / `round(row * h / rows)` to prevent cumulative rounding drift across columns and rows.

## 3. Verification

Run after assembling `pets/<id>/pet.json` (`spriteVersionNumber: 2`) and `spritesheet.webp`:

```powershell
.venv\Scripts\deskpet.exe validate
.venv\Scripts\pytest.exe -v
```
