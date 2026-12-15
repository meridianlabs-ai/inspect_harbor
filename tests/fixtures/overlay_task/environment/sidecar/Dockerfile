FROM python:3.11-slim

# Leaves a marker in each log directory it mounts, then stays up. `main`
# mounts the verifier one itself and declares no mount for the agent one.
CMD ["sh", "-c", "echo sidecar > /logs/verifier/sidecar-marker && echo sidecar > /logs/agent/sidecar-state && sleep infinity"]
