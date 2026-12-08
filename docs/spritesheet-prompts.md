# AI Spritesheet Generation Prompts

Generating all `88` frames (`8x11`) in a single image usually shrinks each character to ~`85x93` pixels and introduces JPEG compression artifacts. To get crisp `192x208` detail per frame, generate **one base reference image** and then **one animation grid (`16:9`) per action** using tools with subject/character reference support such as Google Flow.

## Workflow Summary

1. **Generate the base character (`3:4` or `1:1`)** on a pure solid `#FFFFFF` white background (avoid black backgrounds if the character has dark hair, outlines, or shoes).
2. **Download as lossless PNG** (or highest available resolution / upscale) — never use low-res `.jpg` screenshots.
3. **Attach the base character as reference** and generate one `16:9` grid (`3x2` or `4x2`) per animation row.
4. **Assemble into `1536x2288`** by stripping the outer `#FFFFFF` background with flood-fill and aligning frames by their feet (`bottom-center`), or convert an `8x11` sheet directly with `deskpet convert`.

## Step 1: Base Character Prompt (`3:4` or `1:1`)

```text
Full-body 2D anime chibi girl tech companion standing in a cute front-facing idle pose, pastel lavender-blue hair with star hairpins, cozy oversized hoodie, pleated skirt, thigh-high socks, sneakers. Crisp cel-shaded anime lineart, vibrant clean colors, centered on a pure flat solid #FFFFFF white background, no floor shadows, no text, no gradients.
```

## Step 2: Per-Animation Prompts (`16:9`, with Base Character Reference)

### 1. Idle (6 frames, `3x2` grid)

```text
Using the exact same chibi character design from the reference image, create a clean 3 columns by 2 rows grid of 6 animation frames on a pure flat solid #FFFFFF white background. Subtle idle breathing and blinking cycle, frames evenly spaced, never touching or overlapping, no floor shadows, crisp cel-shaded outlines.
```

### 2. Running Right (8 frames, `4x2` grid)

Mirror this row horizontally to produce `running_left`:

```text
Using the exact same chibi character design from the reference image, create a clean 4 columns by 2 rows grid of 8 animation frames on a pure flat solid #FFFFFF white background. Side-view running toward the right animation cycle, hair and clothes flowing naturally, frames evenly spaced, never touching or overlapping, no floor shadows, crisp cel-shaded outlines.
```

### 3. Waving / `Hi!` (4 frames, `2x2` grid)

```text
Using the exact same chibi character design from the reference image, create a clean 2 columns by 2 rows grid of 4 animation frames on a pure flat solid #FFFFFF white background. Cheerful waving pose with one hand raised, bright smile, and a small white speech bubble saying "Hi!" next to her head. Frames evenly spaced, no floor shadows, crisp cel-shaded outlines.
```

### 4. Happy Jumping (6 frames, `3x2` grid)

```text
Using the exact same chibi character design from the reference image, create a clean 3 columns by 2 rows grid of 6 animation frames on a pure flat solid #FFFFFF white background. Happy jumping animation cycle with a small pink heart icon beside her, frames evenly spaced, no floor shadows, crisp cel-shaded outlines.
```

### 5. Panicked / `ERR!` (8 frames, `4x2` grid)

```text
Using the exact same chibi character design from the reference image, create a clean 4 columns by 2 rows grid of 8 animation frames on a pure flat solid #FFFFFF white background. Panicked shocked expression with wide eyes, hands on cheeks, tiny sweat drop, and a small speech bubble saying "ERR!" next to her head. Frames evenly spaced, no floor shadows, crisp cel-shaded outlines.
```

### 6. Sleeping / `Zzz` (6 frames, `3x2` grid)

```text
Using the exact same chibi character design from the reference image, create a clean 3 columns by 2 rows grid of 6 animation frames on a pure flat solid #FFFFFF white background. Sleepy dozing pose with closed eyes and a small "Zzz" bubble next to her head. Frames evenly spaced, no floor shadows, crisp cel-shaded outlines.
```

### 7. Coding on Laptop (6 frames, `3x2` grid)

```text
Using the exact same chibi character design from the reference image, create a clean 3 columns by 2 rows grid of 6 animation frames on a pure flat solid #FFFFFF white background. Focused expression typing rapidly on a small glowing laptop. Frames evenly spaced, no floor shadows, crisp cel-shaded outlines.
```

### 8. Review / `LGTM` (6 frames, `3x2` grid)

```text
Using the exact same chibi character design from the reference image, create a clean 3 columns by 2 rows grid of 6 animation frames on a pure flat solid #FFFFFF white background. Happy thumbs-up pose with a small mint-green speech bubble saying "LGTM" next to her head. Frames evenly spaced, no floor shadows, crisp cel-shaded outlines.
```

## Optional Single-Sheet Prompt (`2:3`, High-Res PNG Only)

Only use this when your generator exports at least `1536x2288` PNG without downscaling:

```text
Create a high-resolution 2D anime chibi character sprite sheet arranged in an exact 8 columns by 11 rows grid on a pure flat solid #FFFFFF white background (no floor shadows, no gradients, no grid lines). Crisp cel-shaded art style with clean dark outlines, consistent character proportions and outfit in every frame, generous spacing so frames never touch or overlap:
- Row 1 (6 frames): Idle standing, blinking.
- Row 2 (8 frames): Running right cycle.
- Row 3 (8 frames): Running left cycle.
- Row 4 (4 frames): Waving with a small "Hi!" bubble.
- Row 5 (5 frames): Happy jumping with a small heart.
- Row 6 (8 frames): Panicked with hands on head and an "ERR!" bubble.
- Row 7 (6 frames): Sleepy resting pose with a "Zzz" bubble.
- Row 8 (6 frames): Focused typing on a small laptop.
- Row 9 (6 frames): Thumbs-up with an "LGTM" bubble.
- Rows 10-11 (8 frames each): Sitting / looking poses.
Output as high-resolution PNG (2:3 vertical ratio, minimum 2048px tall).
```
