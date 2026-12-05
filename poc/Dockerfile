FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY shared ./shared
COPY rules ./rules
COPY booking ./booking
COPY billing ./billing
COPY mock_gateway ./mock_gateway
COPY notification ./notification
COPY demo ./demo
