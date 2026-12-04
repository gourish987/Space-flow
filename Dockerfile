FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY spaceflow ./spaceflow
COPY frontend ./frontend
ENV SPACEFLOW_DB=/data/spaceflow.db \
    SPACEFLOW_SEED_DEMO=1
VOLUME /data
EXPOSE 8000
# Set SPACEFLOW_SECRET at run time, e.g. docker run -e SPACEFLOW_SECRET=... -p 8000:8000 spaceflow
CMD ["uvicorn", "spaceflow.api:app", "--host", "0.0.0.0", "--port", "8000"]
