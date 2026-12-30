# New Features & Controls

## Keyboard Shortcuts
- **S** (or tap the **Settings** orb): Open the Settings & Workspaces panel (theme, auto-contrast, font size, sound/volume, sensitivity, handedness, one-hand mode, dwell-click, reduced motion, orb layout, face keep-out, adaptive quality).
- **K** (or tap the **Calibrate** orb): Run the 4-step gesture calibration wizard (`state/profile.json`) or reset to defaults.
- **L**: Toggle the rolling server & gesture log viewer.
- **Ctrl+Z / Ctrl+Y**: Undo or redo closed cards.

## New Gestures
- **Open-hand swipe left/right**: Page through open notes (or trigger custom `swipe_left`/`swipe_right` mappings).
- **Fist hold**: Pin/unpin a card so it ignores `clear` and `clap` sweeps.
- **Palm up**: Dismiss the hovered unpinned card.
- **Index point**: Laser pointer dot at the fingertip.
- **Two-finger spread**: One-hand zoom on the hovered/active card.
- **Dwell-click** (Accessibility): Hold cursor steady over any target to activate it.

## New Card Types (`POST /cmd`)
- `{"a":"widget","w":"clock"|"timer"|"sys"|"weather"}`
- `{"a":"markdown","title":"...","body":"..."}`
- `{"a":"todo","title":"...","items":[{"text":"...","done":false}]}`
- `{"a":"whiteboard","title":"Sketch"}`
- `{"a":"compare","title":"Diff","src":"...","src2":"..."}`
- `{"a":"video","src":"..."}` / `{"a":"pdf","src":"..."}` / `{"a":"iframe","url":"..."}`
