# Vendored Assets

These libraries are vendored locally so `barehands` runs completely offline without internet access.

- `three/` — [three.js](https://threejs.org) v0.160.0 (MIT License, see `three/LICENSE`)
- `mediapipe/` — [Google MediaPipe Tasks Vision](https://developers.google.com/mediapipe) v0.10.14 + `hand_landmarker.task` (Apache 2.0 License, see `mediapipe/LICENSE`)

## Refreshing vendored files
Re-download from jsDelivr / Google Storage into `vendor/three/` and `vendor/mediapipe/` if upgrading versions, and update the version comments in `stage.html` if needed.
