FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd -m genie && mkdir /state && chown genie /state
COPY . ./
RUN mkdir -p data && chown -R genie:genie data
USER genie
ENV TWIGGY_DB=/state/twiggy.db
EXPOSE 8000
CMD ["sh","-c","python seed.py && unset DATA_A DATA_B && export MCP_URL=http://127.0.0.1:${PORT:-8000}/mcp && exec python -m uvicorn app:app --host 0.0.0.0 --port ${PORT:-8000}"]
