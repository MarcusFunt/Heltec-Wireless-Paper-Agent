FROM python:3.12-slim@sha256:57cd7c3a7a273101a6485ba99423ee568157882804b1124b4dd04266317710de

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PAPER_AGENT_CONFIG_DIR=/data/config \
    PAPER_AGENT_DATA_DIR=/data/data

WORKDIR /app

COPY requirements.lock build-requirements.lock ./
RUN python -m pip install --no-cache-dir -r requirements.lock -r build-requirements.lock

COPY pyproject.toml README.md ./
COPY LICENSE ./
COPY paperctl.py ./
COPY paper_agent/ ./paper_agent/

RUN python -m pip install --no-cache-dir --no-deps --no-build-isolation . \
    && groupadd --system --gid 10001 paperagent \
    && useradd --system --uid 10001 --gid paperagent --no-create-home --shell /usr/sbin/nologin paperagent \
    && mkdir -p /data/config /data/data \
    && chown -R paperagent:paperagent /data

USER paperagent
VOLUME ["/data"]
EXPOSE 18769
CMD ["paperstudio", "--host", "0.0.0.0", "--port", "18769", "--no-browser"]
