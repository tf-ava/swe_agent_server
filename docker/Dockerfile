FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ripgrep \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir uv pydantic==2.14.4

COPY src/swe_agent_server/agent/tools/*.py /opt/agent/swe_agent_server/agent/tools/
ENV PYTHONPATH=/opt/agent
WORKDIR /workspace

CMD ["sleep", "infinity"]
