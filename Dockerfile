FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    PALLET_AB_DB=/app/data/pallet_load_ab.sqlite3 \
    PALLET_AB_POLICY=/app/configs/pallet_ab_policy.json \
    PALLET_AB_SEED=/app/configs/exp_layer_seed.json

WORKDIR /app

COPY pyproject.toml requirements.txt ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

RUN mkdir -p /app/data

EXPOSE 8000

CMD ["python3", "-m", "pallet_load_ab.server", "--host", "0.0.0.0", "--port", "8000"]
