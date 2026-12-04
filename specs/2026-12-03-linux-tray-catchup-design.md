# Linux tray catch-up

Bring three recent macOS companion capabilities to the Linux tray in separate changes.
The tray polls every 10 seconds in low-power mode and every 2 seconds otherwise.
It shows the prompt-cache countdown and estimated cold-cache cost, keeping missing
evidence unavailable. Session notifications open their session when desktop
notification actions are supported and otherwise remain plain notifications.
Existing authentication, settings, and other platforms remain unchanged. Verify
transitions, cache states and notification fallback with focused tests, and verify
the installed runtime and a Linux desktop where available.
