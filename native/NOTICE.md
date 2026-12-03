# Recorder Integration

Upstream: https://github.com/mmozeiko/wcap

Pinned commit: aa25ccb806d7a6e1c0bfdcca863aabcd8e9badfa

License: Unlicense; see vendor/wcap/LICENSE. Upstream source is bundled for reproducible builds.

NavTestDesk integrates the upstream Windows.Graphics.Capture, GPU resize/color conversion, Media Foundation H.264 encoder, and WASAPI loopback modules. Its own hidden helper adds an explicit start/stop protocol, per-run output paths, GPU multi-monitor composition, wall-clock frame scheduling, GPU thumbnail readback, session-change handling, and parent-process monitoring. No upstream hotkeys, settings dialogs, or tray application are launched.

The upstream finalization HRESULT is checked so disk/encoder errors cannot be reported as successful saves. Upstream modal encoder messages are intercepted by the helper and converted into status events.

GitHub stars checked on 2026-12-03: wcap 1,368; Captura 10,906; DXcam 801; windows-capture 535; ScreenRecorderLib 504. Stars are selection context, not a performance guarantee.
