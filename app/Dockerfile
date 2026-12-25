FROM docker.io/library/python:3.13-alpine
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY server.py cadence.py preview.py control.py economy.py fan.py defrost.py room_regulator.py /app/
USER 65534:65534
CMD ["python3", "/app/server.py"]
