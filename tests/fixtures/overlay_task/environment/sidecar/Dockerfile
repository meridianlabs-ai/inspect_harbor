FROM python:3.11-slim

# Leaves a marker in the shared verifier log directory, then stays up.
CMD ["sh", "-c", "echo sidecar > /logs/verifier/sidecar-marker && sleep infinity"]
