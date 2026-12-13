# AI Spritesheet Generation Prompts

Generating all `88` frames (`8x11`) in a single image shrinks each character to ~`85x93` pixels and introduces compression artifacts. For crisp `192x208` detail per frame, generate **one base character reference** and then **one horizontal animation strip per state** using Google Flow (`Nano Banana 2.1`) with subject/Identity Lock reference support.

## Google Flow (`Nano Banana 2.1`) Chroma-Green Workflow

Use **`4:1`** aspect ratio for `4`, `5`, and `6`-frame strips, and reserve **`8:1`** strictly for `8`-frame strips. When `8:1` packs `10`–`12` smaller figures, switch to **`16:9`** and replace *"ONE single open horizontal row"* with *"TWO open horizontal rows (4 poses on top, 4 poses on bottom)"*.

| # | File | State | Exact Frames | Aspect Ratio |
| ---: | :--- | :--- | ---: | :--- |
| 1 | `01_idle.png` | `idle` | 6 | `4:1` |
| 2 | `02_walk_right.png` | `running_right` (mirrored to `running_left`) | 8 | `8:1` (or `16:9` 2x4) |
| 3 | `03_waving.png` | `waving` | 4 | `4:1` |
| 4 | `04_jumping.png` | `jumping` | 5 | `4:1` |
| 5 | `05_failed.png` | `failed` | 8 | `8:1` (or `16:9` 2x4) |
| 6 | `06_waiting.png` | `waiting` | 6 | `4:1` |
| 7 | `07_coding.png` | `coding` | 6 | `4:1` |
| 8 | `08_review.png` | `review` | 6 | `4:1` |

Attach the `1:1` or `3:4` base character reference image in Google Flow and paste the corresponding prompt below. Then run `deskpet.spritesheet.assemble_v2_pack()` to segment frames by vertical projection, strip `#00FF00` chroma background + green edge spill (`despill_green()`), align feet bottom-center into `192x208` cells, and emit `spritesheet.webp` plus any `v2`/`v3` files under `variants/`.

## Step 1: Base Character Reference (`1:1` or `3:4`)

```text
Full-body 2D anime chibi girl tech companion standing in a cute front-facing idle pose, crisp cel-shaded anime lineart, vibrant clean colors, centered on a pure flat solid #FFFFFF white background, no floor shadows, no text, no gradients.
```

## Step 2: Google Flow (`Nano Banana 2.1`) Strip Prompts (`#00FF00`)

### 1. `01_idle.png` — Aspect: `4:1` (6 frames)

```text
Using the attached character image as a strict visual reference (Identity Lock), generate a 4:1 panoramic horizontal animation sequence with EXACTLY 6 large full-body poses arranged in ONE single open horizontal row from left to right. DO NOT generate more than 6 poses. Smooth chibi anime illustration style with clean lineart and soft cel-shading (NOT pixel art). Keep the exact same face, eyes, hair, outfit, scale, and aligned feet baseline across all 6 poses.
Action: Expressive standing IDLE breathing and blinking loop facing forward — (1) neutral bright smile, eyes open; (2) gentle inhale, shoulders lift slightly and head tilts softly right; (3) eyes half-closed, hair and skirt sway noticeably; (4) eyes softly closed blink, gentle breathing peak; (5) eyes opening back up, head returning upright; (6) relaxed neutral pose matching pose 1 for a seamless loop.
STRICT CLEANLINESS: 100% flat solid chroma green background (#00FF00). Open layout with clean empty space between poses so hair and clothes never touch or clip. NO comic panels, NO boxes, NO borders, NO dividing grid lines, NO floor shadows, NO speech bubbles, NO text, NO floating icons.
```

### 2. `02_walk_right.png` — Aspect: `8:1` (8 frames)

```text
Using the attached character image as a strict visual reference (Identity Lock), generate an 8:1 wide horizontal animation sequence with EXACTLY 8 large full-body poses arranged in ONE single open horizontal row from left to right. DO NOT generate more than 8 poses. Smooth chibi anime illustration style with clean lineart and soft cel-shading (NOT pixel art). Keep the exact same face, hair, outfit, scale, and aligned ground baseline across all 8 poses.
Action: Smooth RUN/WALK cycle in side-profile facing RIGHT — classic 8-frame running loop: (1) right leg forward contact, (2) down squash, (3) passing pose, (4) push-off upward, (5) left leg forward contact, (6) down squash, (7) passing pose, (8) push-off returning smoothly to pose 1. Hair and skirt flow dynamically behind her without touching adjacent poses.
STRICT CLEANLINESS: 100% flat solid chroma green background (#00FF00). Open layout with clean empty space between poses. NO comic panels, NO boxes, NO borders, NO dividing grid lines, NO floor shadows, NO speech bubbles, NO text.
```

### 3. `03_waving.png` — Aspect: `4:1` (4 frames)

```text
Using the attached character image as a strict visual reference (Identity Lock), generate a 4:1 panoramic horizontal animation sequence with EXACTLY 4 large full-body poses arranged in ONE single open horizontal row from left to right. DO NOT generate more than 4 poses. Smooth chibi anime illustration style with clean lineart and soft cel-shading (NOT pixel art). Keep the exact same face, hair, outfit, scale, and aligned feet baseline across all 4 poses.
Action: Cheerful WAVING greeting facing forward — (1) raising right hand high with a bright smile; (2) hand tilted clearly to the right with joyful open smile; (3) hand tilted clearly to the left with playful head tilt; (4) hand tilted right again looping smoothly back to pose 1.
STRICT CLEANLINESS: 100% flat solid chroma green background (#00FF00). Open layout with clean empty space between poses. NO comic panels, NO boxes, NO borders, NO dividing grid lines, NO floor shadows, NO speech bubbles, NO "Hi!" text, NO floating icons.
```

