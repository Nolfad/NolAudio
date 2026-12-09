# NolAudio Line-in implementation and verification

Implemented playback monitoring through an independent PipeWire loopback service. The input is identified by stable card identity; its playback follows the system default output or a fixed selected output. Volume, mute and playback gain (0 to +18 dB) are independent of microphone defaults. Hardware loopback is disabled to avoid duplicate playback.

- [x] Add validated status/configuration commands and regression tests with populated outputs.
- [x] Add asynchronous Entradas UI with card, destination, volume, mute and gain controls.
- [x] Follow output changes, reconnect by current device identity and keep a missing fixed destination silent.
- [x] Reload the service when the installed implementation changes; clean up on uninstall.
- [x] Verify the real Qt interface against the installed backend and actual USB/analog streams, including +3 dB gain and mute.
- [x] Preserve output, recording default and original monitoring preferences after verification.
- [x] Build installer packages and run the full suite (328 tests, 17 skipped).

Publishing remains the final step after verification of the final source tree.
