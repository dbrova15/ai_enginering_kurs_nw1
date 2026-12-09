FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt requirements-rag.txt requirements-agent.txt requirements-api.txt ./
RUN python -m pip install --no-cache-dir -r requirements-api.txt

COPY hardware_api ./hardware_api
COPY hardware_agent ./hardware_agent
COPY hardware_rag ./hardware_rag
COPY config ./config
COPY prompts ./prompts
COPY main.py schema_contracts.py evaluator.py provider_config.py run_metrics.py ./

EXPOSE 8000
CMD ["python", "-m", "uvicorn", "hardware_api.app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-access-log"]
