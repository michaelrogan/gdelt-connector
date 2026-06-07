# GDELT Disruption MCP connector — for public hosting. No API key needed.
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py .
ENV MCP_TRANSPORT=http HOST=0.0.0.0
# GDELT is free + keyless. Optional: GDELT_MAX_RPS, GDELT_USER_AGENT.
# PORT is injected by the host; the server binds to it automatically.
CMD ["python", "server.py"]
