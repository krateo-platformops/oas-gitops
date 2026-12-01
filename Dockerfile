FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir kubernetes==31.0.0 requests==2.32.3 pyyaml==6.0.2
COPY *.py .
# nonroot (distroless-style numeric UID/GID so kubelet can verify runAsNonRoot)
USER 65532:65532
CMD ["python", "reconciler.py"]
