# For local `docker build`/testing, and for MCP directories that build from a
# committed Dockerfile. Glama (glama.ai/mcp/servers) does NOT use this file —
# its admin panel generates its own Dockerfile from form fields (base image,
# Python version, build steps, CMD) independently of what's committed here.
FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
CMD ["python", "app/pipeline_mcp_server.py"]
