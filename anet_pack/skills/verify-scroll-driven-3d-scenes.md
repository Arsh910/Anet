## verify-scroll-driven-3d-scenes
**Applies to:** Testing responsive pages where a scroll-driven 3D scene shares the viewport with text or has animated controls.
**Steps:**
1. At desktop and mobile viewport sizes, stop at each scroll chapter and capture the rendered frame and the bounds of its visible text.
2. Compare the rendered subject with each text block, not with the canvas rectangle. Check for unintended overlap and horizontal overflow; inspect intermediate frames during camera fly-throughs as well as chapter endpoints.
3. For a moving control, capture its resting frame, trigger it, and sample frames throughout the motion and after it settles. Measure a visible feature, such as a shutter opening’s width and position, to verify both travel and return.
4. Repeat with a contrasting control setting. Check that the rendered motion changes as expected, not just the label. After a correction, rerun the same viewport, scroll positions, and control settings.
**Notes:** Two identical screenshots do not prove an animation failed: both may show its resting state. Space samples closely enough to catch the shortest phase being tested.  
**Created:** 2026-12-18  
**Used:** 0  
**Last improved:** 2026-12-18