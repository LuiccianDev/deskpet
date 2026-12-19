# Creating New Pet Packs & Using the Spritesheet Converter

`deskpet` discovers pets automatically from `pets/<id>/pet.json` without editing Python code.

## Directory Layout

```text
pets/
  my-pet/
    pet.json
    spritesheet.webp
```

## Manifest Schema (`pet.json`)

```json
{
  "id": "my-pet",
  "displayName": "My Pet",
  "description": "Short description of your companion.",
  "spriteVersionNumber": 2,
  "spritesheetPath": "spritesheet.webp",
  "author": "Your Name"
}
```

| Field | Required | Notes |
| :--- | :--- | :--- |
| `id` | Yes | Unique identifier matching `^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$` across `pets/`. |
| `displayName` | Yes | Shown in `deskpet list`, the sidecar selector, and the right-click **Character** menu. |
| `description` | No | Optional short summary. |
| `spriteVersionNumber` | Yes | Must be `2`. |
| `spritesheetPath` | Yes | Relative path inside `pets/<id>/` (parent traversal and symlinks/junctions are rejected). |
| `author` | No | Optional creator credit. |
| `variants` | No | Optional map of `PetState` names to alternative strip definitions (`id`, `path`, `frames`, `triggers`). Unique variant IDs per state, `frames` `1..8`, and non-empty trigger strings. |

Pack manifests must be UTF-8 JSON objects no larger than `64 KiB`, must not contain control characters in string fields, and cannot use symlinks or junctions anywhere in the pack directory, manifest, or referenced assets. Each pack's `spritesheet.webp` must be `WEBP` no larger than `16 MiB` and `16,000,000` pixels.

### Animation Variants (`variants`)

Packs may include alternative horizontal strips (`(frames * 192) x 208` RGBA WebP) under `pets/<id>/variants/` so hooks, tool calls, or repeated interactions alternate between `v1` (the main `spritesheet.webp` row) and `v2`/`v3`:

```json
"variants": {
  "coding": [
    {
      "id": "v2",
      "path": "variants/coding_v2.webp",
      "frames": 6,
      "triggers": ["PreToolUse:run_command", "PreToolUse:bash"]
    }
  ]
}
```

## Spritesheet Atlas Contract (`1536x2288` RGBA WebP)

Each cell is `192x208` pixels in an `8` column by `11` row atlas:

| Row | State | Frames | Usage |
| ---: | :--- | ---: | :--- |
| 0 | `idle` | 6 | Standing / blinking |
| 1 | `running_right` | 8 | Walking right along screen edge |
| 2 | `running_left` | 8 | Walking left along screen edge |
| 3 | `waving` | 4 | Click reaction and `SessionStart` |
| 4 | `jumping` | 5 | Happy click reaction |
| 5 | `failed` | 8 | Fast-drag startle and tool error (`ERR!`) |
| 6 | `waiting` | 6 | Resting and `PreInvocation` |
| 7 | `coding` | 6 | Double-click focus mode and `PreToolUse` |
| 8 | `review` | 6 | Turn completion (`LGTM!`) |

Rows `9` and `10` are reserved for optional `16`-direction pointer-look cells.

## Using the Spritesheet Converter (`deskpet convert`)

Install the optional image tools (`Pillow` and `NumPy`):

```powershell
uv pip install --python .venv\Scripts\python.exe -e ".[tools]"
```

Run `deskpet convert` on any `8x11` image sheet (`.jpg`, `.png`, `.webp`). Source images must be `JPEG`, `PNG`, or `WEBP`, no larger than `50 MiB` and `40,000,000` pixels, and cannot be symlinks. Output directories and export files reject symlinks/junctions and are written atomically.

```powershell
.venv\Scripts\deskpet.exe convert path\to\sheet.png -o pets\my-pet --bg auto --tolerance 28
```

### How `deskpet convert` Works

1. **Grid slicing without rounding drift:** Computes cell bounds with `round(col * width / 8)` and `round(row * height / 11)` so non-multiple image sizes stay aligned.
2. **Outer flood-fill background removal:** Flood-fills from the outer perimeter of each cell using `--bg` (`auto`, `black`, `white`, `none`) and `--tolerance` (default `28`), preserving dark pupils, shoes, and outlines inside the character.
3. **1px JPEG halo defringing:** Softens alpha on opaque edge pixels adjacent to removed background pixels to reduce dark/white compression fringes.
4. **Outputs produced:** Writes `spritesheet.webp` (`1536x2288` lossless RGBA) plus 9 animated WebP previews (`idle.webp`, `walk_right.webp`, `walk_left.webp`, `waving.webp`, `jumping.webp`, `failed.webp`, `waiting.webp`, `running.webp`, `review.webp`). Pass `--no-upscale` to keep native cell sizes in the 9 animated WebP previews when converting small sources.

### CLI Options

| Flag | Default | Description |
| :--- | :--- | :--- |
| `-o`, `--out-dir` | `converted_webp` | Output directory for `spritesheet.webp` and animated WebPs. |
| `--bg` | `auto` | Background removal color (`auto` samples pixel `(0, 0)`, or `black`, `white`, `none`). |
| `--tolerance` | `28` | Maximum per-channel RGB distance considered background. |
| `--no-upscale` | `false` | Keeps native cell resolution on individual animated WebP exports instead of upscaling to `192x208`. |
| `--webp-method` | `0` | WebP compression effort (`0` fastest … `6` smallest); values outside `0..6` are rejected. |

## Validating and Launching

After placing `pet.json` and `spritesheet.webp` inside `pets/my-pet/`:

```powershell
.venv\Scripts\deskpet.exe validate
.venv\Scripts\deskpet.exe --pet my-pet
```

For generating crisp source frames with AI tools like Google Flow, see [AI Spritesheet Generation Prompts](spritesheet-prompts.md).