### 4. `04_jumping.png` — Aspect: `4:1` (5 frames)

```text
Using the attached character image as a strict visual reference (Identity Lock), generate a 4:1 panoramic horizontal animation sequence with EXACTLY 5 large full-body poses arranged in ONE single open horizontal row from left to right. DO NOT generate more than 5 poses. Smooth chibi anime illustration style with clean lineart and soft cel-shading (NOT pixel art). Keep the exact same face, hair, outfit, and character scale across all 5 poses.
Action: Joyful JUMPING celebration facing forward — (1) clear anticipation crouch with knees bent and excited smile; (2) launching upward, arms rising, feet leaving ground; (3) peak of jump high in mid-air, both arms raised happily, sparkling eyes, hair floating up; (4) descending down with hair trailing upward; (5) soft landing crouch returning smoothly toward standing pose.
STRICT CLEANLINESS: 100% flat solid chroma green background (#00FF00). Open layout with generous empty space above, below, and between poses so nothing clips. NO comic panels, NO boxes, NO borders, NO dividing grid lines, NO floor shadows, NO speech bubbles, NO text.
```

### 5. `05_failed.png` — Aspect: `8:1` (8 frames)

```text
Using the attached character image as a strict visual reference (Identity Lock), generate an 8:1 wide horizontal animation sequence with EXACTLY 8 large full-body poses arranged in ONE single open horizontal row from left to right. DO NOT generate more than 8 poses. Smooth chibi anime illustration style with clean lineart and soft cel-shading (NOT pixel art). Keep the exact same face, hair, outfit, scale, and aligned feet baseline across all 8 poses.
Action: Expressive startled / panicked SCARED reaction facing forward — smooth 8-frame flinching and trembling loop with wide shocked eyes, hands raised near cheeks or chest, clear side-to-side shivering shoulders and slight knee shake, looping cleanly from pose 8 back to pose 1.
STRICT CLEANLINESS: 100% flat solid chroma green background (#00FF00). Open layout with clean empty space between poses. NO comic panels, NO boxes, NO borders, NO dividing grid lines, NO floor shadows, NO speech bubbles, NO "ERR!" text, NO warning icons.
```

### 6. `06_waiting.png` — Aspect: `4:1` (6 frames)

```text
Using the attached character image as a strict visual reference (Identity Lock), generate a 4:1 panoramic horizontal animation sequence with EXACTLY 6 large full-body poses arranged in ONE single open horizontal row from left to right. DO NOT generate more than 6 poses. Smooth chibi anime illustration style with clean lineart and soft cel-shading (NOT pixel art). Keep the exact same face, hair, outfit, scale, and aligned feet baseline across all 6 poses.
Action: Peaceful sleepy RESTING loop facing forward — standing relaxed with softly closed eyes, head clearly nodding downward slowly across poses 1 to 3 with relaxed drooping shoulders, then gently bobbing back up with a cozy drowsy expression across poses 4 to 6 for a seamless loop.
STRICT CLEANLINESS: 100% flat solid chroma green background (#00FF00). Open layout with clean empty space between poses. NO comic panels, NO boxes, NO borders, NO dividing grid lines, NO floor shadows, NO speech bubbles, NO "Zzz" text, NO floating symbols.
```

### 7. `07_coding.png` — Aspect: `4:1` (6 frames)

```text
Using the attached character image as a strict visual reference (Identity Lock), generate a 4:1 panoramic horizontal animation sequence with EXACTLY 6 large full-body poses arranged in ONE single open horizontal row from left to right. DO NOT generate more than 6 poses. Smooth chibi anime illustration style with clean lineart and soft cel-shading (NOT pixel art). Keep the exact same face, hair, outfit, scale, and aligned baseline across all 6 poses.
Action: Focused CODING loop holding and typing on a compact glowing laptop in front of her facing slightly forward — clear 6-frame typing cycle with hands alternating on the keyboard, subtle cool blue screen glow on her face, slight focused nod, one soft blink on pose 3, and gentle hair sway. Keep the entire laptop strictly inside each pose's empty space.
STRICT CLEANLINESS: 100% flat solid chroma green background (#00FF00). Open layout with clean empty space between poses. NO comic panels, NO boxes, NO borders, NO dividing grid lines, NO floor shadows, NO speech bubbles, NO text.
```

### 8. `08_review.png` — Aspect: `4:1` (6 frames)

```text
Using the attached character image as a strict visual reference (Identity Lock), generate a 4:1 panoramic horizontal animation sequence with EXACTLY 6 large full-body poses arranged in ONE single open horizontal row from left to right. DO NOT generate more than 6 poses. Smooth chibi anime illustration style with clean lineart and soft cel-shading (NOT pixel art). Keep the exact same face, hair, outfit, scale, and aligned feet baseline across all 6 poses.
Action: Proud APPROVAL / thumbs-up loop facing forward — raising one hand in a confident thumbs-up with a bright proud smile, gentle celebratory nod and small happy bounce, winking cheerfully on poses 3 and 4, returning smoothly to pose 1.
STRICT CLEANLINESS: 100% flat solid chroma green background (#00FF00). Open layout with clean empty space between poses. NO comic panels, NO boxes, NO borders, NO dividing grid lines, NO floor shadows, NO speech bubbles, NO "LGTM" text, NO floating badges.
```
